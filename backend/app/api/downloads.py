"""下载任务 API：单集创建、批量创建、暂停/恢复/删除。"""
import asyncio
import logging
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, Query
from app.errors import download_not_found, download_root_not_set
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models import AppConfig, DownloadTask, Site
from app.schemas import (
    DownloadBatchCreate,
    DownloadBatchItem,
    DownloadBatchResult,
    DownloadTaskCreate,
)
from app.services.downloads.downloader import pause as dl_pause, request_stop, resume as dl_resume
from app.services.shared.notify_sender import Event, notify_sender
from app.services.playback.parser import is_hls_suffix

router = APIRouter(prefix="/downloads", tags=["downloads"])
logger = logging.getLogger(__name__)

_batch_create_locks: dict[tuple[int, str], asyncio.Lock] = {}
_lock_creation_lock = asyncio.Lock()


async def _get_batch_lock(key: tuple[int, str]) -> asyncio.Lock:
    async with _lock_creation_lock:
        if key not in _batch_create_locks:
            _batch_create_locks[key] = asyncio.Lock()
        return _batch_create_locks[key]


def _sanitize_filename(name: str) -> str:
    safe = "".join(
        c if c.isalnum() or c in "._- " else "_" for c in name
    ).strip()
    if safe in (".", ".."):
        safe = "_"
    return safe


def _build_download_file_path(
    root: str | Path, title: str, episode_name: str, suffix: str
) -> str:
    safe_title = _sanitize_filename(title)
    safe_episode = _sanitize_filename(episode_name)
    suffix_lower = suffix.lower()
    if is_hls_suffix(suffix):
        ext = "m3u8"
    elif suffix_lower in ("mp4", "webm"):
        ext = suffix_lower
    else:
        ext = "mp4"
    return str(Path(root) / safe_title / f"{safe_episode}.{ext}")


@router.get("")
async def list_downloads(db: AsyncSession = Depends(get_db)):
    # 带上站点名：前端要显示「非凡资源 · 第 01 集」，而不是「站点1」
    result = await db.execute(
        select(DownloadTask, Site.name)
        .join(Site, Site.id == DownloadTask.source_site_id, isouter=True)
        .order_by(DownloadTask.created_at.desc())
    )
    tasks = []
    for task, site_name in result.all():
        item = {
            column.name: getattr(task, column.name)
            for column in DownloadTask.__table__.columns
        }
        item["site_name"] = site_name
        tasks.append(item)
    return tasks


