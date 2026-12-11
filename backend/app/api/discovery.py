"""探索页数据：相关作品。"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.services.discovery.relations import related_for_video

router = APIRouter(prefix="/discovery", tags=["discovery"])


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
