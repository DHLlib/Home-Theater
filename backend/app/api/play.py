import asyncio
import logging
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from urllib.parse import quote

import aiofiles
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.constants import (
    DEFAULT_USER_AGENT,
    HTTP_TIMEOUT_RESOLVE,
    PLAYBACK_EVENT_RETENTION_DAYS,
    PLAYBACK_QUALITY_COLD_SCORE,
)
from app.db import get_db
from app.errors import external_error, site_not_found, video_not_found
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    PlaybackEvent,
    Site,
    VideoCache,
    _utcnow,
)
from app.schemas import Episode, PlaybackEventBatch
from app.services.playback import playback_enhancement, playback_guard
from app.services.settings import feature_settings
from app.services.downloads.ad_filter import is_ad_filter_enabled
from app.services.catalog.aggregator import normalize_title
from app.services.playback.m3u8_sanitizer import sanitize_m3u8
from app.services.playback.media_analysis import analyze_candidates
from app.services.playback.media_metadata import (
    MediaMetadata,
    describe_media,
    load_media_metadata,
    upsert_media_metadata_many,
)
from app.services.playback.parser import is_hls_suffix, parse_episodes
from app.services.playback.resolver import resolve_share_page
from app.services.sources.source_client import SourceClient, _safe_year
from app.services.shared.text_clean import clean_html_text
from app.services.playback.source_quality import (
    is_recommendable,
    load_source_quality,
    quality_reason,
    quality_score,
)
from app.services.playback.stream_accel import (
    browser_headers,
    cache_playlist_text,
    fetch_text,
    get_cached_playlist_text,
    get_playlist,
    get_segment,
    level_concurrency,
    prefetch_first_segments,
    prefetch_segments,
    prime_stream,
    register_playlist,
    rewrite_playlist,
)
from app.services.settings.stream_settings import get_stream_accel
from app.services.shared.tls import get_ssl_context

router = APIRouter(prefix="/play", tags=["play"])
logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = settings.play_cache_ttl_seconds

# 播放前线路探测：2xx/3xx 算可达；HEAD 受限时用 Range GET 复核
_PROBE_TIMEOUT = 1.5
_PROBE_CONCURRENCY = 1
_PROBE_BUDGET = 4.0
_PROBE_TTL = 180.0
_probe_cache: dict[str, tuple[float, bool]] = {}


async def _probe_url(client, url: str) -> bool:
    """探测单个播放地址是否可达（带 180 秒缓存）。"""
    cached = _probe_cache.get(url)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _PROBE_TTL:
        return cached[1]

    async def range_get_ok() -> bool:
        try:
            response = await client.get(
                url,
                timeout=_PROBE_TIMEOUT,
                headers={"Range": "bytes=0-0"},
                follow_redirects=True,
            )
            return 200 <= response.status_code < 400
        except Exception:
            return False

    try:
        response = await client.head(
            url, timeout=_PROBE_TIMEOUT, follow_redirects=True
        )
        if 200 <= response.status_code < 400:
            ok = True
        elif response.status_code in (400, 401, 403, 405, 501):
            ok = await range_get_ok()
        else:
            ok = False
    except (httpx.TimeoutException, httpx.ConnectError):
        ok = False
    except Exception:
        ok = await range_get_ok()

    _probe_cache[url] = (now, ok)
    return ok


async def _probe_episodes(urls: list[str]) -> dict[str, bool]:
    """并发探测一组播放地址，超出总预算的条目直接放弃（前端按未知处理）。"""
    targets = [u for u in dict.fromkeys(urls) if u.lower().startswith(("http://", "https://"))]
    if not targets:
        return {}

    semaphore = asyncio.Semaphore(_PROBE_CONCURRENCY)
    results: dict[str, bool] = {}

    async with httpx.AsyncClient(
        headers={"User-Agent": DEFAULT_USER_AGENT}, verify=get_ssl_context()
    ) as client:

        async def worker(url: str) -> None:
            async with semaphore:
                results[url] = await _probe_url(client, url)

        tasks = [asyncio.create_task(worker(u)) for u in targets]
        done, pending = await asyncio.wait(tasks, timeout=_PROBE_BUDGET)
        for task in pending:
            task.cancel()
        if pending:
            logger.info("play_probe_budget_exceeded probed=%d pending=%d", len(done), len(pending))

    return results


