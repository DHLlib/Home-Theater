"""聚合表全量重建：影子表 + 按 norm_title 分桶 + 原子换表。

设计约束：
- 构建期间旧聚合表继续服务读取；换表是一个短事务。
- 影子表先只做堆表写入，加载完成后一次性建索引/约束。
- 聚合 worker 在重建期间只登记 dirty、不消费；重建状态持久化在 app_config。
- 不保留旧 aggregated_videos.id；相关派生表/用户表在换表时显式处理。
- 换表前校验影子表完整性；索引/约束名称与生产库清单一致，避免启动时
  CREATE INDEX IF NOT EXISTS 再建出重复索引。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from typing import Any, Awaitable, Callable

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    AGGREGATION_GENERATION_KEY,
    AGGREGATION_REBUILD_BUCKET_TARGET_ROWS,
    AGGREGATION_REBUILD_HEARTBEAT_SECONDS,
    AGGREGATION_REBUILD_LOCK_TIMEOUT,
    AGGREGATION_REBUILD_MAINTENANCE_WORK_MEM,
    AGGREGATION_REBUILD_MAX_BUCKETS,
    AGGREGATION_REBUILD_STATE_KEY,
    AGGREGATION_REBUILD_SWAP_ATTEMPTS,
    AGGREGATION_REBUILD_SWAP_RETRY_SECONDS,
    NON_WORK_TITLE_PATTERN,
)
from app.db import async_session_factory
from app.models import AppConfig, _utcnow
from app.services.catalog.aggregator import (
    _aggregated_advisory_guard,
    rebuild_recommended_videos_core,
)
from app.services.catalog.cache_events import (
    invalidate_category_caches,
    invalidate_hidden_caches,
)
from app.services.catalog.category_links import refresh_remote_source_counts
from app.services.catalog.video_category_projection import (
    acquire_projection_lock,
)

logger = logging.getLogger(__name__)

_SHADOW_VIDEOS = "aggregated_videos_next"
_SHADOW_SOURCES = "aggregated_sources_next"
_SHADOW_CATEGORIES = "video_categories_next"

_MAIN_VIDEOS = "aggregated_videos"
_MAIN_SOURCES = "aggregated_sources"
_MAIN_CATEGORIES = "video_categories"

ProgressCallback = Callable[[int, int, dict], Awaitable[None] | None]


class RebuildCancelled(Exception):
    """合作式取消（在桶边界抛出，外层按取消清理）。"""


def _iso_now() -> str:
    return _utcnow().isoformat()


def _new_run_id() -> str:
    return uuid.uuid4().hex


# ------------------------------------------------------------------
# app_config 状态读写
# ------------------------------------------------------------------


async def _read_rebuild_state(db: AsyncSession) -> dict[str, Any] | None:
    row = await db.get(AppConfig, AGGREGATION_REBUILD_STATE_KEY)
    if row is None or not row.value:
        return None
    try:
        state = json.loads(row.value)
    except (TypeError, ValueError):
        return None
    return state if isinstance(state, dict) else None


async def _set_config_value(db: AsyncSession, key: str, value: str) -> None:
    stmt = pg_insert(AppConfig.__table__).values(
        key=key, value=value, updated_at=_utcnow()
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"],
        set_={"value": value, "updated_at": _utcnow()},
    )
    await db.execute(stmt)


async def _write_rebuild_state(db: AsyncSession, state: dict[str, Any]) -> None:
    await _set_config_value(
        db, AGGREGATION_REBUILD_STATE_KEY, json.dumps(state, ensure_ascii=False)
    )


async def _update_rebuild_state(
    db_factory, *, run_id: str | None = None, **changes: Any
) -> dict[str, Any] | None:
    """行锁内合并状态，避免心跳与桶进度互相覆盖。"""
    async with db_factory() as db:
        row = (
            await db.execute(
                select(AppConfig)
                .where(AppConfig.key == AGGREGATION_REBUILD_STATE_KEY)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or not row.value:
            return None
        try:
            state = json.loads(row.value)
        except (TypeError, ValueError):
            return None
        if not isinstance(state, dict):
            return None
        if run_id is not None and state.get("run_id") != run_id:
            return None
        state.update(changes)
        state["updated_at"] = _iso_now()
        row.value = json.dumps(state, ensure_ascii=False)
        await db.commit()
        return state


async def _clear_rebuild_state(db: AsyncSession) -> None:
    await db.execute(
        delete(AppConfig).where(AppConfig.key == AGGREGATION_REBUILD_STATE_KEY)
    )


async def _bump_generation(db: AsyncSession) -> int:
    row = (
        await db.execute(
            select(AppConfig)
            .where(AppConfig.key == AGGREGATION_GENERATION_KEY)
            .with_for_update()
        )
    ).scalar_one_or_none()
    current = 0
    if row is not None:
        try:
            current = int(row.value)
        except (TypeError, ValueError):
            current = 0
    generation = current + 1
    if row is None:
        db.add(
            AppConfig(
                key=AGGREGATION_GENERATION_KEY,
                value=str(generation),
                updated_at=_utcnow(),
            )
        )
    else:
        row.value = str(generation)
    return generation


# ------------------------------------------------------------------
# 影子表结构 / 索引清单
# ------------------------------------------------------------------

_PK_CONSTRAINTS = [
    (_SHADOW_VIDEOS, "next_aggregated_videos_pkey", "aggregated_videos_pkey", "id"),
    (
        _SHADOW_SOURCES,
        "next_aggregated_sources_pkey",
        "aggregated_sources_pkey",
        "id",
    ),
    (
        _SHADOW_CATEGORIES,
        "next_video_categories_pkey",
        "video_categories_pkey",
        "video_id",
    ),
]

_UNIQUE_CONSTRAINTS = [
    (
        _SHADOW_SOURCES,
        "next_uix_aggregated_source",
        "uix_aggregated_source",
        "(aggregated_video_id, site_id, original_id)",
    ),
]

_FK_CONSTRAINTS = [
    (
        _SHADOW_SOURCES,
        "next_aggregated_sources_aggregated_video_id_fkey",
        "aggregated_sources_aggregated_video_id_fkey",
        "FOREIGN KEY (aggregated_video_id) REFERENCES aggregated_videos_next(id) ON DELETE CASCADE",
    ),
    (
        _SHADOW_SOURCES,
        "next_aggregated_sources_site_id_fkey",
        "aggregated_sources_site_id_fkey",
        "FOREIGN KEY (site_id) REFERENCES sites(id) ON DELETE CASCADE",
    ),
    (
        _SHADOW_SOURCES,
        "next_fk_aggregated_sources_remote",
        "fk_aggregated_sources_remote",
        "FOREIGN KEY (remote_category_id) REFERENCES site_remote_categories(id) ON DELETE SET NULL",
    ),
    (
        _SHADOW_CATEGORIES,
        "next_video_categories_video_id_fkey",
        "video_categories_video_id_fkey",
        "FOREIGN KEY (video_id) REFERENCES aggregated_videos_next(id) ON DELETE CASCADE",
    ),
    (
        _SHADOW_CATEGORIES,
        "next_video_categories_category_id_fkey",
        "video_categories_category_id_fkey",
        "FOREIGN KEY (category_id) REFERENCES system_categories(id) ON DELETE CASCADE",
    ),
]

_INDEX_DDL = [
    # aggregated_videos
    (
        _SHADOW_VIDEOS,
        "next_uix_aggregated_videos_norm_year",
        "uix_aggregated_videos_norm_year",
        "CREATE UNIQUE INDEX {index} ON {table} "
        '(norm_title COLLATE "C", (COALESCE(year, -1)))',
    ),
    (
        _SHADOW_VIDEOS,
        "next_ix_aggregated_videos_norm_title",
        "ix_aggregated_videos_norm_title",
        "CREATE INDEX {index} ON {table} (norm_title)",
    ),
    (
        _SHADOW_VIDEOS,
        "next_ix_aggregated_videos_updated",
        "ix_aggregated_videos_updated",
        "CREATE INDEX {index} ON {table} (latest_updated_at)",
    ),
    (
        _SHADOW_VIDEOS,
        "next_ix_aggregated_videos_year",
        "ix_aggregated_videos_year",
        "CREATE INDEX {index} ON {table} (year)",
    ),
    (
        _SHADOW_VIDEOS,
        "next_ix_aggregated_videos_year_desc",
        "ix_aggregated_videos_year_desc",
        "CREATE INDEX {index} ON {table} (year DESC NULLS LAST, id DESC)",
    ),
    (
        _SHADOW_VIDEOS,
        "next_ix_aggregated_videos_title_trgm",
        "ix_aggregated_videos_title_trgm",
        "CREATE INDEX {index} ON {table} USING gin (title gin_trgm_ops)",
    ),
    (
        _SHADOW_VIDEOS,
        "next_ix_aggregated_videos_title_lower_pattern",
        "ix_aggregated_videos_title_lower_pattern",
        "CREATE INDEX {index} ON {table} (lower(title) text_pattern_ops)",
    ),
    (
        _SHADOW_VIDEOS,
        "next_ix_aggregated_videos_title_doubled_trgm",
        "ix_aggregated_videos_title_doubled_trgm",
        "CREATE INDEX {index} ON {table} USING gin "
        r"((regexp_replace(lower(title), '(.)', '\1\1', 'g')) gin_trgm_ops)",
    ),
    (
        _SHADOW_VIDEOS,
        "next_ix_agg_work_key_expr",
        "ix_agg_work_key_expr",
        "CREATE INDEX {index} ON {table} "
        "((norm_title || chr(31) || COALESCE(year::text, '')))",
    ),
    # aggregated_sources
    (
        _SHADOW_SOURCES,
        "next_ix_agg_sources_video_cover",
        "ix_agg_sources_video_cover",
        "CREATE INDEX {index} ON {table} "
        "(aggregated_video_id, site_id, original_id) INCLUDE (type_name)",
    ),
    (
        _SHADOW_SOURCES,
        "next_ix_aggregated_sources_remote_category",
        "ix_aggregated_sources_remote_category",
        "CREATE INDEX {index} ON {table} "
        "(remote_category_id, aggregated_video_id)",
    ),
    (
        _SHADOW_SOURCES,
        "next_ix_aggregated_sources_site_id",
        "ix_aggregated_sources_site_id",
        "CREATE INDEX {index} ON {table} (site_id)",
    ),
    (
        _SHADOW_SOURCES,
        "next_ix_aggregated_sources_site_type_id",
        "ix_aggregated_sources_site_type_id",
        "CREATE INDEX {index} ON {table} (site_id, type_name, id DESC)",
    ),
    (
        _SHADOW_SOURCES,
        "next_ix_aggregated_sources_site_type_video",
        "ix_aggregated_sources_site_type_video",
        "CREATE INDEX {index} ON {table} "
        "(site_id, type_name) INCLUDE (aggregated_video_id, type_id)",
    ),
    (
        _SHADOW_SOURCES,
        "next_ix_aggregated_sources_site_video",
        "ix_aggregated_sources_site_video",
        "CREATE INDEX {index} ON {table} (site_id, aggregated_video_id)",
    ),
    (
        _SHADOW_SOURCES,
        "next_ix_aggregated_sources_type_id",
        "ix_aggregated_sources_type_id",
        "CREATE INDEX {index} ON {table} (site_id, type_id)",
    ),
    (
        _SHADOW_SOURCES,
        "next_ix_aggregated_sources_type_name",
        "ix_aggregated_sources_type_name",
        "CREATE INDEX {index} ON {table} (type_name, site_id)",
    ),
    # video_categories
    (
        _SHADOW_CATEGORIES,
        "next_ix_video_categories_list",
        "ix_video_categories_list",
        "CREATE INDEX {index} ON {table} "
        "(category_id, latest_updated_at, video_id)",
    ),
    (
        _SHADOW_CATEGORIES,
        "next_ix_video_categories_list_desc",
        "ix_video_categories_list_desc",
        "CREATE INDEX {index} ON {table} "
        "(category_id, latest_updated_at DESC NULLS LAST, video_id DESC)",
    ),
    (
        _SHADOW_CATEGORIES,
        "next_ix_video_categories_updated",
        "ix_video_categories_updated",
        "CREATE INDEX {index} ON {table} (updated_at)",
    ),
]

_EXPECTED_INDEXES = {
    _MAIN_VIDEOS: {
        "aggregated_videos_pkey",
        "uix_aggregated_videos_norm_year",
        "ix_aggregated_videos_norm_title",
        "ix_aggregated_videos_updated",
        "ix_aggregated_videos_year",
        "ix_aggregated_videos_year_desc",
        "ix_aggregated_videos_title_trgm",
        "ix_aggregated_videos_title_lower_pattern",
        "ix_aggregated_videos_title_doubled_trgm",
        "ix_agg_work_key_expr",
    },
    _MAIN_SOURCES: {
        "aggregated_sources_pkey",
        "uix_aggregated_source",
        "ix_agg_sources_video_cover",
        "ix_aggregated_sources_remote_category",
        "ix_aggregated_sources_site_id",
        "ix_aggregated_sources_site_type_id",
        "ix_aggregated_sources_site_type_video",
        "ix_aggregated_sources_site_video",
        "ix_aggregated_sources_type_id",
        "ix_aggregated_sources_type_name",
    },
    _MAIN_CATEGORIES: {
        "video_categories_pkey",
        "ix_video_categories_list",
        "ix_video_categories_list_desc",
        "ix_video_categories_updated",
    },
}

_EXPECTED_CONSTRAINTS = {
    _MAIN_VIDEOS: {"aggregated_videos_pkey"},
    _MAIN_SOURCES: {
        "aggregated_sources_pkey",
        "uix_aggregated_source",
        "aggregated_sources_aggregated_video_id_fkey",
        "aggregated_sources_site_id_fkey",
        "fk_aggregated_sources_remote",
        # 测试/全新库由 SQLAlchemy 默认命名生成的等价外键
        "aggregated_sources_remote_category_id_fkey",
    },
    _MAIN_CATEGORIES: {
        "video_categories_pkey",
        "video_categories_video_id_fkey",
        "video_categories_category_id_fkey",
    },
}

_INBOUND_USER_TABLES = {"favorites", "play_progress", "download_tasks", "hidden_videos"}

_INBOUND_USER_FK_RULES = {
    "favorites": (
        "fk_favorites_video",
        "ALTER TABLE favorites ADD CONSTRAINT fk_favorites_video "
        "FOREIGN KEY (video_id) REFERENCES aggregated_videos(id) ON DELETE CASCADE"
    ),
    "play_progress": (
        "fk_play_progress_video",
        "ALTER TABLE play_progress ADD CONSTRAINT fk_play_progress_video "
        "FOREIGN KEY (video_id) REFERENCES aggregated_videos(id) ON DELETE CASCADE"
    ),
    "download_tasks": (
        "fk_download_tasks_video",
        "ALTER TABLE download_tasks ADD CONSTRAINT fk_download_tasks_video "
        "FOREIGN KEY (video_id) REFERENCES aggregated_videos(id) ON DELETE SET NULL"
    ),
    "hidden_videos": (
        "hidden_videos_video_id_fkey",
        "ALTER TABLE hidden_videos ADD CONSTRAINT hidden_videos_video_id_fkey "
        "FOREIGN KEY (video_id) REFERENCES aggregated_videos(id) ON DELETE CASCADE"
    ),
}


async def _assert_production_schema_covered(db: AsyncSession) -> None:
    """防止影子表漏掉生产库里新增的自定义索引/约束。"""
    tables = [_MAIN_VIDEOS, _MAIN_SOURCES, _MAIN_CATEGORIES]
    index_rows = (
        await db.execute(
            text(
                "SELECT tablename, indexname FROM pg_indexes "
                "WHERE schemaname = current_schema() "
                "AND tablename = ANY(:tables)"
            ),
            {"tables": tables},
        )
    ).all()
    actual_indexes: dict[str, set[str]] = {table: set() for table in tables}
    for table, index in index_rows:
        actual_indexes.setdefault(table, set()).add(index)
    for table, names in actual_indexes.items():
        extra = names - _EXPECTED_INDEXES.get(table, set())
        if extra:
            raise RuntimeError(
                f"生产表 {table} 上存在未纳入重建清单的索引: {sorted(extra)}"
            )

    constraint_rows = (
        await db.execute(
            text(
                "SELECT c.relname, con.conname FROM pg_constraint con "
                "JOIN pg_class c ON c.oid = con.conrelid "
                "WHERE c.relname = ANY(:tables) "
                "AND con.contype IN ('p', 'u', 'f')"
            ),
            {"tables": tables},
        )
    ).all()
    actual_constraints: dict[str, set[str]] = {table: set() for table in tables}
    for table, name in constraint_rows:
        actual_constraints.setdefault(table, set()).add(name)
    for table, names in actual_constraints.items():
        extra = names - _EXPECTED_CONSTRAINTS.get(table, set())
        if extra:
            raise RuntimeError(
                f"生产表 {table} 上存在未纳入重建清单的约束: {sorted(extra)}"
            )


async def _drop_shadow_tables(db: AsyncSession) -> None:
    for table in (_SHADOW_SOURCES, _SHADOW_CATEGORIES, _SHADOW_VIDEOS):
        await db.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))


async def _create_shadow_tables(db: AsyncSession) -> None:
    for shadow, main in (
        (_SHADOW_VIDEOS, _MAIN_VIDEOS),
        (_SHADOW_SOURCES, _MAIN_SOURCES),
        (_SHADOW_CATEGORIES, _MAIN_CATEGORIES),
    ):
        await db.execute(
            text(
                f"CREATE TABLE {shadow} ("
                f"LIKE {main} INCLUDING DEFAULTS INCLUDING GENERATED "
                "INCLUDING IDENTITY INCLUDING STORAGE INCLUDING COMPRESSION "
                "EXCLUDING INDEXES EXCLUDING CONSTRAINTS "
                "EXCLUDING COMMENTS EXCLUDING STATISTICS)"
            )
        )


async def _create_primary_keys(db: AsyncSession, table: str) -> None:
    for t, temp, canonical, cols in _PK_CONSTRAINTS:
        if t == table:
            await db.execute(
                text(
                    f"ALTER TABLE {t} ADD CONSTRAINT {temp} "
                    f"PRIMARY KEY ({cols})"
                )
            )


async def _create_indexes(db: AsyncSession, table: str) -> None:
    for t, temp, _canonical, ddl in _INDEX_DDL:
        if t == table:
            await db.execute(text(ddl.format(index=temp, table=t)))


async def _create_unique_constraints(db: AsyncSession, table: str) -> None:
    for t, temp, _canonical, cols in _UNIQUE_CONSTRAINTS:
        if t == table:
            await db.execute(
                text(f"ALTER TABLE {t} ADD CONSTRAINT {temp} UNIQUE {cols}")
            )


async def _create_foreign_keys(db: AsyncSession, table: str) -> None:
    for t, temp, _canonical, definition in _FK_CONSTRAINTS:
        if t == table:
            await db.execute(
                text(f"ALTER TABLE {t} ADD CONSTRAINT {temp} {definition}")
            )


# ------------------------------------------------------------------
# 桶边界与构建 SQL
# ------------------------------------------------------------------


async def _resolve_bucket_plan(
    db: AsyncSession,
    *,
    target_rows: int | None = None,
    max_buckets: int | None = None,
) -> tuple[list[str], int]:
    """计算范围桶边界与桶数。

    边界按 DB 默认 collation 排序，过滤条件也用同一 collation，
    这样能走 video_cache.norm_title 现有 btree 索引；分组 SQL 内部仍用
    COLLATE "C" 计算作品组，同一字节串必然落在同一个桶。
    """
    target_rows = target_rows or AGGREGATION_REBUILD_BUCKET_TARGET_ROWS
    max_buckets = max_buckets or AGGREGATION_REBUILD_MAX_BUCKETS
    total = int(
        (
            await db.execute(text("SELECT count(*) FROM video_cache"))
        ).scalar_one()
        or 0
    )
    if total <= 0:
        return [], 1
    bucket_count = max(1, min(max_buckets, math.ceil(total / target_rows)))
    if bucket_count <= 1:
        return [], 1

    rows = (
        await db.execute(
            text(
                "SELECT COALESCE(norm_title, '') AS nt, count(*) AS cnt "
                "FROM video_cache GROUP BY COALESCE(norm_title, '') ORDER BY 1"
            )
        )
    ).all()
    if len(rows) <= 1:
        return [], 1

    boundaries: list[str] = []
    target = total / bucket_count
    cumulative = int(rows[0][1] or 0)
    for nt, cnt in rows[1:]:
        if len(boundaries) >= bucket_count - 1:
            break
        if cumulative >= target:
            boundaries.append(str(nt))
            while target <= cumulative:
                target += total / bucket_count
        cumulative += int(cnt or 0)
    return boundaries, len(boundaries) + 1


def _bucket_condition(
    alias: str, lo: str | None, hi: str | None
) -> tuple[str, dict[str, str]]:
    params: dict[str, str] = {}
    if lo is None and hi is None:
        return "TRUE", params
    if lo is None:
        params["bucket_hi"] = hi  # type: ignore[assignment]
        # 第一桶必须覆盖 norm_title IS NULL 的行（分组 SQL 用 COALESCE）。
        return (
            f"({alias}.norm_title IS NULL OR {alias}.norm_title < :bucket_hi)",
            params,
        )
    params["bucket_lo"] = lo
    if hi is None:
        return f"{alias}.norm_title >= :bucket_lo", params
    params["bucket_hi"] = hi
    return (
        f"{alias}.norm_title >= :bucket_lo AND {alias}.norm_title < :bucket_hi",
        params,
    )


_INSERT_VIDEOS_SQL = """
INSERT INTO {target}
    (title, year, poster_url, norm_title, latest_updated_at, source_count, cached_at)
