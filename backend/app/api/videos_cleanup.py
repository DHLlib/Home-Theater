"""清除失效资源后台任务 API。"""
import asyncio
import logging
import time

from fastapi import APIRouter
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as insert_cls
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import CLEANUP_LOCK_TIMEOUT, CLEANUP_PROGRESS_REPORT_SECONDS
from app.db import async_session_factory
from app.models import (
    AppConfig,
    CleanupCandidate,
    CleanupRecoveryTitle,
    Site,
    VideoCache,
    _utcnow,
)
from app.services.catalog.aggregator import (
    acquire_operation_lock,
    is_operation_in_progress,
    refresh_aggregated_view,
    release_operation_lock,
)
from app.services.catalog.cache_events import invalidate_category_caches
from app.services.playback import playback_guard
from app.services.sources.source_client import SourceClient

router = APIRouter(prefix="/videos", tags=["videos"])
logger = logging.getLogger(__name__)


@router.post("/cleanup-expired")
async def cleanup_expired(
    site_id: int | None = None,
    dry_run: bool = False,
    speed: str = "eco",
):
    """启动「清除失效资源」后台任务（统一维护任务 cache.cleanup），立即返回。

    一次任务会扫完全部启用站点的全部缓存（按 id 游标分页、断点续跑），
    连续两轮都没被资源站返回的条目才会真正删除。进度用 status 接口查，
    job 详情/取消走 /api/maintenance/jobs。

    speed 控制对资源站的压力：eco 省流 / normal 标准 / fast 快速。
    """
    if speed not in CLEANUP_SPEEDS:
        speed = "eco"
    from app.services.operations.maintenance import maintenance_coordinator

    # 预检：内存状态或协调器里已有活动任务时直接诚实返回
    if (
        _CLEANUP_STATE["running"]
        or maintenance_coordinator.find_active("cache.cleanup") is not None
    ):
        return {"started": False, **_cleanup_status()}

    async def _handler(ctx):
        return await run_cleanup_managed(site_id, dry_run, speed, ctx)

    job = await maintenance_coordinator.submit(
        "cache.cleanup", _handler, trigger="manual", site_id=site_id
    )
    started = not job.get("deduplicated", False)
    if started:
        logger.info(
            "cleanup_expired_started job=%s site_id=%s dry_run=%s speed=%s",
            job["id"],
            site_id,
            dry_run,
            speed,
        )
    else:
        logger.info("cleanup_expired_deduplicated job=%s", job["id"])
    return {"started": started, "job_id": job["id"], **_cleanup_status()}


@router.get("/cleanup-expired/status")
async def cleanup_expired_status():
    return _cleanup_status()


@router.post("/cleanup-expired/cancel")
async def cleanup_expired_cancel():
    """取消清理任务：桥接 cancel_requested，并通知协调器置 cancel_event。"""
    from app.services.operations.maintenance import maintenance_coordinator

    active = maintenance_coordinator.find_active("cache.cleanup")
    if active is None and not _CLEANUP_STATE["running"]:
        return {"cancelled": False, **_cleanup_status()}
    # 内存桥接立即生效，worker 在批次/站点边界响应，不等协调器下一轮快照
    _CLEANUP_STATE["cancel_requested"] = True
    if active is not None:
        await maintenance_coordinator.cancel(active["id"])
    logger.info("cleanup_expired_cancel_requested")
    return {"cancelled": True, **_cleanup_status()}


