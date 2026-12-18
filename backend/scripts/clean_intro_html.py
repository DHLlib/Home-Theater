"""一次性清洗已有库中简介字段的 HTML 标记。

只处理历史数据，不由应用启动或 schema 迁移自动执行；抓取链路的入库清洗
在应用代码里独立完成。可重复执行，只更新确实带 HTML/实体标记的行。
video_cache 索引较多，历史数据量大时更新会较慢，建议停服或在维护窗口运行。

用法（在任意目录执行都可以）：
    backend\\.venv\\Scripts\\python.exe backend\\scripts\\clean_intro_html.py --dry-run
    backend\\.venv\\Scripts\\python.exe backend\\scripts\\clean_intro_html.py
    backend\\.venv\\Scripts\\python.exe backend\\scripts\\clean_intro_html.py --batch-size 2000
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import text  # noqa: E402

from app.services.shared.text_clean import clean_html_text  # noqa: E402

INTRO_TABLES = ("video_cache", "video_meta_external")
INTRO_MARKUP_PATTERN = (
    r"<[A-Za-z/][^>]*>"
    r"|<[A-Za-z/][^<>]*$"
    r"|&(?:[A-Za-z][A-Za-z0-9]*|#[0-9]+|#x[0-9A-Fa-f]+);"
    r"|&[A-Za-z][A-Za-z0-9]*$"
    r"|&[A-Za-z][A-Za-z0-9]*;(?:[A-Za-z][A-Za-z0-9]*;?)+$"
)


async def count_intro_markup(db_factory: Any = None) -> dict[str, int]:
    """统计按当前清洗函数实际会变化的简介行数，不修改数据。"""
    if db_factory is None:
        from app.db import async_session_factory as db_factory

    counts: dict[str, int] = {}
    async with db_factory() as db:
        for table in INTRO_TABLES:
            count = 0
            last_id = 0
            while True:
                rows = (
                    await db.execute(
                        text(
                            f"SELECT id, intro FROM {table} "
                            "WHERE id > :last_id AND intro IS NOT NULL "
                            "AND intro ~ :pattern "
                            "ORDER BY id LIMIT 2000"
                        ),
                        {
                            "last_id": last_id,
                            "pattern": INTRO_MARKUP_PATTERN,
                        },
                    )
                ).all()
                if not rows:
                    break
                count += sum(
                    1
                    for _, intro in rows
                    if clean_html_text(intro) != intro
                )
                last_id = rows[-1][0]
            counts[table] = count
    return counts


async def clean_stored_intros(
    *,
    batch_size: int = 1000,
    db_factory: Any = None,
    on_progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, dict[str, int]]:
    """批量清洗已有 intro 字段；可重复执行，只更新确实带标记的行。

    不修改 cached_at，也不会登记聚合待办（聚合中间表不存 intro）。
    """
    if db_factory is None:
        from app.db import async_session_factory as db_factory

    batch_size = max(1, batch_size)
    stats: dict[str, dict[str, int]] = {}
    for table in INTRO_TABLES:
        processed = 0
        changed = 0
        last_id = 0
        while True:
            async with db_factory() as db:
                rows = (
                    await db.execute(
                        text(
                            f"SELECT id, intro FROM {table} "
                            "WHERE id > :last_id AND intro IS NOT NULL "
                            "AND intro ~ :pattern "
                            "ORDER BY id LIMIT :limit"
                        ),
                        {
                            "last_id": last_id,
                            "pattern": INTRO_MARKUP_PATTERN,
                            "limit": batch_size,
                        },
                    )
                ).all()
                if not rows:
                    break
                updates = []
                for row_id, intro in rows:
                    cleaned = clean_html_text(intro)
                    if cleaned != intro:
                        updates.append(
                            {"row_id": row_id, "clean_intro": cleaned}
                        )
                if updates:
                    await db.execute(
                        text(
                            f"UPDATE {table} AS v "
                            "SET intro = u.clean_intro "
                            "FROM unnest("
                            "CAST(:row_ids AS integer[]), "
                            "CAST(:clean_intros AS text[])"
                            ") AS u(row_id, clean_intro) "
                            "WHERE v.id = u.row_id"
                        ),
                        {
                            "row_ids": [row["row_id"] for row in updates],
                            "clean_intros": [
                                row["clean_intro"] for row in updates
                            ],
                        },
                    )
                    changed += len(updates)
                last_id = rows[-1][0]
                processed += len(rows)
                await db.commit()
            if on_progress is not None:
                on_progress(table, processed, changed)
        stats[table] = {"processed": processed, "changed": changed}
    return stats


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="一次性清洗已有视频简介中的 HTML 标记"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只统计仍含标记的行数，不写库",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=1000,
        help="每批读取/更新的行数（默认 1000）",
    )
    args = parser.parse_args()

    # app.config 的 .env 按当前工作目录解析；CLI 运行前切到 backend。
    os.chdir(BACKEND_DIR)
    from app.db import engine
    try:
        print("正在统计仍含标记的简介...", flush=True)
        counts = await count_intro_markup()
        print(
            "当前仍含标记的简介: "
            + ", ".join(f"{table}={count}" for table, count in counts.items()),
            flush=True,
        )
        if args.dry_run:
            return 0

        print(
            f"开始清洗（batch_size={max(1, args.batch_size)}）；"
            "只更新带 HTML/实体标记的行...",
            flush=True,
        )

        def progress(table: str, processed: int, changed: int) -> None:
            print(
                f"[{time.strftime('%H:%M:%S')}] {table}: "
                f"processed={processed} changed={changed}",
                flush=True,
            )

        stats = await clean_stored_intros(
            batch_size=args.batch_size,
            on_progress=progress,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] 清洗失败: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()

    for table, result in stats.items():
        print(
            f"完成 {table}: processed={result['processed']} "
            f"changed={result['changed']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
