"""采集通道预算：单进程内对爬虫、补全、探测共用的并发槽位限流。

不是数据一致性锁；站点写互斥仍由 Crawler._site_status / 全局操作锁负责。
这里只回答“同时允许多少个采集站点占用网络和数据库”，并支持优先级。
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from app.constants import CRAWLER_CHANNEL_POOL_LIMITS, CRAWLER_CHANNEL_TOTAL

# 标签 → 池子；池子之间互不挤占，总并发仍受 CRAWLER_CHANNEL_TOTAL 约束
POOL_BY_LABEL = {
    "health.probe": "probe",
    "batch.check": "interactive",
}
DEFAULT_POOL = "crawl"


@dataclass(order=True)
class _Waiter:
    priority: int
    seq: int
    future: asyncio.Future = field(compare=False)
    label: str = field(compare=False)
    pool: str = field(compare=False)
    acquired: bool = field(default=False, compare=False)


class ChannelLimiter:
    def __init__(
        self,
        limit: int = CRAWLER_CHANNEL_TOTAL,
        pool_limits: dict[str, int] | None = None,
    ) -> None:
        self.limit = max(1, int(limit))
        self.pool_limits = {
            pool: max(1, int(value))
            for pool, value in (pool_limits or CRAWLER_CHANNEL_POOL_LIMITS).items()
        }
        self._active = 0
        self._active_pools: dict[str, int] = {}
        self._seq = itertools.count()
        self._waiters: list[_Waiter] = []
        self._active_labels: dict[str, int] = {}

    def _can_enter(self, pool: str) -> bool:
        if self._active >= self.limit:
            return False
        pool_limit = self.pool_limits.get(pool)
        if pool_limit is not None and self._active_pools.get(pool, 0) >= pool_limit:
            return False
        return True

    def _take(self, label: str, pool: str) -> None:
        self._active += 1
        self._active_labels[label] = self._active_labels.get(label, 0) + 1
        self._active_pools[pool] = self._active_pools.get(pool, 0) + 1

    async def _acquire(self, priority: int, label: str, pool: str) -> None:
        if self._can_enter(pool):
            self._take(label, pool)
            return

        loop = asyncio.get_running_loop()
        waiter = _Waiter(
            priority=int(priority),
            seq=next(self._seq),
            future=loop.create_future(),
            label=label,
            pool=pool,
        )
        heapq.heappush(self._waiters, waiter)
        try:
            await waiter.future
        except asyncio.CancelledError:
            # release 可能已经把槽位转给这个 future；取消后必须归还
            if waiter.acquired:
                self._release(label, pool)
            raise

    def _release(self, label: str, pool: str) -> None:
        self._active = max(0, self._active - 1)
        current = self._active_labels.get(label, 0)
        if current <= 1:
            self._active_labels.pop(label, None)
        else:
            self._active_labels[label] = current - 1
        pool_current = self._active_pools.get(pool, 0)
        if pool_current <= 1:
            self._active_pools.pop(pool, None)
        else:
            self._active_pools[pool] = pool_current - 1

        skipped: list[_Waiter] = []
        while self._waiters:
            waiter = heapq.heappop(self._waiters)
            if waiter.future.cancelled():
                continue
            if waiter.future.done():
                continue
            if not self._can_enter(waiter.pool):
                skipped.append(waiter)
                continue
            self._take(waiter.label, waiter.pool)
            waiter.acquired = True
            waiter.future.set_result(None)
            break
        for waiter in skipped:
            heapq.heappush(self._waiters, waiter)

    @asynccontextmanager
    async def slot(self, *, priority: int, label: str = "crawl", pool: str | None = None):
        target_pool = pool or POOL_BY_LABEL.get(label, DEFAULT_POOL)
        await self._acquire(priority, label, target_pool)
        try:
            yield
        finally:
            self._release(label, target_pool)

    def snapshot(self) -> dict:
        by_priority: dict[str, int] = {}
        for waiter in self._waiters:
            if waiter.future.cancelled():
                continue
            key = str(waiter.priority)
            by_priority[key] = by_priority.get(key, 0) + 1
        return {
            "limit": self.limit,
            "active": self._active,
            "waiting": sum(by_priority.values()),
            "active_labels": dict(self._active_labels),
            "waiting_by_priority": by_priority,
            "pool_limits": dict(self.pool_limits),
            "active_pools": dict(self._active_pools),
        }


_channel_limiter = ChannelLimiter()


def get_channel_limiter() -> ChannelLimiter:
    return _channel_limiter


def channel_snapshot() -> dict:
    return _channel_limiter.snapshot()
