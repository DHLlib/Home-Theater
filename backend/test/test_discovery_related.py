import httpx
import pytest
from fastapi import FastAPI

from app.api import discovery as discovery_module
from app.api.discovery import router as discovery_router
from app.db import get_db
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    Site,
    VideoCache,
    VideoMetaExternal,
)
from app.services.discovery.relations import (
    _recall_by_people_ids,
    related_for_video,
)
from app.services.enrichment.service import work_key


@pytest.fixture(autouse=True)
def _reset_related_cache():
    discovery_module.invalidate_related_cache()
    yield
    discovery_module.invalidate_related_cache()


def _video(title: str, year: int | None, sources: int = 1) -> AggregatedVideoV3:
    return AggregatedVideoV3(
        title=title,
        year=year,
        norm_title=title.lower(),
        source_count=sources,
        poster_url=f"https://img.test/{title}.jpg",
    )


def _api_client(db_session) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(discovery_router, prefix="/api")

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def test_meta_by_title_uses_stable_key(db_session):
    """详情卡片用标题+年份取元信息：聚合行 id 会随增量刷新变化。"""
    db_session.add(_video("蝙蝠侠", 2026, sources=3))
    await db_session.commit()

    async with _api_client(db_session) as client:
        same_year = await client.get(
            "/api/discovery/meta", params={"title": "蝙蝠侠", "year": 2026}
        )
        assert same_year.status_code == 200
        assert same_year.json()["title"] == "蝙蝠侠"

        # 资源站年份经常对不上：退一步只按标题取
        fallback = await client.get(
            "/api/discovery/meta", params={"title": "蝙蝠侠", "year": 1999}
        )
        assert fallback.status_code == 200
        assert fallback.json()["title"] == "蝙蝠侠"

        missing = await client.get(
            "/api/discovery/meta", params={"title": "不存在的片名"}
        )
        assert missing.status_code == 404


async def test_related_endpoint_cache_hit_and_invalidation(db_session, monkeypatch):
    calls: list[int] = []

    async def fake_related(db, video_id, limit):
        calls.append(video_id)
        return {"seed": {"id": video_id}, "nodes": []}

    monkeypatch.setattr(discovery_module, "related_for_video", fake_related)
    async with _api_client(db_session) as client:
        first = await client.get(
            "/api/discovery/related/7", params={"limit": 5}
        )
        second = await client.get(
            "/api/discovery/related/7", params={"limit": 5}
        )
        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json() == second.json()
        assert calls == [7]

        discovery_module.invalidate_related_cache()
        third = await client.get(
            "/api/discovery/related/7", params={"limit": 5}
        )
        assert third.status_code == 200
        assert calls == [7, 7]


def _meta(
    video: AggregatedVideoV3,
    *,
    keywords: list[str] | None = None,
    genres: list[str] | None = None,
    collection_id: int | None = None,
    collection_name: str | None = None,
    popularity: float = 10.0,
    media_type: str = "movie",
    intro: str | None = None,
    cast_ids: list[str] | None = None,
    cast_names: list[str] | None = None,
    director_ids: list[str] | None = None,
    director_names: list[str] | None = None,
    external_id: str | None = None,
) -> VideoMetaExternal:
    return VideoMetaExternal(
        provider="tmdb",
        work_key=work_key(video.norm_title, video.year),
        external_id=external_id or str(abs(hash(video.title)) % 100000),
        media_type=media_type,
        title_zh=video.title,
        year=video.year,
        intro=intro,
        keywords=keywords,
        genres=genres,
        collection_id=collection_id,
        collection_name=collection_name,
        popularity=popularity,
        cast_ids=cast_ids,
        cast_names=cast_names,
        director_ids=director_ids,
        director_names=director_names,
    )


