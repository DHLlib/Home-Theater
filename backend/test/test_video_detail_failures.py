"""详情接口失败契约：可读中文原因、200 + failed_sources、缓存回退。"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api.videos import detail as detail_module
from app.api.videos.categories import clear_video_cache
from app.db import get_db
from app.models import AggregatedDirtyTitle, Site, VideoCache, _utcnow
from app.services.catalog.aggregator import normalize_title
from conftest import async_session_factory


class _FakeSourceClient:
    """按 site_id 模拟资源站行为；不发起真实网络请求。"""

    behavior: dict[int, dict] = {}

    def __init__(self, *, site_id: int, **_kwargs):
        self.site_id = site_id
        self._config = self.behavior.get(site_id, {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def videolist(self, ids=None, op=None):  # noqa: ARG002
        error = self._config.get("error")
        if error is not None:
            raise error
        return self._config.get("items", [])


@pytest.fixture(autouse=True)
def _patch_detail_dependencies(monkeypatch):
    async def _no_hidden_filter(_db):
        return False

    monkeypatch.setattr(detail_module, "_hidden_video_filter", _no_hidden_filter)
    _FakeSourceClient.behavior = {}
    monkeypatch.setattr(detail_module, "SourceClient", _FakeSourceClient)


async def _post_detail(db, payload: dict) -> httpx.Response:
    app = FastAPI()
    app.include_router(detail_module.router, prefix="/api")

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/api/videos/detail", json=payload)


async def _add_site(db, site_id: int, name: str) -> Site:
    site = Site(id=site_id, name=name, base_url=f"https://{site_id}.test", enabled=True)
    db.add(site)
    await db.flush()
    return site


async def test_connect_error_returns_readable_reason_and_200(db_session, caplog):
    await _add_site(db_session, 1, "猫眼资源")
    await db_session.commit()
    _FakeSourceClient.behavior = {
        1: {"error": httpx.ConnectError("connection refused")}
    }

    with caplog.at_level(logging.WARNING):
        response = await _post_detail(
            db_session,
            {
                "title": "测试片",
                "year": 2024,
                "sources": [{"site_id": 1, "original_id": "130956"}],
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["sources"] == []
    assert body["failed_sources"] == [
        {"site_id": 1, "site_name": "猫眼资源", "error": "站点不可达"}
    ]
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "detail_source_failed" in message
        and "site_id=1" in message
        and "站点不可达" in message
        for message in messages
    )
    assert any("detail_all_sources_failed" in message for message in messages)


async def test_timeout_is_reported_as_readable_reason(db_session):
    await _add_site(db_session, 1, "慢站点")
    await db_session.commit()
    _FakeSourceClient.behavior = {1: {"error": asyncio.TimeoutError()}}

    response = await _post_detail(
        db_session,
        {
            "title": "测试片",
            "year": 2024,
            "sources": [{"site_id": 1, "original_id": "x-1"}],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["sources"] == []
    assert body["failed_sources"][0]["error"] == "请求超时"


async def test_partial_success_keeps_working_source(db_session):
    await _add_site(db_session, 1, "正常站")
    await _add_site(db_session, 2, "故障站")
    await db_session.commit()
    _FakeSourceClient.behavior = {
        1: {
            "items": [
                {
                    "title": "测试片",
                    "year": 2024,
                    "play_url_raw": "第1集$https://media.test/1.m3u8$m3u8",
                }
            ]
        },
        2: {"error": httpx.ConnectError("connection reset")},
    }

    response = await _post_detail(
        db_session,
        {
            "title": "测试片",
            "year": 2024,
            "sources": [
                {"site_id": 1, "original_id": "ok-1"},
                {"site_id": 2, "original_id": "bad-1"},
            ],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert len(body["sources"]) == 1
    assert body["sources"][0]["site_id"] == 1
    assert len(body["sources"][0]["episodes"]) == 1
    assert body["failed_sources"] == [
        {"site_id": 2, "site_name": "故障站", "error": "站点不可达"}
    ]


async def test_empty_sources_falls_back_to_video_cache(db_session, monkeypatch):
    await _add_site(db_session, 1, "缓存站")
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="cached-1",
            title="回退片",
            year=2024,
            has_detail=True,
            play_url_raw="第1集$https://media.test/cached.m3u8$m3u8",
            cached_at=_utcnow(),
        )
    )
    await db_session.commit()

    def _no_network(*_args, **_kwargs):
        raise AssertionError("回退命中了缓存，不应再请求资源站")

    monkeypatch.setattr(detail_module, "SourceClient", _no_network)

    response = await _post_detail(
        db_session, {"title": "回退片", "year": 2024, "sources": []}
    )

    assert response.status_code == 200
    body = response.json()
    assert len(body["sources"]) == 1
    assert body["sources"][0]["site_id"] == 1
    assert body["sources"][0]["original_id"] == "cached-1"
    assert len(body["sources"][0]["episodes"]) == 1
    assert body["failed_sources"] == []


async def test_detail_cache_write_sets_norm_and_marks_dirty(db_session):
    await _add_site(db_session, 1, "缓存站")
    await db_session.commit()
    _FakeSourceClient.behavior = {
        1: {
            "items": [
                {
                    "title": "测试片【影视解说】",
                    "year": 2024,
                    "play_url_raw": "第1集$https://media.test/1.m3u8$m3u8",
                }
            ]
        }
    }

    response = await _post_detail(
        db_session,
        {
            "title": "测试片",
            "year": 2024,
            "sources": [{"site_id": 1, "original_id": "new-1"}],
        },
    )
    assert response.status_code == 200
    row = (
        await db_session.execute(
            select(VideoCache).where(
                VideoCache.site_id == 1,
                VideoCache.original_id == "new-1",
            )
        )
    ).scalar_one()
    assert row.norm_title == normalize_title("测试片【影视解说】") == "测试片"
    dirty = set(
        (
            await db_session.execute(select(AggregatedDirtyTitle.norm_title))
        ).scalars().all()
    )
    assert "测试片" in dirty


async def test_detail_cache_update_marks_old_and_new_norm_dirty(db_session):
    await _add_site(db_session, 1, "缓存站")
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="upd-1",
            title="旧片名",
            norm_title="旧片名",
            year=2024,
            cached_at=_utcnow(),
        )
    )
    await db_session.commit()
    _FakeSourceClient.behavior = {
        1: {
            "items": [
                {
                    "title": "新片名【影视解说】",
                    "year": 2025,
                    "play_url_raw": "第1集$https://media.test/1.m3u8$m3u8",
                }
            ]
        }
    }

    response = await _post_detail(
        db_session,
        {
            "title": "旧片名",
            "year": 2024,
            "sources": [{"site_id": 1, "original_id": "upd-1"}],
        },
    )
    assert response.status_code == 200
    row = (
        await db_session.execute(
            select(VideoCache).where(VideoCache.original_id == "upd-1")
        )
    ).scalar_one()
    assert row.title == "新片名【影视解说】"
    assert row.norm_title == "新片名"
    dirty = set(
        (
            await db_session.execute(select(AggregatedDirtyTitle.norm_title))
        ).scalars().all()
    )
    assert "旧片名" in dirty and "新片名" in dirty


async def test_detail_background_refresh_marks_new_cache_row_dirty(
    db_session, monkeypatch
):
    await _add_site(db_session, 1, "后台站")
    await db_session.commit()
    monkeypatch.setattr(
        detail_module, "async_session_factory", async_session_factory
    )
    _FakeSourceClient.behavior = {
        1: {
            "items": [
                {
                    "title": "后台片",
                    "year": 2024,
                    "play_url_raw": "第1集$https://media.test/bg.m3u8$m3u8",
                }
            ]
        }
    }
    await detail_module._detail_refresh_bg(
        1, "https://1.test", "后台站", "bg-1", (1, "bg-1")
    )
    async with async_session_factory() as db:
        row = (
            await db.execute(
                select(VideoCache).where(VideoCache.original_id == "bg-1")
            )
        ).scalar_one()
        assert row.norm_title == "后台片"
        dirty = set(
            (
                await db.execute(select(AggregatedDirtyTitle.norm_title))
            ).scalars().all()
        )
        assert "后台片" in dirty


async def test_clear_video_cache_marks_dirty_titles(db_session):
    await _add_site(db_session, 1, "缓存站")
    db_session.add(
        VideoCache(
            site_id=1,
            original_id="clr-1",
            title="待清片",
            norm_title="待清片",
            year=2024,
        )
    )
    await db_session.commit()

    result = await clear_video_cache(db_session)
    assert result["deleted"] == 1
    dirty = set(
        (
            await db_session.execute(select(AggregatedDirtyTitle.norm_title))
        ).scalars().all()
    )
    assert "待清片" in dirty


async def test_unparsable_play_url_reports_parse_failure(db_session):
    await _add_site(db_session, 1, "坏数据站")
    await db_session.commit()
    _FakeSourceClient.behavior = {
        1: {"items": [{"title": "测试片", "year": 2024, "play_url_raw": "没有美元符号"}]}
    }

    response = await _post_detail(
        db_session,
        {
            "title": "测试片",
            "year": 2024,
            "sources": [{"site_id": 1, "original_id": "bad-play"}],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["sources"] == []
    assert body["failed_sources"] == [
        {"site_id": 1, "site_name": "坏数据站", "error": "播放串解析失败"}
    ]


async def test_empty_detail_response_reports_empty(db_session):
    await _add_site(db_session, 1, "空响应站")
    await db_session.commit()
    _FakeSourceClient.behavior = {1: {"items": []}}

    response = await _post_detail(
        db_session,
        {
            "title": "测试片",
            "year": 2024,
            "sources": [{"site_id": 1, "original_id": "empty-1"}],
        },
    )

    assert response.status_code == 200
    assert response.json()["failed_sources"][0]["error"] == "详情为空"


async def test_missing_site_reports_readable_reason(db_session):
    response = await _post_detail(
        db_session,
        {
            "title": "测试片",
            "year": 2024,
            "sources": [{"site_id": 999, "original_id": "ghost"}],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["sources"] == []
    assert body["failed_sources"] == [
        {"site_id": 999, "site_name": None, "error": "站点不存在"}
    ]