WITH
norm AS (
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
    WHERE {bucket_cond}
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
"""


_INSERT_SOURCES_SQL = """
INSERT INTO {target}
    (aggregated_video_id, site_id, original_id, site_name, type_name, type_id,
     remote_category_id, remarks, updated_at)
WITH
year_freq AS (
    SELECT
        COALESCE(vc.norm_title, '') COLLATE "C" AS norm_title,
        vc.year,
        COUNT(*) AS freq,
        ROW_NUMBER() OVER (
            PARTITION BY COALESCE(vc.norm_title, '') COLLATE "C"
            ORDER BY COUNT(*) DESC, vc.year DESC
        ) AS rn
    FROM video_cache vc
    WHERE vc.year IS NOT NULL AND ({bucket_cond})
    GROUP BY COALESCE(vc.norm_title, '') COLLATE "C", vc.year
),
best_year AS (
    SELECT norm_title, year AS best_year
    FROM year_freq
    WHERE rn = 1
),
source_rows AS (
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
    WHERE {bucket_cond}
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
JOIN aggregated_videos_next av
    ON av.norm_title COLLATE "C" = sr.norm_title
   AND COALESCE(av.year, -1) = COALESCE(sr.year, -1)
JOIN sites s ON s.id = sr.site_id
LEFT JOIN site_remote_categories rc
    ON rc.site_id = sr.site_id
   AND rc.remote_id = sr.type_id::text
"""


_INSERT_CATEGORIES_SQL = """
INSERT INTO video_categories_next
    (video_id, category_id, latest_updated_at, updated_at)
WITH votes AS (
    SELECT s.aggregated_video_id AS video_id,
           l.system_category_id AS category_id,
           sc.sort AS sort,
           sc.name AS name,
           count(*) AS vote_count
    FROM aggregated_sources_next s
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
)
SELECT p.video_id,
       p.category_id,
       NULLIF(v.latest_updated_at, '')::timestamptz,
       now()
FROM picked p
JOIN aggregated_videos_next v ON v.id = p.video_id
"""


async def _cleanup_shadow_sources(db: AsyncSession) -> None:
    """清理构建期间被删除站点/远程分类留下的引用，并回填 source_count。"""
    await db.execute(
        text(
            """
            UPDATE aggregated_sources_next s
            SET remote_category_id = NULL
            WHERE s.remote_category_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM site_remote_categories rc
                  WHERE rc.id = s.remote_category_id
              )
            """
        )
    )
    await db.execute(
        text(
            """
            DELETE FROM aggregated_sources_next s
            WHERE NOT EXISTS (SELECT 1 FROM sites st WHERE st.id = s.site_id)
               OR NOT EXISTS (
                  SELECT 1 FROM aggregated_videos_next v
                  WHERE v.id = s.aggregated_video_id
               )
            """
        )
    )
    await db.execute(
        text(
            """
            DELETE FROM aggregated_videos_next v
            WHERE NOT EXISTS (
                SELECT 1 FROM aggregated_sources_next s
                WHERE s.aggregated_video_id = v.id
            )
            """
        )
    )
    await db.execute(
        text(
            """
            UPDATE aggregated_videos_next av
            SET source_count = src.cnt
            FROM (
                SELECT aggregated_video_id, count(*) AS cnt
                FROM aggregated_sources_next
                GROUP BY aggregated_video_id
            ) src
            WHERE src.aggregated_video_id = av.id
              AND av.source_count <> src.cnt
            """
        )
    )


async def _validation_stats(db: AsyncSession) -> dict[str, int]:
    row = (
        await db.execute(
            text(
                """
                SELECT
                    (SELECT count(*) FROM aggregated_videos_next) AS videos,
                    (SELECT count(*) FROM aggregated_sources_next) AS sources,
                    (SELECT count(*) FROM video_categories_next) AS categories,
                    (SELECT count(*) FROM aggregated_videos_next v
                      WHERE NOT EXISTS (
                          SELECT 1 FROM aggregated_sources_next s
                          WHERE s.aggregated_video_id = v.id
                      )) AS orphan_videos,
                    (SELECT count(*) FROM aggregated_sources_next s
                      WHERE NOT EXISTS (
                          SELECT 1 FROM aggregated_videos_next v
                          WHERE v.id = s.aggregated_video_id
                      )) AS orphan_sources,
                    (SELECT count(*) FROM aggregated_videos_next v
                      WHERE v.source_count <> (
                          SELECT count(*) FROM aggregated_sources_next s
                          WHERE s.aggregated_video_id = v.id
                      )) AS count_mismatch,
                    (SELECT count(*) FROM video_categories_next vc
                      WHERE NOT EXISTS (
                          SELECT 1 FROM aggregated_videos_next v
                          WHERE v.id = vc.video_id
                      )) AS orphan_categories
                """
            )
        )
    ).mappings().one()
    return {key: int(value or 0) for key, value in row.items()}


async def _assert_shadow_valid(db: AsyncSession) -> dict[str, int]:
    stats = await _validation_stats(db)
    bad = {
        key: stats[key]
        for key in (
            "orphan_videos",
            "orphan_sources",
            "count_mismatch",
            "orphan_categories",
        )
        if stats[key]
    }
    if bad:
        raise RuntimeError(f"影子聚合表校验失败: {bad}")
    return stats


# ------------------------------------------------------------------
# 换表
# ------------------------------------------------------------------


async def _discover_inbound_fks(db: AsyncSession) -> list[tuple[str, str, str]]:
    """返回所有指向 aggregated_videos 的外键（表名、约束名、删除行为）。"""
    rows = (
        await db.execute(
            text(
                """
                SELECT
                    conrelid::regclass::text AS table_name,
                    conname,
                    CASE confdeltype
                        WHEN 'c' THEN 'CASCADE'
                        WHEN 'n' THEN 'SET NULL'
                        WHEN 'r' THEN 'RESTRICT'
                        WHEN 'd' THEN 'SET DEFAULT'
                        ELSE 'NO ACTION'
                    END AS del_action
                FROM pg_constraint
                WHERE confrelid = 'aggregated_videos'::regclass
                  AND contype = 'f'
                ORDER BY 1, 2
                """
            )
        )
    ).all()
    return [(str(table), str(name), str(action)) for table, name, action in rows]


async def _swap_shadow_tables(db: AsyncSession) -> int:
    """在调用方事务内执行换表；返回新的 aggregation generation。

    调用方必须已持有 projection 锁；本函数不 commit。
    """
    inbound = await _discover_inbound_fks(db)
    allowed_rebuilt = {
        "aggregated_sources",
        "video_categories",
        "hidden_videos",
    }
    for table_name, conname, _action in inbound:
        if (
            table_name not in _INBOUND_USER_TABLES
            and table_name not in allowed_rebuilt
        ):
            raise RuntimeError(
                f"发现未处理的 aggregated_videos 入向外键: {table_name}.{conname}"
            )
    for table_name, conname, _action in inbound:
        if table_name not in _INBOUND_USER_TABLES:
            continue
        await db.execute(
            text(f"ALTER TABLE {table_name} DROP CONSTRAINT IF EXISTS {conname}")
        )

    # 序列归属从旧表解绑，再删除旧表，避免 DROP TABLE 连带删除共享序列。
    await db.execute(
        text("ALTER SEQUENCE aggregated_videos_id_seq OWNED BY NONE")
    )
    await db.execute(
        text("ALTER SEQUENCE aggregated_sources_id_seq OWNED BY NONE")
    )

    # 先释放正式索引名/约束名：换表事务内直接删除旧聚合表（元数据操作，不扫数据）。
    await db.execute(text("DROP TABLE aggregated_sources"))
    await db.execute(text("DROP TABLE video_categories"))
    await db.execute(text("DROP TABLE aggregated_videos"))

    # 旧表删除后其索引名已释放，影子表改用正式表名。
    await db.execute(text("ALTER TABLE aggregated_videos_next RENAME TO aggregated_videos"))
    await db.execute(text("ALTER TABLE aggregated_sources_next RENAME TO aggregated_sources"))
    await db.execute(text("ALTER TABLE video_categories_next RENAME TO video_categories"))

    # 影子表默认值继续引用同一序列，挂到新表。
    await db.execute(
        text("ALTER SEQUENCE aggregated_videos_id_seq OWNED BY aggregated_videos.id")
    )
    await db.execute(
        text("ALTER SEQUENCE aggregated_sources_id_seq OWNED BY aggregated_sources.id")
    )

    # 约束/索引改回正式名称。
    for shadow, temp, canonical, _cols in _PK_CONSTRAINTS:
        await db.execute(
            text(f"ALTER TABLE {_main_table(shadow)} RENAME CONSTRAINT {temp} TO {canonical}")
        )
    for shadow, temp, canonical, _cols in _UNIQUE_CONSTRAINTS:
        await db.execute(
            text(f"ALTER TABLE {_main_table(shadow)} RENAME CONSTRAINT {temp} TO {canonical}")
        )
    for shadow, temp, canonical, _definition in _FK_CONSTRAINTS:
        await db.execute(
            text(
                f"ALTER TABLE {_main_table(shadow)} "
                f"RENAME CONSTRAINT {temp} TO {canonical}"
            )
        )
    for _shadow, temp, canonical, _ddl in _INDEX_DDL:
        await db.execute(text(f"ALTER INDEX {temp} RENAME TO {canonical}"))

    new_generation = await _bump_generation(db)

    # hidden_videos 不建影子表：清空旧投影、换绑外键；后台任务会按新表重建。
    await db.execute(text("TRUNCATE TABLE hidden_videos"))
    await db.execute(
        text(
            """
            ALTER TABLE hidden_videos
            ADD CONSTRAINT hidden_videos_video_id_fkey
            FOREIGN KEY (video_id) REFERENCES aggregated_videos(id) ON DELETE CASCADE
            """
        )
    )

    # favorites / play_progress / download_tasks：旧聚合 id 关联全部清空，保留 title/year 行。
    await db.execute(
        text("UPDATE favorites SET video_id = NULL WHERE video_id IS NOT NULL")
    )
    await db.execute(
        text("UPDATE play_progress SET video_id = NULL WHERE video_id IS NOT NULL")
    )
    await db.execute(
        text("UPDATE download_tasks SET video_id = NULL WHERE video_id IS NOT NULL")
    )
    for table_name, (_conname, ddl) in _INBOUND_USER_FK_RULES.items():
        if table_name == "hidden_videos":
            continue
        await db.execute(text(ddl))

    # 推荐表在同一个 swap 事务内按新表重算，消除旧实现里的空表窗口。
    await rebuild_recommended_videos_core(db)

    await _clear_rebuild_state(db)
    return new_generation


def _main_table(shadow: str) -> str:
    return {
        _SHADOW_VIDEOS: _MAIN_VIDEOS,
        _SHADOW_SOURCES: _MAIN_SOURCES,
        _SHADOW_CATEGORIES: _MAIN_CATEGORIES,
    }[shadow]


async def _run_swap(
    db_factory,
    *,
    progress: ProgressCallback | None,
    completed_units: int,
    total_units: int,
) -> tuple[int, dict[str, int]]:
    """分类投影 + 换表（同一事务 + projection 锁），锁冲突时短重试。"""
    last_error: Exception | None = None
    for attempt in range(1, AGGREGATION_REBUILD_SWAP_ATTEMPTS + 1):
        try:
            async with db_factory() as db:
                await acquire_projection_lock(db)
                await db.execute(
                    text(f"SET LOCAL lock_timeout = '{AGGREGATION_REBUILD_LOCK_TIMEOUT}'")
                )
                await db.execute(
                    text(
                        "SET LOCAL maintenance_work_mem = "
                        f"'{AGGREGATION_REBUILD_MAINTENANCE_WORK_MEM}'"
                    )
                )
                # 先构建分类投影（含索引/FK），再换表；全部在同一个 projection 锁内。
                await db.execute(text("DELETE FROM video_categories_next"))
                await db.execute(text(_INSERT_CATEGORIES_SQL))
                await _create_primary_keys(db, _SHADOW_CATEGORIES)
                await _create_indexes(db, _SHADOW_CATEGORIES)
                await _create_foreign_keys(db, _SHADOW_CATEGORIES)
                await db.execute(text("ANALYZE video_categories_next"))
                stats = await _assert_shadow_valid(db)
                if progress:
                    await _maybe_progress(
                        progress,
                        completed_units,
                        total_units,
                        {"phase": "swap", "attempt": attempt},
                    )
                generation = await _swap_shadow_tables(db)
                await db.commit()
                return generation, stats
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            is_lock_timeout = "lock timeout" in str(exc).lower() or "canceling statement due to lock timeout" in str(exc).lower()
            if attempt >= AGGREGATION_REBUILD_SWAP_ATTEMPTS or not is_lock_timeout:
                raise
            logger.warning(
                "聚合换表等待表锁超时（第 %d/%d 次），稍后重试: %s",
                attempt,
                AGGREGATION_REBUILD_SWAP_ATTEMPTS,
                exc,
            )
            await asyncio.sleep(AGGREGATION_REBUILD_SWAP_RETRY_SECONDS)
    raise last_error or RuntimeError("聚合换表失败")


# ------------------------------------------------------------------
# 清理 / worker 阻塞判定
# ------------------------------------------------------------------


async def _abort_shadow_build(
    db_factory, *, drop_shadow: bool = True
) -> None:
    try:
        async with db_factory() as db:
            if drop_shadow:
                await _drop_shadow_tables(db)
            await _clear_rebuild_state(db)
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("清理未完成的聚合重建状态失败", exc_info=True)


async def rebuild_blocks_dirty(db_factory) -> bool:
    """聚合 worker 是否必须暂停消费 dirty。

    只要重建状态存在且另一个连接还持有聚合 advisory lock，就说明重建仍在运行；
    拿不到锁而状态存在则清理残留状态/影子表并放行（崩溃恢复），避免 worker 永久停摆。
    """
    async with db_factory() as db:
        state = await _read_rebuild_state(db)
    if not state or state.get("status") not in ("running", "paused"):
        return False

    async with _aggregated_advisory_guard() as acquired:
        if not acquired:
            return True
        # 我们拿到了锁，说明之前持锁的进程已经不在了，状态是崩溃残留。
        logger.warning(
            "发现残留的聚合重建状态 run_id=%s，清理影子表并恢复聚合 worker",
            state.get("run_id"),
        )
        await _abort_shadow_build(db_factory, drop_shadow=True)
        return False


async def _heartbeat_loop(
    db_factory, run_id: str, stop_event: asyncio.Event
) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=AGGREGATION_REBUILD_HEARTBEAT_SECONDS,
            )
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            return
        try:
            await _update_rebuild_state(
                db_factory, run_id=run_id, heartbeat_at=time.time()
            )
        except Exception:  # noqa: BLE001
            logger.warning("聚合重建心跳写入失败", exc_info=True)


async def _maybe_progress(
    progress: ProgressCallback,
    completed: int,
    total: int,
    details: dict,
) -> None:
    try:
        result = progress(completed, total, details)
        if asyncio.iscoroutine(result):
            await result
    except Exception:  # noqa: BLE001
        logger.warning("聚合重建进度上报失败", exc_info=True)


def _check_cancel(cancel_event: asyncio.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise RebuildCancelled()


# ------------------------------------------------------------------
# 主流程
# ------------------------------------------------------------------


async def run_aggregation_rebuild(
    progress: Callable[..., Any] | None = None,
    cancel_event: asyncio.Event | None = None,
    *,
    db_factory=None,
) -> dict[str, Any]:
    """执行一次完整重建。退出时保证不残留影子表/状态（成功换表后状态已清除）。"""
    factory = db_factory or async_session_factory
    run_id = _new_run_id()
    heartbeat_stop = asyncio.Event()
    heartbeat_task: asyncio.Task | None = None
    state_written = False

    async with _aggregated_advisory_guard() as acquired:
        if not acquired:
            return {
                "state": "waiting",
                "error": "另一个进程正在重建或刷新聚合表",
            }

        try:
            # 清理上次遗留的影子表；当前进程已拿到 advisory lock，不会误删正在运行的重建。
            async with factory() as db:
                await _assert_production_schema_covered(db)
                await _drop_shadow_tables(db)
                state = {
                    "run_id": run_id,
                    "status": "running",
                    "phase": "preparing",
                    "started_at": _iso_now(),
                    "updated_at": _iso_now(),
                    "heartbeat_at": time.time(),
                    "bucket_index": 0,
                    "bucket_count": 0,
                    "boundaries": [],
                    "error": None,
                }
                await _write_rebuild_state(db, state)
                await db.commit()
            state_written = True
            heartbeat_task = asyncio.create_task(
                _heartbeat_loop(factory, run_id, heartbeat_stop),
                name="aggregation-rebuild-heartbeat",
            )

            # norm_title 迁移按版本执行一次；若脚本先于应用升级启动，在这里兜底执行。
            from app.services.catalog.aggregator import (
                ensure_video_cache_norm_titles_current,
            )

            await ensure_video_cache_norm_titles_current(factory)
            _check_cancel(cancel_event)

            async with factory() as db:
                boundaries, bucket_count = await _resolve_bucket_plan(db)
                await _create_shadow_tables(db)
                await _update_rebuild_state(
                    factory,
                    run_id=run_id,
                    phase="buckets",
                    bucket_index=0,
                    bucket_count=bucket_count,
                    boundaries=boundaries,
                    heartbeat_at=time.time(),
                )
                await db.commit()

            total_units = bucket_count * 2 + 3
            completed_units = 0
            if progress:
                await _maybe_progress(
                    progress,
                    0,
                    total_units,
                    {"phase": "videos", "bucket_count": bucket_count},
                )

            cached_at = _utcnow()
            params_common = {"non_work_title_re": NON_WORK_TITLE_PATTERN}

            # 阶段 1：视频按桶插入影子表
            for index in range(bucket_count):
                _check_cancel(cancel_event)
                lo = boundaries[index - 1] if index > 0 else None
                hi = boundaries[index] if index < len(boundaries) else None
                condition, bparams = _bucket_condition("vc", lo, hi)
                async with factory() as db:
                    await db.execute(text("SET LOCAL enable_mergejoin = off"))
                    await db.execute(
                        text(
                            _INSERT_VIDEOS_SQL.format(
                                target=_SHADOW_VIDEOS, bucket_cond=condition
                            )
                        ),
                        {**params_common, **bparams, "cached_at": cached_at},
                    )
                    await db.commit()
                completed_units += 1
                await _update_rebuild_state(
                    factory,
                    run_id=run_id,
                    bucket_index=index + 1,
                    heartbeat_at=time.time(),
                )
                if progress:
                    await _maybe_progress(
                        progress,
                        completed_units,
                        total_units,
                        {
                            "phase": "videos",
                            "bucket": index + 1,
                            "buckets": bucket_count,
                        },
                    )

            # 阶段 2：建立视频索引（sources join 依赖唯一索引/norm_title 索引）
            _check_cancel(cancel_event)
            await _update_rebuild_state(
                factory, run_id=run_id, phase="videos_indexes", heartbeat_at=time.time()
            )
            async with factory() as db:
                await db.execute(
                    text(
                        "SET LOCAL maintenance_work_mem = "
                        f"'{AGGREGATION_REBUILD_MAINTENANCE_WORK_MEM}'"
                    )
                )
                await _create_primary_keys(db, _SHADOW_VIDEOS)
                await _create_indexes(db, _SHADOW_VIDEOS)
                await db.execute(text("ANALYZE aggregated_videos_next"))
                await db.commit()
            completed_units += 1

            # 阶段 3：来源按桶插入影子表
            await _update_rebuild_state(
                factory,
                run_id=run_id,
                phase="sources",
                bucket_index=0,
                heartbeat_at=time.time(),
            )
            for index in range(bucket_count):
                _check_cancel(cancel_event)
                lo = boundaries[index - 1] if index > 0 else None
                hi = boundaries[index] if index < len(boundaries) else None
                condition, bparams = _bucket_condition("vc", lo, hi)
                async with factory() as db:
                    await db.execute(text("SET LOCAL enable_mergejoin = off"))
                    await db.execute(
                        text(
                            _INSERT_SOURCES_SQL.format(
                                target=_SHADOW_SOURCES, bucket_cond=condition
                            )
                        ),
                        bparams,
                    )
                    await db.commit()
                completed_units += 1
                await _update_rebuild_state(
                    factory,
                    run_id=run_id,
                    bucket_index=index + 1,
                    heartbeat_at=time.time(),
                )
                if progress:
                    await _maybe_progress(
                        progress,
                        completed_units,
                        total_units,
                        {
                            "phase": "sources",
                            "bucket": index + 1,
                            "buckets": bucket_count,
                        },
                    )

            # 阶段 4：来源收尾 + 索引/约束 + 校验
            _check_cancel(cancel_event)
            await _update_rebuild_state(
                factory, run_id=run_id, phase="finalize", heartbeat_at=time.time()
            )
            async with factory() as db:
                await db.execute(
                    text(
                        "SET LOCAL maintenance_work_mem = "
                        f"'{AGGREGATION_REBUILD_MAINTENANCE_WORK_MEM}'"
                    )
                )
                await _cleanup_shadow_sources(db)
                await _create_primary_keys(db, _SHADOW_SOURCES)
                await _create_unique_constraints(db, _SHADOW_SOURCES)
                await _create_indexes(db, _SHADOW_SOURCES)
                await _create_foreign_keys(db, _SHADOW_SOURCES)
                await db.execute(text("ANALYZE aggregated_sources_next"))
                await db.commit()
            completed_units += 1

            async with factory() as db:
                stats = await _assert_shadow_valid(db)
            if progress:
                await _maybe_progress(
                    progress,
                    completed_units,
                    total_units,
                    {"phase": "swap", "stats": stats},
                )

            # 阶段 5：分类投影 + 原子换表
            _check_cancel(cancel_event)
            await _update_rebuild_state(
                factory, run_id=run_id, phase="swap", heartbeat_at=time.time()
            )
            generation, stats = await _run_swap(
                factory,
                progress=progress,
                completed_units=completed_units,
                total_units=total_units,
            )
            completed_units += 1
            # 换表事务已删除重建状态；后续收尾即使失败也不影响读路径。
            state_written = False

            try:
                async with factory() as db:
                    await refresh_remote_source_counts(db)
                    await db.commit()
            except Exception:  # noqa: BLE001
                logger.warning("换表后刷新远端来源计数失败", exc_info=True)

            invalidate_category_caches()
            invalidate_hidden_caches()
            try:
                from app.services.catalog.aggregation_queue import (
                    notify_aggregation_dirty,
                )

                notify_aggregation_dirty()
            except Exception:  # noqa: BLE001
                logger.warning("通知聚合 worker 失败", exc_info=True)

            if progress:
                await _maybe_progress(
                    progress,
                    total_units,
                    total_units,
                    {"phase": "done", "generation": generation, "stats": stats},
                )
            return {
                "state": "done",
                "generation": generation,
                "stats": stats,
                "progress_completed": total_units,
                "progress_total": total_units,
                "details": {
                    "phase": "done",
                    "generation": generation,
                    "buckets": bucket_count,
                    "videos": stats.get("videos", 0),
                    "sources": stats.get("sources", 0),
                    "categories": stats.get("categories", 0),
                },
            }
        except RebuildCancelled:
            await _abort_shadow_build(factory, drop_shadow=True)
            raise asyncio.CancelledError() from None
        except asyncio.CancelledError:
            await _abort_shadow_build(factory, drop_shadow=True)
            raise
        except Exception:
            await _abort_shadow_build(factory, drop_shadow=True)
            raise
        finally:
            heartbeat_stop.set()
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            if state_written:
                # 极端情况下（例如 swap 失败且清理也失败）留状态；worker 的锁恢复会兜底。
                logger.info("聚合重建结束 run_id=%s", run_id)