class PlaySourceQualityOut(BaseModel):
    attempts: int
    success_rate: float
    avg_first_frame_ms: int | None
    stall_count: int
    last_success_at: datetime | None


class PlaySourceMediaOut(BaseModel):
    width: int | None
    height: int | None
    video_bitrate: int | None
    codec: str | None
    evidence: str
    method: str
    checked_at: datetime
    description: str | None


class PlaySourceOut(BaseModel):
    site_id: int
    site_name: str
    original_id: str
    episode_count: int
    suffix: str
    recommended: bool = False
    hd_recommended: bool = False
    stable_recommended: bool = False
    recommendation_reason: str | None = None
    hd_reason: str | None = None
    quality: PlaySourceQualityOut | None = None
    media: PlaySourceMediaOut | None = None


class PlaySourcesResponse(BaseModel):
    sources: list[PlaySourceOut]
    analyzed: int = 0
    remaining: int = 0
    analysis_running: bool = False
    analysis_disabled: bool = False
    next_offset: int = 0
    total: int = 0


def _parse_source_info(play_url_raw: str | None) -> tuple[int, str]:
    """从 play_url_raw 解析集数和主要后缀。

    若各集后缀不一致，取出现最频繁的后缀作为该源的代表后缀。
    """
    if not play_url_raw:
        return 0, "mp4"
    lines = [ln.strip() for ln in play_url_raw.splitlines() if ln.strip()]
    count = len(lines)
    suffixes = [
        parts[2].strip()
        for ln in lines
        if (parts := ln.split("$")) and len(parts) == 3
    ]
    suffix = "mp4"
    if suffixes:
        suffix = Counter(suffixes).most_common(1)[0][0]
    return count, suffix


@router.get("/proxy-m3u8")
async def proxy_m3u8(url: str, site_id: int, db: AsyncSession = Depends(get_db)):
    """代理并清洗 m3u8 playlist，供前端播放器在去广告模式下使用。"""
    site = await db.get(Site, site_id)
    if not site:
        logger.warning("proxy_m3u8_site_not_found site_id=%s", site_id)
        raise site_not_found(site_id)

    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": site.base_url,
    }
    try:
        text = await sanitize_m3u8(url, headers=headers, site_id=site_id)
    except Exception as exc:
        logger.warning("proxy_m3u8_failed site=%s url=%s error=%s", site.name, url, exc)
        raise external_error("m3u8 清洗失败", {"reason": str(exc)})

    return Response(
        content=text,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "max-age=30"},
    )


@router.post("/events", status_code=202)
async def record_playback_events(
    req: PlaybackEventBatch,
    db: AsyncSession = Depends(get_db),
):
    site_ids = {event.site_id for event in req.events}
    result = await db.execute(select(Site.id).where(Site.id.in_(site_ids)))
    existing_ids = set(result.scalars().all())
    missing_ids = site_ids - existing_ids
    if missing_ids:
        raise site_not_found(min(missing_ids))

    values = [
        {
            "event_id": event.event_id,
            "session_id": event.session_id,
            "site_id": event.site_id,
            "original_id": event.original_id,
            "episode_index": event.episode_index,
            "event_type": event.event_type,
            "first_frame_ms": event.first_frame_ms,
            "error": event.error,
        }
        for event in req.events
    ]
    stmt = pg_insert(PlaybackEvent).values(values).on_conflict_do_nothing(
        index_elements=["event_id"]
    )
    result = await db.execute(stmt)
    media_entries = []
    for event in req.events:
        media = event.media
        if event.event_type != "first_frame" or media is None:
            continue
        media_entries.append(
            (
                event.site_id,
                event.original_id,
                event.episode_index,
                media.url,
                MediaMetadata(
                    width=media.width,
                    height=media.height,
                    video_bitrate=media.video_bitrate,
                    codec=media.codec,
                    evidence="actual",
                    method="playing",
                ),
                None,
            )
        )
    await upsert_media_metadata_many(db, media_entries)
    await db.execute(
        delete(PlaybackEvent).where(
            PlaybackEvent.created_at
            < _utcnow() - timedelta(days=PLAYBACK_EVENT_RETENTION_DAYS)
        )
    )
    await db.commit()
    return {"accepted": max(result.rowcount or 0, 0)}


class PlaybackHeartbeatIn(BaseModel):
    session_id: str
    active: bool


