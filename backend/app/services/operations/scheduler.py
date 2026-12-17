"""后台调度器：站点维护（健康 + 更新检测共享一次探测）+ 自动刮削 + 每日补全。

统一的站点维护循环取代了早期独立的 _probe_loop 与 _check_update_loop：
- 健康检测默认每 10 分钟一次；内容更新检测首次约 30 秒、基础间隔 5 分钟，
  未命中指数退避到 60 分钟；播放保护期间退让。
- 同一站点同一轮中健康与更新检测共享一次 health.probe 的 items，
  不做第二次网络请求；健康写 SiteProbeLog + 自动禁用/恢复，
  更新检测结果交给 crawler.check_list_items，命中则入单 worker 刮削队列。
- 网络/解析失败记 last_check_status='error' 并按基础间隔重试，
  绝不按 unchanged 进入 miss 退避。
- next_health_at/next_check_at/last_check_status 持久化到
  site_maintenance_states（每站点一行，按到期时间查询），重启后恢复。
- 增量刮削与每日补全都通过 maintenance 协调器提交（trigger=scheduled/startup），
  不再使用内存 fire-and-forget。
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as insert_cls

from app.config import settings
from app.constants import (
    BATCH_PROBE_CONCURRENCY,
    BATCH_PROBE_TIMEOUT,
    CHANNEL_PRIORITY_SCHEDULED,
    CHECK_JITTER_SECONDS,
    CRAWLER_FILL_VIDEOLIST_HOUR,
    CRAWLER_FILL_VIDEOLIST_MINUTE,
    CRAWLER_INCREMENTAL_WORKERS,
    CRAWLER_QUEUE_CLAIM_STALE_SECONDS,
    CRAWLER_QUEUE_POLL_SECONDS,
    CRAWLER_QUEUE_RETRY_SECONDS,
    MAINTENANCE_HISTORY_PRUNE_INTERVAL_SECONDS,
    PROBE_JITTER_SECONDS,
)
from app.db import async_session_factory
from app.models import (
    AppConfig,
    PendingCrawlSite,
    Site,
    SiteHealthCounter,
    SiteMaintenanceState,
    SiteProbeLog,
    _utcnow,
)
from app.services.playback import playback_guard
from app.services.catalog.aggregator import is_operation_in_progress
from app.services.catalog.cache_events import invalidate_hidden_caches
from app.services.ingest.crawler import Crawler
from app.services.sources.health import ProbeResult, probe
from app.services.operations.channel import get_channel_limiter
from app.services.operations.maintenance import maintenance_coordinator
from app.services.shared.notify_sender import Event, notify_sender

logger = logging.getLogger(__name__)
PROBE_INTERVAL = settings.probe_interval  # 站点健康检测间隔（秒）
PROBE_LOG_RETENTION_DAYS = 1  # 探测日志保留 1 天
FAIL_THRESHOLD = settings.fail_threshold  # 连续失败 N 次自动禁用
RECOVER_THRESHOLD = settings.recover_threshold  # 连续成功 N 次自动恢复

# --- 自适应更新检测配置 ---
CHECK_BASE_INTERVAL = settings.check_base_interval  # 基础检测间隔（秒）
CHECK_MAX_INTERVAL = settings.check_max_interval  # 最大检测间隔（秒）
CHECK_MISS_BACKOFF = 2  # 未命中时间隔乘数
CHECK_FIRST_DELAY = 30  # 启动后首次更新检测延迟（秒）
CHECK_LOOP_TICK = 60  # 维护循环 tick（秒）
_next_history_prune_at = time.monotonic() + MAINTENANCE_HISTORY_PRUNE_INTERVAL_SECONDS

FILL_STARTUP_DELAY = 60  # 启动后首次计算补全时间前的延迟（秒），避免启动风暴

# 旧版 AppConfig 中持久化维护调度状态的 key（仅用于一次性迁入新表）
SCHEDULE_STATE_KEY = "site_maintenance_schedule"

# 全局 crawler 实例（供外部查询状态）
crawler: Crawler | None = None


async def _get_health_counter(db, site_id: int) -> SiteHealthCounter:
    """获取或创建站点健康计数器。"""
    # 注意 site_id 是唯一键不是主键：按实际主键 get 会取到/撞到别的站点。
    # 用 INSERT ... ON CONFLICT DO NOTHING 兼容并发探测（调度器 + 手动探活）。
    stmt = insert_cls(SiteHealthCounter).values(
        site_id=site_id,
        failure_count=0,
        recovery_count=0,
        updated_at=_utcnow(),
    )
    stmt = stmt.on_conflict_do_nothing(index_elements=["site_id"])
    await db.execute(stmt)
    counter = (
        await db.execute(
            select(SiteHealthCounter).where(SiteHealthCounter.site_id == site_id)
        )
    ).scalar_one()
    return counter


async def _increment_failure_count(db, site_id: int) -> int:
    """增加失败计数，返回当前值。"""
    counter = await _get_health_counter(db, site_id)
    counter.failure_count += 1
    counter.recovery_count = 0  # 重置恢复计数
    await db.commit()
    return counter.failure_count


async def _increment_recovery_count(db, site_id: int) -> int:
    """增加恢复计数，返回当前值。"""
    counter = await _get_health_counter(db, site_id)
    counter.recovery_count += 1
    await db.commit()
    return counter.recovery_count


async def _reset_failure_count(db, site_id: int) -> None:
    """重置失败计数。"""
    counter = (
        await db.execute(
            select(SiteHealthCounter).where(SiteHealthCounter.site_id == site_id)
        )
    ).scalar_one_or_none()
    if counter:
        counter.failure_count = 0
        await db.commit()


async def _reset_recovery_count(db, site_id: int) -> None:
    """重置恢复计数。"""
    counter = (
        await db.execute(
            select(SiteHealthCounter).where(SiteHealthCounter.site_id == site_id)
        )
    ).scalar_one_or_none()
    if counter:
        counter.recovery_count = 0
        await db.commit()


async def init_scheduler() -> asyncio.Task:
    """启动调度器任务，返回 task 以便 lifespan 取消。"""
    logger.info("调度器已启动")
    return asyncio.create_task(_master_loop())


async def _master_loop() -> None:
    """主调度循环：站点维护 + 刮削 worker + 每日补全；启动全量经协调器提交。"""
    global crawler

    crawler = Crawler(async_session_factory)

    # 启动全量刮削走统一协调器（trigger=startup）：与手动全量共享去重键，
    # 重启中断也能被 recover_interrupted 正确标记
    async def _startup_full_crawl_handler(ctx) -> dict:
        if crawler is None:
            return {"state": "skipped", "error": "刮削器尚未启动"}
        return await crawler.start(
            stop_event=ctx.cancel_event,
            progress=ctx.progress,
            job_id=ctx.job_id,
        )

    try:
        await maintenance_coordinator.submit(
            "crawl.full", _startup_full_crawl_handler, trigger="startup"
        )
    except Exception:
        logger.exception("启动全量刮削任务提交失败")

    maintenance_task = asyncio.create_task(_site_maintenance_loop())
    await _reset_stale_crawl_claims()
    worker_tasks = [
        asyncio.create_task(_crawl_worker_loop(index))
        for index in range(CRAWLER_INCREMENTAL_WORKERS)
    ]
    fill_task = asyncio.create_task(_fill_videolist_loop())

    try:
        await asyncio.gather(maintenance_task, *worker_tasks, fill_task)
    finally:
        if crawler:
            await crawler.stop()


# ------------------------------------------------------------------
# 统一站点维护循环（健康 + 更新检测共享一次探测）
# ------------------------------------------------------------------

async def _site_maintenance_loop() -> None:
    """站点维护循环：每 tick 只查找到期的站点并处理。"""
    global _next_history_prune_at
    while True:
        try:
            await _tick_site_maintenance()
        except Exception:
            logger.exception("站点维护循环异常")
        try:
            if time.monotonic() >= _next_history_prune_at:
                await maintenance_coordinator.prune_history()
                _next_history_prune_at = (
                    time.monotonic() + MAINTENANCE_HISTORY_PRUNE_INTERVAL_SECONDS
                )
        except Exception:
            logger.exception("维护任务历史裁剪异常")
        await asyncio.sleep(CHECK_LOOP_TICK)


def _jitter(seconds: float) -> float:
    return random.uniform(0.0, max(seconds, 0.0))


def _state_to_dict(state: SiteMaintenanceState) -> dict:
    return {
        "next_health_at": state.next_health_at,
        "next_check_at": state.next_check_at,
        "interval": state.interval,
        "miss_count": state.miss_count or 0,
        "last_check_status": state.last_check_status,
        "last_error": state.last_error,
    }


async def _init_missing_maintenance_states(session, now: float) -> None:
    """给还没有调度状态行的站点建行，到期时间加 jitter，避免全站同刻开跑。"""
    missing_ids = (
        await session.execute(
            select(Site.id)
            .outerjoin(SiteMaintenanceState, SiteMaintenanceState.site_id == Site.id)
            .where(SiteMaintenanceState.site_id.is_(None))
        )
    ).scalars().all()
    for site_id in missing_ids:
        session.add(
            SiteMaintenanceState(
                site_id=site_id,
                next_health_at=now + _jitter(PROBE_JITTER_SECONDS),
                next_check_at=now + CHECK_FIRST_DELAY + _jitter(CHECK_JITTER_SECONDS),
                miss_count=0,
            )
        )
    if missing_ids:
        await session.commit()


async def _tick_site_maintenance(force: bool = False) -> None:
    """单次 tick：只查询到期站点做一次共享探测，分流健康与更新处理。

    force=True 时无视到期时间，对所有站点执行健康检测（兼容旧 _probe_all_sites）。
    """
    now = time.time()
    async with async_session_factory() as session:
        await _init_missing_maintenance_states(session, now)
        # 首次更新检测延迟到约 30 秒后，避免建行后下一 tick 立刻抓取
        if not force:
            init_rows = (
                await session.execute(
                    select(SiteMaintenanceState).where(
                        SiteMaintenanceState.next_check_at.is_(None)
                    )
                )
            ).scalars().all()
            for state in init_rows:
                state.next_check_at = (
                    now + CHECK_FIRST_DELAY + _jitter(CHECK_JITTER_SECONDS)
                )
            if init_rows:
                await session.commit()

        due: dict[int, dict] = {}
        if force:
            rows = (
                await session.execute(
                    select(Site, SiteMaintenanceState).join(
                        SiteMaintenanceState,
                        SiteMaintenanceState.site_id == Site.id,
                    )
                )
            ).all()
            for site, state in rows:
                due[site.id] = {
                    "site": site,
                    "state": _state_to_dict(state),
                    "health_due": True,
                    "update_due": False,
                }
        else:
            health_rows = (
                await session.execute(
                    select(Site, SiteMaintenanceState)
                    .join(
                        SiteMaintenanceState,
                        SiteMaintenanceState.site_id == Site.id,
                    )
                    .where(
                        or_(
                            SiteMaintenanceState.next_health_at.is_(None),
                            SiteMaintenanceState.next_health_at <= now,
                        )
                    )
                )
            ).all()
            for site, state in health_rows:
                due[site.id] = {
                    "site": site,
                    "state": _state_to_dict(state),
                    "health_due": True,
                    "update_due": False,
                }
            if crawler is not None:
                update_rows = (
                    await session.execute(
                        select(Site, SiteMaintenanceState)
                        .join(
                            SiteMaintenanceState,
                            SiteMaintenanceState.site_id == Site.id,
                        )
                        .where(
                            Site.enabled.is_(True),
                            SiteMaintenanceState.next_check_at.is_not(None),
                            SiteMaintenanceState.next_check_at <= now,
                        )
                    )
                ).all()
                for site, state in update_rows:
                    existing = due.get(site.id)
                    if existing is None:
                        due[site.id] = {
                            "site": site,
                            "state": _state_to_dict(state),
                            "health_due": False,
                            "update_due": True,
                        }
                    else:
                        existing["update_due"] = True

    if not due:
        return

    semaphore = asyncio.Semaphore(BATCH_PROBE_CONCURRENCY)
    probe_logs: list[SiteProbeLog] = []
    state_updates: dict[int, dict] = {}

    async def _run(item: dict) -> None:
        async with semaphore:
            async with get_channel_limiter().slot(
                priority=CHANNEL_PRIORITY_SCHEDULED, label="health.probe"
            ):
                log_entry = await _maintain_one_site(
                    item["site"],
                    item["health_due"],
                    item["update_due"],
                    now,
                    item["state"],
                )
            if log_entry is not None:
                probe_logs.append(log_entry)
            state_updates[item["site"].id] = item["state"]

    # _maintain_one_site 内部已捕获异常，单站失败不影响其它站点
    await asyncio.gather(*[_run(item) for item in due.values()])

    async with async_session_factory() as session:
        for site_id, st in state_updates.items():
            await session.execute(
                update(SiteMaintenanceState)
                .where(SiteMaintenanceState.site_id == site_id)
                .values(
                    next_health_at=st.get("next_health_at"),
                    next_check_at=st.get("next_check_at"),
                    interval=st.get("interval"),
                    miss_count=int(st.get("miss_count") or 0),
                    last_check_status=st.get("last_check_status"),
                    last_error=(st.get("last_error") or None),
                    updated_at=_utcnow(),
                )
            )
        if probe_logs:
            session.add_all(probe_logs)
            # 顺带清理过期探测日志，避免无限增长
            cutoff = _utcnow() - timedelta(days=PROBE_LOG_RETENTION_DAYS)
            await session.execute(
                delete(SiteProbeLog).where(SiteProbeLog.created_at < cutoff)
            )
        await session.commit()


async def _maintain_one_site(
    site: Site,
    health_due: bool,
    update_due: bool,
    now: float,
    state: dict,
) -> SiteProbeLog | None:
    """单个站点的维护轮：一次探测，按到期情况分流健康与更新处理。"""
    try:
        await playback_guard.wait_until_idle()
        pr = await asyncio.wait_for(
            probe(site.id, site.base_url, site.name),
            timeout=BATCH_PROBE_TIMEOUT,
        )
    except asyncio.TimeoutError:
        pr = ProbeResult(
            ok=False,
            latency_ms=None,
            error=f"检测超时（{BATCH_PROBE_TIMEOUT:.0f} 秒预算）",
        )
    except Exception as exc:
        logger.warning("站点维护探测异常 site=%s error=%s", site.name, exc)
        pr = ProbeResult(ok=False, latency_ms=None, error=f"探测异常：{exc!s}")

    log_entry = None
    if health_due:
        log_entry = SiteProbeLog(
            site_id=site.id,
            ok=pr.ok,
            error=pr.error,
            response_time_ms=pr.latency_ms,
        )
        if pr.ok:
            await _on_probe_success(site.id, site.name)
        else:
            await _on_probe_failure(site.id, site.name, pr.error or "探测失败")
        state["next_health_at"] = (
            now + PROBE_INTERVAL + _jitter(PROBE_JITTER_SECONDS)
        )

    if update_due:
        await _process_update_check(site, pr, now, state)

    return log_entry


async def _process_update_check(
    site: Site, pr: ProbeResult, now: float, st: dict
) -> None:
    """更新检测：复用探测拿到的第一页 items，不再发第二次请求。

    last_check_status 明确区分 updated/unchanged/error；
    网络失败按基础间隔重试，绝不进入 miss 退避。
    """
    def _retry_later(error: str) -> None:
        st["next_check_at"] = (
            now + CHECK_BASE_INTERVAL + _jitter(CHECK_JITTER_SECONDS)
        )
        st["interval"] = CHECK_BASE_INTERVAL
        st["miss_count"] = 0
        st["last_check_status"] = "error"
        st["last_error"] = (error or "")[:300]

    if not pr.ok:
        _retry_later(pr.error or "探测失败")
        return

    try:
        result = await crawler.check_list_items(site, pr.items or [])
        has_update = result is True or result == "updated"
    except Exception as exc:
        logger.warning("站点 %s 更新检测失败: %s", site.name, exc)
        _retry_later(str(exc))
        return

    if has_update:
        st["next_check_at"] = (
            now + CHECK_BASE_INTERVAL + _jitter(CHECK_JITTER_SECONDS)
        )
        st["interval"] = CHECK_BASE_INTERVAL
        st["miss_count"] = 0
        st["last_check_status"] = "updated"
        st["last_error"] = None
        if await _enqueue_crawl(site.id):
            logger.info("站点 %s 检测到有更新，已加入抓取队列", site.name)
    else:
        miss_count = int(st.get("miss_count") or 0) + 1
        new_interval = min(
            CHECK_BASE_INTERVAL * (CHECK_MISS_BACKOFF**miss_count),
            CHECK_MAX_INTERVAL,
        )
        st["next_check_at"] = (
            now + new_interval + _jitter(CHECK_JITTER_SECONDS)
        )
        st["interval"] = new_interval
        st["miss_count"] = miss_count
        st["last_check_status"] = "unchanged"
        st["last_error"] = None
        logger.debug(
            "站点 %s 无更新，下次检测 %d 秒后 (未命中=%d)",
            site.name,
            int(new_interval),
            miss_count,
        )


# ------------------------------------------------------------------
# 健康结果处理：自动禁用/恢复（仅自动维护循环调用）
# ------------------------------------------------------------------

async def _probe_all_sites() -> None:
    """兼容旧调用：立即对所有站点执行一轮健康检测。"""
    await _tick_site_maintenance(force=True)


async def _on_probe_success(site_id: int, site_name: str) -> None:
    """探测成功：清理失败计数，检查是否可自动恢复。"""
    async with async_session_factory() as session:
        await _reset_failure_count(session, site_id)

        site = await session.get(Site, site_id)
        if not site:
            return

        # 只有被自动禁用的站点才参与恢复
        if site.enabled or site.auto_disabled_at is None:
            return

        recovery_count = await _increment_recovery_count(session, site_id)
        logger.info(
            "站点探测成功 site=%s recovery_count=%s/%s",
            site_name,
            recovery_count,
            RECOVER_THRESHOLD,
        )

        if recovery_count >= RECOVER_THRESHOLD:
            site.enabled = True
            site.auto_disabled_at = None
            await session.commit()
            invalidate_hidden_caches()
            await _reset_recovery_count(session, site_id)
            await notify_sender.send(
                "health_events",
                Event(
                    "site_health",
                    {"site_id": site_id, "site_name": site_name, "enabled": True},
                )
            )
            logger.info("站点自动恢复 site=%s", site_name)


async def _on_probe_failure(site_id: int, site_name: str, error: str) -> None:
    """探测失败：增加失败计数，检查是否需自动禁用。"""
    async with async_session_factory() as session:
        await _reset_recovery_count(session, site_id)
        failure_count = await _increment_failure_count(session, site_id)

        logger.warning(
            "站点探测失败 site=%s error=%s failure_count=%s/%s",
            site_name,
            error,
            failure_count,
            FAIL_THRESHOLD,
        )

        if failure_count >= FAIL_THRESHOLD:
            site = await session.get(Site, site_id)
            if site and site.enabled:
                site.enabled = False
                site.auto_disabled_at = _utcnow()
                await session.commit()
                invalidate_hidden_caches()
                await notify_sender.send(
                    "health_events",
                    Event(
                        "site_health",
                        {
                            "site_id": site_id,
                            "site_name": site_name,
                            "enabled": False,
                            "error": error,
                        },
                    )
                )
                logger.info("站点自动禁用 site=%s", site_name)


# ------------------------------------------------------------------
# 维护状态：每站点一行（site_maintenance_states），一次性迁移旧 JSON
# ------------------------------------------------------------------

async def migrate_legacy_schedule_state(db_factory=None) -> int:
    """把旧 AppConfig.site_maintenance_schedule 迁成每站点一行并删除旧 key。"""
    factory = db_factory or async_session_factory
    async with factory() as session:
        row = await session.get(AppConfig, SCHEDULE_STATE_KEY)
        if row is None or not row.value:
            return 0
        try:
            payload = json.loads(row.value)
        except (TypeError, ValueError):
            logger.warning("site_maintenance_schedule 不是合法 JSON，跳过迁移")
            return 0
        existing_site_ids = set(
            (await session.execute(select(Site.id))).scalars().all()
        )
        migrated = 0
        for site_key, st in (payload.get("sites") or {}).items():
            try:
                site_id = int(site_key)
            except (TypeError, ValueError):
                continue
            if site_id not in existing_site_ids or not isinstance(st, dict):
                continue
            if await session.get(SiteMaintenanceState, site_id) is not None:
                continue
            session.add(
                SiteMaintenanceState(
                    site_id=site_id,
                    next_health_at=st.get("next_health_at"),
                    next_check_at=st.get("next_check_at"),
                    interval=st.get("interval"),
                    miss_count=int(st.get("miss_count") or 0),
                    last_check_status=st.get("last_check_status"),
                    last_error=((st.get("last_error") or "")[:300] or None),
                )
            )
            migrated += 1
        await session.delete(row)
        await session.commit()
    if migrated:
        logger.info("已迁移 %d 个站点的维护计划到 site_maintenance_states", migrated)
    return migrated


# ------------------------------------------------------------------
# 增量抓取持久队列：每站点一行，多 worker 认领、按站点排他
# ------------------------------------------------------------------

async def _reset_stale_crawl_claims() -> None:
    """进程启动时清掉上一次进程留下的认领标记（单进程调度）。"""
    async with async_session_factory() as session:
        await session.execute(
            update(PendingCrawlSite).values(
                claimed_at=None, claimed_by=None, not_before=None
            )
        )
        await session.commit()


async def _enqueue_crawl(site_id: int) -> bool:
    """站点入持久队列；已排队/在跑的站点不重复入队。返回是否新入队。"""
    async with async_session_factory() as session:
        stmt = insert_cls(PendingCrawlSite).values(
            site_id=site_id, enqueued_at=_utcnow()
        )
        stmt = stmt.on_conflict_do_nothing(index_elements=["site_id"])
        result = await session.execute(stmt)
        await session.commit()
    return bool(result.rowcount)


async def _claim_pending_crawl(worker_id: str) -> PendingCrawlSite | None:
    """认领最早入队且可运行的站点；被别的 worker 锁住的行跳过。"""
    now = _utcnow()
    stale = now - timedelta(seconds=CRAWLER_QUEUE_CLAIM_STALE_SECONDS)
    async with async_session_factory() as session:
        row = (
            await session.execute(
                select(PendingCrawlSite)
                .where(
                    or_(
                        PendingCrawlSite.claimed_at.is_(None),
                        PendingCrawlSite.claimed_at < stale,
                    )
                )
                .where(
                    or_(
                        PendingCrawlSite.not_before.is_(None),
                        PendingCrawlSite.not_before <= now,
                    )
                )
                .order_by(PendingCrawlSite.enqueued_at, PendingCrawlSite.site_id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            await session.rollback()
            return None
        row.claimed_at = now
        row.claimed_by = worker_id
        row.attempts = (row.attempts or 0) + 1
        await session.commit()
        return row


async def _release_pending_crawl(
    site_id: int, *, delay_seconds: float, error: str | None = None
) -> None:
    """释放认领并设置下次可运行时间（等待 lane 或异常重试）。"""
    now = _utcnow()
    async with async_session_factory() as session:
        await session.execute(
            update(PendingCrawlSite)
            .where(PendingCrawlSite.site_id == site_id)
            .values(
                claimed_at=None,
                claimed_by=None,
                not_before=now + timedelta(seconds=max(delay_seconds, 0.0)),
                last_error=(error or "")[:300] or None,
            )
        )
        await session.commit()


async def _finish_pending_crawl(site_id: int) -> None:
    async with async_session_factory() as session:
        await session.execute(
            delete(PendingCrawlSite).where(PendingCrawlSite.site_id == site_id)
        )
        await session.commit()


async def _crawl_worker_loop(worker_index: int) -> None:
    """刮削 worker：认领站点 → 协调器执行 crawl.incremental → 按终态收尾。

    站点级排他由队列认领 + run_incremental 的站点 advisory lock 保证；
    多个 worker 只会处理不同站点，队列按入队时间 FIFO 轮转。
    """
    worker_id = f"crawl-worker-{worker_index}"
    while True:
        # 独占维护任务（全量/补全/清理/删站）持锁期间不认领增量，避免 job 空转重试
        if is_operation_in_progress() is not None:
            await asyncio.sleep(CRAWLER_QUEUE_POLL_SECONDS)
            continue
        try:
            claimed = await _claim_pending_crawl(worker_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("刮削队列认领失败 worker=%s", worker_id)
            await asyncio.sleep(CRAWLER_QUEUE_POLL_SECONDS)
            continue

        if claimed is None:
            await asyncio.sleep(CRAWLER_QUEUE_POLL_SECONDS)
            continue

        site_id = claimed.site_id
        try:
            if crawler is None:
                await _release_pending_crawl(
                    site_id,
                    delay_seconds=CRAWLER_QUEUE_RETRY_SECONDS,
                    error="刮削器尚未启动",
                )
                continue
            logger.info(
                "刮削 worker %s 开始处理站点 %s (第 %d 次)",
                worker_id,
                site_id,
                claimed.attempts,
            )

            async def _handler(ctx, _site_id: int = site_id) -> dict:
                return await crawler.run_incremental(
                    _site_id,
                    stop_event=ctx.cancel_event,
                    progress=ctx.progress,
                    job_id=ctx.job_id,
                )

            job = await maintenance_coordinator.submit(
                "crawl.incremental", _handler, trigger="scheduled", site_id=site_id
            )
            final = await maintenance_coordinator.wait(job["id"])
            state = (final or {}).get("state")
            if state == "waiting":
                await _release_pending_crawl(
                    site_id,
                    delay_seconds=CRAWLER_QUEUE_RETRY_SECONDS,
                    error=(final or {}).get("error"),
                )
            elif state == "interrupted":
                await _release_pending_crawl(site_id, delay_seconds=0.0)
            else:
                await _finish_pending_crawl(site_id)
        except asyncio.CancelledError:
            await _release_pending_crawl(site_id, delay_seconds=0.0)
            raise
        except Exception:
            logger.exception("刮削 worker %s 处理站点 %s 异常", worker_id, site_id)
            await _release_pending_crawl(
                site_id,
                delay_seconds=CRAWLER_QUEUE_RETRY_SECONDS,
                error="worker 异常",
            )


# ------------------------------------------------------------------
# 每日定时全量补 videolist（本地时间 04:00）
# ------------------------------------------------------------------

def _next_fill_run_at() -> datetime:
    """下一次每日补全时间：本地时区的 CRAWLER_FILL_VIDEOLIST_HOUR:MINUTE。

    用 datetime.now().astimezone() 取本地时区，避免把本地 04:00 错算成 UTC。
    """
    now = datetime.now().astimezone()
    target = now.replace(
        hour=CRAWLER_FILL_VIDEOLIST_HOUR,
        minute=CRAWLER_FILL_VIDEOLIST_MINUTE,
        second=0,
        microsecond=0,
    )
    if target <= now:
        target += timedelta(days=1)
    return target


async def _fill_videolist_loop() -> None:
    """每日定时全量补 videolist，经协调器提交 detail.fill。

    已有补全任务在运行时协调器按 kind 全局去重，返回 deduplicated=True，
    本次定时触发直接跳过。
    """
    # 首次启动后先等一轮，避免启动风暴
    await asyncio.sleep(FILL_STARTUP_DELAY)

    while True:
        target = _next_fill_run_at()
        sleep_seconds = (target - datetime.now().astimezone()).total_seconds()
        logger.info(
            "下次自动补 videolist 时间: %s（%s 后）",
            target.isoformat(),
            timedelta(seconds=int(sleep_seconds)),
        )
        await asyncio.sleep(sleep_seconds)

        try:
            if crawler:
                logger.info("定时任务：开始自动全量补 videolist")

                async def _handler(ctx) -> dict:
                    return await crawler.run_fill_job(
                        None,
                        cancel_event=ctx.cancel_event,
                        progress=ctx.progress,
                    )

                job = await maintenance_coordinator.submit(
                    "detail.fill", _handler, trigger="scheduled"
                )
                if job.get("deduplicated"):
                    logger.info("已有补全任务在运行，跳过本次定时触发")
                else:
                    await maintenance_coordinator.wait(job["id"])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("定时补 videolist 任务异常")


# ------------------------------------------------------------------
# 调度快照（供 maintenance overview 组合）
# ------------------------------------------------------------------

def _epoch_to_iso_z(value: float | int | None) -> str | None:
    if value is None:
        return None
    return (
        datetime.fromtimestamp(value, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


async def get_schedule_snapshot() -> dict:
    """调度快照：健康间隔、下次补全时间、每站下次健康/更新检测时间与状态。"""
    async with async_session_factory() as session:
        rows = (await session.execute(select(SiteMaintenanceState))).scalars().all()
    pending = 0
    async with async_session_factory() as session:
        pending = len(
            (
                await session.execute(
                    select(PendingCrawlSite.site_id).where(
                        PendingCrawlSite.claimed_at.is_(None)
                    )
                )
            ).scalars().all()
        )
    return {
        "health_interval_seconds": int(PROBE_INTERVAL),
        "fill_next_run_at": _next_fill_run_at()
        .astimezone(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "pending_crawl_count": pending,
        "sites": {
            str(row.site_id): {
                "next_health_at": _epoch_to_iso_z(row.next_health_at),
                "next_check_at": _epoch_to_iso_z(row.next_check_at),
                "last_check_status": row.last_check_status,
                "last_error": row.last_error,
            }
            for row in rows
        },
    }
