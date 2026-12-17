"""聚合中间表完整性审计与孤儿来源修复。"""

import pytest
from sqlalchemy import select

from app.api.videos_cleanup import _apply_missing
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    CleanupCandidate,
    AggregatedDirtyTitle,
    Site,
    SiteCategoryLink,
    SiteRemoteCategory,
    SystemCategory,
    VideoCache,
    VideoCategory,
)
from app.services.catalog.aggregator import (
    _rebuild_aggregated_tables_pg,
    audit_aggregation_integrity,
    audit_stale_aggregate_sources,
    incrementally_update_aggregated_tables,
    rebuild_aggregated_tables,
    repair_orphan_aggregate_sources,
)


async def _video(title: str, norm_title: str, source_count: int) -> AggregatedVideoV3:
    return AggregatedVideoV3(
        title=title,
        year=2026,
        norm_title=norm_title,
        source_count=source_count,
    )


def _source(video: AggregatedVideoV3, site_id: int, original_id: str) -> AggregatedSource:
    return AggregatedSource(
        aggregated_video_id=video.id,
        site_id=site_id,
        original_id=original_id,
    )


async def test_aggregation_integrity_accepts_consistent_rows(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    video = await _video("示例", "示例", 1)
    db_session.add(video)
    await db_session.flush()
    db_session.add(_source(video, 1, "video-1"))
    await db_session.commit()

    counts = await audit_aggregation_integrity(db_session)

    assert set(counts) == {
        "duplicate_keys",
        "orphan_videos",
        "dangling_sources",
        "source_count_mismatch",
        "duplicate_sources",
        "empty_norm_titles",
        "remote_category_mismatch",
        "link_remote_category_mismatch",
        "video_category_diff",
        "legacy_category_schema",
    }
    assert all(value == 0 for value in counts.values())


async def test_aggregation_integrity_detects_orphans_counts_and_empty_keys(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    orphan = await _video("孤儿", "孤儿", 1)
    mismatched = await _video("计数错误", "计数错误", 2)
    empty_key = await _video("空键", "", 1)
    db_session.add_all([orphan, mismatched, empty_key])
    await db_session.flush()
    db_session.add_all([
        _source(mismatched, 1, "video-2"),
        _source(empty_key, 1, "video-3"),
    ])
    await db_session.commit()

    counts = await audit_aggregation_integrity(db_session)

    assert counts["orphan_videos"] == 1
    assert counts["source_count_mismatch"] == 2
    assert counts["empty_norm_titles"] == 1
    assert counts["duplicate_keys"] == 0
    assert counts["dangling_sources"] == 0
    assert counts["duplicate_sources"] == 0


async def test_repair_orphan_aggregate_sources_restores_link_and_count(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add(
        SiteRemoteCategory(id=101, site_id=1, remote_id="6", name="动作片")
    )
    video = await _video("伟大的长征", "伟大的长征", 2)
    db_session.add(video)
    await db_session.flush()
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="source-1",
            title="伟大的长征",
            norm_title="伟大的长征",
            year=2026,
            type_id=6,
            source_updated_at="2026-11-23 23:30:27",
        )
    )
    await db_session.commit()

    result = await repair_orphan_aggregate_sources(db_session)

    assert result["orphan_before"] == 1
    assert result["orphan_after"] == 0
    assert result["sources_inserted"] == 1
    assert result["source_count_fixed"] == 1

    sources = (
        await db_session.execute(
            select(AggregatedSource).where(
                AggregatedSource.aggregated_video_id == video.id
            )
        )
    ).scalars().all()
    assert [(source.site_id, source.original_id) for source in sources] == [
        (1, "source-1")
    ]
    assert sources[0].remote_category_id == 101

    refreshed = await db_session.get(AggregatedVideoV3, video.id)
    assert refreshed is not None
    await db_session.refresh(refreshed)
    assert refreshed.source_count == 1


async def test_full_rebuild_rolls_back_as_one_transaction(
    db_session, monkeypatch
):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    old_video = await _video("旧视频", "旧视频", 1)
    db_session.add(old_video)
    await db_session.flush()
    db_session.add(_source(old_video, 1, "old-source"))
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="new-source",
            title="新视频",
            norm_title="新视频",
            year=2026,
        )
    )
    await db_session.commit()

    real_execute = db_session.execute

    async def fail_source_insert(statement, *args, **kwargs):
        if "INSERT INTO aggregated_sources" in str(statement):
            raise RuntimeError("simulated source insert failure")
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", fail_source_insert)

    with pytest.raises(RuntimeError):
        await _rebuild_aggregated_tables_pg(db_session)

    old_rows = (
        await real_execute(
            select(AggregatedVideoV3).where(
                AggregatedVideoV3.norm_title == "旧视频"
            )
        )
    ).scalars().all()
    assert [row.title for row in old_rows] == ["旧视频"]
    old_sources = (
        await real_execute(
            select(AggregatedSource).where(
                AggregatedSource.aggregated_video_id == old_video.id
            )
        )
    ).scalars().all()
    assert len(old_sources) == 1


