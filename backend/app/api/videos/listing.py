import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from app.errors import validation_error
from sqlalchemy import (
    Integer,
    String,
    column,
    exists,
    or_,
    select,
    true,
    values,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import HOME_SECTIONS_CACHE_TTL_SECONDS
from app.db import get_db
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    HiddenVideo,
    RecommendedVideo,
    Site,
    VideoCache,
    VideoCategory,
)
from app.schemas import (
    AggregatedListResponse,
    AggregatedVideo,
    HomeSection,
    HomeSectionsResponse,
    SourceRef,
)

from app.services.catalog.cache_events import (
    register_category_cache_invalidator,
    register_hidden_cache_invalidator,
)
from app.services.catalog.video_query import hidden_keep_clauses

from .common import (
    HOME_SECTION_LIMIT,
    HOME_SECTION_SCAN_LIMIT,
    _disabled_site_ids,
    _detect_mobile,
    _enrich_poster_urls,
    _filter_fields,
    fast_json,
    _get_page_size,
    _hidden_projection_is_fresh,
    _hidden_video_filter,
    _load_category_filter_maps,
    _normalize_sort,
    _query_aggregated_cache,
    _query_and_aggregate,
    _resolve_remote_categories,
    _video_has_enabled_source,
    logger,
)

router = APIRouter(prefix="/videos", tags=["videos"])

_home_sections_cache: tuple[float, bytes] | None = None


def invalidate_home_sections_cache() -> None:
    global _home_sections_cache
    _home_sections_cache = None


register_category_cache_invalidator(invalidate_home_sections_cache)
register_hidden_cache_invalidator(invalidate_home_sections_cache)


def _home_sections_json(payload: HomeSectionsResponse) -> Response:
    global _home_sections_cache
    response = fast_json(payload)
    _home_sections_cache = (time.monotonic(), response.body)
    return response


@router.get("/home-sections")
async def home_sections(db: AsyncSession = Depends(get_db)) -> Response:
    """按顶级分类返回最新视频；顶级分类按系统分类排序动态生成。"""
    cached = _home_sections_cache
    if (
        cached is not None
        and time.monotonic() - cached[0] < HOME_SECTIONS_CACHE_TTL_SECONDS
    ):
        return Response(content=cached[1], media_type="application/json")

    system_by_name, system_by_id, site_mappings = await _load_category_filter_maps(db)

    top_categories = {
        name: info
        for name, info in system_by_name.items()
        if info["parent_id"] is None and info["enabled"]
    }
    top_by_id = {info["id"]: name for name, info in top_categories.items()}
    home_order = [
        name
        for name, _info in sorted(
            top_categories.items(),
            key=lambda item: (item[1]["sort"], item[1]["id"]),
        )
    ]
    system_to_home: dict[int, str] = {}
    for name, info in system_by_name.items():
        if not info["enabled"]:
            continue
        if info["parent_id"] is None:
            if name in top_categories:
                system_to_home[info["id"]] = name
            continue
        home_category = top_by_id.get(info["parent_id"])
        if home_category is not None:
            system_to_home[info["id"]] = home_category

    if not system_to_home:
        return _home_sections_json(HomeSectionsResponse(sections=[]))

    category_values = values(
        column("system_id", Integer),
        column("home_category", String),
    ).data(list(system_to_home.items())).alias("home_categories")

    def latest_candidates(null_timestamps: bool):
        query = (
            select(
                AggregatedVideoV3.id.label("id"),
                AggregatedVideoV3.title.label("title"),
                AggregatedVideoV3.year.label("year"),
                AggregatedVideoV3.poster_url.label("poster_url"),
                VideoCategory.latest_updated_at.label("latest_updated_at"),
                category_values.c.home_category.label("category"),
            )
            .join(VideoCategory, VideoCategory.video_id == AggregatedVideoV3.id)
            .where(VideoCategory.category_id == category_values.c.system_id)
            .where(
                exists(
                    select(AggregatedSource.id)
                    .join(Site, Site.id == AggregatedSource.site_id)
                    .where(
                        AggregatedSource.aggregated_video_id == AggregatedVideoV3.id,
                        Site.enabled.is_(True),
                    )
                )
            )
        )
        if null_timestamps:
            query = query.where(VideoCategory.latest_updated_at.is_(None)).order_by(
                AggregatedVideoV3.id.desc()
            )
        else:
            query = query.where(VideoCategory.latest_updated_at.isnot(None)).order_by(
                VideoCategory.latest_updated_at.desc(),
                AggregatedVideoV3.id.desc(),
            )
        lateral = query.limit(HOME_SECTION_SCAN_LIMIT).lateral()
        return select(lateral).select_from(category_values).join(lateral, true())

    candidate_rows = []
    for null_timestamps in (False, True):
        candidate_rows.extend(
            (await db.execute(latest_candidates(null_timestamps))).all()
        )

    rows = []
    for category in home_order:
        category_rows = [row for row in candidate_rows if row.category == category]
        dated = sorted(
            (row for row in category_rows if row.latest_updated_at is not None),
            key=lambda row: (row.latest_updated_at, row.id),
            reverse=True,
        )
        undated = sorted(
            (row for row in category_rows if row.latest_updated_at is None),
            key=lambda row: row.id,
            reverse=True,
        )
        rows.extend((dated + undated)[:HOME_SECTION_SCAN_LIMIT])
    if not rows:
        return _home_sections_json(HomeSectionsResponse(sections=[]))

    source_rows = (
        await db.execute(
            select(AggregatedSource)
            .where(AggregatedSource.aggregated_video_id.in_([row.id for row in rows]))
            .order_by(AggregatedSource.id)
        )
    ).scalars().all()
    sources_by_video: dict[int, list[SourceRef]] = {}
    for source in source_rows:
        sources_by_video.setdefault(source.aggregated_video_id, []).append(
            SourceRef(
                site_id=source.site_id,
                site_name=source.site_name,
                original_id=source.original_id,
                type=source.type_name,
                type_id=source.type_id,
                category=None,
                remarks=source.remarks,
                updated_at=source.updated_at,
            )
        )

    grouped: dict[str, list[AggregatedVideo]] = {
        category: [] for category in home_order
    }
    for row in rows:
        items = grouped[row.category]
        if len(items) >= HOME_SECTION_LIMIT:
            continue

        sources = sources_by_video.get(row.id, [])
        if not _video_has_enabled_source(
            sources, system_by_name, system_by_id, site_mappings
        ):
            continue
        if not sources:
            continue

        items.append(
            AggregatedVideo(
                id=row.id,
                title=row.title,
                year=row.year,
                poster_url=row.poster_url,
                sources=sources,
                source_count=len(sources),
            )
        )

    all_items = [item for items in grouped.values() for item in items]
    await _enrich_poster_urls(db, all_items)
    return _home_sections_json(
        HomeSectionsResponse(
            sections=[
                HomeSection(category=category, items=grouped[category])
                for category in home_order
                if grouped[category]
            ]
        )
    )


