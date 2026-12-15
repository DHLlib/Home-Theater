"""统一站点维护调度测试。

覆盖：
- 同站同轮健康 + 更新检测只有一次网络调用（共享 probe 的 items）
- 网络/解析失败记 error，绝不按 unchanged 进入 miss 退避
- 禁用站只做健康检测，不查内容更新
- 每站点一行调度状态持久化，旧 AppConfig JSON 可迁移
- 增量抓取持久队列：入队去重、按站点认领、释放与 FIFO 轮转
"""
import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, update

import app.services.operations.scheduler as scheduler
from app.models import (
    AppConfig,
    PendingCrawlSite,
    Site,
    SiteHealthCounter,
    SiteMaintenanceState,
    SiteProbeLog,
)
from app.services.sources.health import ProbeResult

from conftest import async_session_factory


@pytest.fixture(autouse=True)
def _reset_scheduler_state(monkeypatch):
    monkeypatch.setattr(scheduler, "async_session_factory", async_session_factory)
    monkeypatch.setattr(scheduler, "crawler", None)

    async def _noop(*args, **kwargs):
        return None

    # 健康回调（自动禁用/恢复）沿用旧实现，这里打桩避免计数器/通知干扰
    monkeypatch.setattr(scheduler, "_on_probe_success", _noop)
    monkeypatch.setattr(scheduler, "_on_probe_failure", _noop)
    monkeypatch.setattr(scheduler.playback_guard, "wait_until_idle", _noop)


async def _make_site(db, site_id: int, *, enabled: bool = True) -> Site:
    site = Site(
        id=site_id,
        name=f"site-{site_id}",
        base_url=f"http://site{site_id}.test",
        enabled=enabled,
        sort=0,
    )
    db.add(site)
    await db.commit()
    return site


async def _seed_state(db, site_id: int, **fields) -> SiteMaintenanceState:
    state = SiteMaintenanceState(site_id=site_id, **fields)
    db.add(state)
    await db.commit()
    return state


async def _get_state(db, site_id: int) -> SiteMaintenanceState:
    db.expire_all()
    return await db.get(SiteMaintenanceState, site_id)


class _FakeCrawler:
    """记录 check_list_items 调用；results: site_id -> bool | str | Exception。"""

    def __init__(self, results: dict | None = None):
        self.results = results or {}
        self.calls: list[tuple[int, list]] = []

    async def check_list_items(self, site, items):
        self.calls.append((site.id, items))
        result = self.results.get(site.id, False)
        if isinstance(result, Exception):
            raise result
        return result


def _patch_probe(monkeypatch, results: dict[int, ProbeResult], calls: dict) -> None:
    async def _fake_probe(site_id, base_url, name="", timeout=5.0, max_attempts=1):
        calls[site_id] = calls.get(site_id, 0) + 1
        return results[site_id]

    monkeypatch.setattr(scheduler, "probe", _fake_probe)


async def _probe_logs(db, site_id: int) -> list[SiteProbeLog]:
    db.expire_all()
    result = await db.execute(
        select(SiteProbeLog).where(SiteProbeLog.site_id == site_id)
    )
    return list(result.scalars().all())


async def _pending_sites(db) -> list[PendingCrawlSite]:
    db.expire_all()
    result = await db.execute(select(PendingCrawlSite))
    return list(result.scalars().all())


async def test_health_and_update_share_single_probe(db_session, monkeypatch):
    """健康与更新同轮到期时，同一站点只发一次网络请求。"""
    await _make_site(db_session, 1, enabled=True)
    crawler = _FakeCrawler({1: False})
    monkeypatch.setattr(scheduler, "crawler", crawler)
    await _seed_state(db_session, 1, next_health_at=0, next_check_at=0, miss_count=0)
    calls: dict[int, int] = {}
    _patch_probe(
        monkeypatch,
        {1: ProbeResult(ok=True, latency_ms=10, error=None, items=[{"vod_id": 1}])},
        calls,
    )

    before = time.time()
    await scheduler._tick_site_maintenance()
    after = time.time()

    assert calls[1] == 1
    assert crawler.calls == [(1, [{"vod_id": 1}])]
    logs = await _probe_logs(db_session, 1)
    assert len(logs) == 1
    assert logs[0].ok is True
    st = await _get_state(db_session, 1)
    assert st.next_health_at > time.time()
    assert st.last_check_status == "unchanged"
    assert st.miss_count == 1
    assert st.interval == min(
        scheduler.CHECK_BASE_INTERVAL * scheduler.CHECK_MISS_BACKOFF,
        scheduler.CHECK_MAX_INTERVAL,
    )
    assert (
        before + st.interval - 1
        <= st.next_check_at
        <= after + st.interval + scheduler.CHECK_JITTER_SECONDS + 1
    )


