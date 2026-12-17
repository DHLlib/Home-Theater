"""TMDB 后台补全：标题清洗、打分/接受规则、客户端行为。

全部离线：客户端用 httpx.MockTransport，不依赖外网与密钥。
"""

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from datetime import timedelta

from app.api import system as system_module
from app.api.videos import detail as detail_module
from app.db import get_db
from app.models import VideoCache, VideoEnrichmentMiss, VideoExternalId, _utcnow
from app.services.enrichment.client import TmdbAuthError, TmdbClient
from app.services.enrichment.matcher import (
    acceptance,
    build_queries,
    clean_title,
    fuzzy_acceptance,
    is_non_work_title,
    matches_alias,
    normalize,
    pick_best,
    query_variants,
    score_candidate,
)
from app.services.enrichment.service import (
    _miss_retry_allowed,
    count_candidates,
    enrich_video,
    maybe_enqueue,
    scan_candidates,
)


def _candidate(title: str, release: str | None, query: str, query_year: int | None,
               rank: int = 0, media_type: str = "movie"):
    item = {"id": 1, "title": title}
    if release:
        item["release_date"] = release
    return score_candidate(item, media_type, rank, normalize(query), query_year)


def test_clean_title_strips_language_and_quality() -> None:
    assert clean_title("狂飙[国语]") == "狂飙"
    assert clean_title("奥本海默.HD中字") == "奥本海默"
    assert clean_title("三体 第1集") == "三体"
    assert clean_title("某某[影视解说]") == "某某"
    assert clean_title("流浪地球：飞跃2020特别版") == "流浪地球：飞跃2020特别版"


def test_clean_title_unwraps_full_brackets_and_edition() -> None:
    assert (
        clean_title("【复仇者联盟4：终局之战加长彩蛋版】")
        == "复仇者联盟4：终局之战"
    )
    assert clean_title("复仇者联盟4：终局之战彩蛋版") == "复仇者联盟4：终局之战"


def test_query_variants_adds_colon_prefix() -> None:
    variants = query_variants("【复仇者联盟4：终局之战加长彩蛋版】")
    assert variants[0] == "复仇者联盟4：终局之战"
    assert "复仇者联盟4" in variants


def test_non_work_titles_are_not_enriched() -> None:
    assert is_non_work_title("无间道【影视解说】")
    assert is_non_work_title("复仇者联盟4预告片")
    assert not is_non_work_title("解说员")


def test_clean_title_drops_bracket_metadata() -> None:
    assert clean_title("拨云见日(2025)") == "拨云见日"
    assert clean_title("荣耀(韩版)") == "荣耀"
    assert clean_title("迷雾中的她(下)") == "迷雾中的她"


def test_query_variants_keeps_part_and_script_variants() -> None:
    assert "迷雾中的她 下" in query_variants("迷雾中的她(下)")
    assert "我是K 第二部" in query_variants("我是K（第2部）")
    dune = query_variants("沙丘 Dune")
    assert "沙丘" in dune
    assert "Dune" in dune
    assert "片名B" in query_variants("片名A|片名B")


def test_fuzzy_acceptance_guards_sequels_and_years() -> None:
    exact = _candidate(
        "复仇者联盟4：终局之战",
        "2019-04-24",
        "复仇者联盟4终局之战加长版",
        2019,
    )
    assert fuzzy_acceptance(exact, 2019, "复仇者联盟4终局之战加长版")

    sequel = _candidate(
        "复仇者联盟3：无限战争",
        "2018-04-25",
        "复仇者联盟4终局之战",
        2019,
    )
    assert not fuzzy_acceptance(sequel, 2019, "复仇者联盟4终局之战")

    drift = _candidate("流浪地球", "2019-02-05", "流浪地球", 2020)
    assert fuzzy_acceptance(drift, 2020, "流浪地球")
    distant = _candidate("流浪地球", "2019-02-05", "流浪地球", 2021)
    assert not fuzzy_acceptance(distant, 2021, "流浪地球")

    part = _candidate("我是K", "2026-01-01", "我是K第2部", 2026)
    assert fuzzy_acceptance(part, 2026, "我是K第2部")

    shared_words = _candidate(
        "Snow Man：《RAYS》东京巨蛋巡回演唱会",
        "2025-01-01",
        "与Snow Man同行",
        2025,
    )
    assert not fuzzy_acceptance(shared_words, 2025, "与Snow Man同行")


def test_query_variants_handles_season_and_region_prefix() -> None:
    assert "真正的侦探" in query_variants("真正的侦探 第二季")
    assert "我可能不会爱你" in query_variants("日版我可能不会爱你")
    assert "东京男子图鉴" in query_variants("东京男子图鉴2019")


