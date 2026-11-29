"""采集通道预算的并发/优先级/取消单元测试。"""
import asyncio

import pytest

from app.services.operations.channel import ChannelLimiter


async def test_channel_priority_orders_waiters():
    limiter = ChannelLimiter(limit=1)
    entered: list[str] = []
    started = asyncio.Event()

    async def worker(name: str, priority: int) -> None:
        async with limiter.slot(priority=priority, label=name):
            entered.append(name)
            started.set()
            await asyncio.sleep(0.01)

    async with limiter.slot(priority=50, label="holder"):
        low = asyncio.create_task(worker("low", 40))
        await asyncio.sleep(0)
        high = asyncio.create_task(worker("high", 10))
        await asyncio.sleep(0)
        snapshot = limiter.snapshot()
        assert snapshot["active"] == 1
        assert snapshot["waiting"] == 2
        assert snapshot["waiting_by_priority"] == {"10": 1, "40": 1}

    await asyncio.gather(low, high)
    assert entered == ["high", "low"]
    assert limiter.snapshot()["active"] == 0
    assert started.is_set()


async def test_channel_cancelled_waiter_does_not_leak_slot():
    limiter = ChannelLimiter(limit=1)
    entered: list[str] = []

    async def worker() -> None:
        async with limiter.slot(priority=10, label="cancelled"):
            entered.append("unexpected")

    async with limiter.slot(priority=50, label="holder"):
        waiting = asyncio.create_task(worker())
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

    assert entered == []
    assert limiter.snapshot()["active"] == 0
    assert limiter.snapshot()["waiting"] == 0
