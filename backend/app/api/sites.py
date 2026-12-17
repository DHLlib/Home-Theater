import logging

from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import select, delete, func, desc, Integer, cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import async_session_factory, get_db
from app.errors import site_not_found
from app.models import Site, SiteProbeLog, SiteCategoryMapping, _utcnow
import asyncio
import json

import app.services.operations.scheduler as scheduler_module

from app.constants import (
    BATCH_PROBE_CONCURRENCY,
    BATCH_PROBE_LIMIT,
    BATCH_PROBE_TIMEOUT,
    CHANNEL_PRIORITY_INTERACTIVE,
)
from app.schemas import (
    SiteCreate, SitePatch, BatchCheckItem, BatchCheckResult, BatchCheckResponse,
    BatchAddItem, BatchAddResult, BatchAddResponse,
    SiteProbeResult, ProbeSitesBatchRequest, SiteHealthOut, SiteProbeLogEntry,
    SiteExportOut, SiteExportSite, SiteExportMapping,
    SiteImportIn, SiteImportResult,
)
from app.services.operations.channel import get_channel_limiter
from app.services.sources.health import probe as health_probe
from app.services.sites.site_urls import site_name_key, site_url_key
from app.services.catalog.category_links import refresh_site_remote_categories
from app.services.catalog.cache_events import (
    invalidate_category_caches,
    invalidate_hidden_caches,
)

router = APIRouter(prefix="/sites", tags=["sites"])
logger = logging.getLogger(__name__)

_SEM = asyncio.Semaphore(BATCH_PROBE_CONCURRENCY)


async def _persist_probe_log(
    site_id: int, ok: bool, error: str | None, latency_ms: int | None
) -> None:
    """把交互探测结果写入健康日志（独立 session；只记录，不触发自动禁用计数）。

    写日志失败不能影响探测响应/流式输出，异常收敛为 warning。
    """
    try:
        async with async_session_factory() as session:
            session.add(
                SiteProbeLog(
                    site_id=site_id,
                    ok=ok,
                    error=error,
                    response_time_ms=latency_ms,
                )
            )
            await session.commit()
    except Exception:
        logger.warning("写入站点探测日志失败 site_id=%d", site_id, exc_info=True)


@router.get("")
async def list_sites(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Site).order_by(Site.sort, Site.id))
    return result.scalars().all()


@router.post("")
async def create_site(site: SiteCreate, db: AsyncSession = Depends(get_db)):
    # 判重：API 地址按归一化 key 比较（http/https、末尾斜杠不算不同），
    # 名称先按完全一致、再按去掉图标/标点后的宽松 key 比较
    existing_sites = (await db.execute(select(Site))).scalars().all()
    if any(s.name == site.name for s in existing_sites):
        raise HTTPException(status_code=409, detail=f"站点名称已存在：{site.name}")
    new_key = site_url_key(site.base_url)
    new_name_key = site_name_key(site.name)
    for existing in existing_sites:
        if site_url_key(existing.base_url) == new_key:
            raise HTTPException(
                status_code=409,
                detail=f"该 API 地址已存在：{existing.name}",
            )
        if site_name_key(existing.name) == new_name_key:
            raise HTTPException(
                status_code=409,
                detail=f"站点名称与「{existing.name}」重复（忽略图标/符号）",
            )

    db_site = Site(**site.model_dump())
    db.add(db_site)
    await db.commit()
    await db.refresh(db_site)
    logger.info("site_created site_id=%d name=%s url=%s", db_site.id, site.name, site.base_url)

    # 自动触发智能匹配（高置信度直接保存）
    if db_site.enabled:
        await _sync_site_remote_categories(db_site, db)

    # 新站点启用时，后台触发全量刮削即时补全
    if db_site.enabled and scheduler_module.crawler:
        asyncio.create_task(
            scheduler_module.crawler.trigger_full_crawl(db_site.id)
        )

    return db_site


@router.post("/probe-batch")
async def probe_sites_batch(
    req: ProbeSitesBatchRequest,
    db: AsyncSession = Depends(get_db),
):
    """批量检测已有资源站连通性（NDJSON 流式，每站完成立即返回一行）。

    不传 site_ids 时检测全部站点；空站点集合返回空流。
    """
    site_ids = req.site_ids
    if site_ids:
        result = await db.execute(select(Site).where(Site.id.in_(site_ids)))
    else:
        result = await db.execute(select(Site))
    # 查询后立即记录普通值，流式生成器里不使用请求 db session
    site_infos = [(s.id, s.name, s.base_url) for s in result.scalars().all()]
    logger.info("probe_sites_batch count=%d", len(site_infos))
    return StreamingResponse(
        _probe_batch_stream(site_infos),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache",
            "Content-Encoding": "identity",
            "X-Accel-Buffering": "no",
        },
    )


