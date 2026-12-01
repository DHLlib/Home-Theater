"""视频 API 公共层：HTTP 关注点 + 进程内缓存 + 兼容 re-export。

查询 / 过滤 / 分类解析 / 集数后缀归一化已下沉到
``app.services.catalog.video_query`` 与 ``app.services.catalog.episode_suffixes``。
本模块只保留：

- 设备检测与分页大小（HTTP 请求关注点）
- hidden_videos / 分类过滤 / 分类计数缓存，以及缓存失效事件注册
- 旧符号 re-export，避免 API 路由与测试大范围改动
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import async_session_factory
from app.models import Site
from app.schemas import AggregatedListResponse
from app.services.catalog.cache_events import (
    register_category_cache_invalidator,
    register_hidden_cache_invalidator,
)
from app.services.catalog.episode_suffixes import (
    normalize_episode_suffixes as _normalize_episode_suffixes,
)
from app.services.catalog.video_query import (
    ALLOWED_FIELDS,
    DEFAULT_DESKTOP_PAGE_SIZE,
    DEFAULT_MOBILE_PAGE_SIZE,
    MAX_PAGE_SIZE,
    UNCATEGORIZED_CATEGORY,
    disabled_site_ids as _disabled_site_ids,
    doubled_keyword as _doubled_keyword,
    doubled_title_column as _doubled_title_column,
    enrich_poster_urls as _enrich_poster_urls,
    filter_fields as _filter_fields,
    filter_sources_by_site_id as _filter_sources_by_site_id,
    like_escaped as _like_escaped,
    load_category_filter_maps,
    normalize_sort as _normalize_sort,
    query_aggregated_cache,
    query_and_aggregate as _query_and_aggregate,
    resolve_remote_categories as _resolve_remote_categories,
    resolve_system_category_ids as _resolve_system_category_ids,
    resolve_system_category_names as _resolve_system_category_names,
    video_has_enabled_source as _video_has_enabled_source,
)

logger = logging.getLogger(__name__)

# 兼容面：路由、测试与其它 API 模块仍从本模块导入这些名字。
__all__ = [
    "ALLOWED_FIELDS",
    "DEFAULT_DESKTOP_PAGE_SIZE",
    "DEFAULT_MOBILE_PAGE_SIZE",
    "HOME_SECTION_LIMIT",
    "HOME_SECTION_SCAN_LIMIT",
    "MAX_PAGE_SIZE",
    "UNCATEGORIZED_CATEGORY",
    "_category_filter_cache",
    "_category_filter_cache_ts",
    "_category_stats_cache",
    "_category_stats_cache_ts",
    "_disabled_site_ids",
    "_doubled_keyword",
    "_doubled_title_column",
    "_enrich_poster_urls",
    "_filter_fields",
    "_filter_sources_by_site_id",
    "_hidden_cache",
    "_like_escaped",
    "_load_category_filter_maps",
    "_normalize_episode_suffixes",
    "_normalize_sort",
    "_query_aggregated_cache",
    "_query_and_aggregate",
    "_resolve_remote_categories",
    "_resolve_system_category_ids",
    "_resolve_system_category_names",
    "_video_has_enabled_source",
    "invalidate_category_filter_cache",
    "invalidate_category_stats_cache",
    "invalidate_hidden_video_cache",
    "logger",
    "refresh_hidden_videos",
]


async def _evict_video_cache_overflow(db) -> None:
    """取消 LRU 淘汰：本机/局域网部署，磁盘空间不是瓶颈，完整保留刮削数据。"""
    pass


# ------------------------------------------------------------------
# 隐藏集合缓存：禁用/启用站点时主动失效，另有 60 秒兜底 TTL。
# 集合落在 hidden_videos 表中，避免每次列表都跑相关 NOT EXISTS 子查询。
# ------------------------------------------------------------------

_hidden_cache: tuple[float, list[int]] | None = None
_HIDDEN_CACHE_TTL = 60.0
_hidden_refresh_lock = asyncio.Lock()


async def refresh_hidden_videos() -> None:
    """Rebuild hidden_videos in its own short transaction."""
    async with async_session_factory() as hidden_db:
        await hidden_db.execute(text("DELETE FROM hidden_videos"))
        await hidden_db.execute(
            text(
                """
                INSERT INTO hidden_videos (video_id)
                SELECT video_id
                FROM (
                    -- 站点禁用：视频只剩禁用站点来源时隐藏
                    SELECT s.aggregated_video_id AS video_id
                    FROM aggregated_sources s
                    WHERE s.site_id IN (
                        SELECT id FROM sites WHERE enabled = false
                    )
                      AND NOT EXISTS (
                        SELECT 1
                        FROM aggregated_sources o
                        WHERE o.aggregated_video_id = s.aggregated_video_id
                          AND o.site_id NOT IN (
                              SELECT id FROM sites WHERE enabled = false
                          )
                      )
                    GROUP BY s.aggregated_video_id

                    UNION

                    -- 分类禁用：父分类禁用时连同子分类一起隐藏
                    SELECT vc.video_id
                    FROM video_categories vc
                    JOIN system_categories c ON c.id = vc.category_id
                    LEFT JOIN system_categories p ON p.id = c.parent_id
                    WHERE c.enabled = false
                       OR (p.id IS NOT NULL AND p.enabled = false)
                ) hidden_rows
                ON CONFLICT (video_id) DO NOTHING
                """
            )
        )
        await hidden_db.commit()


def invalidate_hidden_video_cache() -> None:
    global _hidden_cache
    _hidden_cache = None


async def _hidden_video_filter(db: AsyncSession) -> bool:
    """确保 hidden_videos 新鲜；返回是否需要应用隐藏过滤。"""
    global _hidden_cache

    disabled_ids = await _disabled_site_ids(db)
    disabled_categories = bool(
        await db.scalar(
            text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM system_categories c
                    LEFT JOIN system_categories p ON p.id = c.parent_id
                    WHERE c.enabled = false
                       OR (p.id IS NOT NULL AND p.enabled = false)
                )
                """
            )
        )
    )
    if not disabled_ids and not disabled_categories:
        _hidden_cache = None
        return False

    now = time.monotonic()
    if _hidden_cache is None or (now - _hidden_cache[0]) >= _HIDDEN_CACHE_TTL:
        async with _hidden_refresh_lock:
            if _hidden_cache is None or (time.monotonic() - _hidden_cache[0]) >= _HIDDEN_CACHE_TTL:
                await refresh_hidden_videos()
                _hidden_cache = (time.monotonic(), [])

    return True


