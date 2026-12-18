import asyncio
import time
from datetime import timedelta

import httpx

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import (
    and_,
    not_,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import async_session_factory, get_db
from sqlalchemy.dialects.postgresql import insert as insert_cls
from app.models import (
    _utcnow,
    AggregatedVideoV3,
    HiddenVideo,
    Site,
    SystemCategory,
    VideoCache,
    VideoCategory,
)
from app.schemas import (
    DetailRequest,
    DetailResponse,
    FailedSource,
    SourceRef,
)
from app.services.catalog.aggregation_queue import (
    mark_dirty_titles,
    notify_aggregation_dirty,
)
from app.services.catalog.aggregator import (
    normalize_title,
)
from app.services.catalog.episode_suffixes import normalize_detail_episode_suffixes
from app.services.catalog.video_query import hidden_keep_clauses
from app.services.enrichment import maybe_enqueue
from app.services.playback.parser import parse_episodes
from app.services.sources.source_client import SourceClient
from app.services.shared.text_clean import clean_html_text

from .common import (
    _evict_video_cache_overflow,
    _filter_sources_by_site_id,
    _hidden_projection_is_fresh,
    _hidden_video_filter,
    logger,
)

router = APIRouter(prefix="/videos", tags=["videos"])


# 详情失败原因的统一文案：前端可读，日志里同时保留原始异常。
DETAIL_FAILURE_TIMEOUT = "请求超时"
DETAIL_FAILURE_UNREACHABLE = "站点不可达"
DETAIL_FAILURE_EMPTY = "详情为空"
DETAIL_FAILURE_PARSE = "播放串解析失败"
DETAIL_FAILURE_NO_SITE = "站点不存在"
DETAIL_FAILURE_UNKNOWN = "详情获取失败"


def _failure_text(exc: BaseException | None) -> str:
    """把底层异常归一化为可读中文；原始异常由调用方写入日志。"""
    if exc is None:
        return DETAIL_FAILURE_UNKNOWN
    # ConnectTimeout 同时属于“连接失败”和“超时”，按用户体感优先判为不可达。
    if isinstance(
        exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError)
    ):
        return DETAIL_FAILURE_UNREACHABLE
    if isinstance(
        exc,
        (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException),
    ):
        return DETAIL_FAILURE_TIMEOUT
    return DETAIL_FAILURE_UNKNOWN


def _failed_source(
    source_ref: SourceRef,
    site: Site | None,
    reason: str,
    *,
    title: str,
    started_at: float,
    detail: str | None = None,
) -> FailedSource:
    """构造失败来源并记录 warning；结构仍是 site_id/site_name/error。"""
    logger.warning(
        "detail_source_failed title=%s site_id=%s site_name=%s reason=%s "
        "elapsed=%.3fs detail=%s",
        title,
        source_ref.site_id,
        site.name if site else None,
        reason,
        time.monotonic() - started_at,
        detail or "-",
    )
    return FailedSource(
        site_id=source_ref.site_id,
        site_name=site.name if site else None,
        error=reason,
    )


def _parse_play_url(play_raw: str) -> tuple[list[dict], str | None]:
    """解析播放串；返回 (episodes, 失败详情)。空串/无集数都算解析失败。"""
    if not play_raw:
        return [], "play_url_raw empty"
    try:
        parsed = parse_episodes(play_raw)
    except ValueError as exc:
        return [], str(exc)
    if not parsed:
        return [], "no episodes parsed"
    return [
        {"ep_name": e.ep_name, "url": e.url, "suffix": e.suffix, "index": e.index}
        for e in parsed
    ], None


_DETAIL_REFRESH_INFLIGHT: set[tuple[int, str]] = set()


def _schedule_detail_refresh(site: Site, original_id: str) -> None:
    """缓存过期不影响本次响应：先返回旧数据，后台再更新。"""
    key = (site.id, original_id)
    if key in _DETAIL_REFRESH_INFLIGHT:
        return
    _DETAIL_REFRESH_INFLIGHT.add(key)
    asyncio.create_task(
        _detail_refresh_bg(site.id, site.base_url, site.name, original_id, key)
    )


