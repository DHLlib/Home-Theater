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

from . import common
from .common import _CATEGORY_STATS_TTL, _hidden_video_filter

router = APIRouter(prefix="/videos", tags=["videos"])


@router.delete("/cache")
async def clear_video_cache(db: AsyncSession = Depends(get_db)):
    result = await db.execute(delete(VideoCache))
    await db.commit()
    return {"deleted": result.rowcount}

@router.get("/categories/stats")
async def category_stats(db: AsyncSession = Depends(get_db)):
    """视频级分类计数：分类栏只展示有内容的分类，并给出未分类数量。"""
    now = time.monotonic()
    if (
        common._category_stats_cache is not None
        and (now - common._category_stats_cache_ts) < _CATEGORY_STATS_TTL
    ):
        return common._category_stats_cache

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
    # 禁用分类不出现在公开分类栏；父分类禁用时其子分类一并隐藏。
    category_rows = (
        await db.execute(
            select(
                SystemCategory.id,
                SystemCategory.name,
                SystemCategory.parent_id,
                SystemCategory.enabled,
            )
        )
    ).all()
    enabled_by_id = {row.id: row.enabled for row in category_rows}
    visible_names = {
        row.name
        for row in category_rows
        if row.enabled
        and (
            row.parent_id is None
            or enabled_by_id.get(row.parent_id, True)
        )
    }
    counts = {
        name: count
        for name, count in rows.all()
        if name in visible_names
    }
    total = int((await db.execute(total_query)).scalar_one() or 0)
    categorized = sum(counts.values())
    payload = {
        "counts": counts,
        "uncategorized": max(total - categorized, 0),
        "total": total,
    }
    common._category_stats_cache = payload
    common._category_stats_cache_ts = now
    return payload
