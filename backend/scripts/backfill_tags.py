"""回填资源站标签到 video_cache.tags。

只更新已存在的缓存行，不插入、不改其它字段。用法：
    python scripts/backfill_tags.py --site-name 金鹰点播 --max-pages 20
    python scripts/backfill_tags.py --all-tag-sites --rps 4
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, text  # noqa: E402

from app.db import async_session_factory, engine  # noqa: E402
from app.models import Site  # noqa: E402
from app.services.sources.tags import clean_tags  # noqa: E402

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


async def backfill_site(
    site: Site,
    *,
    max_pages: int,
    rps: float,
    dry_run: bool,
    start_page: int = 1,
) -> tuple[int, int, int | None]:
    base = site.base_url.rstrip("/") + "/"
    updated = 0
    scanned = 0
    cursor_path = (
        Path(__file__).resolve().parents[2] / ".tmp" / f"backfill_tags_{site.id}.json"
    )
    if start_page <= 0:
        try:
            cursor = json.loads(cursor_path.read_text(encoding="utf-8"))
            page = max(int(cursor.get("next_page", 1)), 1)
            print(f"  从游标续跑 page={page}")
        except (OSError, ValueError, TypeError):
            page = 1
    else:
        page = max(start_page, 1)
    failures = 0
    async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
        while max_pages <= 0 or page <= max_pages:
            started = time.perf_counter()
            try:
                response = await client.get(
                    base,
                    params={"ac": "videolist", "pg": page},
                    headers={"User-Agent": UA, "Referer": base},
                )
                payload = response.json()
            except Exception as exc:  # noqa: BLE001
                failures += 1
                if failures < 3:
                    await asyncio.sleep(2 * failures)
                    continue
                print(f"  page {page} 连续失败: {type(exc).__name__}")
                return scanned, updated, page
            failures = 0
            items = payload.get("list") or []
            if not items:
                cursor_path.unlink(missing_ok=True)
                break

            rows = []
            for item in items:
                original_id = item.get("vod_id") or item.get("id")
                if original_id is None:
                    continue
                tags = clean_tags(item.get("vod_tag"), item.get("vod_class"))
                if tags:
                    rows.append(
                        {
                            "site_id": site.id,
                            "original_id": str(original_id),
                            "tags": tags,
                        }
                    )
            scanned += len(items)
            if rows and not dry_run:
                async with async_session_factory() as db:
                    await db.execute(
                        text(
                            "UPDATE video_cache SET tags = :tags "
                            "WHERE site_id = :site_id AND original_id = :original_id"
                        ),
                        rows,
                    )
                    await db.commit()
                updated += len(rows)

            if not dry_run:
                cursor_path.parent.mkdir(parents=True, exist_ok=True)
                cursor_path.write_text(
                    json.dumps({"next_page": page + 1}, ensure_ascii=False),
                    encoding="utf-8",
                )
            if page % 20 == 0:
                print(
                    f"  page={page} scanned={scanned} tagged={updated} "
                    f"elapsed={time.perf_counter() - started:.1f}s"
                )
            page += 1
            delay = 1.0 / max(rps, 0.1) - (time.perf_counter() - started)
            if delay > 0:
                await asyncio.sleep(delay)
    return scanned, updated, None


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--site-id", type=int, action="append", default=[])
    parser.add_argument("--site-name", action="append", default=[])
    parser.add_argument("--all-tag-sites", action="store_true")
    parser.add_argument("--max-pages", type=int, default=0)
    parser.add_argument("--start-page", type=int, default=0)
    parser.add_argument("--rps", type=float, default=4.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    async with async_session_factory() as db:
        stmt = select(Site)
        if args.site_id:
            stmt = stmt.where(Site.id.in_(args.site_id))
        elif args.site_name:
            stmt = stmt.where(Site.name.in_(args.site_name))
        elif args.all_tag_sites:
            stmt = stmt.where(
                Site.name.in_(["🎬金鹰点播", "🎬U酷影视", "🎬360 资源"])
            )
        else:
            parser.error("请指定 --site-id / --site-name / --all-tag-sites")
        sites = (await db.execute(stmt)).scalars().all()

    print(f"目标站点: {[site.name for site in sites]}")
    failed = False
    for site in sites:
        print(f"== {site.name} ({site.base_url})")
        scanned, updated, failed_page = await backfill_site(
            site,
            max_pages=args.max_pages,
            rps=args.rps,
            dry_run=args.dry_run,
            start_page=args.start_page,
        )
        print(f"   完成: scanned={scanned} tagged={updated}")
        if failed_page is not None:
            failed = True
            print(f"   中断于 page={failed_page}，可用 --start-page {failed_page} 续跑")
    await engine.dispose()
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
