"""TMDB HTTP 客户端：进程内限速 + 连续失败熔断 + 鉴权失败即停用。

只被后台补全 worker 使用；不会出现在请求路径里。日志只记路径，不记带
api_key 的完整 URL。
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from app.constants import (
    TMDB_CIRCUIT_COOLDOWN_SECONDS,
    TMDB_CIRCUIT_FAILURES,
    TMDB_RETRY_AFTER_MAX_SECONDS,
    TMDB_SEARCH_SIZE,
    TMDB_TIMEOUT_SECONDS,
)
from app.services.shared.tls import get_ssl_context

logger = logging.getLogger(__name__)

USER_AGENT = "HomeTheater/1.0 (personal media library; metadata enrichment)"


class TmdbError(Exception):
    """补全过程中的可预期错误（调用方静默处理）。"""


class TmdbUnavailable(TmdbError):
    """网络失败或熔断中。"""


class TmdbAuthError(TmdbError):
    """密钥无效：进程内永久停用，直到重启。"""


class _RateLimiter:
    def __init__(self, rps: float) -> None:
        self._interval = 1.0 / max(rps, 0.1)
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if now < self._next_at:
                await asyncio.sleep(self._next_at - now)
            self._next_at = max(now, self._next_at) + self._interval


class TmdbClient:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        *,
        rps: float = 6.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._limiter = _RateLimiter(rps)
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._failures = 0
        self._open_until = 0.0
        self._auth_failed = False

    @property
    def disabled(self) -> bool:
        return self._auth_failed

    @property
    def circuit_open(self) -> bool:
        return time.monotonic() < self._open_until

    @property
    def circuit_remaining(self) -> float:
        return max(0.0, self._open_until - time.monotonic())

    async def start(self) -> None:
        if self._http is not None:
            return
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        params: dict[str, str] = {}
        if self._api_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {self._api_key}"
        else:
            params["api_key"] = self._api_key
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            params=params,
            timeout=httpx.Timeout(TMDB_TIMEOUT_SECONDS),
            verify=get_ssl_context(),
            transport=self._transport,
        )

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _get(self, path: str, params: dict | None = None) -> dict:
        if self._auth_failed:
            raise TmdbAuthError("tmdb auth disabled after 401")
        if time.monotonic() < self._open_until:
            raise TmdbUnavailable("tmdb circuit open")
        if self._http is None:
            raise TmdbUnavailable("tmdb client not started")

        attempt = 0
        while True:
            await self._limiter.wait()
            try:
                response = await self._http.get(path, params=params)
            except httpx.HTTPError as exc:
                # 超时/连接重置在长任务里很常见，重试两次再报错；
                # 否则一次 10 秒超时就会打死整轮扫描。
                if attempt < 2:
                    attempt += 1
                    await asyncio.sleep(1.5 * attempt)
                    continue
                self._record_failure()
                raise TmdbUnavailable(f"{path}: {type(exc).__name__}") from exc

            if response.status_code == 200:
                self._failures = 0
                return response.json()
            if response.status_code in (401, 403):
                self._auth_failed = True
                logger.error("tmdb 鉴权失败（HTTP %s），后台补全已停用", response.status_code)
                raise TmdbAuthError(f"{path}: HTTP {response.status_code}")
            if response.status_code == 429 and attempt == 0:
                delay = float(response.headers.get("Retry-After", 2) or 2)
                await asyncio.sleep(min(delay, TMDB_RETRY_AFTER_MAX_SECONDS))
                attempt += 1
                continue
            if 500 <= response.status_code < 600 and attempt == 0:
                await asyncio.sleep(1.0)
                attempt += 1
                continue
            self._record_failure()
            raise TmdbUnavailable(f"{path}: HTTP {response.status_code}")

    def _record_failure(self) -> None:
        self._failures += 1
        if self._failures >= TMDB_CIRCUIT_FAILURES:
            self._open_until = time.monotonic() + TMDB_CIRCUIT_COOLDOWN_SECONDS
            self._failures = 0
            logger.warning(
                "tmdb 连续失败 %d 次，熔断 %.0f 分钟",
                TMDB_CIRCUIT_FAILURES,
                TMDB_CIRCUIT_COOLDOWN_SECONDS / 60,
            )

    async def search(self, media_type: str, query: str, language: str = "zh-CN") -> list[dict]:
        payload = await self._get(
            f"/search/{media_type}",
            params={"query": query, "language": language,
                    "include_adult": "false", "page": 1},
        )
        return (payload.get("results") or [])[:TMDB_SEARCH_SIZE]

    async def search_multi(self, query: str, language: str = "zh-CN") -> list[dict]:
        """一次搜电影 + 剧集；人物等结果在这里过滤掉。"""
        payload = await self._get(
            "/search/multi",
            params={"query": query, "language": language,
                    "include_adult": "false", "page": 1},
        )
        rows = [
            row for row in (payload.get("results") or [])
            if row.get("media_type") in ("movie", "tv")
        ]
        return rows[:TMDB_SEARCH_SIZE]

    async def details(self, media_type: str, tmdb_id: str, language: str = "zh-CN") -> dict:
        return await self._get(
            f"/{media_type}/{tmdb_id}",
            params={"language": language, "append_to_response": "keywords,credits"},
        )

    async def alternative_titles(self, media_type: str, tmdb_id: str) -> list[str]:
        payload = await self._get(f"/{media_type}/{tmdb_id}/alternative_titles")
        rows = payload.get("titles") or payload.get("results") or []
        return [row.get("title") for row in rows if row.get("title")]
