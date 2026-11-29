"""REFACTOR-DATA-001 schema and backfill migration.

Run from the backend directory:

    python scripts/refactor_data_001.py --apply

The script is idempotent. It only adds columns/tables/indexes and backfills
new nullable columns; it does not drop old columns. Destructive history cleanup
is opt-in with --clear-history.

Stop the backend before running against a production dataset.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import engine  # noqa: E402

logger = logging.getLogger("refactor_data_001")
SOURCE_BATCH = 50_000


async def _column_exists(conn, table: str, column: str) -> bool:
    return bool(
        (
            await conn.execute(
                text(
                    """
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = :table
                      AND column_name = :column
                    """
                ),
                {"table": table, "column": column},
            )
        ).first()
    )


async def _constraint_exists(conn, table: str, name: str) -> bool:
    return bool(
        (
            await conn.execute(
                text(
                    """
                    SELECT 1
                    FROM information_schema.table_constraints
                    WHERE table_schema = 'public'
                      AND table_name = :table
                      AND constraint_name = :name
                    """
                ),
                {"table": table, "name": name},
            )
        ).first()
    )


async def _add_column(conn, table: str, column: str, ddl_type: str) -> None:
    if await _column_exists(conn, table, column):
        return
    await conn.execute(
        text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl_type}')
    )
    logger.info("added column %s.%s", table, column)


async def _add_fk(conn, table: str, name: str, column: str, ref: str, ondelete: str) -> None:
    if await _constraint_exists(conn, table, name):
        return
    await conn.execute(
        text(
            f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{column}" integer'
        )
    )
    await conn.execute(
        text(
            f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" '
            f'FOREIGN KEY ("{column}") REFERENCES {ref} ON DELETE {ondelete} NOT VALID'
        )
    )
    await conn.execute(
        text(f'ALTER TABLE "{table}" VALIDATE CONSTRAINT "{name}"')
    )
    logger.info("added FK %s.%s", table, name)


async def preflight() -> None:
    async with engine.connect() as conn:
        duplicates = (
            await conn.execute(
                text(
                    """
                    SELECT name, count(*)
                    FROM system_categories
                    WHERE parent_id IS NOT NULL
                    GROUP BY name
                    HAVING count(*) > 1
                    """
                )
            )
        ).all()
        if duplicates:
            raise SystemExit(
                "small category names are not globally unique: "
                + ", ".join(f"{row[0]}={row[1]}" for row in duplicates)
            )

        bad_ts = (
            await conn.execute(
                text(
                    """
                    SELECT count(*)
                    FROM aggregated_videos
                    WHERE latest_updated_at IS NOT NULL
                      AND latest_updated_at <> ''
                      AND latest_updated_at !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
                    """
                )
            )
        ).scalar_one()
        logger.info("preflight: %s invalid timestamp prefixes (will map to NULL)", bad_ts)


async def apply_schema() -> None:
    async with engine.begin() as conn:
        # Stable site identity; URL is deliberately not part of identity.
        await _add_column(conn, "sites", "uid", "varchar(36)")
        await conn.execute(
            text("UPDATE sites SET uid = gen_random_uuid()::text WHERE uid IS NULL")
        )
        await conn.execute(
            text("ALTER TABLE sites ALTER COLUMN uid SET DEFAULT gen_random_uuid()::text")
        )
        await conn.execute(text("ALTER TABLE sites ALTER COLUMN uid SET NOT NULL"))
        await conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS uix_sites_uid ON sites (uid)")
        )

        # Remote-category identity links use the existing integer surrogate key.
        await _add_column(conn, "site_category_links", "remote_category_id", "integer")
        await _add_column(conn, "aggregated_sources", "remote_category_id", "integer")
        await _add_column(
            conn, "site_remote_categories", "source_count", "integer NOT NULL DEFAULT 0"
        )

        # Historical user records are allowed to be cleared; add the canonical
        # video references for future rows without backfilling old rows.
        await _add_column(conn, "favorites", "video_id", "integer")
        await _add_column(conn, "play_progress", "video_id", "integer")
        await _add_column(conn, "download_tasks", "video_id", "integer")

        # Sparse projection: only categorized videos have a row.
        await conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS video_categories (
                    video_id integer PRIMARY KEY
                        REFERENCES aggregated_videos(id) ON DELETE CASCADE,
                    category_id integer NOT NULL
                        REFERENCES system_categories(id) ON DELETE CASCADE,
                    latest_updated_at timestamptz NULL,
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_video_categories_list "
                "ON video_categories (category_id, latest_updated_at, video_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_video_categories_list_desc "
                "ON video_categories "
                "(category_id, latest_updated_at DESC NULLS LAST, video_id DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS hidden_videos ("
                "video_id integer PRIMARY KEY "
                "REFERENCES aggregated_videos(id) ON DELETE CASCADE"
                ")"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_video_categories_updated "
                "ON video_categories (updated_at)"
            )
        )
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uix_system_category_small_name "
                "ON system_categories (name) WHERE parent_id IS NOT NULL"
            )
        )
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uix_site_category_link_remote "
                "ON site_category_links (remote_category_id) "
                "WHERE remote_category_id IS NOT NULL"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_site_category_links_remote_category "
                "ON site_category_links (remote_category_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_aggregated_sources_remote_category "
                "ON aggregated_sources (remote_category_id, aggregated_video_id)"
            )
        )
        logger.info("schema applied")


async def backfill_links() -> None:
    async with engine.begin() as conn:
        result = await conn.execute(
            text(
                """
                UPDATE site_category_links l
                SET remote_category_id = rc.id
                FROM site_remote_categories rc
                WHERE l.remote_category_id IS NULL
                  AND l.site_id = rc.site_id
                  AND l.remote_id = rc.remote_id
                """
            )
        )
        logger.info("site_category_links remote ids: %s", result.rowcount)
        unmatched = (
            await conn.execute(
                text(
                    """
                    SELECT count(*)
                    FROM site_category_links
                    WHERE remote_category_id IS NULL
                    """
                )
            )
        ).scalar_one()
        logger.info("site_category_links without snapshot match: %s", unmatched)


async def backfill_sources() -> None:
    async with engine.connect() as conn:
        bounds = (
            await conn.execute(
                text("SELECT min(id), max(id) FROM aggregated_sources")
            )
        ).first()
    if not bounds or bounds[0] is None:
        logger.info("aggregated_sources empty")
        return

    lo, hi = int(bounds[0]), int(bounds[1])
    total = 0
    while lo <= hi:
        batch_hi = min(lo + SOURCE_BATCH - 1, hi)
        async with engine.begin() as conn:
            result = await conn.execute(
                text(
                    """
                    UPDATE aggregated_sources s
                    SET remote_category_id = rc.id
                    FROM site_remote_categories rc
                    WHERE s.id BETWEEN :lo AND :hi
                      AND s.remote_category_id IS NULL
                      AND s.type_id IS NOT NULL
                      AND rc.site_id = s.site_id
                      AND rc.remote_id = s.type_id::text
                    """
                ),
                {"lo": lo, "hi": batch_hi},
            )
            total += int(result.rowcount or 0)
        logger.info("source batch %s-%s: +%s (total %s)", lo, batch_hi, result.rowcount, total)
        lo = batch_hi + 1
    logger.info("aggregated_sources remote ids: %s", total)


async def backfill_remote_counts() -> None:
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE site_remote_categories SET source_count = 0"))
        result = await conn.execute(
            text(
                """
                UPDATE site_remote_categories rc
                SET source_count = c.cnt
                FROM (
                    SELECT site_id, type_id, count(*) AS cnt
                    FROM aggregated_sources
                    WHERE type_id IS NOT NULL
                    GROUP BY site_id, type_id
                ) c
                WHERE rc.site_id = c.site_id
                  AND rc.remote_id = c.type_id::text
                """
            )
        )
        logger.info("remote source counts: %s rows", result.rowcount)


async def backfill_projection() -> None:
    async with engine.begin() as conn:
        # Safe cast avoids one malformed legacy string aborting the whole backfill.
        await conn.execute(
            text(
                """
                CREATE OR REPLACE FUNCTION refactor_safe_timestamptz(v text)
                RETURNS timestamptz
                LANGUAGE plpgsql
                IMMUTABLE
                AS $$
                BEGIN
                    IF v IS NULL OR v = '' THEN
                        RETURN NULL;
                    END IF;
                    RETURN v::timestamptz;
                EXCEPTION WHEN others THEN
                    RETURN NULL;
                END;
                $$
                """
            )
        )
        result = await conn.execute(
            text(
                """
                INSERT INTO video_categories
                    (video_id, category_id, latest_updated_at, updated_at)
                SELECT v.id,
                       sc.id,
                       refactor_safe_timestamptz(v.latest_updated_at),
                       now()
                FROM aggregated_videos v
                JOIN system_categories sc
                  ON sc.name = v.system_category
                 AND sc.parent_id IS NOT NULL
                WHERE v.system_category IS NOT NULL
                ON CONFLICT (video_id) DO UPDATE SET
                    category_id = EXCLUDED.category_id,
                    latest_updated_at = EXCLUDED.latest_updated_at,
                    updated_at = now()
                """
            )
        )
        logger.info("video_categories backfill: %s rows", result.rowcount)
        await conn.execute(text("DROP FUNCTION IF EXISTS refactor_safe_timestamptz(text)"))

        # Remove stale projection rows on re-runs where the legacy category no longer maps.
        await conn.execute(
            text(
                """
                DELETE FROM video_categories vc
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM aggregated_videos v
                    JOIN system_categories sc
                      ON sc.name = v.system_category
                     AND sc.parent_id IS NOT NULL
                    WHERE v.id = vc.video_id
                      AND sc.id = vc.category_id
                )
                """
            )
        )


async def add_foreign_keys() -> None:
    async with engine.begin() as conn:
        await _add_fk(
            conn,
            "site_category_links",
            "fk_site_category_links_remote",
            "remote_category_id",
            "site_remote_categories(id)",
            "CASCADE",
        )
        await _add_fk(
            conn,
            "aggregated_sources",
            "fk_aggregated_sources_remote",
            "remote_category_id",
            "site_remote_categories(id)",
            "SET NULL",
        )
        await _add_fk(
            conn,
            "favorites",
            "fk_favorites_video",
            "video_id",
            "aggregated_videos(id)",
            "CASCADE",
        )
        await _add_fk(
            conn,
            "play_progress",
            "fk_play_progress_video",
            "video_id",
            "aggregated_videos(id)",
            "CASCADE",
        )
        await _add_fk(
            conn,
            "download_tasks",
            "fk_download_tasks_video",
            "video_id",
            "aggregated_videos(id)",
            "SET NULL",
        )


async def clear_history() -> None:
    async with engine.begin() as conn:
        for table in ("favorites", "play_progress", "playback_events"):
            result = await conn.execute(text(f'DELETE FROM "{table}"'))
            logger.info("cleared %s: %s rows", table, result.rowcount)
        result = await conn.execute(
            text(
                """
                DELETE FROM download_tasks
                WHERE status NOT IN ('queued', 'downloading', 'paused')
                """
            )
        )
        logger.info("cleared terminal download_tasks: %s rows", result.rowcount)


async def verify() -> None:
    async with engine.connect() as conn:
        checks = {
            "small category duplicate names": """
                SELECT count(*) FROM (
                    SELECT name FROM system_categories
                    WHERE parent_id IS NOT NULL
                    GROUP BY name HAVING count(*) > 1
                ) x
            """,
            "links without remote_category_id": """
                SELECT count(*) FROM site_category_links WHERE remote_category_id IS NULL
            """,
            "sources without remote_category_id": """
                SELECT count(*) FROM aggregated_sources WHERE remote_category_id IS NULL
            """,
            "projection rows": "SELECT count(*) FROM video_categories",
            "projection category mismatch": """
                SELECT count(*)
                FROM video_categories vc
                JOIN aggregated_videos v ON v.id = vc.video_id
                JOIN system_categories sc ON sc.id = vc.category_id
                WHERE v.system_category IS DISTINCT FROM sc.name
            """,
            "legacy category names without small category": """
                SELECT count(*)
                FROM aggregated_videos v
                LEFT JOIN system_categories sc
                  ON sc.name = v.system_category
                 AND sc.parent_id IS NOT NULL
                WHERE v.system_category IS NOT NULL AND sc.id IS NULL
            """,
        }
        for name, sql in checks.items():
            value = (await conn.execute(text(sql))).scalar_one()
            logger.info("verify %s = %s", name, value)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write schema/backfill")
    parser.add_argument(
        "--clear-history",
        action="store_true",
        help="delete authorized historical favorites/progress/telemetry/terminal downloads",
    )
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not args.apply and not args.verify_only:
        print("Dry run. Re-run with --apply to write schema and backfill.")
        await preflight()
        await engine.dispose()
        return

    await preflight()
    if not args.verify_only:
        await apply_schema()
        await backfill_links()
        await backfill_sources()
        await backfill_remote_counts()
        await backfill_projection()
        await add_foreign_keys()
        from app.db import async_session_factory
        from app.services.catalog.video_category_projection import ensure_projection_trigger

        async with async_session_factory() as db:
            await ensure_projection_trigger(db)
        if args.clear_history:
            await clear_history()
    await verify()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
