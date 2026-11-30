"""视频刮削状态、统计与手动触发 API。"""
import logging

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import async_session_factory, get_db
from app.errors import crawler_not_running
from app.models import (
    _utcnow,
    AggregatedVideo as AggregatedVideoMV,
    AggregatedVideoV3,
    AppConfig,
    Site,
    VideoCache,
)
from app.schemas import (
    CrawlerLog,
    CrawlerLogsResponse,
    CrawlerStatsResponse,
    FillStatus,
    FillVideolistRequest,
    FillVideolistResponse,
    SiteStat,
)
from app.services.ingest.fill_status import fill_status_tracker
import app.services.operations.scheduler as scheduler_module

router = APIRouter(prefix="/videos", tags=["videos"])
logger = logging.getLogger(__name__)


@router.get("/crawler/status")
async def crawler_status():
    """返回刮削器当前状态。"""
    if scheduler_module.crawler is None:
        return {"running": False, "sites": {}}
    return scheduler_module.crawler.get_status()


# ------------------------------------------------------------------
# 手动触发全量/增量更新 API
# ------------------------------------------------------------------

@router.post("/crawler/full")
async def trigger_full():
    """手动触发所有站点的全量刮削（统一维护任务，返回真实 job_id）。"""
    if scheduler_module.crawler is None:
        raise crawler_not_running()
    from app.services.operations.maintenance import maintenance_coordinator

    crawler = scheduler_module.crawler

    async def _handler(ctx):
        return await crawler.run_full_crawl(
            stop_event=ctx.cancel_event,
            progress=ctx.progress,
            job_id=ctx.job_id,
        )

    job = await maintenance_coordinator.submit(
        "crawl.full", _handler, trigger="manual"
    )
    started = not job.get("deduplicated", False)
    message = "全量刮削已启动" if started else "已有全量刮削任务在进行，未重复启动"
    return {
        "message": message,
        "started": started,
        "job_id": job["id"],
        "state": job["state"],
        "site_id": None,
    }


@router.post("/crawler/incremental/{site_id}")
async def trigger_incremental(site_id: int):
    """手动触发指定站点的增量更新（统一维护任务，返回真实 job_id）。"""
    if scheduler_module.crawler is None:
        raise crawler_not_running()
    from app.services.operations.maintenance import maintenance_coordinator

    crawler = scheduler_module.crawler

    async def _handler(ctx):
        return await crawler.run_incremental(
            site_id,
            stop_event=ctx.cancel_event,
            progress=ctx.progress,
            job_id=ctx.job_id,
        )

    job = await maintenance_coordinator.submit(
        "crawl.incremental", _handler, trigger="manual", site_id=site_id
    )
    started = not job.get("deduplicated", False)
    message = (
        f"站点 {site_id} 增量更新已启动"
        if started
        else f"站点 {site_id} 已有增量任务在进行，未重复启动"
    )
    return {
        "message": message,
        "started": started,
        "job_id": job["id"],
        "state": job["state"],
        "site_id": site_id,
    }


@router.post("/crawler/fill-videolist")
async def fill_videolist(
    req: FillVideolistRequest,
) -> FillVideolistResponse:
    """按站点分组批量补全缺失的 videolist 详情。

    提交为统一维护任务 detail.fill（持久化 job，可取消、重启可恢复），
    立即返回任务是否真正启动；进度用 status 接口轮询。
    已有任务在途或全局操作被占用时返回 started=false 与当前状态，
    前端不得据此误认为任务已结束。
    """
    if scheduler_module.crawler is None:
        raise crawler_not_running()
    from app.services.operations.maintenance import maintenance_coordinator

    site_id = req.site_id
    crawler = scheduler_module.crawler

    # 同步预检（与 try_start_fill 同一组闸门 + 协调器活动任务）：
    # 忙时诚实返回 started=false，不让协调器跑一个注定 skipped 的空任务
    if (
        crawler.fill_in_progress()
        or maintenance_coordinator.find_active("detail.fill") is not None
    ):
        return FillVideolistResponse(
            message="已有补全任务或全局操作正在进行，未重复启动",
            site_id=site_id,
            started=False,
            status=FillStatus(**fill_status_tracker.snapshot()),
        )

    async def _handler(ctx):
        return await crawler.run_fill_job(
            site_id,
            cancel_event=ctx.cancel_event,
            progress=ctx.progress,
            job_id=ctx.job_id,
        )

    job = await maintenance_coordinator.submit(
        "detail.fill", _handler, trigger="manual", site_id=site_id
    )
    started = not job.get("deduplicated", False)
    if started:
        message = (
            f"站点 {site_id} 补全任务已启动"
            if site_id is not None
            else "全站 videolist 补全任务已启动"
        )
    else:
        message = "已有补全任务或全局操作正在进行，未重复启动"
    status = FillStatus(**fill_status_tracker.snapshot())
    if started and status.state != "running":
        status = FillStatus(state="running", started_at=job["created_at"])
    return FillVideolistResponse(
        message=message,
        site_id=site_id,
        started=started,
        status=status,
    )


