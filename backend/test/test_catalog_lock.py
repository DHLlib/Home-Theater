"""采集互斥（catalog lane）与通道分池测试。"""
import asyncio

import pytest

from app.services.operations import catalog_lock
from app.services.operations.channel import ChannelLimiter


async def test_exclusive_and_shared_are_mutually_exclusive():
    assert await catalog_lock.acquire_operation_lock("full_crawl", timeout=1)
    try:
        async with catalog_lock.catalog_shared_guard(1, timeout=0.05) as ok:
            assert ok is False
    finally:
        await catalog_lock.release_operation_lock("full_crawl")

    async with catalog_lock.catalog_shared_guard(1, timeout=1) as ok:
        assert ok is True
        assert (
            await catalog_lock.acquire_operation_lock("cleanup", timeout=0.2) is False
        )
    assert await catalog_lock.acquire_operation_lock("cleanup", timeout=1)
    await catalog_lock.release_operation_lock("cleanup")


async def test_shared_lane_is_site_exclusive_but_allows_other_sites():
    async with catalog_lock.catalog_shared_guard(1, timeout=1) as first:
        assert first is True
        async with catalog_lock.catalog_shared_guard(1, timeout=0.05) as same_site:
            assert same_site is False
        async with catalog_lock.catalog_shared_guard(2, timeout=0.2) as other_site:
            assert other_site is True


async def test_release_with_wrong_operation_is_noop():
    assert await catalog_lock.acquire_operation_lock("op-a", timeout=1)
    try:
        await catalog_lock.release_operation_lock("op-b")
        assert catalog_lock.is_operation_in_progress() == "op-a"
    finally:
        await catalog_lock.release_operation_lock("op-a")
    assert catalog_lock.is_operation_in_progress() is None


def test_aggregation_concurrent_operation_allowlist():
    assert catalog_lock.is_aggregation_blocked_by_operation(None) is False
    assert (
        catalog_lock.is_aggregation_blocked_by_operation("full_crawl_all") is False
    )
    assert (
        catalog_lock.is_aggregation_blocked_by_operation("fill_videolist_1") is False
    )
    assert (
        catalog_lock.is_aggregation_blocked_by_operation("cleanup_expired_2") is False
    )
    assert (
        catalog_lock.is_aggregation_blocked_by_operation("ingest_filter_purge") is False
    )
    assert (
        catalog_lock.is_aggregation_blocked_by_operation("delete_site_1") is True
    )
    assert catalog_lock.is_aggregation_blocked_by_operation("unknown_op") is True


async def _enter(limiter: ChannelLimiter, label: str) -> bool:
    async with limiter.slot(priority=1, label=label):
        return True


async def test_channel_pools_are_capped_separately():
    limiter = ChannelLimiter(limit=3, pool_limits={"probe": 1, "crawl": 2})

    async with limiter.slot(priority=1, label="health.probe"):
        async with limiter.slot(priority=1, label="crawl.incremental"):
            # crawl 池上限 2：再占一个，随后总量与两个池子都满了
            async with limiter.slot(priority=1, label="crawl.incremental"):
                snap = limiter.snapshot()
                assert snap["active"] == 3
                assert snap["active_pools"] == {"probe": 1, "crawl": 2}
                # probe 池已满（上限 1），第二个 probe 必须等待
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        _enter(limiter, "health.probe"), timeout=0.1
                    )
                # 总量 3 已满，新的 crawl 也等待
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        _enter(limiter, "crawl.incremental"), timeout=0.1
                    )

    snap = limiter.snapshot()
    assert snap["active"] == 0
    assert snap["active_pools"] == {}
