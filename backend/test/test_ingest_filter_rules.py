"""采集过滤规则：入库前按关键词拦截，以及已入库条目的清理。"""

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api.settings_api import router as settings_router
from app.db import get_db
from app.models import AggregatedDirtyTitle, Site, VideoCache
from app.services.ingest.filter_rules import (
    DEFAULT_KEYWORDS,
    FilterRules,
    load_filter_rules,
    normalize_keywords,
    purge_matching_entries,
    save_filter_rules,
)


def _rules(**kwargs) -> FilterRules:
    base = {"enabled": True, "keywords": ("影视解说",), "match_type_name": True}
    base.update(kwargs)
    return FilterRules(**base)


def _cache_row(site_id: int, original_id: str, title: str, type_name: str = "剧情片") -> VideoCache:
    return VideoCache(
        site_id=site_id,
        original_id=original_id,
        title=title,
        norm_title=title,
        type_name=type_name,
    )


# ------------------------------------------------------------------
# 纯函数：关键词清洗与命中判断
# ------------------------------------------------------------------


def test_normalize_keywords_trims_dedupes_and_drops_empty():
    raw = [" 影视解说 ", "影视解说", "", None, "电影解说", "影视解说"]
    assert normalize_keywords(raw) == ("影视解说", "电影解说")


def test_normalize_keywords_accepts_comma_string():
    assert normalize_keywords("影视解说，电影解说, 预告片") == (
        "影视解说",
        "电影解说",
        "预告片",
    )


def test_normalize_keywords_caps_length_and_count():
    long_word = "解" * 50
    result = normalize_keywords([long_word])
    assert len(result[0]) == 20
    many = normalize_keywords([f"词{i}" for i in range(100)])
    assert len(many) == 30


def test_blocks_disabled_rule_never_matches():
    assert not _rules(enabled=False).blocks("某某【影视解说】")


def test_blocks_matches_title_substring():
    assert _rules().blocks("大决战之辽沈战役【影视解说】")
    assert not _rules().blocks("大决战之辽沈战役")


def test_blocks_matches_case_insensitive_for_latin():
    assert _rules(keywords=("Commentary",)).blocks("某片 commentary 版")


def test_blocks_matches_type_name_only_when_enabled():
    assert _rules().blocks("某片", "影视解说")
    assert not _rules(match_type_name=False).blocks("某片", "影视解说")


def test_blocks_ignores_empty_title():
    assert not _rules().blocks(None)
    assert not _rules().blocks("")


# ------------------------------------------------------------------
# 配置读写
# ------------------------------------------------------------------


async def test_load_returns_defaults_when_unset(db_session):
    rules = await load_filter_rules(db_session)
    assert rules.enabled is False
    assert rules.keywords == DEFAULT_KEYWORDS


async def test_save_and_load_roundtrip(db_session):
    saved = await save_filter_rules(
        db_session,
        FilterRules(enabled=True, keywords=("影视解说", "速看"), match_type_name=False),
    )
    assert saved.enabled is True

    loaded = await load_filter_rules(db_session)
    assert loaded == FilterRules(
        enabled=True, keywords=("影视解说", "速看"), match_type_name=False
    )

    # 再存一次走更新分支，不产生第二行
    await save_filter_rules(db_session, FilterRules(enabled=False, keywords=("预告",)))
    again = await load_filter_rules(db_session)
    assert again.enabled is False
    assert again.keywords == ("预告",)


# ------------------------------------------------------------------
# 清理已入库条目
# ------------------------------------------------------------------


async def test_purge_deletes_only_matching_rows(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add_all(
        [
            _cache_row(1, "a1", "某片【影视解说】"),
            _cache_row(1, "a2", "某片", type_name="影视解说"),
            _cache_row(1, "a3", "某片"),
        ]
    )
    await db_session.commit()

    result = await purge_matching_entries(db_session, _rules())

    assert result["deleted"] == 2
    assert result["truncated"] is False
    remaining = (
        await db_session.execute(select(VideoCache.original_id))
    ).scalars().all()
    assert remaining == ["a3"]
    dirty = (
        await db_session.execute(select(AggregatedDirtyTitle.norm_title))
    ).scalars().all()
    assert set(dirty) == {"某片【影视解说】", "某片"}


async def test_purge_is_noop_when_rule_disabled(db_session):
    db_session.add(Site(id=1, name="站点", base_url="https://example.com"))
    db_session.add(_cache_row(1, "a1", "某片【影视解说】"))
    await db_session.commit()

    result = await purge_matching_entries(db_session, _rules(enabled=False))

    assert result["deleted"] == 0
    assert (await db_session.execute(select(VideoCache.id))).scalars().all()


# ------------------------------------------------------------------
# 接口
# ------------------------------------------------------------------


def _api_client(db_session) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(settings_router, prefix="/api")

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def test_api_returns_defaults_then_saves(db_session):
    async with _api_client(db_session) as client:
        initial = await client.get("/api/settings/ingest-filter")
        assert initial.status_code == 200
        body = initial.json()
        assert body["enabled"] is False
        assert body["defaults"] == list(DEFAULT_KEYWORDS)

        saved = await client.put(
            "/api/settings/ingest-filter",
            json={
                "enabled": True,
                "keywords": ["影视解说", "影视解说", " 电影解说 "],
                "match_type_name": True,
            },
        )
        assert saved.status_code == 200
        assert saved.json()["enabled"] is True
        assert saved.json()["keywords"] == ["影视解说", "电影解说"]

        reloaded = await client.get("/api/settings/ingest-filter")
        assert reloaded.json()["enabled"] is True


@pytest.mark.parametrize(
    "payload",
    [
        {"enabled": "yes", "keywords": ["影视解说"]},
        {"enabled": True, "keywords": []},
        {"enabled": True, "keywords": ["  "]},
        {"enabled": True, "keywords": ["影视解说"], "match_type_name": "no"},
    ],
)
async def test_api_rejects_invalid_payload(db_session, payload):
    async with _api_client(db_session) as client:
        response = await client.put("/api/settings/ingest-filter", json=payload)
        assert response.status_code == 400
