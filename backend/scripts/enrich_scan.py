"""按 id 顺序扫描库内视频并请求 TMDB 补全（可中断、可续跑）。

用法（在 backend/ 目录下）：
    python scripts/enrich_scan.py --dry-run
    python scripts/enrich_scan.py --limit 2000 --min-sources 2 --rps 3
    python scripts/enrich_scan.py --after-id 123456 --limit 2000

说明：
- 与线上服务共用同一套匹配/限速/落库逻辑，但跑在独立进程；
- 默认 3 rps，避免和正在运行的服务叠加过高；
- 分类只有体育/成人/短剧等噪声、已匹配、来源数不足的对象直接跳过；
- Ctrl+C 中断后，用输出里的 --after-id 继续。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections import Counter

from app.config import settings
from app.db import async_session_factory, init_db
from app.services.enrichment.client import TmdbAuthError, TmdbClient, TmdbUnavailable
from app.services.enrichment.service import (
    count_candidates,
    enrich_video,
    scan_candidates,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="扫描库内视频并补全 TMDB 元数据")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少部（0 = 全部）")
    parser.add_argument("--batch", type=int, default=200, help="每批读取条数")
    parser.add_argument("--after-id", type=int, default=0, help="从哪个聚合 id 之后开始")
    parser.add_argument("--min-sources", type=int, default=1, help="只处理来源数 ≥ N 的片")
    parser.add_argument("--rps", type=float, default=3.0, help="每秒请求上限")
    parser.add_argument("--dry-run", action="store_true", help="只统计候选，不发请求")
    return parser.parse_args()


def _print_progress(
    processed: int,
    stats: Counter,
    started: float,
    last_id: int,
) -> None:
    elapsed = max(time.monotonic() - started, 0.001)
    rate = processed / elapsed
    print(
        f"[{processed}] id={last_id} 命中={stats['matched']} 未命中={stats['missed']} "
        f"跳过={stats['skipped']} 已存在={stats['cached']} 异常={stats['error']} "
        f"{rate:.1f} 部/秒",
        flush=True,
    )


async def main() -> int:
    args = parse_args()
    if not settings.tmdb_api_key:
        print("缺少 TMDB_API_KEY：请先在 backend/.env 配置。")
        return 2

    await init_db()
    async with async_session_factory() as db:
        total = await count_candidates(db, min_sources=args.min_sources)
    print(
        f"候选 {total:,} 部（min_sources={args.min_sources}, after_id={args.after_id}）",
        flush=True,
    )
    if args.dry_run:
        return 0
    if total == 0:
        return 0

    client = TmdbClient(
        settings.tmdb_api_key, settings.tmdb_api_base, rps=args.rps
    )
    await client.start()

    stats: Counter = Counter()
    processed = 0
    cursor = args.after_id
    started = time.monotonic()

    try:
        while True:
            remaining = args.limit - processed if args.limit else args.batch
            batch_size = min(args.batch, remaining) if remaining else args.batch
            if batch_size <= 0:
                break

            async with async_session_factory() as db:
                rows = await scan_candidates(
                    db,
                    after_id=cursor,
                    limit=batch_size,
                    min_sources=args.min_sources,
                )
            if not rows:
                break

            for video_id, norm, year, title in rows:
                status = ""
                for attempt in range(2):
                    try:
                        status = await enrich_video(video_id, norm, year, title, client)
                        break
                    except TmdbAuthError:
                        print("TMDB 密钥无效，扫描停止。", flush=True)
                        return 3
                    except TmdbUnavailable as exc:
                        if attempt == 0:
                            await asyncio.sleep(15)
                            continue
                        print(
                            f"TMDB 暂不可用（{exc}），已停在 id={video_id}；"
                            f"稍后用 --after-id {video_id} 续跑。",
                            flush=True,
                        )
                        return 4
                    except Exception as exc:  # noqa: BLE001 - 单条失败不终止扫描
                        print(f"id={video_id} 处理失败：{type(exc).__name__}: {exc}", flush=True)
                        status = "error"
                        break

                stats[status] += 1
                processed += 1
                cursor = video_id
                if processed % 10 == 0 or status == "matched":
                    _print_progress(processed, stats, started, cursor)
                if args.limit and processed >= args.limit:
                    break

            if args.limit and processed >= args.limit:
                break
    except KeyboardInterrupt:
        print("\n已中断。", flush=True)
    finally:
        await client.close()

    elapsed = time.monotonic() - started
    print(
        f"\n完成 {processed} 部，用时 {elapsed:.0f}s："
        f"命中 {stats['matched']}、未命中 {stats['missed']}、"
        f"跳过 {stats['skipped']}、已存在 {stats['cached']}、异常 {stats['error']}",
        flush=True,
    )
    if args.limit and processed >= args.limit:
        print(f"已到本轮上限；继续扫描用 --after-id {cursor}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
