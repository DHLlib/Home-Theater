import asyncio
import logging
import time
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

from app.api import (
    category_settings,
    discovery,
    downloads,
    favorites,
    maintenance,
    play,
    progress,
    settings_api,
    sites,
    sse,
    system,
    system_categories,
    videos,
    videos_admin,
    videos_cleanup,
)
from app.config import settings
from app.db import async_session_factory, engine, init_db
from app.errors import ApiError, api_error_handler, generic_exception_handler, http_exception_handler
from app.logging_config import setup_logging
from app.services.downloads.downloader import download_coordinator
from app.services.ingest.fill_status import fill_status_tracker
from app.services.playback.playback_enhancement import shutdown_enhancements
from app.services.operations.scheduler import init_scheduler
from app.services.operations.listen_manager import listen_manager
from app.services.operations.maintenance import maintenance_coordinator
from app.services.sources.source_client import close_shared_clients
from app.services.shared.tls import get_ssl_context
from app.services.catalog.aggregator import (
    audit_stale_aggregate_sources,
    ensure_video_cache_norm_titles_current,
    migrate_video_cache_norm_title,
    recover_pending_cleanup_titles,
    repair_orphan_aggregate_sources,
)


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

# 后补的两大类：已有数据库也要补齐，所以单独放一份并做幂等迁移。
# 体育/短剧是采集源里真实存在、但早期系统分类没覆盖的内容类型。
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


async def check_db_connection() -> None:
    """启动前检查数据库连通性，graceful 启动。"""
    from sqlalchemy import text
    async with engine.begin() as conn:
        await conn.execute(text("SELECT 1"))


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
            # 分类别名面板统计：按 type_name 分组数来源/站点。没有这个索引时
            # 45 万行要 Seq Scan + 外排排序，冷启动 1.9s；有索引走 index-only scan，
            # 降到 0.17s。
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_sources_type_name "
                    "ON aggregated_sources (type_name, site_id)"
                )
            )
            # 站点分类映射工作台：按站点取类名统计 / 取每条类名的 3 个样例标题。
            # 没有索引时单个站点要 1.8–2.7s（类名统计 657ms + 样本窗口 1.1s）。
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_sources_site_type_id "
                    "ON aggregated_sources (site_id, type_name, id DESC)"
                )
            )
            # 覆盖索引：类名统计的 count(distinct aggregated_video_id) 与旧映射查询
            # 都能走 index-only（657ms → 100ms，284ms → 70ms）
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_sources_site_type_video "
                    "ON aggregated_sources (site_id, type_name) "
                    "INCLUDE (aggregated_video_id, type_id)"
                )
            )
            # 站点视频数：count(distinct aggregated_video_id)（371ms → 26ms）
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_aggregated_sources_site_video "
                    "ON aggregated_sources (site_id, aggregated_video_id)"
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


def _maybe_enable_stack_dump() -> None:
    """调试开关：DEBUG_LOOP_LAG=1 时每 3 秒 dump 所有线程栈，用于定位事件循环卡顿。

    faulthandler 的看门狗是独立线程，即使主线程卡在 C 调用里也能抓到栈。
    """
    if os.environ.get("DEBUG_LOOP_LAG") != "1":
        return
    import faulthandler
    import sys

    faulthandler.dump_traceback_later(3, repeat=True, file=sys.stderr)