@pytest.mark.asyncio
async def test_related_orders_by_signals_and_drops_weak_edges(db_session) -> None:
    seed = _video("沙丘2", 2024, sources=4)
    same_collection = _video("沙丘", 2021, sources=3)
    same_keyword = _video("流浪地球", 2019, sources=2)
    weak_genre = _video("某剧情片", 2020)
    single_genre = _video("只有类型", 2022)
    tv_match = _video("电视剧版", 2023)
    db_session.add_all(
        [seed, same_collection, same_keyword, weak_genre, single_genre, tv_match]
    )
    await db_session.flush()

    db_session.add_all(
        [
            _meta(
                seed,
                keywords=["desert", "space"],
                genres=["科幻", "冒险"],
                collection_id=10,
                collection_name="沙丘",
                popularity=50,
            ),
            _meta(
                same_collection,
                keywords=["desert", "space"],
                genres=["科幻"],
                collection_id=10,
                collection_name="沙丘",
            ),
            _meta(same_keyword, keywords=["space"], genres=["科幻", "冒险"]),
            _meta(weak_genre, keywords=[], genres=["剧情"]),
            _meta(single_genre, keywords=[], genres=["科幻"]),
            _meta(
                tv_match,
                keywords=["desert", "space"],
                genres=["科幻", "冒险"],
                media_type="tv",
            ),
        ]
    )
    await db_session.commit()

    result = await related_for_video(db_session, seed.id, limit=10)

    assert result["seed"]["matched"] is True
    assert result["seed"]["collection"] == "沙丘"
    titles = [node["title"] for node in result["nodes"]]
    assert titles == ["沙丘", "流浪地球"]
    assert result["nodes"][0]["same_collection"] is True
    assert result["nodes"][0]["score"] > result["nodes"][1]["score"]
    assert all(0 < node["score"] <= 1 for node in result["nodes"])
    assert result["nodes"][0]["shared_keywords"] == ["desert", "space"]


@pytest.mark.asyncio
async def test_unmatched_seed_returns_empty_graph(db_session) -> None:
    seed = _video("没有 TMDB 记录", 2020)
    db_session.add(seed)
    await db_session.commit()

    result = await related_for_video(db_session, seed.id, limit=10)

    assert result["seed"]["matched"] is False
    assert result["nodes"] == []


@pytest.mark.asyncio
async def test_meta_for_video_exposes_tags(db_session) -> None:
    from app.services.discovery.relations import meta_for_video

    seed = _video("沙丘2", 2024)
    db_session.add(seed)
    await db_session.flush()
    db_session.add(
        _meta(
            seed,
            keywords=["desert", "space"],
            genres=["科幻", "冒险"],
            collection_id=10,
            collection_name="沙丘",
            intro="来自 TMDB 的简介",
        )
    )
    await db_session.commit()

    data = await meta_for_video(db_session, seed.id)

    assert data["matched"] is True
    assert data["genres"] == ["科幻", "冒险"]
    assert data["keywords"] == ["desert", "space"]
    assert data["collection"] == "沙丘"
    assert data["intro"] == "来自 TMDB 的简介"

    with pytest.raises(LookupError):
        await meta_for_video(db_session, 999999)


@pytest.mark.asyncio
async def test_local_tags_recall_when_keywords_missing(db_session, monkeypatch) -> None:
    import app.services.discovery.relations as rel

    monkeypatch.setattr(rel, "LOCAL_TAG_MIN_DF", 1)
    rel._local_tag_stats_cache.clear()

    site = Site(name="tag-site", base_url="http://tag.test")
    seed = _video("Seed Film", 2024, sources=2)
    candidate = _video("Candidate Film", 2023, sources=2)
    db_session.add_all([site, seed, candidate])
    await db_session.flush()

    db_session.add_all(
        [
            VideoCache(
                site_id=site.id,
                original_id="s1",
                title="Seed Film",
                tags=["mystery", "scifi"],
            ),
            VideoCache(
                site_id=site.id,
                original_id="c1",
                title="Candidate Film",
                tags=["mystery", "scifi"],
            ),
        ]
    )
    await db_session.flush()
    db_session.add_all(
        [
            AggregatedSource(
                aggregated_video_id=seed.id,
                site_id=site.id,
                original_id="s1",
                type_name="电影",
            ),
            AggregatedSource(
                aggregated_video_id=candidate.id,
                site_id=site.id,
                original_id="c1",
                type_name="电影",
            ),
            _meta(seed, keywords=[], genres=[]),
            _meta(candidate, keywords=[], genres=[]),
        ]
    )
    await db_session.commit()

    result = await related_for_video(db_session, seed.id, limit=5)

    assert [node["id"] for node in result["nodes"]] == [candidate.id]
    assert result["nodes"][0]["shared_tags"] == ["mystery", "scifi"]
    rel._local_tag_stats_cache.clear()


