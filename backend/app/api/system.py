"""系统级运维接口（外部元数据补全状态等）。

只读：不触发补全、不改任何数据。
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.services.enrichment import db_stats, runtime_stats

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/enrichment/stats")
async def enrichment_stats(db: AsyncSession = Depends(get_db)) -> dict:
    return {**runtime_stats(), "db": await db_stats(db)}
