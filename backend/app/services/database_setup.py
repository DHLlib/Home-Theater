"""数据库一次性初始化与更新。

- 首次安装调用 init_database；
- 已有数据库升级调用 update_database；
- 应用启动只做运行时恢复与 schema 版本检查，不再执行 DDL/数据迁移。
"""
from __future__ import annotations

import logging

from app.config import settings
from app.constants import (
    DATABASE_MIGRATION_LOCK_KEY,
    DATABASE_SCHEMA_VERSION,
    OBSOLETE_AGGREGATE_INDEXES,
    SCHEMA_VERSION_KEY,
)
from app.db import async_session_factory, engine


DEFAULT_SYSTEM_CATEGORIES = [
    # (父分类名, 排序, [子分类])
    ("电影", 1, [
        ("动作片", 1),
        ("科幻片", 2),
        ("喜剧片", 3),
        ("爱情片", 4),
        ("剧情片", 5),
        ("战争片", 6),
        ("恐怖片", 7),
        ("伦理片", 8),
        ("纪录片", 9),
        ("动画片", 10),
        ("短片", 11),
        ("4K电影", 12),
        ("邵氏电影", 13),
        ("Netflix", 14),
    ]),
    ("连续剧", 2, [
        ("国产剧", 1),
        ("香港剧", 2),
        ("韩国剧", 3),
        ("欧美剧", 4),
        ("台湾剧", 5),
        ("日本剧", 6),
        ("泰国剧", 7),
        ("海外剧", 8),
    ]),
    ("综艺", 3, [
        ("大陆综艺", 1),
        ("港台综艺", 2),
        ("日韩综艺", 3),
        ("欧美综艺", 4),
    ]),
    ("动漫", 4, [
        ("国产动漫", 1),
        ("日韩动漫", 2),
        ("欧美动漫", 3),
        ("港台动漫", 4),
        ("海外动漫", 5),
    ]),
    ("其他", 5, [
        ("其他资源", 1),
        ("成人", 2),
    ]),
]
LATE_SYSTEM_CATEGORIES = [
    ("体育", 6, [
        ("足球", 1),
        ("篮球", 2),
        ("综合体育", 3),
    ]),
    ("短剧", 7, [
        ("古装短剧", 1),
        ("都市短剧", 2),
        ("穿越短剧", 3),
        ("恋爱短剧", 4),
        ("其他短剧", 5),
    ]),
]
async def _init_default_categories():
    """首次建库播种出厂分类；播种后打标记，用户删掉的默认分类不再复活。"""
    from sqlalchemy import select

    from app.db import async_session_factory
    from app.models import AppConfig, SystemCategory

    async with async_session_factory() as db:
        marker = await db.get(AppConfig, "system_categories_seeded")
        if marker is not None:
            return

        result = await db.execute(select(SystemCategory).limit(1))
        if result.scalar_one_or_none() is None:
            for parent_name, parent_sort, children in (
                DEFAULT_SYSTEM_CATEGORIES + LATE_SYSTEM_CATEGORIES
            ):
                parent = SystemCategory(name=parent_name, sort=parent_sort)
                db.add(parent)
                await db.flush()  # 获取 parent.id
                for child_name, child_sort in children:
                    db.add(
                        SystemCategory(
                            name=child_name,
                            parent_id=parent.id,
                            sort=child_sort,
                        )
                    )
        db.add(AppConfig(key="system_categories_seeded", value="1"))
        await db.commit()
