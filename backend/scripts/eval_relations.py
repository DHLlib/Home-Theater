"""对比相关性结果：关掉本地标签 vs 当前权重。

用法：
    python scripts/eval_relations.py --ids 64647 214129 1997 229418
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

import app.services.discovery.relations as rel  # noqa: E402
from app.db import async_session_factory, engine  # noqa: E402
from app.models import AggregatedVideoV3  # noqa: E402

DEFAULT_TITLES = ["流浪地球", "沙丘", "欢迎来龙餐馆", "灵魂摆渡", "庆余年", "甄嬛传"]


async def resolve_ids(db, titles: list[str]) -> list[tuple[int, str]]:
    resolved: list[tuple[int, str]] = []
    for title in titles:
        row = (
            await db.execute(
                select(AggregatedVideoV3.id, AggregatedVideoV3.title)
                .where(AggregatedVideoV3.title.like(f"%{title}%"))
                .order_by(AggregatedVideoV3.source_count.desc())
                .limit(1)
            )
        ).first()
        if row:
            resolved.append((row[0], row[1]))
    return resolved


async def dump(db, video_id: int, label: str, limit: int) -> None:
    data = await rel.related_for_video(db, video_id, limit=limit)
    seed = data["seed"]
    print(f"\n--- [{label}] {seed['title']} ({seed['year']}) tags={seed['local_tags']}")
    for node in data["nodes"]:
        shared = (
            node.get("shared_keywords", [])[:2]
            + node.get("shared_tags", [])
            + node.get("shared_people", [])
        )
        print(f"  {node['score']:.3f}  {node['title'][:26]}  {shared}")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ids", type=int, nargs="*", default=[])
    parser.add_argument("--titles", nargs="*", default=DEFAULT_TITLES)
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--without-people", action="store_true")
    args = parser.parse_args()

    base_factor = rel.LOCAL_TAG_FACTOR
    original_tags = rel._local_tags_by_video
    original_people = rel._local_people_by_video

    async def no_tags(*_args, **_kwargs):
        return {}

    async def no_people(*_args, **_kwargs):
        return {}

    modes = [("无本地标签", 0.0, True), ("当前", base_factor, True)]
    if args.without_people:
        modes.append(("关人物", base_factor, False))

    async with async_session_factory() as db:
        seeds = (
            [(video_id, str(video_id)) for video_id in args.ids]
            if args.ids
            else await resolve_ids(db, args.titles)
        )
        for label, factor, people_on in modes:
            rel.LOCAL_TAG_FACTOR = factor
            rel._local_tags_by_video = no_tags if factor == 0 else original_tags
            rel._local_people_by_video = original_people if people_on else no_people
            for video_id, _title in seeds:
                await dump(db, video_id, label, args.limit)
    rel.LOCAL_TAG_FACTOR = base_factor
    rel._local_tags_by_video = original_tags
    rel._local_people_by_video = original_people
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