# ------------------------------------------------------------------
# 列表 API（改为本地查询）
# ------------------------------------------------------------------

@router.get("")
async def list_videos(
    request: Request,
    t: int | str | None = None,
    pg: int | None = 1,
    by: str | None = None,
    category: str | None = None,
    mode: str = "aggregated",
    fields: str | None = None,
    pg_size: int | None = None,
    site_id: int | None = None,
    sort: str = "updated",
    db: AsyncSession = Depends(get_db),
):
    """从本地 VideoCache 查询并按分类聚合去重。"""
    sort = _normalize_sort(sort)
    start = time.monotonic()
    is_mobile = _detect_mobile(request)
    per_page = _get_page_size(request, pg_size)
    logger.info("api_list_videos category=%s pg=%s mode=%s sort=%s mobile=%s per_page=%s", category, pg, mode, sort, is_mobile, per_page)

    result = await db.execute(
        select(Site).where(Site.enabled.is_(True)).order_by(Site.sort)
    )
    sites = result.scalars().all()

    # 聚合模式 + 无 t：优先走预聚合缓存表（O(1) 查询），含分类场景。
    # 在"已聚合"的表上分页，从根上不重不漏；分类则按 (site_id, type_id) 过滤。
    if t is None and mode == "aggregated":
        agg_response = await _query_aggregated_cache(
            db, pg, per_page, site_id, sort=sort,
            category=category, sites=sites,
        )
        if agg_response is not None:
            # fields 字段过滤：仅显式请求字段子集时才做序列化往返，
            # 常规列表不再为每个条目 model_dump → 再次校验（CPU 热点）。
            if fields:
                raw_items = [item.model_dump() for item in agg_response.items]
                filtered = _filter_fields(raw_items, fields)
                agg_response.items = [AggregatedVideo(**item) for item in filtered]
            elapsed = time.monotonic() - start
            logger.info("api_list_videos_agg items=%d elapsed=%.3fs", len(agg_response.items), elapsed)
            return fast_json(agg_response)
        # 预聚合表为空（首次启动未初始化），fallback 到原实时路径

    # 构建 (site_id, type_id) 过滤条件
    filters = []
    for site in sites:
        if category:
            remote_cats = await _resolve_remote_categories(db, site, category)
            if not remote_cats:
                continue
            for rid in remote_cats:
                filters.append((site.id, int(rid) if isinstance(rid, str) and rid.isdigit() else rid))
        elif t is not None:
            filters.append((site.id, int(t) if isinstance(t, str) and t.isdigit() else t))
        else:
            # 不指定分类：该站点全部
            filters.append((site.id, None))

    response = await _query_and_aggregate(db, filters, None, mode, pg, per_page, sort=sort)

    # fields 字段过滤（AC-023）：仅显式请求时做序列化往返
    if fields:
        raw_items = [item.model_dump() for item in response.items]
        filtered = _filter_fields(raw_items, fields)
        response.items = [AggregatedVideo(**item) for item in filtered]

    elapsed = time.monotonic() - start
    logger.info("api_list_videos_done items=%d elapsed=%.2fs", len(response.items), elapsed)
    return fast_json(response)