@pytest.mark.asyncio
async def test_shared_director_creates_edge(db_session, monkeypatch) -> None:
    import app.services.discovery.relations as rel

    rel._people_stats_cache.clear()

    site = Site(name="people-site", base_url="http://people.test")
    seed = _video("Seed Person", 2024, sources=2)
    candidate = _video("Candidate Person", 2023, sources=2)
    db_session.add_all([site, seed, candidate])
    await db_session.flush()

    db_session.add_all(
        [
            VideoCache(
                site_id=site.id,
                original_id="p1",
                title="Seed Person",
                actors="张三,李四",
                director="王五",
            ),
            VideoCache(
                site_id=site.id,
                original_id="p2",
                title="Candidate Person",
                actors="张三,李四",
                director="王五",
            ),
        ]
    )
    await db_session.flush()
    db_session.add_all(
        [
            AggregatedSource(
                aggregated_video_id=seed.id,
                site_id=site.id,
                original_id="p1",
                type_name="电影",
            ),
            AggregatedSource(
                aggregated_video_id=candidate.id,
                site_id=site.id,
                original_id="p2",
                type_name="电影",
            ),
            _meta(seed, keywords=[], genres=[]),
            _meta(candidate, keywords=[], genres=[]),
        ]
    )
    await db_session.commit()

    result = await related_for_video(db_session, seed.id, limit=5)

    assert [node["id"] for node in result["nodes"]] == [candidate.id]
    assert "导演 王五" in result["nodes"][0]["shared_people"]
    rel._people_stats_cache.clear()


@pytest.mark.asyncio
async def test_tmdb_person_ids_create_edge_without_local_names(db_session) -> None:
    seed = _video("Seed Ids", 2024, sources=2)
    candidate = _video("Candidate Ids", 2023, sources=2)
    db_session.add_all([seed, candidate])
    await db_session.flush()
    db_session.add_all(
        [
            _meta(
                seed,
                keywords=[],
                genres=[],
                cast_ids=["1", "2"],
                cast_names=["刘德华", "梁朝伟"],
                director_ids=["9"],
                director_names=["杜琪峰"],
            ),
            _meta(
                candidate,
                keywords=[],
                genres=[],
                cast_ids=["1", "2"],
                cast_names=["刘德华", "梁朝伟"],
                director_ids=["9"],
                director_names=["杜琪峰"],
            ),
        ]
    )
    await db_session.commit()

    result = await related_for_video(db_session, seed.id, limit=5)

    assert [node["id"] for node in result["nodes"]] == [candidate.id]
    assert "导演 杜琪峰" in result["nodes"][0]["shared_people"]


@pytest.mark.asyncio
async def test_recall_keeps_same_external_version(db_session) -> None:
    seed = _video("Duplicate Seed", 2024)
    candidate = _video("Duplicate Seed 国语", 2024)
    db_session.add_all([seed, candidate])
    await db_session.flush()
    db_session.add_all(
        [
            _meta(
                seed,
                external_id="777",
                cast_ids=["1"],
                cast_names=["甲"],
            ),
            _meta(candidate, external_id="777"),
        ]
    )
    await db_session.commit()

    rows = await _recall_by_people_ids(
        db_session,
        work_key(seed.norm_title, seed.year),
        "777",
        ["1"],
        [],
        None,
        10,
    )

    assert candidate.norm_title in {
        row.work_key.split("\x1f")[0] for row in rows
    }


@pytest.mark.asyncio
async def test_unknown_video_raises(db_session) -> None:
    with pytest.raises(LookupError):
        await related_for_video(db_session, 999999, limit=10)


@pytest.mark.asyncio
async def test_generic_keywords_do_not_connect_unrelated_works(
    db_session, monkeypatch
) -> None:
    from app.services.discovery import relations as relations_module

    seed = _video("流浪地球2", 2023, sources=2)
    dexter = _video("嗜血法医：杀魔复生", 2026)
    expanse = _video("苍穹浩瀚 第一季", 2015)
    db_session.add_all([seed, dexter, expanse])
    await db_session.flush()

    db_session.add_all(
        [
            _meta(
                seed,
                keywords=["based on novel or book", "father son relationship", "space station"],
                genres=["科幻"],
            ),
            _meta(
                dexter,
                keywords=["based on novel or book", "father son relationship"],
                genres=["剧情", "犯罪"],
            ),
            _meta(
                expanse,
                keywords=["based on novel or book", "space station"],
                genres=["Sci-Fi & Fantasy"],
            ),
        ]
    )
    await db_session.commit()

    async def fake_keyword_stats(_db):
        return (
            {
                "based on novel or book": 7103,
                "father son relationship": 800,
                "space station": 300,
            },
            78000,
        )

    async def fake_genre_stats(_db):
        return (
            {"剧情": 57383, "犯罪": 13665, "科幻": 9000},
            100000,
        )

    monkeypatch.setattr(relations_module, "_keyword_stats", fake_keyword_stats)
    monkeypatch.setattr(relations_module, "_genre_stats", fake_genre_stats)

    result = await related_for_video(db_session, seed.id, limit=10)

    titles = [node["title"] for node in result["nodes"]]
    assert titles == ["苍穹浩瀚 第一季"]
    assert result["nodes"][0]["shared_genres"] == ["科幻"]
    assert "based on novel or book" not in result["nodes"][0]["shared_keywords"]
