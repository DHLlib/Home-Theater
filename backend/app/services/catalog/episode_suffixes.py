"""集数播放串后缀归一化（详情页复用）。

把 feifan 解析为真实 m3u8，360zy 统一为 ffm3u8，与 play.py 保持一致。
解析分享页需要网络请求，因此这里是异步函数；API 层只负责超时预算。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

from app.services.playback.parser import Episode as EpisodeDataclass
from app.services.playback.resolver import resolve_share_page

logger = logging.getLogger(__name__)


async def normalize_episode_suffixes(episodes: list[dict]) -> list[dict]:
    """把 feifan 解析为真实 m3u8，360zy 统一为 ffm3u8，与 play.py 保持一致。"""
    if not episodes:
        return episodes

    has_feifan = any(ep.get("suffix") == "feifan" for ep in episodes)
    has_360zy = any(ep.get("suffix") == "360zy" for ep in episodes)

    if not has_feifan and not has_360zy:
        return episodes

    eps = [
        EpisodeDataclass(ep["ep_name"], ep["url"], ep["suffix"], ep["index"])
        for ep in episodes
    ]

    if has_feifan:
        feifan_indices = [i for i, e in enumerate(eps) if e.suffix == "feifan"]
        resolved = await asyncio.gather(
            *[resolve_share_page(eps[i].url) for i in feifan_indices],
            return_exceptions=True,
        )
        for idx, real_url in zip(feifan_indices, resolved):
            if isinstance(real_url, str) and real_url:
                eps[idx] = replace(eps[idx], url=real_url, suffix="ffm3u8")

    if has_360zy:
        zy_indices = [i for i, e in enumerate(eps) if e.suffix == "360zy"]
        resolved = await asyncio.gather(
            *[resolve_share_page(eps[i].url) for i in zy_indices],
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