async def test_first_update_check_delayed(db_session, monkeypatch):
    """新站点首次只健康检测，更新检测约 30 秒后才开始（含 jitter）。"""
    await _make_site(db_session, 1, enabled=True)
    crawler = _FakeCrawler({1: True})
    monkeypatch.setattr(scheduler, "crawler", crawler)
    await _seed_state(db_session, 1, next_health_at=0, next_check_at=None)
    calls: dict[int, int] = {}
    _patch_probe(
        monkeypatch,
        {1: ProbeResult(ok=True, latency_ms=10, error=None, items=[{"vod_id": 1}])},
        calls,
    )

    before = time.time()
    await scheduler._tick_site_maintenance()
    after = time.time()

    assert calls[1] == 1
    assert crawler.calls == []
    st = await _get_state(db_session, 1)
    assert st.next_check_at >= before + scheduler.CHECK_FIRST_DELAY - 1
    assert st.next_check_at <= after + scheduler.CHECK_FIRST_DELAY + scheduler.CHECK_JITTER_SECONDS + 1


async def test_missing_state_row_initialized_with_jitter(db_session, monkeypatch):
    """没有调度行的新站点第一次 tick 只建行并加 jitter，不立刻探测。"""
    await _make_site(db_session, 1, enabled=True)
    calls: dict[int, int] = {}
    _patch_probe(
        monkeypatch,
        {1: ProbeResult(ok=True, latency_ms=10, error=None, items=[{"vod_id": 1}])},
        calls,
    )

    before = time.time()
    await scheduler._tick_site_maintenance()

    assert calls == {}
    st = await _get_state(db_session, 1)
    assert st is not None
    assert st.next_health_at >= before
    assert st.next_health_at <= time.time() + scheduler.PROBE_JITTER_SECONDS + 1
    assert st.next_check_at >= before + scheduler.CHECK_FIRST_DELAY


async def test_network_failure_marks_error_not_unchanged(db_session, monkeypatch):
    """探测失败记 error 并按基础间隔重试，不进入 miss 退避。"""
    await _make_site(db_session, 1, enabled=True)
    crawler = _FakeCrawler()
    monkeypatch.setattr(scheduler, "crawler", crawler)
    await _seed_state(
        db_session,
        1,
        next_health_at=time.time() + 3600,  # 健康未到期，只走更新检测
        next_check_at=0,
        miss_count=3,
    )
    calls: dict[int, int] = {}
    _patch_probe(
        monkeypatch,
        {1: ProbeResult(ok=False, latency_ms=None, error="网络错误：boom")},
        calls,
    )

    before = time.time()
    await scheduler._tick_site_maintenance()
    after = time.time()

    assert calls[1] == 1
    assert crawler.calls == []
    st = await _get_state(db_session, 1)
    assert st.last_check_status == "error"
    assert st.last_error == "网络错误：boom"
    assert st.miss_count == 0
    assert (
        before + scheduler.CHECK_BASE_INTERVAL - 1
        <= st.next_check_at
        <= after + scheduler.CHECK_BASE_INTERVAL + scheduler.CHECK_JITTER_SECONDS + 1
    )
    # 健康未到期：不写探测日志
    assert await _probe_logs(db_session, 1) == []


