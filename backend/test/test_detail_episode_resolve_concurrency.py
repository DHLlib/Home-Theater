"""详情页分享地址解析的并发、连接复用与回退契约。"""
from __future__ import annotations

import asyncio
from copy import deepcopy

import pytest

from app.api.videos import detail as detail_module
from app.constants import DETAIL_EPISODE_RESOLVE_CONCURRENCY
from app.services.catalog import episode_suffixes


class FakeClient:
    def __init__(self) -> None:
        self.entered = False
        self.exited = False
        self.calls = 0

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *args):
        self.exited = True
        return False


def make_source(site_id: int, count: int, suffix: str = "feifan") -> dict:
    return {
        "episodes": [
            {
                "ep_name": f"第 {index + 1} 集",
                "url": f"https://share.test/{site_id}/{index}",
                "suffix": suffix,
                "index": index,
            }
            for index in range(count)
        ]
    }


@pytest.fixture(autouse=True)
def reset_resolve_semaphore(monkeypatch):
    monkeypatch.setattr(
        episode_suffixes,
        "_DETAIL_EPISODE_RESOLVE_SEMAPHORE",
        asyncio.Semaphore(DETAIL_EPISODE_RESOLVE_CONCURRENCY),
    )


async def test_detail_sources_share_one_client_and_peak_is_bounded(monkeypatch):
    sources = [make_source(site_id, 6) for site_id in (1, 2, 3)]
    created: list[FakeClient] = []
    active = 0
    peak = 0
    calls = 0

    def client_factory():
        client = FakeClient()
        created.append(client)
        return client

    async def fake_resolve(url, client=None):
        nonlocal active, peak, calls
        assert client is created[0]
        client.calls += 1
        calls += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.02)
            return url.replace("share", "media")
        finally:
            active -= 1

    monkeypatch.setattr(episode_suffixes, "create_share_resolve_client", client_factory)
    monkeypatch.setattr(episode_suffixes, "resolve_share_page", fake_resolve)

    normalized = await episode_suffixes.normalize_detail_episode_suffixes(sources)

    assert len(created) == 1
    assert created[0].entered and created[0].exited
    assert calls == 18
    assert created[0].calls == 18
    assert peak == DETAIL_EPISODE_RESOLVE_CONCURRENCY
    assert all(
        episode["suffix"] == "ffm3u8" and "media.test" in episode["url"]
        for episodes in normalized
        for episode in episodes
    )


async def test_resolution_limit_also_applies_across_details(monkeypatch):
    created: list[FakeClient] = []
    active = 0
    peak = 0

    def client_factory():
        client = FakeClient()
        created.append(client)
        return client

    async def fake_resolve(url, client=None):
        nonlocal active, peak
        client.calls += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.02)
            return url
        finally:
            active -= 1

    monkeypatch.setattr(episode_suffixes, "create_share_resolve_client", client_factory)
    monkeypatch.setattr(episode_suffixes, "resolve_share_page", fake_resolve)

    await asyncio.gather(
        episode_suffixes.normalize_detail_episode_suffixes([make_source(1, 8)]),
        episode_suffixes.normalize_detail_episode_suffixes([make_source(2, 8)]),
    )

    assert len(created) == 2
    assert sorted(client.calls for client in created) == [8, 8]
    assert peak <= DETAIL_EPISODE_RESOLVE_CONCURRENCY
    assert all(client.exited for client in created)


async def test_network_failures_keep_original_urls_and_do_not_mutate_input(monkeypatch):
    episodes = [
        {
            "ep_name": "feifan",
            "url": "https://share.test/feifan",
            "suffix": "feifan",
            "index": 0,
        },
        {
            "ep_name": "360zy",
            "url": "https://share.test/360zy",
            "suffix": "360zy",
            "index": 1,
        },
        {
            "ep_name": "direct",
            "url": "https://media.test/direct.m3u8",
            "suffix": "ffm3u8",
            "index": 2,
        },
    ]
    original = deepcopy(episodes)

    async def fail_resolve(url, client=None):
        raise RuntimeError("network failed")

    monkeypatch.setattr(episode_suffixes, "resolve_share_page", fail_resolve)

    normalized = await episode_suffixes.normalize_episode_suffixes(
        episodes, client=FakeClient()
    )

    assert episodes == original
    assert normalized[0] == original[0]
    assert normalized[1]["url"] == original[1]["url"]
    assert normalized[1]["suffix"] == "ffm3u8"
    assert normalized[2] == original[2]


async def test_detail_timeout_preserves_original_episodes(monkeypatch):
    pending = [make_source(1, 4), make_source(2, 4)]
    original = deepcopy(pending)

    async def slow_normalize(sources):
        await asyncio.sleep(1)
        return [["unexpected"] for _ in sources]

    monkeypatch.setattr(
        detail_module, "normalize_detail_episode_suffixes", slow_normalize
    )

    await detail_module._normalize_pending_episode_suffixes(
        pending, title="超时测试", timeout=0.01
    )

    assert pending == original
