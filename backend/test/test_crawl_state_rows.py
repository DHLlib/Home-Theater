"""每站点抓取进度（site_crawl_states）与旧 JSON 迁移测试。"""
import json

from sqlalchemy import select

from app.models import AppConfig, Site, SiteCrawlState
from app.services.ingest.crawler import Crawler
from app.services.ingest.crawler_state import (
    load_site_state,
    migrate_legacy_crawl_state,
    save_site_state,
)

from conftest import async_session_factory


async def _make_site(db, site_id: int) -> None:
    db.add(Site(id=site_id, name=f"site-{site_id}", base_url=f"http://s{site_id}.test"))
    await db.commit()


async def test_site_state_is_isolated_per_site(db_session):
    await _make_site(db_session, 1)
    await _make_site(db_session, 2)

    await save_site_state(
        async_session_factory,
        1,
        {
            "status": "idle",
            "last_vod_time": "2024-06-01 00:00:00",
            "categories": {"1": {"last_vod_time": "2024-06-01 00:00:00"}},
        },
    )
    await save_site_state(async_session_factory, 1, {"last_vod_time": "2024-06-02 00:00:00"})

    loaded = await load_site_state(async_session_factory, 1)
    assert loaded["last_vod_time"] == "2024-06-02 00:00:00"
    assert await load_site_state(async_session_factory, 2) == {}

    crawler = Crawler(async_session_factory)
    site2 = await db_session.get(Site, 2)
    # 站点 2 没有历史状态 → 视为有更新，不会被站点 1 的状态影响
    assert await crawler.check_list_items(site2, [{"updated_at": "2020-01-01 00:00:00"}]) is True
    site1 = await db_session.get(Site, 1)
    assert await crawler.check_list_items(site1, [{"updated_at": "2020-01-01 00:00:00"}]) is False


async def test_migrate_legacy_crawl_state(db_session):
    await _make_site(db_session, 1)
    db_session.add(
        AppConfig(
            key="crawler_state",
            value=json.dumps(
                {
                    "sites": {
                        "1": {
                            "last_full_crawl": "2024-01-01T00:00:00",
                            "last_incremental": "2024-01-02T00:00:00",
                            "last_vod_time": "2024-01-02 00:00:00",
                            "categories": {"1": {"last_vod_time": "2024-01-02 00:00:00"}},
                        },
                        "99": {"last_vod_time": "x"},
                    }
                }
            ),
        )
    )
    await db_session.commit()

    migrated = await migrate_legacy_crawl_state(async_session_factory)

    assert migrated == 1
    db_session.expire_all()
    row = await db_session.get(SiteCrawlState, 1)
    assert row is not None
    assert row.last_full_crawl == "2024-01-01T00:00:00"
    assert row.categories == {"1": {"last_vod_time": "2024-01-02 00:00:00"}}
    assert await db_session.get(SiteCrawlState, 99) is None
    assert await db_session.get(AppConfig, "crawler_state") is None