async def _probe_one_bounded(site_id: int, name: str, url: str) -> dict:
    """单站检测：信号量限流 + 有界总超时；异常隔离为 ok=false，取消继续抛出。

    无论 ok 与否都把结果写入健康日志（独立 session，不计入自动禁用），
    持久化失败不影响流式输出。
    """
    try:
        async with _SEM:
            r = await asyncio.wait_for(
                health_probe(
                    site_id=site_id, base_url=url, name=name,
                    max_attempts=1,
                ),
                timeout=BATCH_PROBE_TIMEOUT,
            )
        payload = SiteProbeResult(
            site_id=site_id, site_name=name, url=url,
            ok=r.ok, latency_ms=r.latency_ms, error=r.error,
        ).model_dump()
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        payload = SiteProbeResult(
            site_id=site_id, site_name=name, url=url,
            ok=False, latency_ms=None, error="检测超时",
        ).model_dump()
    except Exception:
        logger.exception("site_probe_failed site_id=%d name=%s", site_id, name)
        payload = SiteProbeResult(
            site_id=site_id, site_name=name, url=url,
            ok=False, latency_ms=None, error="检测失败",
        ).model_dump()
    await _persist_probe_log(
        site_id, payload["ok"], payload["error"], payload["latency_ms"]
    )
    return payload


async def _probe_batch_stream(site_infos: list[tuple[int, str, str]]):
    """按完成顺序逐站 yield 一行 NDJSON；清理时取消并等待未完成任务。"""

    async def _line(info: tuple[int, str, str]) -> str:
        payload = await _probe_one_bounded(*info)
        return json.dumps(payload, ensure_ascii=False) + "\n"

    tasks = [asyncio.create_task(_line(info)) for info in site_infos]
    try:
        for future in asyncio.as_completed(tasks):
            yield await future
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


@router.patch("/{site_id}")
async def update_site(site_id: int, patch: SitePatch, db: AsyncSession = Depends(get_db)):
    db_site = await db.get(Site, site_id)
    if not db_site:
        raise site_not_found(site_id)

    was_enabled = db_site.enabled
    for key, value in patch.model_dump(exclude_unset=True).items():
        setattr(db_site, key, value)
    await db.commit()
    await db.refresh(db_site)

    if "enabled" in patch.model_fields_set:
        from app.api.videos import (
            invalidate_category_filter_cache,
            invalidate_hidden_video_cache,
        )

        invalidate_hidden_video_cache()
        invalidate_category_filter_cache()
        # 统计与分类过滤缓存都依赖站点启用状态
        invalidate_hidden_caches()
        invalidate_category_caches()

    # 站点从禁用变为启用时，后台触发全量刮削即时补全
    if db_site.enabled and not was_enabled and scheduler_module.crawler:
        asyncio.create_task(
            scheduler_module.crawler.trigger_full_crawl(db_site.id)
        )

    return db_site


@router.delete("/{site_id}")
async def delete_site(site_id: int, db: AsyncSession = Depends(get_db)):
    from app.services.sites.site_deleter import delete_site_background

    db_site = await db.get(Site, site_id)
    if not db_site:
        raise site_not_found(site_id)

    # 标记为删除中并立即返回，实际删除在后台执行
    asyncio.create_task(delete_site_background(site_id, db_site.name))
    logger.info("site_delete_scheduled site_id=%d name=%s", site_id, db_site.name)
    return {"ok": True, "site_id": site_id, "status": "running"}


@router.post("/{site_id}/probe")
async def probe_site(site_id: int, db: AsyncSession = Depends(get_db)):
    db_site = await db.get(Site, site_id)
    if not db_site:
        raise site_not_found(site_id)
    result = await health_probe(
        site_id=db_site.id,
        base_url=db_site.base_url,
        name=db_site.name,
    )
    logger.info("site_probe site_id=%d name=%s ok=%s", db_site.id, db_site.name, result.ok)
    # 无论 ok 与否都写入健康日志（只记录，不触发自动禁用计数）
    await _persist_probe_log(db_site.id, result.ok, result.error, result.latency_ms)
    return result