async def test_check_exception_marks_error(db_session, monkeypatch):
    """check_list_items 抛异常同样记 error，不按 unchanged 退避。"""
    await _make_site(db_session, 1, enabled=True)
    crawler = _FakeCrawler({1: RuntimeError("解析爆炸")})
    monkeypatch.setattr(scheduler, "crawler", crawler)
    await _seed_state(
        db_session,
        1,
        next_health_at=time.time() + 3600,
        next_check_at=0,
        miss_count=2,
    )
    _patch_probe(
        monkeypatch,
        {1: ProbeResult(ok=True, latency_ms=10, error=None, items=[{"vod_id": 1}])},
        {},
    )

    before = time.time()
    await scheduler._tick_site_maintenance()
    after = time.time()

    st = await _get_state(db_session, 1)
    assert st.last_check_status == "error"
    assert "解析爆炸" in st.last_error
    assert st.miss_count == 0
    assert st.next_check_at <= after + scheduler.CHECK_BASE_INTERVAL + scheduler.CHECK_JITTER_SECONDS + 1
    assert st.next_check_at >= before + scheduler.CHECK_BASE_INTERVAL - 1


async def test_disabled_site_skips_update_check(db_session, monkeypatch):
    """禁用站只做健康恢复检测，不做内容更新检查。"""
    await _make_site(db_session, 1, enabled=False)
    crawler = _FakeCrawler({1: True})
    monkeypatch.setattr(scheduler, "crawler", crawler)
    await _seed_state(db_session, 1, next_health_at=0, next_check_at=0)
    calls: dict[int, int] = {}
    _patch_probe(
        monkeypatch,
        {1: ProbeResult(ok=True, latency_ms=5, error=None, items=[{"vod_id": 1}])},
        calls,
    )

    await scheduler._tick_site_maintenance()

    assert calls[1] == 1
    assert crawler.calls == []
    assert await _pending_sites(db_session) == []
    assert len(await _probe_logs(db_session, 1)) == 1


async def test_updated_enqueues_incremental_once(db_session, monkeypatch):
    """命中更新：状态记 updated、按基础间隔复查、入队且排队期间不重复入队。"""
    await _make_site(db_session, 1, enabled=True)
    await _make_site(db_session, 2, enabled=True)
    # bool True 与 "updated" 字符串两种返回都算命中
    crawler = _FakeCrawler({1: True, 2: "updated"})
    monkeypatch.setattr(scheduler, "crawler", crawler)
    far_future = time.time() + 3600
    await _seed_state(db_session, 1, next_health_at=far_future, next_check_at=0)
    await _seed_state(db_session, 2, next_health_at=far_future, next_check_at=0)
    _patch_probe(
        monkeypatch,
        {
            1: ProbeResult(ok=True, latency_ms=5, error=None, items=[{"vod_id": 1}]),
            2: ProbeResult(ok=True, latency_ms=5, error=None, items=[{"vod_id": 2}]),
        },
        {},
    )

    before = time.time()
    await scheduler._tick_site_maintenance()

    for site_id in (1, 2):
        st = await _get_state(db_session, site_id)
        assert st.last_check_status == "updated"
        assert st.last_error is None
        assert st.miss_count == 0
        assert st.next_check_at >= before + scheduler.CHECK_BASE_INTERVAL - 1
    rows = await _pending_sites(db_session)
    assert {row.site_id for row in rows} == {1, 2}
    assert all(row.claimed_at is None for row in rows)
    # 排队期间同站重复入队被去重
    assert await scheduler._enqueue_crawl(1) is False
    assert len(await _pending_sites(db_session)) == 2


async def test_crawl_queue_claim_release_and_round_robin(db_session):
    """持久队列：按入队时间认领、每站一行、释放后延迟重试。"""
    await _make_site(db_session, 1)
    await _make_site(db_session, 2)

    assert await scheduler._enqueue_crawl(1) is True
    assert await scheduler._enqueue_crawl(2) is True
    assert await scheduler._enqueue_crawl(1) is False

    first = await scheduler._claim_pending_crawl("worker-a")
    second = await scheduler._claim_pending_crawl("worker-b")
    assert first is not None and first.site_id == 1
    assert second is not None and second.site_id == 2
    assert await scheduler._claim_pending_crawl("worker-c") is None

    await scheduler._release_pending_crawl(
        1, delay_seconds=60, error="等待独占维护任务"
    )
    row = await db_session.get(PendingCrawlSite, 1)
    db_session.expire_all()
    row = await db_session.get(PendingCrawlSite, 1)
    assert row.claimed_at is None
    assert row.not_before is not None and row.not_before > scheduler._utcnow()
    assert row.last_error == "等待独占维护任务"
    assert await scheduler._claim_pending_crawl("worker-d") is None

    await scheduler._finish_pending_crawl(2)
    db_session.expire_all()
    assert await db_session.get(PendingCrawlSite, 2) is None

    # 让延迟到期后可以再次认领，attempts 递增
    await db_session.execute(
        update(PendingCrawlSite)
        .where(PendingCrawlSite.site_id == 1)
        .values(not_before=None)
    )
    await db_session.commit()
    again = await scheduler._claim_pending_crawl("worker-e")
    assert again is not None and again.site_id == 1
    assert again.attempts == 2


