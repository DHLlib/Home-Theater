"""刮削持久化层：VideoCache 写入、批量 upsert 与预聚合缓存刷新。

从 crawler.py 抽出的落库职责：只把抓取结果写进数据库，不发 HTTP 请求、
不持有 Crawler 实例状态。批量写入的重试退避由调用方传入，保证
`crawler.RETRY_BASE_DELAY_SECONDS` 的 monkeypatch 语义不变。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as insert_cls
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import RETRY_BASE_DELAY_SECONDS, RETRY_MAX_ATTEMPTS
from app.models import AppConfig, VideoCache, _utcnow
from app.services.catalog.aggregator import refresh_aggregated_view

logger = logging.getLogger(__name__)


async def get_cached_item(
    db: AsyncSession, site_id: int, original_id: str
) -> VideoCache | None:
    result = await db.execute(
        select(VideoCache).where(
            VideoCache.site_id == site_id,
            VideoCache.original_id == original_id,
        )
    )
    return result.scalar_one_or_none()


async def batch_get_cached_items(
    db: AsyncSession, site_id: int, original_ids: list[str]
) -> dict[str, VideoCache]:
    """批量查询缓存记录，返回 original_id -> VideoCache 的映射。"""
    if not original_ids:
        return {}
    result = await db.execute(
        select(VideoCache).where(
            VideoCache.site_id == site_id,
            VideoCache.original_id.in_(original_ids),
        )
    )
    return {r.original_id: r for r in result.scalars().all()}


async def evict_if_overflow(db: AsyncSession) -> None:
    """取消 LRU 淘汰：本机/局域网部署，磁盘空间不是瓶颈，完整保留刮削数据。"""
    pass


# ------------------------------------------------------------------
# 单条 upsert（list / detail 分开，避免互覆）
# ------------------------------------------------------------------

async def upsert_list_fields(db: AsyncSession, entry: dict):
    stmt = insert_cls(VideoCache).values(**entry)
    stmt = stmt.on_conflict_do_update(
        index_elements=["site_id", "original_id"],
        set_={
            "title": entry.get("title"),
            "norm_title": entry.get("norm_title"),
            "year": entry.get("year"),
            "type_id": entry.get("type_id"),
            "type_name": entry.get("type_name"),
            "remarks": entry.get("remarks"),
            "play_from": entry.get("play_from"),
            "source_updated_at": entry.get("source_updated_at"),
            "cached_at": entry.get("cached_at"),
        },
    )
    await db.execute(stmt)
    await db.commit()


async def upsert_detail_fields(db: AsyncSession, entry: dict):
    stmt = insert_cls(VideoCache).values(**entry)
    stmt = stmt.on_conflict_do_update(
        index_elements=["site_id", "original_id"],
        set_={
            "title": entry.get("title"),
            "norm_title": entry.get("norm_title"),
            "year": entry.get("year"),
            "poster_url": entry.get("poster_url"),
            "intro": entry.get("intro"),
            "area": entry.get("area"),
            "actors": entry.get("actors"),
            "director": entry.get("director"),
            "play_url_raw": entry.get("play_url_raw"),
            "tags": entry.get("tags"),
            "source_updated_at": entry.get("source_updated_at"),
            "has_detail": True,
            "cached_at": entry.get("cached_at"),
        },
    )
    await db.execute(stmt)
    await db.commit()


# ------------------------------------------------------------------
# 批量 upsert（减少事务开销）
# ------------------------------------------------------------------

async def execute_upsert_with_retry(
    db: AsyncSession,
    stmt,
    label: str,
    *,
    retry_base_delay: float = RETRY_BASE_DELAY_SECONDS,
    retry_max_attempts: int = RETRY_MAX_ATTEMPTS,
) -> bool:
    """执行 upsert 语句并提交，带重试。失败时回滚并退避重试，最终失败记 error 返回 False。

    统一大/小批写入路径的异常处理：单批失败不再向上抛（不阻断后续批次），
    而是收敛为日志 + False；调用方据此跳过 commit 成功后的让出/淘汰逻辑。
    """
    for attempt in range(retry_max_attempts):
        try:
            await db.execute(stmt)
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            if attempt < retry_max_attempts - 1:
                await asyncio.sleep(retry_base_delay * (2 ** attempt))
                continue
            logger.error("批量写入最终失败 %s", label)
            return False
    return False


async def batch_upsert_list_fields(
    db: AsyncSession,
    entries: list[dict],
    *,
    retry_base_delay: float = RETRY_BASE_DELAY_SECONDS,
    retry_max_attempts: int = RETRY_MAX_ATTEMPTS,
) -> set[str]:
    affected: set[str] = set()
    if not entries:
        return affected
    for e in entries:
        nt = e.get("norm_title")
        if nt:
            affected.add(nt)
    batch_size = 2000
    if len(entries) >= batch_size:
        total_batches = (len(entries) + batch_size - 1) // batch_size
        for i in range(0, len(entries), batch_size):
            batch = entries[i : i + batch_size]
            stmt = insert_cls(VideoCache).values(batch)
            stmt = stmt.on_conflict_do_update(
                index_elements=["site_id", "original_id"],
                set_={
                    "title": stmt.excluded.title,
                    "norm_title": stmt.excluded.norm_title,
                    "year": stmt.excluded.year,
                    "type_id": stmt.excluded.type_id,
                    "type_name": stmt.excluded.type_name,
                    "remarks": stmt.excluded.remarks,
                    "play_from": stmt.excluded.play_from,
                    "source_updated_at": stmt.excluded.source_updated_at,
                    "cached_at": stmt.excluded.cached_at,
                },
            )
            ok = await execute_upsert_with_retry(
                db,
                stmt,
                f"列表字段 batch={i // batch_size + 1}/{total_batches}",
                retry_base_delay=retry_base_delay,
                retry_max_attempts=retry_max_attempts,
            )
            if ok:
                await evict_if_overflow(db)
                await asyncio.sleep(0)
        return affected
    stmt = insert_cls(VideoCache).values(entries)
    stmt = stmt.on_conflict_do_update(
        index_elements=["site_id", "original_id"],
        set_={
            "title": stmt.excluded.title,
            "norm_title": stmt.excluded.norm_title,
            "year": stmt.excluded.year,
            "type_id": stmt.excluded.type_id,
            "type_name": stmt.excluded.type_name,
            "remarks": stmt.excluded.remarks,
            "play_from": stmt.excluded.play_from,
            "source_updated_at": stmt.excluded.source_updated_at,
            "cached_at": stmt.excluded.cached_at,
        },
    )
    ok = await execute_upsert_with_retry(
        db,
        stmt,
        "列表字段单批",
        retry_base_delay=retry_base_delay,
        retry_max_attempts=retry_max_attempts,
    )
    if ok:
        await evict_if_overflow(db)
        # 主动让出，避免刮削任务独占事件循环
        await asyncio.sleep(0)
    return affected


async def batch_upsert_detail_fields(
    db: AsyncSession,
    entries: list[dict],
    *,
    retry_base_delay: float = RETRY_BASE_DELAY_SECONDS,
    retry_max_attempts: int = RETRY_MAX_ATTEMPTS,
) -> set[str]:
    affected: set[str] = set()
    if not entries:
        return affected
    for e in entries:
        nt = e.get("norm_title")
        if nt:
            affected.add(nt)
    batch_size = 2000
    if len(entries) >= batch_size:
        total_batches = (len(entries) + batch_size - 1) // batch_size
        for i in range(0, len(entries), batch_size):
            batch = entries[i : i + batch_size]
            stmt = insert_cls(VideoCache).values(batch)
            stmt = stmt.on_conflict_do_update(
                index_elements=["site_id", "original_id"],
                set_={
                    "title": stmt.excluded.title,
                    "norm_title": stmt.excluded.norm_title,
                    "year": stmt.excluded.year,
                    "poster_url": stmt.excluded.poster_url,
                    "intro": stmt.excluded.intro,
                    "area": stmt.excluded.area,
                    "actors": stmt.excluded.actors,
                    "director": stmt.excluded.director,
                    "play_url_raw": stmt.excluded.play_url_raw,
                    "tags": stmt.excluded.tags,
                    "has_detail": stmt.excluded.has_detail,
                    "detail_error": None,
                    "detail_failed_at": None,
                    # 保留 list 阶段分类信息（videolist 不返回 type_id）
                    "type_id": stmt.excluded.type_id,
                    "type_name": stmt.excluded.type_name,
                    # 不覆盖 source_updated_at：list 阶段已写入，避免 videolist
                    # 未返回 updated_at 时将其刷为 None
                    "cached_at": stmt.excluded.cached_at,
                },
            )
            # 单 batch 失败不阻断后续批次
            ok = await execute_upsert_with_retry(
                db,
                stmt,
                f"详情字段 batch={i // batch_size + 1}/{total_batches}",
                retry_base_delay=retry_base_delay,
                retry_max_attempts=retry_max_attempts,
            )
            if ok:
                await evict_if_overflow(db)
                await asyncio.sleep(0)
        return affected
    stmt = insert_cls(VideoCache).values(entries)
    stmt = stmt.on_conflict_do_update(
        index_elements=["site_id", "original_id"],
        set_={
            "title": stmt.excluded.title,
            "norm_title": stmt.excluded.norm_title,
            "year": stmt.excluded.year,
            "poster_url": stmt.excluded.poster_url,
            "intro": stmt.excluded.intro,
            "area": stmt.excluded.area,
            "actors": stmt.excluded.actors,
            "director": stmt.excluded.director,
            "play_url_raw": stmt.excluded.play_url_raw,
            "tags": stmt.excluded.tags,
            "has_detail": stmt.excluded.has_detail,
            # 保留 list 阶段分类信息（videolist 不返回 type_id）
            "type_id": stmt.excluded.type_id,
            "type_name": stmt.excluded.type_name,
            # 不覆盖 source_updated_at：list 阶段已写入，避免 videolist
            # 未返回 updated_at 时将其刷为 None
            "cached_at": stmt.excluded.cached_at,
        },
    )
    ok = await execute_upsert_with_retry(
        db,
        stmt,
        "详情字段单批",
        retry_base_delay=retry_base_delay,
        retry_max_attempts=retry_max_attempts,
    )
    if ok:
        await evict_if_overflow(db)
        # 主动让出，避免刮削任务独占事件循环
        await asyncio.sleep(0)
    return affected


# ------------------------------------------------------------------
# 预聚合缓存刷新（双缓冲）
# ------------------------------------------------------------------

async def refresh_aggregated_cache(
    db_factory,
    pending_norm_titles: set[str],
    refresh_lock: asyncio.Lock,
    affected_norm_titles: set[str] | None = None,
    *,
    refresh_fn=refresh_aggregated_view,
) -> None:
    """刷新预聚合缓存：增量刷新，带 60 秒防抖。

    `pending_norm_titles` 由调用方持有（实例级待刷新集合），刷新成功后原地移除；
    刷新函数由调用方传入，保持 `crawler.refresh_aggregated_view` 的替换语义。
    """
    if affected_norm_titles:
        pending_norm_titles.update(affected_norm_titles)

    MIN_REFRESH_INTERVAL = 60
    async with refresh_lock:
        async with db_factory() as db:
            result = await db.execute(
                select(AppConfig).where(AppConfig.key == "aggregated_cache_computed_at")
            )
            row = result.scalar_one_or_none()
            if row and row.value:
                try:
                    last = datetime.fromisoformat(row.value)
                    if last.tzinfo is not None:
                        last = last.replace(tzinfo=None)
                    if (_utcnow() - last).total_seconds() < MIN_REFRESH_INTERVAL:
                        return
                except ValueError:
                    pass

            to_refresh = set(pending_norm_titles)
            if not to_refresh:
                return

            ok = await refresh_fn(db, affected_norm_titles=to_refresh)
            if ok:
                # 仅移除已刷新成功的 title；刷新期间新进入的 title 保留待下次处理
                pending_norm_titles -= to_refresh
                now = _utcnow()
                stmt = insert_cls(AppConfig).values(
                    key="aggregated_cache_computed_at",
                    value=now.isoformat(),
                    updated_at=now,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["key"],
                    set_={"value": now.isoformat(), "updated_at": now},
                )
                await db.execute(stmt)
                await db.commit()