@router.get("/{site_id}/health", response_model=SiteHealthOut)
async def get_site_health(site_id: int, db: AsyncSession = Depends(get_db)):
    """获取站点健康视图：最近探测日志与 24 小时可用率。"""
    db_site = await db.get(Site, site_id)
    if not db_site:
        raise site_not_found(site_id)

    # 最近 50 条探测日志
    logs_result = await db.execute(
        select(SiteProbeLog)
        .where(SiteProbeLog.site_id == site_id)
        .order_by(desc(SiteProbeLog.created_at))
        .limit(50)
    )
    logs = logs_result.scalars().all()

    # 24 小时内可用率
    since_24h = _utcnow() - timedelta(hours=24)
    agg_result = await db.execute(
        select(
            func.count(SiteProbeLog.id).label("total"),
            func.coalesce(
                func.sum(cast(SiteProbeLog.ok, Integer)), 0
            ).label("ok_count"),
        )
        .where(
            SiteProbeLog.site_id == site_id,
            SiteProbeLog.created_at >= since_24h,
        )
    )
    row = agg_result.one_or_none()
    availability = 0.0
    if row and row.total and row.total > 0:
        availability = round(row.ok_count / row.total * 100, 1)

    def _to_entry(log: SiteProbeLog) -> SiteProbeLogEntry:
        return SiteProbeLogEntry(
            id=log.id,
            site_id=log.site_id,
            ok=log.ok,
            error=log.error,
            latency_ms=log.response_time_ms,
            created_at=log.created_at.isoformat() if log.created_at else None,
        )

    return SiteHealthOut(
        site_id=db_site.id,
        site_name=db_site.name,
        enabled=db_site.enabled,
        auto_disabled_at=db_site.auto_disabled_at.isoformat() if db_site.auto_disabled_at else None,
        latest_probe=_to_entry(logs[0]) if logs else None,
        recent_logs=[_to_entry(log) for log in logs],
        availability_24h=availability,
    )


async def _sync_site_remote_categories(db_site: Site, db: AsyncSession) -> dict:
    """新增站点后拉取一次远程分类快照；失败不影响站点创建。"""
    try:
        stats = await refresh_site_remote_categories(db, db_site)
        logger.info(
            "site_remote_categories_synced site_id=%d name=%s stats=%s",
            db_site.id,
            db_site.name,
            stats,
        )
        return stats
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "site_remote_categories_sync_failed site_id=%d name=%s: %s",
            db_site.id,
            db_site.name,
            exc,
        )
        return {"added": 0, "updated": 0, "total": 0}


async def _check_one(
    item: BatchCheckItem, existing_url_keys: set[str]
) -> BatchCheckResult:
    """只做可达性检查，不写数据库；已存在的 URL 不重复探测。"""
    url = item.url.strip()
    if not url.startswith(("http://", "https://")):
        return BatchCheckResult(
            name=item.name,
            url=url,
            ok=False,
            latency_ms=None,
            error="URL 必须以 http:// 或 https:// 开头",
            exists=False,
        )

    if site_url_key(url) in existing_url_keys:
        return BatchCheckResult(
            name=item.name,
            url=url,
            ok=True,
            latency_ms=None,
            error=None,
            exists=True,
        )

    try:
        result = await asyncio.wait_for(
            health_probe(site_id=0, base_url=url, name=item.name, max_attempts=1),
            timeout=BATCH_PROBE_TIMEOUT,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        return BatchCheckResult(
            name=item.name,
            url=url,
            ok=False,
            latency_ms=None,
            error="检测超时",
            exists=False,
        )

    if not result.ok:
        return BatchCheckResult(
            name=item.name,
            url=url,
            ok=False,
            latency_ms=result.latency_ms,
            error=result.error,
            exists=False,
        )
    if not result.items:
        return BatchCheckResult(
            name=item.name,
            url=url,
            ok=False,
            latency_ms=result.latency_ms,
            error="接口返回空列表",
            exists=False,
        )
    return BatchCheckResult(
        name=item.name,
        url=url,
        ok=True,
        latency_ms=result.latency_ms,
        error=None,
        exists=False,
    )


@router.post("/batch-check", response_model=BatchCheckResponse)
async def batch_check(
    items: list[BatchCheckItem],
    db: AsyncSession = Depends(get_db),
):
    """批量做快速可达性检查，只返回结果，不创建站点、不写日志、不触发抓取。"""
    if len(items) > BATCH_PROBE_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"一次最多检测 {BATCH_PROBE_LIMIT} 个站点",
        )
    existing = (await db.execute(select(Site.base_url))).scalars().all()
    existing_url_keys = {site_url_key(url) for url in existing}

    async def _check_with_limit(item: BatchCheckItem) -> BatchCheckResult:
        async with _SEM:
            async with get_channel_limiter().slot(
                priority=CHANNEL_PRIORITY_INTERACTIVE, label="batch.check"
            ):
                return await _check_one(item, existing_url_keys)

    results = await asyncio.gather(*[_check_with_limit(item) for item in items])
    logger.info(
        "batch_check total=%d success=%d",
        len(items),
        sum(1 for r in results if r.ok and not r.exists),
    )
    return BatchCheckResponse(results=results)