@router.post("/heartbeat", status_code=204)
async def playback_heartbeat(req: PlaybackHeartbeatIn):
    if req.active and await feature_settings.is_feature_enabled("playback_guard"):
        playback_guard.heartbeat(req.session_id)
        playback_enhancement.keepalive(req.session_id)
    else:
        playback_guard.stop(req.session_id)
    return Response(status_code=204)


@router.get("/sources", response_model=PlaySourcesResponse)
async def get_sources(
    title: str,
    year: int | None = None,
    db: AsyncSession = Depends(get_db),
):
    """查询指定视频的可用播放源，并按真实播放质量排序。"""
    stmt = (
        select(VideoCache, Site.name.label("site_name"))
        .join(Site, VideoCache.site_id == Site.id)
        .join(
            AggregatedSource,
            (AggregatedSource.site_id == VideoCache.site_id)
            & (AggregatedSource.original_id == VideoCache.original_id),
        )
        .join(
            AggregatedVideoV3,
            AggregatedVideoV3.id == AggregatedSource.aggregated_video_id,
        )
        .where(
            AggregatedVideoV3.norm_title == normalize_title(title),
            Site.enabled.is_(True),
            VideoCache.play_url_raw.isnot(None),
            VideoCache.play_url_raw != "",
        )
        .order_by(Site.sort, Site.id, VideoCache.id)
    )
    if year is not None:
        stmt = stmt.where(AggregatedVideoV3.year == year)
    else:
        stmt = stmt.where(AggregatedVideoV3.year.is_(None))

    rows = (await db.execute(stmt)).all()
    if not rows:
        fallback = (
            select(VideoCache, Site.name.label("site_name"))
            .join(Site, VideoCache.site_id == Site.id)
            .where(
                VideoCache.title == title,
                Site.enabled.is_(True),
                VideoCache.play_url_raw.isnot(None),
                VideoCache.play_url_raw != "",
            )
            .order_by(Site.sort, Site.id, VideoCache.id)
        )
        if year is not None:
            fallback = fallback.where(VideoCache.year == year)
        else:
            fallback = fallback.where(VideoCache.year.is_(None))
        rows = (await db.execute(fallback)).all()

    sources: list[PlaySourceOut] = []
    for video_cache, site_name in rows:
        episode_count, suffix = _parse_source_info(video_cache.play_url_raw)
        sources.append(
            PlaySourceOut(
                site_id=video_cache.site_id,
                site_name=site_name or str(video_cache.site_id),
                original_id=video_cache.original_id,
                episode_count=episode_count,
                suffix=suffix,
            )
        )

    pairs = [(source.site_id, source.original_id) for source in sources]
    quality_map = await load_source_quality(db, pairs)
    media_map = await load_media_metadata(db, pairs)

    def sort_score(source: PlaySourceOut) -> float:
        score = quality_score(
            quality_map.get((source.site_id, source.original_id))
        )
        return score if score is not None else PLAYBACK_QUALITY_COLD_SCORE

    sources.sort(key=sort_score, reverse=True)
    for source in sources:
        stats = quality_map.get((source.site_id, source.original_id))
        if stats is not None:
            source.quality = PlaySourceQualityOut(
                attempts=stats.attempts,
                success_rate=round(stats.success_rate, 4),
                avg_first_frame_ms=(
                    round(stats.avg_first_frame_ms)
                    if stats.avg_first_frame_ms is not None
                    else None
                ),
                stall_count=stats.stall_count,
                last_success_at=stats.last_success_at,
            )
            source.recommendation_reason = quality_reason(stats)
        media = media_map.get((source.site_id, source.original_id))
        if media is not None:
            source.media = PlaySourceMediaOut(
                width=media.width,
                height=media.height,
                video_bitrate=media.video_bitrate,
                codec=media.codec,
                evidence=media.evidence,
                method=media.method,
                checked_at=media.checked_at,
                description=describe_media(media),
            )

    stable_key = None
    if sources and is_recommendable(
        quality_map.get((sources[0].site_id, sources[0].original_id))
    ):
        top = sources[0]
        top.stable_recommended = True
        stable_key = (top.site_id, top.original_id)

    hd_key = None
    if media_map:
        hd_key = max(
            media_map,
            key=lambda key: (
                media_map[key].height or 0,
                media_map[key].width or 0,
                media_map[key].evidence == "actual",
                media_map[key].video_bitrate or 0,
            ),
        )
        for source in sources:
            if (source.site_id, source.original_id) == hd_key:
                source.hd_recommended = True
                source.hd_reason = source.media.description if source.media else None
                break

    def recommendation_rank(source: PlaySourceOut) -> tuple[int, float, int, str]:
        key = (source.site_id, source.original_id)
        group = 2
        if key == hd_key:
            group = 0
        elif key == stable_key:
            group = 1
        source.recommended = source.hd_recommended or source.stable_recommended
        return group, -sort_score(source), source.site_id, source.original_id

    sources.sort(key=recommendation_rank)
    logger.info("play_sources title=%s year=%s count=%d", title, year, len(sources))
    return PlaySourcesResponse(sources=sources)


