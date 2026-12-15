"""刮削任务的状态、日志与统计快照。

从 crawler.py 抽出的「非抓取、非业务数据写入」状态职责：
- 取消信号（stop_event）与可中断等待
- 单页刮削内存日志（仅保留当天，最多 50 条）
- site_crawl_states 的每站点抓取进度持久化（旧 AppConfig crawler_state 一次性迁移）
- AppConfig key="crawler_stats" / "crawler_stats_history" 的统计缓存

只写状态类表/AppConfig；对 VideoCache 只做统计读取，业务数据写入在
crawler_persist.py。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timezone

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as insert_cls

from app.models import (
    AggregatedVideoV3,
    AppConfig,
    Site,
    SiteCrawlState,
    SiteRemoteCategory,
    VideoCache,
    _utcnow,
)

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int, dict], Awaitable[None]]


def stop_requested(stop_event: asyncio.Event | None) -> bool:
    return stop_event is not None and stop_event.is_set()


async def sleep_or_stop(stop_event: asyncio.Event | None, seconds: float) -> bool:
    """可被取消信号打断的等待；返回 True 表示等待期间收到了取消。"""
    if seconds <= 0:
        return stop_requested(stop_event)
    if stop_event is None:
        await asyncio.sleep(seconds)
        return False
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return False
    return True


async def add_log(
    logs: deque[dict],
    db_factory,
    *,
    site: Site,
    category: str | int | None,
    page: int,
    crawl_type: str,
    items_count: int,
    new_count: int,
    update_count: int,
    duration_ms: int,
) -> deque[dict]:
    """记录单页刮削日志，仅保留当天日志，最多 50 条。

    返回过滤后的新 deque：调用方需要把结果赋回实例属性（与旧实现一致）。
    """
    # 解析分类名称（远程分类快照）
    type_name = "全部"
    if category is not None:
        async with db_factory() as db:
            remote = (
                await db.execute(
                    select(SiteRemoteCategory.name).where(
                        SiteRemoteCategory.site_id == site.id,
                        SiteRemoteCategory.remote_id == str(category),
                    )
                )
            ).scalar_one_or_none()
            if remote:
                type_name = remote

    logs.append({
        "timestamp": _utcnow().isoformat(),
        "site_id": site.id,
        "site_name": site.name,
        "category": type_name,
        "page": page,
        "crawl_type": crawl_type,
        "items_count": items_count,
        "new_count": new_count,
        "update_count": update_count,
        "duration_ms": duration_ms,
    })

    # 仅保留当天日志（timestamp 为 naive UTC，按本地时区展示）
    today = date.today()
    return deque(
        [
            log
            for log in logs
            if (
                datetime.fromisoformat(log["timestamp"]).replace(tzinfo=timezone.utc)
                .astimezone().date() == today
            )
        ],
        maxlen=50,
    )


async def load_state(db_factory, key: str) -> dict:
    async with db_factory() as db:
        result = await db.execute(select(AppConfig).where(AppConfig.key == key))
        row = result.scalar_one_or_none()
        if row:
            return json.loads(row.value)
        return {}


async def save_state(db_factory, key: str, state: dict) -> None:
    async with db_factory() as db:
        stmt = insert_cls(AppConfig).values(
            key=key,
            value=json.dumps(state),
            updated_at=_utcnow(),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={
                "value": json.dumps(state),
                "updated_at": _utcnow(),
            },
        )
        await db.execute(stmt)
        await db.commit()


async def load_site_state(db_factory, site_id: int) -> dict:
    """只读取单个站点的抓取进度，避免每次检测都解析全局大 JSON。"""
    async with db_factory() as db:
        row = await db.get(SiteCrawlState, site_id)
        if row is None:
            return {}
        return {
            "status": row.status,
            "last_full_crawl": row.last_full_crawl,
            "last_incremental": row.last_incremental,
            "last_vod_time": row.last_vod_time,
            "categories": row.categories or {},
        }


async def save_site_state(db_factory, site_id: int, site_state: dict) -> None:
    """只写当前站点的一行状态（不再回写整张 crawler_state JSON）。"""
    now = _utcnow()
    values = {
        "site_id": site_id,
        "status": site_state.get("status"),
        "last_full_crawl": site_state.get("last_full_crawl"),
        "last_incremental": site_state.get("last_incremental"),
        "last_vod_time": site_state.get("last_vod_time"),
        "categories": site_state.get("categories") or {},
        "updated_at": now,
    }
    async with db_factory() as db:
        stmt = insert_cls(SiteCrawlState).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["site_id"],
            set_={
                key: value for key, value in values.items() if key != "site_id"
            },
        )
        await db.execute(stmt)
        await db.commit()


async def migrate_legacy_crawl_state(db_factory) -> int:
    """把旧版 AppConfig crawler_state（单 JSON）迁成每站点一行，并删除旧 key。"""
    async with db_factory() as db:
        row = await db.get(AppConfig, "crawler_state")
        if row is None or not row.value:
            return 0
        try:
            payload = json.loads(row.value)
        except (TypeError, ValueError):
            logger.warning("crawler_state 不是合法 JSON，跳过迁移")
            return 0

        existing_ids = set(
            (await db.execute(select(Site.id))).scalars().all()
        )
        migrated = 0
        now = _utcnow()
        for site_key, state in (payload.get("sites") or {}).items():
            try:
                site_id = int(site_key)
            except (TypeError, ValueError):
                continue
            if site_id not in existing_ids or not isinstance(state, dict):
                continue
            values = {
                "site_id": site_id,
                "status": state.get("status"),
                "last_full_crawl": state.get("last_full_crawl"),
                "last_incremental": state.get("last_incremental"),
                "last_vod_time": state.get("last_vod_time"),
                "categories": state.get("categories") or {},
                "updated_at": now,
            }
            stmt = insert_cls(SiteCrawlState).values(**values)
            stmt = stmt.on_conflict_do_update(
                index_elements=["site_id"],
                set_={
                    key: value for key, value in values.items() if key != "site_id"
                },
            )
            await db.execute(stmt)
            migrated += 1

        await db.delete(row)
        await db.commit()
        if migrated:
            logger.info("已迁移 %d 个站点的抓取进度到 site_crawl_states", migrated)
        return migrated


async def update_stats_cache(db_factory, stats_key: str, *, force: bool = False) -> None:
    """将统计结果预计算并写入 AppConfig，供看板 O(1) 读取。

    控制策略：
    - 默认每 15 分钟最多计算一次，避免频繁查询
    - 每次计算时追加一个历史快照到 crawler_stats_history
    """
    async with db_factory() as db:
        # --- 15 分钟间隔控制 ---
        MIN_INTERVAL_SECONDS = 15 * 60
        if not force:
            cache_result = await db.execute(
                select(AppConfig).where(AppConfig.key == stats_key)
            )
            cache_row = cache_result.scalar_one_or_none()
            if cache_row:
                try:
                    old = json.loads(cache_row.value)
                    computed_at = old.get("computed_at")
                    if computed_at:
                        last = datetime.fromisoformat(computed_at)
                        if last.tzinfo is not None:
                            last = last.replace(tzinfo=None)
                        if (_utcnow() - last).total_seconds() < MIN_INTERVAL_SECONDS:
                            return  # 不到 15 分钟，跳过
                except (json.JSONDecodeError, ValueError):
                    pass

        # 站点分组统计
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
        site_map = {}
        if site_ids:
            sites_result = await db.execute(
                select(Site.id, Site.name, Site.enabled).where(Site.id.in_(site_ids))
            )
            site_map = {sid: (name, bool(enabled)) for sid, name, enabled in sites_result.all()}

        by_site = []
        for r in site_rows:
            missing = r.cnt - int(r.detail_cnt or 0)
            failed = min(missing, int(r.failed_cnt or 0))
            by_site.append(
                {
                    "site_id": r.site_id,
                    "site_name": site_map.get(
                        r.site_id, (f"站点 {r.site_id}", False)
                    )[0],
                    "enabled": site_map.get(r.site_id, (None, False))[1],
                    "count": r.cnt,
                    "with_detail": int(r.detail_cnt or 0),
                    "without_detail": missing,
                    "pending_detail": missing - failed,
                    "upstream_failed": failed,
                }
            )

        # 全局统计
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

        # 聚合后视频数
        aggregated_count_result = await db.execute(
            select(func.count()).select_from(AggregatedVideoV3)
        )
        aggregated_count = aggregated_count_result.scalar_one() or 0

        total = global_row.total or 0
        with_detail = int(global_row.with_detail or 0)
        without_detail_all = total - with_detail
        # 禁用站点不会再被补全：全局“未补全”只统计启用站点；
        # 禁用站点遗留单独给出，避免看板把永远不会执行的数据算成待办。
        disabled_without_detail = sum(
            int(item["without_detail"]) for item in by_site if not item["enabled"]
        )
        without_detail = max(0, without_detail_all - disabled_without_detail)
        upstream_failed = sum(
            int(item["upstream_failed"]) for item in by_site if item["enabled"]
        )
        pending_detail = max(0, without_detail - upstream_failed)

        stats = {
            "total": total,
            "by_site": by_site,
            "with_detail": with_detail,
            "without_detail": without_detail,
            "pending_detail": pending_detail,
            "upstream_failed": upstream_failed,
            "disabled_without_detail": disabled_without_detail,
            "aggregated_count": aggregated_count,
            "last_updated_at": global_row.last_updated,
            "computed_at": _utcnow().isoformat(),
        }

        # --- 保存当前 stats ---
        stmt = insert_cls(AppConfig).values(
            key=stats_key,
            value=json.dumps(stats),
            updated_at=_utcnow(),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={
                "value": json.dumps(stats),
                "updated_at": _utcnow(),
            },
        )
        await db.execute(stmt)

        # --- 保存历史快照（同一事务） ---
        await append_history_snapshot(
            db, global_row.total or 0, int(global_row.with_detail or 0)
        )

        await db.commit()


async def append_history_snapshot(db, total: int, with_detail: int) -> None:
    """向 crawler_stats_history 追加一个快照，保留最近 30 天。

    每个快照：{ts: ISO时间, total: 总刮削数, with_detail: 已补全数}
    每天最多 96 个点（15 分钟间隔），30 天 ≈ 2880 条记录。
    """
    HISTORY_KEY = "crawler_stats_history"
    MAX_HISTORY_DAYS = 30
    MAX_POINTS = MAX_HISTORY_DAYS * 24 * 4  # 30天 * 每天96个点

    now_iso = _utcnow().isoformat()
    new_point = {"ts": now_iso, "total": total, "with_detail": with_detail}

    # 读取现有历史
    result = await db.execute(
        select(AppConfig).where(AppConfig.key == HISTORY_KEY)
    )
    row = result.scalar_one_or_none()
    history = []
    if row:
        try:
            history = json.loads(row.value)
            if not isinstance(history, list):
                history = []
        except json.JSONDecodeError:
            history = []

    # 追加新点，去重（同一天同一小时只保留最新的，避免重复计算）
    # 简单策略：直接追加，然后按时间排序截断
    history.append(new_point)
    history.sort(key=lambda x: x["ts"])

    # 截断：只保留最近 MAX_POINTS 条
    if len(history) > MAX_POINTS:
        history = history[-MAX_POINTS:]

    stmt = insert_cls(AppConfig).values(
        key=HISTORY_KEY,
        value=json.dumps(history),
        updated_at=_utcnow(),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"],
        set_={
            "value": json.dumps(history),
            "updated_at": _utcnow(),
        },
    )
    await db.execute(stmt)
    # commit 由调用方 update_stats_cache 统一执行
