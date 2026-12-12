"""回填 TMDB credits（person ID）到已补全的元数据。

用法：
    python scripts/backfill_credits.py --dry-run
    python scripts/backfill_credits.py --limit 20000 --rps 10
    python scripts/backfill_credits.py --order id --after-id 50000 --limit 20000
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, text  # noqa: E402

from app.config import settings  # noqa: E402
from app.db import async_session_factory, engine  # noqa: E402
from app.models import VideoMetaExternal  # noqa: E402
from app.services.enrichment.client import TmdbClient  # noqa: E402


def parse_credits(details: dict) -> dict:
    credits = details.get("credits") or {}
    cast_rows = [row for row in (credits.get("cast") or []) if row.get("id")][:12]
    director_rows = [
        row
        for row in (credits.get("crew") or [])
        if row.get("job") == "Director" and row.get("id")
    ][:4]
    return {
        "cast_ids": [str(row["id"]) for row in cast_rows] or None,
        "cast_names": [row.get("name") or "" for row in cast_rows] or None,
        "director_ids": [str(row["id"]) for row in director_rows] or None,
        "director_names": [row.get("name") or "" for row in director_rows] or None,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--order", choices=("popularity", "id"), default="popularity")
    parser.add_argument("--rps", type=float, default=10.0)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()

    async with async_session_factory() as db:
        stmt = (
            select(
                VideoMetaExternal.id,
                VideoMetaExternal.external_id,
                VideoMetaExternal.media_type,
            )
            .where(
                VideoMetaExternal.provider == "tmdb",
                VideoMetaExternal.cast_ids.is_(None),
                VideoMetaExternal.external_id != "",
            )
            .where(VideoMetaExternal.id > args.after_id)
        )
        if args.order == "popularity":
            stmt = stmt.order_by(VideoMetaExternal.popularity.desc().nullslast())
        else:
            stmt = stmt.order_by(VideoMetaExternal.id)
        if args.limit > 0:
            stmt = stmt.limit(args.limit)
        rows = (await db.execute(stmt)).all()

    print(f"待回填 {len(rows)} 条（order={args.order}）")
    if args.dry_run or not rows:
        await engine.dispose()
        return

    client = TmdbClient(settings.tmdb_api_key, settings.tmdb_api_base, rps=args.rps)
    await client.start()
    semaphore = asyncio.Semaphore(max(1, args.concurrency))
    stats = {"ok": 0, "empty": 0, "error": 0}
    started = time.perf_counter()

    async def fill(meta_id: int, tmdb_id: str, media_type: str) -> dict | None:
        async with semaphore:
            try:
                details = await client.details(media_type, tmdb_id)
            except Exception:  # noqa: BLE001
                stats["error"] += 1
                return None
        values = parse_credits(details)
        if not values["cast_ids"] and not values["director_ids"]:
            stats["empty"] += 1
            return None
        return {"b_id": meta_id, **values}

    try:
        batch_size = max(20, args.batch_size)
        for start in range(0, len(rows), batch_size):
            batch = rows[start : start + batch_size]
            results = await asyncio.gather(
                *(fill(meta_id, tmdb_id, media_type) for meta_id, tmdb_id, media_type in batch)
            )
            updates = [row for row in results if row]
            if updates:
                async with async_session_factory() as db:
                    await db.execute(
                        text(
                            "UPDATE video_meta_external SET "
                            "cast_ids=:cast_ids, cast_names=:cast_names, "
                            "director_ids=:director_ids, "
                            "director_names=:director_names WHERE id=:b_id"
                        ),
                        updates,
                    )
                    await db.commit()
                stats["ok"] += len(updates)
            done = min(start + batch_size, len(rows))
            print(
                f"  {done}/{len(rows)} ok={stats['ok']} empty={stats['empty']} "
                f"error={stats['error']} elapsed={time.perf_counter() - started:.0f}s"
            )
    finally:
        await client.close()
        await engine.dispose()
    print(
        f"完成: ok={stats['ok']} empty={stats['empty']} error={stats['error']} "
        f"耗时 {time.perf_counter() - started:.0f}s"
    )


if __name__ == "__main__":
    asyncio.run(main())
