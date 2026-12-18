"""TMDB 后台静默补全：入队、匹配、落库。

设计约束（与用户确认过）：
- 只写 video_external_ids / video_meta_external，不改聚合/缓存的任何字段；
- 全部静默：失败只记日志，不抛给请求路径；
- 单 worker 串行 + 限速 + 熔断，绝不并发轰炸；
- 命中才落库，低置信度宁可缺。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import String, and_, delete, exists, func, not_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.constants import (
    TMDB_ENRICH_QUEUE_MAX,
    TMDB_INITIAL_SCAN_DONE_KEY,
    TMDB_MATCH_ALIAS_CONFIDENCE,
    TMDB_MATCH_MIN_CONFIDENCE,
    TMDB_MATCH_TTL_DAYS,
    TMDB_MAX_QUERIES_PER_VIDEO,
    TMDB_MISS_MAX_ATTEMPTS,
    TMDB_MISS_RETRY_BASE_SECONDS,
    TMDB_SCAN_BATCH,
    TMDB_SCAN_STATE_KEY,
    TMDB_SKIP_TYPE_KEYWORDS,
)
from app.db import async_session_factory
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    AppConfig,
    VideoCache,
    VideoEnrichmentMiss,
    VideoExternalId,
    VideoMetaExternal,
    _utcnow,
)
from app.services.catalog.aggregator import normalize_title
from app.services.shared.text_clean import clean_html_text

from .client import TmdbAuthError, TmdbClient, TmdbError, TmdbUnavailable
from .matcher import (
    FUZZY_MIN_CONFIDENCE,
    NON_WORK_TITLE_PATTERN,
    Candidate,
    Query,
    acceptance,
    build_queries,
    candidate_year,
    fuzzy_acceptance,
    is_non_work_title,
    matches_alias,
    normalize,
    pick_best,
    score_candidate,
)

logger = logging.getLogger(__name__)

PROVIDER = "tmdb"
_MISS_TTL_SECONDS = TMDB_MISS_RETRY_BASE_SECONDS
_MISS_MAX = 2000

_queue: asyncio.Queue[tuple[str, int | None]] | None = None
_pending: set[tuple[str, int | None]] = set()
_worker: asyncio.Task | None = None
_client: TmdbClient | None = None
_misses: dict[tuple[str, int | None], float] = {}
_session_stats = {"matched": 0, "missed": 0, "skipped": 0, "errors": 0}

_scan_state: dict = {
    "state": "idle",  # idle | running | stopped | done | interrupted | failed
    "cursor": 0,
    "processed": 0,
    "matched": 0,
    "missed": 0,
    "skipped": 0,
    "cached": 0,
    "failed": 0,
    "total": 0,
    "min_sources": 2,
    "limit": 0,
    "started_at": None,
    "updated_at": None,
    "error": None,
}
_scan_task: asyncio.Task | None = None
_scan_watchdog_task: asyncio.Task | None = None
_scan_user_cancelled = False
_scan_cancel = asyncio.Event()


def _config_ready() -> bool:
    return bool(settings.tmdb_api_key) and settings.tmdb_enrich_enabled


def work_key(norm_title: str, year: int | None) -> str:
    """稳定作品键：增量聚合会重建行、id 会变，只有 (标题, 年份) 不变。"""
    return f"{norm_title}\x1f{year if year is not None else ''}"


def queue_key(title: str, year: int | None) -> tuple[str, int | None]:
    return (normalize_title(title) or title.strip(), year)


def maybe_enqueue(title: str | None, year: int | None) -> None:
    """详情路径调用：只入队，永不阻塞、永不抛错。"""
    if not _config_ready() or not title:
        return
    _enqueue_pair(queue_key(title, year))


def enqueue_works(pairs: list[tuple[str, int | None]]) -> int:
    """聚合路径调用：把受影响的 (norm_title, year) 入队；已补全的会被 worker 跳过。"""
    if not _config_ready():
        return 0
    added = 0
    for norm, year in pairs:
        if not norm:
            continue
        if _enqueue_pair((norm, year)):
            added += 1
    return added


def _enqueue_pair(key: tuple[str, int | None]) -> bool:
    queue = _queue
    if queue is None or _worker is None or _worker.done():
        return False
    if not key[0] or key in _pending:
        return False
    if queue.qsize() >= TMDB_ENRICH_QUEUE_MAX:
        return False
    _pending.add(key)
    try:
        queue.put_nowait(key)
    except asyncio.QueueFull:
        _pending.discard(key)
        return False
    return True


async def start_worker() -> asyncio.Task | None:
    global _queue, _worker, _client, _scan_watchdog_task
    if not _config_ready():
        logger.info("tmdb 后台补全未启用（缺少 TMDB_API_KEY 或已关闭）")
        return None
    if _worker is not None and not _worker.done():
        return _worker
    for stat_key in _session_stats:
        _session_stats[stat_key] = 0
    await _restore_scan_state()
    _client = TmdbClient(
        settings.tmdb_api_key,
        settings.tmdb_api_base,
        rps=settings.tmdb_enrich_rps,
    )
    await _client.start()
    _queue = asyncio.Queue(maxsize=TMDB_ENRICH_QUEUE_MAX)
    _worker = asyncio.create_task(_worker_loop(), name="tmdb-enrich")
    if settings.tmdb_auto_initial_scan:
        asyncio.create_task(_auto_start_initial_scan(), name="tmdb-auto-scan")
        _scan_watchdog_task = asyncio.create_task(
            _scan_watchdog_loop(), name="tmdb-scan-watchdog"
        )
    logger.info("tmdb 后台补全 worker 已启动 base=%s", settings.tmdb_api_base)
    return _worker


async def _auto_start_initial_scan() -> None:
    """首次启动（或中断后重启）自动跑一遍已聚合视频。"""
    try:
        await asyncio.sleep(5)  # 让启动任务先完成
        if _scan_task is not None and not _scan_task.done():
            return
        async with async_session_factory() as db:
            done = await db.get(AppConfig, TMDB_INITIAL_SCAN_DONE_KEY)
        if done is not None:
            return
        resume = _scan_state["state"] in ("interrupted", "stopped", "failed")
        after_id = _scan_state["cursor"] if resume else 0
        await start_scan(min_sources=1, limit=0, after_id=after_id)
        logger.info("tmdb 初始化扫描已自动启动 after_id=%s", after_id)
    except RuntimeError as exc:
        logger.info("tmdb 初始化扫描未启动：%s", exc)
    except Exception:
        logger.exception("tmdb 初始化扫描启动失败")


async def _scan_watchdog_loop() -> None:
    """扫描看门狗：失败/中断后每 10 分钟尝试从游标续跑。"""
    while True:
        await asyncio.sleep(600)
        try:
            if _scan_user_cancelled:
                continue
            if _client is None or _client.disabled or _client.circuit_open:
                continue
            if _worker is None or _worker.done():
                continue
            if _scan_task is not None and not _scan_task.done():
                continue
            async with async_session_factory() as db:
                done = await db.get(AppConfig, TMDB_INITIAL_SCAN_DONE_KEY)
            if done is not None:
                continue
            after_id = (
                _scan_state["cursor"]
                if _scan_state["state"] in ("interrupted", "stopped", "failed")
                else 0
            )
            await start_scan(min_sources=1, limit=0, after_id=after_id)
            logger.info("扫描看门狗已续跑 after_id=%s", after_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("扫描看门狗异常")


async def stop_worker() -> None:
    global _queue, _worker, _client, _scan_task, _scan_watchdog_task
    watchdog = _scan_watchdog_task
    _scan_watchdog_task = None
    if watchdog is not None:
        watchdog.cancel()
        try:
            await watchdog
        except asyncio.CancelledError:
            pass

    scan = _scan_task
    if scan is not None and not scan.done():
        _scan_cancel.set()
        scan.cancel()
        try:
            await scan
        except asyncio.CancelledError:
            pass
    _scan_task = None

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
        norm, year = await queue.get()
        try:
            await _enrich_work(norm, year)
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
            logger.exception("tmdb 补全异常 title=%s", norm)
        finally:
            _pending.discard((norm, year))
            queue.task_done()


def scan_snapshot() -> dict:
    return dict(_scan_state)


async def start_scan(
    *, min_sources: int = 2, limit: int = 0, after_id: int | None = None
) -> dict:
    """启动库内扫描（进程内后台任务）；已在跑时抛 RuntimeError。"""
    global _scan_task, _scan_cancel, _scan_user_cancelled
    if not _config_ready():
        raise RuntimeError("补全未启用（缺少 TMDB_API_KEY）")
    if _client is None or _worker is None or _worker.done():
        raise RuntimeError("补全 worker 未运行")
    if _scan_task is not None and not _scan_task.done():
        raise RuntimeError("扫描已在运行")

    start_id = _scan_state["cursor"] if after_id is None else max(after_id, 0)
    now = _utcnow().isoformat(timespec="seconds")
    _scan_user_cancelled = False
    _scan_cancel = asyncio.Event()
    _scan_state.update(
        {
            "state": "running",
            "cursor": start_id,
            "processed": 0,
            "matched": 0,
            "missed": 0,
            "skipped": 0,
            "cached": 0,
            "failed": 0,
            "total": 0,
            "min_sources": max(min_sources, 1),
            "limit": max(limit, 0),
            "started_at": now,
            "updated_at": now,
            "error": None,
        }
    )
    await _save_scan_state()
    _scan_task = asyncio.create_task(
        _scan_loop(max(min_sources, 1), max(limit, 0), start_id),
        name="tmdb-scan",
    )
    logger.info(
        "tmdb 库内扫描已启动 after_id=%s min_sources=%s limit=%s",
        start_id,
        min_sources,
        limit,
    )
    return scan_snapshot()


def cancel_scan() -> dict:
    global _scan_user_cancelled
    if _scan_task is not None and not _scan_task.done():
        _scan_user_cancelled = True
        _scan_cancel.set()
        if _scan_state["state"] == "running":
            _scan_state["state"] = "stopping"
    return scan_snapshot()


async def _scan_item(client: TmdbClient, row) -> str:
    """单条扫描补全：网络抖动重试一次，仍失败则本轮记 failed。"""
    video_id, norm, year, title = row
    for attempt in range(2):
        try:
            return await enrich_video(video_id, norm, year, title, client)
        except TmdbAuthError:
            raise
        except TmdbUnavailable:
            if attempt == 1:
                raise
            await asyncio.sleep(3.0)
    return "failed"


async def _scan_loop(min_sources: int, limit: int, after_id: int) -> None:
    global _scan_task
    client = _client
    state = _scan_state
    cancel = _scan_cancel
    processed = 0
    cursor = after_id
    consecutive_failures = 0
    concurrency = max(1, min(10, settings.tmdb_scan_concurrency))
    try:
        if client is None:
            state.update(state="failed", error="补全 worker 未运行")
            return

        async with async_session_factory() as db:
            state["total"] = await count_candidates(db, min_sources=min_sources)
        await _save_scan_state()

        while not cancel.is_set():
            async with async_session_factory() as db:
                rows = await scan_candidates(
                    db,
                    after_id=cursor,
                    limit=TMDB_SCAN_BATCH,
                    min_sources=min_sources,
                )
            if not rows:
                state["state"] = "done"
                break

            for start in range(0, len(rows), concurrency):
                if cancel.is_set():
                    state["state"] = "stopped"
                    break
                chunk = rows[start : start + concurrency]
                results = await asyncio.gather(
                    *(_scan_item(client, row) for row in chunk),
                    return_exceptions=True,
                )

                for (video_id, _norm, _year, _title), result in zip(chunk, results):
                    if isinstance(result, TmdbAuthError):
                        state.update(state="failed", error="tmdb_auth")
                        return
                    if isinstance(result, TmdbUnavailable):
                        status = "failed"
                        consecutive_failures += 1
                    elif isinstance(result, Exception):
                        logger.error(
                            "扫描补全失败 video_id=%s err=%s", video_id, result
                        )
                        status = "failed"
                        consecutive_failures += 1
                    else:
                        status = result
                        consecutive_failures = 0

                    key = (
                        status
                        if status in ("matched", "missed", "skipped", "cached", "failed")
                        else "failed"
                    )
                    state[key] += 1
                    processed += 1
                    cursor = video_id
                    state["processed"] = processed
                    state["cursor"] = cursor
                    state["updated_at"] = _utcnow().isoformat(timespec="seconds")

                    if limit and processed >= limit:
                        state["state"] = "done"
                        break

                if consecutive_failures >= 20:
                    state.update(state="stopped", error="tmdb_unavailable")
                    logger.warning("tmdb 连续失败 20 次，扫描暂停，等待看门狗重试")
                    return
                if state["state"] == "done":
                    break
                if processed % 20 < len(chunk):
                    await _save_scan_state()

            await _save_scan_state()
            if state["state"] in ("done", "stopped"):
                break
    except asyncio.CancelledError:
        state["state"] = "stopped"
        raise
    except Exception as exc:
        state.update(state="failed", error=type(exc).__name__)
        logger.exception("tmdb 扫描失败")
    finally:
        state["updated_at"] = _utcnow().isoformat(timespec="seconds")
        await _save_scan_state()
        if state["state"] == "done" and not state.get("limit"):
            await _mark_initial_scan_done()
        logger.info(
            "tmdb 扫描结束 state=%s processed=%s matched=%s missed=%s skipped=%s",
            state["state"], state["processed"], state["matched"],
            state["missed"], state["skipped"],
        )
        _scan_task = None


async def _save_scan_state() -> None:
    try:
        payload = json.dumps(_scan_state, ensure_ascii=False)
        async with async_session_factory() as db:
            row = await db.get(AppConfig, TMDB_SCAN_STATE_KEY)
            if row is None:
                db.add(AppConfig(key=TMDB_SCAN_STATE_KEY, value=payload))
            else:
                row.value = payload
            await db.commit()
    except Exception:
        logger.warning("保存扫描状态失败", exc_info=True)


async def _mark_initial_scan_done() -> None:
    try:
        async with async_session_factory() as db:
            row = await db.get(AppConfig, TMDB_INITIAL_SCAN_DONE_KEY)
            now = _utcnow().isoformat(timespec="seconds")
            if row is None:
                db.add(AppConfig(key=TMDB_INITIAL_SCAN_DONE_KEY, value=now))
            else:
                row.value = now
            await db.commit()
    except Exception:
        logger.warning("写入初始化扫描完成标记失败", exc_info=True)


async def _restore_scan_state() -> None:
    try:
        async with async_session_factory() as db:
            row = await db.get(AppConfig, TMDB_SCAN_STATE_KEY)
        if row is None or not row.value:
            return
        data = json.loads(row.value)
        if not isinstance(data, dict):
            return
        for key in _scan_state:
            if key in data:
                _scan_state[key] = data[key]
        if _scan_state["state"] in ("running", "stopping"):
            _scan_state["state"] = "interrupted"
            _scan_state["error"] = "restarted"
        logger.info(
            "已恢复扫描状态 state=%s cursor=%s",
            _scan_state["state"],
            _scan_state["cursor"],
        )
    except Exception:
        logger.warning("恢复扫描状态失败", exc_info=True)


async def _enrich_work(norm: str, year: int | None) -> None:
    client = _client
    if client is None:
        return
    key = (norm, year)
    missed_at = _misses.get(key)
    if missed_at is not None and time.monotonic() - missed_at < _MISS_TTL_SECONDS:
        return

    # 解析聚合行用一段独立连接，网络请求期间不占用连接池
    async with async_session_factory() as db:
        row = (await db.execute(_video_by_work(norm, year))).first()
    if row is None:
        _remember_miss(key)
        return

    status = await _enrich_resolved(client, row.id, norm, row.year, row.title)
    if status == "matched":
        _session_stats["matched"] += 1
        _misses.pop(key, None)
    elif status == "missed":
        _session_stats["missed"] += 1
        _remember_miss(key)
    elif status == "skipped":
        _session_stats["skipped"] += 1
        _remember_miss(key)


def _video_by_work(norm: str, year: int | None):
    stmt = select(
        AggregatedVideoV3.id, AggregatedVideoV3.title, AggregatedVideoV3.year
    ).where(AggregatedVideoV3.norm_title == norm)
    if year is None:
        stmt = stmt.where(AggregatedVideoV3.year.is_(None))
    else:
        stmt = stmt.where(AggregatedVideoV3.year == year)
    return stmt.limit(1)


async def enrich_video(
    video_id: int,
    norm: str,
    year: int | None,
    title: str,
    client: TmdbClient,
    *,
    respect_policy: bool = True,
) -> str:
    """扫描脚本/扫描任务用：按已知聚合行补全，返回状态字符串。"""
    return await _enrich_resolved(
        client, video_id, norm, year, title, respect_policy=respect_policy
    )


async def _enrich_resolved(
    client: TmdbClient,
    video_id: int,
    norm: str,
    year: int | None,
    title: str,
    *,
    respect_policy: bool = True,
) -> str:
    key = work_key(norm, year)
    async with async_session_factory() as db:
        if is_non_work_title(title):
            await _record_miss(db, video_id, key, title, year, "skipped")
            await db.commit()
            return "skipped"
        existing = await db.scalar(
            select(VideoExternalId).where(
                VideoExternalId.provider == PROVIDER,
                VideoExternalId.work_key == key,
            )
        )
        if existing is not None and existing.matched_at > _utcnow() - timedelta(
            days=TMDB_MATCH_TTL_DAYS
        ):
            return "cached"
        if respect_policy:
            miss = await db.scalar(
                select(VideoEnrichmentMiss).where(
                    VideoEnrichmentMiss.provider == PROVIDER,
                    VideoEnrichmentMiss.work_key == key,
                )
            )
            if miss is not None and not _miss_retry_allowed(miss):
                return "skipped" if miss.reason == "skipped" else "missed"

        sources = await _load_sources(db, video_id)
        type_names = [type_name for _, type_name in sources if type_name]
        if _should_skip(type_names):
            await _record_miss(db, video_id, key, title, year, "skipped")
            await db.commit()
            logger.info("tmdb 跳过非影视内容 work=%s types=%s", key[:40], type_names[:3])
            return "skipped"

    query_titles = [name for name, _ in sources if name] or [title]
    queries = build_queries(query_titles, TMDB_MAX_QUERIES_PER_VIDEO)
    if not queries:
        return "invalid"

    match = await _match(client, queries, year)
    if match is None:
        async with async_session_factory() as db:
            await _record_miss(db, video_id, key, title, year, "no_match")
            await db.commit()
        logger.info("tmdb 未命中 work=%s title=%s", key[:40], title)
        return "missed"

    details = await _fetch_details(client, match)
    async with async_session_factory() as db:
        await _persist(db, video_id, key, match, details)
    return "matched"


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


def _scan_work_key():
    """SQL 侧生成与 Python work_key 一致的字符串。"""
    return func.concat(
        AggregatedVideoV3.norm_title,
        "\x1f",
        func.cast(AggregatedVideoV3.year, String),
    )


def _miss_retry_allowed(miss: VideoEnrichmentMiss) -> bool:
    """未命中是否允许再次自动请求 TMDB。

    skipped 是确定性的非影视内容，直接终止；no_match 按指数退避重试，
    达到最大次数后终止。手动 retry_misses 脚本可显式绕过该策略。
    """
    if miss.reason == "skipped":
        return False
    attempts = int(miss.attempts or 0)
    if attempts >= TMDB_MISS_MAX_ATTEMPTS:
        return False
    if miss.last_attempt_at is None:
        return True
    delay = TMDB_MISS_RETRY_BASE_SECONDS * (2 ** max(attempts - 1, 0))
    return _utcnow() >= miss.last_attempt_at + timedelta(seconds=delay)


def _blocked_miss_condition():
    return exists().where(
        VideoEnrichmentMiss.provider == PROVIDER,
        VideoEnrichmentMiss.work_key == _scan_work_key(),
        or_(
            VideoEnrichmentMiss.reason == "skipped",
            VideoEnrichmentMiss.attempts >= TMDB_MISS_MAX_ATTEMPTS,
            VideoEnrichmentMiss.last_attempt_at
            > _utcnow() - timedelta(seconds=TMDB_MISS_RETRY_BASE_SECONDS),
        ),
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
        VideoExternalId.provider == PROVIDER,
        VideoExternalId.work_key == _scan_work_key(),
        VideoExternalId.matched_at
        > _utcnow() - timedelta(days=TMDB_MATCH_TTL_DAYS),
    )
    return [
        AggregatedVideoV3.source_count >= min_sources,
        not_(fresh_match),
        not_(_blocked_miss_condition()),
        enrichable_source,
        not_(AggregatedVideoV3.title.op("~")(NON_WORK_TITLE_PATTERN)),
    ]


async def scan_candidates(
    db, *, after_id: int, limit: int, min_sources: int = 1
) -> list[tuple[int, str, int | None, str]]:
    stmt = (
        select(
            AggregatedVideoV3.id,
            AggregatedVideoV3.norm_title,
            AggregatedVideoV3.year,
            AggregatedVideoV3.title,
        )
        .where(AggregatedVideoV3.id > after_id, *_candidate_conditions(min_sources))
        .order_by(AggregatedVideoV3.id)
        .limit(limit)
    )
    rows = await db.execute(stmt)
    return [(row.id, row.norm_title, row.year, row.title) for row in rows]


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
    fuzzy_candidates: list[tuple[Query, Candidate]] = []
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
        if (
            not (query.season and best.media_type == "tv")
            and best.confidence >= FUZZY_MIN_CONFIDENCE
            and fuzzy_acceptance(best, year, query.text)
        ):
            fuzzy_candidates.append((query, best))
    if fuzzy_candidates:
        query, best = max(fuzzy_candidates, key=lambda item: item[1].confidence)
        return _Match(best, "fuzzy", best.confidence, query.text)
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
    db, video_id: int, key: str, title: str, year: int | None, reason: str
) -> None:
    now = _utcnow()
    await db.execute(
        pg_insert(VideoEnrichmentMiss)
        .values(
            video_id=video_id,
            provider=PROVIDER,
            work_key=key,
            title=title,
            year=year,
            reason=reason,
            attempts=1,
            last_attempt_at=now,
        )
        .on_conflict_do_update(
            index_elements=["provider", "work_key"],
            set_={
                "video_id": video_id,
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


async def _persist(
    db, video_id: int, key: str, match: _Match, details: dict
) -> None:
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
    credits = details.get("credits") or {}
    cast_rows = [
        row for row in (credits.get("cast") or []) if row.get("id")
    ][:12]
    director_rows = [
        row
        for row in (credits.get("crew") or [])
        if row.get("job") == "Director" and row.get("id")
    ][:4]
    cast_ids = [str(row["id"]) for row in cast_rows]
    cast_names = [row.get("name") or "" for row in cast_rows]
    director_ids = [str(row["id"]) for row in director_rows]
    director_names = [row.get("name") or "" for row in director_rows]

    values = {
        "external_id": tmdb_id,
        "media_type": media_type,
        "title_zh": details.get("title") or details.get("name")
        or item.get("title") or item.get("name"),
        "original_title": details.get("original_title") or details.get("original_name")
        or item.get("original_title") or item.get("original_name"),
        "year": candidate_year(details) or candidate_year(item),
        "intro": clean_html_text(
            details.get("overview") or item.get("overview")
        ),
        "genres": genres or None,
        "keywords": keywords or None,
        "collection_id": collection.get("id"),
        "collection_name": collection.get("name"),
        "poster_path": details.get("poster_path"),
        "popularity": details.get("popularity"),
        "cast_ids": cast_ids or None,
        "cast_names": cast_names or None,
        "director_ids": director_ids or None,
        "director_names": director_names or None,
    }
    now = _utcnow()

    await db.execute(
        pg_insert(VideoExternalId)
        .values(
            video_id=video_id,
            provider=PROVIDER,
            work_key=key,
            external_id=tmdb_id,
            media_type=media_type,
            confidence=match.confidence,
            match_method=match.method,
            matched_at=now,
        )
        .on_conflict_do_update(
            index_elements=["provider", "work_key"],
            set_={
                "video_id": video_id,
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
            work_key=key,
            fetched_at=now,
            **values,
        )
        .on_conflict_do_update(
            index_elements=["provider", "work_key"],
            set_={"video_id": video_id, **values, "fetched_at": now},
        )
    )
    await db.execute(
        delete(VideoEnrichmentMiss).where(
            VideoEnrichmentMiss.work_key == key,
            VideoEnrichmentMiss.provider == PROVIDER,
        )
    )
    await db.commit()
    logger.info(
        "tmdb 补全成功 work=%s %s/%s method=%s conf=%.2f query=%s",
        key[:40], media_type, tmdb_id, match.method, match.confidence, match.query,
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
        "scan": dict(_scan_state),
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
    aggregated_total = await db.scalar(
        select(func.count()).select_from(AggregatedVideoV3)
    ) or 0

    return {
        "matched_total": matched_total,
        "matched_24h": matched_24h,
        "aggregated_total": aggregated_total,
        "unmatched_total": max(0, aggregated_total - matched_total - miss_total),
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
