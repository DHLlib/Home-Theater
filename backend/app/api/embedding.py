"""本地语义检索可选组件的状态接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_db
from app.models import VideoEmbedding
from app.services.embedding.runtime import get_embedding_status_snapshot

router = APIRouter(prefix="/embedding", tags=["embedding"])


@router.get("/status")
async def embedding_status(db: AsyncSession = Depends(get_db)) -> dict:
    payload = get_embedding_status_snapshot()
    indexed = await db.scalar(
        select(func.count())
        .select_from(VideoEmbedding)
        .where(VideoEmbedding.model == settings.embedding_model)
    )
    payload["indexed_works"] = int(indexed or 0)
    return payload
