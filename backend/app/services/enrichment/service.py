"""TMDB 后台静默补全：入队、匹配、落库。

设计约束（与用户确认过）：
- 只写 video_external_ids / video_meta_external，不改聚合/缓存的任何字段；
- 全部静默：失败只记日志，不抛给请求路径；
- 单 worker 串行 + 限速 + 熔断，绝不并发轰炸；
- 命中才落库，低置信度宁可缺。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import and_, delete, exists, func, not_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.constants import (
    TMDB_ENRICH_QUEUE_MAX,
    TMDB_MATCH_ALIAS_CONFIDENCE,
    TMDB_MATCH_MIN_CONFIDENCE,
    TMDB_MATCH_TTL_DAYS,
    TMDB_MAX_QUERIES_PER_VIDEO,
    TMDB_SKIP_TYPE_KEYWORDS,
)
from app.db import async_session_factory
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    VideoCache,
    VideoEnrichmentMiss,
    VideoExternalId,
    VideoMetaExternal,
    _utcnow,
)
from app.services.catalog.aggregator import normalize_title

from .client import TmdbAuthError, TmdbClient, TmdbError, TmdbUnavailable
from .matcher import (
    Candidate,
    Query,
    acceptance,
    build_queries,
    candidate_year,
    matches_alias,
    normalize,
    pick_best,
    score_candidate,
)

logger = logging.getLogger(__name__)

PROVIDER = "tmdb"
_MISS_TTL_SECONDS = 24 * 3600
_MISS_MAX = 2000

_queue: asyncio.Queue[tuple[str, int | None]] | None = None
_pending: set[tuple[str, int | None]] = set()
_worker: asyncio.Task | None = None
_client: TmdbClient | None = None
_misses: dict[tuple[str, int | None], float] = {}
_session_stats = {"matched": 0, "missed": 0, "skipped": 0, "errors": 0}


def _config_ready() -> bool:
    return bool(settings.tmdb_api_key) and settings.tmdb_enrich_enabled


def _cache_key(title: str, year: int | None) -> tuple[str, int | None]:
    return (normalize_title(title) or title.strip(), year)


def maybe_enqueue(title: str | None, year: int | None) -> None:
    """请求路径调用：只入队，永不阻塞、永不抛错。"""
    if not _config_ready() or not title:
        return
    queue = _queue
    if queue is None or _worker is None or _worker.done():
        return
    key = _cache_key(title, year)
    if not key[0] or key in _pending:
        return
    if queue.qsize() >= TMDB_ENRICH_QUEUE_MAX:
        return
    _pending.add(key)
    try:
        queue.put_nowait(key)
    except asyncio.QueueFull:
        _pending.discard(key)


async def start_worker() -> asyncio.Task | None:
    global _queue, _worker, _client
    if not _config_ready():
        logger.info("tmdb 后台补全未启用（缺少 TMDB_API_KEY 或已关闭）")
        return None
    if _worker is not None and not _worker.done():
        return _worker
    for stat_key in _session_stats:
        _session_stats[stat_key] = 0
    _client = TmdbClient(
        settings.tmdb_api_key,
        settings.tmdb_api_base,
        rps=settings.tmdb_enrich_rps,
    )
    await _client.start()
    _queue = asyncio.Queue(maxsize=TMDB_ENRICH_QUEUE_MAX)
    _worker = asyncio.create_task(_worker_loop(), name="tmdb-enrich")
    logger.info("tmdb 后台补全 worker 已启动 base=%s", settings.tmdb_api_base)
    return _worker


async def stop_worker() -> None:
    global _queue, _worker, _client
    task, _worker = _worker, None
    _queue = None
    _pending.clear()
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    if _client is not None:
        await _client.close()
        _client = None


async def _worker_loop() -> None:
    queue = _queue
    if queue is None:
        return
    while True:
        title, year = await queue.get()
        try:
            await _enrich(title, year)
        except asyncio.CancelledError:
            raise
        except TmdbAuthError:
            _session_stats["errors"] += 1
            logger.error("tmdb 密钥无效，后台补全停止入队")
            return
        except TmdbUnavailable as exc:
            # 熔断期间不堆栈刷屏；稍后新请求会重新入队
            logger.warning("tmdb 暂不可用：%s", exc)
        except Exception:
            _session_stats["errors"] += 1
            logger.exception("tmdb 补全异常 title=%s", title)
        finally:
            _pending.discard((title, year))
            queue.task_done()


async def _enrich(title: str, year: int | None) -> None:
    client = _client
    if client is None:
        return
    key = _cache_key(title, year)
    missed_at = _misses.get(key)
    if missed_at is not None and time.monotonic() - missed_at < _MISS_TTL_SECONDS:
        return

    # 解析聚合行用一段独立连接，网络请求期间不占用连接池
    async with async_session_factory() as db:
        resolved = await _resolve_video(db, title, year)
    if resolved is None:
        _remember_miss(key)
        return

    video_id, video_year = resolved
    status = await _enrich_resolved(client, video_id, title, year, video_year)
    if status == "matched":
        _session_stats["matched"] += 1
        _misses.pop(key, None)
    elif status == "missed":
        _session_stats["missed"] += 1
        _remember_miss(key)
    elif status == "skipped":
        _session_stats["skipped"] += 1
        _remember_miss(key)


async def enrich_by_id(
    video_id: int, title: str, year: int | None, client: TmdbClient
) -> str:
    """扫描脚本用：按已知聚合行补全，返回 matched/cached/missed/skipped/invalid。"""
    return await _enrich_resolved(client, video_id, title, year, year)


async def _enrich_resolved(
    client: TmdbClient,
    video_id: int,
    title: str,
    year: int | None,
    video_year: int | None,
) -> str:
    async with async_session_factory() as db:
        existing = await db.scalar(
            select(VideoExternalId).where(
                VideoExternalId.video_id == video_id,
                VideoExternalId.provider == PROVIDER,
            )
        )
        if existing is not None and existing.matched_at > _utcnow() - timedelta(
            days=TMDB_MATCH_TTL_DAYS
        ):
            return "cached"

        sources = await _load_sources(db, video_id)
        type_names = [type_name for _, type_name in sources if type_name]
        if _should_skip(type_names):
            await _record_miss(db, video_id, title, year, "skipped")
            await db.commit()
            logger.info("tmdb 跳过非影视内容 video_id=%s types=%s", video_id, type_names[:3])
            return "skipped"

    query_titles = [name for name, _ in sources if name] or [title]
    queries = build_queries(query_titles, TMDB_MAX_QUERIES_PER_VIDEO)
    if not queries:
        return "invalid"

    match = await _match(client, queries, video_year)
    if match is None:
        async with async_session_factory() as db:
            await _record_miss(db, video_id, title, year, "no_match")
            await db.commit()
        logger.info("tmdb 未命中 video_id=%s title=%s", video_id, title)
        return "missed"

    details = await _fetch_details(client, match)
    async with async_session_factory() as db:
        await _persist(db, video_id, match, details)
    return "matched"


async def _resolve_video(
    db, title: str, year: int | None
) -> tuple[int, int | None] | None:
    norm = normalize_title(title)
    if not norm:
        return None
    base = select(AggregatedVideoV3.id, AggregatedVideoV3.year).where(
        AggregatedVideoV3.norm_title == norm
    )
    stmt = base.where(
        AggregatedVideoV3.year.is_(None) if year is None else AggregatedVideoV3.year == year
    )
    row = (await db.execute(stmt.limit(1))).first()
    if row is None:
        # 不跨年份兜底：同名不同年的重拍/续集很容易匹配错，宁可缺
        return None
    return row.id, row.year


async def _load_sources(db, video_id: int) -> list[tuple[str, str | None]]:
    rows = await db.execute(
        select(VideoCache.title, VideoCache.type_name)
        .join(
            AggregatedSource,
            and_(
                AggregatedSource.site_id == VideoCache.site_id,
                AggregatedSource.original_id == VideoCache.original_id,
            ),
        )
        .where(AggregatedSource.aggregated_video_id == video_id)
        .limit(8)
    )
    return [(row.title, row.type_name) for row in rows]


def _should_skip(type_names: list[str]) -> bool:
    if not type_names:
        return False
    return all(
        any(keyword in name for keyword in TMDB_SKIP_TYPE_KEYWORDS)
        for name in type_names
    )


def _candidate_conditions(min_sources: int) -> list:
    """扫描候选的过滤条件：多来源、未匹配、至少一个非噪声分类。"""
    junk_like = or_(
        *[
            AggregatedSource.type_name.like(f"%{keyword}%")
            for keyword in TMDB_SKIP_TYPE_KEYWORDS
        ]
    )
    enrichable_source = exists().where(
        AggregatedSource.aggregated_video_id == AggregatedVideoV3.id,
        or_(AggregatedSource.type_name.is_(None), not_(junk_like)),
    )
    fresh_match = exists().where(
        VideoExternalId.video_id == AggregatedVideoV3.id,
        VideoExternalId.provider == PROVIDER,
        VideoExternalId.matched_at
        > _utcnow() - timedelta(days=TMDB_MATCH_TTL_DAYS),
    )
    return [
        AggregatedVideoV3.source_count >= min_sources,
        not_(fresh_match),
        enrichable_source,
    ]


async def scan_candidates(
    db, *, after_id: int, limit: int, min_sources: int = 1
) -> list[tuple[int, str, int | None]]:
    stmt = (
        select(AggregatedVideoV3.id, AggregatedVideoV3.title, AggregatedVideoV3.year)
        .where(AggregatedVideoV3.id > after_id, *_candidate_conditions(min_sources))
        .order_by(AggregatedVideoV3.id)
        .limit(limit)
    )
    rows = await db.execute(stmt)
    return [(row.id, row.title, row.year) for row in rows]


async def count_candidates(db, *, min_sources: int = 1) -> int:
    stmt = select(func.count()).select_from(AggregatedVideoV3).where(
        *_candidate_conditions(min_sources)
    )
    return await db.scalar(stmt) or 0


@dataclass(frozen=True)
class _Match:
    candidate: Candidate
    method: str
    confidence: float
    query: str


async def _match(
    client: TmdbClient, queries: list[Query], year: int | None
) -> _Match | None:
    for query in queries:
        query_norm = normalize(query.text)
        candidates: list[Candidate] = []
        for rank, item in enumerate(await client.search_multi(query.text)):
            media_type = item.get("media_type")
            if media_type not in ("movie", "tv"):
                continue
            candidates.append(
                score_candidate(item, media_type, rank, query_norm, year)
            )
        best = pick_best(candidates)
        if best is None:
            continue
        accepted, needs_alias = acceptance(best, year, season=query.season)
        if accepted:
            confidence = best.confidence
            if query.season and best.media_type == "tv":
                # 季数条目的年份天然对不上，用别名级别的置信度入库
                confidence = max(confidence, TMDB_MATCH_ALIAS_CONFIDENCE)
            if confidence >= TMDB_MATCH_MIN_CONFIDENCE:
                method = "season" if query.season and best.media_type == "tv" else "title"
                return _Match(best, method, confidence, query.text)
            continue
        if needs_alias:
            tmdb_id = str(best.item.get("id") or "")
            if not tmdb_id:
                continue
            titles = await client.alternative_titles(best.media_type, tmdb_id)
            if matches_alias(titles, query.text):
                return _Match(best, "alias", TMDB_MATCH_ALIAS_CONFIDENCE, query.text)
    return None


def _remember_miss(key: tuple[str, int | None]) -> None:
    now = time.monotonic()
    if len(_misses) >= _MISS_MAX:
        cutoff = now - _MISS_TTL_SECONDS
        for stale in [k for k, seen in _misses.items() if seen < cutoff]:
            _misses.pop(stale, None)
        if len(_misses) >= _MISS_MAX:
            _misses.clear()
    _misses[key] = now


async def _record_miss(
    db, video_id: int, title: str, year: int | None, reason: str
) -> None:
    now = _utcnow()
    await db.execute(
        pg_insert(VideoEnrichmentMiss)
        .values(
            video_id=video_id,
            provider=PROVIDER,
            title=title,
            year=year,
            reason=reason,
            attempts=1,
            last_attempt_at=now,
        )
        .on_conflict_do_update(
            index_elements=["video_id", "provider"],
            set_={
                "title": title,
                "year": year,
                "reason": reason,
                "attempts": VideoEnrichmentMiss.attempts + 1,
                "last_attempt_at": now,
            },
        )
    )


async def _fetch_details(client: TmdbClient, match: _Match) -> dict:
    tmdb_id = str(match.candidate.item.get("id") or "")
    if not tmdb_id:
        return {}
    try:
        return await client.details(match.candidate.media_type, tmdb_id)
    except TmdbError as exc:
        logger.warning("tmdb 详情获取失败 id=%s err=%s", tmdb_id, exc)
        return {}


async def _persist(db, video_id: int, match: _Match, details: dict) -> None:
    item = match.candidate.item
    media_type = match.candidate.media_type
    tmdb_id = str(item.get("id") or "")
    if not tmdb_id:
        return

    keywords_block = details.get("keywords") or {}
    keyword_rows = keywords_block.get("keywords") or keywords_block.get("results") or []
    keywords = [row.get("name") for row in keyword_rows if row.get("name")][:20]
    genres = [row.get("name") for row in (details.get("genres") or []) if row.get("name")]
    collection = details.get("belongs_to_collection") or {}

    values = {
        "external_id": tmdb_id,
        "media_type": media_type,
        "title_zh": details.get("title") or details.get("name")
        or item.get("title") or item.get("name"),
        "original_title": details.get("original_title") or details.get("original_name")
        or item.get("original_title") or item.get("original_name"),
        "year": candidate_year(details) or candidate_year(item),
        "intro": details.get("overview") or item.get("overview"),
        "genres": genres or None,
        "keywords": keywords or None,
        "collection_id": collection.get("id"),
        "collection_name": collection.get("name"),
        "poster_path": details.get("poster_path"),
        "popularity": details.get("popularity"),
    }
    now = _utcnow()

    await db.execute(
        pg_insert(VideoExternalId)
        .values(
            video_id=video_id,
            provider=PROVIDER,
            external_id=tmdb_id,
            media_type=media_type,
            confidence=match.confidence,
            match_method=match.method,
            matched_at=now,
        )
        .on_conflict_do_update(
            index_elements=["video_id", "provider"],
            set_={
                "external_id": tmdb_id,
                "media_type": media_type,
                "confidence": match.confidence,
                "match_method": match.method,
                "matched_at": now,
            },
        )
    )
    await db.execute(
        pg_insert(VideoMetaExternal)
        .values(
            video_id=video_id,
            provider=PROVIDER,
            fetched_at=now,
            **values,
        )
        .on_conflict_do_update(
            index_elements=["video_id", "provider"],
            set_={**values, "fetched_at": now},
        )
    )
    await db.execute(
        delete(VideoEnrichmentMiss).where(
            VideoEnrichmentMiss.video_id == video_id,
            VideoEnrichmentMiss.provider == PROVIDER,
        )
    )
    await db.commit()
    logger.info(
        "tmdb 补全成功 video_id=%s %s/%s method=%s conf=%.2f query=%s",
        video_id, media_type, tmdb_id, match.method, match.confidence, match.query,
    )


def runtime_stats() -> dict:
    """进程内运行状态：队列、熔断、本次运行计数。"""
    client = _client
    return {
        "enabled": _config_ready(),
        "worker_running": _worker is not None and not _worker.done(),
        "queue_size": _queue.qsize() if _queue is not None else 0,
        "pending": len(_pending),
        "miss_cache": len(_misses),
        "circuit_open": bool(client and client.circuit_open),
        "circuit_remaining_seconds": round(client.circuit_remaining, 1) if client else 0.0,
        "auth_failed": bool(client and client.disabled),
        "session": dict(_session_stats),
    }


async def db_stats(db) -> dict:
    """落库统计：命中数、近 24h、置信度、未命中原因分布。"""
    matched_scope = VideoExternalId.provider == PROVIDER
    matched_total = await db.scalar(
        select(func.count()).select_from(VideoExternalId).where(matched_scope)
    ) or 0
    since = _utcnow() - timedelta(hours=24)
    matched_24h = await db.scalar(
        select(func.count())
        .select_from(VideoExternalId)
        .where(matched_scope, VideoExternalId.matched_at >= since)
    ) or 0
    media_rows = await db.execute(
        select(VideoExternalId.media_type, func.count())
        .where(matched_scope)
        .group_by(VideoExternalId.media_type)
    )
    avg_confidence = await db.scalar(
        select(func.avg(VideoExternalId.confidence)).where(matched_scope)
    )
    last_matched_at = await db.scalar(
        select(func.max(VideoExternalId.matched_at)).where(matched_scope)
    )

    miss_scope = VideoEnrichmentMiss.provider == PROVIDER
    miss_total = await db.scalar(
        select(func.count()).select_from(VideoEnrichmentMiss).where(miss_scope)
    ) or 0
    miss_rows = await db.execute(
        select(VideoEnrichmentMiss.reason, func.count())
        .where(miss_scope)
        .group_by(VideoEnrichmentMiss.reason)
    )
    return {
        "matched_total": matched_total,
        "matched_24h": matched_24h,
        "by_media_type": {row[0]: row[1] for row in media_rows.all()},
        "avg_confidence": round(float(avg_confidence), 3)
        if avg_confidence is not None
        else None,
        "last_matched_at": last_matched_at.isoformat(timespec="seconds")
        if last_matched_at
        else None,
        "miss_total": miss_total,
        "miss_by_reason": {row[0]: row[1] for row in miss_rows.all()},
    }
