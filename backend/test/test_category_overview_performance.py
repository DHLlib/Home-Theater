"""分类概览集合 SQL 的结果等价与 round-trip 回归测试。"""
from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.models import (
    AggregatedVideoV3,
    Site,
    SiteCategoryLink,
    SiteRemoteCategory,
    SystemCategory,
    VideoCategory,
)
from app.services.catalog.category_links import category_overview_data


async def _legacy_category_counts(db):
    video_count = (
        select(func.count())
        .select_from(VideoCategory)
        .where(VideoCategory.category_id == SystemCategory.id)
        .correlate(SystemCategory)
        .scalar_subquery()
    )
    remote_count = (
        select(func.count())
        .select_from(SiteCategoryLink)
        .where(SiteCategoryLink.system_category_id == SystemCategory.id)
        .correlate(SystemCategory)
        .scalar_subquery()
    )
    rows = (
        await db.execute(
            select(SystemCategory, video_count.label("videos"), remote_count.label("remotes"))
            .order_by(SystemCategory.sort, SystemCategory.id)
        )
    ).all()
    return [
        {
            "id": row[0].id,
            "parent_id": row[0].parent_id,
            "name": row[0].name,
            "sort": row[0].sort,
            "enabled": row[0].enabled,
            "videos": int(row[1] or 0),
            "remotes": int(row[2] or 0),
        }
        for row in rows
    ]


async def _legacy_category_summary(db):
    latest_seen = (
        select(
            SiteRemoteCategory.site_id.label("site_id"),
            func.max(SiteRemoteCategory.last_seen_at).label("seen_at"),
        )
        .group_by(SiteRemoteCategory.site_id)
        .subquery()
    )
    unmapped = (
        await db.execute(
            select(func.count())
            .select_from(SiteRemoteCategory)
            .join(
                latest_seen,
                (latest_seen.c.site_id == SiteRemoteCategory.site_id)
                & (latest_seen.c.seen_at == SiteRemoteCategory.last_seen_at),
            )
            .outerjoin(
                SiteCategoryLink,
                (SiteCategoryLink.site_id == SiteRemoteCategory.site_id)
                & (SiteCategoryLink.remote_id == SiteRemoteCategory.remote_id),
            )
            .where(SiteCategoryLink.id.is_(None))
        )
    ).scalar_one()
    uncategorized = (
        await db.execute(select(func.count()).select_from(AggregatedVideoV3))
    ).scalar_one() - (
        await db.execute(select(func.count()).select_from(VideoCategory))
    ).scalar_one()
    linked = (
        await db.execute(select(func.count()).select_from(SiteCategoryLink))
    ).scalar_one()
    sites = await db.scalar(select(func.count()).select_from(Site))
    return {
        "unmapped_remotes": int(unmapped or 0),
        "uncategorized_videos": int(uncategorized or 0),
        "linked_remotes": int(linked or 0),
        "sites": int(sites or 0),
    }


async def _assert_optimized_overview(db, monkeypatch, expected_counts, expected_summary):
    statements = []
    original_execute = db.execute

    async def counted_execute(statement, *args, **kwargs):
        statements.append(str(statement))
        return await original_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", counted_execute)
    actual_counts, actual_summary = await category_overview_data(db)

    assert actual_counts == expected_counts
    assert actual_summary == expected_summary
    assert len(statements) == 1, statements
    assert "WITH video_counts" in statements[0]


async def test_overview_set_sql_matches_legacy_results_and_round_trip(
    db_session, monkeypatch
):
    seen_at = datetime(2026, 1, 2, 12)
    stale_at = seen_at - timedelta(days=1)
    db_session.add_all(
        [
            Site(id=1, name="启用站", base_url="https://one.test", enabled=True),
            Site(id=2, name="禁用站", base_url="https://two.test", enabled=False),
            SystemCategory(id=10, parent_id=None, name="电影", sort=0),
            SystemCategory(id=11, parent_id=10, name="动作片", sort=1),
            SystemCategory(id=12, parent_id=10, name="空分类", sort=2),
            SystemCategory(
                id=13, parent_id=10, name="禁用分类", sort=3, enabled=False
            ),
            SiteRemoteCategory(
                site_id=1, remote_id="6", name="动作", last_seen_at=seen_at
            ),
            SiteRemoteCategory(
                site_id=1, remote_id="7", name="禁用", last_seen_at=seen_at
            ),
            SiteRemoteCategory(
                site_id=1, remote_id="8", name="未挂载", last_seen_at=seen_at
            ),
            SiteRemoteCategory(
                site_id=1, remote_id="9", name="旧快照", last_seen_at=stale_at
            ),
            SiteRemoteCategory(
                site_id=2, remote_id="6", name="禁用站未挂载", last_seen_at=seen_at
            ),
            AggregatedVideoV3(title="甲", norm_title="甲", source_count=1),
            AggregatedVideoV3(title="乙", norm_title="乙", source_count=1),
            AggregatedVideoV3(title="丙", norm_title="丙", source_count=1),
            AggregatedVideoV3(title="丁", norm_title="丁", source_count=1),
        ]
    )
    await db_session.flush()
    videos = (
        await db_session.execute(
            select(AggregatedVideoV3).order_by(AggregatedVideoV3.id)
        )
    ).scalars().all()
    db_session.add_all(
        [
            SiteCategoryLink(
                site_id=1, remote_id="6", system_category_id=11
            ),
            SiteCategoryLink(
                site_id=1, remote_id="7", system_category_id=13
            ),
            VideoCategory(video_id=videos[0].id, category_id=11),
            VideoCategory(video_id=videos[1].id, category_id=13),
        ]
    )
    await db_session.commit()

    expected_counts = await _legacy_category_counts(db_session)
    expected_summary = await _legacy_category_summary(db_session)
    assert expected_summary == {
        "unmapped_remotes": 2,
        "uncategorized_videos": 2,
        "linked_remotes": 2,
        "sites": 2,
    }
    empty = next(row for row in expected_counts if row["name"] == "空分类")
    disabled = next(row for row in expected_counts if row["name"] == "禁用分类")
    assert (empty["videos"], empty["remotes"]) == (0, 0)
    assert disabled["enabled"] is False
    assert (disabled["videos"], disabled["remotes"]) == (1, 1)

    await _assert_optimized_overview(
        db_session, monkeypatch, expected_counts, expected_summary
    )


async def test_overview_set_sql_preserves_empty_database_and_single_round_trip(
    db_session, monkeypatch
):
    expected_counts = await _legacy_category_counts(db_session)
    expected_summary = await _legacy_category_summary(db_session)
    assert expected_counts == []
    assert expected_summary == {
        "unmapped_remotes": 0,
        "uncategorized_videos": 0,
        "linked_remotes": 0,
        "sites": 0,
    }

    await _assert_optimized_overview(
        db_session, monkeypatch, expected_counts, expected_summary
    )