async def run_cleanup_managed(
    site_id: int | None,
    dry_run: bool,
    speed: str,
    ctx,
) -> dict:
    """cache.cleanup 维护任务的执行器适配器（供 maintenance API 延迟 import）。

    复用进程内 _CLEANUP_STATE 作为旧 status 接口的数据源；取消桥接
    ctx.cancel_event → cancel_requested，worker 在批次/站点边界响应；
    details.cleanup 定期回报给协调器。
    """
    global _CLEANUP_TASK, _cleanup_rate_ema
    if speed not in CLEANUP_SPEEDS:
        speed = "eco"
    _reset_cleanup_state()
    _cleanup_rate_ema = 0.0
    _CLEANUP_STATE["running"] = True
    _CLEANUP_STATE["dry_run"] = dry_run
    _CLEANUP_STATE["speed"] = speed
    _CLEANUP_STATE["started_at"] = time.time()
    # 指向当前协调器任务协程（兼容旧调用方对 _CLEANUP_TASK 的引用）
    _CLEANUP_TASK = asyncio.current_task()

    async def _watch_cancel() -> None:
        await ctx.cancel_event.wait()
        _CLEANUP_STATE["cancel_requested"] = True

    watcher = asyncio.create_task(_watch_cancel())
    worker = asyncio.create_task(_cleanup_worker(site_id, dry_run))
    try:
        while not worker.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(worker), timeout=CLEANUP_PROGRESS_REPORT_SECONDS
                )
            except asyncio.TimeoutError:
                pass
            await ctx.progress(
                _CLEANUP_STATE["checked"],
                _CLEANUP_STATE["total"],
                {"cleanup": _cleanup_status()},
            )
        await worker  # 异常已在 worker 内收敛为 _CLEANUP_STATE["error"]
    finally:
        watcher.cancel()
        if not worker.done():
            worker.cancel()
        await asyncio.gather(watcher, worker, return_exceptions=True)

    final = _cleanup_status()
    if final.get("error"):
        state = "failed"
        error = final["error"]
    elif final.get("cancel_requested"):
        # 协调器会依据 cancel_event 把任务标为 cancelled
        state = "partial"
        error = "已取消"
    else:
        state = "done"
        error = None
    return {
        "state": state,
        "details": {"cleanup": final},
        "error": error,
        "progress_completed": final.get("checked", 0),
        "progress_total": final.get("total", 0),
    }


# 后台清理任务状态（进程内；单进程部署）
_CLEANUP_STATE: dict = {
    "running": False,
    "dry_run": False,
    "speed": "eco",
    "cancel_requested": False,
    "started_at": None,
    "finished_at": None,
    "checked": 0,
    "total": 0,
    "deleted": 0,
    "pending": 0,
    "sites_total": 0,
    "sites_done": 0,
    "current_site": None,
    "error": None,
}
_CLEANUP_TASK: asyncio.Task | None = None
_cleanup_rate_ema = 0.0

# 一批查多少个 id：实测资源站 ids 参数上限就是 20 条（传 50 只回前 20），
# 超过这个数会把「没返回」误判成失效，所以必须保持 20
CLEANUP_BATCH = 20
CLEANUP_IDS_CAP = 20
# 速度档位：(并发批数, 每秒请求数上限)。一次请求约 23KB，16 并发约 12 请求/秒
# （≈250KB/s）会把带宽占满，所以默认省流；0 表示不限速。
CLEANUP_SPEEDS: dict[str, tuple[int, float]] = {
    "eco": (2, 2.0),
    "normal": (6, 6.0),
    "fast": (16, 0.0),
}
CLEANUP_BATCH_CONCURRENCY = CLEANUP_SPEEDS["eco"][0]
# 每页从库里取多少行
CLEANUP_PAGE_SIZE = 2000
# 连续缺失几轮才删
CLEANUP_CONFIRM_ROUNDS = 2
# 兜底总预算，防止异常情况下无限跑
CLEANUP_MAX_SECONDS = 6 * 3600


class _RateLimiter:
    """跨站点的全局请求限速：保证任意 1 秒内发出的请求数不超过 qps。"""

    def __init__(self, qps: float) -> None:
        self._interval = 1.0 / qps if qps > 0 else 0.0
        self._next_at = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        if self._interval <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            wait = self._next_at - now
            self._next_at = max(now, self._next_at) + self._interval
        if wait > 0:
            await asyncio.sleep(wait)


def _reset_cleanup_state() -> None:
    _CLEANUP_STATE.update(
        {
            "running": False,
            "dry_run": False,
            "speed": "eco",
            "cancel_requested": False,
            "started_at": None,
            "finished_at": None,
            "checked": 0,
            "total": 0,
            "deleted": 0,
            "pending": 0,
            "sites_total": 0,
            "sites_done": 0,
            "current_site": None,
            "error": None,
        }
    )


