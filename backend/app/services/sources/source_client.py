"""资源站访问唯一出口（硬契约）。

参数协议（不可改）：
    ac=list|videolist
    t=<分类id>
    pg=<页数>
    wd=<关键字>
    ids=<逗号分隔>

调用方禁止自拼 URL；任何路由都必须经过本模块。
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import asyncio

import httpx

from app.services.shared.tls import get_ssl_context
from app.services.sources.tags import clean_tags
from app.services.shared.text_clean import clean_html_text

from app.constants import (
    DEFAULT_USER_AGENT,
    HTTP_TIMEOUT_DEFAULT,
    RETRY_BASE_DELAY_SECONDS,
    RETRY_MAX_ATTEMPTS,
)

logger = logging.getLogger(__name__)


class SourceProtocolError(Exception):
    """资源站返回不符合 ac=list / videolist 协议时抛出。"""


class SourceHttpError(SourceProtocolError):
    """资源站返回 HTTP 错误状态码（4xx/5xx），带状态码供调用方熔断。"""

    def __init__(self, site: str, status_code: int, *, reason: str = ""):
        self.site = site
        self.status_code = status_code
        message = f"site={site} HTTP {status_code}"
        if reason:
            message += f"（{reason}）"
        super().__init__(message)


class SourceChallengeError(SourceHttpError):
    """站点 WAF 人机校验拦截（如 Cloudflare 的 "Just a moment..." 挑战页）。

    区别于真正的 403 封禁：挑战通常只持续数十秒，等待后重试即可恢复。
    调用方应等待重试，不能把整站判死并熔断剩余批次。
    """

    def __init__(self, site: str, status_code: int):
        super().__init__(site, status_code, reason="人机校验")


# WAF 人机校验页特征。命中说明是浏览器校验页而不是接口本身的 403：
# 真正的接口封禁返回 JSON，不会出现这些标记。
# 注意不要把 Cloudflare "Attention Required"（WAF 拦截页）算进来——
# 那是不可自愈的封禁，重试只会白等。
_CHALLENGE_BODY_MARKERS = (
    "just a moment",
    "checking your browser",
    "enable javascript and cookies",
    "cf-chl",
    "cf_chl_opt",
)
_CHALLENGE_BODY_MAX_CHARS = 4096


def _is_challenge_response(resp: "httpx.Response") -> bool:
    """判断 4xx/5xx 响应是否为 WAF 人机校验页（可重试）而非接口封禁。"""
    if resp.headers.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    if "html" not in resp.headers.get("content-type", "").lower():
        return False
    try:
        body = resp.text[:_CHALLENGE_BODY_MAX_CHARS].lower()
    except Exception:  # 解码失败说明不是能识别的挑战页
        return False
    return any(marker in body for marker in _CHALLENGE_BODY_MARKERS)


# httpx 的网络异常大多 str 为空，直接拼进错误会导致站点面板只显示「失败：」，
# 看不出是超时、被重置还是域名不可达。
_NETWORK_ERROR_LABELS = {
    "ConnectTimeout": "连接超时（TCP 握手无响应，域名可能不可达）",
    "ReadTimeout": "读取超时",
    "WriteTimeout": "写入超时",
    "PoolTimeout": "连接池等待超时",
    "ConnectError": "连接失败（无法建立 TCP 连接）",
    "ReadError": "连接被重置或读取中断",
    "RemoteProtocolError": "对方返回了非 HTTP 响应",
}


def _describe_network_error(exc: BaseException) -> str:
    name = type(exc).__name__
    detail = str(exc).strip()
    label = _NETWORK_ERROR_LABELS.get(name, name)
    return f"{label}（{detail}）" if detail else label


# 共享 httpx 客户端池：按 (site_id, base_url, timeout) 复用连接。
# 之前每次 SourceClient 都新建 AsyncClient → 每次请求都要重新 TCP + TLS 握手
# （单次 0.2–1 秒），爬虫一轮上百页就是上百次握手，还会产生大量连接重置。
_shared_clients: dict[tuple[int, str, float], "httpx.AsyncClient"] = {}
_shared_clients_lock = asyncio.Lock()


async def close_shared_clients() -> None:
    """关闭所有共享客户端（应用退出时调用）。"""
    async with _shared_clients_lock:
        clients = list(_shared_clients.values())
        _shared_clients.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception:
            pass


class SourceClient:
    def __init__(
        self,
        site_id: int,
        base_url: str,
        name: str = "",
        timeout: float = HTTP_TIMEOUT_DEFAULT,
        max_attempts: int = RETRY_MAX_ATTEMPTS,
    ):
        self.site_id = site_id
        self.base_url = base_url
        self.name = name or str(site_id)
        self.timeout = timeout
        # 交互路径（详情/播放）传 1 次即可，避免 3 次重试把一次卡顿放大成 27 秒
        self.max_attempts = max(1, max_attempts)
        self._key = (site_id, base_url, timeout)
        self._headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": self.base_url,
        }

    async def _get_client(self) -> "httpx.AsyncClient":
        """取共享客户端（懒创建，同一站点/超时复用同一条连接池）。"""
        client = _shared_clients.get(self._key)
        if client is not None:
            return client
        async with _shared_clients_lock:
            client = _shared_clients.get(self._key)
            if client is None:
                client = httpx.AsyncClient(
                    timeout=self.timeout,
                    headers=self._headers,
                    verify=get_ssl_context(),
                )
                _shared_clients[self._key] = client
            return client

    async def aclose(self):
        # 客户端按站点共享，单个实例不负责关闭；退出时统一 close_shared_clients()
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
        await self.aclose()
        return False

    @staticmethod
    def _build_params(
        ac: str,
        *,
        t: int | str | None = None,
        pg: int | None = None,
        wd: str | None = None,
        by: str | None = None,
        ids: list[str | int] | None = None,
        h: int | None = None,
    ) -> dict[str, str]:
        params: dict[str, str] = {"ac": ac}
        if t is not None:
            params["t"] = str(t)
        if pg is not None:
            params["pg"] = str(pg)
        if wd is not None:
            params["wd"] = str(wd)
        if by is not None:
            params["by"] = by
        if ids:
            params["ids"] = ",".join(str(i) for i in ids)
        if h is not None:
            params["h"] = str(h)
        return params

    async def _get(self, params: dict[str, str], op: str = "unknown") -> dict[str, Any]:
        # ids 里的逗号必须保持字面量。httpx 默认把 "," 编码成 "%2C"，而部分资源站
        # （无尽ME 实测）的 Cloudflare 规则会把 %2C 判成可疑请求，直接返回
        # "Just a moment..." 挑战页 → 整批补全被判 403。AppleCMS 协议本身就是
        # ids=1,2,3，字面逗号既符合协议，也避开这条 WAF 规则。
        query = urlencode(params, safe=",")
        separator = "&" if "?" in self.base_url else "?"
        url_with_params = f"{self.base_url}{separator}{query}"
        start = time.monotonic()
        for attempt in range(self.max_attempts):
            try:
                client = await self._get_client()
                resp = await client.get(url_with_params)
                elapsed = time.monotonic() - start
                if resp.status_code >= 400:
                    challenge = _is_challenge_response(resp)
                    logger.warning(
                        "source_request_error site=%s attempt=%d status=%d challenge=%s url=%s elapsed=%.2fs",
                        self.name, attempt + 1, resp.status_code, challenge, url_with_params, elapsed
                    )
                    if challenge:
                        # 人机校验：短时可恢复，交给调用方决定等待重试策略
                        raise SourceChallengeError(self.name, resp.status_code)
                    raise SourceHttpError(self.name, resp.status_code)
                try:
                    data = resp.json()
                except Exception as exc:
                    logger.warning(
                        "source_json_error site=%s attempt=%d url=%s text=%.100s",
                        self.name, attempt + 1, url_with_params, resp.text
                    )
                    raise SourceProtocolError(
                        f"site={self.name} 返回非 JSON：{resp.text[:200]}"
                    ) from exc
                if not isinstance(data, dict) or not isinstance(data.get("list"), list):
                    logger.warning(
                        "source_protocol_error site=%s attempt=%d url=%s missing_list",
                        self.name, attempt + 1, url_with_params
                    )
                    raise SourceProtocolError(
                        f"site={self.name} 返回缺少 'list' 列表字段"
                    )
                list_len = len(data.get("list", []))
                logger.info(
                    "source_request op=%s site=%s attempt=%d status=%d items=%d elapsed=%.2fs url=%s",
                    op, self.name, attempt + 1, resp.status_code, list_len, elapsed, url_with_params
                )
                return data
            except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
                elapsed = time.monotonic() - start
                if attempt < self.max_attempts - 1:
                    logger.warning(
                        "source_retry site=%s attempt=%d error=%s elapsed=%.2fs url=%s",
                        self.name, attempt + 1, type(exc).__name__, elapsed, url_with_params
                    )
                    await asyncio.sleep(RETRY_BASE_DELAY_SECONDS * (2 ** attempt))
                else:
                    logger.error(
                        "source_failed site=%s attempts=%d error=%s elapsed=%.2fs url=%s",
                        self.name, attempt + 1, exc, elapsed, url_with_params
                    )
                    raise SourceProtocolError(
                        f"site={self.name} 请求重试后仍失败：{_describe_network_error(exc)}"
                    ) from exc
            except SourceProtocolError:
                raise

    async def list(
        self,
        *,
        t: int | str | None = None,
        pg: int | None = None,
        wd: str | None = None,
        by: str | None = None,
        h: int | None = None,
        op: str = "unknown",
    ) -> list[dict[str, Any]]:
        params = self._build_params("list", t=t, pg=pg, wd=wd, by=by, h=h)
        data = await self._get(params, op=op)
        items: list[dict[str, Any]] = []
        for raw in data["list"]:
            items.append(self._normalize_list_item(raw))
        return items

    async def videolist(
        self,
        *,
        ids: list[str | int] | None = None,
        t: int | str | None = None,
        pg: int | None = None,
        h: int | None = None,
        op: str = "unknown",
    ) -> list[dict[str, Any]]:
        params = self._build_params("videolist", t=t, pg=pg, ids=ids, h=h)
        data = await self._get(params, op=op)
        items: list[dict[str, Any]] = []
        for raw in data["list"]:
            items.append(self._normalize_detail_item(raw))
        return items

    def _normalize_list_item(self, raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "site_id": self.site_id,
            "site_name": self.name,
            "original_id": _extract_original_id(raw),
            "title": raw.get("vod_name") or raw.get("name") or "",
            "year": _resolve_year(
                raw.get("vod_year") or raw.get("year"),
                pubdate=raw.get("vod_pubdate"),
                name=raw.get("vod_name") or raw.get("name") or "",
                updated_at=raw.get("vod_time") or raw.get("last"),
            ),
            "poster_url": raw.get("vod_pic") or raw.get("pic"),
            "type": raw.get("type_name") or raw.get("type"),
            "type_id": raw.get("type_id"),
            "remarks": raw.get("vod_remarks"),
            "play_from": raw.get("vod_play_from"),
            "updated_at": raw.get("vod_time") or raw.get("last"),
        }

    def _normalize_detail_item(self, raw: dict[str, Any]) -> dict[str, Any]:
        play_raw = raw.get("vod_play_url") or ""
        down_raw = raw.get("vod_down_url") or ""
        play_from = raw.get("vod_play_from") or ""
        down_from = raw.get("vod_down_from") or ""
        return {
            "site_id": self.site_id,
            "site_name": self.name,
            "original_id": _extract_original_id(raw),
            "title": raw.get("vod_name") or raw.get("name") or "",
            "year": _resolve_year(
                raw.get("vod_year") or raw.get("year"),
                pubdate=raw.get("vod_pubdate"),
                name=raw.get("vod_name") or raw.get("name") or "",
                updated_at=raw.get("vod_time") or raw.get("last"),
            ),
            "poster_url": raw.get("vod_pic") or raw.get("pic"),
            "type": raw.get("type_name") or raw.get("type"),
            "type_id": raw.get("type_id"),
            "intro": clean_html_text(
                raw.get("vod_content") or raw.get("vod_blurb")
            ),
            "area": raw.get("vod_area"),
            "actors": raw.get("vod_actor"),
            "director": raw.get("vod_director"),
            "play_url_raw": _convert_play_url(play_raw, play_from),
            "download_url_raw": _convert_play_url(down_raw, down_from),
            "tags": clean_tags(raw.get("vod_tag"), raw.get("vod_class")),
            "updated_at": raw.get("vod_time") or raw.get("last"),
        }


def _extract_original_id(raw: dict[str, Any]) -> str:
    """提取资源站原始 ID，避免 vod_id=0 或 id=0 被误判为空字符串。"""
    if "vod_id" in raw and raw["vod_id"] is not None:
        return str(raw["vod_id"])
    if "id" in raw and raw["id"] is not None:
        return str(raw["id"])
    return ""


def _year_of(v: Any) -> int | None:
    """从一个字段值里抠出前 4 位年份，不做合理性判断。

    部分站点会把年份拼成 "201717"（yyyy + 月日）或 "20240101"，取前四位即可。
    """
    if v is None or v == "":
        return None
    m = re.match(r"\s*(\d{4})", str(v))
    if not m:
        return None
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return None


def _year_from_title(name: str) -> int | None:
    """标题末尾带分隔符的年份，例如「沙丘2 (2024)」「沙丘2 2024」「沙丘2【2024】」。

    纯数字片名（1917、2046、2001 太空漫游）前面没有分隔符、也不在末尾，
    因此不会被误当成年份。
    """
    if not name:
        return None
    m = re.search(r"[（(《【\s](\d{4})[）)》】\s]*$", name)
    return int(m.group(1)) if m else None


def _year_bounds(updated_at: Any = None) -> tuple[int, int]:
    """年份的合理区间。

    上界取「今年 + 1」（最常见的是明年待映）；若知道片源更新时间，
    再收紧到「更新年 + 1」——2025 年更新的条目不可能在 2027 年上映。
    """
    upper = datetime.now().year + 1
    updated_year = _year_of(updated_at)
    if updated_year:
        upper = min(upper, updated_year + 1)
    return 1900, upper


def _resolve_year(
    raw_year: Any,
    *,
    pubdate: Any = None,
    name: str = "",
    updated_at: Any = None,
) -> int | None:
    """按可信度依次尝试：年份字段 → 上映日期 → 标题尾注。

    任何一步落在合理区间内就采用；全部不合理才返回 None。
    这样资源站把未定档写成 2028 时，还能从 `vod_pubdate` 或标题里救回真实年份，
    而不是直接丢掉（年份是聚合键的一半，丢掉会拆片）。
    """
    low, high = _year_bounds(updated_at)
    for candidate in (
        _year_of(raw_year),
        _year_of(pubdate),
        _year_from_title(name),
    ):
        if candidate is not None and low <= candidate <= high:
            return candidate
    return None


def _safe_year(v: Any) -> int | None:
    """单值年份归一化（保留旧签名，供其它模块直接调用）。

    资源站常把未定档的片写成 2028/2030 之类的占位年份。年份是聚合去重键的
    一半，放过去会把同一部片拆成多部，所以上界收在「今年 + 1」。
    """
    return _resolve_year(v)


def _convert_play_url(raw: str, from_str: str) -> str:
    """把苹果CMS多播放器格式统一转成 '集数$地址$后缀\\n...'。

    支持两种原始形态：
    1. 已符合规范（含 \\n 且每行 3 段）—— 直接返回
    2. 苹果CMS 标准：from=feifan$$$ffm3u8，url=第1集$URL1#第2集$URL2#...$$$第1集$URL3#...
       按 $$ 拆分播放器，按 # 拆分集数，补 suffix=播放器名
    3. 只有 url 无 from，且按 # 分隔、每行 2 段 —— suffix 默认 mp4
    """
    if not raw:
        return ""
    # 若已含换行且每行恰好 3 段，视为规范格式
    if "\n" in raw:
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if lines and all(ln.count("$") == 2 for ln in lines):
            return raw.strip()

    froms = [f.strip() for f in from_str.split("$$$") if f.strip()] if from_str else []
    urls = [u.strip() for u in raw.split("$$$") if u.strip()]

    out_lines: list[str] = []
    for idx, url_part in enumerate(urls):
        suffix = froms[idx] if idx < len(froms) else "mp4"
        for ep in url_part.split("#"):
            ep = ep.strip()
            if not ep:
                continue
            parts = ep.split("$")
            if len(parts) >= 2:
                out_lines.append(f"{parts[0].strip()}${parts[1].strip()}${suffix}")
            elif len(parts) == 1 and parts[0]:
                # 极少数只有 URL 没有集数名，用空名占位
                out_lines.append(f"${parts[0].strip()}${suffix}")
    return "\n".join(out_lines)
