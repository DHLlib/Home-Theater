"""本地 embedding 文档、同步和搜索兜底测试。"""

from __future__ import annotations

import struct

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select

from app.api.videos.listing import router as videos_router
from app.api.embedding import router as embedding_router
from app.db import get_db
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    Site,
    VideoCache,
    VideoEmbedding,
    VideoMetaExternal,
)
from app.schemas import AggregatedListResponse, AggregatedVideo
from app.services.embedding import documents, runtime, search
from app.services.embedding.model import check_availability
from conftest import async_session_factory

_REAL_MODEL_READY = check_availability().available


class FakeVector:
    def __init__(self, dim: int, fill: float = 0.1) -> None:
        self.shape = (dim,)
        self._data = b"".join(struct.pack("<f", fill) for _ in range(dim))

    def tobytes(self) -> bytes:
        return self._data


class FakeEmbedder:
    def __init__(self, dim: int = 4) -> None:
        self.dim = dim
        self.calls: list[int] = []

    def embed_passages(self, texts: list[str]):
        self.calls.append(len(texts))
        return [FakeVector(self.dim) for _ in texts]


@pytest.fixture(autouse=True)
def _reset_embedding_runtime():
    runtime.reset_embedding_runtime_state()
    runtime._worker_task = None
    runtime._stop_event = None
    yield
    runtime.reset_embedding_runtime_state()
    runtime._worker_task = None
    runtime._stop_event = None


def test_clean_search_intro_rejects_placeholders():
    assert documents.clean_search_intro("<p>暂无内容</p>") == ""
    assert documents.clean_search_intro("内详") == ""
    assert documents.clean_search_intro("A" * 30) == "A" * 30
    cleaned = documents.clean_search_intro(
        "<p>一个足够长的剧情简介，包含占位词暂无内容但后面还有真正的剧情说明。</p>"
    )
    assert cleaned
    assert "暂无内容" not in cleaned
    assert "<p>" not in cleaned


def test_build_search_document_includes_metadata_and_intro():
    doc = documents.build_search_document(
        title="测试电影",
        original_title="Test Movie",
        year=2024,
        media_type="movie",
        genres=["科幻", "动作"],
        keywords=["太空", "冒险"],
        intro="这是一个足够长的剧情简介，讲述测试故事。",
        director_names=["某导演"],
        cast_names=["某演员", "另一演员"],
    )
    assert "测试电影" in doc
    assert "Test Movie" in doc
    assert "类型：科幻、动作" in doc
    assert "简介：这是一个足够长的剧情简介" in doc
    assert "主演：某演员、另一演员" in doc


async def _seed_works(db_session):
    site = Site(name="embedding-test-site", base_url="http://embedding.test")
    db_session.add(site)
    await db_session.flush()

    def add_work(norm_title, year, title, external_id, media_type, tmdb_intro, local_intro=None):
        video = AggregatedVideoV3(
            id=None,
            title=title,
            year=year,
            norm_title=norm_title,
            source_count=1,
        )
        db_session.add(video)
        meta = VideoMetaExternal(
            provider="tmdb",
            work_key=f"{norm_title}\x1f{year if year is not None else ''}",
            external_id=external_id,
            media_type=media_type,
            title_zh=title,
            year=year,
            intro=tmdb_intro,
        )
        db_session.add(meta)
        return video, None, meta

    video_a, _, meta_a = add_work("alpha", 2020, "Alpha", "100", "movie", "A long TMDB synopsis.")
    video_b, _, meta_b = add_work("beta", 2021, "Beta", "200", "movie", None, local_intro=True)
    video_c, _, meta_c = add_work("gamma", 2022, "Gamma", "300", "tv", "")
    await db_session.flush()
    assert site.id is not None
    sources = []
    for video, external_id in ((video_a, "100"), (video_b, "200"), (video_c, "300")):
        source = AggregatedSource(
            aggregated_video_id=video.id,
            site_id=site.id,
            original_id=f"origin-{external_id}",
            site_name=site.name,
            type_name="电影",
        )
        db_session.add(source)
        sources.append(source)
    cache = VideoCache(
        site_id=site.id,
        original_id="origin-200",
        title="Beta",
        norm_title="beta",
        intro="<p>来源站的剧情简介，讲述一个人寻找失踪家人的漫长旅程。</p>",
    )
    db_session.add(cache)
    await db_session.commit()
    return site, (video_a, video_b, video_c)


