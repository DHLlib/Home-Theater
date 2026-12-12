"""清理「影视解说 / 预告片 / 花絮」等非正片作品的 TMDB 匹配。

这些是独立视频，不能复用原片的 TMDB 元数据。脚本会：
1. 删除对应 work_key 的 video_external_ids / video_meta_external；
2. 写入 reason=skipped 的未命中记录，避免后续再被重试。

用法：
    python scripts/cleanup_non_work_matches.py --dry-run
    python scripts/cleanup_non_work_matches.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from app.db import async_session_factory, engine  # noqa: E402
from app.services.enrichment.matcher import NON_WORK_TITLE_PATTERN  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    async with async_session_factory() as db:
        works = await db.scalar(
            text(
                "select count(*) from aggregated_videos where title ~ :pat"
            ),
            {"pat": NON_WORK_TITLE_PATTERN},
        )
        external = await db.scalar(
            text(
                "select count(*) from video_external_ids e "
                "join aggregated_videos v "
                "  on e.work_key = v.norm_title || chr(31) || coalesce(v.year::text,'') "
                "where e.provider = 'tmdb' and v.title ~ :pat"
            ),
            {"pat": NON_WORK_TITLE_PATTERN},
        )
        metas = await db.scalar(
            text(
                "select count(*) from video_meta_external m "
                "join aggregated_videos v "
                "  on m.work_key = v.norm_title || chr(31) || coalesce(v.year::text,'') "
                "where m.provider = 'tmdb' and v.title ~ :pat"
            ),
            {"pat": NON_WORK_TITLE_PATTERN},
        )
        print(
            f"非正片作品 {works} 条，已匹配 external={external} meta={metas}"
        )
        if not args.apply:
            print("dry-run，未修改数据；确认后加 --apply")
            await engine.dispose()
            return

        deleted_ext = await db.execute(
            text(
                "delete from video_external_ids e using aggregated_videos v "
                "where e.work_key = v.norm_title || chr(31) || coalesce(v.year::text,'') "
                "  and e.provider = 'tmdb' and v.title ~ :pat"
            ),
            {"pat": NON_WORK_TITLE_PATTERN},
        )
        deleted_meta = await db.execute(
            text(
                "delete from video_meta_external m using aggregated_videos v "
                "where m.work_key = v.norm_title || chr(31) || coalesce(v.year::text,'') "
                "  and m.provider = 'tmdb' and v.title ~ :pat"
            ),
            {"pat": NON_WORK_TITLE_PATTERN},
        )
        await db.execute(
            text(
                "insert into video_enrichment_misses "
                "(video_id, provider, work_key, title, year, reason, attempts, last_attempt_at) "
                "select distinct on (work_key) id, 'tmdb', work_key, title, year, "
                "  'skipped', 1, now() "
                "from ("
                "  select v.id, v.title, v.year, "
                "    v.norm_title || chr(31) || coalesce(v.year::text,'') as work_key "
                "  from aggregated_videos v where v.title ~ :pat"
                ") t "
                "on conflict (provider, work_key) do update set "
                "  reason = 'skipped', video_id = excluded.video_id, "
                "  title = excluded.title, year = excluded.year, "
                "  last_attempt_at = now()"
            ),
            {"pat": NON_WORK_TITLE_PATTERN},
        )
        await db.commit()
        print(
            f"已删除 external={deleted_ext.rowcount} meta={deleted_meta.rowcount}，"
            "并写入 skipped 未命中记录"
        )
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