def test_accept_exact_title_same_year() -> None:
    candidate = _candidate("星际穿越", "2014-11-07", "星际穿越", 2014)
    assert acceptance(candidate, 2014) == (True, False)


def test_reject_same_title_with_distant_year() -> None:
    candidate = _candidate("星际穿越", "2016-01-01", "星际穿越", 2019)
    assert acceptance(candidate, 2019) == (False, False)


def test_alias_path_requested_for_year_match_but_low_similarity() -> None:
    candidate = _candidate("方形", "2017-08-25", "自由广场", 2017)
    accepted, needs_alias = acceptance(candidate, 2017)
    assert accepted is False and needs_alias is True


def test_year_unknown_requires_near_exact_title() -> None:
    good = _candidate("星际穿越", None, "星际穿越", None)
    assert acceptance(good, None) == (True, False)
    weak = _candidate("我们", "2019-03-22", "我们Noi", None)
    assert acceptance(weak, None) == (False, False)


def test_matches_alias_exact_and_fuzzy() -> None:
    assert matches_alias(["自由广场", "The Square"], "自由广场")
    assert not matches_alias(["蒙冤之战"], "泰版记得-儿子的战争")


def test_pick_best_prefers_higher_confidence() -> None:
    low = _candidate("别的片", "2020-01-01", "星际穿越", 2014, rank=2)
    high = _candidate("星际穿越", "2014-11-07", "星际穿越", 2014, rank=0)
    assert pick_best([low, high]) is high


def test_build_queries_dedupes_and_limits() -> None:
    queries = build_queries(
        ["流浪地球国语", "流浪地球", "流浪地球粤语"], limit=3
    )
    assert queries[0].text == "流浪地球"
    assert len(queries) <= 3


def test_build_queries_marks_season_titles() -> None:
    queries = build_queries(["豪斯医生第七季"], limit=5)
    assert any(query.season and query.text == "豪斯医生" for query in queries)


def test_season_query_relaxes_year_for_tv() -> None:
    item = {"id": 1408, "name": "豪斯医生", "first_air_date": "2004-11-16"}
    candidate = score_candidate(item, "tv", 0, normalize("豪斯医生"), 2010)
    assert acceptance(candidate, 2010) == (False, False)
    assert acceptance(candidate, 2010, season=True) == (True, False)


def test_season_query_falls_back_to_alias_for_english_title() -> None:
    item = {"id": 1, "name": "Love, Death & Robots", "first_air_date": "2019-03-15"}
    candidate = score_candidate(item, "tv", 0, normalize("爱死亡和机器人"), 2025)
    accepted, needs_alias = acceptance(candidate, 2025, season=True)
    assert accepted is False
    assert needs_alias is True


def test_maybe_enqueue_without_worker_is_noop() -> None:
    # worker 未启动（测试环境不跑 lifespan）：只应静默返回
    maybe_enqueue("星际穿越", 2014)


@pytest.mark.asyncio
async def test_enqueue_works_dedupes(monkeypatch) -> None:
    import asyncio

    from app.services.enrichment import service

    class _AliveWorker:
        def done(self) -> bool:
            return False

    queue: asyncio.Queue = asyncio.Queue(maxsize=10)
    monkeypatch.setattr(service, "_queue", queue)
    monkeypatch.setattr(service, "_worker", _AliveWorker())
    monkeypatch.setattr(service, "_pending", set())

    added = service.enqueue_works(
        [("星际穿越", 2014), ("星际穿越", 2014), ("流浪地球", 2019)]
    )

    assert added == 2
    assert queue.qsize() == 2


@pytest.mark.asyncio
async def test_detail_endpoint_enqueues_enrichment(db_session, monkeypatch) -> None:
    calls: list[tuple[str, int | None]] = []
    monkeypatch.setattr(
        detail_module, "maybe_enqueue", lambda title, year: calls.append((title, year))
    )

    async def _no_hidden_filter(_db):
        return False

    monkeypatch.setattr(detail_module, "_hidden_video_filter", _no_hidden_filter)

    app = FastAPI()
    app.include_router(detail_module.router, prefix="/api")

    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/videos/detail",
            json={"title": "测试片", "year": 2024, "sources": []},
        )

    assert response.status_code == 200
    assert calls == [("测试片", 2024)]


