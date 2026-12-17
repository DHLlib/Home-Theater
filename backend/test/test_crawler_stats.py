"""统计快照：禁用站点的遗留未补全不能混入全局待办。"""
import json

from sqlalchemy import select

from app.models import AppConfig, Site, VideoCache
from app.services.ingest.crawler_state import update_stats_cache

from conftest import async_session_factory


async def test_stats_separate_disabled_legacy(db_session):
    db_session.add(Site(id=1, name="启用站", base_url="http://a.test", enabled=True))
    db_session.add(Site(id=2, name="禁用站", base_url="http://b.test", enabled=False))
    db_session.add_all(
        [
            VideoCache(site_id=1, original_id="a1", title="A1", has_detail=True),
            VideoCache(site_id=1, original_id="a2", title="A2", has_detail=True),
            VideoCache(site_id=1, original_id="a3", title="A3", has_detail=False),
            VideoCache(
                site_id=1,
                original_id="a4",
                title="A4",
                has_detail=False,
                detail_error="上游未返回详情或请求失败",
            ),
            VideoCache(site_id=2, original_id="b1", title="B1", has_detail=False),
            VideoCache(site_id=2, original_id="b2", title="B2", has_detail=False),
            VideoCache(site_id=2, original_id="b3", title="B3", has_detail=False),
        ]
    )
    await db_session.commit()

    await update_stats_cache(async_session_factory, "crawler_stats", force=True)

    row = (
        await db_session.execute(
            select(AppConfig).where(AppConfig.key == "crawler_stats")
        )
    ).scalar_one()
    stats = json.loads(row.value)

    assert stats["total"] == 7
    assert stats["with_detail"] == 2
    assert stats["without_detail"] == 2
    assert stats["pending_detail"] == 1
    assert stats["upstream_failed"] == 1
    assert stats["disabled_without_detail"] == 3
    by_id = {item["site_id"]: item for item in stats["by_site"]}
    assert by_id[1]["enabled"] is True
    assert by_id[1]["without_detail"] == 2
    assert by_id[1]["pending_detail"] == 1
    assert by_id[1]["upstream_failed"] == 1
    assert by_id[2]["enabled"] is False
    assert by_id[2]["without_detail"] == 3


async def test_stats_last_updated_uses_latest_source_timestamp(db_session):
    db_session.add(Site(id=1, name="站点", base_url="http://a.test", enabled=True))
    db_session.add_all(
        [
            VideoCache(
                site_id=1,
                original_id="u1",
                title="U1",
                has_detail=True,
                source_updated_at="2025-01-01 10:00:00",
            ),
            VideoCache(
                site_id=1,
                original_id="u2",
                title="U2",
                has_detail=False,
                source_updated_at="2025-02-02 20:00:00",
            ),
        ]
    )
    await db_session.commit()

    await update_stats_cache(async_session_factory, "crawler_stats", force=True)

    row = (
        await db_session.execute(
            select(AppConfig).where(AppConfig.key == "crawler_stats")
        )
    ).scalar_one()
    stats = json.loads(row.value)
    assert stats["total"] == 2
    assert stats["with_detail"] == 1
    assert stats["pending_detail"] == 1
    assert stats["last_updated_at"] == "2025-02-02 20:00:00"