async def _reset_legacy_category_data() -> None:
    """一次性清空旧的自动分类数据，切到「只按站点手动挂载」模型。

    用 app_config 标记保证只执行一次；用户之后新增的挂载关系不会再被清掉。
    这是破坏性迁移，启动前请先备份数据库。
    """
    from sqlalchemy import text

    from app.db import engine

    log = logging.getLogger(__name__)
    try:
        async with engine.begin() as conn:
            marker = await conn.scalar(
                text(
                    "SELECT value FROM app_config "
                    "WHERE key = 'manual_category_reset_v1'"
                )
            )
            if marker is not None:
                return
            await conn.execute(text("DELETE FROM category_aliases"))
            await conn.execute(text("DELETE FROM site_category_mappings"))
            await conn.execute(text("DELETE FROM site_category_overrides"))
            await conn.execute(text("UPDATE sites SET categories = NULL"))
            # 旧分类列由显式 REFACTOR-DATA-001 完成迁移；此处只清理旧映射。
            await conn.execute(
                text(
                    "INSERT INTO app_config (key, value, updated_at) "
                    "VALUES ('manual_category_reset_v1', '1', now()) "
                    "ON CONFLICT (key) DO NOTHING"
                )
            )
        log.info("已清空历史分类映射，切换到手动挂载模型（只执行一次）")
    except Exception as exc:
        log.warning("清空历史分类映射失败: %s", exc)
async def _fix_postgres_sequences() -> None:
    """修复 PostgreSQL 自增序列与表数据不同步的问题（常见于手动导入/迁移数据后）。"""
    if "postgresql" not in settings.database_url.lower():
        return

    from sqlalchemy import text
    from app.models import Base
    from app.db import engine

    logger = logging.getLogger(__name__)
    fixed: list[str] = []
    async with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if "id" not in table.columns:
                continue
            try:
                seq_row = await conn.execute(
                    text(
                        "SELECT pg_get_serial_sequence(:table_name, 'id') AS seq_name"
                    ),
                    {"table_name": table.name},
                )
                seq_name = seq_row.scalar()
                if not seq_name:
                    continue
                max_row = await conn.execute(
                    text(f"SELECT COALESCE(MAX(id), 0) + 1 FROM {table.name}")
                )
                next_val = max_row.scalar()
                await conn.execute(
                    text("SELECT setval(:seq_name, :next_val, false)"),
                    {"seq_name": seq_name, "next_val": next_val},
                )
                fixed.append(f"{table.name}({seq_name}={next_val})")
            except Exception as exc:
                logger.warning(f"同步 {table.name} 序列失败: {exc}")
    if fixed:
        logger.info("PostgreSQL 自增序列已同步: " + ", ".join(fixed))
    else:
        logger.info("PostgreSQL 自增序列无需同步")