@pytest.mark.asyncio
async def test_stats_endpoint_reports_db_counts(db_session) -> None:
    now = _utcnow()
    db_session.add_all(
        [
            VideoExternalId(
                video_id=1, provider="tmdb", work_key="w1", external_id="10",
                media_type="movie", confidence=0.9, match_method="title", matched_at=now,
            ),
            VideoExternalId(
                video_id=2, provider="tmdb", work_key="w2", external_id="11",
                media_type="tv", confidence=0.8, match_method="alias", matched_at=now,
            ),
            VideoEnrichmentMiss(
                video_id=3, provider="tmdb", work_key="w3", title="找不到的片", year=2024,
                reason="no_match", attempts=2, last_attempt_at=now,
            ),
        ]
    )
    await db_session.commit()

    app = FastAPI()
    app.include_router(system_module.router, prefix="/api")

    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/system/enrichment/stats")

    assert response.status_code == 200
    body = response.json()
    assert body["db"]["matched_total"] == 2
    assert body["db"]["by_media_type"] == {"movie": 1, "tv": 1}
    assert body["db"]["miss_total"] == 1
    assert body["db"]["miss_by_reason"] == {"no_match": 1}
    assert body["db"]["matched_24h"] == 2
    assert "queue_size" in body and "circuit_open" in body


@pytest.mark.asyncio
async def test_record_miss_increments_attempts(db_session) -> None:
    from app.services.enrichment.service import _record_miss

    await _record_miss(db_session, 5, "某片\x1f2024", "某片", 2024, "no_match")
    await db_session.commit()
    await _record_miss(db_session, 5, "某片\x1f2024", "某片", 2024, "no_match")
    await db_session.commit()

    row = await db_session.scalar(
        select(VideoEnrichmentMiss).where(
            VideoEnrichmentMiss.work_key == "某片\x1f2024",
            VideoEnrichmentMiss.provider == "tmdb",
        )
    )
    assert row is not None
    assert row.attempts == 2


@pytest.mark.asyncio
async def test_miss_policy_exponential_backoff_and_terminal(db_session) -> None:
    now = _utcnow()
    miss = VideoEnrichmentMiss(
        video_id=1,
        provider="tmdb",
        work_key="冷却片\x1f2024",
        title="冷却片",
        year=2024,
        reason="no_match",
        attempts=1,
        last_attempt_at=now,
    )
    assert _miss_retry_allowed(miss) is False
    miss.last_attempt_at = now - timedelta(hours=25)
    assert _miss_retry_allowed(miss) is True
    miss.attempts = 2
    miss.last_attempt_at = now - timedelta(hours=25)
    assert _miss_retry_allowed(miss) is False
    miss.last_attempt_at = now - timedelta(hours=49)
    assert _miss_retry_allowed(miss) is True
    miss.attempts = 3
    assert _miss_retry_allowed(miss) is False

    skipped = VideoEnrichmentMiss(
        video_id=1,
        provider="tmdb",
        work_key="体育录像\x1f2024",
        title="体育录像",
        year=2024,
        reason="skipped",
        attempts=1,
        last_attempt_at=now,
    )
    assert _miss_retry_allowed(skipped) is False

    from app.models import AggregatedSource, AggregatedVideoV3, Site

    db_session.add(Site(id=1, name="policy-site", base_url="https://policy.test", enabled=True))
    video = AggregatedVideoV3(
        title="冷却片", year=2024, norm_title="冷却片", source_count=2
    )
    db_session.add(video)
    await db_session.flush()
    db_session.add(
        AggregatedSource(
            aggregated_video_id=video.id,
            site_id=1,
            original_id="policy-a",
            type_name="剧情片",
        )
    )
    db_session.add(
        VideoEnrichmentMiss(
            video_id=video.id,
            provider="tmdb",
            work_key="冷却片\x1f2024",
            title="冷却片",
            year=2024,
            reason="no_match",
            attempts=1,
            last_attempt_at=_utcnow(),
        )
    )
    await db_session.commit()

    assert await enrich_video(
        video.id, "冷却片", 2024, "冷却片", None
    ) == "missed"
    assert await scan_candidates(
        db_session, after_id=0, limit=10, min_sources=1
    ) == []
    assert await count_candidates(db_session, min_sources=1) == 0


