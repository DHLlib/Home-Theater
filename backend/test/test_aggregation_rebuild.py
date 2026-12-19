"""影子表分桶全量重建的回归测试。"""
from __future__ import annotations

import pytest
from sqlalchemy import func, select, text

from app.models import (
    AggregatedDirtyTitle,
    AggregatedSource,
    AggregatedVideoV3,
    AppConfig,
    Favorite,
    HiddenVideo,
    PlayProgress,
    RecommendedVideo,
    Site,
    SiteCategoryLink,
    SiteRemoteCategory,
    SystemCategory,
    VideoCache,
    VideoCategory,
)
from app.services.catalog.aggregation_rebuild import (
    _read_rebuild_state,
    _write_rebuild_state,
    rebuild_blocks_dirty,
    run_aggregation_rebuild,
)
from app.services.catalog import aggregation_rebuild as rebuild_module
from app.services.catalog.aggregator import (
    _aggregated_advisory_guard,
    ensure_video_cache_norm_titles_current,
)
from conftest import async_session_factory


async def _seed(db):
    db.add(Site(id=1, name="站点", base_url="https://example.com"))
    db.add(SystemCategory(id=10, name="电影", parent_id=None, sort=1))
    db.add(SystemCategory(id=11, name="动作片", parent_id=10, sort=1))
    remote = SiteRemoteCategory(
        site_id=1,
        remote_id="1",
        name="动作片",
        parent_name="电影",
        sort=1,
    )
    db.add(remote)
    await db.flush()
    db.add(
        SiteCategoryLink(
            site_id=1,
            remote_id="1",
            remote_name="动作片",
            remote_category_id=remote.id,
            system_category_id=11,
        )
    )
    db.add_all(
        [
            VideoCache(
                site_id=1,
                original_id="a1",
                title="片A【影视解说】",
                norm_title="旧键",
                year=None,
                type_id=1,
                type_name="动作片",
                remarks="正片",
                source_updated_at="2026-01-01 00:00:00",
            ),
            VideoCache(
                site_id=1,
                original_id="a2",
                title="片A",
                norm_title="旧键",
                year=2020,
                type_id=1,
                type_name="动作片",
                remarks="正片",
                source_updated_at="2026-01-02 00:00:00",
            ),
            VideoCache(
                site_id=1,
                original_id="b1",
                title="片B",
                norm_title="旧键",
                year=2021,
                type_id=1,
                type_name="动作片",
                remarks="正片",
                source_updated_at="2026-01-03 00:00:00",
            ),
        ]
    )
    # 旧聚合作品 + 指向旧聚合 id 的用户/派生数据
    db.add(
        AggregatedVideoV3(
            id=9001,
            title="旧片",
            year=2000,
            norm_title="旧片",
            source_count=1,
        )
    )
    db.add(
        AggregatedSource(
            aggregated_video_id=9001,
            site_id=1,
            original_id="old-1",
            site_name="站点",
            type_name="动作片",
            type_id=1,
        )
    )
    db.add(VideoCategory(video_id=9001, category_id=11))
    db.add(HiddenVideo(video_id=9001))
    db.add(Favorite(video_id=9001, title="旧片", year=2000))
    db.add(
        PlayProgress(
            video_id=9001,
            title="旧片",
            year=2000,
            source_site_id=1,
            source_video_id="old-1",
        )
    )
    await db.commit()


async def test_shadow_rebuild_preserves_user_rows_and_rebuilds_derived_tables(db_session):
    await _seed(db_session)
    result = await run_aggregation_rebuild(db_factory=async_session_factory)
    assert result["state"] == "done"
    assert result["stats"]["videos"] == 2
    assert result["stats"]["sources"] == 3
    assert result["stats"]["orphan_videos"] == 0
    assert result["stats"]["orphan_sources"] == 0
    assert result["stats"]["count_mismatch"] == 0

    async with async_session_factory() as db:
        videos = (
            await db.execute(
                select(AggregatedVideoV3).order_by(AggregatedVideoV3.id)
            )
        ).scalars().all()
        by_norm = {v.norm_title: v for v in videos}
        film = by_norm["片a"]
        assert film.year == 2020
        assert film.title == "片A"
        assert film.source_count == 2
        assert 9001 not in {v.id for v in videos}

        sources = (await db.execute(select(AggregatedSource))).scalars().all()
        assert len(sources) == 3
        assert all(s.remote_category_id is not None for s in sources)
        assert {s.original_id for s in sources} == {"a1", "a2", "b1"}

        cats = (
            await db.execute(
                select(VideoCategory).where(VideoCategory.video_id == film.id)
            )
        ).scalar_one()
        assert cats.category_id == 11

        # 隐藏集合不建影子表，发布时清空；title/year 行保留但关联 id 置空。
        assert await db.scalar(select(func.count()).select_from(HiddenVideo)) == 0
        fav = (await db.execute(select(Favorite))).scalar_one()
        assert fav.title == "旧片" and fav.video_id is None
        progress = (await db.execute(select(PlayProgress))).scalar_one()
        assert progress.title == "旧片" and progress.video_id is None

        assert await db.scalar(select(func.count()).select_from(RecommendedVideo)) > 0
        assert await db.scalar(select(func.count()).select_from(AggregatedVideoV3)) == 2
        assert await db.get(AppConfig, "aggregation_rebuild_state") is None
        assert await db.get(AppConfig, "aggregation_generation") is not None

        # 影子表已改为正式表，正式表名可用；临时表不应残留
        shadow_count = await db.scalar(
            text(
                "SELECT count(*) FROM pg_class WHERE relname IN "
                "('aggregated_videos_next','aggregated_sources_next','video_categories_next')"
            )
        )
        assert shadow_count == 0
        index_def = await db.scalar(
            text(
                "SELECT pg_get_indexdef("
                "to_regclass('uix_aggregated_videos_norm_year'))"
            )
        )
        assert index_def and 'COLLATE "C"' in index_def
        fk_name = await db.scalar(
            text(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'favorites'::regclass AND contype = 'f'"
            )
        )
        assert fk_name == "fk_favorites_video"


