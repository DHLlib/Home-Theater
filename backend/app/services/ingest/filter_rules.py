"""采集过滤规则：命中关键词的条目在入库前丢弃。

规则存在 `app_config`（键 `ingest_filter_rules`），设置页可改。爬虫在 list 阶段
入库前调用 `FilterRules.blocks()`，命中的条目直接不进 `video_cache`。

为什么要在采集阶段拦：解说/预告这类条目一旦入库，`normalize_title` 会把括号备注
剥掉、和正片并成同一组（见 §9.2），只能在聚合层补救。采集时拦掉最干净，也省掉
之后每次重建和相关性计算的开销。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppConfig, VideoCache, _utcnow

logger = logging.getLogger(__name__)

CONFIG_KEY = "ingest_filter_rules"

# 默认只给「影视解说 / 电影解说」两个词：范围太宽（比如只写「解说」）会把体育
# 直播解说、纪录片讲解也一起拦掉，交给用户自己决定。
DEFAULT_KEYWORDS: tuple[str, ...] = ("影视解说", "电影解说")

MAX_KEYWORDS = 30
MAX_KEYWORD_LENGTH = 20
PURGE_BATCH_LIMIT = 5000


@dataclass(frozen=True)
class FilterRules:
    """不可变的过滤规则快照，爬虫一次采集加载一次。"""

    enabled: bool = False
    keywords: tuple[str, ...] = ()
    match_type_name: bool = True

    def blocks(self, title: str | None, type_name: str | None = None) -> bool:
        """标题（可选含分类名）命中任一关键词即拦截。"""
        if not self.enabled or not self.keywords:
            return False
        haystacks = [title or ""]
        if self.match_type_name:
            haystacks.append(type_name or "")
        for text in haystacks:
            lowered = text.casefold()
            if any(word.casefold() in lowered for word in self.keywords):
                return True
        return False

    def as_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "keywords": list(self.keywords),
            "match_type_name": self.match_type_name,
        }


def normalize_keywords(raw) -> tuple[str, ...]:
    """清洗关键词列表：去空、去重（保持顺序）、限长限量。"""
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = raw.replace("，", ",").split(",")
    if not isinstance(raw, (list, tuple)):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        word = item.strip()
        if not word:
            continue
        word = word[:MAX_KEYWORD_LENGTH]
        folded = word.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        result.append(word)
        if len(result) >= MAX_KEYWORDS:
            break
    return tuple(result)


def rules_from_payload(payload: dict | None) -> FilterRules:
    """把接口/配置里的 JSON 转成规则；字段缺失按默认值处理。"""
    if not isinstance(payload, dict):
        return FilterRules()
    return FilterRules(
        enabled=bool(payload.get("enabled", False)),
        keywords=normalize_keywords(payload.get("keywords")),
        match_type_name=bool(payload.get("match_type_name", True)),
    )


async def load_filter_rules(db: AsyncSession) -> FilterRules:
    """读配置；缺失或损坏时返回「未启用 + 默认关键词」，不让采集因此中断。"""
    fallback = FilterRules(
        enabled=False, keywords=DEFAULT_KEYWORDS, match_type_name=True
    )
    row = await db.get(AppConfig, CONFIG_KEY)
    if row is None or not row.value:
        return fallback
    try:
        data = json.loads(row.value)
    except (TypeError, ValueError):
        logger.warning("采集过滤规则不是合法 JSON，按未启用处理: %r", row.value[:80])
        return fallback
    return rules_from_payload(data)


async def save_filter_rules(db: AsyncSession, rules: FilterRules) -> FilterRules:
    """写入配置（幂等 upsert）。"""
    value = json.dumps(rules.as_dict(), ensure_ascii=False)
    row = await db.get(AppConfig, CONFIG_KEY)
    if row is None:
        db.add(AppConfig(key=CONFIG_KEY, value=value))
    else:
        row.value = value
        row.updated_at = _utcnow()
    await db.commit()
    return rules


async def purge_matching_entries(
    db: AsyncSession, rules: FilterRules, limit: int = PURGE_BATCH_LIMIT
) -> dict:
    """删掉已经入库的命中条目，返回删除数和受影响的聚合标题。

    只处理一批（默认 5000 行），删除与聚合待办写在同一事务，由聚合 worker
    分批重算；调用方可以再次调用删除下一批。
    """
    if not rules.enabled or not rules.keywords:
        return {"deleted": 0, "titles": [], "truncated": False}

    conditions = []
    for word in rules.keywords:
        conditions.append(VideoCache.title.icontains(word, autoescape=True))
        if rules.match_type_name:
            conditions.append(VideoCache.type_name.icontains(word, autoescape=True))

    rows = (
        await db.execute(
            select(VideoCache.id, VideoCache.norm_title, VideoCache.title)
            .where(or_(*conditions))
            .limit(limit)
        )
    ).all()
    if not rows:
        return {"deleted": 0, "titles": [], "truncated": False}

    ids = [row[0] for row in rows]
    titles = {row[1] or row[2] for row in rows if (row[1] or row[2])}
    await db.execute(delete(VideoCache).where(VideoCache.id.in_(ids)))
    from app.services.catalog.aggregation_queue import mark_dirty_titles

    await mark_dirty_titles(db, titles)
    await db.commit()
    logger.info("采集过滤清理: %d 条视频缓存，%d 个聚合标题", len(ids), len(titles))
    return {
        "deleted": len(ids),
        "titles": sorted(titles),
        "truncated": len(rows) >= limit,
    }