async def test_full_rebuild_rolls_back_projection_failure(db_session, monkeypatch):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    old_video = await _video("旧视频", "旧视频", 1)
    db_session.add(old_video)
    await db_session.flush()
    db_session.add(_source(old_video, 1, "old-source"))
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="new-source",
            title="新视频",
            norm_title="新视频",
            year=2026,
        )
    )
    await db_session.commit()

    async def fail_projection(db):
        raise RuntimeError("projection failed")

    monkeypatch.setattr(
        "app.services.catalog.aggregator.backfill_video_categories", fail_projection
    )
    assert await rebuild_aggregated_tables(db_session) is False

    # rollback 后同一 session 必须可继续使用，且旧读模型仍在。
    rows = (
        await db_session.execute(
            select(AggregatedVideoV3).where(
                AggregatedVideoV3.norm_title == "旧视频"
            )
        )
    ).scalars().all()
    assert [row.title for row in rows] == ["旧视频"]


async def test_full_rebuild_populates_remote_ids_by_site(db_session):
    db_session.add_all(
        [
            Site(id=1, name="站点一", base_url="https://one.example.com"),
            Site(id=2, name="站点二", base_url="https://two.example.com"),
            SiteRemoteCategory(id=101, site_id=1, remote_id="6", name="动作片"),
            SiteRemoteCategory(id=102, site_id=2, remote_id="6", name="动作片"),
            VideoCache(
                site_id=1,
                original_id="source-1",
                title="新视频",
                norm_title="新视频",
                year=2026,
                type_id=6,
            ),
            VideoCache(
                site_id=2,
                original_id="source-2",
                title="新视频",
                norm_title="新视频",
                year=2026,
                type_id=6,
            ),
        ]
    )
    await db_session.commit()

    await _rebuild_aggregated_tables_pg(db_session)

    sources = (await db_session.execute(select(AggregatedSource))).scalars().all()
    assert {
        (source.site_id, source.remote_category_id) for source in sources
    } == {(1, 101), (2, 102)}


async def test_incremental_aggregate_commits_video_and_sources_together(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add(
        SiteRemoteCategory(id=101, site_id=1, remote_id="6", name="动作片")
    )
    await db_session.flush()
    db_session.add_all(
        [
            SystemCategory(id=10, parent_id=None, name="电影"),
            SystemCategory(id=11, parent_id=10, name="动作片"),
        ]
    )
    await db_session.flush()
    db_session.add(
        SiteCategoryLink(
            site_id=1,
            remote_id="6",
            remote_category_id=101,
            system_category_id=11,
        )
    )
    db_session.add_all(
        [
            VideoCache(
                site_id=1,
                original_id="source-1",
                title="新视频",
                norm_title="新视频",
                year=2026,
                type_id=6,
            ),
            VideoCache(
                site_id=1,
                original_id="source-2",
                title="新视频",
                norm_title="新视频",
                year=2026,
                type_id=6,
            ),
        ]
    )
    await db_session.commit()

    assert await incrementally_update_aggregated_tables(db_session, {"新视频"}) is True

    videos = (
        await db_session.execute(
            select(AggregatedVideoV3).where(AggregatedVideoV3.norm_title == "新视频")
        )
    ).scalars().all()
    assert len(videos) == 1
    assert videos[0].source_count == 2
    sources = (
        await db_session.execute(
            select(AggregatedSource).where(
                AggregatedSource.aggregated_video_id == videos[0].id
            )
        )
    ).scalars().all()
    assert len(sources) == 2
    assert {source.remote_category_id for source in sources} == {101}
    projection = await db_session.get(VideoCategory, videos[0].id)
    assert projection is not None
    assert projection.category_id == 11


async def test_incremental_aggregate_rolls_back_on_source_failure(
    db_session, monkeypatch
):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    old_video = await _video("旧视频", "旧视频", 1)
    db_session.add(old_video)
    await db_session.flush()
    db_session.add(_source(old_video, 1, "old-source"))
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="new-source",
            title="新视频",
            norm_title="新视频",
            year=2026,
        )
    )
    await db_session.commit()

    real_execute = db_session.execute

    async def fail_source_insert(statement, *args, **kwargs):
        if "INSERT INTO aggregated_sources" in str(statement):
            raise RuntimeError("simulated source insert failure")
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", fail_source_insert)

    assert (
        await incrementally_update_aggregated_tables(db_session, {"旧视频", "新视频"})
        is False
    )
    # rollback 后旧的聚合组和来源都必须还在。
    old_rows = (
        await real_execute(
            select(AggregatedVideoV3).where(
                AggregatedVideoV3.norm_title == "旧视频"
            )
        )
    ).scalars().all()
    assert [row.title for row in old_rows] == ["旧视频"]
    old_sources = (
        await real_execute(
            select(AggregatedSource).where(
                AggregatedSource.aggregated_video_id == old_video.id
            )
        )
    ).scalars().all()
    assert len(old_sources) == 1