@router.post("/batch-add", response_model=BatchAddResponse)
async def batch_add(
    items: list[BatchAddItem],
    db: AsyncSession = Depends(get_db),
):
    """添加用户在检测表格中确认的站点；URL 去重，名称不参与重复判断。"""
    if len(items) > BATCH_PROBE_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"一次最多添加 {BATCH_PROBE_LIMIT} 个站点",
        )

    existing_sites = (await db.execute(select(Site))).scalars().all()
    existing_url_keys = {site_url_key(s.base_url) for s in existing_sites}
    existing_names = {s.name for s in existing_sites}
    seen_urls: set[str] = set()
    new_sites: list[Site] = []
    created_indexes: dict[int, Site] = {}
    results: list[BatchAddResult] = []

    for index, item in enumerate(items):
        url = item.url.strip()
        if not url.startswith(("http://", "https://")):
            results.append(
                BatchAddResult(
                    name=item.name,
                    url=url,
                    ok=False,
                    error="URL 必须以 http:// 或 https:// 开头",
                )
            )
            continue

        url_key = site_url_key(url)
        if url_key in seen_urls:
            results.append(
                BatchAddResult(name=item.name, url=url, ok=False, error="重复提交")
            )
            continue
        if url_key in existing_url_keys:
            results.append(
                BatchAddResult(name=item.name, url=url, ok=False, error="已存在")
            )
            continue
        if item.name in existing_names:
            results.append(
                BatchAddResult(name=item.name, url=url, ok=False, error="名称已存在")
            )
            continue

        db_site = Site(name=item.name, base_url=url, enabled=True, sort=0)
        db.add(db_site)
        new_sites.append(db_site)
        created_indexes[index] = db_site
        existing_url_keys.add(url_key)
        seen_urls.add(url_key)
        existing_names.add(item.name)
        results.append(BatchAddResult(name=item.name, url=url, ok=True))

    if new_sites:
        await db.commit()
        for site in new_sites:
            await db.refresh(site)
        for index, site in created_indexes.items():
            results[index].site_id = site.id
        for site in new_sites:
            await _sync_site_remote_categories(site, db)
        await _submit_bootstrap(new_sites)

        try:
            from app.services.operations.maintenance import maintenance_coordinator

            results_payload = [r.model_dump() for r in results]

            async def _record(ctx):
                return {"details": {"results": results_payload}}

            await maintenance_coordinator.run(
                "site.discover", _record, trigger="manual"
            )
        except Exception:
            logger.exception("记录站点嗅探历史失败")

    logger.info(
        "batch_add total=%d added=%d skipped=%d",
        len(items),
        len(new_sites),
        len(items) - len(new_sites),
    )
    return BatchAddResponse(
        added=len(new_sites),
        skipped=len(items) - len(new_sites),
        results=results,
    )


