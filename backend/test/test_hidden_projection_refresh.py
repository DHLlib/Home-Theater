"""hidden_videos 冷启动降级与后台重建单飞语义。"""
from __future__ import annotations

import asyncio
import contextlib
import time

import pytest_asyncio
import pytest
from sqlalchemy.exc import DBAPIError

from app.api.videos import common as videos_common


@pytest_asyncio.fixture(autouse=True)
async def _isolate_hidden_projection_state(monkeypatch):
    monkeypatch.setattr(videos_common, "_hidden_cache", None)
    monkeypatch.setattr(videos_common, "_hidden_refresh_task", None)
    monkeypatch.setattr(videos_common, "_hidden_stale", True)
    monkeypatch.setattr(videos_common, "_hidden_backoff_until", 0.0)
    monkeypatch.setattr(videos_common, "_hidden_refresh_lock", asyncio.Lock())
    yield
    task = videos_common._hidden_refresh_task
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class _DisabledCategoryDb:
    async def scalar(self, _statement):
        return True


def _disable_site_lookup(monkeypatch):
    async def no_disabled_sites(_db):
        return []

    monkeypatch.setattr(videos_common, "_disabled_site_ids", no_disabled_sites)


async def test_cold_cache_schedules_but_never_waits_for_slow_rebuild(monkeypatch):
    _disable_site_lookup(monkeypatch)
    started = asyncio.Event()

    async def slow_refresh():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(videos_common, "refresh_hidden_videos", slow_refresh)
    begin = time.monotonic()
    assert await asyncio.wait_for(
        videos_common._hidden_video_filter(_DisabledCategoryDb()), timeout=0.5
    ) is True
    elapsed = time.monotonic() - begin

    assert elapsed < 0.5
    task = videos_common._hidden_refresh_task
    assert task is not None and not task.done()
    await asyncio.wait_for(started.wait(), timeout=0.5)


async def test_cold_cache_respects_backoff_and_retries_after_it_expires(monkeypatch):
    _disable_site_lookup(monkeypatch)
    started = asyncio.Event()

    async def slow_refresh():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(videos_common, "refresh_hidden_videos", slow_refresh)
    monkeypatch.setattr(
        videos_common, "_hidden_backoff_until", time.monotonic() + 60.0
    )
    assert await videos_common._hidden_video_filter(_DisabledCategoryDb()) is True
    await asyncio.sleep(0)
    assert not started.is_set()
    assert videos_common._hidden_refresh_task is None

    monkeypatch.setattr(videos_common, "_hidden_backoff_until", 0.0)
    assert await videos_common._hidden_video_filter(_DisabledCategoryDb()) is True
    await asyncio.wait_for(started.wait(), timeout=0.5)
    assert videos_common._hidden_refresh_task is not None


class _FakeHiddenDb:
    def __init__(self, factory):
        self.factory = factory

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def scalar(self, _statement):
        return False

    async def execute(self, statement, *_args):
        if "DELETE FROM hidden_videos" in str(statement):
            self.factory.delete_count += 1

    async def commit(self):
        return None


class _FakeSessionFactory:
    def __init__(self):
        self.session_count = 0
        self.delete_count = 0

    def __call__(self):
        self.session_count += 1
        return _FakeHiddenDb(self)


class _DeadlockOnceDb(_FakeHiddenDb):
    async def execute(self, statement, *args):
        if self.factory.failures == 0:
            self.factory.failures += 1
            raise self.factory.error
        return await super().execute(statement, *args)


class _DeadlockOnceSessionFactory(_FakeSessionFactory):
    def __init__(self, error: DBAPIError):
        super().__init__()
        self.error = error
        self.failures = 0

    def __call__(self):
        self.session_count += 1
        return _DeadlockOnceDb(self)


class _FakeDeadlockError(Exception):
    pgcode = "40P01"


def _deadlock_dbapi_error() -> DBAPIError:
    return DBAPIError("INSERT INTO hidden_videos ...", {}, _FakeDeadlockError())


async def test_hidden_refresh_retries_deadlock_and_succeeds(monkeypatch):
    factory = _DeadlockOnceSessionFactory(_deadlock_dbapi_error())
    monkeypatch.setattr(videos_common, "async_session_factory", factory)
    monkeypatch.setattr(videos_common, "_HIDDEN_REFRESH_DEBOUNCE", 0.0)

    await videos_common.refresh_hidden_videos()

    assert factory.failures == 1
    assert factory.session_count == 2
    assert videos_common._hidden_projection_is_fresh() is True


async def test_hidden_refresh_does_not_swallow_non_deadlock_db_errors(monkeypatch):
    error = DBAPIError("bad statement", {}, RuntimeError("syntax error"))
    factory = _DeadlockOnceSessionFactory(error)
    monkeypatch.setattr(videos_common, "async_session_factory", factory)
    monkeypatch.setattr(videos_common, "_HIDDEN_REFRESH_DEBOUNCE", 0.0)

    with pytest.raises(DBAPIError):
        await videos_common.refresh_hidden_videos()

    assert factory.failures == 1
    assert factory.session_count == 1


async def test_queued_refreshers_double_check_and_rebuild_only_once(monkeypatch):
    factory = _FakeSessionFactory()
    monkeypatch.setattr(videos_common, "async_session_factory", factory)
    lock = videos_common._hidden_refresh_lock

    await lock.acquire()
    try:
        first = asyncio.create_task(videos_common.refresh_hidden_videos())
        second = asyncio.create_task(videos_common.refresh_hidden_videos())
        # 两个调用都先通过锁外检查，再排到同一把锁上。
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    finally:
        lock.release()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=1.0)

    assert factory.session_count == 1
    assert factory.delete_count == 1
    assert videos_common._hidden_projection_is_fresh() is True


async def test_invalidation_marks_stale_and_still_schedules_background(monkeypatch):
    started = asyncio.Event()

    async def slow_refresh():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(videos_common, "refresh_hidden_videos", slow_refresh)
    monkeypatch.setattr(videos_common, "_hidden_cache", (time.monotonic(), []))
    monkeypatch.setattr(videos_common, "_hidden_stale", False)

    videos_common.invalidate_hidden_video_cache()

    assert videos_common._hidden_stale is True
    task = videos_common._hidden_refresh_task
    assert task is not None and not task.done()
    await asyncio.wait_for(started.wait(), timeout=1.0)
