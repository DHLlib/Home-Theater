"""Video category projection maintenance.

`video_categories` is a sparse projection: only categorized videos have a row.
The legacy `aggregated_videos.system_category` column is kept for migration and
rollback only; category mounts no longer rewrite it.

During the transition a small trigger keeps the projection in sync when the
aggregator/backfill writes the legacy column. Category mutations write the
projection directly and do not touch the wide table.
"""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

CHUNK_SIZE = 5000

_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION sync_video_categories_from_legacy()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    cat_id integer;
    ts timestamptz;
BEGIN
    IF NEW.system_category IS NULL OR NEW.system_category = '' THEN
        DELETE FROM video_categories WHERE video_id = NEW.id;
        RETURN NEW;
    END IF;

    SELECT id INTO cat_id
    FROM system_categories
    WHERE name = NEW.system_category
    ORDER BY (parent_id IS NOT NULL) DESC, id ASC
    LIMIT 1;

    IF cat_id IS NULL THEN
        DELETE FROM video_categories WHERE video_id = NEW.id;
        RETURN NEW;
    END IF;

    BEGIN
        ts := NEW.latest_updated_at::timestamptz;
    EXCEPTION WHEN others THEN
        ts := NULL;
    END;

    INSERT INTO video_categories (video_id, category_id, latest_updated_at, updated_at)
    VALUES (NEW.id, cat_id, ts, now())
    ON CONFLICT (video_id) DO UPDATE SET
        category_id = EXCLUDED.category_id,
        latest_updated_at = EXCLUDED.latest_updated_at,
        updated_at = now();

    RETURN NEW;
END;
$$
"""

_INSERT_TRIGGER = """
CREATE TRIGGER trg_sync_video_categories_insert
AFTER INSERT ON aggregated_videos
FOR EACH ROW EXECUTE FUNCTION sync_video_categories_from_legacy()
"""

_UPDATE_TRIGGER = """
CREATE TRIGGER trg_sync_video_categories_update
AFTER UPDATE OF system_category, latest_updated_at ON aggregated_videos
FOR EACH ROW EXECUTE FUNCTION sync_video_categories_from_legacy()
"""


async def ensure_projection_trigger(db: AsyncSession) -> None:
    """Install/refresh the transitional legacy-column sync trigger."""
    await db.execute(text(_TRIGGER_FUNCTION))
    await db.execute(
        text("DROP TRIGGER IF EXISTS trg_sync_video_categories_insert ON aggregated_videos")
    )
    await db.execute(text(_INSERT_TRIGGER))
    await db.execute(
        text("DROP TRIGGER IF EXISTS trg_sync_video_categories_update ON aggregated_videos")
    )
    await db.execute(text(_UPDATE_TRIGGER))
    await db.commit()


async def sync_source_remote_ids(
    db: AsyncSession, video_ids: list[int] | None = None
) -> int:
    """Backfill source.remote_category_id for legacy rows before voting.

    The snapshot dimension is small; this keeps the hot vote join on integer ids
    while tolerating sources written before the refactor or before a snapshot
    refresh.
    """
    params: dict = {}
    video_filter = ""
    if video_ids is not None:
        unique_ids = sorted({int(v) for v in video_ids if v is not None})
        if not unique_ids:
            return 0
        params["video_ids"] = unique_ids
        video_filter = "AND s.aggregated_video_id = ANY(CAST(:video_ids AS integer[]))"
    result = await db.execute(
        text(
            f"""
            UPDATE aggregated_sources s
            SET remote_category_id = rc.id
            FROM site_remote_categories rc
            WHERE s.remote_category_id IS NULL
              AND s.type_id IS NOT NULL
              AND rc.site_id = s.site_id
              AND rc.remote_id = s.type_id::text
              {video_filter}
            """
        ),
        params,
    )
    return int(result.rowcount or 0)


async def recompute_video_categories(
    db: AsyncSession, video_ids: list[int]
) -> int:
    """Recompute projection for explicit video ids; returns processed video count."""
    unique_ids = sorted({int(video_id) for video_id in video_ids if video_id is not None})
    if not unique_ids:
        return 0

    processed = 0
    for offset in range(0, len(unique_ids), CHUNK_SIZE):
        chunk = unique_ids[offset : offset + CHUNK_SIZE]
        await sync_source_remote_ids(db, chunk)
        # The delete makes removals explicit: a video with no remaining vote is
        # uncategorized, represented by absence of a row (sparse projection).
        await db.execute(
            text(
                """
                DELETE FROM video_categories
                WHERE video_id = ANY(CAST(:video_ids AS integer[]))
                """
            ),
            {"video_ids": chunk},
        )
        await db.execute(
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
                )
                INSERT INTO video_categories
                    (video_id, category_id, latest_updated_at, updated_at)
                SELECT p.video_id,
                       p.category_id,
                       v.latest_updated_at::timestamptz,
                       now()
                FROM picked p
                JOIN aggregated_videos v ON v.id = p.video_id
                ON CONFLICT (video_id) DO UPDATE SET
                    category_id = EXCLUDED.category_id,
                    latest_updated_at = EXCLUDED.latest_updated_at,
                    updated_at = now()
                """
            ),
            {"video_ids": chunk},
        )
        processed += len(chunk)
    return processed


async def recompute_for_site_remotes(
    db: AsyncSession, site_id: int, remote_ids: list[str]
) -> int:
    """Find videos touched by one site's remote categories, then recompute them."""
    numeric_ids = sorted(
        {int(str(remote_id)) for remote_id in remote_ids if str(remote_id).isdigit()}
    )
    if not numeric_ids:
        return 0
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
    video_ids = [int(row[0]) for row in rows]
    return await recompute_video_categories(db, video_ids)


async def rebuild_all(db: AsyncSession) -> int:
    """Full projection rebuild from facts; does not touch the legacy column."""
    await sync_source_remote_ids(db)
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
                   v.latest_updated_at::timestamptz,
                   now()
            FROM picked p
            JOIN aggregated_videos v ON v.id = p.video_id
            ON CONFLICT (video_id) DO UPDATE SET
                category_id = EXCLUDED.category_id,
                latest_updated_at = EXCLUDED.latest_updated_at,
                updated_at = now()
            """
        )
    )
    return int(result.rowcount or 0)