# ------------------------------------------------------------------
# 分类禁用过滤 + 分类计数缓存（进程内，事件驱动失效）
# ------------------------------------------------------------------

_category_filter_cache: tuple[dict, dict, dict] | None = None
_category_filter_cache_ts: float = 0.0
_CATEGORY_FILTER_CACHE_TTL = 60  # 秒


# 分类计数缓存：分类栏每次挂载都会请求，全表 GROUP BY 需要 120ms
_category_stats_cache: dict | None = None
_category_stats_cache_ts: float = 0.0
_CATEGORY_STATS_TTL = 60.0


def invalidate_category_stats_cache() -> None:
    global _category_stats_cache, _category_stats_cache_ts
    _category_stats_cache = None
    _category_stats_cache_ts = 0.0


def invalidate_category_filter_cache() -> None:
    """立即作废分类过滤缓存。系统分类变更后由 system_categories 调用。

    注意：缓存全局变量定义在本模块，跨模块清缓存必须经由本函数（或模块引用
    赋值），不能在其它模块用 `global _category_filter_cache` —— 那只会在该
    模块命名空间新建同名变量，碰不到这里的真正缓存。
    """
    global _category_filter_cache, _category_filter_cache_ts
    _category_filter_cache = None
    _category_filter_cache_ts = 0.0
    invalidate_category_stats_cache()


# 服务层通过事件触发缓存失效，避免 services 反向 import API。
register_category_cache_invalidator(invalidate_category_filter_cache)
register_hidden_cache_invalidator(invalidate_hidden_video_cache)


async def _load_category_filter_maps(db: AsyncSession) -> tuple[dict, dict, dict]:
    """加载系统分类和站点分类映射数据用于首页"全部"过滤。

    返回 (system_by_name, system_by_id, site_mappings)。
    结果缓存 60 秒，避免每次分页查询都查 DB；纯查询在 catalog 服务层。
    """
    global _category_filter_cache, _category_filter_cache_ts
    now = time.monotonic()
    if _category_filter_cache is not None and (now - _category_filter_cache_ts) < _CATEGORY_FILTER_CACHE_TTL:
        return _category_filter_cache

    maps = await load_category_filter_maps(db)
    _category_filter_cache = maps
    _category_filter_cache_ts = now
    return _category_filter_cache


async def _query_aggregated_cache(
    db: AsyncSession,
    pg: int | None = 1,
    per_page: int = DEFAULT_DESKTOP_PAGE_SIZE,
    site_id: int | None = None,
    sort: str = "updated",
    category: str | None = None,
    sites: list[Site] | None = None,
    keyword: str | None = None,
    substring: bool = False,
) -> AggregatedListResponse | None:
    """预聚合表查询的 API 侧适配：注入缓存好的分类映射与隐藏集合。

    查询本身在 ``app.services.catalog.video_query.query_aggregated_cache``。
    这里保留原有的「异常即 fallback」语义：任何准备步骤失败都返回 None。
    """
    try:
        category_filter = await _load_category_filter_maps(db)
        hidden = await _hidden_video_filter(db)
    except Exception:
        return None
    return await query_aggregated_cache(
        db,
        pg=pg,
        per_page=per_page,
        site_id=site_id,
        sort=sort,
        category=category,
        sites=sites,
        keyword=keyword,
        substring=substring,
        category_filter=category_filter,
        hidden=hidden,
    )


# ------------------------------------------------------------------
# 移动端检测 + 分页（AC-023）
# ------------------------------------------------------------------

def _detect_mobile(request: Request) -> bool:
    """双轨检测移动端：User-Agent 解析 + device 查询参数。"""
    ua = request.headers.get("User-Agent", "")
    device_param = request.query_params.get("device", "")
    return (
        device_param == "mobile"
        or "Mobile" in ua
        or "Android" in ua
        or "iPhone" in ua
        or "iPad" in ua
    )


def _get_page_size(request: Request, pg_size: int | None) -> int:
    """计算每页条数。pg_size 显式传值优先，其次按设备类型取默认值。"""
    if pg_size is not None:
        return min(max(pg_size, 1), MAX_PAGE_SIZE)
    if _detect_mobile(request):
        return DEFAULT_MOBILE_PAGE_SIZE
    return DEFAULT_DESKTOP_PAGE_SIZE


# ------------------------------------------------------------------
# 首页分类区块 API 常量
# ------------------------------------------------------------------

HOME_SECTION_LIMIT = 8
HOME_SECTION_SCAN_LIMIT = HOME_SECTION_LIMIT * 5
