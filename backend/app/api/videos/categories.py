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
from app.services.catalog.video_query import hidden_keep_clauses
from app.services.catalog.aggregation_queue import (
    mark_dirty_titles,
    notify_aggregation_dirty,
)

router = APIRouter(prefix="/videos", tags=["videos"])


@router.delete("/cache")
async def clear_video_cache(db: AsyncSession = Depends(get_db)):
    titles = (
        await db.execute(select(VideoCache.norm_title).distinct())
    ).scalars().all()
    result = await db.execute(delete(VideoCache))
    if titles:
        await mark_dirty_titles(db, titles)
    await db.commit()
    if titles:
        notify_aggregation_dirty()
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
        # 计数接口的取舍：投影表已有数据时直接读表（最坏是一次配置变更后的
        # 几秒旧值），只有首次冷启动表为空才做事实内联。列表/详情仍严格
        # fail-closed；这里避免在过渡窗口对 32 万行投影做相关子查询（实测 2s）。
        projection_has_rows = common._hidden_projection_is_fresh() or (
            await db.execute(select(HiddenVideo.video_id).limit(1))
        ).first() is not None
        if projection_has_rows:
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
        else:
            counts_query = counts_query.where(
                *hidden_keep_clauses(VideoCategory.video_id)
            )
            total_query = total_query.where(
                *hidden_keep_clauses(AggregatedVideoV3.id)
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