async def _submit_bootstrap(new_sites: list[Site]) -> None:
    """为批量添加的新站提交 bootstrap，不再触发全局 crawl.full。

    新站初始化只处理本次新增站点，不持有全局操作锁；站点间并发由
    Crawler.run_bootstrap 控制（默认 2）。
    """
    if not new_sites:
        return
    if scheduler_module.crawler is None:
        logger.info("crawler 未运行，新站 bootstrap 留待启动后处理")
        return

    new_ids = [s.id for s in new_sites]

    async def _bootstrap(ctx, _ids: list[int] = new_ids):
        active = scheduler_module.crawler
        if active is None:
            return {"state": "skipped", "error": "刮削器未运行"}
        return await active.run_bootstrap(
            _ids,
            stop_event=ctx.cancel_event,
            progress=ctx.progress,
            job_id=ctx.job_id,
        )

    try:
        from app.services.operations.maintenance import maintenance_coordinator

        job = await maintenance_coordinator.submit(
            "site.bootstrap", _bootstrap, trigger="lifecycle"
        )
        if job.get("deduplicated"):
            logger.info(
                "新站 bootstrap 已存在活动任务 %s，本次 %d 个站点未重复提交",
                job["id"],
                len(new_ids),
            )
        else:
            logger.info(
                "新站 bootstrap 已提交 job=%s sites=%d", job["id"], len(new_ids)
            )
    except Exception:
        logger.exception("提交新站 bootstrap 失败")


@router.get("/export", response_model=SiteExportOut)
async def export_sites(db: AsyncSession = Depends(get_db)):
    """导出所有站点及其分类映射，用于迁移到其他环境。"""
    result = await db.execute(select(Site).order_by(Site.sort, Site.id))
    sites = result.scalars().all()

    exported_sites = []
    for site in sites:
        mappings_result = await db.execute(
            select(SiteCategoryMapping)
            .where(SiteCategoryMapping.site_id == site.id)
            .order_by(SiteCategoryMapping.remote_id)
        )
        mappings = mappings_result.scalars().all()
        exported_sites.append(SiteExportSite(
            name=site.name,
            base_url=site.base_url,
            enabled=site.enabled,
            sort=site.sort,
            categories=site.categories,
            mappings=[
                SiteExportMapping(
                    remote_id=m.remote_id,
                    remote_name=m.remote_name,
                    system_name=m.system_name,
                    enabled=m.enabled,
                )
                for m in mappings
            ],
        ))

    return SiteExportOut(
        exported_at=_utcnow().isoformat(),
        sites=exported_sites,
    )


@router.post("/import", response_model=SiteImportResult)
async def import_sites(req: SiteImportIn, db: AsyncSession = Depends(get_db)):
    """从导出的 JSON 导入站点及其分类映射。"""
    if req.mode not in {"skip", "overwrite"}:
        raise HTTPException(status_code=400, detail="mode 必须是 skip 或 overwrite")

    # 预加载现有站点用于去重
    existing_result = await db.execute(select(Site))
    existing_sites = existing_result.scalars().all()
    existing_by_name = {s.name: s for s in existing_sites}
    existing_by_url = {site_url_key(s.base_url): s for s in existing_sites}

    result = SiteImportResult()

    for item in req.sites:
        try:
            url_key = site_url_key(item.base_url)
            existing = existing_by_name.get(item.name) or existing_by_url.get(url_key)

            if existing and req.mode == "skip":
                result.skipped += 1
                continue

            if existing and req.mode == "overwrite":
                existing.name = item.name
                existing.base_url = item.base_url
                existing.enabled = item.enabled
                existing.sort = item.sort
                existing.categories = item.categories
                db_site = existing
                existing_by_url[url_key] = db_site
                # 删除旧映射，后续重建
                await db.execute(
                    delete(SiteCategoryMapping).where(
                        SiteCategoryMapping.site_id == db_site.id
                    )
                )
                result.updated += 1
            else:
                db_site = Site(
                    name=item.name,
                    base_url=item.base_url,
                    enabled=item.enabled,
                    sort=item.sort,
                    categories=item.categories,
                )
                db.add(db_site)
                await db.flush()
                await db.refresh(db_site)
                existing_by_name[db_site.name] = db_site
                existing_by_url[site_url_key(db_site.base_url)] = db_site
                result.created += 1

            # 重建分类映射
            if item.mappings:
                seen_remote_ids = set()
                for m in item.mappings:
                    if m.remote_id in seen_remote_ids:
                        continue
                    seen_remote_ids.add(m.remote_id)
                    db.add(SiteCategoryMapping(
                        site_id=db_site.id,
                        remote_id=m.remote_id,
                        remote_name=m.remote_name,
                        system_name=m.system_name,
                        enabled=m.enabled,
                    ))
        except Exception as exc:
            logger.exception("site_import_failed name=%s", item.name)
            result.errors.append(f"{item.name}: {exc}")

    await db.commit()
    logger.info(
        "sites_import created=%d updated=%d skipped=%d errors=%d",
        result.created, result.updated, result.skipped, len(result.errors),
    )
    return result
