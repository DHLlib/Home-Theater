"""分类查询走预聚合表与 video_categories 投影。

覆盖视频级分类过滤、跨页不重复、空分类与未分类语义：
已分类 = 存在投影行；未分类 = 不存在投影行。
"""

import asyncio
import contextlib
import time
from datetime import datetime

import pytest

from app.api.videos import categories as categories_api
from app.api.videos import common as videos
from app.api.videos.common import _query_aggregated_cache
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    HiddenVideo,
    Site,
    SystemCategory,
    VideoCategory,
)


@pytest.fixture(autouse=True)
def _reset_category_cache():
    """重置分类过滤缓存与别名缓存，避免测试间污染。"""
    videos._category_filter_cache = None
    videos._category_filter_cache_ts = 0.0
    yield
    videos._category_filter_cache = None
    videos._category_filter_cache_ts = 0.0


async def _make_site(db, site_id: int, enabled: bool = True) -> Site:
    site = Site(
        id=site_id,
        name=f"site-{site_id}",
        base_url=f"http://site{site_id}.test",
        enabled=enabled,
        sort=site_id,
    )
    db.add(site)
    await db.flush()
    return site


async def _add_video(db, title, year, sources, system_category=None):
    """sources: list of (site_id, original_id, type_id, type_name)。"""
    await db.flush()
    video = AggregatedVideoV3(
        title=title,
        year=year,
        poster_url=None,
        norm_title=title.lower(),
        latest_updated_at="2024-01-01 00:00:00",
        source_count=len(sources),
    )
    db.add(video)
    await db.flush()
    if system_category:
        category_id = await db.scalar(
            select(SystemCategory.id)
            .where(SystemCategory.name == system_category)
            .order_by(SystemCategory.parent_id.is_not(None).desc(), SystemCategory.id)
            .limit(1)
        )
        if category_id is not None:
            db.add(
                VideoCategory(
                    video_id=video.id,
                    category_id=category_id,
                    latest_updated_at=datetime.fromisoformat(
                        "2024-01-01 00:00:00"
                    ),
                )
            )
    for site_id, original_id, type_id, type_name in sources:
        db.add(
            AggregatedSource(
                aggregated_video_id=video.id,
                site_id=site_id,
                original_id=original_id,
                site_name=f"site-{site_id}",
                type_name=type_name,
                type_id=type_id,
                remarks="HD",
                updated_at="2024-01-01 00:00:00",
            )
        )
    await db.flush()
    return video


@pytest.mark.asyncio
async def test_list_videos_category_aggregated_cache(db_session):
    """分类查询只返回该视频级分类下的视频。"""
    await _make_site(db_session, 1)
    parent = SystemCategory(id=10, parent_id=None, name="电影", enabled=True)
    child = SystemCategory(id=11, parent_id=10, name="动作片", enabled=True)
    other = SystemCategory(id=12, parent_id=10, name="剧情片", enabled=True)
    db_session.add_all([parent, child, other])

    await _add_video(
        db_session, "动作大片", 2024, [(1, "1001", 6, "动作片")], "动作片"
    )
    await _add_video(
        db_session, "剧情片甲", 2024, [(1, "2001", 7, "剧情片")], "剧情片"
    )
    await db_session.commit()

    sites = [await db_session.get(Site, 1)]
    resp = await _query_aggregated_cache(
        db_session, pg=1, per_page=20, category="动作片", sites=sites
    )

    assert resp is not None
    titles = {item.title for item in resp.items}
    assert titles == {"动作大片"}


@pytest.mark.asyncio
async def test_list_videos_category_no_cross_page_duplicates(db_session):
    """跨页（pg=1,2,3）不返回重复视频。"""
    await _make_site(db_session, 1)
    db_session.add(SystemCategory(id=11, parent_id=None, name="动作片", enabled=True))

    for i in range(12):
        await _add_video(
            db_session,
            f"动作片-{i:02d}",
            2024,
            [(1, f"3{i:03d}", 6, "动作片")],
            "动作片",
        )
    await db_session.commit()

    sites = [await db_session.get(Site, 1)]
    page1 = await _query_aggregated_cache(
        db_session, pg=1, per_page=5, category="动作片", sites=sites
    )
    page2 = await _query_aggregated_cache(
        db_session, pg=2, per_page=5, category="动作片", sites=sites
    )
    page3 = await _query_aggregated_cache(
        db_session, pg=3, per_page=5, category="动作片", sites=sites
    )

    t1 = {item.title for item in page1.items}
    t2 = {item.title for item in page2.items}
    t3 = {item.title for item in page3.items}
    assert t1.isdisjoint(t2)
    assert t1.isdisjoint(t3)
    assert t2.isdisjoint(t3)
    assert len(t1 | t2 | t3) == 12