def _cleanup_status() -> dict:
    """状态 + 派生字段（百分比 / 预计剩余时间）。"""
    global _cleanup_rate_ema
    status = dict(_CLEANUP_STATE)
    total = status["total"] or 0
    checked = status["checked"]
    status["percent"] = round(checked / total * 100, 1) if total else 0.0
    elapsed = (
        time.time() - status["started_at"] if status["started_at"] else 0.0
    )
    # 前 20 秒的速率样本太短，算出来的 ETA 会乱跳，这段时间不报
    remaining = max(total - checked, 0)
    eta = None
    if elapsed >= 20 and checked >= 1000:
        instant = checked / elapsed
        _cleanup_rate_ema = (
            instant if _cleanup_rate_ema == 0 else _cleanup_rate_ema * 0.7 + instant * 0.3
        )
        if _cleanup_rate_ema > 0:
            eta = int(remaining / _cleanup_rate_ema)
    status["eta_seconds"] = eta
    status["phase"] = (
        "scanning" if status["running"] else ("done" if status["finished_at"] else "idle")
    )
    return status


async def _cleanup_cursor(db: AsyncSession, site_id: int) -> int:
    row = await db.get(AppConfig, f"cleanup_cursor:{site_id}")
    if row is None:
        return 0
    try:
        return int(row.value)
    except (TypeError, ValueError):
        return 0


async def _set_cleanup_cursor(db: AsyncSession, site_id: int, value: int) -> None:
    key = f"cleanup_cursor:{site_id}"
    row = await db.get(AppConfig, key)
    if row is None:
        db.add(AppConfig(key=key, value=str(value)))
    else:
        row.value = str(value)


async def _apply_missing(
    db: AsyncSession,
    site_id: int,
    present_ids: list[str],
    missing_ids: list[str],
    dry_run: bool,
) -> tuple[int, int, set[str]]:
    """更新候选表并删除确认失效的缓存。

    返回 (本次确认删除数, 新增待确认数, 受影响的 norm_title)。
    dry_run 时不写候选表、不删除，只按本轮缺失数返回。
    """
    if dry_run:
        return 0, len(missing_ids), set()

    if present_ids:
        # 资源站这轮返回了 → 之前的缺失记录作废
        await db.execute(
            delete(CleanupCandidate).where(
                CleanupCandidate.site_id == site_id,
                CleanupCandidate.original_id.in_(present_ids),
            )
        )

    if missing_ids:
        now = _utcnow()
        stmt = insert_cls(CleanupCandidate).values(
            [
                {
                    "site_id": site_id,
                    "original_id": original_id,
                    "miss_count": 1,
                    "first_seen_at": now,
                    "last_seen_at": now,
                }
                for original_id in missing_ids
            ]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                CleanupCandidate.site_id,
                CleanupCandidate.original_id,
            ],
            set_={
                "miss_count": CleanupCandidate.miss_count + 1,
                "last_seen_at": now,
            },
        )
        await db.execute(stmt)

    confirmed_rows = (
        await db.execute(
            select(CleanupCandidate.original_id).where(
                CleanupCandidate.site_id == site_id,
                CleanupCandidate.original_id.in_(missing_ids),
                CleanupCandidate.miss_count >= CLEANUP_CONFIRM_ROUNDS,
            )
        )
    ).all()
    confirmed = [row[0] for row in confirmed_rows]
    pending = max(len(missing_ids) - len(confirmed), 0)

    affected: set[str] = set()
    if confirmed:
        norm_rows = (
            await db.execute(
                select(VideoCache.norm_title).where(
                    VideoCache.site_id == site_id,
                    VideoCache.original_id.in_(confirmed),
                )
            )
        ).all()
        affected.update(row[0] for row in norm_rows if row[0])
        await db.execute(
            delete(VideoCache).where(
                VideoCache.site_id == site_id,
                VideoCache.original_id.in_(confirmed),
            )
        )
        await db.execute(
            delete(CleanupCandidate).where(
                CleanupCandidate.site_id == site_id,
                CleanupCandidate.original_id.in_(confirmed),
            )
        )
        if affected:
            # 与上面的缓存删除同一事务：崩溃后启动时仍能知道要刷新哪些标题。
            marker_now = _utcnow()
            await db.execute(
                insert_cls(CleanupRecoveryTitle)
                .values(
                    [
                        {"norm_title": title, "updated_at": marker_now}
                        for title in affected
                    ]
                )
                .on_conflict_do_update(
                    index_elements=[CleanupRecoveryTitle.norm_title],
                    set_={"updated_at": marker_now},
                )
            )

    return len(confirmed), pending, affected