@pytest.mark.asyncio
async def test_scan_candidates_filters_noise_and_matched(db_session) -> None:
    from app.models import AggregatedSource, AggregatedVideoV3, Site

    db_session.add(Site(id=1, name="scan-site", base_url="https://scan.test", enabled=True))
    videos = [
        AggregatedVideoV3(title="普通片", year=2020, norm_title="普通片", source_count=2),
        AggregatedVideoV3(title="足球集锦", year=2024, norm_title="足球集锦", source_count=2),
        AggregatedVideoV3(title="已匹配", year=2021, norm_title="已匹配", source_count=3),
        AggregatedVideoV3(title="单来源", year=2019, norm_title="单来源", source_count=1),
    ]
    db_session.add_all(videos)
    await db_session.flush()
    normal, sport, matched, single = videos
    db_session.add_all(
        [
            AggregatedSource(
                aggregated_video_id=normal.id, site_id=1, original_id="a", type_name="剧情片"
            ),
            AggregatedSource(
                aggregated_video_id=sport.id, site_id=1, original_id="b", type_name="足球"
            ),
            AggregatedSource(
                aggregated_video_id=matched.id, site_id=1, original_id="c", type_name="剧情片"
            ),
            AggregatedSource(
                aggregated_video_id=single.id, site_id=1, original_id="d", type_name="剧情片"
            ),
        ]
    )
    db_session.add(
        VideoExternalId(
            video_id=matched.id, provider="tmdb", work_key="已匹配\x1f2021",
            external_id="9", media_type="movie", confidence=1.0, matched_at=_utcnow(),
        )
    )
    await db_session.commit()

    rows = await scan_candidates(db_session, after_id=0, limit=10, min_sources=1)
    ids = [row[0] for row in rows]
    assert normal.id in ids
    assert sport.id not in ids
    assert matched.id not in ids
    assert single.id in ids

    rows_strict = await scan_candidates(db_session, after_id=0, limit=10, min_sources=2)
    assert [row[0] for row in rows_strict] == [normal.id]
    assert await count_candidates(db_session, min_sources=1) == 2


@pytest.mark.asyncio
async def test_scan_endpoint_requires_worker(db_session) -> None:
    app = FastAPI()
    app.include_router(system_module.router, prefix="/api")

    async def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/system/enrichment/scan", json={"min_sources": 2, "limit": 10}
        )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_scan_loop_completes_and_counts(db_session, monkeypatch) -> None:
    from app.services.enrichment import service

    class _AliveWorker:
        def done(self) -> bool:
            return False

    async def fake_count(_db, *, min_sources: int) -> int:
        return 2

    async def fake_candidates(_db, *, after_id: int, limit: int, min_sources: int):
        return (
            []
            if after_id >= 2
            else [(1, "甲", 2020, "甲片"), (2, "乙", 2021, "乙片")]
        )

    async def fake_enrich(video_id: int, _norm: str, _year, _title, _client) -> str:
        return "matched" if video_id == 1 else "missed"

    monkeypatch.setattr(service, "count_candidates", fake_count)
    monkeypatch.setattr(service, "scan_candidates", fake_candidates)
    monkeypatch.setattr(service, "enrich_video", fake_enrich)
    monkeypatch.setattr(service, "_client", object())
    monkeypatch.setattr(service, "_worker", _AliveWorker())

    try:
        await service.start_scan(min_sources=2, limit=0)
        task = service._scan_task
        assert task is not None
        await task

        assert service._scan_state["state"] == "done"
        assert service._scan_state["processed"] == 2
        assert service._scan_state["matched"] == 1
        assert service._scan_state["missed"] == 1
        assert service._scan_state["cursor"] == 2
    finally:
        service._client = None
        service._worker = None
        service._scan_task = None
        service._scan_state.update(
            {
                "state": "idle", "cursor": 0, "processed": 0, "matched": 0,
                "missed": 0, "skipped": 0, "cached": 0, "failed": 0,
                "total": 0, "error": None,
            }
        )


