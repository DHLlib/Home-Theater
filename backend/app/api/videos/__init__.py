"""视频列表、搜索、详情与分类路由的聚合入口。"""
from fastapi import APIRouter

from . import categories, detail, listing
from .common import (
    _category_filter_cache,
    _category_filter_cache_ts,
    _category_stats_cache,
    _category_stats_cache_ts,
    _doubled_keyword,
    _hidden_cache,
    _like_escaped,
    _query_aggregated_cache,
    invalidate_category_filter_cache,
    invalidate_category_stats_cache,
    invalidate_hidden_video_cache,
    refresh_hidden_videos,
)

__all__ = [
    "_category_filter_cache",
    "_category_filter_cache_ts",
    "_category_stats_cache",
    "_category_stats_cache_ts",
    "_doubled_keyword",
    "_hidden_cache",
    "_like_escaped",
    "_query_aggregated_cache",
    "invalidate_category_filter_cache",
    "invalidate_category_stats_cache",
    "invalidate_hidden_video_cache",
    "refresh_hidden_videos",
]

router = APIRouter(tags=["videos"])
router.include_router(listing.router)
router.include_router(detail.router)
router.include_router(categories.router)