class AnalyzeSourcesIn(BaseModel):
    title: str
    year: int | None = None
    offset: int = Field(default=0, ge=0)


@router.post("/sources/analyze", response_model=PlaySourcesResponse)
async def analyze_play_sources(
    req: AnalyzeSourcesIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    current = await get_sources(req.title, req.year, db)
    if not await feature_settings.is_feature_enabled("media_analysis"):
        current.analysis_disabled = True
        return current
    candidates = [
        (source.site_id, source.original_id) for source in current.sources
    ]

    async def should_continue() -> bool:
        return not await request.is_disconnected()

    outcome = await analyze_candidates(db, candidates[req.offset :], should_continue)
    response = await get_sources(req.title, req.year, db)
    response.analyzed = outcome.probed
    response.next_offset = req.offset + outcome.processed
    response.total = len(candidates)
    response.remaining = max(len(candidates) - response.next_offset, 0)
    response.analysis_running = outcome.running
    return response


@router.get("/episodes")
async def get_episodes(
    site_id: int,
    original_id: str,
    db: AsyncSession = Depends(get_db),
):
    start = time.monotonic()
    site = await db.get(Site, site_id)
    if not site:
        logger.warning("play_site_not_found site_id=%s", site_id)
        raise site_not_found(site_id)

    logger.info("play_get_episodes site=%s original_id=%s", site.name, original_id)

    # 优先读 VideoCache 缓存（7 天有效期），避免每次播放/下载都实时请求资源站
    expire_threshold = datetime.utcnow() - timedelta(seconds=CACHE_TTL_SECONDS)
    stmt = (
        select(VideoCache)
        .where(
            VideoCache.site_id == site_id,
            VideoCache.original_id == original_id,
            VideoCache.has_detail == True,
            VideoCache.play_url_raw.isnot(None),
            VideoCache.play_url_raw != "",
            VideoCache.cached_at > expire_threshold,
        )
    )
    result = await db.execute(stmt)
    cached = result.scalar_one_or_none()

    play_raw = ""
    if cached is not None:
        logger.info(
            "play_episodes_cache_hit site=%s original_id=%s cached_at=%s",
            site.name,
            original_id,
            cached.cached_at,
        )
        play_raw = cached.play_url_raw
    else:
        logger.info("play_episodes_cache_miss site=%s original_id=%s", site.name, original_id)
        async with SourceClient(
            site_id=site.id,
            base_url=site.base_url,
            name=site.name,
            timeout=HTTP_TIMEOUT_RESOLVE,
        ) as client:
            items = await client.videolist(ids=[original_id], op="play_resolve")
        if not items:
            logger.warning("play_videolist_empty site=%s original_id=%s", site.name, original_id)
            raise video_not_found(f"{site.name} / {original_id}")

        item = items[0]
        play_raw = item.get("play_url_raw", "")
        # 顺手把解析结果写回缓存，方便下次直接命中
        if play_raw:
            upsert_stmt = (
                select(VideoCache)
                .where(
                    VideoCache.site_id == site_id,
                    VideoCache.original_id == original_id,
                )
            )
            upsert_result = await db.execute(upsert_stmt)
            cache_row = upsert_result.scalar_one_or_none()
            if cache_row is None:
                cache_row = VideoCache(
                    site_id=site_id,
                    original_id=original_id,
                    title=item.get("title", ""),
                    year=_safe_year(item.get("year")),
                    poster_url=item.get("poster_url"),
                    intro=clean_html_text(item.get("intro")),
                    area=item.get("area"),
                    actors=item.get("actors"),
                    director=item.get("director"),
                    play_url_raw=play_raw,
                    cached_at=datetime.utcnow(),
                    has_detail=True,
                )
                db.add(cache_row)
            else:
                cache_row.play_url_raw = play_raw
                cache_row.cached_at = datetime.utcnow()
                cache_row.has_detail = True
            await db.commit()

    if not play_raw:
        logger.info("play_no_play_url site=%s original_id=%s", site.name, original_id)
        return []

    try:
        episodes = parse_episodes(play_raw)
        logger.info("play_parsed site=%s episodes=%d", site.name, len(episodes))
    except ValueError as exc:
        logger.error("play_parse_error site=%s original_id=%s error=%s", site.name, original_id, exc)
        raise external_error("解析错误", {"reason": str(exc)})

    # 解析 feifan / dytt / 360zy 分享页获取真实 m3u8 地址
    share_suffixes = ("feifan", "dytt", "360zy")
    share_indices = [
        i for i, e in enumerate(episodes) if e.suffix in share_suffixes
    ]
    if share_indices:
        logger.info("play_resolve_share site=%s count=%d", site.name, len(share_indices))
        resolved = await asyncio.gather(
            *[resolve_share_page(episodes[i].url) for i in share_indices],
            return_exceptions=True,
        )
        for idx, real_url in zip(share_indices, resolved):
            if isinstance(real_url, str) and real_url:
                episodes[idx] = replace(
                    episodes[idx], url=real_url, suffix="ffm3u8"
                )
                logger.info("play_share_resolved site=%s ep=%s", site.name, episodes[idx].ep_name)
            elif isinstance(real_url, Exception):
                logger.warning("play_share_failed site=%s ep=%s error=%s", site.name, episodes[idx].ep_name, real_url)

    # 播放、下载与文件命名共用同一套 HLS 后缀判定。
    for i, e in enumerate(episodes):
        if is_hls_suffix(e.suffix):
            episodes[i] = replace(e, suffix="ffm3u8")

    # 播放前探测线路是否可达（必须在改写成后端代理之前探测真实地址）
    upstream_urls = {i: e.url for i, e in enumerate(episodes)}
    probe_targets = [upstream_urls[0]] if 0 in upstream_urls else []
    probe_start = time.monotonic()
    probed = await _probe_episodes(probe_targets)
    logger.info(
        "play_probe site=%s probe_urls=%d unreachable=%d elapsed=%.2fs",
        site.name,
        len(probe_targets),
        sum(1 for ok in probed.values() if not ok),
        time.monotonic() - probe_start,
    )

    # 若开启全局去广告，HLS 地址走后端代理清洗 playlist
    if await is_ad_filter_enabled():
        for i, e in enumerate(episodes):
            if is_hls_suffix(e.suffix):
                proxy = (
                    f"/api/play/proxy-m3u8?site_id={site.id}"
                    f"&url={quote(e.url, safe='')}"
                )
                episodes[i] = replace(e, url=proxy)

    # 播放加速：在返回剧集的同时后台预热 playlist 与首片，
    # 和前端初始化播放器并行，冷启动能省 1–2 秒。
    accel_enabled, accel_level = await get_stream_accel()
    if accel_enabled and episodes:
        first_url = episodes[0].url
        if first_url.startswith("http") and ".m3u8" in first_url.lower():
            asyncio.create_task(
                prime_stream(
                    first_url,
                    site.id,
                    browser_headers(site.base_url),
                    level_concurrency(accel_level),
                )
            )

    elapsed = time.monotonic() - start
    logger.info("play_return site=%s episodes=%d elapsed=%.2fs", site.name, len(episodes), elapsed)
    return [
        Episode(
            ep_name=e.ep_name,
            url=e.url,
            suffix=e.suffix,
            index=e.index,
            reachable=probed.get(upstream_urls.get(i), None),
        )
        for i, e in enumerate(episodes)
    ]


@router.get("/enhance/capability")
async def enhancement_capability():
    return {
        "available": playback_enhancement.enhancement_available(),
        "algorithm": playback_enhancement.ENHANCEMENT_ALGORITHM,
        "target_height": playback_enhancement.PLAYBACK_ENHANCEMENT_TARGET_HEIGHT,
    }


class EnhancePlaybackIn(BaseModel):
    site_id: int
    url: str
    suffix: str
    session_id: str = ""


@router.post("/enhance")
async def start_playback_enhancement(
    req: EnhancePlaybackIn, db: AsyncSession = Depends(get_db)
):
    if not await feature_settings.is_feature_enabled("enhancement"):
        raise HTTPException(status_code=403, detail="请先在设置中启用轻量画质增强")
    site = await db.get(Site, req.site_id)
    if site is None:
        raise site_not_found(req.site_id)
    try:
        return await playback_enhancement.start_enhancement(
            req.url, req.suffix, site.base_url, req.session_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.get("/enhance/{session_id}/{filename}")
async def read_enhancement_file(session_id: str, filename: str):
    path = await playback_enhancement.get_enhancement_file(session_id, filename)
    if path is None:
        raise HTTPException(status_code=404, detail="增强会话不存在或已过期")
    if filename == "index.m3u8":
        async with aiofiles.open(path, "r", encoding="utf-8") as file:
            content = await file.read()
        return Response(
            content=content,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )
    return FileResponse(
        path,
        media_type="video/mp2t",
        headers={"Cache-Control": "private, max-age=60"},
    )


@router.delete("/enhance/{session_id}")
async def stop_playback_enhancement(session_id: str):
    return {"stopped": await playback_enhancement.stop_enhancement(session_id)}


@router.get("/accel/m3u8")
async def accel_m3u8(
    site_id: int,
    url: str,
    db: AsyncSession = Depends(get_db),
):
    """播放加速：拉取 playlist 并把分片地址改写成后端代理。"""
    site = await db.get(Site, site_id)
    if not site:
        raise site_not_found(site_id)

    enabled, level = await get_stream_accel()
    if not enabled:
        raise external_error("播放加速未开启")

    headers = browser_headers(site.base_url)
    text = get_cached_playlist_text(url)
    if text is None:
        try:
            text = await fetch_text(url, headers)
        except Exception as exc:  # noqa: BLE001
            raise external_error("m3u8 拉取失败", {"reason": str(exc)})
        cache_playlist_text(url, text)

    key = register_playlist(url, site_id, [])
    rewritten, segments = rewrite_playlist(text, url, site_id, key)
    register_playlist(url, site_id, segments)

    playlist = get_playlist(key)
    if playlist is not None:
        prefetch_first_segments(
            playlist, headers, level_concurrency(level), count=2
        )

    return Response(
        content=rewritten,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/accel/segment")
async def accel_segment(
    pl: str,
    i: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """播放加速：代拉分片（带缓存 + 后续分片预取）。"""
    playlist = get_playlist(pl)
    if playlist is None or i < 0 or i >= len(playlist.segments):
        raise HTTPException(status_code=404, detail="分片索引不存在或已过期")

    site = await db.get(Site, playlist.site_id)
    headers = browser_headers(site.base_url if site else None)
    enabled, level = await get_stream_accel()
    concurrency = level_concurrency(level)
    url = playlist.segments[i]
    byte_range = request.headers.get("range")

    try:
        if byte_range:
            # 拖动进度条会带 Range：直接透传，不进缓存
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                resp = await client.get(
                    url, headers={**headers, "Range": byte_range}
                )
            if resp.status_code not in (200, 206):
                raise RuntimeError(f"upstream {resp.status_code}")
            passthrough = {
                name: resp.headers[name]
                for name in ("content-range", "accept-ranges", "content-length")
                if name in resp.headers
            }
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type", "video/mp2t"),
                headers=passthrough,
            )

        content, content_type = await get_segment(
            url, headers, concurrency, chunked=(i == 0)
        )
    except Exception as exc:  # noqa: BLE001
        raise external_error("分片拉取失败", {"reason": str(exc)})

    if enabled:
        prefetch_segments(playlist, i, headers, concurrency)

    return Response(
        content=content,
        media_type=content_type,
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/accel/resource")
async def accel_resource(
    site_id: int,
    url: str,
    db: AsyncSession = Depends(get_db),
):
    """代拉 HLS key / init map，避免相对 URI 被解析到本机静态目录。"""
    site = await db.get(Site, site_id)
    if not site:
        raise site_not_found(site_id)

    enabled, level = await get_stream_accel()
    if not enabled:
        raise external_error("播放加速未开启")

    headers = browser_headers(site.base_url)
    try:
        content, content_type = await get_segment(
            url, headers, level_concurrency(level)
        )
    except Exception as exc:  # noqa: BLE001
        raise external_error("HLS 资源拉取失败", {"reason": str(exc)})

    return Response(
        content=content,
        media_type=content_type,
        headers={"Cache-Control": "private, max-age=300"},
    )