async def _cleanup_one_site(
    site: tuple[int, str, str], deadline: float, limiter: "_RateLimiter"
) -> tuple[dict, set[str]]:
    """分页扫完一个站点，返回 (统计, 受影响的归一化标题)。

    游标存在 app_config 里：中途停止/后端重启后，下次从断点继续；跑完一整轮
    游标归零，下一轮从表头重新校验。
    """
    site_id, name, base_url = site
    checked = 0
    deleted_total = 0
    pending_total = 0
    affected: set[str] = set()
    concurrency, _qps = CLEANUP_SPEEDS.get(
        _CLEANUP_STATE.get("speed", "eco"), CLEANUP_SPEEDS["eco"]
    )
    sem = asyncio.Semaphore(concurrency)
    dry_run = bool(_CLEANUP_STATE["dry_run"])

    async with async_session_factory() as db:
        cursor = await _cleanup_cursor(db, site_id)
        async with SourceClient(
            site_id=site_id, base_url=base_url, name=name, timeout=15
        ) as client:

            async def run_batch(batch: list[str]) -> list[str]:
                """返回这一批里「站点没返回」的 id。"""
                if _CLEANUP_STATE["cancel_requested"] or time.monotonic() > deadline:
                    return []
                async with sem:
                    # 播放期间后台清理退让；恢复后继续沿用原有全局限速
                    await playback_guard.wait_until_idle()
                    await limiter.acquire()
                    try:
                        items = await client.videolist(ids=batch, op="cleanup_expired")
                    except Exception:
                        # 请求失败不能当成「视频不存在」，但确实「检查过」
                        _CLEANUP_STATE["checked"] += len(batch)
                        return []
                    _CLEANUP_STATE["checked"] += len(batch)
                    returned = {str(item["original_id"]) for item in items}
                    # 防御：如果返回条数正好撞上资源站的 ids 上限、而请求更多，
                    # 说明结果被截断，不能把剩下的判成缺失
                    if len(batch) > CLEANUP_IDS_CAP and len(returned) >= CLEANUP_IDS_CAP:
                        logger.warning(
                            "cleanup_batch_truncated site=%s requested=%d returned=%d",
                            site_id,
                            len(batch),
                            len(returned),
                        )
                        return []
                    return [vid for vid in batch if vid not in returned]

            while True:
                if _CLEANUP_STATE["cancel_requested"] or time.monotonic() > deadline:
                    break

                rows = (
                    await db.execute(
                        select(VideoCache.id, VideoCache.original_id)
                        .where(VideoCache.site_id == site_id, VideoCache.id > cursor)
                        .order_by(VideoCache.id)
                        .limit(CLEANUP_PAGE_SIZE)
                    )
                ).all()
                if not rows:
                    # 这一轮扫完，游标归零
                    await _set_cleanup_cursor(db, site_id, 0)
                    await db.commit()
                    break

                ids = [str(row[1]) for row in rows]
                next_cursor = rows[-1][0]
                checked += len(ids)

                batches = [
                    ids[i : i + CLEANUP_BATCH]
                    for i in range(0, len(ids), CLEANUP_BATCH)
                ]
                missing: list[str] = []
                for result in await asyncio.gather(*(run_batch(b) for b in batches)):
                    missing.extend(result)

                missing_set = set(missing)
                present_ids = [vid for vid in ids if vid not in missing_set]

                confirmed, pending, site_affected = await _apply_missing(
                    db, site_id, present_ids, missing, dry_run
                )
                deleted_total += confirmed
                pending_total += pending
                affected.update(site_affected)

                cursor = next_cursor
                await _set_cleanup_cursor(db, site_id, cursor)
                await db.commit()

                _CLEANUP_STATE["deleted"] += confirmed
                _CLEANUP_STATE["pending"] += pending

                if len(rows) < CLEANUP_PAGE_SIZE:
                    await _set_cleanup_cursor(db, site_id, 0)
                    await db.commit()
                    break

    return (
        {
            "site_id": site_id,
            "site_name": name,
            "checked": checked,
            "deleted": deleted_total,
            "pending": pending_total,
        },
        affected,
    )


