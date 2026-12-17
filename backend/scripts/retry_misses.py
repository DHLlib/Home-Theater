"""只重试「值得重试」的 TMDB 未命中。

筛选口径：
- 有年份（可用 --include-yearless 放开）
- 来源数 >= --min-sources（默认 2）
- 标题不像解说/预告/合集/分集
- 当前没有已匹配的 TMDB 记录（仍处于未命中状态）

用法：
    python scripts/retry_misses.py --dry-run
    python scripts/retry_misses.py --limit 500 --min-sources 2 --rps 10
    python scripts/retry_misses.py --after-id 123456 --limit 2000
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import String, cast, exists, func, not_, select  # noqa: E402

from app.config import settings  # noqa: E402
from app.db import async_session_factory, engine  # noqa: E402
from app.models import (  # noqa: E402
    AggregatedVideoV3,
    VideoEnrichmentMiss,
    VideoExternalId,
)
from app.services.enrichment.client import TmdbClient  # noqa: E402
from app.services.enrichment.service import enrich_video  # noqa: E402

BAD_TITLE_PATTERN = (
    "解说|预告|花絮|幕后|特辑|合集|盘点|混剪|更新至|"
    "第[0-9]+[集季]|抢先|枪版|TS版|HDTC|片段|完整版"
)


def work_key_expr():
    return func.concat(
        AggregatedVideoV3.norm_title,
        chr(31),
        func.coalesce(cast(AggregatedVideoV3.year, String), ""),
    )


def build_query(args):
    key = work_key_expr()
    matched = exists().where(
        VideoExternalId.provider == "tmdb",
        VideoExternalId.work_key == key,
    )
    conditions = [
        VideoEnrichmentMiss.provider == "tmdb",
        VideoEnrichmentMiss.work_key == key,
        not_(matched),
        AggregatedVideoV3.source_count >= args.min_sources,
        AggregatedVideoV3.title.op("!~")(BAD_TITLE_PATTERN),
        AggregatedVideoV3.id > args.after_id,
    ]
    if not args.include_yearless:
        conditions.append(AggregatedVideoV3.year.is_not(None))
    if args.max_attempts > 0:
        conditions.append(VideoEnrichmentMiss.attempts <= args.max_attempts)
    if args.latin_only:
        conditions.append(AggregatedVideoV3.title.op("~")("[A-Za-z]"))
    if args.title_regex:
        conditions.append(AggregatedVideoV3.title.op("~")(args.title_regex))
    if args.max_year > 0:
        conditions.append(AggregatedVideoV3.year <= args.max_year)
    stmt = (
        select(
            AggregatedVideoV3.id,
            AggregatedVideoV3.title,
            AggregatedVideoV3.norm_title,
            AggregatedVideoV3.year,
            AggregatedVideoV3.source_count,
        )
        .join(VideoEnrichmentMiss, VideoEnrichmentMiss.work_key == key)
        .where(*conditions)
        .order_by(AggregatedVideoV3.source_count.desc(), AggregatedVideoV3.id)
    )
    if args.limit > 0:
        stmt = stmt.limit(args.limit)
    return stmt


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--min-sources", type=int, default=5)
    parser.add_argument("--max-attempts", type=int, default=0)
    parser.add_argument("--include-yearless", action="store_true")
    parser.add_argument("--latin-only", action="store_true")
    parser.add_argument("--max-year", type=int, default=0)
    parser.add_argument("--title-regex", default="")
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--rps", type=float, default=10.0)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    async with async_session_factory() as db:
        rows = (await db.execute(build_query(args))).all()

    print(f"候选 {len(rows)} 条")
    if args.dry_run:
        for video_id, title, _norm, year, source_count in rows[:20]:
            print(f"  {video_id} {title} ({year}) 来源 {source_count}")
        await engine.dispose()
        return

    if not rows:
        print("没有需要重试的未命中")
        await engine.dispose()
        return
    if len(rows) > 5000 and not args.force:
        raise SystemExit(
            f"候选 {len(rows)} 条；实测这类未命中重试命中率 <1%，"
            "确认要跑请加 --force"
        )
    if not settings.tmdb_api_key:
        raise SystemExit("缺少 TMDB_API_KEY")

    client = TmdbClient(
        settings.tmdb_api_key,
        settings.tmdb_api_base,
        rps=args.rps,
    )
    await client.start()
    semaphore = asyncio.Semaphore(max(args.concurrency, 1))
    stats = {"matched": 0, "missed": 0, "skipped": 0, "cached": 0, "error": 0}
    started = time.perf_counter()

    async def retry_one(row) -> None:
        video_id, title, norm, year, _source_count = row
        async with semaphore:
            try:
                # 手动重试绕过自动未命中策略，候选范围由本脚本参数控制。
                status = await enrich_video(
                    video_id,
                    norm,
                    year,
                    title,
                    client,
                    respect_policy=False,
                )
            except Exception as exc:  # noqa: BLE001
                stats["error"] += 1
                print(f"  {video_id} 失败: {type(exc).__name__}")
                return
            stats[status] = stats.get(status, 0) + 1

    try:
        batch_size = 200
        for start in range(0, len(rows), batch_size):
            batch = rows[start : start + batch_size]
            await asyncio.gather(*(retry_one(row) for row in batch))
            done = min(start + batch_size, len(rows))
            elapsed = time.perf_counter() - started
            print(
                f"  {done}/{len(rows)} 已用 {elapsed:.0f}s "
                f"命中 {stats['matched']} 未命中 {stats['missed']} "
                f"跳过 {stats['skipped']} 错误 {stats['error']}"
            )
    finally:
        await client.close()
        await engine.dispose()
    print(
        f"完成: 候选 {len(rows)} 命中 {stats['matched']} 未命中 {stats['missed']} "
        f"跳过 {stats['skipped']} 缓存 {stats['cached']} 错误 {stats['error']} "
        f"耗时 {time.perf_counter() - started:.0f}s"
    )


if __name__ == "__main__":
    asyncio.run(main())
