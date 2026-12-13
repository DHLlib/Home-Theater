"""视频资源定时刮削器（任务编排 facade）。

架构：
- 首次全量：遍历所有站点的所有分类的所有页，list + 批量 videolist
- 日常增量：从第一页开始扫，遇旧即停，只处理新增/变更记录
- 5分钟检测：查各站第一页，有新内容则自动触发增量
- 状态持久化：AppConfig key="crawler_state"

职责拆分（公开导入路径仍为 app.services.ingest.crawler）：
- crawler.py：Crawler 编排 facade（任务状态机、全量/增量/补全流程）
- crawler_fetch.py：list/videolist 请求、响应解析、分页与挑战页处理
- crawler_persist.py：VideoCache upsert、批量提交、预聚合缓存刷新
- crawler_state.py：取消信号、刮削日志、AppConfig 状态与统计快照

统一维护任务适配：
- 全量/增量/补全都可被 maintenance 协调器调度：stop_event 在页/批次边界
  合作式取消，progress 回调上报站点级进度，返回 {state, details, ...}。
- run_full_crawl 实际执行期间持有 aggregator 全局操作锁（不只是启动前检查），
  锁拿不到按 state='skipped' 返回；聚合刷新一律放在锁外。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    CRAWLER_BATCH_INSERT_SIZE,
    CRAWLER_BATCH_VIDEOLIST_SIZE,
    CRAWLER_INCREMENTAL_MAX_PAGES,
    CHANNEL_PRIORITY_BOOTSTRAP,
    CHANNEL_PRIORITY_FILL,
    CHANNEL_PRIORITY_FULL,
    CHANNEL_PRIORITY_SCHEDULED,
    CRAWLER_BOOTSTRAP_SITE_CONCURRENCY,
    CRAWLER_PAGE_CONCURRENCY,
    CRAWLER_VIDEOLIST_BATCH_SIZE,
    FULL_CRAWL_LOCK_TIMEOUT,
    RETRY_BASE_DELAY_SECONDS,
    RETRY_MAX_ATTEMPTS,
    WAF_CHALLENGE_BACKOFF_SECONDS,
)
from app.models import Site, SiteRemoteCategory, VideoCache, _utcnow
from app.services.catalog.aggregator import (
    acquire_operation_lock,
    is_operation_in_progress,
    refresh_aggregated_view,
    release_operation_lock,
)
from app.services.operations.channel import get_channel_limiter
from app.services.operations.tasks import TaskTracker
from app.services.ingest.crawler_fetch import (
    build_detail_entry,
    build_list_entry,
    fetch_check_page,
    fetch_fill_details,
    fetch_list_page,
    fetch_list_pages,
    fetch_videolist,
    is_final_page,
    match_detail_entries,
    split_page_items,
)
from app.services.ingest.crawler_persist import (
    batch_get_cached_items,
    batch_upsert_detail_fields,
    batch_upsert_list_fields,
    evict_if_overflow,
    execute_upsert_with_retry,
    get_cached_item,
    refresh_aggregated_cache,
    upsert_detail_fields,
    upsert_list_fields,
)
from app.services.ingest.crawler_state import (
    ProgressCallback,
    add_log,
    append_history_snapshot,
    load_state,
    save_state,
    sleep_or_stop,
    stop_requested,
    update_stats_cache,
)
from app.services.ingest.fill_status import fill_status_tracker
from app.services.ingest.filter_rules import load_filter_rules
from app.services.sources.source_client import SourceChallengeError, SourceClient

logger = logging.getLogger(__name__)

# 兼容旧模块内私有 helper 名（历史测试/调用方可能按此引用）
_stop_requested = stop_requested
_sleep_or_stop = sleep_or_stop


@dataclass
class BatchVideolistResult:
    """批量 videolist 结果。"""
    affected: set[str]
    filled: int


@dataclass
class FillChunkResult:
    """补全任务单批（200 条）处理结果。"""
    affected: set[str]
    filled: int
    failed: int
    blocked_error: str | None = None


class Crawler:
    """资源站定时刮削器。

    状态机（每个站点独立，内存中的瞬态标记）：
        idle → full_crawling → idle
        idle → incremental_running → idle
    """

    STATE_KEY = "crawler_state"
    STATS_KEY = "crawler_stats"
    BATCH_SIZE = 2000
    PAGE_CONCURRENCY = CRAWLER_PAGE_CONCURRENCY

    def __init__(self, db_factory):
        self._db_factory = db_factory
        self._site_status: dict[int, str] = {}  # site_id -> status
        self._running = False
        self._logs: deque[dict] = deque(maxlen=50)
        self._pending_norm_titles: set[str] = set()
        self._refresh_lock = asyncio.Lock()
        self._fill_lock = asyncio.Lock()
        self._fill_active = False  # 补全任务是否在途（同步标记，避免重复启动竞态）
        self._fill_task: asyncio.Task | None = None
        # 当次补全任务的取消信号与进度回调（单飞任务，实例级共享安全）
        self._fill_stop_event: asyncio.Event | None = None
        self._fill_progress: ProgressCallback | None = None

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------

    async def start(
        self,
        stop_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
        job_id: str | None = None,
    ) -> dict:
        """启动时检查是否需要刮削（由 scheduler 以 crawl.full/startup 任务包装调用）。

        触发条件：
        1. 首次启动：VideoCache 为空且有已启用站点
        2. 冷启动补全：有已启用站点从未被刮削过（如新添加的站点）
        3. 无站点时跳过（刮削无意义）

        本方法就是启动全量任务的执行体，不在内部再向协调器提交任务，
        避免与包装它的 crawl.full 任务自去重。
        """
        self._running = True

        async with self._db_factory() as db:
            sites = await self._get_enabled_sites(db)
            if not sites:
                logger.info("暂无站点配置，跳过刮削")
                return {"state": "skipped", "error": "暂无启用站点"}

            # 获取已有缓存的站点 ID
            result = await db.execute(select(VideoCache.site_id).distinct())
            cached_site_ids = {row[0] for row in result.all()}

            if not cached_site_ids:
                # 完全首次启动
                logger.info("首次启动检测到 %d 个站点，启动全量刮削", len(sites))
                return await self.run_full_crawl(
                    stop_event=stop_event, progress=progress, job_id=job_id
                )

            # 检查是否有新站点（从未刮削过）
            new_sites = [s for s in sites if s.id not in cached_site_ids]
            if new_sites:
                logger.info(
                    "检测到 %d 个新站点，启动全量刮削", len(new_sites)
                )
                return await self.run_full_crawl(
                    site_ids=[s.id for s in new_sites],
                    stop_event=stop_event,
                    progress=progress,
                    job_id=job_id,
                )

            return {"state": "done", "details": {"sites": []}}

    async def trigger_full_crawl(self, site_id: int) -> None:
        """触发单个站点的全量刮削（新站点添加/启用时的 lifecycle 入口）。

        通过 maintenance 协调器提交 crawl.full 任务：有持久化 job 记录、
        与手动/启动全量共享全局去重，不再自行直接执行。
        """
        if not self._running:
            logger.debug("crawler 未运行，跳过触发")
            return
        if self._site_status.get(site_id) in ("full_crawling", "incremental_running"):
            logger.info("站点 %d 正在刮削中，跳过重复触发", site_id)
            return

        from app.services.operations.maintenance import maintenance_coordinator

        async def _handler(ctx):
            return await self.run_full_crawl(
                site_id=site_id,
                stop_event=ctx.cancel_event,
                progress=ctx.progress,
                job_id=ctx.job_id,
            )

        job = await maintenance_coordinator.submit(
            "crawl.full", _handler, trigger="lifecycle", site_id=site_id
        )
        if job.get("deduplicated"):
            logger.info(
                "站点 %d 全量刮削触发被去重：已有全量任务 %s 在运行",
                site_id,
                job["id"],
            )
        else:
            logger.info("站点 %d 全量刮削已提交 job=%s", site_id, job["id"])

    async def run_full_crawl(
        self,
        site_id: int | None = None,
        stop_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
        site_ids: list[int] | None = None,
        job_id: str | None = None,
    ) -> dict:
        """全量刮削（全部站点、单个站点或指定站点集合；站点间并发最多 2 个）。

        实际执行期间持有 aggregator 全局操作锁（不只是启动前检查一次），
        防止与删除站点、补全 videolist 等操作冲突；锁拿不到或正在停止时
        返回 state='skipped'。stop_event 在站点/页边界合作式取消。
        """
        if not self._running:
            return {"state": "skipped", "error": "刮削器未运行"}

        lock_op = f"full_crawl_{site_id or 'all'}"
        if not await acquire_operation_lock(lock_op, timeout=FULL_CRAWL_LOCK_TIMEOUT):
            current_op = is_operation_in_progress()
            logger.warning("全量刮削全局操作锁被占用 (%s)，进入等待", current_op)
            return {
                "state": "waiting",
                "error": f"等待全局操作结束：{current_op}",
            }

        results: list[dict] = []
        try:
            async with self._db_factory() as db:
                if site_ids is not None:
                    rows = await db.execute(
                        select(Site).where(
                            Site.id.in_(site_ids), Site.enabled.is_(True)
                        )
                    )
                    sites = list(rows.scalars().all())
                elif site_id is not None:
                    site = await db.get(Site, site_id)
                    sites = [site] if site and site.enabled else []
                else:
                    sites = await self._get_enabled_sites(db)
            if not sites:
                return {"state": "skipped", "error": "没有可刮削的启用站点"}

            tracker = TaskTracker(self._db_factory, job_id, "crawl.full") if job_id else None
            if tracker is not None:
                await tracker.ensure_many(sites)
            results = await self._run_full_crawl_for_sites(
                sites,
                stop_event=stop_event,
                progress=progress,
                tracker=tracker,
            )
            if tracker is not None and _stop_requested(stop_event):
                await tracker.finish_pending("cancelled", "已取消")
        finally:
            release_operation_lock(lock_op)

        # 聚合刷新必须在操作锁释放之后：锁内 refresh_aggregated_view 检测到
        # 「全局操作进行中」会直接跳过，刮削看似不生效
        await self._refresh_aggregated_cache()

        total = len(results)
        ok_count = sum(1 for r in results if r["ok"])
        cancelled = _stop_requested(stop_event)
        if cancelled:
            state = "partial" if ok_count else "failed"
            error = "已取消"
        elif ok_count == total:
            state = "done"
            error = None
        elif ok_count:
            state = "partial"
            failed_names = "、".join(r["site_name"] for r in results if not r["ok"])
            error = f"部分站点刮削失败：{failed_names}"
        else:
            state = "failed"
            error = "全部站点刮削失败"
        return {
            "state": state,
            "details": {"sites": results},
            "error": error,
            "progress_completed": total,
            "progress_total": total,
        }

    async def run_bootstrap(
        self,
        site_ids: list[int],
        stop_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
        job_id: str | None = None,
    ) -> dict:
        """新站初次采集：按站点执行 full，不持有全局操作锁。

        批量嗅探添加的新站不应该触发一次全局 crawl.full 把所有站点锁住；
        bootstrap 只处理指定站点，站点间最多并发 2 个，单站仍复用
        _crawl_site_full 的站点锁和增量聚合刷新。
        """
        if not site_ids:
            return {"state": "done", "details": {"sites": []}}
        async with self._db_factory() as db:
            sites = (
                await db.execute(
                    select(Site)
                    .where(Site.id.in_(site_ids))
                    .order_by(Site.id)
                )
            ).scalars().all()
        if not sites:
            return {"state": "failed", "error": "站点不存在", "details": {"sites": []}}

        semaphore = asyncio.Semaphore(CRAWLER_BOOTSTRAP_SITE_CONCURRENCY)
        channel = get_channel_limiter()
        results: list[dict] = []
        completed = 0
        total = len(sites)
        tracker = TaskTracker(self._db_factory, job_id, "site.bootstrap") if job_id else None
        if tracker is not None:
            await tracker.ensure_many(sites)

        async def _bootstrap_one(site: Site) -> None:
            nonlocal completed
            async with semaphore:
                async with channel.slot(
                    priority=CHANNEL_PRIORITY_BOOTSTRAP, label="site.bootstrap"
                ):
                    if tracker is not None:
                        await tracker.start(site.id, site_name=site.name)
                    ok = False
                    if self._running and not _stop_requested(stop_event):
                        ok = await self._crawl_site_full(site, stop_event=stop_event)
                    if tracker is not None:
                        await tracker.finish(
                        site.id,
                        "cancelled"
                        if _stop_requested(stop_event)
                        else ("done" if ok else "failed"),
                        error="已取消" if _stop_requested(stop_event) else (
                            None if ok else "站点初始化失败"
                        ),
                    )
                results.append(
                    {"site_id": site.id, "site_name": site.name, "ok": ok}
                )
                completed += 1
                if progress is not None:
                    await progress(completed, total, {})

        await asyncio.gather(*[_bootstrap_one(site) for site in sites])
        if tracker is not None:
            if _stop_requested(stop_event):
                await tracker.finish_pending("cancelled", "已取消")
        results.sort(key=lambda item: item["site_id"])
        ok_count = sum(1 for item in results if item["ok"])
        cancelled = _stop_requested(stop_event)
        if cancelled:
            state = "partial" if ok_count else "failed"
            error = "已取消"
        elif ok_count == total:
            state = "done"
            error = None
        elif ok_count:
            state = "partial"
            error = "部分站点初始化失败"
        else:
            state = "failed"
            error = "所有站点初始化失败"
        logger.info(
            "新站 bootstrap 完成 sites=%d ok=%d state=%s", total, ok_count, state
        )
        return {
            "state": state,
            "error": error,
            "progress_completed": completed,
            "progress_total": total,
            "details": {"sites": results},
        }

    async def _run_full_crawl_for_sites(
        self,
        sites: list[Site],
        stop_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
        tracker: TaskTracker | None = None,
    ) -> list[dict]:
        """对指定站点列表执行全量刮削（站点间并发，最多 2 个同时）。

        返回每站 {"site_id", "site_name", "ok"}；站点间失败互相隔离。
        """
        if not sites:
            return []
        semaphore = asyncio.Semaphore(2)
        channel = get_channel_limiter()
        total = len(sites)
        results: list[dict] = []
        completed = 0

        async def _crawl_one(site: Site):
            nonlocal completed
            if not self._running or _stop_requested(stop_event):
                results.append(
                    {"site_id": site.id, "site_name": site.name, "ok": False}
                )
                completed += 1
                return
            async with semaphore:
                async with channel.slot(
                    priority=CHANNEL_PRIORITY_FULL, label="crawl.full"
                ):
                    if tracker is not None:
                        await tracker.start(site.id, site_name=site.name)
                    ok = await self._crawl_site_full(site, stop_event=stop_event)
                    if tracker is not None:
                        await tracker.finish(
                            site.id,
                            "cancelled"
                            if _stop_requested(stop_event)
                            else ("done" if ok else "failed"),
                            error="已取消" if _stop_requested(stop_event) else (
                                None if ok else "站点刮削失败"
                            ),
                        )
            results.append({"site_id": site.id, "site_name": site.name, "ok": ok})
            completed += 1
            if progress is not None:
                await progress(completed, total, {})

        await asyncio.gather(*[_crawl_one(s) for s in sites])
        return results

    async def run_incremental(
        self,
        site_id: int,
        stop_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
        job_id: str | None = None,
    ) -> dict:
        """对指定站点执行增量更新；同站全量/增量互斥，忙时返回 skipped。"""
        if self._site_status.get(site_id) in ("full_crawling", "incremental_running"):
            return {"state": "waiting", "error": f"等待站点 {site_id} 当前刮削任务结束"}

        self._site_status[site_id] = "incremental_running"
        tracker: TaskTracker | None = None
        try:
            async with self._db_factory() as db:
                site_result = await db.execute(select(Site).where(Site.id == site_id))
                site = site_result.scalar_one_or_none()

            if not site:
                return {"state": "skipped", "error": f"站点 {site_id} 不存在"}

            tracker = TaskTracker(self._db_factory, job_id, "crawl.incremental") if job_id else None
            async with get_channel_limiter().slot(
                priority=CHANNEL_PRIORITY_SCHEDULED, label="crawl.incremental"
            ):
                if tracker is not None:
                    await tracker.start(site.id, site_name=site.name, progress_total=1)
                completed = await self._crawl_site_incremental(
                    site, stop_event=stop_event
                )
        except SourceChallengeError as exc:
            # 人机校验是站点级信号：本轮直接中止，等下一轮调度重试，
            # 不能按分类/页逐个硬试
            logger.warning("增量更新站点 %s 被人机校验拦截: %s", site_id, exc)
            error = (
                f"站点人机校验拦截（HTTP {exc.status_code}），本轮已中止，"
                "稍后按调度自动重试"
            )
            if tracker is not None:
                await tracker.finish(site_id, "failed", error=error)
            return {"state": "failed", "error": error}
        except Exception as exc:
            logger.warning("增量更新站点 %s 失败: %s", site_id, exc)
            if tracker is not None:
                await tracker.finish(site_id, "failed", error=str(exc))
            return {"state": "failed", "error": str(exc)}
        finally:
            self._site_status[site_id] = "idle"

        if progress is not None:
            await progress(1, 1, {})
        if _stop_requested(stop_event) or not completed:
            # 协调器会依据 cancel_event 把任务标为 cancelled
            if tracker is not None:
                await tracker.finish(
                    site_id, "cancelled", error="已取消",
                    progress_completed=1, progress_total=1,
                )
            return {
                "state": "partial",
                "error": "已取消",
                "progress_completed": 1,
                "progress_total": 1,
            }
        if tracker is not None:
            await tracker.finish(
                site_id, "done", progress_completed=1, progress_total=1
            )
        return {"state": "done", "progress_completed": 1, "progress_total": 1}

    def fill_in_progress(self) -> bool:
        """补全任务是否在途（含全局操作被占用时不可启动的判定，供 API 预检）。"""
        return (
            self._fill_active
            or self._fill_lock.locked()
            or is_operation_in_progress() is not None
        )

    async def run_fill_job(
        self,
        site_id: int | None = None,
        cancel_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
        job_id: str | None = None,
    ) -> dict:
        """detail.fill 维护任务的执行器入口（scheduler / maintenance API 共用）。

        忙时返回 state='skipped'；否则同步占位（_fill_active + tracker.begin）
        后执行 fill_missing_videolist，返回协调器契约 dict：
        state 映射自 FillStatus（done/partial/failed；interrupted 归为 failed），
        details={'fill': FillStatus 快照}，进度为站点级。取消由协调器依据
        cancel_event 把任务标为 cancelled。
        """
        if self._fill_active or self._fill_lock.locked():
            logger.info("run_fill_job 已有任务在运行，跳过 site_id=%s", site_id)
            return {"state": "skipped", "error": "已有补全任务在运行"}
        current_op = is_operation_in_progress()
        if current_op:
            logger.info("run_fill_job 全局操作进行中 (%s)，进入等待", current_op)
            return {"state": "waiting", "error": f"等待全局操作结束：{current_op}"}

        # 同步标记 + 状态落地，与 try_start_fill 同一组闸门
        self._fill_active = True
        fill_status_tracker.begin()
        # 兼容旧调用方/测试对 _fill_task 的等待：指向当前协调器任务协程
        self._fill_task = asyncio.current_task()
        try:
            await self.fill_missing_videolist(
                site_id,
                _begun=True,
                stop_event=cancel_event,
                progress=progress,
                job_id=job_id,
            )
        finally:
            # fill_missing_videolist 所有正常出口都会复位；异常兜底再复位一次
            self._fill_active = False

        snap = fill_status_tracker.snapshot()
        state_map = {"done": "done", "partial": "partial", "failed": "failed"}
        return {
            "state": state_map.get(snap["state"], "failed"),
            "details": {"fill": snap},
            "error": snap.get("error"),
            "progress_completed": snap.get("completed_sites", 0),
            "progress_total": snap.get("total_sites", 0),
        }

    def try_start_fill(self, site_id: int | None = None) -> bool:
        """原子地尝试启动补全任务。

        已有补全任务在途或全局操作被占用时返回 False（调用方据此回 started=false）。
        检查与标记之间没有 await，单事件循环内不会和两个调用方同时通过。
        """
        if self._fill_active or self._fill_lock.locked():
            logger.info("fill_missing_videolist 已有任务在运行，跳过 site_id=%s", site_id)
            return False
        current_op = is_operation_in_progress()
        if current_op:
            logger.info("全局操作进行中 (%s)，跳过补全 site_id=%s", current_op, site_id)
            return False
        self._fill_active = True
        # 状态先于后台协程落地，前端紧接着轮询也能看到 running
        fill_status_tracker.begin()
        self._fill_task = asyncio.create_task(
            self.fill_missing_videolist(site_id, _begun=True)
        )
        return True

    async def fill_missing_videolist(
        self,
        site_id: int | None = None,
        _begun: bool = False,
        stop_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
        job_id: str | None = None,
    ) -> dict:
        """按站点分组批量补全缺失的 videolist 详情。

        只处理已启用站点；可按 site_id 指定单个站点。
        站点间最多 2 个并发，每个站点内按 200 条/批次请求 videolist。
        使用全局操作锁，防止与删除站点、全量刮削等操作冲突。
        全程更新 fill_status_tracker：手动触发与每日定时任务共用同一条路径。
        stop_event 在子批边界合作式取消：已补数据正常落库/刷新聚合，
        未处理条目计 skipped，整体 tracker 以 interrupted + error='已取消' 收尾。
        """
        if not _begun:
            # 直接调用（测试/历史入口）也要经过单例闸门
            if self._fill_active:
                logger.info(
                    "fill_missing_videolist 已有任务在运行，跳过 site_id=%s", site_id
                )
                return fill_status_tracker.snapshot()
            self._fill_active = True
            fill_status_tracker.begin()

        # 存到实例上：_fill_one 对 _fill_site 的调用签名保持兼容
        # （历史测试会替换 _fill_site 为两参数函数）
        self._fill_stop_event = stop_event
        self._fill_progress = progress

        lock_op = f"fill_videolist_{site_id or 'all'}"
        acquired = False
        affected_all: set[str] = set()
        # 总体终态只在收尾（聚合刷新 + 统计更新）完成后发布，先占位
        overall = "failed"
        overall_error: str | None = "任务未执行"
        try:
            if not await acquire_operation_lock(lock_op, timeout=60):
                current_op = is_operation_in_progress()
                logger.warning(
                    "fill_missing_videolist 全局操作锁被占用 (%s)，跳过 site_id=%s",
                    current_op, site_id,
                )
                fill_status_tracker.finish(
                    "failed", error=f"全局操作被占用：{current_op}"
                )
                await fill_status_tracker.persist(self._db_factory)
                self._fill_active = False
                return fill_status_tracker.snapshot()
            acquired = True

            async with self._fill_lock:
                logger.info("fill_missing_videolist started site_id=%s", site_id)

                async with self._db_factory() as db:
                    if site_id is not None:
                        site = await db.get(Site, site_id)
                        sites = [site] if site and site.enabled else []
                    else:
                        sites = await self._get_enabled_sites(db)

                fill_status_tracker.set_sites([(s.id, s.name) for s in sites])
                await fill_status_tracker.persist(self._db_factory)
                tracker = TaskTracker(self._db_factory, job_id, "detail.fill") if job_id else None
                if tracker is not None:
                    await tracker.ensure_many(sites)

                if not sites:
                    logger.info("fill_missing_videolist 无可用站点")
                    fill_status_tracker.finish("done")
                    await fill_status_tracker.persist(self._db_factory)
                    self._fill_active = False
                    return fill_status_tracker.snapshot()

                semaphore = asyncio.Semaphore(2)
                channel = get_channel_limiter()

                async def _fill_one(site: Site) -> None:
                    async with semaphore:
                        async with channel.slot(
                            priority=CHANNEL_PRIORITY_FILL, label="detail.fill"
                        ):
                            if tracker is not None:
                                await tracker.start(site.id, site_name=site.name)
                            try:
                                await self._fill_site(site, affected_all)
                            except Exception as exc:
                                if tracker is not None:
                                    await tracker.finish(
                                        site.id, "failed", error=str(exc)
                                    )
                                raise
                            if tracker is not None:
                                info = next(
                                    (
                                        item
                                        for item in fill_status_tracker.snapshot()["sites"]
                                        if item["site_id"] == site.id
                                    ),
                                    None,
                                )
                                site_state = info["state"] if info else "failed"
                                task_state = {
                                    "done": "done",
                                    "partial": "partial",
                                    "blocked": "partial",
                                    "failed": "failed",
                                }.get(site_state, "failed")
                                if _stop_requested(stop_event):
                                    task_state = "cancelled"
                                await tracker.finish(
                                    site.id,
                                    task_state,
                                    error=(
                                        "已取消"
                                        if _stop_requested(stop_event)
                                        else (info.get("error") if info else "补全失败")
                                    ),
                                    details=dict(info or {}),
                                )

                outcomes = await asyncio.gather(
                    *[_fill_one(s) for s in sites], return_exceptions=True
                )
                # 单站抛出未预期异常不能丢掉整个摘要：标 failed 后继续汇总
                for site, outcome in zip(sites, outcomes):
                    if isinstance(outcome, Exception):
                        logger.warning(
                            "补全站点 %s 异常: %s", site.name, outcome
                        )
                        info = fill_status_tracker.snapshot()["sites"]
                        current = next(
                            (s for s in info if s["site_id"] == site.id), None
                        )
                        fill_status_tracker.site_finished(
                            site.id,
                            "failed",
                            filled=current["filled"] if current else 0,
                            failed=current["failed"] if current else 0,
                            skipped=current["skipped"] if current else 0,
                            error=str(outcome),
                        )
                await fill_status_tracker.persist(self._db_factory)
                if tracker is not None and _stop_requested(stop_event):
                    await tracker.finish_pending("cancelled", "已取消")

                if _stop_requested(stop_event):
                    # 合作式取消：站点级已按边界收尾，整体标 interrupted；
                    # 收尾（聚合刷新 + 统计）照常执行，协调器最终标 cancelled
                    overall = "interrupted"
                    overall_error = "已取消"
                else:
                    site_snaps = fill_status_tracker.snapshot()["sites"]
                    site_states = [s["state"] for s in site_snaps]
                    filled_total = sum(s["filled"] for s in site_snaps)
                    if all(state == "done" for state in site_states):
                        overall = "done"
                    elif (
                        any(state in ("done", "partial") for state in site_states)
                        or filled_total > 0
                    ):
                        # 中途被熔断但已经补到数据：结果不是「失败」，而是部分完成
                        overall = "partial"
                    else:
                        overall = "failed"
                    # 聚合非成功站点的错误（含站点名），保证 403 这类阻断原因
                    # 在总体状态上可见，前端不会只拿到「未知错误」
                    site_errors = [
                        f"{s['site_name']}：{s['error']}"
                        for s in site_snaps
                        if s["state"] != "done" and s["error"]
                    ]
                    overall_error = "；".join(site_errors) if site_errors else None
        except Exception as exc:
            logger.exception("fill_missing_videolist 任务异常")
            overall = "failed"
            overall_error = str(exc)
        finally:
            if acquired:
                release_operation_lock(lock_op)
            self._fill_stop_event = None
            self._fill_progress = None

        # 收尾：聚合刷新 + 统计更新。期间 status 保持 running、_fill_active 保持
        # True——终态发布过早会让前端拿到 done 后立即 refreshStats 读到旧统计，
        # 也会让新任务抢占操作锁导致本次 affected titles 的刷新被跳过。
        # 聚合刷新必须放在操作锁释放之后：refresh_aggregated_view 检测到
        # 「全局操作进行中」会直接跳过，锁内调用等于白调（补全看似不生效的根因之一）。
        tail_error: str | None = None
        try:
            if affected_all:
                async with self._db_factory() as db:
                    refreshed = await refresh_aggregated_view(
                        db, affected_norm_titles=affected_all
                    )
                if not refreshed:
                    logger.warning(
                        "fill_missing_videolist 聚合刷新被跳过，%d 个受影响标题转入待刷新队列",
                        len(affected_all),
                    )
                    # 回填到 pending 通道（60 秒防抖），后续任意一次刷新会带上它们
                    await self._refresh_aggregated_cache(
                        affected_norm_titles=affected_all
                    )

            await self._update_stats_cache(force=True)
        except Exception as exc:
            logger.exception("fill_missing_videolist 收尾阶段异常")
            tail_error = f"收尾阶段异常：{exc}"
        finally:
            self._fill_active = False

        # 收尾完成后才发布并持久化总体终态；收尾异常不会留下 running/done
        if tail_error is not None:
            fill_status_tracker.finish("failed", error=tail_error)
        else:
            fill_status_tracker.finish(overall, error=overall_error)
        await fill_status_tracker.persist(self._db_factory)
        logger.info(
            "fill_missing_videolist completed state=%s affected=%d",
            fill_status_tracker.snapshot()["state"],
            len(affected_all),
        )
        return fill_status_tracker.snapshot()

    async def _fill_site(
        self,
        site: Site,
        affected_all: set[str],
        stop_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
    ) -> None:
        """补全单个站点：分批请求 videolist，401/403 熔断剩余批次。

        stop_event 在批次边界合作式取消：已补数据保留，未处理条目计 skipped。
        """
        if stop_event is None:
            stop_event = self._fill_stop_event
        if progress is None:
            progress = self._fill_progress

        async with self._db_factory() as db:
            result = await db.execute(
                select(
                    VideoCache.original_id,
                    VideoCache.type_id,
                    VideoCache.type_name,
                ).where(
                    VideoCache.site_id == site.id,
                    VideoCache.has_detail.is_(False),
                )
            )
            entries = [
                {
                    "original_id": str(r.original_id),
                    "type_id": r.type_id,
                    "type_name": r.type_name,
                }
                for r in result.all()
            ]

        missing = len(entries)
        if _stop_requested(stop_event):
            # 尚未开始就收到取消：未处理条目计 skipped，不算 failed
            fill_status_tracker.site_finished(
                site.id, "blocked", filled=0, failed=0, skipped=missing,
                error="已取消",
            )
            await fill_status_tracker.persist(self._db_factory)
            await self._report_fill_progress(progress)
            return

        fill_status_tracker.site_started(site.id, missing)
        if missing == 0:
            fill_status_tracker.site_finished(
                site.id, "done", filled=0, failed=0, skipped=0
            )
            await self._report_fill_progress(progress)
            return

        client = SourceClient(
            site_id=site.id, base_url=site.base_url, name=site.name
        )
        filled = 0
        failed = 0
        blocked_error: str | None = None
        try:
            for i in range(0, missing, CRAWLER_BATCH_VIDEOLIST_SIZE):
                if _stop_requested(stop_event):
                    break
                chunk = entries[i : i + CRAWLER_BATCH_VIDEOLIST_SIZE]
                res = await self._fill_chunk(
                    site, client, chunk, op="fill_videolist",
                    stop_event=stop_event,
                )
                filled += res.filled
                failed += res.failed
                affected_all.update(res.affected)
                fill_status_tracker.site_progress(
                    site.id, filled=filled, failed=failed
                )
                if res.blocked_error is not None:
                    blocked_error = res.blocked_error
                    break
        finally:
            await client.aclose()

        if blocked_error is not None:
            # 熔断：没来得及请求的条目记 skipped，不算 failed（根本没尝试过）
            skipped = missing - filled - failed
            fill_status_tracker.site_finished(
                site.id, "blocked",
                filled=filled, failed=failed, skipped=skipped,
                error=blocked_error,
            )
        elif _stop_requested(stop_event):
            # 中途取消：已补数据保留，未处理条目计 skipped
            skipped = missing - filled - failed
            fill_status_tracker.site_finished(
                site.id,
                "partial" if filled > 0 else "blocked",
                filled=filled, failed=failed, skipped=skipped,
                error="已取消",
            )
        else:
            if failed == 0:
                state = "done"
            elif filled > 0:
                state = "partial"
            else:
                state = "failed"
            # 非 blocked 的失败没有异常错误可引用，补一条明确说明，
            # 否则前端在 partial/failed 下只能显示「未知错误」
            site_error = f"{failed} 条未返回详情或请求失败" if failed > 0 else None
            fill_status_tracker.site_finished(
                site.id, state, filled=filled, failed=failed, skipped=0,
                error=site_error,
            )
        await fill_status_tracker.persist(self._db_factory)
        await self._report_fill_progress(progress)

    async def _report_fill_progress(self, progress: ProgressCallback | None) -> None:
        """向协调器上报站点级进度（completed_sites / total_sites + FillStatus）。"""
        if progress is None:
            return
        try:
            snap = fill_status_tracker.snapshot()
            await progress(
                snap["completed_sites"], snap["total_sites"], {"fill": snap}
            )
        except Exception:
            logger.warning("上报补全进度失败", exc_info=True)

    async def _fill_chunk(
        self,
        site: Site,
        client: SourceClient,
        entries: list[dict],
        op: str,
        stop_event: asyncio.Event | None = None,
    ) -> FillChunkResult:
        """处理一批（200 条）缺失条目，内部按 20 条/请求拆分子批。

        请求、挑战页退避与 401/403 判定在 crawler_fetch.fetch_fill_details；
        本方法只负责把已拿到的详情落库并换算 filled/affected（先落库再计数，
        与旧实现一致：任何提前返回前都已请求到的详情都不会白丢）。
        """
        outcome = await fetch_fill_details(
            site,
            client,
            entries,
            op=op,
            stop_event=stop_event,
            challenge_backoff=WAF_CHALLENGE_BACKOFF_SECONDS,
        )

        affected: set[str] = set()
        filled = 0
        if outcome.details:
            async with self._db_factory() as db:
                affected.update(
                    await self._batch_upsert_detail_fields(db, outcome.details)
                )
            filled = len(outcome.details)

        if outcome.failed_ids:
            error = (outcome.blocked_error or "上游未返回详情或请求失败")[:200]
            async with self._db_factory() as db:
                await db.execute(
                    update(VideoCache)
                    .where(
                        VideoCache.site_id == site.id,
                        VideoCache.original_id.in_(outcome.failed_ids),
                        VideoCache.has_detail.is_(False),
                    )
                    .values(detail_error=error, detail_failed_at=_utcnow())
                )
                await db.commit()

        return FillChunkResult(
            affected=affected,
            filled=filled,
            failed=outcome.failed,
            blocked_error=outcome.blocked_error,
        )

    async def check_one_site(self, site: Site) -> bool:
        """检测单个站点是否有更新。返回 True 表示需要刮削。

        单次尝试：SourceClient 与 _fetch_list_page 各带重试，叠加后一次检测
        最多放大成 9 次请求；更新检测靠调度节奏兜底，这里只试一次。
        """
        if not self._running:
            return False
        if self._site_status.get(site.id) in ("full_crawling", "incremental_running"):
            return False

        client = SourceClient(
            site_id=site.id, base_url=site.base_url, name=site.name,
            max_attempts=1,
        )
        try:
            items = await fetch_check_page(client)
        except Exception as exc:
            logger.warning("检测站点 %s 更新失败: %s", site.name, exc)
            return False
        finally:
            await client.aclose()

        return await self.check_list_items(site, items or [])

    async def check_list_items(self, site: Site, items: list[dict]) -> bool:
        """基于已有第一页 list 结果判断站点是否有更新（与调度器共享探测结果）。"""
        if not items:
            return False

        state = await self._load_state()
        first_vod_time = items[0].get("updated_at")
        site_state = state.get("sites", {}).get(str(site.id), {})
        last_vod_time = site_state.get("last_vod_time")

        return bool(
            not last_vod_time or (first_vod_time and first_vod_time > last_vod_time)
        )

    async def check_updates(self):
        """并发检测所有站点（兼容旧调用，由 scheduler 调用）。"""
        async with self._db_factory() as db:
            sites = await self._get_enabled_sites(db)

        results = await asyncio.gather(
            *[self.check_one_site(s) for s in sites], return_exceptions=True
        )
        return [
            site.id for site, has_update in zip(sites, results)
            if has_update is True
        ]

    def get_status(self) -> dict[str, Any]:
        """返回各站点刮削状态。"""
        return {
            "site_status": dict(self._site_status),
            "overall": "running" if self._running else "stopped",
        }

    def get_logs(self) -> list[dict]:
        """返回当天刮削日志（最多 50 条）。"""
        return list(self._logs)

    async def stop(self):
        self._running = False

    # ------------------------------------------------------------------
    # 全量刮削（单站点）
    # ------------------------------------------------------------------

    async def _crawl_site_full(
        self, site: Site, stop_event: asyncio.Event | None = None
    ) -> bool:
        """全量刮削单个站点，返回是否真正完成。

        异常记日志并返回 False（不静默吞成成功）；stop_event 在页边界响应，
        中断的分类不推进 last_vod_time，避免漏抓。
        """
        if self._site_status.get(site.id) in ("full_crawling", "incremental_running"):
            return False

        self._site_status[site.id] = "full_crawling"
        client = SourceClient(
            site_id=site.id, base_url=site.base_url, name=site.name
        )
        affected_norm_titles: set[str] = set()
        blocked_count = 0

        try:
            state = await self._load_state()
            site_state = state.setdefault("sites", {}).setdefault(str(site.id), {})
            cat_states = site_state.setdefault("categories", {})

            async with self._db_factory() as db:
                categories = await self._get_site_categories(db, site)
                filter_rules = await load_filter_rules(db)
            if not categories:
                categories = [None]

            need_videolist: list[dict] = []
            batch_entries: list[dict] = []

            for cat_id in categories:
                if _stop_requested(stop_event):
                    break
                cat_key = str(cat_id) if cat_id else "__all__"
                page = 1
                last_vod_time = None

                while self._running and not _stop_requested(stop_event):
                    start_time = time.time()
                    # 并发拉取多页，减少等待时间
                    results = await self._fetch_list_pages(
                        client,
                        cat_id,
                        page,
                        self.PAGE_CONCURRENCY,
                        op="crawler_full",
                    )

                    reached_end = False
                    page_items_count = 0
                    for items in results:
                        if not items:
                            reached_end = True
                            break

                        page_items_count += len(items)
                        for item in items:
                            entry = self._build_list_entry(site.id, item)
                            if filter_rules.blocks(
                                entry["title"], entry.get("type_name")
                            ):
                                blocked_count += 1
                                continue
                            batch_entries.append(entry)
                            # 全量时统一后补 videolist
                            need_videolist.append(entry)

                        # 批量 upsert list 字段（每 100 条一刷）
                        if len(batch_entries) >= CRAWLER_BATCH_INSERT_SIZE:
                            async with self._db_factory() as db:
                                affected_norm_titles.update(await self._batch_upsert_list_fields(db, batch_entries))
                            batch_entries = []

                        last_vod_time = items[-1].get("updated_at")

                        # 页末检测：返回不足一页说明已到末尾
                        if is_final_page(items):
                            reached_end = True
                            break

                        # 避免内存无限堆积
                        if len(need_videolist) >= CRAWLER_BATCH_VIDEOLIST_SIZE:
                            result = await self._batch_videolist(
                                site, client, need_videolist, op="crawler_full",
                                stop_event=stop_event,
                            )
                            affected_norm_titles.update(result.affected)
                            need_videolist = []

                    # 记录本页日志（全量）
                    await self._add_log(
                        site=site,
                        category=cat_id,
                        page=page,
                        crawl_type="full",
                        items_count=page_items_count,
                        new_count=0,
                        update_count=0,
                        duration_ms=int((time.time() - start_time) * 1000),
                    )

                    if reached_end:
                        break

                    page += self.PAGE_CONCURRENCY

                # 已抓取的数据正常落库
                if batch_entries:
                    async with self._db_factory() as db:
                        affected_norm_titles.update(await self._batch_upsert_list_fields(db, batch_entries))
                    batch_entries = []

                if _stop_requested(stop_event):
                    # 中断的分类不推进 last_vod_time，下次增量会重扫，避免漏抓
                    break
                cat_states[cat_key] = {"last_vod_time": last_vod_time}

            if _stop_requested(stop_event):
                return False

            if need_videolist:
                result = await self._batch_videolist(
                    site, client, need_videolist, op="crawler_full",
                    stop_event=stop_event,
                )
                affected_norm_titles.update(result.affected)

            site_state["status"] = "idle"
            site_state["last_full_crawl"] = _utcnow().isoformat()
            site_state["last_incremental"] = _utcnow().isoformat()
            # 全局 last_vod_time 取各分类最大值
            all_times = [
                cs.get("last_vod_time")
                for cs in cat_states.values()
                if cs.get("last_vod_time")
            ]
            if all_times:
                site_state["last_vod_time"] = max(all_times)

            await self._save_state(state)
            return True

        except Exception as exc:
            logger.warning("全量刮削站点 %s 失败: %s", site.name, exc)
            return False
        finally:
            self._site_status[site.id] = "idle"
            await client.aclose()
            await self._update_stats_cache()
            await self._refresh_aggregated_cache(affected_norm_titles=affected_norm_titles)
            if blocked_count:
                logger.info(
                    "采集过滤 site=%s type=full 拦截 %d 条", site.name, blocked_count
                )

    # ------------------------------------------------------------------
    # 增量刮削（单站点）
    # ------------------------------------------------------------------

    async def _crawl_site_incremental(
        self, site: Site, stop_event: asyncio.Event | None = None
    ) -> bool:
        """增量刮削单个站点，返回是否跑完（False 表示被 stop_event 中断）。

        中断的分类不推进 last_vod_time（由遇旧即停的分支天然保证），
        下次检测会重新扫描，不漏抓。
        """
        state = await self._load_state()
        site_state = state.setdefault("sites", {}).setdefault(str(site.id), {})
        cat_states = site_state.setdefault("categories", {})

        client = SourceClient(
            site_id=site.id, base_url=site.base_url, name=site.name
        )

        affected_norm_titles: set[str] = set()
        blocked_count = 0

        async with self._db_factory() as db:
            categories = await self._get_site_categories(db, site)
            filter_rules = await load_filter_rules(db)
        if not categories:
            categories = [None]

        need_videolist: list[dict] = []
        batch_entries: list[dict] = []

        try:
            for cat_id in categories:
                if _stop_requested(stop_event):
                    return False
                cat_key = str(cat_id) if cat_id else "__all__"
                last_vod_time = cat_states.get(cat_key, {}).get("last_vod_time")

                page = 1
                stopped = False
                new_last_vod_time = None

                while (
                    self._running
                    and not stopped
                    and not _stop_requested(stop_event)
                    and page <= CRAWLER_INCREMENTAL_MAX_PAGES
                ):
                    start_time = time.time()
                    items = await self._fetch_list_page(
                        client, cat_id, page, op="crawler_incremental"
                    )
                    if not items:
                        break

                    # 1. 先过滤：遇旧即停
                    page_items, stopped = split_page_items(items, last_vod_time)

                    page_items_count = len(page_items)
                    new_count = 0
                    update_count = 0

                    # 2. 批量查缓存（一页只查一次数据库）
                    original_ids = [
                        item.get("original_id")
                        for item in page_items
                        if item.get("original_id")
                    ]
                    async with self._db_factory() as db:
                        existing_map = await self._batch_get_cached_items(
                            db, site.id, original_ids
                        )

                    # 3. 逐条判断新增 / 更新 / 跳过
                    for item in page_items:
                        entry = self._build_list_entry(site.id, item)
                        if filter_rules.blocks(
                            entry["title"], entry.get("type_name")
                        ):
                            blocked_count += 1
                            continue
                        existing = existing_map.get(entry["original_id"])
                        item_vod_time = item.get("updated_at")

                        if not existing:
                            new_count += 1
                            batch_entries.append(entry)
                            need_videolist.append(entry)
                        elif existing.source_updated_at != item_vod_time:
                            update_count += 1
                            batch_entries.append(entry)
                            need_videolist.append(entry)
                        # 已有且未变化：跳过，不更新 cached_at

                        # 批量 upsert list 字段（每 100 条一刷）
                        if len(batch_entries) >= CRAWLER_BATCH_INSERT_SIZE:
                            async with self._db_factory() as db:
                                affected_norm_titles.update(
                                    await self._batch_upsert_list_fields(
                                        db, batch_entries
                                    )
                                )
                            batch_entries = []

                    # 记录本页日志（增量）
                    await self._add_log(
                        site=site,
                        category=cat_id,
                        page=page,
                        crawl_type="incremental",
                        items_count=page_items_count,
                        new_count=new_count,
                        update_count=update_count,
                        duration_ms=int((time.time() - start_time) * 1000),
                    )

                    if not stopped:
                        new_last_vod_time = items[-1].get("updated_at")
                        if is_final_page(items):
                            break
                        page += 1

                        if len(need_videolist) >= CRAWLER_BATCH_VIDEOLIST_SIZE:
                            result = await self._batch_videolist(
                                site, client, need_videolist, op="crawler_incremental",
                                stop_event=stop_event,
                            )
                            affected_norm_titles.update(result.affected)
                            need_videolist = []

                # 分类结束：刷新剩余 batch_entries
                if batch_entries:
                    async with self._db_factory() as db:
                        affected_norm_titles.update(await self._batch_upsert_list_fields(db, batch_entries))
                    batch_entries = []

                if new_last_vod_time:
                    cat_states[cat_key] = {"last_vod_time": new_last_vod_time}

            if _stop_requested(stop_event):
                return False

            if need_videolist:
                result = await self._batch_videolist(
                    site, client, need_videolist, op="crawler_incremental",
                    stop_event=stop_event,
                )
                affected_norm_titles.update(result.affected)

            site_state["last_incremental"] = _utcnow().isoformat()
            all_times = [
                cs.get("last_vod_time")
                for cs in cat_states.values()
                if cs.get("last_vod_time")
            ]
            if all_times:
                site_state["last_vod_time"] = max(all_times)

            await self._save_state(state)
            return True

        finally:
            await client.aclose()
            await self._update_stats_cache()
            await self._refresh_aggregated_cache(affected_norm_titles=affected_norm_titles)
            if blocked_count:
                logger.info(
                    "采集过滤 site=%s type=incremental 拦截 %d 条",
                    site.name,
                    blocked_count,
                )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    async def _get_enabled_sites(self, db: AsyncSession) -> list[Site]:
        result = await db.execute(
            select(Site).where(Site.enabled.is_(True)).order_by(Site.sort)
        )
        return list(result.scalars().all())

    async def _get_site_categories(self, db: AsyncSession, site: Site) -> list:
        """获取站点最新一次快照里的全部远程子分类 id（与挂载关系无关）。"""
        latest = (
            await db.execute(
                select(func.max(SiteRemoteCategory.last_seen_at)).where(
                    SiteRemoteCategory.site_id == site.id
                )
            )
        ).scalar()
        if latest is None:
            return []
        rows = (
            await db.execute(
                select(SiteRemoteCategory.remote_id)
                .where(
                    SiteRemoteCategory.site_id == site.id,
                    SiteRemoteCategory.last_seen_at == latest,
                )
                .order_by(SiteRemoteCategory.sort, SiteRemoteCategory.id)
            )
        ).all()
        return [row[0] for row in rows]

    async def _fetch_list_page(
        self, client: SourceClient, cat_id, page: int, op: str = "unknown"
    ) -> list[dict]:
        """请求单页 list（重试与挑战页退避在 crawler_fetch.fetch_list_page）。

        退避/重试参数从本模块全局读取，保持
        `crawler.WAF_CHALLENGE_BACKOFF_SECONDS` 的 monkeypatch 语义。
        """
        return await fetch_list_page(
            client,
            cat_id,
            page,
            op=op,
            challenge_backoff=WAF_CHALLENGE_BACKOFF_SECONDS,
            retry_max_attempts=RETRY_MAX_ATTEMPTS,
            retry_base_delay=RETRY_BASE_DELAY_SECONDS,
        )

    async def _fetch_list_pages(
        self,
        client: SourceClient,
        cat_id,
        start_page: int,
        count: int,
        op: str = "unknown",
    ) -> list[list[dict]]:
        """并发拉取分页窗口（分页并发在 crawler_fetch.fetch_list_pages）。"""
        return await fetch_list_pages(
            client,
            cat_id,
            start_page,
            count,
            op=op,
            challenge_backoff=WAF_CHALLENGE_BACKOFF_SECONDS,
            retry_max_attempts=RETRY_MAX_ATTEMPTS,
            retry_base_delay=RETRY_BASE_DELAY_SECONDS,
        )

    async def _batch_videolist(
        self,
        site: Site,
        client: SourceClient,
        entries: list[dict],
        op: str = "unknown",
        stop_event: asyncio.Event | None = None,
    ) -> BatchVideolistResult:
        """批量 videolist 补充 detail 字段，在子批边界响应取消。"""
        affected: set[str] = set()
        filled = 0
        for i in range(0, len(entries), self.BATCH_SIZE):
            if _stop_requested(stop_event):
                break
            batch = entries[i : i + self.BATCH_SIZE]
            detail_entries: list[dict] = []

            # 每个 videolist 请求最多 20 个 ID，避免站点截断
            for j in range(0, len(batch), CRAWLER_VIDEOLIST_BATCH_SIZE):
                if _stop_requested(stop_event):
                    break
                sub_batch = batch[j : j + CRAWLER_VIDEOLIST_BATCH_SIZE]
                ids = [e["original_id"] for e in sub_batch]

                try:
                    details = await fetch_videolist(client, ids, op=op)
                    detail_entries.extend(
                        match_detail_entries(site.id, sub_batch, details).entries
                    )
                except Exception as exc:
                    logger.warning("批量 videolist 站点 %s 失败: %s", site.name, exc)

            if detail_entries:
                async with self._db_factory() as db:
                    batch_affected = await self._batch_upsert_detail_fields(db, detail_entries)
                    affected.update(batch_affected)
                filled += len(detail_entries)

        return BatchVideolistResult(affected=affected, filled=filled)

    # ------------------------------------------------------------------
    # 兼容转发：持久化实现在 crawler_persist.py
    # ------------------------------------------------------------------

    async def _get_cached_item(
        self, db: AsyncSession, site_id: int, original_id: str
    ) -> VideoCache | None:
        return await get_cached_item(db, site_id, original_id)

    async def _batch_get_cached_items(
        self, db: AsyncSession, site_id: int, original_ids: list[str]
    ) -> dict[str, VideoCache]:
        """批量查询缓存记录，返回 original_id -> VideoCache 的映射。"""
        return await batch_get_cached_items(db, site_id, original_ids)

    async def _evict_if_overflow(self, db: AsyncSession) -> None:
        """取消 LRU 淘汰：本机/局域网部署，磁盘空间不是瓶颈，完整保留刮削数据。"""
        await evict_if_overflow(db)

    # ------------------------------------------------------------------
    # 数据构建（实现在 crawler_fetch.py）
    # ------------------------------------------------------------------

    @staticmethod
    def _build_list_entry(site_id: int, item: dict) -> dict:
        return build_list_entry(site_id, item)

    @staticmethod
    def _build_detail_entry(site_id: int, item: dict) -> dict:
        return build_detail_entry(site_id, item)

    # ------------------------------------------------------------------
    # DB upsert（实现在 crawler_persist.py）
    # ------------------------------------------------------------------

    async def _upsert_list_fields(self, db: AsyncSession, entry: dict):
        await upsert_list_fields(db, entry)

    async def _upsert_detail_fields(self, db: AsyncSession, entry: dict):
        await upsert_detail_fields(db, entry)

    async def _execute_upsert_with_retry(
        self, db: AsyncSession, stmt, label: str
    ) -> bool:
        """执行 upsert 并提交，带重试；退避常量在模块级解析以支持测试替换。"""
        return await execute_upsert_with_retry(
            db,
            stmt,
            label,
            retry_base_delay=RETRY_BASE_DELAY_SECONDS,
            retry_max_attempts=RETRY_MAX_ATTEMPTS,
        )

    async def _batch_upsert_list_fields(
        self, db: AsyncSession, entries: list[dict]
    ) -> set[str]:
        # 退避参数从本模块全局解析：测试会 monkeypatch
        # crawler.RETRY_BASE_DELAY_SECONDS，不能改成 persist 模块内的默认值
        return await batch_upsert_list_fields(
            db,
            entries,
            retry_base_delay=RETRY_BASE_DELAY_SECONDS,
            retry_max_attempts=RETRY_MAX_ATTEMPTS,
        )

    async def _batch_upsert_detail_fields(
        self, db: AsyncSession, entries: list[dict]
    ) -> set[str]:
        return await batch_upsert_detail_fields(
            db,
            entries,
            retry_base_delay=RETRY_BASE_DELAY_SECONDS,
            retry_max_attempts=RETRY_MAX_ATTEMPTS,
        )

    # ------------------------------------------------------------------
    # 日志与状态（实现在 crawler_state.py）
    # ------------------------------------------------------------------

    async def _add_log(
        self,
        *,
        site: Site,
        category: str | int | None,
        page: int,
        crawl_type: str,
        items_count: int,
        new_count: int,
        update_count: int,
        duration_ms: int,
    ):
        """记录单页刮削日志，仅保留当天日志，最多 50 条。"""
        self._logs = await add_log(
            self._logs,
            self._db_factory,
            site=site,
            category=category,
            page=page,
            crawl_type=crawl_type,
            items_count=items_count,
            new_count=new_count,
            update_count=update_count,
            duration_ms=duration_ms,
        )

    async def _load_state(self) -> dict:
        return await load_state(self._db_factory, self.STATE_KEY)

    async def _save_state(self, state: dict):
        await save_state(self._db_factory, self.STATE_KEY, state)

    async def _update_stats_cache(self, force: bool = False):
        """将统计结果预计算并写入 AppConfig，供看板 O(1) 读取。"""
        await update_stats_cache(self._db_factory, self.STATS_KEY, force=force)

    async def _append_history_snapshot(self, db, total: int, with_detail: int):
        """向 crawler_stats_history 追加一个快照，保留最近 30 天。"""
        await append_history_snapshot(db, total, with_detail)

    # ------------------------------------------------------------------
    # 预聚合缓存刷新（实现在 crawler_persist.py）
    # ------------------------------------------------------------------

    async def _refresh_aggregated_cache(
        self, affected_norm_titles: set[str] | None = None
    ):
        """刷新预聚合缓存：增量刷新，带 60 秒防抖。"""
        await refresh_aggregated_cache(
            self._db_factory,
            self._pending_norm_titles,
            self._refresh_lock,
            affected_norm_titles,
            refresh_fn=refresh_aggregated_view,
        )