async def _ensure_pg_trgm_indexes() -> None:
    """搜索 / 分类统计用到的 PostgreSQL 索引（仅 PostgreSQL）。

    搜索已从 video_cache 迁到 aggregated_videos：3 字以上靠 pg_trgm GIN，
    1–2 字靠 text_pattern_ops 前缀索引，2 字子串靠「字符加倍」表达式 trigram 索引。
    另外补一个 aggregated_sources(type_name, site_id) 供分类别名面板统计。
    DDL 幂等，启动时执行一次即可。
    """
    if "postgresql" not in settings.database_url.lower():
        return

    from sqlalchemy import text
    from app.db import engine

    logger = logging.getLogger(__name__)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            # video_cache 的 trigram 索引已移除：搜索全部走 aggregated_videos，
            # 实时回退路径只剩「聚合表为空」时才会触发。保留它反而让每次爬虫
            # upsert 都要维护一个 70MB 的 GIN 索引（写放大）。
            await conn.execute(text("DROP INDEX IF EXISTS ix_video_cache_title_trgm"))
            # 搜索改走聚合表（18 万行 vs video_cache 中的冗余副本），同样需要 trgm 索引
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_videos_title_trgm "
                    "ON aggregated_videos USING gin (title gin_trgm_ops)"
                )
            )
            # 2 字子串搜索：pg_trgm 从 2 字模式提取不出 trigram，于是索引「每字符
            # 重复两次」的标题（'白蛇' → '白白蛇蛇'），4 个字符即可命中 GIN。
            # 实测 18 万行顺序扫描 276ms → 1ms；表达式必须与
            # app/services/catalog/video_query.py 的 doubled_title_column() 完全一致。
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_videos_title_doubled_trgm "
                    "ON aggregated_videos USING gin "
                    "((regexp_replace(lower(title), '(.)', '\\1\\1', 'g')) gin_trgm_ops)"
                )
            )
            # 1–2 字搜索走 lower(title) LIKE 'kw%'，需要 text_pattern_ops 才能用上索引
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_videos_title_lower_pattern "
                    "ON aggregated_videos (lower(title) text_pattern_ops)"
                )
            )
            # 推荐表重建会按 type_name 取候选；保留该索引避免每次推荐刷新全表扫描。
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_sources_type_name "
                    "ON aggregated_sources (type_name, site_id)"
                )
            )
            # 清除失效资源：按站点+游标统计剩余行数 / 分页取待检查项。
            # 没有它时每站 count 都要全表扫描，21 站算总量要 8.5 秒。
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_video_cache_site_id_id "
                    "ON video_cache (site_id, id)"
                )
            )
            # 聚合行唯一性兜底：同一 (norm_title, year) 只应有一行。
            # 历史事故：两个后端进程同时重建聚合表，插入 11.7 万组重复，
            # 首页 key 冲突导致卡片重复 + 空位。有唯一索引会直接报错而不是静默重复。
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uix_aggregated_videos_norm_year "
                    'ON aggregated_videos (norm_title COLLATE "C", (coalesce(year, -1)))'
                )
            )
            # 按年份排序（sort=year）：必须与 ORDER BY year DESC NULLS LAST, id DESC
            # 完全一致，才能走 index-only scan（18 万行整表排序 136ms → 0.5ms）
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_videos_year_desc "
                    "ON aggregated_videos (year DESC NULLS LAST, id DESC)"
                )
            )
            # 默认列表 ORDER BY latest_updated_at DESC, id DESC；复合索引避免每次
            # 只按 updated 单列扫描后再排序（1000 条以内排序可忽略，大偏移量会放大）。
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_videos_updated_id "
                    "ON aggregated_videos (latest_updated_at DESC, id DESC)"
                )
            )
        logger.info("pg_trgm 标题索引已就绪")
    except Exception as exc:
        logger.warning(f"创建 pg_trgm 标题索引失败: {exc}")
async def _drop_obsolete_aggregate_indexes() -> None:
    """升级时清理已退役的聚合索引，避免继续承担无用的写入/磁盘成本。"""
    from sqlalchemy import text

    log = logging.getLogger(__name__)
    try:
        async with engine.begin() as conn:
            for name in OBSOLETE_AGGREGATE_INDEXES:
                await conn.execute(text(f"DROP INDEX IF EXISTS {name}"))
        log.info("退役聚合索引已清理")
    except Exception as exc:
        log.warning("清理退役聚合索引失败: %s", exc)
async def _ensure_aggregated_unique_index_collation() -> None:
    """唯一索引必须与聚合分组 SQL 一样使用 COLLATE "C" 比较 norm_title。"""
    from sqlalchemy import text

    log = logging.getLogger(__name__)
    try:
        async with engine.begin() as conn:
            current = (
                await conn.execute(
                    text(
                        "SELECT pg_get_indexdef("
                        "to_regclass('uix_aggregated_videos_norm_year'))"
                    )
                )
            ).scalar()
            if current and 'COLLATE "C"' in str(current):
                return
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "uix_aggregated_videos_norm_year_c_next "
                    "ON aggregated_videos "
                    '(norm_title COLLATE "C", (coalesce(year, -1)))'
                )
            )
            await conn.execute(
                text("DROP INDEX IF EXISTS uix_aggregated_videos_norm_year")
            )
            await conn.execute(
                text(
                    "ALTER INDEX uix_aggregated_videos_norm_year_c_next "
                    "RENAME TO uix_aggregated_videos_norm_year"
                )
            )
        log.info("聚合视频唯一索引已切换为 COLLATE \"C\" 比较")
    except Exception:
        log.exception("聚合视频唯一索引 collation 迁移失败")
