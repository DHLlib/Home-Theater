"""聚合待办队列与唯一聚合 worker。"""
import asyncio

import pytest
from sqlalchemy import select

from app.models import AggregatedDirtyTitle, Site
from app.services.catalog import aggregation_queue

from conftest import async_session_factory


async def _make_site(db, site_id: int = 1) -> None:
    db.add(Site(id=site_id, name=f"site-{site_id}", base_url="http://s.test"))
    await db.commit()


async def _dirty_titles(db) -> set[str]:
    db.expire_all()
    rows = (await db.execute(select(AggregatedDirtyTitle.norm_title))).scalars().all()
    return set(rows)


async def test_mark_dirty_dedupes_and_refreshes_timestamp(db_session):
    await aggregation_queue.mark_dirty_titles(db_session, ["A", "B", "A", ""])
    await db_session.commit()
    assert await _dirty_titles(db_session) == {"A", "B"}

    first = await db_session.get(AggregatedDirtyTitle, "A")
    first_updated = first.updated_at
    await asyncio.sleep(0.01)
    await aggregation_queue.mark_dirty_titles(db_session, ["A"])
    await db_session.commit()
    db_session.expire_all()
    again = await db_session.get(AggregatedDirtyTitle, "A")
    assert again.updated_at > first_updated


async def test_process_dirty_titles_in_batches_and_deletes(db_session, monkeypatch):
    await aggregation_queue.mark_dirty_titles(db_session, ["t1", "t2", "t3"])
    await db_session.commit()

    calls: list[set[str]] = []

    async def fake_refresh(db, affected_norm_titles=None):
        calls.append(set(affected_norm_titles or set()))
        return True

    monkeypatch.setattr(aggregation_queue, "refresh_aggregated_view", fake_refresh)

    outcome = await aggregation_queue.process_dirty_titles(
        async_session_factory, batch_size=2
    )

    assert outcome == {"batches": 2, "titles": 3, "blocked": False}
    assert [len(batch) for batch in calls] == [2, 1]
    assert await _dirty_titles(db_session) == set()


async def test_blocked_refresh_keeps_dirty_titles(db_session, monkeypatch):
    await aggregation_queue.mark_dirty_titles(db_session, ["A", "B"])
    await db_session.commit()

    async def blocked_refresh(db, affected_norm_titles=None):
        return False

    monkeypatch.setattr(aggregation_queue, "refresh_aggregated_view", blocked_refresh)

    outcome = await aggregation_queue.process_dirty_titles(async_session_factory)

    assert outcome == {"batches": 0, "titles": 0, "blocked": True}
    assert await _dirty_titles(db_session) == {"A", "B"}


async def test_refresh_during_batch_keeps_newer_marker(db_session, monkeypatch):
    """刷新期间被重新登记的标题不能被这一批的删除误删。"""
    await aggregation_queue.mark_dirty_titles(db_session, ["A", "B"])
    await db_session.commit()

    calls = 0
    batches: list[set[str]] = []

    async def re_mark_once(db, affected_norm_titles=None):
        nonlocal calls
        calls += 1
        batches.append(set(affected_norm_titles or set()))
        if calls == 1:
            await asyncio.sleep(0.01)
            async with async_session_factory() as other:
                await aggregation_queue.mark_dirty_titles(other, ["A"])
                await other.commit()
            return True
        # 第二轮（重新登记的 A）故意阻塞，便于断言它没有被第一轮吞掉
        return False

    monkeypatch.setattr(
        aggregation_queue, "refresh_aggregated_view", re_mark_once
    )

    outcome = await aggregation_queue.process_dirty_titles(
        async_session_factory, batch_size=10
    )

    assert outcome["blocked"] is True
    assert calls == 2
    assert batches == [{"A", "B"}, {"A"}]
    # A 被重新登记过，保留；B 已被消费
    assert await _dirty_titles(db_session) == {"A"}


def test_notify_without_worker_is_noop():
    aggregation_queue.notify_aggregation_dirty()