@pytest.mark.asyncio
async def test_list_videos_pages_exclude_orphans_without_duplicates(db_session):
    """孤儿行超过一个扫描窗口时，跨页仍不重复且不遗漏有效视频。"""
    await _make_site(db_session, 1)
    db_session.add(SystemCategory(id=11, parent_id=None, name="动作片", enabled=True))

    for i in range(12):
        await _add_video(
            db_session,
            f"有效视频-{i:02d}",
            2024,
            [(1, f"valid-{i:02d}", 6, "动作片")],
            "动作片",
        )
        for j in range(3):
            await _add_video(
                db_session, f"孤儿-{i:02d}-{j}", 2024, [], "动作片"
            )
    await db_session.commit()

    sites = [await db_session.get(Site, 1)]
    pages = [
        await _query_aggregated_cache(
            db_session, pg=page, per_page=5, category="动作片", sites=sites
        )
        for page in (1, 2, 3)
    ]
    title_pages = [{item.title for item in page.items} for page in pages]

    assert title_pages[0].isdisjoint(title_pages[1])
    assert title_pages[0].isdisjoint(title_pages[2])
    assert title_pages[1].isdisjoint(title_pages[2])
    assert set.union(*title_pages) == {f"有效视频-{i:02d}" for i in range(12)}


@pytest.mark.asyncio
async def test_list_videos_category_no_mapping_returns_empty(db_session):
    """该分类下没有任何视频时返回空响应（非 None，不 fallback 到实时路径）。"""
    await _make_site(db_session, 1)
    db_session.add(SystemCategory(id=11, parent_id=None, name="动作片", enabled=True))
    await _add_video(
        db_session, "剧情片甲", 2024, [(1, "5001", 6, "剧情片")], "剧情片"
    )
    await db_session.commit()

    sites = [await db_session.get(Site, 1)]
    resp = await _query_aggregated_cache(
        db_session, pg=1, per_page=20, category="动作片", sites=sites
    )

    assert resp is not None
    assert resp.items == []


@pytest.mark.asyncio
async def test_disabled_site_content_hidden(db_session):
    """禁用站点的内容不出现在聚合列表；多来源视频只要有一个启用来源就保留。"""
    site_on = await _make_site(db_session, 1, enabled=True)
    await _make_site(db_session, 2, enabled=False)
    db_session.add(SystemCategory(id=11, parent_id=None, name="动作片", enabled=True))

    await _add_video(
        db_session, "仅禁用站", 2024, [(2, "9001", 6, "动作片")], "动作片"
    )
    await _add_video(
        db_session, "启用站内容", 2024, [(1, "9002", 6, "动作片")], "动作片"
    )
    await _add_video(
        db_session,
        "两站共用",
        2024,
        [(1, "9003", 6, "动作片"), (2, "9004", 6, "动作片")],
        "动作片",
    )
    await db_session.commit()

    resp = await _query_aggregated_cache(
        db_session, pg=1, per_page=20, category=None, sites=[site_on]
    )

    assert resp is not None
    titles = {item.title for item in resp.items}
    assert titles == {"启用站内容", "两站共用"}


@pytest.mark.asyncio
async def test_list_videos_uncategorized(db_session):
    """「未分类」返回没有 video_categories 投影行的视频。"""
    await _make_site(db_session, 1)
    db_session.add(SystemCategory(id=11, parent_id=None, name="动作片", enabled=True))

    await _add_video(
        db_session, "动作大片", 2024, [(1, "6001", 6, "动作片")], "动作片"
    )
    await _add_video(db_session, "无名视频", 2024, [(1, "7001", 8, "杂项")], None)
    await db_session.commit()

    sites = [await db_session.get(Site, 1)]
    resp = await _query_aggregated_cache(
        db_session, pg=1, per_page=20, category="未分类", sites=sites
    )

    assert resp is not None
    assert {item.title for item in resp.items} == {"无名视频"}


@pytest.mark.asyncio
async def test_list_videos_category_cache_empty_fallthrough(db_session):
    """聚合表为空时：带分类返回空列表，不带分类返回 None（触发实时路径）。"""
    await _make_site(db_session, 1)
    db_session.add(SystemCategory(id=11, parent_id=None, name="动作片", enabled=True))
    await db_session.commit()

    sites = [await db_session.get(Site, 1)]
    with_category = await _query_aggregated_cache(
        db_session, pg=1, per_page=20, category="动作片", sites=sites
    )
    without_category = await _query_aggregated_cache(
        db_session, pg=1, per_page=20, category=None, sites=sites
    )

    assert with_category is not None
    assert with_category.items == []
    assert without_category is None

@pytest.mark.asyncio
async def test_search_short_keyword_prefix_then_fallback(db_session):
    """1–2 字先走前缀匹配（快），前缀没结果时用 substring=True 回退子串。"""
    await _make_site(db_session, 1)
    await _add_video(
        db_session, "职权2026", 2026, [(1, "8001", 1, "动作片")], "动作片"
    )
    await _add_video(
        db_session, "我的职权", 2026, [(1, "8002", 1, "动作片")], "动作片"
    )
    await db_session.commit()

    sites = [await db_session.get(Site, 1)]
    prefix = await _query_aggregated_cache(
        db_session, pg=1, per_page=20, sites=sites, keyword="职权"
    )
    assert {item.title for item in prefix.items} == {"职权2026"}

    fallback = await _query_aggregated_cache(
        db_session, pg=1, per_page=20, sites=sites, keyword="职权", substring=True
    )
    assert {item.title for item in fallback.items} == {"职权2026", "我的职权"}