async def test_cleanup_delete_writes_dirty_title_in_same_batch(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    await db_session.flush()
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="source-1",
            title="失效视频",
            norm_title="失效视频",
            year=2026,
        )
    )
    db_session.add(
        CleanupCandidate(
            site_id=1,
            original_id="source-1",
            miss_count=2,
        )
    )
    await db_session.commit()

    confirmed, pending, affected = await _apply_missing(
        db_session, 1, [], ["source-1"], False
    )
    await db_session.commit()

    assert confirmed == 1
    assert pending == 0
    assert affected == {"失效视频"}
    marker = await db_session.get(AggregatedDirtyTitle, "失效视频")
    assert marker is not None
    assert await db_session.get(VideoCache, 1) is None


async def test_stale_source_audit_only_reports(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    video = await _video("陈旧来源", "陈旧来源", 1)
    db_session.add(video)
    await db_session.flush()
    db_session.add(_source(video, 1, "missing-source"))
    await db_session.commit()

    assert await audit_stale_aggregate_sources(db_session) == 1

    # 只读审计不得删除来源。
    remaining = (
        await db_session.execute(
            select(AggregatedSource).where(
                AggregatedSource.aggregated_video_id == video.id
            )
        )
    ).scalars().all()
    assert len(remaining) == 1


async def test_refresh_large_affected_set_stays_incremental(db_session, monkeypatch):
    """受影响标题超过旧阈值 10000 时不再降级为全量重建。"""
    import app.services.catalog.aggregator as agg
    from contextlib import asynccontextmanager

    calls: dict[str, int] = {}

    async def fake_incremental(db, titles):
        calls["incremental"] = len(titles)
        return True

    async def fake_rebuild(db):
        calls["rebuild"] = calls.get("rebuild", 0) + 1
        return True

    async def fake_recommended(db):
        return True

    @asynccontextmanager
    async def guard():
        yield True

    monkeypatch.setattr(agg, "incrementally_update_aggregated_tables", fake_incremental)
    monkeypatch.setattr(agg, "rebuild_aggregated_tables", fake_rebuild)
    monkeypatch.setattr(agg, "rebuild_recommended_videos", fake_recommended)
    monkeypatch.setattr(agg, "_aggregated_advisory_guard", guard)

    titles = {f"t{i}" for i in range(10001)}
    ok = await agg.refresh_aggregated_view(db_session, affected_norm_titles=titles)

    assert ok is True
    assert calls == {"incremental": 10001}


async def test_incremental_recommended_rebuild_is_throttled(db_session, monkeypatch):
    import app.services.catalog.aggregator as agg
    from contextlib import asynccontextmanager

    recommended_calls = 0

    async def fake_incremental(db, titles):
        return True

    async def fake_recommended(db):
        nonlocal recommended_calls
        recommended_calls += 1
        return True

    @asynccontextmanager
    async def guard():
        yield True

    monkeypatch.setattr(agg, "incrementally_update_aggregated_tables", fake_incremental)
    monkeypatch.setattr(agg, "rebuild_recommended_videos", fake_recommended)
    monkeypatch.setattr(agg, "_aggregated_advisory_guard", guard)
    monkeypatch.setattr(agg, "_last_recommended_refresh_at", float("-inf"))

    assert await agg.refresh_aggregated_view(
        db_session, affected_norm_titles={"t1"}
    ) is True
    assert await agg.refresh_aggregated_view(
        db_session, affected_norm_titles={"t2"}
    ) is True
    assert recommended_calls == 1


async def test_refresh_allows_full_crawl_but_blocks_site_delete(
    db_session, monkeypatch
):
    import app.services.catalog.aggregator as agg
    from contextlib import asynccontextmanager

    async def fake_incremental(db, titles):
        return True

    async def fake_recommended(db):
        return True

    @asynccontextmanager
    async def guard():
        yield True

    monkeypatch.setattr(agg, "incrementally_update_aggregated_tables", fake_incremental)
    monkeypatch.setattr(agg, "rebuild_recommended_videos", fake_recommended)
    monkeypatch.setattr(agg, "_aggregated_advisory_guard", guard)
    monkeypatch.setattr(agg, "_last_recommended_refresh_at", float("-inf"))

    monkeypatch.setattr(agg, "is_operation_in_progress", lambda: "full_crawl_all")
    assert await agg.refresh_aggregated_view(
        db_session, affected_norm_titles={"t1"}
    ) is True

    monkeypatch.setattr(agg, "is_operation_in_progress", lambda: "delete_site_1")
    assert await agg.refresh_aggregated_view(
        db_session, affected_norm_titles={"t1"}
    ) is False