# ------------------------------------------------------------------
# 推荐视频 API
# ------------------------------------------------------------------

@router.get("/recommended")
async def recommended_videos(db: AsyncSession = Depends(get_db)) -> AggregatedListResponse:
    """推荐视频：从预计算推荐中间表读取 6+3+3+3 条。"""
    try:
        query = select(RecommendedVideo).order_by(RecommendedVideo.id)
        if await _hidden_video_filter(db):
            if _hidden_projection_is_fresh():
                query = query.where(
                    ~exists(
                        select(HiddenVideo.video_id).where(
                            HiddenVideo.video_id == RecommendedVideo.aggregated_video_id
                        )
                    )
                )
            else:
                # 投影尚未就绪：按事实过滤；无聚合 id 的历史推荐保持可见。
                query = query.where(
                    or_(
                        RecommendedVideo.aggregated_video_id.is_(None),
                        *hidden_keep_clauses(
                            RecommendedVideo.aggregated_video_id
                        ),
                    )
                )
        result = await db.execute(query)
        rows = result.scalars().all()
    except Exception as exc:
        logger.warning("recommended_videos query failed: %s", exc)
        return AggregatedListResponse(items=[], failed_sources=[])

    items = []
    for r in rows:
        sources = [SourceRef(**s) for s in (r.sources or [])]
        items.append(
            AggregatedVideo(
                id=r.aggregated_video_id,
                title=r.title,
                year=r.year,
                poster_url=r.poster_url,
                sources=sources,
                source_count=r.source_count,
            )
        )

    # 禁用站点即隐藏：只保留至少一个启用来源的推荐
    disabled_ids = await _disabled_site_ids(db)
    if disabled_ids:
        disabled_set = set(disabled_ids)
        items = [
            item
            for item in items
            if any(s.site_id not in disabled_set for s in item.sources)
        ]

    # 兜底：对 poster_url 为空的记录，从 video_cache 补充非空封面
    missing_posters = [
        (i, item.title, item.year)
        for i, item in enumerate(items)
        if not item.poster_url
    ]
    if missing_posters:
        titles = list({t for _, t, _ in missing_posters})
        poster_result = await db.execute(
            select(VideoCache.title, VideoCache.year, VideoCache.poster_url).where(
                VideoCache.title.in_(titles),
                VideoCache.poster_url.isnot(None),
                VideoCache.poster_url != "",
            )
        )
        poster_map: dict[tuple[str, int | None], str] = {}
        for pr in poster_result.all():
            key = (pr.title, pr.year)
            if key not in poster_map:
                poster_map[key] = pr.poster_url

        for i, title, year in missing_posters:
            poster = poster_map.get((title, year))
            if not poster:
                for (t, _), p in poster_map.items():
                    if t == title:
                        poster = p
                        break
            if poster:
                items[i] = AggregatedVideo(
                    title=items[i].title,
                    year=items[i].year,
                    poster_url=poster,
                    sources=items[i].sources,
                    source_count=items[i].source_count,
                )

    response = AggregatedListResponse(items=items, failed_sources=[])
    await _enrich_poster_urls(db, response.items)
    return response


# ------------------------------------------------------------------
# 搜索 API（改为本地 LIKE）
# ------------------------------------------------------------------

