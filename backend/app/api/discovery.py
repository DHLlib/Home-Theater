"""探索页数据：相关作品。"""

import time
from collections import OrderedDict

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    DISCOVERY_RELATED_CACHE_MAX_ENTRIES,
    DISCOVERY_RELATED_CACHE_TTL_SECONDS,
)
from app.db import get_db
from app.services.catalog.cache_events import (
    register_category_cache_invalidator,
    register_hidden_cache_invalidator,
)
from app.services.discovery.relations import (
    meta_for_video,
    meta_for_work,
    related_for_video,
)

router = APIRouter(prefix="/discovery", tags=["discovery"])

_related_cache: OrderedDict[tuple[int, int], tuple[float, dict]] = OrderedDict()


def invalidate_related_cache() -> None:
    _related_cache.clear()


register_category_cache_invalidator(invalidate_related_cache)
register_hidden_cache_invalidator(invalidate_related_cache)


def _cached_related(key: tuple[int, int]) -> dict | None:
    entry = _related_cache.get(key)
    if entry is None:
        return None
    if time.monotonic() - entry[0] >= DISCOVERY_RELATED_CACHE_TTL_SECONDS:
        _related_cache.pop(key, None)
        return None
    _related_cache.move_to_end(key)
    return entry[1]


def _remember_related(key: tuple[int, int], payload: dict) -> None:
    _related_cache[key] = (time.monotonic(), payload)
    _related_cache.move_to_end(key)
    while len(_related_cache) > DISCOVERY_RELATED_CACHE_MAX_ENTRIES:
        _related_cache.popitem(last=False)


@router.get("/meta")
async def work_meta(
    title: str = Query(..., min_length=1),
    year: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """按标题 + 年份取作品元信息。

    聚合行 id 会随增量刷新/全量重建变化，详情页这类跨请求场景必须用稳定键，
    否则缓存里的旧 id 会 404。
    """
    try:
        return await meta_for_work(db, title, year)
    except LookupError:
        raise HTTPException(status_code=404, detail="未找到该作品")


@router.get("/meta/{video_id}")
async def video_meta(video_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await meta_for_video(db, video_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="视频不存在")


@router.get("/related/{video_id}")
async def related_videos(
    video_id: int,
    limit: int = Query(12, ge=1, le=30),
    db: AsyncSession = Depends(get_db),
):
    cache_key = (video_id, limit)
    cached = _cached_related(cache_key)
    if cached is not None:
        return cached
    try:
        payload = await related_for_video(db, video_id, limit)
    except LookupError:
        raise HTTPException(status_code=404, detail="视频不存在")
    _remember_related(cache_key, payload)
    return payload
