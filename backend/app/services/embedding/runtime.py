"""本地 embedding 索引的后台同步、状态和内存向量缓存。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import and_, delete, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.constants import (
    EMBEDDING_DB_FLUSH_ROWS,
    EMBEDDING_DOCUMENT_VERSION,
    EMBEDDING_ERROR_RETRY_SECONDS,
    EMBEDDING_INTRO_MAX_CHARS,
    EMBEDDING_MAX_RESULTS,
    EMBEDDING_START_DELAY_SECONDS,
)
from app.db import async_session_factory
from app.models import AggregatedSource, VideoCache, VideoEmbedding, _utcnow
from app.services.embedding.documents import build_search_document, clean_search_intro
from app.services.embedding.model import (
    check_availability,
    get_embedder,
    read_model_dim,
)
from app.services.playback import playback_guard

logger = logging.getLogger(__name__)

_WORK_KEY_SEP = "\x1f"
_LOCAL_INTRO_CHUNK = 2000

# video_meta_external 查询列顺序
_M_WORK_KEY = 0
_M_EXTERNAL_ID = 1
_M_MEDIA_TYPE = 2
_M_TITLE = 3
_M_ORIGINAL_TITLE = 4
_M_YEAR = 5
_M_INTRO = 6
_M_GENRES = 7
_M_KEYWORDS = 8
_M_CAST = 9
_M_DIRECTORS = 10


@dataclass(frozen=True, slots=True)
class DesiredEmbedding:
    external_id: str
    media_type: str
    work_key: str
    doc: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class SemanticHit:
    external_id: str
    media_type: str
    work_key: str
    score: float


@dataclass(slots=True)
class VectorSnapshot:
    matrix: Any
    keys: list[tuple[str, str, str]]

    @property
    def size(self) -> int:
        return len(self.keys)


_state: dict[str, Any] = {
    "phase": "idle",
    "ready": False,
    "running": False,
    "total_works": 0,
    "pending": 0,
    "processed": 0,
    "embedded": 0,
    "unchanged": 0,
    "deleted": 0,
    "skipped_groups": 0,
    "tmdb_intro_works": 0,
    "source_intro_works": 0,
    "no_intro_works": 0,
    "error": None,
    "started_at": None,
    "finished_at": None,
    "last_success_at": None,
    "sync_count": 0,
}

_worker_task: asyncio.Task | None = None
_stop_event: asyncio.Event | None = None

_vector_cache: VectorSnapshot | None = None
_vector_cache_version = 0
_vector_cache_lock: asyncio.Lock | None = None
_vector_cache_loop: asyncio.AbstractEventLoop | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _chunks(values: Sequence, size: int) -> Iterable[Sequence]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def embedding_search_ready() -> bool:
    return bool(settings.embedding_enabled and _state.get("ready"))


def get_runtime_state() -> dict[str, Any]:
    return dict(_state)


def reset_embedding_runtime_state() -> None:
    """测试和诊断用：清空内存状态与向量缓存。"""
    _state.update(
        {
            "phase": "idle",
            "ready": False,
            "running": False,
            "total_works": 0,
            "pending": 0,
            "processed": 0,
            "embedded": 0,
            "unchanged": 0,
            "deleted": 0,
            "skipped_groups": 0,
            "tmdb_intro_works": 0,
            "source_intro_works": 0,
            "no_intro_works": 0,
            "error": None,
            "started_at": None,
            "finished_at": None,
            "last_success_at": None,
            "sync_count": 0,
        }
    )
    invalidate_vector_cache()


def invalidate_vector_cache() -> None:
    global _vector_cache, _vector_cache_version
    _vector_cache = None
    _vector_cache_version += 1


def _cached_loop_lock() -> asyncio.Lock:
    global _vector_cache_lock, _vector_cache_loop
    loop = asyncio.get_running_loop()
    if _vector_cache_lock is None or _vector_cache_loop is not loop:
        _vector_cache_lock = asyncio.Lock()
        _vector_cache_loop = loop
    return _vector_cache_lock


def get_embedding_status_snapshot() -> dict[str, Any]:
    """不需要数据库的配置/组件/运行状态；status API 可再补 indexed 数量。"""
    availability = check_availability()
    return {
        "enabled": bool(settings.embedding_enabled),
        "available": availability.available,
        "dependencies_ok": availability.dependencies_ok,
        "missing_dependencies": list(availability.missing_dependencies),
        "model_files_ok": availability.model_files_ok,
        "missing_model_files": list(availability.missing_model_files),
        "model": settings.embedding_model,
        "model_dir": str(availability.model_dir),
        "threads": settings.embedding_threads,
        "batch_size": settings.embedding_batch_size,
        "sync_interval_seconds": settings.embedding_sync_interval_seconds,
        "vector_cache_loaded": _vector_cache is not None,
        "vector_cache_size": _vector_cache.size if _vector_cache is not None else 0,
        "state": dict(_state),
    }


# ------------------------------------------------------------------
# 文档与选版本
# ------------------------------------------------------------------


def _desired_work(meta: Sequence, agg: Sequence, intro: str) -> DesiredEmbedding | None:
    title = (meta[_M_TITLE] or agg[3] or "").strip()
    if not title:
        return None
    year = agg[2] if agg[2] is not None else meta[_M_YEAR]
    doc = build_search_document(
        title=title,
        original_title=meta[_M_ORIGINAL_TITLE],
        year=year,
        media_type=meta[_M_MEDIA_TYPE],
        genres=meta[_M_GENRES],
        keywords=meta[_M_KEYWORDS],
        intro=intro,
        director_names=meta[_M_DIRECTORS],
        cast_names=meta[_M_CAST],
    )
    digest = hashlib.sha256(
        f"{EMBEDDING_DOCUMENT_VERSION}\0{doc}".encode("utf-8")
    ).hexdigest()
    return DesiredEmbedding(
        external_id=str(meta[_M_EXTERNAL_ID]),
        media_type=str(meta[_M_MEDIA_TYPE]),
        work_key=str(meta[_M_WORK_KEY]),
        doc=doc,
        content_hash=digest,
    )


def _plan_groups(meta_rows: Sequence, agg_rows: Sequence):
    """把同一个 TMDB 作品的多个聚合版本收敛成一个检索文档。

    有 TMDB 简介的作品直接选最长简介的版本；缺 TMDB 简介的组交给第二阶段
    用来源站简介兜底。返回 (desired, fallback_groups, fallback_ids, stats)。
    """
    meta_rows = [tuple(row) for row in meta_rows]
    agg_rows = [tuple(row) for row in agg_rows]
    agg_by_key: dict[str, tuple] = {}
    for agg in agg_rows:
        work_key = f"{agg[1]}{_WORK_KEY_SEP}{agg[2] if agg[2] is not None else ''}"
        agg_by_key[work_key] = agg

    all_group_keys = {(str(row[_M_EXTERNAL_ID]), row[_M_MEDIA_TYPE]) for row in meta_rows}
    groups: dict[tuple[str, str], list[tuple[tuple, tuple]]] = {}
    for meta in meta_rows:
        agg = agg_by_key.get(meta[_M_WORK_KEY])
        if agg is None:
            continue
        key = (str(meta[_M_EXTERNAL_ID]), meta[_M_MEDIA_TYPE])
        groups.setdefault(key, []).append((meta, agg))

    desired: list[DesiredEmbedding] = []
    fallback_groups: list[
        tuple[tuple[str, str], list[tuple[tuple, tuple]]]
    ] = []
    fallback_ids: list[int] = []
    tmdb_intro = 0
    for key, candidates in groups.items():
        tmdb_candidates = [
            (meta, agg)
            for meta, agg in candidates
            if (meta[_M_INTRO] or "").strip()
        ]
        if tmdb_candidates:
            meta, agg = max(
                tmdb_candidates,
                key=lambda item: (
                    len((item[0][_M_INTRO] or "").strip()),
                    item[1][4] or 0,
                ),
            )
            work = _desired_work(
                meta,
                agg,
                (meta[_M_INTRO] or "").strip()[:EMBEDDING_INTRO_MAX_CHARS],
            )
            if work is not None:
                desired.append(work)
                tmdb_intro += 1
        else:
            fallback_groups.append((key, candidates))
            fallback_ids.extend(agg[0] for _, agg in candidates)

    stats = {
        "total_meta_groups": len(all_group_keys),
        "skipped_groups": len(all_group_keys) - len(groups),
        "tmdb_intro": tmdb_intro,
        "fallback_groups": len(fallback_groups),
    }
    return desired, fallback_groups, fallback_ids, stats


def _finalize_fallback(
    desired: list[DesiredEmbedding],
    fallback_groups: Sequence[tuple[tuple[str, str], list[tuple[tuple, tuple]]]],
    local_rows: Sequence,
):
    local_best: dict[int, str] = {}
    for row in local_rows:
        video_id, raw_intro = row[0], row[1]
        cleaned = clean_search_intro(raw_intro)
        if cleaned and len(cleaned) > len(local_best.get(video_id, "")):
            local_best[video_id] = cleaned

    result = list(desired)
    source_intro = 0
    no_intro = 0
    for _key, candidates in fallback_groups:
        with_local = [
            (meta, agg)
            for meta, agg in candidates
            if local_best.get(agg[0])
        ]
        if with_local:
            meta, agg = max(
                with_local,
                key=lambda item: (
                    len(local_best[item[1][0]]),
                    item[1][4] or 0,
                ),
            )
            intro = local_best[agg[0]]
            source_intro += 1
        else:
            meta, agg = max(
                candidates,
                key=lambda item: (item[1][4] or 0, item[1][0]),
            )
            intro = ""
            no_intro += 1
        work = _desired_work(meta, agg, intro)
        if work is not None:
            result.append(work)
    return result, {"source_intro": source_intro, "no_intro": no_intro}


async def _load_local_intro_rows(db, video_ids: Sequence[int]) -> list[tuple[int, str | None]]:
    rows: list[tuple[int, str | None]] = []
    for chunk in _chunks(list(dict.fromkeys(video_ids)), _LOCAL_INTRO_CHUNK):
        result = await db.execute(
            select(AggregatedSource.aggregated_video_id, VideoCache.intro)
            .join(
                VideoCache,
                and_(
                    VideoCache.site_id == AggregatedSource.site_id,
                    VideoCache.original_id == AggregatedSource.original_id,
                ),
            )
            .where(
                AggregatedSource.aggregated_video_id.in_(chunk),
                VideoCache.intro.isnot(None),
                VideoCache.intro != "",
            )
        )
        rows.extend((int(row[0]), row[1]) for row in result.all())
    return rows


async def _collect_desired_embeddings(db) -> tuple[list[DesiredEmbedding], dict[str, Any]]:
    meta_result = await db.execute(
        text(
            """
            SELECT work_key, external_id, media_type, title_zh, original_title,
                   year, intro, genres, keywords, cast_names, director_names
            FROM video_meta_external
            WHERE provider = 'tmdb'
            """
        )
    )
    agg_result = await db.execute(
        text(
            """
            SELECT id, norm_title, year, title, source_count
            FROM aggregated_videos
            """
        )
    )
    meta_rows = meta_result.all()
    agg_rows = agg_result.all()

    desired, fallback_groups, fallback_ids, stats = await asyncio.to_thread(
        _plan_groups, meta_rows, agg_rows
    )
    if fallback_ids:
        local_rows = await _load_local_intro_rows(db, fallback_ids)
        desired, extra = await asyncio.to_thread(
            _finalize_fallback, desired, fallback_groups, local_rows
        )
        stats.update(extra)
    else:
        stats.update({"source_intro": 0, "no_intro": 0})
    stats["total_works"] = len(desired)
    return desired, stats


# ------------------------------------------------------------------
# 数据库写入与同步
# ------------------------------------------------------------------


async def _load_existing(db) -> dict[tuple[str, str], tuple[str, int]]:
    result = await db.execute(
        select(
            VideoEmbedding.external_id,
            VideoEmbedding.media_type,
            VideoEmbedding.content_hash,
            VideoEmbedding.dim,
        ).where(VideoEmbedding.model == settings.embedding_model)
    )
    return {
        (str(row[0]), row[1]): (row[2], int(row[3]))
        for row in result.all()
    }


async def _upsert_embeddings(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    stmt = pg_insert(VideoEmbedding).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["model", "external_id", "media_type"],
        set_={
            "work_key": stmt.excluded.work_key,
            "dim": stmt.excluded.dim,
            "vector": stmt.excluded.vector,
            "content_hash": stmt.excluded.content_hash,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    async with async_session_factory() as db:
        await db.execute(stmt)
        await db.commit()


async def _delete_embeddings(keys: Sequence[tuple[str, str]]) -> int:
    deleted = 0
    for chunk in _chunks(list(keys), 500):
        async with async_session_factory() as db:
            stmt = delete(VideoEmbedding).where(
                VideoEmbedding.model == settings.embedding_model,
                tuple_(
                    VideoEmbedding.external_id,
                    VideoEmbedding.media_type,
                ).in_(chunk),
            )
            result = await db.execute(stmt)
            await db.commit()
            deleted += int(result.rowcount or 0)
    return deleted


async def _wait_or_stop(seconds: float, stop_event: asyncio.Event) -> bool:
    if seconds <= 0:
        return stop_event.is_set()
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return False
    return True


async def _embed_to_db(
    works: Sequence[DesiredEmbedding], stop_event: asyncio.Event
) -> int:
    embedder = await asyncio.to_thread(get_embedder)
    batch_size = max(1, int(settings.embedding_batch_size))
    pending: list[dict[str, Any]] = []
    embedded = 0
    index = 0
    while index < len(works):
        if stop_event.is_set():
            break
        await playback_guard.wait_until_idle(stop_event)
        if stop_event.is_set():
            break
        batch = works[index : index + batch_size]
        vectors = await asyncio.to_thread(
            embedder.embed_passages, [item.doc for item in batch]
        )
        for item, vector in zip(batch, vectors):
            pending.append(
                {
                    "model": settings.embedding_model,
                    "external_id": item.external_id,
                    "media_type": item.media_type,
                    "work_key": item.work_key,
                    "dim": int(vector.shape[0]),
                    "vector": vector.tobytes(),
                    "content_hash": item.content_hash,
                    "updated_at": _utcnow(),
                }
            )
        index += len(batch)
        _state["processed"] = index
        if len(pending) >= EMBEDDING_DB_FLUSH_ROWS or index >= len(works):
            await _upsert_embeddings(pending)
            embedded += len(pending)
            _state["embedded"] = embedded
            pending.clear()
    return embedded


async def sync_embeddings(stop_event: asyncio.Event | None = None) -> dict[str, Any]:
    """扫描 TMDB 作品并增量写入向量；可被 worker 循环或测试直接调用。"""
    stop_event = stop_event or asyncio.Event()
    _state.update(
        phase="scanning",
        running=True,
        error=None,
        started_at=_now_iso(),
        finished_at=None,
        pending=0,
        processed=0,
        embedded=0,
        unchanged=0,
        deleted=0,
    )
    changed = False
    try:
        async with async_session_factory() as db:
            desired, stats = await _collect_desired_embeddings(db)
            existing = await _load_existing(db)
        dim = read_model_dim()
        desired_keys = {(item.external_id, item.media_type) for item in desired}
        to_embed = [
            item
            for item in desired
            if existing.get((item.external_id, item.media_type))
            != (item.content_hash, dim)
        ]
        stale = [key for key in existing if key not in desired_keys]
        unchanged = len(desired) - len(to_embed)
        _state.update(
            total_works=len(desired),
            pending=len(to_embed),
            unchanged=unchanged,
            skipped_groups=int(stats.get("skipped_groups", 0)),
            tmdb_intro_works=int(stats.get("tmdb_intro", 0)),
            source_intro_works=int(stats.get("source_intro", 0)),
            no_intro_works=int(stats.get("no_intro", 0)),
        )
        if stop_event.is_set():
            _state.update(running=False, phase="idle", finished_at=_now_iso())
            return stats
        if to_embed:
            _state["phase"] = "embedding"
            embedded = await _embed_to_db(to_embed, stop_event)
            changed = changed or embedded > 0
        if stop_event.is_set():
            _state.update(running=False, phase="idle", finished_at=_now_iso())
            if changed:
                invalidate_vector_cache()
            return stats
        _state["phase"] = "finalizing"
        if stale:
            deleted = await _delete_embeddings(stale)
            _state["deleted"] = deleted
            changed = changed or deleted > 0
        if changed:
            invalidate_vector_cache()
        finished = _now_iso()
        _state.update(
            phase="idle",
            running=False,
            ready=True,
            finished_at=finished,
            last_success_at=finished,
            sync_count=int(_state.get("sync_count", 0)) + 1,
        )
        return stats
    except asyncio.CancelledError:
        _state.update(running=False, phase="idle", finished_at=_now_iso())
        invalidate_vector_cache()
        raise
    except Exception as exc:
        _state.update(
            running=False,
            phase="error",
            error=str(exc)[:500],
            finished_at=_now_iso(),
        )
        invalidate_vector_cache()
        raise


async def _worker_loop(stop_event: asyncio.Event) -> None:
    if await _wait_or_stop(EMBEDDING_START_DELAY_SECONDS, stop_event):
        return
    while not stop_event.is_set():
        try:
            await sync_embeddings(stop_event)
            delay = max(1.0, float(settings.embedding_sync_interval_seconds))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("embedding 索引同步失败")
            delay = EMBEDDING_ERROR_RETRY_SECONDS
        if stop_event.is_set():
            break
        _state["phase"] = "sleeping"
        if await _wait_or_stop(delay, stop_event):
            break


async def start_embedding_worker() -> None:
    global _worker_task, _stop_event
    if not settings.embedding_enabled:
        logger.info("embedding 未启用（EMBEDDING_ENABLED=false）")
        return
    if _worker_task is not None and not _worker_task.done():
        return
    availability = check_availability()
    if not availability.available:
        message = "embedding 已启用但组件不完整："
        if availability.missing_dependencies:
            message += f"缺少依赖 {list(availability.missing_dependencies)}；"
        if availability.missing_model_files:
            message += f"缺少模型文件 {list(availability.missing_model_files)}；"
        logger.warning(message.rstrip("；"))
        _state.update(phase="unavailable", error=message.rstrip("；"))
        return
    _stop_event = asyncio.Event()
    _worker_task = asyncio.create_task(
        _worker_loop(_stop_event), name="embedding-sync"
    )
    logger.info(
        "embedding 后台同步已启动 model=%s threads=%s",
        settings.embedding_model,
        settings.embedding_threads,
    )


async def stop_embedding_worker() -> None:
    global _worker_task, _stop_event
    task = _worker_task
    stop_event = _stop_event
    _worker_task = None
    _stop_event = None
    if stop_event is not None:
        stop_event.set()
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


# ------------------------------------------------------------------
# 查询向量缓存
# ------------------------------------------------------------------


def _decode_snapshot(rows: Sequence, expected_dim: int) -> VectorSnapshot | None:
    import numpy as np

    keys: list[tuple[str, str, str]] = []
    valid_rows: list[tuple[tuple[str, str, str], bytes]] = []
    for row in rows:
        external_id, media_type, work_key, vector_bytes = row[0], row[1], row[2], row[3]
        if vector_bytes is None:
            continue
        vector = np.frombuffer(vector_bytes, dtype=np.float32)
        if vector.size != expected_dim:
            continue
        keys.append((str(external_id), media_type, str(work_key)))
        valid_rows.append((keys[-1], vector_bytes))
    if not valid_rows:
        return VectorSnapshot(
            matrix=np.empty((0, expected_dim), dtype=np.float32),
            keys=[],
        )
    matrix = np.empty((len(valid_rows), expected_dim), dtype=np.float32)
    for index, (_, vector_bytes) in enumerate(valid_rows):
        matrix[index] = np.frombuffer(vector_bytes, dtype=np.float32)
    return VectorSnapshot(matrix=matrix, keys=keys)


async def _get_vector_snapshot() -> VectorSnapshot | None:
    global _vector_cache
    cached = _vector_cache
    if cached is not None:
        return cached
    lock = _cached_loop_lock()
    async with lock:
        cached = _vector_cache
        if cached is not None:
            return cached
        for _ in range(2):
            version = _vector_cache_version
            try:
                dim = read_model_dim()
            except Exception:
                return None
            async with async_session_factory() as db:
                result = await db.execute(
                    select(
                        VideoEmbedding.external_id,
                        VideoEmbedding.media_type,
                        VideoEmbedding.work_key,
                        VideoEmbedding.vector,
                    ).where(
                        VideoEmbedding.model == settings.embedding_model,
                        VideoEmbedding.dim == dim,
                    )
                )
                rows = result.all()
            snapshot = await asyncio.to_thread(_decode_snapshot, rows, dim)
            if version == _vector_cache_version:
                _vector_cache = snapshot
                return snapshot
    return None


def _score_top(matrix, query_vector, limit: int) -> list[tuple[int, float]]:
    import numpy as np

    scores = matrix @ query_vector
    k = min(limit, int(scores.shape[0]))
    if k <= 0:
        return []
    if k < scores.shape[0]:
        top = np.argpartition(-scores, k - 1)[:k]
    else:
        top = np.arange(scores.shape[0])
    top = top[np.argsort(-scores[top], kind="stable")]
    return [(int(index), float(scores[index])) for index in top]


async def semantic_hits(query: str, *, limit: int) -> list[SemanticHit]:
    if not embedding_search_ready():
        return []
    snapshot = await _get_vector_snapshot()
    if snapshot is None or snapshot.size == 0:
        return []
    embedder = await asyncio.to_thread(get_embedder)
    query_vector = await asyncio.to_thread(embedder.embed_query, query)
    if int(query_vector.shape[0]) != int(snapshot.matrix.shape[1]):
        invalidate_vector_cache()
        return []
    top = await asyncio.to_thread(
        _score_top, snapshot.matrix, query_vector, min(limit, EMBEDDING_MAX_RESULTS)
    )
    return [
        SemanticHit(
            external_id=snapshot.keys[index][0],
            media_type=snapshot.keys[index][1],
            work_key=snapshot.keys[index][2],
            score=score,
        )
        for index, score in top
    ]


async def run_embedding_sync_for_tests() -> dict[str, Any]:
    """测试入口：同步一次，不启动后台循环。"""
    return await sync_embeddings()