async def _ensure_progress_unique_index() -> None:
    """把 play_progress 的 (title, year) 唯一索引升级为 NULLS NOT DISTINCT。

    旧约束对 year IS NULL 不生效（NULL 互不相等），无年份的片每次上报都会新插入
    一行，攒出重复后 GET /api/progress 的 scalar_one_or_none 直接 500。
    PG 15+ 支持 NULLS NOT DISTINCT，这里幂等地补一次：先去重，再重建索引。
    """
    if "postgresql" not in settings.database_url.lower():
        return

    from sqlalchemy import text

    log = logging.getLogger(__name__)
    try:
        async with engine.begin() as conn:
            flag = await conn.execute(
                text(
                    "SELECT i.indnullsnotdistinct FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE c.relname = 'uix_progress_title_year'"
                )
            )
            row = flag.first()
            if row is not None and row[0]:
                return

            # 保留每个 (title, year) 的最新一行
            deleted = await conn.execute(
                text(
                    "DELETE FROM play_progress a USING play_progress b "
                    "WHERE a.title = b.title "
                    "AND a.year IS NOT DISTINCT FROM b.year "
                    "AND (a.updated_at < b.updated_at "
                    "     OR (a.updated_at = b.updated_at AND a.id < b.id))"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE play_progress "
                    "DROP CONSTRAINT IF EXISTS uix_progress_title_year"
                )
            )
            await conn.execute(text("DROP INDEX IF EXISTS uix_progress_title_year"))
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX uix_progress_title_year "
                    "ON play_progress (title, year) NULLS NOT DISTINCT"
                )
            )
        log.info(
            "play_progress 唯一索引已升级为 NULLS NOT DISTINCT（清理重复 %s 行）",
            deleted.rowcount,
        )
    except Exception as exc:
        log.warning(f"升级 play_progress 唯一索引失败: {exc}")
async def _ensure_video_cache_detail_failure_columns() -> None:
    """补齐 video_cache 的补全失败标记列（create_all 不会给旧表加列）。"""
    from sqlalchemy import text

    from app.db import engine

    log = logging.getLogger(__name__)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE video_cache "
                    "ADD COLUMN IF NOT EXISTS detail_error VARCHAR(200)"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE video_cache "
                    "ADD COLUMN IF NOT EXISTS detail_failed_at TIMESTAMP"
                )
            )
    except Exception as exc:
        log.warning(f"初始化补全失败列失败: {exc}")
async def _ensure_recommended_video_id_column() -> None:
    """给 recommended_videos 增加 aggregated_video_id 列并回填（幂等）。

    前端把聚合行 id 当卡片 key；推荐表原先没有这列，只能回退到「标题-年份」，
    数据出现重复行时会重新撞 key。回填按 (title, year) 对上聚合行。
    """
    from sqlalchemy import text

    from app.db import engine

    log = logging.getLogger(__name__)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE recommended_videos "
                    "ADD COLUMN IF NOT EXISTS aggregated_video_id INTEGER"
                )
            )
            result = await conn.execute(
                text(
                    "UPDATE recommended_videos r "
                    "SET aggregated_video_id = av.id "
                    "FROM aggregated_videos av "
                    "WHERE r.aggregated_video_id IS NULL "
                    "AND av.title = r.title "
                    "AND av.year IS NOT DISTINCT FROM r.year"
                )
            )
        if result.rowcount:
            log.info("推荐表回填 aggregated_video_id %d 条", result.rowcount)
    except Exception as exc:
        log.warning(f"初始化推荐表 aggregated_video_id 失败: {exc}")
async def _ensure_enrichment_schema() -> None:
    """补全表结构升级：旧版绑 video_id，聚合重建后会变孤儿；改为稳定 work_key。

    这三张表是补全功能新增的，旧数据可由初始化扫描重建；这里一次性重建，
    避免聚合行 id 变化后留下悬空记录。
    """
    from sqlalchemy import text

    log = logging.getLogger(__name__)
    async with engine.begin() as conn:
        has_table = await conn.scalar(
            text("SELECT to_regclass('public.video_external_ids') IS NOT NULL")
        )
        if not has_table:
            return
        has_work_key = await conn.scalar(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'video_external_ids' AND column_name = 'work_key'"
            )
        )
        if has_work_key:
            return
        log.warning(
            "补全表结构升级：重建 video_external_ids / video_meta_external / "
            "video_enrichment_misses（旧补全会由初始化扫描重新补齐）"
        )
        await conn.execute(
            text(
                "DROP TABLE IF EXISTS video_enrichment_misses, "
                "video_meta_external, video_external_ids"
            )
        )
