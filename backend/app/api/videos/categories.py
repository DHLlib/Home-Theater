import time

from fastapi import APIRouter, Depends
from sqlalchemy import (
    delete,
    exists,
    func,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models import (
    AggregatedVideoV3,
    SystemCategory,
    VideoCache,
    VideoCategory,
    HiddenVideo,
)

from .common import (
    _CATEGORY_STATS_TTL,
    _category_stats_cache,
    _category_stats_cache_ts,
    _hidden_video_filter,
)

router = APIRouter(prefix="/videos", tags=["videos"])


@router.delete("/cache")
async def clear_video_cache(db: AsyncSession = Depends(get_db)):
    result = await db.execute(delete(VideoCache))
    await db.commit()
    return {"deleted": result.rowcount}

@router.get("/categories/stats")
async def category_stats(db: AsyncSession = Depends(get_db)):
    """视频级分类计数：分类栏只展示有内容的分类，并给出未分类数量。"""
    global _category_stats_cache, _category_stats_cache_ts
    now = time.monotonic()
    if (
        _category_stats_cache is not None
        and (now - _category_stats_cache_ts) < _CATEGORY_STATS_TTL
    ):
        return _category_stats_cache

    hidden = await _hidden_video_filter(db)

    counts_query = (
        select(SystemCategory.name, func.count())
        .select_from(VideoCategory)
        .join(SystemCategory, SystemCategory.id == VideoCategory.category_id)
        .group_by(SystemCategory.name)
    )
    total_query = select(func.count()).select_from(AggregatedVideoV3)
    if hidden:
        counts_query = counts_query.where(
            ~exists(
                select(HiddenVideo.video_id).where(
                    HiddenVideo.video_id == VideoCategory.video_id
                )
            )
        )
        total_query = total_query.where(
            ~exists(
                select(HiddenVideo.video_id).where(
                    HiddenVideo.video_id == AggregatedVideoV3.id
                )
            )
        )

    rows = await db.execute(counts_query)
    counts = {name: count for name, count in rows.all()}
    total = int((await db.execute(total_query)).scalar_one() or 0)
    categorized = sum(counts.values())
    payload = {
        "counts": counts,
        "uncategorized": max(total - categorized, 0),
        "total": total,
    }
    _category_stats_cache = payload
    _category_stats_cache_ts = now
    return payload
