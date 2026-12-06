"""集数播放串后缀归一化（详情页复用）。

把 feifan 解析为真实 m3u8，360zy 统一为 ffm3u8，与 play.py 保持一致。
同一详情的所有来源共享一个客户端；模块级信号量同时限制单详情与跨详情
网络解析扇出，客户端随详情结束或超时取消自动关闭。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

import httpx

from app.constants import DETAIL_EPISODE_RESOLVE_CONCURRENCY
from app.services.playback.parser import Episode as EpisodeDataclass
from app.services.playback.resolver import (
    create_share_resolve_client,
    resolve_share_page,
)

logger = logging.getLogger(__name__)

# 不持有常驻网络资源，只限制进程内解析任务数；比“每详情 4 个”更严格地
# 防止多个详情同时打开时叠加成来源数 × 集数 × 详情数的网络扇出。
_DETAIL_EPISODE_RESOLVE_SEMAPHORE = asyncio.Semaphore(
    DETAIL_EPISODE_RESOLVE_CONCURRENCY
)


def _needs_resolution(episodes: list[dict]) -> bool:
    return any(ep.get("suffix") in {"feifan", "360zy"} for ep in episodes)


async def _resolve_with_limit(url: str, client: httpx.AsyncClient) -> str | None:
    async with _DETAIL_EPISODE_RESOLVE_SEMAPHORE:
        return await resolve_share_page(url, client=client)


async def _normalize_episode_suffixes_with_client(
    episodes: list[dict], client: httpx.AsyncClient
) -> list[dict]:
    eps = [
        EpisodeDataclass(ep["ep_name"], ep["url"], ep["suffix"], ep["index"])
        for ep in episodes
    ]

    feifan_indices = [i for i, e in enumerate(eps) if e.suffix == "feifan"]
    if feifan_indices:
        resolved = await asyncio.gather(
            *[_resolve_with_limit(eps[i].url, client) for i in feifan_indices],
            return_exceptions=True,
        )
        for idx, real_url in zip(feifan_indices, resolved):
            if isinstance(real_url, str) and real_url:
                eps[idx] = replace(eps[idx], url=real_url, suffix="ffm3u8")

    zy_indices = [i for i, e in enumerate(eps) if e.suffix == "360zy"]
    if zy_indices:
        resolved = await asyncio.gather(
            *[_resolve_with_limit(eps[i].url, client) for i in zy_indices],
            return_exceptions=True,
        )
        for idx, real_url in zip(zy_indices, resolved):
            if isinstance(real_url, str) and real_url:
                eps[idx] = replace(eps[idx], url=real_url, suffix="ffm3u8")
            elif isinstance(real_url, Exception):
                logger.warning("360zy_resolve_failed url=%s error=%s", eps[idx].url, real_url)

    for i, e in enumerate(eps):
        if e.suffix == "360zy":
            eps[i] = replace(eps[i], suffix="ffm3u8")

    return [
        {"ep_name": e.ep_name, "url": e.url, "suffix": e.suffix, "index": e.index}
        for e in eps
    ]


async def normalize_episode_suffixes(
    episodes: list[dict], client: httpx.AsyncClient | None = None
) -> list[dict]:
    """归一化单来源集数；独立调用时也至多创建一个共享客户端。"""
    if not episodes or not _needs_resolution(episodes):
        return episodes
    if client is None:
        async with create_share_resolve_client() as owned_client:
            return await _normalize_episode_suffixes_with_client(
                episodes, owned_client
            )
    return await _normalize_episode_suffixes_with_client(episodes, client)


async def normalize_detail_episode_suffixes(sources: list[dict]) -> list[list[dict]]:
    """同一详情的全部来源共用一个客户端和连接池，并保持来源结果顺序。"""
    if not sources:
        return []
    if not any(_needs_resolution(source["episodes"]) for source in sources):
        return [source["episodes"] for source in sources]
    async with create_share_resolve_client() as client:
        return await asyncio.gather(
            *[
                normalize_episode_suffixes(source["episodes"], client=client)
                for source in sources
            ]
        )