async def test_migrate_legacy_schedule_state(db_session):
    """旧 AppConfig JSON 迁成每站点一行后删除旧 key。"""
    await _make_site(db_session, 7)
    db_session.add(
        AppConfig(
            key=scheduler.SCHEDULE_STATE_KEY,
            value=(
                '{"sites": {"7": {"next_health_at": 1700000000.0, '
                '"next_check_at": 1700000300.0, "interval": 600, "miss_count": 2, '
                '"last_check_status": "unchanged", "last_error": null}}}'
            ),
        )
    )
    await db_session.commit()

    migrated = await scheduler.migrate_legacy_schedule_state(async_session_factory)

    assert migrated == 1
    db_session.expire_all()
    st = await db_session.get(SiteMaintenanceState, 7)
    assert st.next_health_at == 1700000000.0
    assert st.next_check_at == 1700000300.0
    assert st.miss_count == 2
    assert st.last_check_status == "unchanged"
    assert st.last_error is None
    assert await db_session.get(AppConfig, scheduler.SCHEDULE_STATE_KEY) is None


async def test_next_fill_run_at_is_local_time():
    """每日补全按本地时区 04:00 计算，而非 UTC。"""
    target = scheduler._next_fill_run_at()
    assert target.hour == scheduler.CRAWLER_FILL_VIDEOLIST_HOUR
    assert target.minute == scheduler.CRAWLER_FILL_VIDEOLIST_MINUTE
    assert target.second == 0
    assert target.tzinfo is not None
    now = datetime.now().astimezone()
    # 时区必须是本地时区，不能是固定的 UTC
    assert target.utcoffset() == now.utcoffset()
    assert target > now
    assert target - now <= timedelta(days=1)


async def test_get_schedule_snapshot(db_session):
    """调度快照包含健康间隔、下次补全时间与每站检测计划。"""
    await _make_site(db_session, 3)
    await _seed_state(
        db_session,
        3,
        next_health_at=1700000000.0,
        next_check_at=None,
        last_check_status="error",
        last_error="boom",
    )

    snap = await scheduler.get_schedule_snapshot()

    assert snap["health_interval_seconds"] == int(scheduler.PROBE_INTERVAL)
    assert snap["fill_next_run_at"].endswith("Z")
    assert snap["pending_crawl_count"] == 0
    site = snap["sites"]["3"]
    assert site["next_health_at"].endswith("Z")
    assert site["next_check_at"] is None
    assert site["last_check_status"] == "error"
    assert site["last_error"] == "boom"


async def test_health_counter_looked_up_by_site_id(db_session):
    """site_id 是唯一键不是主键：不能按 id=site_id 取到别的站点的计数器。"""
    await _make_site(db_session, 1)
    await _make_site(db_session, 2)
    db_session.add(
        SiteHealthCounter(id=2, site_id=1, failure_count=5, recovery_count=0)
    )
    await db_session.commit()

    count = await scheduler._increment_failure_count(db_session, 2)

    assert count == 1
    counter = (
        await db_session.execute(
            select(SiteHealthCounter).where(SiteHealthCounter.site_id == 2)
        )
    ).scalar_one()
    assert counter.id != 2
    other = (
        await db_session.execute(
            select(SiteHealthCounter).where(SiteHealthCounter.site_id == 1)
        )
    ).scalar_one()
    assert other.failure_count == 5
