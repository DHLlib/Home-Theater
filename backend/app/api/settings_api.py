import os
from pathlib import Path

from fastapi import APIRouter, Body, Depends, HTTPException
from app.errors import validation_error
from app.constants import PLAYBACK_ENHANCEMENT_TARGET_HEIGHT
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models import AppConfig
from app.services.downloads import downloader
from app.services.settings import feature_settings
from app.services.downloads.ad_filter import is_ad_filter_enabled, set_ad_filter_enabled
from app.services.playback.playback_enhancement import ENHANCEMENT_ALGORITHM, enhancement_available
from app.services.playback.stream_accel import ACCEL_LEVELS, ACCEL_LEVEL_LABELS, DEFAULT_LEVEL
from app.services.settings.stream_settings import get_stream_accel, set_stream_accel

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("/download-root")
async def get_download_root(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(AppConfig).where(AppConfig.key == "download_root")
    )
    row = result.scalar_one_or_none()
    if not row:
        raise validation_error("download_root not set")
    return {"value": row.value}


@router.put("/download-root")
async def set_download_root(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    path = body.get("value", "").strip()
    if not path:
        raise validation_error("value is required")
    p = Path(path)
    if not p.exists() or not p.is_dir():
        raise HTTPException(
            status_code=400, detail="path does not exist or is not a directory"
        )
    # Windows 网络路径（UNC/映射盘）上 os.access 经常不可靠，
    # 若 exists 已确认目录存在，则不再因 access 误判而拒绝；
    # 真实写权限由下载器在写入时通过 PermissionError 兜底。
    if not os.access(p, os.W_OK):
        # 保守放行：仅当路径明确不是 UNC/映射盘时才拒绝
        # UNC 路径形如 \\server\share；映射盘为 X:\ 等单盘符根
        if not (len(path) >= 2 and path[0] == "\\" and path[1] == "\\"):
            # 对普通本地路径仍要求可写
            try:
                test_file = p / ".ht_write_test"
                test_file.write_text("")
                test_file.unlink()
            except OSError as exc:
                raise HTTPException(
                    status_code=400, detail=f"path is not writable: {exc}"
                ) from exc

    result = await db.execute(
        select(AppConfig).where(AppConfig.key == "download_root")
    )
    row = result.scalar_one_or_none()
    if row:
        row.value = str(p.resolve())
    else:
        row = AppConfig(key="download_root", value=str(p.resolve()))
        db.add(row)
    await db.commit()
    return {"value": row.value}


@router.get("/max-concurrent-downloads")
async def get_max_concurrent_downloads():
    return {"value": downloader.get_max_concurrent()}


@router.put("/max-concurrent-downloads")
async def set_max_concurrent_downloads(
    body: dict = Body(...), db: AsyncSession = Depends(get_db)
):
    raw = body.get("value")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise validation_error("value must be an integer")
    if value < 1 or value > 50:
        raise validation_error("value must be between 1 and 50")

    result = await db.execute(
        select(AppConfig).where(AppConfig.key == "max_concurrent_downloads")
    )
    row = result.scalar_one_or_none()
    if row:
        row.value = str(value)
    else:
        row = AppConfig(key="max_concurrent_downloads", value=str(value))
        db.add(row)
    await db.commit()

    # 立即通知运行中的 coordinator
    actual = downloader.set_max_concurrent(value)
    return {"value": actual}


@router.get("/ad-filter-enabled")
async def get_ad_filter_enabled_api():
    return {"value": await is_ad_filter_enabled()}


@router.put("/ad-filter-enabled")
async def set_ad_filter_enabled_api(body: dict = Body(...)):
    raw = body.get("value")
    if not isinstance(raw, bool):
        raise validation_error("value must be a boolean")
    await set_ad_filter_enabled(raw)
    return {"value": raw}


@router.get("/stream-accel")
async def get_stream_accel_api():
    enabled, level = await get_stream_accel()
    return {
        "enabled": enabled,
        "level": level,
        "default_level": DEFAULT_LEVEL,
        "levels": [
            {"key": key, "label": ACCEL_LEVEL_LABELS[key], "concurrency": conc}
            for key, conc in ACCEL_LEVELS.items()
        ],
    }


@router.put("/stream-accel")
async def set_stream_accel_api(body: dict = Body(...)):
    enabled = body.get("enabled")
    level = body.get("level")
    if not isinstance(enabled, bool):
        raise validation_error("enabled must be a boolean")
    if level is not None and level not in ACCEL_LEVELS:
        raise validation_error("level must be one of 1/2/3/4")
    try:
        new_enabled, new_level = await set_stream_accel(enabled, level)
    except ValueError as exc:
        raise validation_error(str(exc))
    return {"enabled": new_enabled, "level": new_level}

@router.get("/playback-features")
async def get_playback_features_api():
    values = await feature_settings.get_playback_features()
    return {
        **values,
        "enhancement_available": enhancement_available(),
        "algorithm": ENHANCEMENT_ALGORITHM,
        "target_height": PLAYBACK_ENHANCEMENT_TARGET_HEIGHT,
    }


@router.put("/playback-features")
async def set_playback_features_api(
    body: dict = Body(...), db: AsyncSession = Depends(get_db)
):
    changes = {
        key: body[key]
        for key in feature_settings.DEFAULTS
        if key in body
    }
    if not changes or any(not isinstance(value, bool) for value in changes.values()):
        raise validation_error("需要提供至少一个布尔类型的播放功能开关")
    try:
        values = await feature_settings.set_playback_features(changes, db)
    except ValueError as exc:
        raise validation_error(str(exc))
    return {
        **values,
        "enhancement_available": enhancement_available(),
        "algorithm": ENHANCEMENT_ALGORITHM,
        "target_height": PLAYBACK_ENHANCEMENT_TARGET_HEIGHT,
    }