@router.get("/search")
async def search_videos(
    request: Request,
    wd: str,
    pg: int | None = 1,
    category: str | None = None,
    mode: str = "aggregated",
    fields: str | None = None,
    pg_size: int | None = None,
    sort: str = "updated",
    db: AsyncSession = Depends(get_db),
):
    """本地 VideoCache LIKE 搜索。"""
    sort = _normalize_sort(sort)
    start = time.monotonic()
    if not wd or not wd.strip():
        raise validation_error("搜索词不能为空")

    per_page = _get_page_size(request, pg_size)
    logger.info("api_search_videos wd=%s category=%s pg=%s mode=%s sort=%s per_page=%s", wd, category, pg, mode, sort, per_page)

    result = await db.execute(
        select(Site).where(Site.enabled.is_(True)).order_by(Site.sort)
    )
    sites = result.scalars().all()

    # 优先走聚合表：video_cache 上有 2.3M 行冗余，ILIKE 全表扫描要 1.4 秒
    if mode != "realtime":

        async def _agg_search(substring: bool):
            return await _query_aggregated_cache(
                db,
                pg=pg,
                per_page=per_page,
                category=category,
                sites=sites,
                keyword=wd,
                substring=substring,
                sort=sort,
            )

        short = len(wd.strip()) < 3
        agg_response = await _agg_search(False)
        # 1–2 字：前缀没结果（或根本没有命中）时退回子串扫描，保证不漏结果
        if short and (agg_response is None or not agg_response.items):
            agg_response = await _agg_search(True)

        if agg_response is None:
            # 只有「聚合表本身为空」（首次启动未初始化）才落到实时路径，
            # 关键字没命中时直接返回空，避免又去扫 2.3M 行的 video_cache
            probe = await db.execute(select(AggregatedVideoV3.id).limit(1))
            if probe.first() is not None:
                agg_response = AggregatedListResponse(items=[], failed_sources=[])

        if agg_response is not None:
            # 标题检索完全没有命中时，启用本地语义检索兜底；有标题命中则保持
            # 原有行为。仅对已聚合路径、无分类过滤的查询启用，避免语义结果
            # 绕过分类过滤或与标题结果分页互相穿插。
            if (
                not agg_response.items
                and category is None
                and mode != "realtime"
                and len(wd.strip()) >= 2
                and wd.strip()
            ):
                from app.services.embedding.runtime import embedding_search_ready

                if embedding_search_ready():
                    page = pg or 1
                    title_has_results = False
                    if page > 1:
                        probes = (False, True) if len(wd.strip()) < 3 else (False,)
                        for substring in probes:
                            probe = await _query_aggregated_cache(
                                db,
                                pg=1,
                                per_page=1,
                                category=category,
                                sites=sites,
                                keyword=wd,
                                substring=substring,
                                sort=sort,
                            )
                            if probe is not None and probe.items:
                                title_has_results = True
                                break
                    if not title_has_results:
                        try:
                            from app.services.embedding.search import semantic_search_page

                            semantic_response = await semantic_search_page(
                                db, wd, page=page, per_page=per_page
                            )
                        except Exception:
                            logger.exception("语义搜索失败，忽略本次兜底")
                            semantic_response = None
                        if semantic_response is not None and semantic_response.items:
                            agg_response = semantic_response
                            logger.info(
                                "api_search_videos_semantic wd=%s page=%s items=%d",
                                wd,
                                page,
                                len(agg_response.items),
                            )
            # fields 字段过滤：仅显式请求字段子集时才做序列化往返。
            if fields:
                raw_items = [item.model_dump() for item in agg_response.items]
                filtered = _filter_fields(raw_items, fields)
                agg_response.items = [AggregatedVideo(**item) for item in filtered]
            logger.info(
                "api_search_videos_agg wd=%s items=%d",
                wd,
                len(agg_response.items),
            )
            return fast_json(agg_response)

    # 分类过滤（同 list_videos）
    filters = []
    for site in sites:
        if category:
            remote_cats = await _resolve_remote_categories(db, site, category)
            if not remote_cats:
                continue
            for rid in remote_cats:
                filters.append((site.id, int(rid) if isinstance(rid, str) and rid.isdigit() else rid))
        else:
            filters.append((site.id, None))

    response = await _query_and_aggregate(db, filters, wd, mode, pg, per_page, sort=sort)

    # fields 字段过滤（AC-023）：仅显式请求时做序列化往返
    if fields:
        raw_items = [item.model_dump() for item in response.items]
        filtered = _filter_fields(raw_items, fields)
        response.items = [AggregatedVideo(**item) for item in filtered]

    elapsed = time.monotonic() - start
    logger.info("api_search_videos_done items=%d elapsed=%.2fs", len(response.items), elapsed)
    return fast_json(response)


# ------------------------------------------------------------------
# 详情 API（优先读缓存，未命中再实时请求）
# ------------------------------------------------------------------

# 缓存过期时后台刷新的在途集合，避免同一来源被反复刷新