@router.get("/crawler/fill-videolist/status")
async def fill_videolist_status() -> FillStatus:
    """兼容旧状态接口；排队中的统一任务也映射为 running。"""
    await fill_status_tracker.ensure_loaded(async_session_factory)
    status = FillStatus(**fill_status_tracker.snapshot())
    if status.state != "running":
        from app.services.operations.maintenance import maintenance_coordinator

        active = maintenance_coordinator.find_active("detail.fill")
        if active is not None:
            return FillStatus(
                state="running",
                started_at=active["started_at"] or active["created_at"],
            )
    return status


async def _get_aggregated_count(db: AsyncSession) -> int:
    """获取聚合后视频数。优先查 aggregated_videos 表，不存在则回退到 mv_aggregated_videos 物化视图。"""
    try:
        result = await db.execute(select(func.count()).select_from(AggregatedVideoV3))
        count = result.scalar_one() or 0
        if count:
            return count
    except Exception:
        pass
    try:
        result = await db.execute(select(func.count()).select_from(AggregatedVideoMV))
        return result.scalar_one() or 0
    except Exception as exc:
        logger.warning("读取聚合视图数量失败: %s", exc)
        return 0


# ------------------------------------------------------------------
# 刮削统计 API
# ------------------------------------------------------------------

@router.get("/crawler/stats")
async def crawler_stats(db: AsyncSession = Depends(get_db)) -> CrawlerStatsResponse:
    """返回刮削统计数据。优先读预计算缓存（O(1)），缓存不存在则实时计算。"""
    import json


    STATS_KEY = "crawler_stats"

    # 1. 先读预计算缓存
    cache_result = await db.execute(
        select(AppConfig).where(AppConfig.key == STATS_KEY)
    )
    cache_row = cache_result.scalar_one_or_none()
    if cache_row:
        try:
            data = json.loads(cache_row.value)
            by_site_raw = data.get("by_site", [])
            by_site = [
                SiteStat(
                    site_id=s["site_id"],
                    site_name=s["site_name"],
                    enabled=s.get("enabled", True),
                    count=s["count"],
                    with_detail=s["with_detail"],
                    without_detail=s.get("without_detail", s["count"] - s["with_detail"]),
                    pending_detail=s.get(
                        "pending_detail",
                        s.get("without_detail", s["count"] - s["with_detail"]),
                    ),
                    upstream_failed=s.get("upstream_failed", 0),
                )
                for s in by_site_raw
            ]

            # 读取历史趋势数据
            history_result = await db.execute(
                select(AppConfig).where(AppConfig.key == "crawler_stats_history")
            )
            history_row = history_result.scalar_one_or_none()
            history = []
            if history_row:
                try:
                    history_raw = json.loads(history_row.value)
                    if isinstance(history_raw, list):
                        history = [
                            {"ts": h["ts"], "total": h["total"], "with_detail": h["with_detail"]}
                            for h in history_raw
                        ]
                except (json.JSONDecodeError, KeyError):
                    pass

            # 旧缓存可能缺少 aggregated_count，实时补一次（COUNT 很快）
            aggregated_count = data.get("aggregated_count", 0)
            if not aggregated_count:
                aggregated_count = await _get_aggregated_count(db)

            return CrawlerStatsResponse(
                total=data.get("total", 0),
                by_site=by_site,
                with_detail=data.get("with_detail", 0),
                without_detail=data.get(
                    "without_detail", data.get("total", 0) - data.get("with_detail", 0)
                ),
                pending_detail=data.get("pending_detail", data.get("without_detail", 0)),
                upstream_failed=data.get("upstream_failed", 0),
                disabled_without_detail=data.get("disabled_without_detail", 0),
                aggregated_count=aggregated_count,
                last_updated_at=data.get("last_updated_at"),
                history=history,
                computed_at=data.get("computed_at"),
            )
        except (json.JSONDecodeError, KeyError):
            pass  # 缓存损坏，fallback 到实时查询

    # 2. Fallback：实时计算（首次或缓存损坏时）
    from sqlalchemy import case, func

    site_result = await db.execute(
        select(
            VideoCache.site_id,
            func.count().label("cnt"),
            func.sum(case((VideoCache.has_detail.is_(True), 1), else_=0)).label(
                "detail_cnt"
            ),
            func.sum(
                case(
                    (
                        (VideoCache.has_detail.is_(False))
                        & (VideoCache.detail_error.isnot(None)),
                        1,
                    ),
                    else_=0,
                )
            ).label("failed_cnt"),
        )
        .group_by(VideoCache.site_id)
    )
    site_rows = site_result.all()

    site_ids = [r.site_id for r in site_rows]
    site_map: dict[int, tuple[str, bool]] = {}
    if site_ids:
        sites_result = await db.execute(
            select(Site.id, Site.name, Site.enabled).where(Site.id.in_(site_ids))
        )
        site_map = {sid: (name, bool(enabled)) for sid, name, enabled in sites_result.all()}

    by_site = [
        SiteStat(
            site_id=r.site_id,
            site_name=site_map.get(r.site_id, (f"站点 {r.site_id}", False))[0],
            enabled=site_map.get(r.site_id, (None, False))[1],
            count=r.cnt,
            with_detail=int(r.detail_cnt or 0),
            without_detail=r.cnt - int(r.detail_cnt or 0),
            pending_detail=max(
                0,
                (r.cnt - int(r.detail_cnt or 0)) - int(r.failed_cnt or 0),
            ),
            upstream_failed=min(
                r.cnt - int(r.detail_cnt or 0), int(r.failed_cnt or 0)
            ),
        )
        for r in site_rows
    ]

    global_result = await db.execute(
        select(
            func.count().label("total"),
            func.sum(case((VideoCache.has_detail.is_(True), 1), else_=0)).label(
                "with_detail"
            ),
            func.max(VideoCache.source_updated_at).label("last_updated"),
        ).select_from(VideoCache)
    )
    global_row = global_result.one()

    aggregated_count = await _get_aggregated_count(db)

    total = global_row.total or 0
    with_detail = int(global_row.with_detail or 0)
    disabled_without_detail = sum(
        item.without_detail for item in by_site if not item.enabled
    )
    without_detail = max(0, (total - with_detail) - disabled_without_detail)
    upstream_failed = sum(
        item.upstream_failed for item in by_site if item.enabled
    )
    pending_detail = max(0, without_detail - upstream_failed)

    # fallback 时也尝试读取历史数据
    history_result = await db.execute(
        select(AppConfig).where(AppConfig.key == "crawler_stats_history")
    )
    history_row = history_result.scalar_one_or_none()
    history = []
    if history_row:
        try:
            history_raw = json.loads(history_row.value)
            if isinstance(history_raw, list):
                history = [
                    {"ts": h["ts"], "total": h["total"], "with_detail": h["with_detail"]}
                    for h in history_raw
                ]
        except (json.JSONDecodeError, KeyError):
            pass

    return CrawlerStatsResponse(
        total=total,
        by_site=by_site,
        with_detail=with_detail,
        without_detail=without_detail,
        pending_detail=pending_detail,
        upstream_failed=upstream_failed,
        disabled_without_detail=disabled_without_detail,
        aggregated_count=aggregated_count,
        last_updated_at=global_row.last_updated,
        history=history,
        computed_at=_utcnow().isoformat(),
    )


# ------------------------------------------------------------------
# 刮削日志 API
# ------------------------------------------------------------------

@router.get("/crawler/logs")
async def crawler_logs() -> CrawlerLogsResponse:
    """返回当天刮削日志（最多 50 条）。"""
    if scheduler_module.crawler is None:
        return CrawlerLogsResponse(logs=[])
    raw_logs = scheduler_module.crawler.get_logs()
    logs = [CrawlerLog(**log) for log in raw_logs]
    return CrawlerLogsResponse(logs=logs)