async def _ensure_relation_indexes() -> None:
    """探索页相关性查询索引：数组重叠 + 聚合表 work_key 反查（幂等）。"""
    from sqlalchemy import text

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_meta_keywords_gin "
                "ON video_meta_external USING gin (keywords)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_meta_genres_gin "
                "ON video_meta_external USING gin (genres)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_meta_collection "
                "ON video_meta_external (collection_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_agg_work_key_expr "
                "ON aggregated_videos "
                "((norm_title || chr(31) || coalesce(year::text, '')))"
            )
        )
async def _ensure_local_tag_columns() -> None:
    """资源站标签列（幂等）：VideoCache.tags 用于本地标签扩源。"""
    from sqlalchemy import text

    async with engine.begin() as conn:
        await conn.execute(
            text("ALTER TABLE video_cache ADD COLUMN IF NOT EXISTS tags text[]")
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_video_cache_tags_gin "
                "ON video_cache USING gin (tags)"
            )
        )
        for column in ("cast_ids", "cast_names", "director_ids", "director_names"):
            await conn.execute(
                text(
                    f"ALTER TABLE video_meta_external "
                    f"ADD COLUMN IF NOT EXISTS {column} text[]"
                )
            )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_meta_cast_ids_gin "
                "ON video_meta_external USING gin (cast_ids)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_meta_director_ids_gin "
                "ON video_meta_external USING gin (director_ids)"
            )
        )
        # 探索页按 external_id 召回「同一部 TMDB 作品的国语/粤语/加长版」，
        # 没有这个索引时只能全表扫描（12 万行，约 300ms）。
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_meta_external_id "
                "ON video_meta_external (provider, external_id)"
            )
        )
        # 探索页按来源聚合标签时会按 (site_id, original_id) 回查 video_cache.tags，
        # 带上 INCLUDE 才能走 Index Only Scan，省掉上千次随机堆回表。
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_video_cache_site_orig_tags "
                "ON video_cache (site_id, original_id) INCLUDE (tags)"
            )
        )
        # 同一条聚合查询的另一半：按 video_id 取来源时也用 covering index，
        # 两边都走 Index Only Scan 后该查询从 208ms 降到 80ms。
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_agg_sources_video_cover "
                "ON aggregated_sources (aggregated_video_id, site_id, original_id) "
                "INCLUDE (type_name)"
            )
        )


async def _migrate_001_baseline() -> None:
    """现有一键启动流程中的全部一次性建表/DDL/数据迁移。

    顺序与旧 lifespan 保持一致：补全旧表结构 → create_all → 各项索引/列/数据
    迁移 → 默认分类与旧 AppConfig 状态迁移。
    """
    from app.db import init_db
    from app.services.catalog.aggregator import (
        ensure_video_cache_norm_titles_current,
        migrate_video_cache_norm_title,
    )
    from app.services.ingest.crawler_state import migrate_legacy_crawl_state
    from app.services.operations.scheduler import migrate_legacy_schedule_state

    await _ensure_enrichment_schema()
    await init_db()
    await _ensure_relation_indexes()
    await _ensure_local_tag_columns()
    await _fix_postgres_sequences()
    await _ensure_progress_unique_index()
    await _reset_legacy_category_data()
    await _ensure_video_cache_detail_failure_columns()
    await _ensure_recommended_video_id_column()
    await _ensure_pg_trgm_indexes()
    await _drop_obsolete_aggregate_indexes()
    await _ensure_aggregated_unique_index_collation()

    async with async_session_factory() as db:
        await migrate_video_cache_norm_title(db)
    await ensure_video_cache_norm_titles_current(async_session_factory)
    await _init_default_categories()
    await migrate_legacy_crawl_state(async_session_factory)
    await migrate_legacy_schedule_state(async_session_factory)