async def test_shadow_rebuild_keeps_sequence_monotonic_and_generation_bumps(db_session):
    await _seed(db_session)
    first = await run_aggregation_rebuild(db_factory=async_session_factory)
    assert first["state"] == "done"
    async with async_session_factory() as db:
        first_ids = set(
            (await db.execute(select(AggregatedVideoV3.id))).scalars().all()
        )
        first_generation = int(
            (await db.get(AppConfig, "aggregation_generation")).value
        )
    second = await run_aggregation_rebuild(db_factory=async_session_factory)
    assert second["state"] == "done"
    async with async_session_factory() as db:
        second_ids = set(
            (await db.execute(select(AggregatedVideoV3.id))).scalars().all()
        )
        second_generation = int(
            (await db.get(AppConfig, "aggregation_generation")).value
        )
    assert second_ids and min(second_ids) > max(first_ids)
    assert second_generation == first_generation + 1


async def test_rebuild_blocks_dirty_only_while_lock_is_held(db_session):
    async with async_session_factory() as db:
        await _write_rebuild_state(
            db,
            {
                "run_id": "test-run",
                "status": "running",
                "phase": "buckets",
            },
        )
        await db.commit()

    async with _aggregated_advisory_guard() as acquired:
        assert acquired
        assert await rebuild_blocks_dirty(async_session_factory) is True

    # 锁释放后状态是崩溃残留：清理状态并放行 worker。
    assert await rebuild_blocks_dirty(async_session_factory) is False
    async with async_session_factory() as db:
        assert await _read_rebuild_state(db) is None


async def test_norm_title_version_migration_marks_old_and_new_dirty_titles(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="x1",
            title="片A【影视解说】",
            norm_title="旧键",
            year=None,
        )
    )
    await db_session.commit()

    fixed = await ensure_video_cache_norm_titles_current(async_session_factory)
    assert fixed >= 1
    async with async_session_factory() as db:
        row = (
            await db.execute(select(VideoCache).where(VideoCache.original_id == "x1"))
        ).scalar_one()
        assert row.norm_title == "片a"
        dirty = set(
            (await db.execute(select(AggregatedDirtyTitle.norm_title))).scalars().all()
        )
        assert "旧键" in dirty and "片a" in dirty
        marker = await db.get(AppConfig, "video_cache_norm_title_version")
        assert marker is not None


async def test_multi_bucket_rebuild_covers_all_titles(db_session, monkeypatch):
    monkeypatch.setattr(rebuild_module, "AGGREGATION_REBUILD_BUCKET_TARGET_ROWS", 2)
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    for i in range(12):
        db_session.add(
            VideoCache(
                site_id=1,
                original_id=f"m{i}",
                title=f"片{i // 2}",
                norm_title=None,
                year=2000 + i // 2,
                type_id=1,
                type_name="动作片",
            )
        )
    await db_session.commit()

    result = await run_aggregation_rebuild(db_factory=async_session_factory)
    assert result["state"] == "done"
    assert result["details"]["buckets"] > 1
    assert result["stats"]["videos"] == 6
    assert result["stats"]["sources"] == 12
    async with async_session_factory() as db:
        titles = set(
            (await db.execute(select(AggregatedVideoV3.title))).scalars().all()
        )
        assert titles == {f"片{i}" for i in range(6)}


async def test_unique_index_collation_migration(db_session, monkeypatch):
    from app.services.database import setup as database_setup
    from conftest import engine as test_engine

    await db_session.execute(
        text("DROP INDEX IF EXISTS uix_aggregated_videos_norm_year")
    )
    await db_session.execute(
        text(
            "CREATE UNIQUE INDEX uix_aggregated_videos_norm_year "
            "ON aggregated_videos (norm_title, (coalesce(year, -1)))"
        )
    )
    await db_session.commit()
    monkeypatch.setattr(database_setup, "engine", test_engine)
    await database_setup._ensure_aggregated_unique_index_collation()
    index_def = await db_session.scalar(
        text(
            "SELECT pg_get_indexdef("
            "to_regclass('uix_aggregated_videos_norm_year'))"
        )
    )
    assert index_def and 'COLLATE "C"' in index_def


async def test_rebuild_on_empty_database_succeeds(db_session):
    result = await run_aggregation_rebuild(db_factory=async_session_factory)
    assert result["state"] == "done"
    assert result["stats"]["videos"] == 0
    assert result["stats"]["sources"] == 0
    assert result["stats"]["orphan_videos"] == 0


async def test_rebuild_cancel_cleans_shadow_state(db_session):
    import asyncio

    await _seed(db_session)
    cancel = asyncio.Event()
    cancel.set()
    with pytest.raises(asyncio.CancelledError):
        await run_aggregation_rebuild(
            cancel_event=cancel, db_factory=async_session_factory
        )
    async with async_session_factory() as db:
        assert await db.get(AppConfig, "aggregation_rebuild_state") is None
        shadow_count = await db.scalar(
            text(
                "SELECT count(*) FROM pg_class WHERE relname IN "
                "('aggregated_videos_next','aggregated_sources_next','video_categories_next')"
            )
        )
        assert shadow_count == 0
