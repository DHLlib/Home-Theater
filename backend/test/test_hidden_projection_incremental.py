"""hidden_videos 投影的增量维护。"""
from sqlalchemy import select

from app.api.videos import common as videos_common
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    HiddenVideo,
    Site,
    SystemCategory,
    VideoCategory,
)
from app.services.catalog.hidden_projection import refresh_hidden_videos_for_ids
from app.services.catalog.video_category_projection import (
    recompute_video_categories,
)


async def _seed(db):
    db.add_all(
        [
            Site(id=1, name="启用站", base_url="http://a.test", enabled=True),
            Site(id=2, name="禁用站", base_url="http://b.test", enabled=False),
            SystemCategory(id=10, parent_id=None, name="电影", enabled=True),
            SystemCategory(id=11, parent_id=10, name="动作片", enabled=False),
            AggregatedVideoV3(
                id=1, title="仅禁用站", norm_title="仅禁用站", year=2024, source_count=1
            ),
            AggregatedVideoV3(
                id=2, title="混合来源", norm_title="混合来源", year=2024, source_count=2
            ),
            AggregatedVideoV3(
                id=3, title="禁用分类", norm_title="禁用分类", year=2024, source_count=1
            ),
        ]
    )
    db.add_all(
        [
            AggregatedSource(
                aggregated_video_id=1, site_id=2, original_id="v1"
            ),
            AggregatedSource(
                aggregated_video_id=2, site_id=1, original_id="v2a"
            ),
            AggregatedSource(
                aggregated_video_id=2, site_id=2, original_id="v2b"
            ),
            AggregatedSource(
                aggregated_video_id=3, site_id=1, original_id="v3"
            ),
            VideoCategory(video_id=3, category_id=11),
        ]
    )
    await db.commit()


async def _hidden_ids(db) -> set[int]:
    return set(
        (await db.execute(select(HiddenVideo.video_id))).scalars().all()
    )


async def test_hidden_incremental_tracks_site_and_category_changes(db_session):
    await _seed(db_session)

    await refresh_hidden_videos_for_ids(db_session, [1, 2, 3])
    await db_session.commit()
    assert await _hidden_ids(db_session) == {1, 3}

    # 站点启用、分类启用后，受影响的 hidden 行应被移除。
    site = await db_session.get(Site, 2)
    category = await db_session.get(SystemCategory, 11)
    site.enabled = True
    category.enabled = True
    await db_session.commit()
    await refresh_hidden_videos_for_ids(db_session, [1, 2, 3])
    await db_session.commit()
    assert await _hidden_ids(db_session) == set()


async def test_recompute_categories_updates_hidden_projection(db_session):
    db_session.add_all(
        [
            Site(id=1, name="启用站", base_url="http://a.test", enabled=True),
            Site(id=2, name="禁用站", base_url="http://b.test", enabled=False),
            AggregatedVideoV3(
                id=1, title="片", norm_title="片", year=2024, source_count=1
            ),
            AggregatedSource(
                aggregated_video_id=1, site_id=2, original_id="only-disabled"
            ),
        ]
    )
    await db_session.commit()

    await recompute_video_categories(db_session, [1])
    await db_session.commit()
    assert await _hidden_ids(db_session) == {1}


async def test_full_hidden_refresh_still_matches_condition(db_session):
    await _seed(db_session)
    await videos_common.refresh_hidden_videos()
    assert await _hidden_ids(db_session) == {1, 3}