async def _migrate_002_embedding_schema() -> None:
    """新增可选的本地语义检索向量表。

    这张表与 embedding 组件是否安装无关；关闭组件时它保持为空。新表通过
    ORM metadata 创建，保持和 fresh install 的建表口径一致。
    """
    from app.db import init_db

    await init_db()


MIGRATIONS = (
    (1, _migrate_001_baseline),
    (2, _migrate_002_embedding_schema),
)
if MIGRATIONS[-1][0] != DATABASE_SCHEMA_VERSION:
    raise RuntimeError("MIGRATIONS 与 DATABASE_SCHEMA_VERSION 不一致")


async def get_schema_version() -> int:
    """当前数据库结构版本；未初始化或表不存在时返回 0。"""
    from sqlalchemy import text

    from app.models import AppConfig

    async with async_session_factory() as db:
        exists = await db.scalar(
            text("SELECT to_regclass('app_config') IS NOT NULL")
        )
        if not exists:
            return 0
        row = await db.get(AppConfig, SCHEMA_VERSION_KEY)
    if row is None:
        return 0
    try:
        return int(row.value)
    except (TypeError, ValueError):
        return 0


async def _write_schema_version(version: int) -> None:
    from app.models import AppConfig

    async with async_session_factory() as db:
        row = await db.get(AppConfig, SCHEMA_VERSION_KEY)
        if row is None:
            db.add(AppConfig(key=SCHEMA_VERSION_KEY, value=str(version)))
        else:
            row.value = str(version)
        await db.commit()


async def _run_schema_migrations() -> list[int]:
    """在迁移锁内执行尚未应用的迁移，并逐版本落库。"""
    from sqlalchemy import text

    lock_conn = await engine.connect()
    try:
        await lock_conn.execute(
            text("SELECT pg_advisory_lock(:key)"),
            {"key": DATABASE_MIGRATION_LOCK_KEY},
        )
        await lock_conn.commit()
        current = await get_schema_version()
        applied: list[int] = []
        for version, migration in MIGRATIONS:
            if version <= current:
                continue
            logging.getLogger(__name__).info(
                "数据库结构更新开始: version=%d", version
            )
            await migration()
            await _write_schema_version(version)
            current = version
            applied.append(version)
            logging.getLogger(__name__).info(
                "数据库结构更新完成: version=%d", version
            )
        return applied
    finally:
        try:
            await lock_conn.execute(
                text("SELECT pg_advisory_unlock(:key)"),
                {"key": DATABASE_MIGRATION_LOCK_KEY},
            )
            await lock_conn.commit()
        except Exception:
            logging.getLogger(__name__).warning(
                "释放数据库迁移锁失败（连接关闭后自动释放）", exc_info=True
            )
        await lock_conn.close()


async def _existing_app_tables() -> set[str]:
    from sqlalchemy import inspect

    from app.models import Base

    async with engine.connect() as conn:
        existing = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
    return set(Base.metadata.tables) & existing


async def init_database() -> list[int]:
    """首次安装：要求目标库没有应用表，然后执行全部迁移。"""
    existing = await _existing_app_tables()
    if existing:
        raise RuntimeError(
            "检测到数据库已有应用表，不能执行 init；已有数据库请使用 update 脚本"
        )
    return await _run_schema_migrations()


async def update_database() -> list[int]:
    """已有安装更新：执行尚未应用的迁移。"""
    existing = await _existing_app_tables()
    if not existing:
        raise RuntimeError("数据库尚未初始化，请先运行 init 脚本")
    return await _run_schema_migrations()


async def assert_schema_current() -> None:
    """启动时校验数据库结构版本，不在请求进程里执行任何迁移。"""
    current = await get_schema_version()
    if current == DATABASE_SCHEMA_VERSION:
        return
    if current < DATABASE_SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库结构版本过旧（当前 {current}，需要 {DATABASE_SCHEMA_VERSION}）；"
            "请先运行 update 脚本"
        )
    raise RuntimeError(
        f"数据库结构版本过高（当前 {current}，当前程序只支持 {DATABASE_SCHEMA_VERSION}）；"
        "请升级程序"
    )
