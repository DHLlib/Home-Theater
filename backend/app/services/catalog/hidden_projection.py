"""hidden_videos 投影的增量维护。

聚合来源或视频分类变化时只更新受影响 video_id 的 hidden 行；
站点/分类启停等全局变化仍由全量刷新处理。
"""
from __future__ import annotations

import logging
from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def refresh_hidden_videos_for_ids(
    db: AsyncSession, video_ids: Iterable[int]
) -> int:
    """重算给定视频的 hidden 集合成员资格。

    必须在修改 aggregated_sources/video_categories 的同一事务里调用。
    """
    ids = sorted({int(video_id) for video_id in video_ids if video_id is not None})
    if not ids:
        return 0

    # 先移除旧行，再按当前来源/分类事实重新插入；视频被删除时由其 FK 级联清理。
    await db.execute(
        text(
            "DELETE FROM hidden_videos "
            "WHERE video_id = ANY(CAST(:video_ids AS integer[]))"
        ),
        {"video_ids": ids},
    )
    result = await db.execute(
        text(
            """
            INSERT INTO hidden_videos (video_id)
            SELECT video_id
            FROM (
                -- 站点禁用：至少有一条来源，且所有来源都落在禁用站点
                SELECT s.aggregated_video_id AS video_id
                FROM aggregated_sources s
                WHERE s.aggregated_video_id = ANY(CAST(:video_ids AS integer[]))
                GROUP BY s.aggregated_video_id
                HAVING bool_and(
                    s.site_id IN (
                        SELECT id FROM sites WHERE enabled = false
                    )
                )

                UNION

                -- 分类禁用：父分类禁用时连同子分类一起隐藏
                SELECT vc.video_id
                FROM video_categories vc
                JOIN system_categories c ON c.id = vc.category_id
                LEFT JOIN system_categories p ON p.id = c.parent_id
                WHERE vc.video_id = ANY(CAST(:video_ids AS integer[]))
                  AND (
                      c.enabled = false
                      OR (p.id IS NOT NULL AND p.enabled = false)
                  )
            ) hidden_rows
            ON CONFLICT (video_id) DO NOTHING
            """
        ),
        {"video_ids": ids},
    )
    inserted = int(result.rowcount or 0)
    if inserted:
        logger.debug("hidden 投影增量更新: videos=%d", inserted)
    return inserted