@pytest.mark.asyncio
async def test_scan_survives_transient_unavailable(db_session, monkeypatch) -> None:
    from app.services.enrichment import service
    from app.services.enrichment.client import TmdbUnavailable

    class _AliveWorker:
        def done(self) -> bool:
            return False

    async def fake_count(_db, *, min_sources: int) -> int:
        return 2

    async def fake_candidates(_db, *, after_id: int, limit: int, min_sources: int):
        return (
            []
            if after_id >= 2
            else [(1, "甲", 2020, "甲片"), (2, "乙", 2021, "乙片")]
        )

    async def fake_enrich(video_id: int, _norm, _year, _title, _client) -> str:
        if video_id == 1:
            raise TmdbUnavailable("/search/multi: ReadTimeout")
        return "matched"

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(service, "count_candidates", fake_count)
    monkeypatch.setattr(service, "scan_candidates", fake_candidates)
    monkeypatch.setattr(service, "enrich_video", fake_enrich)
    monkeypatch.setattr(service.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(service, "_client", object())
    monkeypatch.setattr(service, "_worker", _AliveWorker())

    try:
        await service.start_scan(min_sources=1, limit=0)
        task = service._scan_task
        assert task is not None
        await task

        # 单条超时只记 failed，不应打断整轮扫描
        assert service._scan_state["state"] == "done"
        assert service._scan_state["matched"] == 1
        assert service._scan_state["failed"] == 1
        assert service._scan_state["cursor"] == 2
    finally:
        service._client = None
        service._worker = None
        service._scan_task = None
        service._scan_state.update(
            {
                "state": "idle", "cursor": 0, "processed": 0, "matched": 0,
                "missed": 0, "skipped": 0, "cached": 0, "failed": 0,
                "total": 0, "error": None,
            }
        )


@pytest.mark.asyncio
async def test_enrich_by_id_cached_and_skipped(db_session) -> None:
    from app.models import AggregatedSource, AggregatedVideoV3, Site

    db_session.add(
        Site(id=1, name="enrich-site", base_url="https://enrich.test", enabled=True)
    )
    cached = AggregatedVideoV3(title="已匹配片", year=2020, norm_title="已匹配片", source_count=2)
    skipped = AggregatedVideoV3(title="足球录像", year=2024, norm_title="足球录像", source_count=1)
    db_session.add_all([cached, skipped])
    await db_session.flush()
    db_session.add_all(
        [
            AggregatedSource(
                aggregated_video_id=cached.id, site_id=1, original_id="a", type_name="剧情片"
            ),
            AggregatedSource(
                aggregated_video_id=skipped.id, site_id=1, original_id="b", type_name="足球"
            ),
            VideoCache(
                site_id=1, original_id="a", title="已匹配片", type_name="剧情片", has_detail=True
            ),
            VideoCache(
                site_id=1, original_id="b", title="足球录像", type_name="足球", has_detail=True
            ),
        ]
    )
    db_session.add(
        VideoExternalId(
            video_id=cached.id, provider="tmdb", work_key="已匹配片\x1f2020",
            external_id="1", media_type="movie", confidence=1.0, matched_at=_utcnow(),
        )
    )
    await db_session.commit()

    assert await enrich_video(cached.id, "已匹配片", 2020, "已匹配片", None) == "cached"
    assert await enrich_video(skipped.id, "足球录像", 2024, "足球录像", None) == "skipped"

    miss = await db_session.scalar(
        select(VideoEnrichmentMiss).where(VideoEnrichmentMiss.video_id == skipped.id)
    )
    assert miss is not None
    assert miss.reason == "skipped"


@pytest.mark.asyncio
async def test_client_search_sends_key_and_parses() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"results": [{"id": 9, "title": "星际穿越"}]})

    client = TmdbClient(
        "test-key", "https://tmdb.test/3", rps=1000,
        transport=httpx.MockTransport(handler),
    )
    await client.start()
    try:
        results = await client.search("movie", "星际穿越")
    finally:
        await client.close()

    assert results == [{"id": 9, "title": "星际穿越"}]
    assert seen[0].url.path == "/3/search/movie"
    assert seen[0].url.params["api_key"] == "test-key"
    assert seen[0].url.params["query"] == "星际穿越"


@pytest.mark.asyncio
async def test_client_auth_failure_disables_further_requests() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"status_code": 7})

    client = TmdbClient(
        "bad-key", "https://tmdb.test/3", rps=1000,
        transport=httpx.MockTransport(handler),
    )
    await client.start()
    try:
        with pytest.raises(TmdbAuthError):
            await client.search("movie", "x")
        with pytest.raises(TmdbAuthError):
            await client.search("movie", "y")
    finally:
        await client.close()

    assert calls == 1
    assert client.disabled is True


@pytest.mark.asyncio
async def test_client_search_multi_filters_non_media() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/3/search/multi"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"id": 1, "media_type": "person", "name": "某人"},
                    {"id": 2, "media_type": "movie", "title": "某片"},
                    {"id": 3, "media_type": "tv", "name": "某剧"},
                ]
            },
        )

    client = TmdbClient(
        "test-key", "https://tmdb.test/3", rps=1000,
        transport=httpx.MockTransport(handler),
    )
    await client.start()
    try:
        rows = await client.search_multi("某")
    finally:
        await client.close()

    assert [row["id"] for row in rows] == [2, 3]


@pytest.mark.asyncio
async def test_client_retries_once_on_429() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"results": []})

    client = TmdbClient(
        "test-key", "https://tmdb.test/3", rps=1000,
        transport=httpx.MockTransport(handler),
    )
    await client.start()
    try:
        assert await client.search("movie", "x") == []
    finally:
        await client.close()

    assert calls == 2
