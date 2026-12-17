"""按 (归一title, year) 聚合多源列表（硬契约）。

归一规则见 normalize_title()：去 《》 等括号备注 / 繁转简 / 统一标点 / casefold。
不接 DB；调用方喂数据进来。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter
from contextlib import asynccontextmanager
from typing import Any, Iterable

from sqlalchemy import bindparam, delete, desc, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.constants import (
    NON_WORK_TITLE_PATTERN,
    RECOMMENDED_VIDEOS_REFRESH_INTERVAL_SECONDS,
    VIDEO_CACHE_NORM_TITLE_VERSION,
    VIDEO_CACHE_NORM_TITLE_VERSION_KEY,
)
from app.db import engine
from app.services.catalog.category_links import backfill_video_categories
from app.services.catalog.video_category_projection import (
    acquire_projection_lock,
    recompute_video_categories,
)
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    AppConfig,
    CleanupRecoveryTitle,
    RecommendedVideo,
    Site,
    SiteRemoteCategory,
    SystemCategory,
    VideoCache,
    _utcnow,
)

logger = logging.getLogger(__name__)


def normalize_title(title: str) -> str:
    """归一化视频标题，用于聚合去重。
    
    处理：
    - 去 《》<> 等括号
    - 去首尾空白
    - 繁简体统一（蜘蛛俠 → 蜘蛛侠）
    - 去备注信息（普通话版、原声版、粤语版等）
    - 统一标点符号（冒号、空格等）
    """
    if title is None:
        return ""
    s = title.strip()
    
    # 去括号
    for ch in ("《", "》", "<", ">"):
        s = s.replace(ch, "")
    
    # 繁简体统一（常见字符）
    traditional_to_simplified = {
        "俠": "侠", "戰": "战", "鬥": "斗", "鬪": "斗",
        "劍": "剑", "靈": "灵", "電": "电", "腦": "脑",
        "話": "话", "語": "语", "愛": "爱", "戀": "恋",
        "車": "车", "馬": "马", "門": "门", "開": "开",
        "關": "关", "時": "时", "間": "间", "見": "见",
        "長": "长", "兒": "儿", "無": "无", "與": "与",
        "爲": "为", "這": "这", "那": "那", "裡": "里",
        "麼": "么", "於": "于", "從": "从", "來": "来",
        "說": "说", "讀": "读", "書": "书", "畫": "画",
    }
    for trad, simp in traditional_to_simplified.items():
        s = s.replace(trad, simp)
    
    # 去备注信息（括号及其内容）
    import re
    s = re.sub(r"\s*[\(（\[【].*?[\)）\]】]\s*", " ", s)
    
    # 统一标点符号
    s = s.replace("：", ":").replace(":", " ").replace("  ", " ")
    
    # 去多余空格
    s = " ".join(s.split())

    result = s.strip().casefold()
    if not result:
        # 整个标题都被当成括号备注剥掉了（如「（情歌）」）：退回原文，否则
        # 不同片子会塌成同一个空 key。
        result = title.strip().casefold()
    return result


NON_WORK_TITLE_RE = re.compile(NON_WORK_TITLE_PATTERN)


def _is_non_work_title(title: str) -> bool:
    """解说 / 预告 / 花絮这类不是作品本体的标题。"""
    return bool(NON_WORK_TITLE_RE.search(title or ""))


def _title_rank(title: str, count: int) -> tuple[int, int, int, str]:
    """选组标题的排序键：先排除非本体标题，再按出现次数、长度、字典序。

    必须与重建 SQL 里 ``title_pick`` 的 ``ORDER BY`` 保持一致，
    否则全量重建与增量聚合会给出不同的组标题。
    """
    return (1 if _is_non_work_title(title) else 0, -count, len(title), title)


def pick_group_title(titles: Counter) -> str:
    """从一组内各标题的出现次数里选出代表标题（空输入返回空串）。"""
    if not titles:
        return ""
    return min(titles.items(), key=lambda kv: _title_rank(kv[0], kv[1]))[0]


def aggregate_lists(per_source: Iterable[Iterable[dict[str, Any]]]) -> list[dict[str, Any]]:
    """把多个来源的列表合并去重。

    入参：[[item, ...], [item, ...], ...]，每个 item 至少包含 title / year / site_id / original_id
    出参：去重后的列表，每条形如：
        {title, year, poster_url, sources: [{site_id, original_id, ...}], ... }
    """
    bucket: dict[tuple[str, int | None], dict[str, Any]] = {}
    for source_items in per_source:
        for item in source_items:
            title = item.get("title", "")
            year = item.get("year")
            key = (normalize_title(title), year)
            existing = bucket.get(key)
            source_ref = {
                "site_id": item.get("site_id"),
                "site_name": item.get("site_name"),
                "original_id": item.get("original_id"),
            }
            extra_keys = ("type", "type_id", "category", "remarks", "updated_at")
            for ek in extra_keys:
                if ek in item:
                    source_ref[ek] = item[ek]
            if existing is None:
                bucket[key] = {
                    "title": title.strip(),
                    "year": year,
                    "poster_url": item.get("poster_url"),
                    "sources": [source_ref],
                }
            else:
                if not existing.get("poster_url") and item.get("poster_url"):
                    existing["poster_url"] = item.get("poster_url")
                existing["sources"].append(source_ref)
    return list(bucket.values())


def _aggregate_records(
    records: Iterable[Any],
    site_name_map: dict[int, str | None] | None = None,
) -> list[tuple[str, int | None, dict[str, Any], str]]:
    """把 VideoCache 记录按 (norm_title, year) 聚合去重。

    返回按 latest_updated_at 降序排列的元组列表：
        (norm_title, year, item_dict, latest_update)
    """
    bucket: dict[tuple[str, int | None], dict[str, Any]] = {}
    latest_update: dict[tuple[str, int | None], str] = {}
    year_counter: dict[str, Counter] = {}
    # 组标题要等一组收齐了再选：先到先得会让「解说版」顶掉片名，且依赖行序。
    title_counter: dict[tuple[str, int | None], Counter] = {}

    for r in records:
        norm = normalize_title(r.title)
        year = r.year
        key = (norm, year)
        title_counter.setdefault(key, Counter())[r.title or ""] += 1
        if key not in bucket:
            bucket[key] = {
                "title": r.title,
                "year": year,
                "poster_url": r.poster_url,
                "sources": [],
            }
            latest_update[key] = r.source_updated_at or ""
        else:
            if r.source_updated_at and r.source_updated_at > latest_update[key]:
                latest_update[key] = r.source_updated_at
            if not bucket[key]["poster_url"] and r.poster_url:
                bucket[key]["poster_url"] = r.poster_url

        source_ref: dict[str, Any] = {
            "site_id": r.site_id,
            "original_id": r.original_id,
            "type": r.type_name,
            "type_id": r.type_id,
            "remarks": r.remarks,
            "updated_at": r.source_updated_at,
        }
        if site_name_map is not None:
            source_ref["site_name"] = site_name_map.get(r.site_id)
        bucket[key]["sources"].append(source_ref)

        if norm not in year_counter:
            year_counter[norm] = Counter()
        if year is not None:
            year_counter[norm][year] += 1

    # 回填 year=None 的桶
    null_keys = [k for k in bucket if k[1] is None]
    for key in null_keys:
        norm = key[0]
        item = bucket.pop(key)
        lu = latest_update.pop(key)
        best_year = None
        c = year_counter.get(norm)
        if c:
            best_year = c.most_common(1)[0][0]
        if best_year is not None:
            new_key = (norm, best_year)
            if new_key not in bucket:
                bucket[new_key] = {
                    "title": item["title"],
                    "year": best_year,
                    "poster_url": item["poster_url"],
                    "sources": [],
                }
                latest_update[new_key] = lu
            else:
                if lu > latest_update.get(new_key, ""):
                    latest_update[new_key] = lu
                if not bucket[new_key]["poster_url"] and item["poster_url"]:
                    bucket[new_key]["poster_url"] = item["poster_url"]
            bucket[new_key]["sources"].extend(item["sources"])
            title_counter.setdefault(new_key, Counter()).update(title_counter.pop(key))
        else:
            bucket[key] = item
            latest_update[key] = lu

    for key, item in bucket.items():
        item["title"] = pick_group_title(title_counter[key])

    sorted_items = sorted(
        bucket.items(),
        key=lambda kv: latest_update.get(kv[0], ""),
        reverse=True,
    )
    results = []
    for key, item in sorted_items:
        results.append((key[0], key[1], item, latest_update[key]))
    return results


# ------------------------------------------------------------------
# 聚合中间表重建
# ------------------------------------------------------------------

_INSERT_BATCH = 2000

_SOURCE_ROWS_SELECT = """WITH
        year_freq AS (
            SELECT
                COALESCE(norm_title, '') COLLATE "C" AS norm_title,
                year,
                COUNT(*) AS freq,
                ROW_NUMBER() OVER (
                    PARTITION BY COALESCE(norm_title, '') COLLATE "C"
                    ORDER BY COUNT(*) DESC, year DESC
                ) AS rn
            FROM video_cache
            WHERE year IS NOT NULL
            GROUP BY COALESCE(norm_title, '') COLLATE "C", year
        ),
        best_year AS (
            SELECT norm_title, year AS best_year
            FROM year_freq
            WHERE rn = 1
        ),
        source_rows AS (
            -- 先按与 aggregated_videos 完全相同的口径回填年份，再等值 join。
            -- 之前把「年份判断」写在 JOIN 的 OR 条件里，规划器只能走嵌套循环，
            -- 1M 行要跑半小时以上。
            SELECT
                vc.site_id,
                vc.original_id,
                vc.type_name,
                vc.type_id,
                vc.remarks,
                vc.source_updated_at,
                COALESCE(vc.norm_title, '') COLLATE "C" AS norm_title,
                COALESCE(vc.year, byw.best_year) AS year
            FROM video_cache vc
            LEFT JOIN best_year byw
                ON byw.norm_title = COALESCE(vc.norm_title, '') COLLATE "C"
        )
        SELECT
            av.id,
            sr.site_id,
            sr.original_id,
            s.name,
            sr.type_name,
            sr.type_id,
            rc.id AS remote_category_id,
            sr.remarks,
            sr.source_updated_at
        FROM source_rows sr
        JOIN aggregated_videos av
            ON av.norm_title = sr.norm_title
           AND av.year IS NOT DISTINCT FROM sr.year
        JOIN sites s ON s.id = sr.site_id
        LEFT JOIN site_remote_categories rc
            ON rc.site_id = sr.site_id
           AND rc.remote_id = sr.type_id::text"""

_aggregated_refresh_lock = asyncio.Lock()
_last_recommended_refresh_at = float("-inf")

# 跨进程互斥：asyncio.Lock 只在单进程内有效，两个后端进程同时重建聚合表时会
# 互相覆盖 DELETE/INSERT，产生大量重复聚合行（历史事故：117k 组重复）。
# 用 PostgreSQL advisory lock 做进程间串行，锁挂在独立连接上，避免 commit
# 之后 session 换连接导致锁泄漏。
_AGGREGATED_ADVISORY_LOCK = 911_010


@asynccontextmanager
async def _aggregated_advisory_guard():
    async with engine.connect() as lock_conn:
        acquired = (
            await lock_conn.execute(
                text("select pg_try_advisory_lock(:k)"),
                {"k": _AGGREGATED_ADVISORY_LOCK},
            )
        ).scalar()
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            try:
                await lock_conn.execute(
                    text("select pg_advisory_unlock(:k)"),
                    {"k": _AGGREGATED_ADVISORY_LOCK},
                )
                await lock_conn.commit()
            except Exception:  # noqa: BLE001
                logger.warning("释放聚合 advisory lock 失败", exc_info=True)

# 全局操作锁已迁移到 operations/catalog_lock.py（进程内 + PostgreSQL advisory lock）。
# 这里重新导出原名字，保持既有 import 路径可用。
from app.services.operations.catalog_lock import is_operation_in_progress  # noqa: E402


async def sync_video_cache_norm_titles(
    db: AsyncSession, batch_size: int = 50_000
) -> int:
    """用当前 normalize_title 重算 video_cache.norm_title（只改不一致的行）。

    历史行的 norm_title 可能是旧版归一化写的（例如全角冒号还没统一成空格），
    而增量聚合拿 normalize_title(title) 当 key；两边不一致时重建和增量会聚出
    不同结果。全量重建前先对齐，重建 SQL 才能直接用 vc.norm_title 分组。
    """
    fixed = 0
    dirty_titles: set[str] = set()
    title_cache: dict[str, str] = {}
    last_id = 0
    while True:
        rows = (
            await db.execute(
                select(VideoCache.id, VideoCache.title, VideoCache.norm_title)
                .where(VideoCache.id > last_id)
                .order_by(VideoCache.id)
                .limit(batch_size)
            )
        ).all()
        if not rows:
            break
        last_id = rows[-1][0]

        changes: list[tuple[int, str, str | None]] = []
        for row_id, title, old_norm in rows:
            raw_title = title or ""
            new_norm = title_cache.get(raw_title)
            if new_norm is None:
                new_norm = normalize_title(raw_title)
                title_cache[raw_title] = new_norm
            if new_norm != (old_norm or ""):
                changes.append((row_id, new_norm, old_norm))
        if not changes:
            continue

        await db.execute(
            text(
                "UPDATE video_cache vc SET norm_title = data.norm "
                "FROM unnest(cast(:ids as integer[]), cast(:norms as text[])) "
                "AS data(id, norm) WHERE vc.id = data.id"
            ),
            {
                "ids": [row_id for row_id, _norm, _old in changes],
                "norms": [norm for _, norm, _old in changes],
            },
        )
        # norm_title 是聚合分组键；规则变更导致存量键改写时，旧/新标题都要让增量
        # worker 重算，否则已经写入的旧聚合组可能永远留在表里。
        from app.services.catalog.aggregation_queue import mark_dirty_titles

        for _row_id, new_norm, old_norm in changes:
            if old_norm:
                dirty_titles.add(old_norm)
            if new_norm:
                dirty_titles.add(new_norm)
        if dirty_titles:
            await mark_dirty_titles(db, sorted(dirty_titles))
            dirty_titles.clear()
        await db.commit()
        fixed += len(changes)

    if fixed:
        logger.info("video_cache.norm_title 同步完成: %d 条", fixed)
        try:
            from app.services.catalog.aggregation_queue import notify_aggregation_dirty

            notify_aggregation_dirty()
        except Exception:  # noqa: BLE001
            logger.warning("norm_title 迁移后通知聚合 worker 失败", exc_info=True)
    return fixed


async def ensure_video_cache_norm_titles_current(db_factory) -> int:
    """按规则版本执行一次 norm_title 迁移；版本已对齐时不扫描全表。"""
    async with db_factory() as db:
        row = await db.get(AppConfig, VIDEO_CACHE_NORM_TITLE_VERSION_KEY)
        if row is not None and row.value == VIDEO_CACHE_NORM_TITLE_VERSION:
            return 0
    async with db_factory() as db:
        fixed = await sync_video_cache_norm_titles(db)
        await db.execute(
            text(
                "INSERT INTO app_config (key, value, updated_at) "
                "VALUES (:key, :value, now()) "
                "ON CONFLICT (key) DO UPDATE SET "
                "value = EXCLUDED.value, updated_at = now()"
            ),
            {
                "key": VIDEO_CACHE_NORM_TITLE_VERSION_KEY,
                "value": VIDEO_CACHE_NORM_TITLE_VERSION,
            },
        )
        await db.commit()
    if fixed:
        logger.info(
            "norm_title 版本迁移完成 version=%s 变更=%d",
            VIDEO_CACHE_NORM_TITLE_VERSION,
            fixed,
        )
    return fixed


async def migrate_video_cache_norm_title(db: AsyncSession) -> None:
    """为 video_cache 添加 norm_title 列并回填（增量聚合前置迁移）。"""
    try:
        from sqlalchemy import inspect as sa_inspect

        cols = await db.run_sync(
            lambda session: [
                c["name"] for c in sa_inspect(session.bind).get_columns("video_cache")
            ]
        )
        if "norm_title" not in cols:
            logger.info("video_cache 缺少 norm_title 列，执行迁移...")
            await db.execute(text("ALTER TABLE video_cache ADD COLUMN norm_title VARCHAR"))
            await db.commit()
            try:
                await db.execute(text("CREATE INDEX ix_video_cache_norm_title ON video_cache(norm_title)"))
                await db.commit()
            except Exception:
                logger.warning("norm_title 索引可能已存在")
        else:
            # 列已存在但可能无索引
            indexes = await db.run_sync(
                lambda session: {
                    idx["name"] for idx in sa_inspect(session.bind).get_indexes("video_cache")
                }
            )
            if "ix_video_cache_norm_title" not in indexes:
                try:
                    await db.execute(text("CREATE INDEX ix_video_cache_norm_title ON video_cache(norm_title)"))
                    await db.commit()
                except Exception:
                    pass

        # 先用 SQL 表达式批量回填 norm_title（比 Python 循环快得多）
        null_count_result = await db.execute(
            select(func.count())
            .select_from(VideoCache)
            .where(VideoCache.norm_title.is_(None))
        )
        null_count = null_count_result.scalar_one()
        if null_count:
            logger.info("video_cache 有 %d 条 norm_title 为空，执行 SQL 批量回填", null_count)
            cleaned = func.trim(
                func.lower(
                    func.replace(
                        func.replace(
                            func.replace(func.replace(VideoCache.title, "《", ""), "》", ""),
                            "<",
                            "",
                        ),
                        ">",
                        "",
                    )
                )
            )
            await db.execute(
                VideoCache.__table__.update()
                .where(VideoCache.__table__.c.norm_title.is_(None))
                .values(norm_title=cleaned)
            )
            await db.commit()

        # 兜底：分批回填 SQL 无法处理的剩余行
        total = 0
        while True:
            rows = await db.execute(
                select(VideoCache.id, VideoCache.title)
                .where(VideoCache.norm_title.is_(None))
                .limit(5000)
            )
            updates = []
            for r in rows.all():
                updates.append({"b_id": r.id, "b_norm_title": normalize_title(r.title)})
            if not updates:
                break
            await db.execute(
                VideoCache.__table__.update()
                .where(VideoCache.__table__.c.id == bindparam("b_id"))
                .values(norm_title=bindparam("b_norm_title")),
                updates,
            )
            await db.commit()
            total += len(updates)
            if len(updates) < 5000:
                break
        if total:
            logger.info("video_cache norm_title 回填完成: %d 条", total)
    except Exception as exc:
        logger.exception("video_cache norm_title 迁移失败: %s", exc)


async def _clear_aggregated_tables(db: AsyncSession) -> None:
    """清空两张表；调用方必须在同一事务里完成重建并统一 commit/rollback。

    旧数据在提交前仍对读请求可见（MVCC），因此不会出现“清空后全站空白”的窗口。
    """
    await db.execute(delete(AggregatedSource))
    await db.execute(delete(AggregatedVideoV3))


async def _reconcile_source_counts(db: AsyncSession) -> int:
    """用 aggregated_sources 的事实回填 source_count，返回修正行数。

    视频表与来源表是两条独立 INSERT，但都读 video_cache。READ COMMITTED 下每条
    语句各取一个新快照：重建窗口里爬虫新写入的行会被来源语句看到、却不在视频语句
    的统计里，产出 source_count 与实际来源数不一致的聚合行（2026-12-13 的重建就
    出现过 1 行）。这里以来源表为准回填，让不变量恒成立，且只写有偏差的行。

    没有把整个重建放进 REPEATABLE READ：同一事务里还会全量更新
    site_remote_categories（refresh_remote_source_counts），而爬虫持续在写这些行
    的 last_seen_at；REPEATABLE READ 下会直接抛
    "could not serialize access due to concurrent update"，把整次 25 分钟的重建
    在收尾阶段回滚。
    """
    result = await db.execute(
        text(
            """
            UPDATE aggregated_videos av
            SET source_count = src.cnt
            FROM (
                SELECT aggregated_video_id, count(*) AS cnt
                FROM aggregated_sources
                GROUP BY aggregated_video_id
            ) src
            WHERE src.aggregated_video_id = av.id
              AND av.source_count <> src.cnt
            """
        )
    )
    fixed = int(result.rowcount or 0)
    if fixed:
        logger.info("聚合重建回填 source_count: %d 行", fixed)
    return fixed


async def _rebuild_aggregated_tables_pg(
    db: AsyncSession, *, commit: bool = True
) -> bool:
    """PostgreSQL 优化路径：用 INSERT ... SELECT + CTE 全量重建。

    复用 mv_aggregated_videos 的聚合逻辑，但写入普通表。
    使用事务确保两个表同时成功或失败，避免数据不一致。
    """
    await acquire_projection_lock(db)
    await _clear_aggregated_tables(db)

    now = _utcnow()

    # PostgreSQL 优化器在大量数据聚合时可能触发 mergejoin bug，先禁用
    await db.execute(text("SET LOCAL enable_mergejoin = off"))

    # 1. 重建 aggregated_videos
    sql_videos = text("""
        INSERT INTO aggregated_videos
            (title, year, poster_url, norm_title, latest_updated_at, source_count, cached_at)
        WITH
        norm AS (
            -- 分组键钉到 COLLATE "C"（字节序）：本机库的 libc collation 是
            -- Chinese (Simplified)_China.936，strcoll 不保证全序，排序后相等键
            -- 可能不相邻，GroupAggregate 会把同一组拆成两行（字节完全相同也能
            -- 拆），撞上 (norm_title, year) 唯一索引。字节序同时也是唯一索引的
            -- 比较语义，两边口径一致。
            SELECT
                vc.title COLLATE "C" AS title,
                vc.year,
                vc.poster_url,
                vc.site_id,
                vc.original_id,
                vc.type_name,
                vc.type_id,
                vc.remarks,
                vc.source_updated_at,
                COALESCE(vc.norm_title, '') COLLATE "C" AS norm_title
            FROM video_cache vc
        ),
        year_freq AS (
            SELECT
                norm_title,
                year,
                COUNT(*) AS freq,
                ROW_NUMBER() OVER (
                    PARTITION BY norm_title
                    ORDER BY COUNT(*) DESC, year DESC
                ) AS rn
            FROM norm
            WHERE year IS NOT NULL
            GROUP BY norm_title, year
        ),
        best_year AS (
            SELECT norm_title, year AS best_year
            FROM year_freq
            WHERE rn = 1
        ),
        merged AS (
            -- 先回填 year，再按 (norm_title, year) 聚合：否则「有年份」与
            -- 「无年份」两批记录会各自成桶，回填后撞成同一个 key 产生重复行。
            SELECT
                n.title,
                COALESCE(n.year, byw.best_year) AS year,
                n.poster_url,
                n.norm_title,
                n.source_updated_at
            FROM norm n
            LEFT JOIN best_year byw ON byw.norm_title = n.norm_title
        ),
        title_stats AS (
            -- 同一组里可能同时有「片名」和「片名【影视解说】」等标题变体。
            -- 先把 (norm_title, year, title) 收成一层，再在外层按组选出代表标题：
            -- 解说/预告这类本体外的标题排最后，避免 2 个解说源把 18 个正片源的
            -- 片名顶掉（历史行为是 MAX(title)，字典序上「片名【影视解说】」恒大于
            -- 「片名」，解说版必然胜出）。
            SELECT
                norm_title,
                year,
                title,
                COUNT(*) AS freq,
                MAX(poster_url) AS poster_url,
                MAX(source_updated_at) AS latest_updated_at,
                (title ~ :non_work_title_re) AS non_work
            FROM merged
            GROUP BY norm_title, year, title
        ),
        combined AS (
            -- 单趟完成：再 join 回 merged 会让 year 的 NULL 比较退化成嵌套循环
            -- （IS NOT DISTINCT FROM 不是 hashjoinable，实测 20 分钟只写 1MB）。
            -- ORDER BY 与 Python 侧 pick_group_title / _title_rank 同一口径。
            SELECT
                (array_agg(
                    title
                    ORDER BY non_work, freq DESC, length(title), title
                ))[1] AS title,
                year,
                norm_title,
                MAX(poster_url) AS poster_url,
                MAX(latest_updated_at) AS latest_updated_at,
                SUM(freq) AS source_count
            FROM title_stats
            GROUP BY norm_title, year
        )
        SELECT
            title,
            year,
            poster_url,
            norm_title,
            latest_updated_at,
            source_count,
            :cached_at AS cached_at
        FROM combined
    """)
    
    # 2. 重建 aggregated_sources：通过 (norm_title, year) 回关联 video_cache
    sql_sources = text(f"""
        INSERT INTO aggregated_sources
            (aggregated_video_id, site_id, original_id, site_name, type_name, type_id, remote_category_id, remarks, updated_at)
        {_SOURCE_ROWS_SELECT}
    """)

    # 清空、视频、来源必须在同一个事务内：中途失败或进程重启会整体回滚，
    # 旧聚合数据继续对读请求可见，不会留下“有视频、无来源”的孤儿行。
    try:
        await db.execute(
            sql_videos,
            {"cached_at": now, "non_work_title_re": NON_WORK_TITLE_PATTERN},
        )
        # 同事务内 sources 依赖刚插入的视频行；SET LOCAL 在提交前始终有效。
        await db.execute(sql_sources)
        await _reconcile_source_counts(db)
        if commit:
            await db.commit()
        return True
    except Exception:
        await db.rollback()
        raise



async def repair_orphan_aggregate_sources(db: AsyncSession) -> dict[str, int]:
    """补齐“有视频、无来源”的历史孤儿；启动时后台调用。

    这是一个幂等兜底，不替代原子重建。返回修复前后的孤儿数与补入来源数。
    """
    orphan_sql = text(
        """
        SELECT count(*) FROM aggregated_videos av
        WHERE NOT EXISTS (
            SELECT 1 FROM aggregated_sources s
            WHERE s.aggregated_video_id = av.id
        )
        """
    )
    before = int((await db.execute(orphan_sql)).scalar_one() or 0)
    if before == 0:
        return {"orphan_before": 0, "orphan_after": 0, "sources_inserted": 0, "source_count_fixed": 0}

    # 与 refresh_aggregated_view 使用同一 advisory key，但用事务级锁，
    # 这样测试库/当前 session 也会被正确串行化。
    acquired = bool(
        await db.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"),
            {"key": _AGGREGATED_ADVISORY_LOCK},
        )
    )
    if not acquired:
        await db.rollback()
        return {"orphan_before": before, "orphan_after": before, "sources_inserted": 0, "source_count_fixed": 0}
    # 拿锁后重新确认，避免等锁期间已有其他刷新补齐。
    before = int((await db.execute(orphan_sql)).scalar_one() or 0)
    if before == 0:
        await db.rollback()
        return {"orphan_before": 0, "orphan_after": 0, "sources_inserted": 0, "source_count_fixed": 0}

    await acquire_projection_lock(db)
    orphan_video_ids = [
        int(row[0])
        for row in (
            await db.execute(
                text(
                    """
                    SELECT av.id FROM aggregated_videos av
                    WHERE NOT EXISTS (
                        SELECT 1 FROM aggregated_sources s
                        WHERE s.aggregated_video_id = av.id
                    )
                    """
                )
            )
        ).all()
    ]
    try:
        await db.execute(text("SET LOCAL enable_mergejoin = off"))
        await db.execute(text("LOCK TABLE aggregated_videos, aggregated_sources IN SHARE MODE"))
        insert_result = await db.execute(
            text(
                f"""
                INSERT INTO aggregated_sources
                    (aggregated_video_id, site_id, original_id, site_name,
                     type_name, type_id, remote_category_id, remarks, updated_at)
                {_SOURCE_ROWS_SELECT}
                WHERE NOT EXISTS (
                    SELECT 1 FROM aggregated_sources existing
                    WHERE existing.aggregated_video_id = av.id
                )
                ON CONFLICT (aggregated_video_id, site_id, original_id) DO NOTHING
                """
            )
        )
        inserted = int(insert_result.rowcount or 0)
        count_result = await db.execute(
            text(
                """
                UPDATE aggregated_videos av
                SET source_count = counts.cnt
                FROM (
                    SELECT aggregated_video_id, count(*) AS cnt
                    FROM aggregated_sources
                    GROUP BY aggregated_video_id
                ) counts
                WHERE av.id = counts.aggregated_video_id
                  AND av.source_count <> counts.cnt
                """
            )
        )
        fixed = int(count_result.rowcount or 0)
        await recompute_video_categories(db, orphan_video_ids)
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    after = int((await db.execute(orphan_sql)).scalar_one() or 0)
    logger.info(
        "孤儿来源修复完成: before=%d after=%d inserted=%d source_count_fixed=%d",
        before,
        after,
        inserted,
        fixed,
    )
    return {
        "orphan_before": before,
        "orphan_after": after,
        "sources_inserted": inserted,
        "source_count_fixed": fixed,
    }


async def recover_pending_cleanup_titles(db: AsyncSession) -> int:
    """把旧版清理恢复标记迁入聚合待办表（兼容升级）。

    新代码在删除 video_cache 的同一事务里直接写 aggregated_dirty_titles；
    cleanup_recovery_titles 只用于升级前遗留的数据，启动时搬到待办表后删除。
    """
    result = await db.execute(select(CleanupRecoveryTitle.norm_title))
    titles = {row[0] for row in result.all() if row[0]}
    if not titles:
        return 0

    from app.services.catalog.aggregation_queue import (
        mark_dirty_titles,
        notify_aggregation_dirty,
    )

    await mark_dirty_titles(db, titles)
    await db.execute(
        delete(CleanupRecoveryTitle).where(
            CleanupRecoveryTitle.norm_title.in_(titles)
        )
    )
    await db.commit()
    notify_aggregation_dirty()
    logger.info("清理恢复标记已迁入聚合待办: %d 个标题", len(titles))
    return len(titles)


async def audit_stale_aggregate_sources(db: AsyncSession) -> int:
    """只读审计：聚合来源指向了不存在的 video_cache 行。"""
    return int(
        (
            await db.execute(
                text(
                    """
                    SELECT count(*)
                    FROM aggregated_sources s
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM video_cache vc
                        WHERE vc.site_id = s.site_id
                          AND vc.original_id = s.original_id
                    )
                    """
                )
            )
        ).scalar_one()
        or 0
    )


async def incrementally_update_aggregated_tables(
    db: AsyncSession, affected_norm_titles: set[str]
) -> bool:
    """增量更新聚合中间表：只重算受影响的 norm_title 组。"""
    if not affected_norm_titles:
        return True

    logger.info("开始增量更新聚合中间表，受影响 norm_title 数量: %d", len(affected_norm_titles))

    try:
        await acquire_projection_lock(db)
        site_result = await db.execute(select(Site.id, Site.name))
        site_name_map: dict[int, str | None] = {r.id: r.name for r in site_result.all()}
        remote_rows = await db.execute(
            select(
                SiteRemoteCategory.id,
                SiteRemoteCategory.site_id,
                SiteRemoteCategory.remote_id,
            ).where(SiteRemoteCategory.site_id.in_(site_name_map))
        )
        remote_id_map = {
            (site_id, remote_id): remote_pk
            for remote_pk, site_id, remote_id in remote_rows.all()
        }
        now = _utcnow()
        src_table = AggregatedSource.__table__

        # 1. 删除已有聚合行（级联删 sources）
        await db.execute(
            delete(AggregatedVideoV3).where(
                AggregatedVideoV3.norm_title.in_(list(affected_norm_titles))
            )
        )

        # 2. 查询这些 norm_title 的原始记录
        result = await db.execute(
            select(VideoCache).where(VideoCache.norm_title.in_(list(affected_norm_titles)))
        )
        records = result.scalars().all()
        if not records:
            logger.info("增量聚合无对应原始记录，提交删除后跳过")
            await db.commit()
            return True

        # 3. 聚合去重（含 year=None 回填）；分类投影由来源事实单独维护。
        sorted_items = _aggregate_records(records, site_name_map)

        # 4. 插入 aggregated_videos，用 RETURNING 取回 id
        id_map: dict[tuple[str, int | None], int] = {}
        for i in range(0, len(sorted_items), _INSERT_BATCH):
            batch = sorted_items[i : i + _INSERT_BATCH]
            video_rows = []
            for norm, year, item, lu in batch:
                video_rows.append({
                    "title": item["title"],
                    "year": item["year"],
                    "poster_url": item["poster_url"],
                    "norm_title": norm,
                    "latest_updated_at": lu or None,
                    "source_count": len(item["sources"]),
                    "cached_at": now,
                })

            # 用 upsert 兜底：清理/爬虫可能并发写同一 (norm_title, year)，
            # 单纯 INSERT 会撞唯一索引导致整次增量失败（线上已多次出现）。
            await db.execute(
                text(
                    """
                    INSERT INTO aggregated_videos
                        (title, year, poster_url, norm_title, latest_updated_at,
                         source_count, cached_at)
                    VALUES (:title, :year, :poster_url, :norm_title,
                            :latest_updated_at, :source_count, :cached_at)
                    ON CONFLICT (norm_title, (COALESCE(year, -1)))
                    DO UPDATE SET
                        title = EXCLUDED.title,
                        year = EXCLUDED.year,
                        poster_url = EXCLUDED.poster_url,
                        latest_updated_at = EXCLUDED.latest_updated_at,
                        source_count = EXCLUDED.source_count,
                        cached_at = EXCLUDED.cached_at
                    """
                ),
                video_rows,
            )

            batch_norms = {row["norm_title"] for row in video_rows}
            id_rows = (
                await db.execute(
                    select(
                        AggregatedVideoV3.id,
                        AggregatedVideoV3.norm_title,
                        AggregatedVideoV3.year,
                    ).where(AggregatedVideoV3.norm_title.in_(batch_norms))
                )
            ).all()
            for row in id_rows:
                id_map[(row[1], row[2])] = row[0]

        # 5. 插入 aggregated_sources
        source_rows = []
        for norm, year, item, _ in sorted_items:
            vid = id_map.get((norm, year))
            if vid is None:
                continue
            for s in item["sources"]:
                source_rows.append({
                    "aggregated_video_id": vid,
                    "site_id": s["site_id"],
                    "original_id": s["original_id"],
                    "site_name": s.get("site_name"),
                    "type_name": s.get("type"),
                    "type_id": s.get("type_id"),
                    "remote_category_id": remote_id_map.get(
                        (s.get("site_id"), str(s.get("type_id")))
                    ),
                    "remarks": s.get("remarks"),
                    "updated_at": s.get("updated_at"),
                })
                if len(source_rows) >= _INSERT_BATCH:
                    await db.execute(src_table.insert(), source_rows)
                    source_rows = []
        if source_rows:
            await db.execute(src_table.insert(), source_rows)

        # 新视频 ID 已确定，直接由来源事实维护唯一分类投影。
        await recompute_video_categories(db, list(id_map.values()))

        from app.services.catalog.category_links import refresh_remote_source_counts

        affected_sites = sorted(
            {
                int(s["site_id"])
                for _, _, item, _ in sorted_items
                for s in item["sources"]
                if s.get("site_id") is not None
            }
        )
        await refresh_remote_source_counts(db, affected_sites)
        await db.commit()

        # 新聚合结果入补全队列：worker 按 work_key 判断，已补全的会直接跳过，
        # 所以“旧片新增来源”不会重复请求 TMDB。
        try:
            from app.services.enrichment import enqueue_works

            queued = enqueue_works(
                [(norm, year) for norm, year, _item, _lu in sorted_items]
            )
            if queued:
                logger.info("补全队列新增 %d 个作品", queued)
        except Exception:
            logger.warning("补全入队失败（不影响聚合）", exc_info=True)

        logger.info("增量聚合完成: videos=%d, sources=%d", len(sorted_items), sum(len(item["sources"]) for _, _, item, _ in sorted_items))
        return True

    except Exception as exc:
        await db.rollback()
        logger.exception("增量聚合失败，已回滚本轮聚合: %s", exc)
        return False


async def rebuild_aggregated_tables(db: AsyncSession) -> bool:
    """全量重建 aggregated_videos / aggregated_sources 中间表（PostgreSQL 路径）。"""
    try:
        logger.info("开始重建聚合中间表...")

        # 重建 SQL 直接按 video_cache.norm_title 分组（与增量路径同一个 key）。
        # 存量行可能是旧版归一化写的，先按当前 normalize_title 对齐。
        synced = await sync_video_cache_norm_titles(db)
        if synced:
            logger.info("重建前同步 norm_title: %d 条", synced)

        # 视频、来源、统计与分类投影在同一事务发布；失败恢复整组旧读模型。
        ok = await _rebuild_aggregated_tables_pg(db, commit=False)
        if ok:
            from app.services.catalog.category_links import refresh_remote_source_counts

            await refresh_remote_source_counts(db)
            await backfill_video_categories(db)
            await db.commit()
            logger.info("聚合中间表与分类投影重建完成")
        return ok

    except Exception as exc:
        await db.rollback()
        logger.exception("聚合中间表重建失败: %s", exc)
        return False


async def rebuild_recommended_videos_core(
    db: AsyncSession, *, delete_existing: bool = True
) -> int:
    """在调用方事务内重算推荐表；不 commit，供换表事务和独立入口共用。"""
    parent_result = await db.execute(
        select(SystemCategory.name, SystemCategory.id)
        .where(SystemCategory.parent_id.is_(None))
        .where(SystemCategory.name.in_(["电影", "连续剧", "综艺", "动漫"]))
    )
    parent_info = {r[0]: r[1] for r in parent_result.all()}
    parent_names = list(parent_info.keys())
    if not parent_names:
        logger.warning("未找到目标父分类，跳过推荐表重建")
        if delete_existing:
            await db.execute(delete(RecommendedVideo))
        return 0

    child_result = await db.execute(
        select(SystemCategory.name, SystemCategory.parent_id).where(
            SystemCategory.parent_id.isnot(None)
        )
    )
    child_to_parent_id = {r[0]: r[1] for r in child_result.all()}

    parent_child_names: dict[str, list[str]] = {p: [] for p in parent_names}
    for child_name, parent_id in child_to_parent_id.items():
        for pname, pid in parent_info.items():
            if parent_id == pid:
                parent_child_names[pname].append(child_name)
                break

    limits = {"电影": 6, "连续剧": 3, "综艺": 3, "动漫": 3}
    parent_order = {"电影": 1, "连续剧": 2, "综艺": 3, "动漫": 4}

    if delete_existing:
        await db.execute(delete(RecommendedVideo))

    insert_rows = []
    for parent_name in sorted(parent_names, key=lambda p: parent_order.get(p, 99)):
        child_names = parent_child_names.get(parent_name, [])
        if not child_names:
            continue
        limit = limits.get(parent_name, 3)

        subq = (
            select(AggregatedSource.aggregated_video_id)
            .where(AggregatedSource.type_name.in_(child_names))
        )
        videos = await db.execute(
            select(AggregatedVideoV3)
            .where(AggregatedVideoV3.id.in_(subq))
            .order_by(desc(AggregatedVideoV3.latest_updated_at))
            .limit(limit * 2)
            .options(selectinload(AggregatedVideoV3.sources_rel))
        )

        items: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for v in videos.scalars():
            has_parent = any(
                child_to_parent_id.get(s.type_name) == parent_info[parent_name]
                for s in v.sources_rel
                if s.type_name
            )
            if not has_parent:
                continue
            key = (v.title, parent_name)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "aggregated_video_id": v.id,
                    "title": v.title,
                    "year": v.year,
                    "poster_url": v.poster_url,
                    "latest_updated_at": v.latest_updated_at,
                    "source_count": v.source_count,
                    "sources": [
                        {
                            "site_id": s.site_id,
                            "site_name": s.site_name,
                            "original_id": s.original_id,
                            "type": s.type_name,
                            "type_id": s.type_id,
                            "remarks": s.remarks,
                            "updated_at": s.updated_at,
                        }
                        for s in v.sources_rel
                    ],
                    "parent_name": parent_name,
                }
            )
            if len(items) >= limit:
                break

        for rn, item in enumerate(items, start=1):
            insert_rows.append(
                {
                    "aggregated_video_id": item["aggregated_video_id"],
                    "title": item["title"],
                    "year": item["year"],
                    "poster_url": item["poster_url"],
                    "latest_updated_at": item["latest_updated_at"],
                    "source_count": item["source_count"],
                    "sources": item["sources"],
                    "parent_name": item["parent_name"],
                    "rn": rn,
                }
            )

    if insert_rows:
        await db.execute(RecommendedVideo.__table__.insert(), insert_rows)
    return len(insert_rows)


async def rebuild_recommended_videos(db: AsyncSession) -> bool:
    """轻量重建 recommended_videos 预计算推荐表（独立入口，自行提交）。"""
    try:
        logger.info("开始重建推荐中间表...")
        count = await rebuild_recommended_videos_core(db)
        await db.commit()
        logger.info("推荐中间表重建完成: items=%d", count)
        return True
    except Exception as exc:
        logger.exception("推荐中间表重建失败: %s", exc)
        await db.rollback()
        return False


# ------------------------------------------------------------------
# 兼容入口：crawler / cleanup 仍调用 refresh_aggregated_view
# ------------------------------------------------------------------

async def refresh_aggregated_view(
    db: AsyncSession, affected_norm_titles: set[str] | None = None
) -> bool:
    """刷新聚合缓存。

    传入 affected_norm_titles 时做增量更新，否则全量重建。
    同一时间只允许一个刷新任务执行。
    如果全局操作锁被占用（删除站点/全量刮削/补全 videolist），跳过本次刷新。
    """
    global _last_recommended_refresh_at
    # 检查全局操作锁
    current_op = is_operation_in_progress()
    if current_op:
        logger.warning(
            "全局操作正在进行中: %s，跳过本次聚合缓存刷新",
            current_op,
        )
        return False

    async with _aggregated_advisory_guard() as acquired:
        if not acquired:
            logger.warning("另一个进程正在重建聚合表，跳过本次刷新")
            return False
        async with _aggregated_refresh_lock:
            try:
                if affected_norm_titles:
                    # 受影响标题过多不再降级为全量重建：按批由聚合 worker 分批调用，
                    # 全量重建只保留给手动/离线/空表自愈路径。
                    ok1 = await incrementally_update_aggregated_tables(
                        db, affected_norm_titles
                    )
                else:
                    ok1 = await rebuild_aggregated_tables(db)

                if not ok1:
                    return False
                # 全量重建已在 rebuild_aggregated_tables 里回填过视频级分类，
                # 这里不要再补一遍（21 万行 ×2 会把重建时间拖长一倍）。
                if affected_norm_titles:
                    now = time.monotonic()
                    if (
                        now - _last_recommended_refresh_at
                        < RECOMMENDED_VIDEOS_REFRESH_INTERVAL_SECONDS
                    ):
                        return True
                ok2 = await rebuild_recommended_videos(db)
                if ok2:
                    _last_recommended_refresh_at = time.monotonic()
                return ok2
            except Exception as exc:
                logger.exception("刷新聚合缓存失败: %s", exc)
                return False


# ------------------------------------------------------------------
# 物化视图刷新（fallback，保留兼容）
# ------------------------------------------------------------------

async def refresh_materialized_views(db) -> bool:
    """刷新 PostgreSQL 物化视图 mv_aggregated_videos / mv_recommended_videos。

    当新表逻辑不可用时作为 fallback。
    """
    try:
        # 禁用 mergejoin 避免 PostgreSQL 优化器 bug（"mergejoin input data is out of order"）
        await db.execute(text("SET LOCAL enable_mergejoin = off"))
        await db.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_aggregated_videos"))
        await db.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_recommended_videos"))
        await db.commit()
        logger.info("物化视图刷新完成")
        return True
    except Exception as exc:
        logger.warning("物化视图并发刷新失败: %s", exc)
        try:
            await db.execute(text("SET LOCAL enable_mergejoin = off"))
            await db.execute(text("REFRESH MATERIALIZED VIEW mv_aggregated_videos"))
            await db.execute(text("REFRESH MATERIALIZED VIEW mv_recommended_videos"))
            await db.commit()
            logger.info("物化视图非并发刷新完成")
            return True
        except Exception as exc2:
            logger.error("物化视图刷新彻底失败: %s", exc2)
            return False


async def audit_aggregation_integrity(db: AsyncSession) -> dict[str, int]:
    """只读检查聚合表之间必须成立的数据不变量，不修改或提交事务。"""
    result = await db.execute(
        text(
            """
            SELECT
                (SELECT count(*) FROM (
                    SELECT norm_title, COALESCE(year, -1) AS normalized_year
                    FROM aggregated_videos
                    GROUP BY norm_title, COALESCE(year, -1)
                    HAVING count(*) > 1
                ) AS duplicates) AS duplicate_keys,
                (SELECT count(*)
                 FROM aggregated_videos av
                 WHERE NOT EXISTS (
                     SELECT 1 FROM aggregated_sources s
                     WHERE s.aggregated_video_id = av.id
                 )) AS orphan_videos,
                (SELECT count(*)
                 FROM aggregated_sources s
                 WHERE NOT EXISTS (
                     SELECT 1 FROM aggregated_videos av
                     WHERE av.id = s.aggregated_video_id
                 )) AS dangling_sources,
                (SELECT count(*)
                 FROM aggregated_videos av
                 WHERE av.source_count <> (
                     SELECT count(*) FROM aggregated_sources s
                     WHERE s.aggregated_video_id = av.id
                 )) AS source_count_mismatch,
                (SELECT count(*) FROM (
                    SELECT aggregated_video_id, site_id, original_id
                    FROM aggregated_sources
                    GROUP BY aggregated_video_id, site_id, original_id
                    HAVING count(*) > 1
                ) AS duplicates) AS duplicate_sources,
                (SELECT count(*)
                 FROM aggregated_videos
                 WHERE btrim(norm_title) = '') AS empty_norm_titles
            """
        )
    )
    row = result.mappings().one()
    counts = {key: int(value) for key, value in row.items()}
    identity_rows = (
        await db.execute(
            text(
                """
                SELECT
                    (SELECT count(*)
                     FROM aggregated_sources s
                     JOIN site_remote_categories rc
                       ON rc.site_id = s.site_id
                      AND rc.remote_id = s.type_id::text
                     WHERE s.remote_category_id IS DISTINCT FROM rc.id
                    ) AS remote_category_mismatch,
                    (SELECT count(*)
                     FROM site_category_links l
                     JOIN site_remote_categories rc
                       ON rc.site_id = l.site_id
                      AND rc.remote_id = l.remote_id
                     WHERE l.remote_category_id IS DISTINCT FROM rc.id
                    ) AS link_remote_category_mismatch
                """
            )
        )
    ).mappings().one()
    counts.update({key: int(value) for key, value in identity_rows.items()})
    counts["video_category_diff"] = int(
        (
            await db.execute(
                text(
                    """
                    WITH votes AS (
                        SELECT s.aggregated_video_id AS video_id,
                               l.system_category_id AS category_id,
                               sc.sort AS sort,
                               sc.name AS name,
                               count(*) AS vote_count
                        FROM aggregated_sources s
                        JOIN site_category_links l
                          ON l.remote_category_id = s.remote_category_id
                        JOIN system_categories sc ON sc.id = l.system_category_id
                        WHERE s.remote_category_id IS NOT NULL
                        GROUP BY s.aggregated_video_id, l.system_category_id, sc.sort, sc.name
                    ),
                    picked AS (
                        SELECT DISTINCT ON (video_id) video_id, category_id
                        FROM votes
                        ORDER BY video_id, vote_count DESC, sort ASC, name ASC
                    ),
                    expected AS (
                        SELECT p.video_id, p.category_id,
                               NULLIF(v.latest_updated_at, '')::timestamptz AS latest_updated_at
                        FROM picked p
                        JOIN aggregated_videos v ON v.id = p.video_id
                    ),
                    differences AS (
                        (SELECT * FROM expected
                         EXCEPT
                         SELECT video_id, category_id, latest_updated_at FROM video_categories)
                        UNION ALL
                        (SELECT video_id, category_id, latest_updated_at FROM video_categories
                         EXCEPT
                         SELECT * FROM expected)
                    )
                    SELECT count(*) FROM differences
                    """
                )
            )
        ).scalar_one()
        or 0
    )
    legacy = (
        await db.execute(
            text(
                """
                SELECT
                    (SELECT count(*) FROM information_schema.columns
                     WHERE table_schema = 'public'
                       AND table_name = 'aggregated_videos'
                       AND column_name = 'system_category')
                  + (SELECT count(*) FROM pg_trigger
                     WHERE tgname IN (
                         'trg_sync_video_categories_insert',
                         'trg_sync_video_categories_update'
                     ))
                  + (SELECT count(*) FROM pg_proc
                     WHERE proname = 'sync_video_categories_from_legacy')
                  + (SELECT count(*) FROM pg_indexes
                     WHERE schemaname = 'public'
                       AND indexname IN (
                           'ix_aggregated_videos_category',
                           'ix_aggregated_videos_cat_updated'
                     )) AS legacy_category_schema
                """
            )
        )
    ).mappings().one()
    counts.update({key: int(value) for key, value in legacy.items()})
    return counts