async def _detail_refresh_bg(
    site_id: int, base_url: str, site_name: str, original_id: str, key: tuple[int, str]
) -> None:
    try:
        async with SourceClient(
            site_id=site_id, base_url=base_url, name=site_name
        ) as client:
            items = await client.videolist(ids=[original_id], op="detail_refresh")
        if not items:
            return
        item = items[0]
        play_raw = item.get("play_url_raw") or ""
        if not play_raw:
            return
        source_title = item.get("title") or ""
        norm_title = normalize_title(source_title)
        async with async_session_factory() as db:
            existing = (
                await db.execute(
                    select(VideoCache.id, VideoCache.norm_title).where(
                        VideoCache.site_id == site_id,
                        VideoCache.original_id == original_id,
                    )
                )
            ).first()
            stmt = insert_cls(VideoCache).values(
                site_id=site_id,
                original_id=original_id,
                title=source_title,
                norm_title=norm_title,
                year=item.get("year"),
                poster_url=item.get("poster_url"),
                intro=clean_html_text(item.get("intro")),
                area=item.get("area"),
                actors=item.get("actors"),
                director=item.get("director"),
                play_url_raw=play_raw,
                type_id=item.get("type_id"),
                type_name=item.get("type_name") or item.get("type"),
                source_updated_at=item.get("updated_at"),
                cached_at=_utcnow(),
                has_detail=True,
            ).on_conflict_do_update(
                index_elements=["site_id", "original_id"],
                set_={
                    "play_url_raw": play_raw,
                    "cached_at": _utcnow(),
                    "has_detail": True,
                },
            )
            if existing is not None and not existing[1] and norm_title:
                # 修复历史详情缓存写入留下的 NULL norm_title，并让聚合重算这条来源。
                await db.execute(
                    VideoCache.__table__.update()
                    .where(VideoCache.id == existing[0])
                    .values(norm_title=norm_title)
                )
            await db.execute(stmt)
            if (existing is None or not existing[1]) and norm_title:
                await mark_dirty_titles(db, [norm_title])
            await db.commit()
            if (existing is None or not existing[1]) and norm_title:
                notify_aggregation_dirty()
        logger.info(
            "detail_cache_refreshed site=%s original_id=%s", site_name, original_id
        )
    except Exception as exc:
        logger.warning(
            "detail_cache_refresh_failed site=%s original_id=%s error=%s",
            site_name,
            original_id,
            exc,
        )
    finally:
        _DETAIL_REFRESH_INFLIGHT.discard(key)


async def _normalize_pending_episode_suffixes(
    pending: list[dict], *, title: str, timeout: float = 6
) -> None:
    """仅在整组解析成功时替换 episodes；超时保留原始集数与地址。"""
    if not pending:
        return
    try:
        normalized = await asyncio.wait_for(
            normalize_detail_episode_suffixes(pending), timeout=timeout
        )
    except asyncio.TimeoutError:
        logger.warning(
            "detail_normalize_timeout title=%s sources=%d",
            title,
            len(pending),
        )
        return
    for data, episodes in zip(pending, normalized):
        data["episodes"] = episodes