async def test_disabled_category_hides_videos(db_session, monkeypatch):
    await _make_site(db_session, 1)
    parent = SystemCategory(
        id=10, parent_id=None, name="连续剧", enabled=False
    )
    child = SystemCategory(
        id=11, parent_id=10, name="国产剧", enabled=True
    )
    db_session.add_all([parent, child])
    await db_session.flush()
    video = await _add_video(
        db_session,
        "隐藏测试",
        2026,
        [(1, "v-1", 11, "国产剧")],
        system_category="国产剧",
    )
    await db_session.commit()

    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(videos, "async_session_factory", factory)
    videos._hidden_cache = None
    try:
        assert await videos._hidden_video_filter(db_session) is True
        task = videos._hidden_refresh_task
        assert task is not None
        await asyncio.wait_for(task, timeout=2.0)
        hidden = await db_session.get(HiddenVideo, video.id)
        assert hidden is not None
    finally:
        task = videos._hidden_refresh_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        videos._hidden_refresh_task = None
        videos._hidden_cache = None


async def test_hidden_filter_never_blocks_on_rebuild(db_session, monkeypatch):
    """性能回归：请求路径不得等待 hidden_videos 重建。

    重建要全量扫 160 万行 aggregated_sources，曾经放在请求里并和聚合的
    级联删除抢锁，首屏 / 搜索实测 30–42 秒超时。
    """
    await _make_site(db_session, 1)
    db_session.add(
        SystemCategory(id=10, parent_id=None, name="连续剧", enabled=False)
    )
    await db_session.commit()

    started = asyncio.Event()

    async def _slow_rebuild() -> None:
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(videos, "refresh_hidden_videos", _slow_rebuild)
    videos._hidden_cache = (time.monotonic(), [])
    videos._hidden_stale = True
    try:
        begin = time.monotonic()
        assert await videos._hidden_video_filter(db_session) is True
        elapsed = time.monotonic() - begin
        assert elapsed < 1.0, f"请求路径同步等待重建 {elapsed:.2f}s"
        assert not started.is_set(), "重建不应在请求路径里执行"
        scheduled = videos._hidden_refresh_task
        assert scheduled is not None and not scheduled.done()
    finally:
        task = videos._hidden_refresh_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        videos._hidden_refresh_task = None
        videos._hidden_stale = True
        videos._hidden_cache = None


async def test_disabled_category_hidden_even_without_projection(db_session):
    """投影未就绪时也必须按事实隐藏，不能 fail-open 泄漏禁用分类内容。"""
    await _make_site(db_session, 1)
    parent = SystemCategory(id=10, parent_id=None, name="连续剧", enabled=False)
    child = SystemCategory(id=11, parent_id=10, name="国产剧", enabled=True)
    other = SystemCategory(id=12, parent_id=None, name="电影", enabled=True)
    db_session.add_all([parent, child, other])
    await _add_video(
        db_session, "禁用分类视频", 2026, [(1, "d-1", 11, "国产剧")], "国产剧"
    )
    await _add_video(
        db_session, "正常视频", 2026, [(1, "e-1", 12, "电影")], "电影"
    )
    await db_session.commit()

    videos._hidden_cache = None
    videos._hidden_stale = True
    try:
        resp = await _query_aggregated_cache(
            db_session, pg=1, per_page=20, category=None, sites=[await db_session.get(Site, 1)]
        )
        assert resp is not None
        assert {item.title for item in resp.items} == {"正常视频"}
    finally:
        videos._hidden_cache = None


async def test_category_stats_exclude_disabled_site_without_projection(db_session):
    """分类计数同样不得在投影未就绪时泄漏禁用站点内容。"""
    await _make_site(db_session, 1, enabled=True)
    await _make_site(db_session, 2, enabled=False)
    db_session.add(SystemCategory(id=11, parent_id=None, name="动作片", enabled=True))
    await _add_video(
        db_session, "禁用站视频", 2026, [(2, "d-1", 6, "动作片")], "动作片"
    )
    await _add_video(
        db_session, "启用站视频", 2026, [(1, "e-1", 6, "动作片")], "动作片"
    )
    await db_session.commit()

    videos._hidden_cache = None
    videos._hidden_stale = True
    categories_api.common._category_stats_cache = None
    try:
        payload = await categories_api.category_stats(db_session)
        assert payload["counts"].get("动作片") == 1
        assert payload["total"] == 1
    finally:
        videos._hidden_cache = None
        categories_api.common._category_stats_cache = None
