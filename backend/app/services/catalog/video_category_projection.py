"""视频分类投影的唯一写路径。

`video_categories` 是稀疏读模型：只有已分类视频有行，未分类 = 没有行。
聚合器和分类挂载队列显式调用本模块；不再依赖 aggregated_videos 的旧文本
分类列或数据库触发器。重算只写实际变化的投影行，避免整批删除再插回。
"""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    CATEGORY_PROJECTION_ADVISORY_LOCK,
    CATEGORY_PROJECTION_CHUNK_SIZE,
)
from app.services.catalog.hidden_projection import refresh_hidden_videos_for_ids

logger = logging.getLogger(__name__)


async def acquire_projection_lock(db: AsyncSession) -> None:
    """串行化聚合与分类队列的投影写入，直到当前事务结束。"""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": CATEGORY_PROJECTION_ADVISORY_LOCK},
    )


async def recompute_video_categories(
    db: AsyncSession, video_ids: list[int]
) -> int:
    """重算指定视频；返回处理数，只写分类或排序时间实际变化的行。"""
    unique_ids = sorted({int(video_id) for video_id in video_ids if video_id is not None})
    if not unique_ids:
        return 0

    await acquire_projection_lock(db)
    processed = 0
    changed = 0
    removed = 0
    for offset in range(0, len(unique_ids), CATEGORY_PROJECTION_CHUNK_SIZE):
        chunk = unique_ids[offset : offset + CATEGORY_PROJECTION_CHUNK_SIZE]
        result = await db.execute(
            text(
                """
                WITH votes AS (
                    SELECT s.aggregated_video_id AS video_id,
                           l.system_category_id AS category_id,
                           sc.sort AS sort,
                           sc.name AS name,
                           count(*) AS vote_count
                    FROM aggregated_sources s
                    JOIN site_category_links l
                      ON l.remote_category_id = s.remote_category_id
                    JOIN system_categories sc ON sc.id = l.system_category_id
                    WHERE s.aggregated_video_id = ANY(CAST(:video_ids AS integer[]))
                      AND s.remote_category_id IS NOT NULL
                    GROUP BY s.aggregated_video_id, l.system_category_id, sc.sort, sc.name
                ),
                picked AS (
                    SELECT DISTINCT ON (video_id) video_id, category_id
                    FROM votes
                    ORDER BY video_id, vote_count DESC, sort ASC, name ASC
                ),
                projected AS (
                    SELECT p.video_id,
                           p.category_id,
                           NULLIF(v.latest_updated_at, '')::timestamptz AS latest_updated_at
                    FROM picked p
                    JOIN aggregated_videos v ON v.id = p.video_id
                ),
                upserted AS (
                    INSERT INTO video_categories
                        (video_id, category_id, latest_updated_at, updated_at)
                    SELECT video_id, category_id, latest_updated_at, now()
                    FROM projected
                    ON CONFLICT (video_id) DO UPDATE SET
                        category_id = EXCLUDED.category_id,
                        latest_updated_at = EXCLUDED.latest_updated_at,
                        updated_at = now()
                    WHERE video_categories.category_id IS DISTINCT FROM EXCLUDED.category_id
                       OR video_categories.latest_updated_at
                          IS DISTINCT FROM EXCLUDED.latest_updated_at
                    RETURNING video_id
                ),
                deleted AS (
                    DELETE FROM video_categories vc
                    WHERE vc.video_id = ANY(CAST(:video_ids AS integer[]))
                      AND NOT EXISTS (
                          SELECT 1 FROM projected p WHERE p.video_id = vc.video_id
                      )
                    RETURNING vc.video_id
                )
                SELECT (SELECT count(*) FROM upserted) AS changed,
                       (SELECT count(*) FROM deleted) AS removed
                """
            ),
            {"video_ids": chunk},
        )
        row = result.mappings().one()
        changed += int(row["changed"] or 0)
        removed += int(row["removed"] or 0)
        processed += len(chunk)
    logger.debug(
        "视频分类定向重算 videos=%d changed=%d removed=%d",
        processed,
        changed,
        removed,
    )
    await refresh_hidden_videos_for_ids(db, unique_ids)
    return processed


async def recompute_for_site_remotes(
    db: AsyncSession, site_id: int, remote_ids: list[str]
) -> int:
    """查找一个站点的远程分类触及的视频，再重算这些视频。"""
    numeric_ids = sorted(
        {int(str(remote_id)) for remote_id in remote_ids if str(remote_id).isdigit()}
    )
    if not numeric_ids:
        return 0
    # “发现受影响 ID → 投票 → 写投影”必须在同一把锁内，避免聚合并发换入新 ID。
    await acquire_projection_lock(db)
    rows = (
        await db.execute(
            text(
                """
                SELECT DISTINCT s.aggregated_video_id
                FROM aggregated_sources s
                WHERE s.site_id = :site_id
                  AND s.type_id = ANY(CAST(:remote_ids AS integer[]))
                """
            ),
            {"site_id": site_id, "remote_ids": numeric_ids},
        )
    ).all()
    return await recompute_video_categories(db, [int(row[0]) for row in rows])


async def rebuild_all(db: AsyncSession) -> int:
    """从来源事实全量重建投影，不读取或补写任何旧分类列。"""
    await acquire_projection_lock(db)
    await db.execute(text("DELETE FROM video_categories"))
    result = await db.execute(
        text(
            """
            WITH votes AS (
                SELECT s.aggregated_video_id AS video_id,
                       l.system_category_id AS category_id,
                       sc.sort AS sort,
                       sc.name AS name,
                       count(*) AS vote_count
                FROM aggregated_sources s
                JOIN site_category_links l
                  ON l.remote_category_id = s.remote_category_id
                JOIN system_categories sc ON sc.id = l.system_category_id
                WHERE s.remote_category_id IS NOT NULL
                GROUP BY s.aggregated_video_id, l.system_category_id, sc.sort, sc.name
            ),
            picked AS (
                SELECT DISTINCT ON (video_id) video_id, category_id
                FROM votes
                ORDER BY video_id, vote_count DESC, sort ASC, name ASC
            )
            INSERT INTO video_categories
                (video_id, category_id, latest_updated_at, updated_at)
            SELECT p.video_id,
                   p.category_id,
                   NULLIF(v.latest_updated_at, '')::timestamptz,
                   now()
            FROM picked p
            JOIN aggregated_videos v ON v.id = p.video_id
            """
        )
    )
    return int(result.rowcount or 0)
