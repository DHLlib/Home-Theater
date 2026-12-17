"""聚合待办队列与唯一聚合 worker。

所有写入 video_cache 的任务不在结束时直接调用聚合刷新，而是在**同一个事务**里
把受影响的 norm_title 登记到 `aggregated_dirty_titles`；由这里唯一的 worker 按批
消费。刷新被独占操作阻塞、另一进程正在重建或进程重启时，待办仍留在表里可重放。

单批大小受 `AGGREGATION_DIRTY_BATCH_SIZE` 限制，正常路径不再出现「受影响标题超过
阈值就退化成全量重建」。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as insert_cls
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    AGGREGATION_DIRTY_BATCH_SIZE,
    AGGREGATION_DIRTY_MARK_BATCH_SIZE,
    AGGREGATION_WORKER_POLL_SECONDS,
    AGGREGATION_WORKER_RETRY_SECONDS,
)
from app.models import AggregatedDirtyTitle, _utcnow
from app.services.catalog.aggregator import refresh_aggregated_view
from app.services.operations.catalog_lock import (
    is_aggregation_blocked_by_operation,
    is_operation_in_progress,
)

logger = logging.getLogger(__name__)

_dirty_event: asyncio.Event | None = None


def notify_aggregation_dirty() -> None:
    """唤醒聚合 worker（没有启动 worker 时为空操作）。"""
    event = _dirty_event
    if event is not None:
        event.set()


async def mark_dirty_titles(db: AsyncSession, norm_titles: Iterable[str]) -> int:
    """在当前事务里登记受影响的 norm_title；重复登记刷新 updated_at。"""
    titles = sorted({title for title in norm_titles if title})
    if not titles:
        return 0
    now = _utcnow()
    total = 0
    for i in range(0, len(titles), AGGREGATION_DIRTY_MARK_BATCH_SIZE):
        chunk = titles[i : i + AGGREGATION_DIRTY_MARK_BATCH_SIZE]
        stmt = insert_cls(AggregatedDirtyTitle).values(
            [{"norm_title": title, "updated_at": now} for title in chunk]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["norm_title"],
            set_={"updated_at": now},
        )
        result = await db.execute(stmt)
        total += int(result.rowcount or 0)
    return total


async def process_dirty_titles(
    db_factory,
    *,
    batch_size: int | None = None,
    max_batches: int | None = None,
) -> dict:
    """消费脏标题（默认一直消费到空）；返回 {"batches", "titles", "blocked"}。

    blocked=True 表示刷新被阻塞（独占操作、其它进程重建）或异常，待办保留。
    删除只针对本轮读到时间戳及之前的行，刷新期间新登记的不会被误删。
    """
    size = batch_size or AGGREGATION_DIRTY_BATCH_SIZE
    batches = 0
    titles_done = 0
    blocked = False

    while max_batches is None or batches < max_batches:
        async with db_factory() as db:
            rows = (
                await db.execute(
                    select(
                        AggregatedDirtyTitle.norm_title,
                        AggregatedDirtyTitle.updated_at,
                    )
                    .order_by(
                        AggregatedDirtyTitle.updated_at,
                        AggregatedDirtyTitle.norm_title,
                    )
                    .limit(size)
                )
            ).all()
            if not rows:
                break
            titles = [row[0] for row in rows]
            snapshot = max(row[1] for row in rows)

            try:
                refreshed = await refresh_aggregated_view(
                    db, affected_norm_titles=set(titles)
                )
            except Exception:  # noqa: BLE001
                logger.exception("聚合脏标题批次刷新异常")
                blocked = True
                await db.rollback()
                break
            if not refreshed:
                blocked = True
                break

            await db.execute(
                delete(AggregatedDirtyTitle).where(
                    AggregatedDirtyTitle.norm_title.in_(titles),
                    AggregatedDirtyTitle.updated_at <= snapshot,
                )
            )
            await db.commit()
            batches += 1
            titles_done += len(titles)
            await asyncio.sleep(0)

    return {"batches": batches, "titles": titles_done, "blocked": blocked}


async def _wait_for_dirty(event: asyncio.Event, timeout: float) -> None:
    if event.is_set():
        event.clear()
        return
    event.clear()
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass


async def run_aggregation_worker(db_factory) -> None:
    """唯一聚合 worker：消费 aggregated_dirty_titles，被阻塞时退避重试。"""
    global _dirty_event
    event = asyncio.Event()
    _dirty_event = event
    logger.info("聚合 worker 已启动")
    try:
        while True:
            if is_aggregation_blocked_by_operation(is_operation_in_progress()):
                await _wait_for_dirty(event, AGGREGATION_WORKER_POLL_SECONDS)
                continue
            try:
                from app.services.catalog.aggregation_rebuild import (
                    rebuild_blocks_dirty,
                )

                if await rebuild_blocks_dirty(db_factory):
                    await _wait_for_dirty(event, AGGREGATION_WORKER_RETRY_SECONDS)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("检查聚合重建状态失败")
                await asyncio.sleep(AGGREGATION_WORKER_RETRY_SECONDS)
                continue
            try:
                outcome = await process_dirty_titles(db_factory)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("聚合 worker 处理异常")
                await asyncio.sleep(AGGREGATION_WORKER_RETRY_SECONDS)
                continue

            if outcome["blocked"]:
                await asyncio.sleep(AGGREGATION_WORKER_RETRY_SECONDS)
                continue
            if outcome["batches"] == 0:
                await _wait_for_dirty(event, AGGREGATION_WORKER_POLL_SECONDS)
    finally:
        if _dirty_event is event:
            _dirty_event = None
        logger.info("聚合 worker 已停止")