@router.post("")
async def create_download(req: DownloadTaskCreate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(AppConfig).where(AppConfig.key == "download_root")
    )
    root_row = result.scalar_one_or_none()
    if not root_row:
        raise download_root_not_set()

    file_path = _build_download_file_path(
        root_row.value, req.title, req.episode_name, req.suffix
    )

    task = DownloadTask(
        title=req.title,
        episode_index=req.episode_index,
        episode_name=req.episode_name,
        source_site_id=req.site_id,
        source_video_id=req.original_id,
        url=req.url,
        suffix=req.suffix,
        file_path=file_path,
        status="queued",
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    logger.info("download_created task_id=%d title=%s episode=%s", task.id, req.title, req.episode_name)
    await notify_sender.send("download_events", Event("download_status", {
        "task_id": task.id,
        "status": task.status,
        "title": task.title,
        "episode_name": task.episode_name,
        "file_path": task.file_path,
        "source_site_id": task.source_site_id,
        "source_video_id": task.source_video_id,
        "url": task.url,
        "suffix": task.suffix,
    }))
    return task


@router.post("/batch")
async def create_download_batch(
    req: DownloadBatchCreate, db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(AppConfig).where(AppConfig.key == "download_root")
    )
    root_row = result.scalar_one_or_none()
    if not root_row:
        raise download_root_not_set()

    logger.info(
        "download_batch_request site_id=%s original_id=%s title=%s episodes=%d",
        req.site_id,
        req.original_id,
        req.title,
        len(req.episodes),
    )

    key = (req.site_id, req.original_id)
    lock = await _get_batch_lock(key)
    try:
        async with lock:
            result = await _do_create_batch(req, db, root_row.value)
    except Exception:
        logger.exception(
            "download_batch_failed site_id=%s original_id=%s title=%s",
            req.site_id,
            req.original_id,
            req.title,
        )
        raise

    logger.info(
        "download_batch_done site_id=%s original_id=%s title=%s created=%s skipped=%s recreated=%s",
        req.site_id,
        req.original_id,
        req.title,
        result.created,
        result.skipped,
        result.recreated,
    )
    return result


async def _do_create_batch(
    req: DownloadBatchCreate, db: AsyncSession, root: str
) -> DownloadBatchResult:
    # 一次预取本批涉及集数的最新任务；setdefault 保留 created_at 最新的一条。
    episode_indices = {ep.episode_index for ep in req.episodes}
    existing_by_episode: dict[int, DownloadTask] = {}
    if episode_indices:
        result = await db.execute(
            select(DownloadTask)
            .where(
                DownloadTask.source_site_id == req.site_id,
                DownloadTask.source_video_id == req.original_id,
                DownloadTask.episode_index.in_(episode_indices),
            )
            .order_by(DownloadTask.created_at.desc())
        )
        for existing in result.scalars():
            existing_by_episode.setdefault(existing.episode_index, existing)

    # 按输入顺序记录动作，flush 后统一取 ID，保持 created/skipped/recreated 语义。
    operations: list[tuple[str, DownloadTask, DownloadBatchItem, bool]] = []
    for ep in req.episodes:
        existing = existing_by_episode.get(ep.episode_index)
        if existing and existing.status in ("queued", "downloading", "done"):
            operations.append(("skipped", existing, ep, False))
            continue

        is_recreated = existing is not None and existing.status in ("paused", "error")
        if is_recreated:
            await db.delete(existing)

        file_path = _build_download_file_path(
            root, req.title, ep.episode_name, ep.suffix
        )
        task = DownloadTask(
            title=req.title,
            episode_index=ep.episode_index,
            episode_name=ep.episode_name,
            source_site_id=req.site_id,
            source_video_id=req.original_id,
            url=ep.url,
            suffix=ep.suffix,
            file_path=file_path,
            status="queued",
        )
        db.add(task)
        kind = "recreated" if is_recreated else "created"
        operations.append((kind, task, ep, is_recreated))
        # 同一请求重复传入集数时，下一次迭代应看到刚创建的 queued 任务并跳过。
        existing_by_episode[ep.episode_index] = task

    # 原逐集 flush/refresh 改为一次 flush；字段均来自输入或 Python 默认值。
    await db.flush()

    created: list[int] = []
    skipped: list[int] = []
    recreated: list[int] = []
    for kind, task, ep, is_recreated in operations:
        if kind == "created":
            created.append(task.id)
        elif kind == "recreated":
            recreated.append(task.id)
        else:
            skipped.append(task.id)
            continue

        logger.info(
            "download_batch_created task_id=%d title=%s episode=%s recreated=%s",
            task.id,
            req.title,
            ep.episode_name,
            is_recreated,
        )
        # 保持每个任务一个原有事件，并维持在 commit 前发送的契约。
        await notify_sender.send("download_events", Event("download_status", {
            "task_id": task.id,
            "status": task.status,
            "title": task.title,
            "episode_name": task.episode_name,
            "file_path": task.file_path,
            "source_site_id": task.source_site_id,
            "source_video_id": task.source_video_id,
            "url": task.url,
            "suffix": task.suffix,
        }))

    await db.commit()
    return DownloadBatchResult(created=created, skipped=skipped, recreated=recreated)


@router.post("/{task_id}/pause")
async def pause_download(task_id: int, db: AsyncSession = Depends(get_db)):
    task = await db.get(DownloadTask, task_id)
    if not task:
        raise download_not_found(task_id)
    await dl_pause(task_id)
    # 状态在 downloader 的独立 session 中修改，重新查询以避免脏读
    task = await db.get(DownloadTask, task_id)
    return task


@router.post("/{task_id}/resume")
async def resume_download(task_id: int, db: AsyncSession = Depends(get_db)):
    task = await db.get(DownloadTask, task_id)
    if not task:
        raise download_not_found(task_id)
    await dl_resume(task_id)
    # 状态在 downloader 的独立 session 中修改，重新查询以避免脏读
    task = await db.get(DownloadTask, task_id)
    return task


def _delete_download_files_sync(
    file_path_value: str, task_id: int
) -> tuple[bool, str | None]:
    """同步文件系统操作集中在工作线程执行；返回原 API 的删除状态与错误。"""
    file_path = Path(file_path_value)
    targets: list[Path] = [file_path]

    # m3u8 任务完成前 file_path 仍是 .m3u8，完成后会被更新为 .mp4；
    # 实际下载的 .ts 片段临时存放在 .ts_{task_id}/ 目录。
    if file_path.suffix.lower() == ".m3u8":
        targets.append(file_path.with_suffix(".mp4"))
    ts_dir = file_path.parent / f".ts_{task_id}"
    if ts_dir.exists():
        targets.append(ts_dir)

    deleted_any = False
    errors: list[str] = []
    for target in targets:
        try:
            if target.is_file():
                target.unlink()
                deleted_any = True
            elif target.is_dir():
                shutil.rmtree(target)
                deleted_any = True
        except FileNotFoundError:
            pass
        except PermissionError:
            errors.append(f"无权限删除 {target.name}")
        except Exception as exc:
            errors.append(f"删除 {target.name} 失败: {exc}")

    if deleted_any:
        return True, None
    return False, "; ".join(errors) if errors else "源文件已被删除或不存在"


@router.delete("/{task_id}")
async def delete_download(
    task_id: int,
    delete_file: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    task = await db.get(DownloadTask, task_id)
    if not task:
        raise download_not_found(task_id)

    # 先通知运行中的 worker 尽快释放文件句柄，再删 DB 与文件
    request_stop(task_id)

    file_deleted = False
    file_error = None
    if delete_file and task.file_path:
        file_deleted, file_error = await asyncio.to_thread(
            _delete_download_files_sync, task.file_path, task.id
        )

    await db.delete(task)
    await db.commit()
    logger.info("download_deleted task_id=%d file_deleted=%s", task_id, file_deleted)
    await notify_sender.send("download_events", Event("download_status", {"task_id": task_id, "status": "deleted"}))
    return {"ok": True, "file_deleted": file_deleted, "file_error": file_error}