@router.post("/detail")
async def video_detail(
    req: DetailRequest,
    db: AsyncSession = Depends(get_db),
    site_id: int | None = None,
):
    start = time.monotonic()

    # 禁用分类/站点的视频不能通过详情 URL 绕过列表隐藏。
    if req.title and await _hidden_video_filter(db):
        title_condition = AggregatedVideoV3.norm_title == normalize_title(req.title)
        if _hidden_projection_is_fresh():
            hidden_query = (
                select(AggregatedVideoV3.id)
                .join(
                    HiddenVideo,
                    HiddenVideo.video_id == AggregatedVideoV3.id,
                )
                .where(title_condition)
            )
        else:
            # 投影尚未就绪：按事实判断隐藏，避免通过详情 URL 访问禁用内容。
            hidden_query = select(AggregatedVideoV3.id).where(
                title_condition,
                not_(and_(*hidden_keep_clauses(AggregatedVideoV3.id))),
            )
        if req.year is not None:
            hidden_query = hidden_query.where(AggregatedVideoV3.year == req.year)
        if await db.scalar(hidden_query.limit(1)) is not None:
            raise HTTPException(status_code=404, detail="video not found")

    # 后台静默补全：只入队，不 await；失败静默，不影响详情契约
    if req.title:
        maybe_enqueue(req.title, req.year)

    # 回退：sources 为空时按 title+year 查 VideoCache 补全（保留既有契约）
    sources = req.sources
    if not sources and req.title:
        cache_q = select(VideoCache).where(VideoCache.title == req.title)
        if req.year is not None:
            cache_q = cache_q.where(VideoCache.year == req.year)
        # AC-033: 如有 site_id 过滤需求，在查询层面过滤
        if site_id is not None:
            cache_q = cache_q.where(VideoCache.site_id == site_id)
        cache_result = await db.execute(cache_q)
        sources = [
            SourceRef(site_id=r.site_id, original_id=r.original_id)
            for r in cache_result.scalars().all()
        ]
        logger.info(
            "detail_sources_fallback title=%s year=%s sources=%d",
            req.title,
            req.year,
            len(sources),
        )

    # AC-033: 对传入的 sources 也支持按 site_id 过滤
    sources = _filter_sources_by_site_id(sources, site_id)

    logger.info("api_video_detail title=%s year=%s sources=%d", req.title, req.year, len(sources))

    result = await db.execute(
        select(Site).where(Site.id.in_([s.site_id for s in sources]))
    )
    sites = {s.id: s for s in result.scalars().all()}

    # 缓存过期时间：7 天
    CACHE_TTL_DAYS = 7
    expire_threshold = _utcnow() - timedelta(days=CACHE_TTL_DAYS)

    # 一次性批量读缓存：AsyncSession 不能并发使用，fetch_one 里再查库会与
    # gather 的其他任务竞争同一个 session（多源时表现为卡住/超时）。
    cache_map: dict[tuple[int, str], VideoCache] = {}
    if sources:
        pairs = [(s.site_id, s.original_id) for s in sources]
        cached_rows = await db.execute(
            select(VideoCache).where(
                tuple_(VideoCache.site_id, VideoCache.original_id).in_(pairs)
            )
        )
        cache_map = {
            (row.site_id, row.original_id): row
            for row in cached_rows.scalars().all()
        }

    async def fetch_one(source_ref: SourceRef, source_started: float):
        site = sites.get(source_ref.site_id)
        if not site:
            return None, None, _failed_source(
                source_ref,
                None,
                DETAIL_FAILURE_NO_SITE,
                title=req.title,
                started_at=source_started,
                detail="site row missing",
            )

        # 1. 查缓存（已在上面批量取好，这里不再碰数据库）
        cached = cache_map.get((source_ref.site_id, source_ref.original_id))

        # 有缓存就先返回：过期了也只做后台刷新，不让用户等网络
        cache_valid = (
            cached
            and cached.play_url_raw
            and cached.cached_at
            and cached.cached_at > expire_threshold
        )

        if cached is not None and cached.play_url_raw:
            if not cache_valid:
                _schedule_detail_refresh(site, source_ref.original_id)
            episodes, parse_detail = _parse_play_url(cached.play_url_raw)
            if parse_detail is not None:
                return None, None, _failed_source(
                    source_ref,
                    site,
                    DETAIL_FAILURE_PARSE,
                    title=req.title,
                    started_at=source_started,
                    detail=parse_detail,
                )
            return {
                "site_id": cached.site_id,
                "site_name": site.name,
                "original_id": cached.original_id,
                "title": cached.title,
                "year": cached.year,
                "poster_url": cached.poster_url,
                "intro": clean_html_text(cached.intro),
                "area": cached.area,
                "actors": cached.actors,
                "director": cached.director,
                "type_name": cached.type_name,
                "episodes": episodes,
            }, None, None

        # 2. 完全没有缓存才实时请求：交互路径只给 4 秒、不重试，避免一次卡顿
        #    被 3 次重试放大成 27 秒（用户看到的「加载源信息」很久）
        async with SourceClient(
            site_id=site.id,
            base_url=site.base_url,
            name=site.name,
            timeout=4.0,
            max_attempts=1,
        ) as client:
            try:
                items = await client.videolist(ids=[source_ref.original_id], op="detail_resolve")
                if not items:
                    return None, None, _failed_source(
                        source_ref,
                        site,
                        DETAIL_FAILURE_EMPTY,
                        title=req.title,
                        started_at=source_started,
                        detail="empty detail response",
                    )
                item = items[0]
                play_raw = item.get("play_url_raw", "")
                episodes, parse_detail = _parse_play_url(play_raw)
                if parse_detail is not None:
                    return None, None, _failed_source(
                        source_ref,
                        site,
                        DETAIL_FAILURE_PARSE,
                        title=req.title,
                        started_at=source_started,
                        detail=parse_detail,
                    )

                data = {
                    "site_id": site.id,
                    "site_name": site.name,
                    "original_id": source_ref.original_id,
                    "title": item.get("title", ""),
                    "year": item.get("year"),
                    "poster_url": item.get("poster_url"),
                    "intro": clean_html_text(item.get("intro")),
                    "area": item.get("area"),
                    "actors": item.get("actors"),
                    "director": item.get("director"),
                    "type_name": item.get("type_name") or item.get("type"),
                    "episodes": episodes,
                }
                cache_entry = {
                    "site_id": site.id,
                    "original_id": source_ref.original_id,
                    "title": item.get("title", ""),
                    "year": item.get("year"),
                    "poster_url": item.get("poster_url"),
                    "intro": clean_html_text(item.get("intro")),
                    "area": item.get("area"),
                    "actors": item.get("actors"),
                    "director": item.get("director"),
                    "play_url_raw": play_raw,
                    "type_id": item.get("type_id"),
                    "type_name": item.get("type_name") or item.get("type"),
                    "source_updated_at": item.get("updated_at"),
                    "cached_at": _utcnow(),
                    "has_detail": True,
                }
                return data, cache_entry, None
            except Exception as exc:
                return None, None, _failed_source(
                    source_ref,
                    site,
                    _failure_text(exc),
                    title=req.title,
                    started_at=source_started,
                    detail=repr(exc),
                )

    async def timed_fetch_one(source_ref: SourceRef):
        """单来源 6 秒预算；超时与未预期异常也归一化为可读原因。"""
        source_started = time.monotonic()
        try:
            return await asyncio.wait_for(
                fetch_one(source_ref, source_started), timeout=6
            )
        except asyncio.TimeoutError:
            return None, None, _failed_source(
                source_ref,
                sites.get(source_ref.site_id),
                DETAIL_FAILURE_TIMEOUT,
                title=req.title,
                started_at=source_started,
                detail="per-source timeout 6s",
            )
        except Exception as exc:  # noqa: BLE001 - 来源失败不能拖垮整个详情
            return None, None, _failed_source(
                source_ref,
                sites.get(source_ref.site_id),
                _failure_text(exc),
                title=req.title,
                started_at=source_started,
                detail=repr(exc),
            )

    requested = list(sources)
    results = await asyncio.gather(
        *(timed_fetch_one(s) for s in requested), return_exceptions=True
    )

    sources = []
    cache_entries = []
    failed_sources = []
    for ref, raw in zip(requested, results):
        if isinstance(raw, Exception):
            # timed_fetch_one 已兜底；这里只防御未来改动漏掉的异常。
            failed = _failed_source(
                ref,
                sites.get(ref.site_id),
                _failure_text(raw),
                title=req.title,
                started_at=start,
                detail=repr(raw),
            )
            failed_sources.append(failed.model_dump())
            continue
        data, cache_entry, error = raw
        if error:
            failed_sources.append(error.model_dump())
        if data:
            sources.append(data)
        if cache_entry:
            cache_entries.append(cache_entry)

    if requested and not sources and failed_sources:
        logger.warning(
            "detail_all_sources_failed title=%s requested=%d failed=%d elapsed=%.2fs",
            req.title,
            len(requested),
            len(failed_sources),
            time.monotonic() - start,
        )

    # 多来源共用一个受限连接池；6 秒总预算超时时保留原始 episodes。
    pending = [d for d in sources if d.get("episodes")]
    await _normalize_pending_episode_suffixes(pending, title=req.title)

    # 统一写入缓存（upsert），并登记受影响的聚合标题。
    dirty_titles: set[str] = set()
    for entry in cache_entries:
        entry["intro"] = clean_html_text(entry.get("intro"))
        title = entry.get("title") or ""
        norm_title = normalize_title(title)
        entry["norm_title"] = norm_title
        if norm_title:
            dirty_titles.add(norm_title)
        old = cache_map.get((entry["site_id"], entry["original_id"]))
        if old is not None and old.norm_title:
            dirty_titles.add(old.norm_title)
        stmt = insert_cls(VideoCache).values(**entry)
        set_ = {
            "title": entry["title"],
            "norm_title": norm_title,
            "year": entry["year"],
            "poster_url": entry["poster_url"],
            "intro": entry["intro"],
            "area": entry["area"],
            "actors": entry["actors"],
            "director": entry["director"],
            "play_url_raw": entry["play_url_raw"],
            "cached_at": entry["cached_at"],
            "has_detail": True,
        }
        # 避免 videolist 未返回分类信息时把已有值覆盖为 None
        if entry.get("type_id") is not None:
            set_["type_id"] = entry["type_id"]
        if entry.get("type_name") is not None:
            set_["type_name"] = entry["type_name"]
        # 避免 videolist 未返回 updated_at 时把已有值覆盖为 None
        if entry.get("source_updated_at"):
            set_["source_updated_at"] = entry["source_updated_at"]
        stmt = stmt.on_conflict_do_update(
            index_elements=["site_id", "original_id"],
            set_=set_,
        )
        await db.execute(stmt)
    if cache_entries:
        await mark_dirty_titles(db, sorted(dirty_titles))
        await db.commit()
        await _evict_video_cache_overflow(db)
        notify_aggregation_dirty()

    elapsed = time.monotonic() - start
    logger.info(
        "api_video_detail_done title=%s sources=%d failed=%d cached=%d elapsed=%.2fs",
        req.title, len(sources), len(failed_sources), len(cache_entries), elapsed,
    )
    # 视频级系统分类：详情页据此展示「系统把它归到哪一类」
    system_category = None
    if req.title:
        cat_query = (
            select(SystemCategory.name)
            .select_from(AggregatedVideoV3)
            .outerjoin(
                VideoCategory, VideoCategory.video_id == AggregatedVideoV3.id
            )
            .outerjoin(
                SystemCategory, SystemCategory.id == VideoCategory.category_id
            )
            .where(AggregatedVideoV3.norm_title == normalize_title(req.title))
        )
        if req.year is None:
            cat_query = cat_query.where(AggregatedVideoV3.year.is_(None))
        else:
            cat_query = cat_query.where(AggregatedVideoV3.year == req.year)
        system_category = (await db.execute(cat_query.limit(1))).scalar_one_or_none()

    # 契约：单源（甚至全部来源）失败也返回 200，失败明细放在 failed_sources；
    # 不再用 502 让前端把“加载失败”渲染成“没有源”。
    payload = DetailResponse(
        title=req.title,
        year=req.year,
        sources=sources,
        system_category=system_category,
    ).model_dump()
    payload["failed_sources"] = failed_sources
    return payload


# ------------------------------------------------------------------
# 刮削状态 API
# ------------------------------------------------------------------