async def _loop_lag_watchdog(threshold: float = 2.0) -> None:
    """事件循环卡顿看门狗：正常 1 秒一跳，超出阈值就告警。

    网络/数据库都是 await，不该卡住循环；一旦出现数秒级 lag，说明有同步代码
    在阻塞（历史问题：Windows 上大量连接重置时 Proactor 的 shutdown 会卡住）。
    """
    log = logging.getLogger(__name__)
    last = time.monotonic()
    while True:
        await asyncio.sleep(1.0)
        now = time.monotonic()
        lag = now - last - 1.0
        last = now
        if lag >= threshold:
            log.warning("event_loop_lag %.1fs", lag)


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


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    # 启动时先把 TLS 上下文建好：Windows 上首次建上下文可能要几秒到几十秒，
    # 放在请求路径里会直接卡住事件循环（曾导致整站 45 秒无响应）。
    await asyncio.to_thread(get_ssl_context)
    await shutdown_enhancements()
    await check_db_connection()
    await _ensure_enrichment_schema()
    await init_db()
    await _ensure_relation_indexes()
    await _ensure_local_tag_columns()
    try:
        from app.services.discovery.relations import stats_refresh_loop, warm_stats

        asyncio.create_task(warm_stats(), name="relation-stats-warmup")
        asyncio.create_task(
            stats_refresh_loop(), name="relation-stats-refresh"
        )
    except Exception:
        logging.getLogger(__name__).warning("相关性词频预热启动失败", exc_info=True)
    # 重启前遗留的 running 补全任务恢复为 interrupted（在调度器启动前完成）
    await fill_status_tracker.recover_interrupted(async_session_factory)
    # 统一维护任务同理：queued/running 的遗留任务标记 interrupted
    await maintenance_coordinator.recover_interrupted()
    try:
        await maintenance_coordinator.prune_history()
    except Exception:
        logging.getLogger(__name__).warning("维护任务历史裁剪失败", exc_info=True)
    await _fix_postgres_sequences()
    await _ensure_progress_unique_index()
    await _reset_legacy_category_data()
    await _ensure_video_cache_detail_failure_columns()
    await _ensure_recommended_video_id_column()
    await _ensure_pg_trgm_indexes()
    await _ensure_aggregated_unique_index_collation()
    async with async_session_factory() as db:
        await migrate_video_cache_norm_title(db)
    await ensure_video_cache_norm_titles_current(async_session_factory)
    await _init_default_categories()

    # 旧版 AppConfig 全局 JSON（crawler_state / site_maintenance_schedule）
    # 迁成每站点一行，避免每站每次检测都读写整段 JSON。
    from app.services.ingest.crawler_state import migrate_legacy_crawl_state
    from app.services.operations.scheduler import migrate_legacy_schedule_state

    await migrate_legacy_crawl_state(async_session_factory)
    await migrate_legacy_schedule_state(async_session_factory)

    # Phase 2: 空表时重建；重放清理恢复标记、补齐孤儿来源，并低频审计陈旧来源
    async def _bootstrap_aggregated_tables():
        try:
            async with async_session_factory() as db:
                from app.models import AggregatedVideoV3
                from sqlalchemy import func, select

                count = await db.execute(
                    select(func.count()).select_from(AggregatedVideoV3)
                )
                if count.scalar_one() == 0:
                    logger = logging.getLogger(__name__)
                    logger.info("聚合中间表为空，启动后台重建")
                    from app.services.catalog.aggregation_rebuild import (
                        run_aggregation_rebuild,
                    )

                    result = await run_aggregation_rebuild(
                        db_factory=async_session_factory
                    )
                    logger.info("启动全量重建结束: %s", result)

                # 先重放清理恢复标记（删除缓存后未刷新聚合），
                # 再补孤儿来源；两者都是幂等的后台兜底。
                await recover_pending_cleanup_titles(db)
                await repair_orphan_aggregate_sources(db)
                await _audit_stale_sources_if_due(db)
        except Exception:
            logging.getLogger(__name__).exception("后台聚合中间表启动检查失败")

    async def _audit_stale_sources_if_due(db) -> None:
        """低频只读审计陈旧来源；不自动删除，避免缓存暂时不完整时误删。"""
        from datetime import datetime, timedelta

        from app.models import AppConfig, _utcnow

        logger = logging.getLogger(__name__)
        row = await db.get(AppConfig, "aggregation_stale_audit_at")
        if row is not None:
            try:
                last = datetime.fromisoformat(row.value)
            except ValueError:
                last = None
            if last is not None and _utcnow() - last < timedelta(hours=24):
                return

        stale = await audit_stale_aggregate_sources(db)
        if stale:
            logger.warning(
                "聚合陈旧来源审计发现 %d 条：聚合来源指向不存在的 video_cache；"
                "本次只报告，未自动删除",
                stale,
            )
        else:
            logger.info("聚合陈旧来源审计通过")

        now_text = _utcnow().isoformat()
        if row is None:
            db.add(AppConfig(key="aggregation_stale_audit_at", value=now_text))
        else:
            row.value = now_text
        await db.commit()

    asyncio.create_task(_bootstrap_aggregated_tables())
    # 聚合待办 worker：唯一的聚合写者，消费 aggregated_dirty_titles。
    from app.services.catalog.aggregation_queue import run_aggregation_worker

    aggregation_worker_task = asyncio.create_task(
        run_aggregation_worker(async_session_factory)
    )
    # 隐藏集合重建全量扫 160 万行来源，不能落在首屏请求里：启动即排到后台。
    from app.api.videos.common import warm_hidden_videos

    warm_hidden_videos()
    _maybe_enable_stack_dump()
    loop_lag_task = asyncio.create_task(_loop_lag_watchdog())

    from app.services.catalog.category_link_queue import (
        recover_jobs,
        run_category_link_worker,
    )
    async with async_session_factory() as db:
        await recover_jobs(db)
    category_queue_task = asyncio.create_task(
        run_category_link_worker(async_session_factory)
    )

    await listen_manager.start()
    sse.reset_streams()
    worker_task = asyncio.create_task(download_coordinator())
    scheduler_task = await init_scheduler()

    # 外部元数据后台补全（可选）：没有 key 时 start_worker 直接返回 None
    from app.services.enrichment import start_worker as start_enrichment_worker

    await start_enrichment_worker()
    yield
    # 先让 SSE 流退出，否则 uvicorn 会一直等这条永不结束的响应
    sse.shutdown_streams()
    worker_task.cancel()
    scheduler_task.cancel()
    category_queue_task.cancel()
    loop_lag_task.cancel()
    aggregation_worker_task.cancel()
    try:
        await worker_task
    except asyncio.CancelledError:
        pass
    try:
        await scheduler_task
    except asyncio.CancelledError:
        pass
    try:
        await category_queue_task
    except asyncio.CancelledError:
        pass
    try:
        await loop_lag_task
    except asyncio.CancelledError:
        pass
    try:
        await aggregation_worker_task
    except asyncio.CancelledError:
        pass
    # 调度器已停，不会再提交新任务；合作取消在途维护任务并兜底清理
    await maintenance_coordinator.shutdown()
    await shutdown_enhancements()

    from app.services.enrichment import stop_worker as stop_enrichment_worker

    await stop_enrichment_worker()
    await close_shared_clients()
    await listen_manager.stop()


class CacheControlStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope) -> Response:
        is_fallback = False
        try:
            response = await super().get_response(path, scope)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                # 旧 index.html（浏览器/云加速缓存了 HTML）会去要已经被构建删掉的 chunk。
                # 这时不返回 404，而是回一段自愈脚本：清缓存参数重载一次，把用户拉回新版本。
                # 必须带 no-store，否则这段脚本本身也会被缓存住。
                # 注意：挂载在 "/" 时 path 可能带前导斜杠；Windows 上还可能被 normpath
                # 换成反斜杠，这里统一归一化后再判断。
                rel = path.replace("\\", "/").lstrip("/")
                if rel.startswith("assets/") and rel.endswith((".js", ".mjs")):
                    return Response(
                        content=(
                            "(function(){"
                            'var k="ht-missing-asset",n=0;'
                            'try{n=Number(sessionStorage.getItem(k)||0);}catch(e){}'
                            "if(Date.now()-n<15000){return;}"
                            "try{sessionStorage.setItem(k,String(Date.now()));}catch(e){}"
                            "try{var u=new URL(location.href);"
                            'u.searchParams.set("_r",String(Date.now()));'
                            "location.replace(u.toString());}catch(e){location.reload();}"
                            "})();"
                        ),
                        media_type="text/javascript",
                        headers={
                            "Cache-Control": "no-store, must-revalidate",
                            "Pragma": "no-cache",
                            "Expires": "0",
                        },
                    )
                # 静态资源文件（JS/CSS/图片等）不存在时，不要 fallback 到 index.html，
                # 否则浏览器会把 HTML 当 JS/CSS 解析导致白屏
                if "." in path and not path.endswith(".html"):
                    raise
                response = await super().get_response("index.html", scope)
                is_fallback = True
            else:
                raise
        if is_fallback or path == "" or path.endswith(".html"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, proxy-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        elif path.endswith(".js") or path.endswith(".css"):
            # JS/CSS 用短缓存 + must-revalidate，避免构建产物更新后浏览器仍用旧缓存
            response.headers["Cache-Control"] = "public, max-age=60, must-revalidate"
        elif "." in path:
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response


app = FastAPI(title="Home Theater", lifespan=lifespan)

# 慢请求日志：超过 1.5 秒的请求记一条，便于发现「偶发卡顿」而不是只看平均值
@app.middleware("http")
async def slow_request_logger(request, call_next):
    start = time.monotonic()
    response = await call_next(request)
    elapsed = time.monotonic() - start
    if elapsed > 1.5:
        logging.getLogger(__name__).warning(
            "slow_request %s %s %.2fs", request.method, request.url.path, elapsed
        )
    return response


# 注册全局异常处理器（顺序：先具体后通用）
app.add_exception_handler(ApiError, api_error_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(Exception, generic_exception_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=5)

app.include_router(sites.router, prefix="/api")
app.include_router(videos.router, prefix="/api")
app.include_router(videos_admin.router, prefix="/api")
app.include_router(videos_cleanup.router, prefix="/api")
app.include_router(play.router, prefix="/api")
app.include_router(downloads.router, prefix="/api")
app.include_router(progress.router, prefix="/api")
app.include_router(favorites.router, prefix="/api")
app.include_router(settings_api.router, prefix="/api")
app.include_router(sse.router, prefix="/api")
app.include_router(system_categories.router, prefix="/api")
app.include_router(category_settings.router, prefix="/api")
app.include_router(maintenance.router, prefix="/api")
app.include_router(system.router, prefix="/api")
app.include_router(discovery.router, prefix="/api")


@app.get("/api/health")
async def health():
    return {"status": "ok"}


_frontend_dist = os.path.join(
    os.path.dirname(__file__), "..", "..", "frontend", "dist"
)
if os.path.isdir(_frontend_dist):
    app.mount("/", CacheControlStaticFiles(directory=_frontend_dist, html=True), name="static")
