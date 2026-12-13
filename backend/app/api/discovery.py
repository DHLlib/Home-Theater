"""探索页数据：相关作品。"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.services.discovery.relations import (
    meta_for_video,
    meta_for_work,
    related_for_video,
)

router = APIRouter(prefix="/discovery", tags=["discovery"])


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
    try:
        return await related_for_video(db, video_id, limit)
    except LookupError:
        raise HTTPException(status_code=404, detail="视频不存在")