async def test_collect_desired_embeddings_uses_tmdb_and_source_fallback(db_session):
    await _seed_works(db_session)
    desired, stats = await runtime._collect_desired_embeddings(db_session)
    by_external = {item.external_id: item for item in desired}
    assert set(by_external) == {"100", "200", "300"}
    assert "A long TMDB synopsis." in by_external["100"].doc
    assert "来源站的剧情简介" in by_external["200"].doc
    assert "<p>" not in by_external["200"].doc
    assert "简介：" not in by_external["300"].doc
    assert stats["total_works"] == 3
    assert stats["tmdb_intro"] == 1
    assert stats["source_intro"] == 1
    assert stats["no_intro"] == 1


async def test_sync_embeddings_is_incremental_and_removes_stale(db_session, monkeypatch):
    await _seed_works(db_session)
    fake = FakeEmbedder()
    monkeypatch.setattr(runtime, "async_session_factory", async_session_factory)
    monkeypatch.setattr(runtime, "get_embedder", lambda: fake)
    monkeypatch.setattr(runtime, "read_model_dim", lambda: 4)

    async def _no_wait(stop_event=None):
        return None

    monkeypatch.setattr(runtime.playback_guard, "wait_until_idle", _no_wait)

    await runtime.sync_embeddings()
    rows = (
        await db_session.execute(select(VideoEmbedding).where(VideoEmbedding.model == "bge-small-zh-v1.5"))
    ).scalars().all()
    assert len(rows) == 3
    assert all(row.dim == 4 and row.vector for row in rows)
    assert runtime.get_runtime_state()["ready"] is True
    first_calls = list(fake.calls)

    await runtime.sync_embeddings()
    assert fake.calls == first_calls
    assert runtime.get_runtime_state()["unchanged"] == 3

    await db_session.execute(
        delete(VideoMetaExternal).where(VideoMetaExternal.external_id == "300")
    )
    await db_session.commit()
    await runtime.sync_embeddings()
    remaining = (
        await db_session.execute(select(VideoEmbedding.external_id))
    ).scalars().all()
    assert set(remaining) == {"100", "200"}


async def _search_app(db_session, monkeypatch, semantic_result):
    def _ready():
        return True

    async def _fake_semantic(db, query, *, page=1, per_page=20):
        _fake_semantic.calls.append((query, page, per_page))
        return semantic_result

    _fake_semantic.calls = []
    monkeypatch.setattr(runtime, "embedding_search_ready", _ready)
    monkeypatch.setattr(search, "semantic_search_page", _fake_semantic)

    app = FastAPI()
    app.include_router(videos_router, prefix="/api")

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    return app, transport, _fake_semantic


async def test_search_falls_back_to_semantic_when_title_empty(db_session, monkeypatch):
    site, videos = await _seed_works(db_session)
    semantic = AggregatedListResponse(
        items=[AggregatedVideo(title="Alpha", year=2020, sources=[], source_count=1)],
        failed_sources=[],
    )
    app, transport, fake = await _search_app(db_session, monkeypatch, semantic)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/videos/search", params={"wd": "记不住片名的剧情描述", "pg": 1}
        )
    assert response.status_code == 200
    assert [item["title"] for item in response.json()["items"]] == ["Alpha"]
    assert fake.calls


async def test_search_keeps_title_results_and_skips_semantic(db_session, monkeypatch):
    await _seed_works(db_session)
    semantic = AggregatedListResponse(
        items=[AggregatedVideo(title="不该出现", sources=[], source_count=1)],
        failed_sources=[],
    )
    app, transport, fake = await _search_app(db_session, monkeypatch, semantic)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/videos/search", params={"wd": "Alpha", "pg": 1})
    assert response.status_code == 200
    assert [item["title"] for item in response.json()["items"]] == ["Alpha"]
    assert not fake.calls


async def test_embedding_status_reports_disabled_component(db_session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "embedding_enabled", False)
    app = FastAPI()
    app.include_router(embedding_router, prefix="/api")

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/embedding/status")
    assert response.status_code == 200
    payload = response.json()
    assert payload["enabled"] is False
    assert payload["indexed_works"] == 0
    assert "state" in payload


@pytest.mark.skipif(not _REAL_MODEL_READY, reason="未安装 embedding 依赖或模型文件")
async def test_real_model_semantic_search_returns_target(db_session, monkeypatch):
    from app.config import settings

    await _seed_works(db_session)
    monkeypatch.setattr(settings, "embedding_enabled", True)
    monkeypatch.setattr(runtime, "async_session_factory", async_session_factory)

    async def _no_wait(stop_event=None):
        return None

    monkeypatch.setattr(runtime.playback_guard, "wait_until_idle", _no_wait)
    await runtime.sync_embeddings()
    result = await search.semantic_search_page(
        db_session, "一个人寻找失踪家人的漫长旅程", page=1, per_page=10
    )
    assert result is not None
    assert result.items
    assert result.items[0].title == "Beta"
