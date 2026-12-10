"""系统级运维接口（外部元数据补全状态/扫描控制）。"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.services.enrichment import (
    cancel_scan,
    db_stats,
    runtime_stats,
    start_scan,
)

router = APIRouter(prefix="/system", tags=["system"])


class ScanRequest(BaseModel):
    min_sources: int = Field(default=2, ge=1, le=20)
    limit: int = Field(default=0, ge=0)
    after_id: int | None = Field(default=None, ge=0)


@router.get("/enrichment/stats")
async def enrichment_stats(db: AsyncSession = Depends(get_db)) -> dict:
    return {**runtime_stats(), "db": await db_stats(db)}


@router.post("/enrichment/scan")
async def start_enrichment_scan(payload: ScanRequest) -> dict:
    try:
        return await start_scan(
            min_sources=payload.min_sources,
            limit=payload.limit,
            after_id=payload.after_id,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/enrichment/scan/cancel")
async def cancel_enrichment_scan() -> dict:
    return cancel_scan()
