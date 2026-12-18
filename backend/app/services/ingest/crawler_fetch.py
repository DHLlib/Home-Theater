"""刮削抓取层：list / videolist 请求、响应解析、分页与挑战页处理。

从 crawler.py 抽出的「只与资源站交互」职责：不直接写库，也不决定任务状态；
需要落库的结果交回 Crawler 编排，或由 crawler_persist.py 写入。

人机校验（SourceChallengeError）在这里统一退避：list 只等一次就交给上层中止
本轮；videolist 按等待梯度原地重试，连续未通过才返回 blocked_error。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.constants import (
    CRAWLER_PAGE_SIZE_THRESHOLD,
    CRAWLER_VIDEOLIST_BATCH_SIZE,
    RETRY_BASE_DELAY_SECONDS,
    RETRY_MAX_ATTEMPTS,
    WAF_CHALLENGE_BACKOFF_SECONDS,
)
from app.models import Site, _utcnow
from app.services.catalog.aggregator import normalize_title
from app.services.ingest.crawler_state import sleep_or_stop, stop_requested
from app.services.playback import playback_guard
from app.services.sources.source_client import SourceChallengeError, SourceHttpError
from app.services.shared.text_clean import clean_html_text

if TYPE_CHECKING:
    from app.services.sources.source_client import SourceClient

logger = logging.getLogger(__name__)

# videolist 返回这些状态码时视为站点级封禁：重试无意义，直接熔断该站剩余批次
FILL_BLOCK_STATUS_CODES = (401, 403)


def challenge_blocked_message(
    exc: SourceChallengeError,
    challenge_backoff: tuple[float, ...] = WAF_CHALLENGE_BACKOFF_SECONDS,
) -> str:
    """人机校验持续不过时的可读原因：前端要能看出「不是没补，是被拦了」。"""
    waited = int(sum(challenge_backoff))
    return (
        f"站点人机校验拦截（HTTP {exc.status_code}），已等待重试 {waited} 秒仍未通过；"
        "剩余条目跳过，请稍后再补全"
    )


# ------------------------------------------------------------------
# 响应解析
# ------------------------------------------------------------------

def build_list_entry(site_id: int, item: dict) -> dict:
    title = item.get("title", "")
    return {
        "site_id": site_id,
        "original_id": item.get("original_id", ""),
        "title": title,
        "norm_title": normalize_title(title),
        "year": item.get("year"),
        "type_id": item.get("type_id"),
        "type_name": item.get("type"),
        "remarks": item.get("remarks"),
        "play_from": item.get("play_from"),
        "source_updated_at": item.get("updated_at"),
        "cached_at": _utcnow(),
    }


def build_detail_entry(site_id: int, item: dict) -> dict:
    title = item.get("title", "")
    return {
        "site_id": site_id,
        "original_id": item.get("original_id", ""),
        "title": title,
        "norm_title": normalize_title(title),
        "year": item.get("year"),
        "poster_url": item.get("poster_url"),
        "intro": clean_html_text(item.get("intro")),
        "area": item.get("area"),
        "actors": item.get("actors"),
        "director": item.get("director"),
        "play_url_raw": item.get("play_url_raw", ""),
        "tags": item.get("tags"),
        "source_updated_at": item.get("updated_at"),
        "has_detail": True,
        "cached_at": _utcnow(),
    }


@dataclass
class DetailMatch:
    """把 videolist 返回的详情对回 list 阶段条目后的结果。"""
    entries: list[dict] = field(default_factory=list)
    missing: int = 0


def match_detail_entries(
    site_id: int, sub_batch: list[dict], details: list[dict]
) -> DetailMatch:
    """按 original_id 匹配详情，并保留 list 阶段分类信息。

    videolist 接口不返回 type_id；缺失的条目计入 missing，由调用方按
    「尝试过却没补上」处理（补全任务记 failed，全量/增量静默跳过）。
    """
    detail_map = {str(d.get("original_id", "")): d for d in details}
    matched = DetailMatch()
    for entry in sub_batch:
        d = detail_map.get(entry["original_id"])
        if not d:
            matched.missing += 1
            continue
        detail_entry = build_detail_entry(site_id, d)
        detail_entry["type_id"] = entry.get("type_id")
        detail_entry["type_name"] = entry.get("type_name")
        matched.entries.append(detail_entry)
    return matched


# ------------------------------------------------------------------
# 请求
# ------------------------------------------------------------------

async def fetch_list_page(
    client: SourceClient,
    cat_id,
    page: int,
    *,
    op: str = "unknown",
    challenge_backoff: tuple[float, ...] = WAF_CHALLENGE_BACKOFF_SECONDS,
    retry_max_attempts: int = RETRY_MAX_ATTEMPTS,
    retry_base_delay: float = RETRY_BASE_DELAY_SECONDS,
) -> list[dict]:
    """请求单页 list，带重试。

    人机校验（SourceChallengeError）单独处理：等待一次后重试，仍被拦就抛给
    上层中止该站本轮。不能按分类逐个重试——一次爬取会放大成
    「分类数 × 3 次」的请求（实测百度云 54 个分类就是 162 次），只会把站点
    风控越打越热，整轮都补不回来。
    """
    challenge_waits = 0
    for attempt in range(retry_max_attempts):
        try:
            await playback_guard.wait_until_idle()
            t = cat_id if cat_id is not None else None
            items = await client.list(t=t, pg=page, op=op)
            return items
        except SourceChallengeError as exc:
            if challenge_waits >= 1:
                raise
            challenge_waits += 1
            delay = challenge_backoff[0]
            logger.warning(
                "站点 %s list 触发人机校验（%s），%.0f 秒后重试一次",
                client.name, exc, delay,
            )
            await asyncio.sleep(delay)
        except Exception:
            if attempt < retry_max_attempts - 1:
                await asyncio.sleep(retry_base_delay * (2 ** attempt))
            continue
    return []


async def fetch_list_pages(
    client: SourceClient,
    cat_id,
    start_page: int,
    count: int,
    *,
    op: str = "unknown",
    challenge_backoff: tuple[float, ...] = WAF_CHALLENGE_BACKOFF_SECONDS,
    retry_max_attempts: int = RETRY_MAX_ATTEMPTS,
    retry_base_delay: float = RETRY_BASE_DELAY_SECONDS,
) -> list[list[dict]]:
    """并发拉取从 start_page 起的 count 页 list（分页窗口）。"""
    tasks = [
        fetch_list_page(
            client,
            cat_id,
            page,
            op=op,
            challenge_backoff=challenge_backoff,
            retry_max_attempts=retry_max_attempts,
            retry_base_delay=retry_base_delay,
        )
        for page in range(start_page, start_page + count)
    ]
    return list(await asyncio.gather(*tasks))


def is_final_page(items: list[dict]) -> bool:
    """返回不足一页说明已到末尾。"""
    return len(items) < CRAWLER_PAGE_SIZE_THRESHOLD


def split_page_items(
    items: list[dict], last_vod_time: str | None
) -> tuple[list[dict], bool]:
    """增量「遇旧即停」：返回本页可处理条目，以及是否因旧数据停止。

    中断时不推进 last_vod_time，下次检测会重新扫描，不漏抓。
    """
    page_items: list[dict] = []
    for item in items:
        item_vod_time = item.get("updated_at")
        if last_vod_time and item_vod_time and item_vod_time <= last_vod_time:
            return page_items, True
        page_items.append(item)
    return page_items, False


async def fetch_check_page(client: SourceClient) -> list[dict]:
    """检测更新时请求站点第一页 list（单次尝试由调用方控制）。"""
    await playback_guard.wait_until_idle()
    return await client.list(t=None, pg=1, op="crawler_check")


async def fetch_videolist(
    client: SourceClient, ids: list[str], *, op: str = "unknown"
) -> list[dict]:
    """请求一批 videolist 详情；播放期间让路。"""
    await playback_guard.wait_until_idle()
    return await client.videolist(ids=ids, op=op)


@dataclass
class FillFetchOutcome:
    """补全单批抓取的汇总：详情、失败条数与站点级阻断原因。"""
    details: list[dict] = field(default_factory=list)
    failed: int = 0
    failed_ids: set[str] = field(default_factory=set)
    blocked_error: str | None = None


async def fetch_fill_details(
    site: Site,
    client: SourceClient,
    entries: list[dict],
    *,
    op: str,
    stop_event: asyncio.Event | None = None,
    challenge_backoff: tuple[float, ...] = WAF_CHALLENGE_BACKOFF_SECONDS,
) -> FillFetchOutcome:
    """按 20 条/请求抓取一批（200 条）缺失详情。

    与全量/增量的批量 videolist 不同：逐条区分 filled/failed，且遇到
    401/403 立即熔断返回 blocked_error，不再继续轰炸该站点。
    WAF 人机校验单独处理：按 challenge_backoff 原地等待后重试同一批，只有连续
    多次仍未通过才熔断——否则一次 Cloudflare 挑战就会让整站补全判死。
    stop_event 在子批边界与等待期间响应取消；已拿到的详情照常返回给调用方落库。
    """
    outcome = FillFetchOutcome()
    challenge_waits: list[float] = []

    for j in range(0, len(entries), CRAWLER_VIDEOLIST_BATCH_SIZE):
        if stop_requested(stop_event):
            break
        sub_batch = entries[j : j + CRAWLER_VIDEOLIST_BATCH_SIZE]
        ids = [e["original_id"] for e in sub_batch]

        details: list[dict] | None = None
        while True:
            try:
                details = await fetch_videolist(client, ids, op=op)
                challenge_waits.clear()
                break
            except SourceChallengeError as exc:
                if len(challenge_waits) >= len(challenge_backoff):
                    logger.warning(
                        "站点 %s 人机校验持续未通过（%s），暂停补全，剩余 %d 条未补",
                        site.name, exc, len(entries) - j,
                    )
                    outcome.blocked_error = challenge_blocked_message(
                        exc, challenge_backoff
                    )
                    return outcome
                delay = challenge_backoff[len(challenge_waits)]
                challenge_waits.append(delay)
                logger.warning(
                    "站点 %s 触发人机校验（%s），%.0f 秒后重试（第 %d/%d 次）",
                    site.name, exc, delay,
                    len(challenge_waits), len(challenge_backoff),
                )
                if await sleep_or_stop(stop_event, delay):
                    # 等待期间收到取消：已拿到的详情交给调用方落库，剩余交给上层收尾
                    return outcome
            except SourceHttpError as exc:
                if exc.status_code in FILL_BLOCK_STATUS_CODES:
                    logger.warning(
                        "站点 %s videolist 返回 HTTP %s，熔断该站剩余 %d 条",
                        site.name, exc.status_code, len(entries) - j,
                    )
                    outcome.blocked_error = str(exc)
                    return outcome
                logger.warning("批量 videolist 站点 %s 失败: %s", site.name, exc)
                outcome.failed += len(sub_batch)
                outcome.failed_ids.update(ids)
                break
            except Exception as exc:
                logger.warning("批量 videolist 站点 %s 失败: %s", site.name, exc)
                outcome.failed += len(sub_batch)
                outcome.failed_ids.update(ids)
                break

        if details is None:
            if stop_requested(stop_event):
                break
            continue

        matched = match_detail_entries(site.id, sub_batch, details)
        outcome.details.extend(matched.entries)
        # 请求成功但站点没返回这条：尝试过却没补上，记 failed
        outcome.failed += matched.missing
        returned_ids = {str(item.get("original_id", "")) for item in details}
        outcome.failed_ids.update(
            str(entry["original_id"])
            for entry in sub_batch
            if str(entry["original_id"]) not in returned_ids
        )

    return outcome