async def _cleanup_worker(site_id: int | None, dry_run: bool = False) -> None:
    deadline = time.monotonic() + CLEANUP_MAX_SECONDS
    _concurrency, qps = CLEANUP_SPEEDS.get(
        _CLEANUP_STATE.get("speed", "eco"), CLEANUP_SPEEDS["eco"]
    )
    limiter = _RateLimiter(qps)
    lock_op = f"cleanup_expired_{site_id or 'all'}"
    acquired = False
    affected: set[str] = set()
    try:
        # 扫描期间持有全局操作锁，防止与删除站点、刮削、补全互相踩数据
        if not await acquire_operation_lock(lock_op, timeout=CLEANUP_LOCK_TIMEOUT):
            current_op = is_operation_in_progress()
            logger.warning("cleanup_expired 全局操作锁被占用 (%s)，跳过", current_op)
            _CLEANUP_STATE["error"] = f"全局操作被占用：{current_op}"
            return
        acquired = True

        async with async_session_factory() as db:
            if site_id:
                rows = (
                    await db.execute(
                        select(Site.id, Site.name, Site.base_url).where(
                            Site.id == site_id
                        )
                    )
                ).all()
            else:
                rows = (
                    await db.execute(
                        select(Site.id, Site.name, Site.base_url).where(
                            Site.enabled.is_(True)
                        )
                    )
                ).all()
        sites = [(row[0], row[1], row[2]) for row in rows]
        _CLEANUP_STATE["sites_total"] = len(sites)

        # 本次任务要检查的总量 = 各站点游标之后的行数。
        # 单条 SQL 一次算完（实测 8.5s → 0.4s）：逐个站点 count 会串行扫 21 次表。
        async with async_session_factory() as db:
            total = (
                await db.execute(
                    text(
                        """
                        select count(*)
                        from video_cache v
                        join sites s on s.id = v.site_id and s.enabled
                        left join app_config c
                               on c.key = 'cleanup_cursor:' || v.site_id
                        where v.id > coalesce(nullif(c.value, '')::bigint, 0)
                        """
                    )
                )
            ).scalar_one()
        _CLEANUP_STATE["total"] = total

        for sid, name, url in sites:
            if _CLEANUP_STATE["cancel_requested"] or time.monotonic() > deadline:
                break
            _CLEANUP_STATE["current_site"] = {"id": sid, "name": name}
            _stat, site_affected = await _cleanup_one_site(
                (sid, name, url), deadline, limiter
            )
            affected.update(site_affected)
            _CLEANUP_STATE["sites_done"] += 1

        _CLEANUP_STATE["current_site"] = None

        logger.info(
            "cleanup_expired_done sites=%d checked=%d deleted=%d pending=%d",
            _CLEANUP_STATE["sites_done"],
            _CLEANUP_STATE["checked"],
            _CLEANUP_STATE["deleted"],
            _CLEANUP_STATE["pending"],
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("cleanup_expired_failed")
        _CLEANUP_STATE["error"] = str(exc)
    finally:
        if acquired:
            release_operation_lock(lock_op)
        _CLEANUP_STATE["running"] = False
        _CLEANUP_STATE["finished_at"] = time.time()

    # 聚合刷新必须放在操作锁释放之后：锁内 refresh_aggregated_view 检测到
    # 「全局操作进行中」会直接跳过，清理看似不生效
    if affected:
        try:
            async with async_session_factory() as db:
                refreshed = await refresh_aggregated_view(
                    db, affected_norm_titles=affected
                )
                if refreshed:
                    await db.execute(
                        delete(CleanupRecoveryTitle).where(
                            CleanupRecoveryTitle.norm_title.in_(affected)
                        )
                    )
                    await db.commit()
                else:
                    logger.warning(
                        "cleanup_expired 聚合刷新被跳过，%d 个标题保留恢复标记",
                        len(affected),
                    )
                invalidate_category_caches()
        except Exception:  # noqa: BLE001
            logger.exception("cleanup_expired 聚合刷新失败，保留恢复标记")
