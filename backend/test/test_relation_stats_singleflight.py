"""关系词频统计并发刷新单飞测试。"""
import asyncio

from app.services.discovery import relations as rel


class _FakeResult:
    def all(self):
        return []


class _FakeDb:
    def __init__(self):
        self.execute_calls = 0
        self.scalar_calls = 0

    async def execute(self, *args, **kwargs):
        self.execute_calls += 1
        await asyncio.sleep(0)
        return _FakeResult()

    async def scalar(self, *args, **kwargs):
        self.scalar_calls += 1
        await asyncio.sleep(0)
        return 0


async def test_keyword_stats_concurrent_calls_scan_once():
    rel._keyword_stats_cache.clear()
    db = _FakeDb()
    try:
        results = await asyncio.gather(
            rel._keyword_stats(db),
            rel._keyword_stats(db),
            rel._keyword_stats(db),
        )
    finally:
        rel._keyword_stats_cache.clear()

    assert results == [({}, 1), ({}, 1), ({}, 1)]
    assert db.execute_calls == 1
    assert db.scalar_calls == 1
