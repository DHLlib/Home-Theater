"""视频 API 公共层：HTTP 关注点 + 进程内缓存 + 兼容 re-export。

查询 / 过滤 / 分类解析 / 集数后缀归一化已下沉到
``app.services.catalog.video_query`` 与 ``app.services.catalog.episode_suffixes``。
本模块只保留：

- 设备检测与分页大小（HTTP 请求关注点）
- hidden_videos / 分类过滤 / 分类计数缓存，以及缓存失效事件注册
- 旧符号 re-export，避免 API 路由与测试大范围改动
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    HIDDEN_GENERATION_CACHE_TTL_SECONDS,
    HIDDEN_REFRESH_INTERVAL_SECONDS,
)
from app.db import async_session_factory
from app.models import Site
from app.schemas import AggregatedListResponse
from app.services.shared.cache_events import (
    register_category_cache_invalidator,
    register_hidden_cache_invalidator,
)
from app.services.catalog.episode_suffixes import (
    normalize_episode_suffixes as _normalize_episode_suffixes,
)
from app.services.catalog.video_query import (
    ALLOWED_FIELDS,
    DEFAULT_DESKTOP_PAGE_SIZE,
    DEFAULT_MOBILE_PAGE_SIZE,
    MAX_PAGE_SIZE,
    UNCATEGORIZED_CATEGORY,
    disabled_site_ids as _disabled_site_ids,
    doubled_keyword as _doubled_keyword,
    doubled_title_column as _doubled_title_column,
    enrich_poster_urls as _enrich_poster_urls,
    filter_fields as _filter_fields,
    filter_sources_by_site_id as _filter_sources_by_site_id,
    like_escaped as _like_escaped,
    load_category_filter_maps,
    normalize_sort as _normalize_sort,
    query_aggregated_cache,
    query_and_aggregate as _query_and_aggregate,
    resolve_remote_categories as _resolve_remote_categories,
    resolve_system_category_ids as _resolve_system_category_ids,
    resolve_system_category_names as _resolve_system_category_names,
    video_has_enabled_source as _video_has_enabled_source,
)

logger = logging.getLogger(__name__)

# 兼容面：路由、测试与其它 API 模块仍从本模块导入这些名字。
__all__ = [
    "ALLOWED_FIELDS",
    "DEFAULT_DESKTOP_PAGE_SIZE",
    "DEFAULT_MOBILE_PAGE_SIZE",
    "HOME_SECTION_LIMIT",
    "HOME_SECTION_SCAN_LIMIT",
    "MAX_PAGE_SIZE",
    "UNCATEGORIZED_CATEGORY",
    "_category_filter_cache",
    "_category_filter_cache_ts",
    "_category_stats_cache",
    "_category_stats_cache_ts",
    "_disabled_site_ids",
    "_doubled_keyword",
    "_doubled_title_column",
    "_enrich_poster_urls",
    "_filter_fields",
    "_filter_sources_by_site_id",
    "_hidden_cache",
    "_like_escaped",
    "_load_category_filter_maps",
    "_normalize_episode_suffixes",
    "_normalize_sort",
    "_query_aggregated_cache",
    "_query_and_aggregate",
    "_resolve_remote_categories",
    "_resolve_system_category_ids",
    "_resolve_system_category_names",
    "_video_has_enabled_source",
    "invalidate_category_filter_cache",
    "invalidate_category_stats_cache",
    "invalidate_hidden_video_cache",
    "logger",
    "refresh_hidden_videos",
]


async def _evict_video_cache_overflow(db) -> None:
    """取消 LRU 淘汰：本机/局域网部署，磁盘空间不是瓶颈，完整保留刮削数据。"""
    pass


# ------------------------------------------------------------------
# 隐藏集合投影：禁用站点 / 禁用分类的视频落在 hidden_videos 表，
# 列表只做一次 NOT EXISTS 判断，避免每次列表跑相关子查询。
#
# 重建成本很高（全量扫 160 万行 aggregated_sources，实测约 2 秒，加
# DELETE 与 4.8 万行 INSERT 约 3–6 秒），原先放在请求路径里每 60 秒
# 重建一次：并发请求排在 _hidden_refresh_lock 上，而聚合的级联删除
# 又锁住相关行，首屏 / 搜索实测 30–42 秒超时。现在请求路径只读表，
# 重建统一交给后台单飞任务（事件触发 + 5 分钟兜底）。
# ------------------------------------------------------------------

_HIDDEN_REFRESH_INTERVAL = HIDDEN_REFRESH_INTERVAL_SECONDS  # 兜底后台刷新间隔（秒）
_HIDDEN_REFRESH_DEBOUNCE = 0.5  # 启停事件后的合并延迟（秒）
_HIDDEN_REFRESH_RETRIES = 3
_HIDDEN_LOCK_TIMEOUT = "5s"  # 与聚合的级联删除抢锁时让位，不拖成长事务
_HIDDEN_RETRY_BACKOFF = 30.0

_hidden_cache: tuple[float, list[int]] | None = None
_hidden_refresh_lock = asyncio.Lock()
_hidden_refresh_task: asyncio.Task | None = None
_hidden_stale = True
_hidden_backoff_until = 0.0
_hidden_generation: int | None = None
_hidden_generation_checked_at = 0.0

_HIDDEN_NEEDED_SQL = text(
    """
    SELECT EXISTS (SELECT 1 FROM sites WHERE enabled = false)
        OR EXISTS (
            SELECT 1
            FROM system_categories c
            LEFT JOIN system_categories p ON p.id = c.parent_id
            WHERE c.enabled = false
               OR (p.id IS NOT NULL AND p.enabled = false)
        )
    """
)

_HIDDEN_REBUILD_SQL = text(
    """
    INSERT INTO hidden_videos (video_id)
    SELECT video_id
    FROM (
        -- 站点禁用：至少一条来源且全部来源都在禁用站点
        SELECT s.aggregated_video_id AS video_id
        FROM aggregated_sources s
        GROUP BY s.aggregated_video_id
        HAVING bool_and(
            s.site_id IN (SELECT id FROM sites WHERE enabled = false)
        )

        UNION

        -- 分类禁用：父分类禁用时连同子分类一起隐藏
        SELECT vc.video_id
        FROM video_categories vc
        JOIN system_categories c ON c.id = vc.category_id
        LEFT JOIN system_categories p ON p.id = c.parent_id
        WHERE c.enabled = false
           OR (p.id IS NOT NULL AND p.enabled = false)
    ) hidden_rows
    ON CONFLICT (video_id) DO NOTHING
    """
)


def _mark_hidden_refreshed() -> None:
    global _hidden_cache, _hidden_stale, _hidden_backoff_until
    _hidden_cache = (time.monotonic(), [])
    _hidden_stale = False
    _hidden_backoff_until = 0.0


async def _sync_hidden_generation(db: AsyncSession) -> None:
    """换表进程可能是 CLI：用持久化 generation 让其他进程的缓存随之失效。"""
    global _hidden_generation, _hidden_cache, _hidden_stale
    global _hidden_generation_checked_at
    now = time.monotonic()
    if (
        _hidden_generation is not None
        and now - _hidden_generation_checked_at < HIDDEN_GENERATION_CACHE_TTL_SECONDS
    ):
        return
    raw = await db.scalar(
        text(
            "SELECT value FROM app_config "
            "WHERE key = 'aggregation_generation'"
        )
    )
    try:
        current = int(raw)
    except (TypeError, ValueError):
        current = 0
    _hidden_generation_checked_at = time.monotonic()
    if _hidden_generation is None:
        _hidden_generation = current
        return
    if current != _hidden_generation:
        _hidden_generation = current
        _hidden_cache = None
        _hidden_stale = True
        _schedule_hidden_refresh(0.0)


def _hidden_projection_is_fresh() -> bool:
    return bool(
        _hidden_cache is not None
        and not _hidden_stale
        and time.monotonic() - _hidden_cache[0] < _HIDDEN_REFRESH_INTERVAL
    )


def _is_retryable_hidden_refresh_error(exc: DBAPIError) -> bool:
    """隐藏集合重建可重试的数据库错误。

    与抓取/聚合事务并发时，PostgreSQL 可能直接以 deadlock（40P01）失败；
    这和既有的锁冲突一样应当退避重试，而不是让后台任务直接退出。
    """
    if isinstance(exc, (IntegrityError, OperationalError)):
        return True
    original = getattr(exc, "orig", None)
    return (
        getattr(original, "pgcode", None) == "40P01"
        or original.__class__.__name__ == "DeadlockDetectedError"
    )


async def refresh_hidden_videos() -> None:
    """重建 hidden_videos（后台调用，不占用请求路径）。

    - 没有禁用站点/分类时只清空表，不白扫 160 万行来源；
    - 被聚合的级联删除短暂锁住时按 lock_timeout 让位并重试；
    - 获取锁前后都检查新鲜度，排队等待者不得重复执行全量重建。
    """
    global _hidden_backoff_until, _hidden_generation

    if _hidden_projection_is_fresh():
        return
    async with _hidden_refresh_lock:
        # 等待锁期间另一个后台任务可能已成功重建；只有失效/冷缓存才继续。
        if _hidden_projection_is_fresh():
            return
        for attempt in range(1, _HIDDEN_REFRESH_RETRIES + 1):
            try:
                begin = time.monotonic()
                hidden_rows = 0
                async with async_session_factory() as hidden_db:
                    needed = bool(await hidden_db.scalar(_HIDDEN_NEEDED_SQL))
                    await hidden_db.execute(
                        text(f"SET LOCAL lock_timeout = '{_HIDDEN_LOCK_TIMEOUT}'")
                    )
                    await hidden_db.execute(text("DELETE FROM hidden_videos"))
                    if needed:
                        await hidden_db.execute(_HIDDEN_REBUILD_SQL)
                        hidden_rows = await hidden_db.scalar(
                            text("SELECT count(*) FROM hidden_videos")
                        )
                    generation_raw = await hidden_db.scalar(
                        text(
                            "SELECT value FROM app_config "
                            "WHERE key = 'aggregation_generation'"
                        )
                    )
                    await hidden_db.commit()
                try:
                    _hidden_generation = int(generation_raw)
                except (TypeError, ValueError):
                    _hidden_generation = 0
                _mark_hidden_refreshed()
                logger.info(
                    "隐藏集合重建完成: rows=%d elapsed=%.2fs",
                    hidden_rows,
                    time.monotonic() - begin,
                )
                return
            except DBAPIError as exc:
                if not _is_retryable_hidden_refresh_error(exc):
                    raise
                if attempt >= _HIDDEN_REFRESH_RETRIES:
                    _hidden_backoff_until = time.monotonic() + _HIDDEN_RETRY_BACKOFF
                    logger.warning(
                        "重建隐藏集合失败（已重试 %d 次），%d 秒后再试: %s",
                        attempt,
                        int(_HIDDEN_RETRY_BACKOFF),
                        exc,
                    )
                    return
                await asyncio.sleep(_HIDDEN_REFRESH_DEBOUNCE * attempt)


async def _refresh_hidden_later(delay: float) -> None:
    try:
        await asyncio.sleep(delay)
        await refresh_hidden_videos()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - 后台任务异常不能抛给事件循环
        logger.exception("后台重建隐藏集合异常")


def _schedule_hidden_refresh(delay: float = _HIDDEN_REFRESH_DEBOUNCE) -> None:
    """调度一次后台重建（单飞 + 失败退避）；没有运行中的事件循环时跳过。"""
    global _hidden_refresh_task
    if _hidden_refresh_task is not None and not _hidden_refresh_task.done():
        return
    if time.monotonic() < _hidden_backoff_until:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _hidden_refresh_task = loop.create_task(_refresh_hidden_later(delay))


def warm_hidden_videos() -> None:
    """启动时把隐藏集合重建排到后台，首屏请求不承担这次全表扫描。"""
    _schedule_hidden_refresh(0.0)


def invalidate_hidden_video_cache() -> None:
    """配置变更后标记隐藏集合过期，合并到一次后台重建。"""
    global _hidden_stale
    _hidden_stale = True
    _schedule_hidden_refresh()


async def _hidden_video_filter(db: AsyncSession) -> bool:
    """返回是否需要隐藏过滤；交互请求绝不同步重建 hidden_videos。

    冷缓存或后台预热失败时，继续使用数据库里上一次成功提交的持久化投影，
    并调度后台重建。这是明确的安全降级：过滤不会因进程冷缓存而关闭，但本次
    配置变更尚未投影的内容可能短暂可见；后续请求会在退避结束后继续调度，
    最终由成功的后台任务恢复一致性。
    """
    global _hidden_cache

    await _sync_hidden_generation(db)
    disabled_ids = await _disabled_site_ids(db)
    disabled_categories = bool(
        await db.scalar(
            text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM system_categories c
                    LEFT JOIN system_categories p ON p.id = c.parent_id
                    WHERE c.enabled = false
                       OR (p.id IS NOT NULL AND p.enabled = false)
                )
                """
            )
        )
    )
    if not disabled_ids and not disabled_categories:
        _hidden_cache = None
        return False

    now = time.monotonic()
    if _hidden_cache is None:
        # 单飞调度会处理“已在后台重建”和“失败退避中”两种情况；这里只返回
        # 持久化投影，不把全表扫描、重试或锁等待转移到交互请求。
        _schedule_hidden_refresh(0.0)
        return True
    if _hidden_stale or (now - _hidden_cache[0]) >= _HIDDEN_REFRESH_INTERVAL:
        _schedule_hidden_refresh()

    return True


# ------------------------------------------------------------------
# 分类禁用过滤 + 分类计数缓存（进程内，事件驱动失效）
# ------------------------------------------------------------------

_category_filter_cache: tuple[dict, dict, dict] | None = None
_category_filter_cache_ts: float = 0.0
_CATEGORY_FILTER_CACHE_TTL = 60  # 秒


# 分类计数缓存：分类栏每次挂载都会请求，全表 GROUP BY 需要 120ms
_category_stats_cache: dict | None = None
_category_stats_cache_ts: float = 0.0
_CATEGORY_STATS_TTL = 60.0


def invalidate_category_stats_cache() -> None:
    global _category_stats_cache, _category_stats_cache_ts
    _category_stats_cache = None
    _category_stats_cache_ts = 0.0


def invalidate_category_filter_cache() -> None:
    """立即作废分类过滤缓存。系统分类变更后由 system_categories 调用。

    注意：缓存全局变量定义在本模块，跨模块清缓存必须经由本函数（或模块引用
    赋值），不能在其它模块用 `global _category_filter_cache` —— 那只会在该
    模块命名空间新建同名变量，碰不到这里的真正缓存。
    """
    global _category_filter_cache, _category_filter_cache_ts
    _category_filter_cache = None
    _category_filter_cache_ts = 0.0
    invalidate_category_stats_cache()


# 服务层通过事件触发缓存失效，避免 services 反向 import API。
register_category_cache_invalidator(invalidate_category_filter_cache)
register_hidden_cache_invalidator(invalidate_hidden_video_cache)


async def _load_category_filter_maps(db: AsyncSession) -> tuple[dict, dict, dict]:
    """加载系统分类和站点分类映射数据用于首页"全部"过滤。

    返回 (system_by_name, system_by_id, site_mappings)。
    结果缓存 60 秒，避免每次分页查询都查 DB；纯查询在 catalog 服务层。
    """
    global _category_filter_cache, _category_filter_cache_ts
    now = time.monotonic()
    if _category_filter_cache is not None and (now - _category_filter_cache_ts) < _CATEGORY_FILTER_CACHE_TTL:
        return _category_filter_cache

    maps = await load_category_filter_maps(db)
    _category_filter_cache = maps
    _category_filter_cache_ts = now
    return _category_filter_cache


async def _query_aggregated_cache(
    db: AsyncSession,
    pg: int | None = 1,
    per_page: int = DEFAULT_DESKTOP_PAGE_SIZE,
    site_id: int | None = None,
    sort: str = "updated",
    category: str | None = None,
    sites: list[Site] | None = None,
    keyword: str | None = None,
    substring: bool = False,
) -> AggregatedListResponse | None:
    """预聚合表查询的 API 侧适配：注入缓存好的分类映射与隐藏集合。

    查询本身在 ``app.services.catalog.video_query.query_aggregated_cache``。
    这里保留原有的「异常即 fallback」语义：任何准备步骤失败都返回 None。
    """
    try:
        category_filter = await _load_category_filter_maps(db)
        hidden = await _hidden_video_filter(db)
        hidden_inline = hidden and not _hidden_projection_is_fresh()
    except Exception:
        return None
    return await query_aggregated_cache(
        db,
        pg=pg,
        per_page=per_page,
        site_id=site_id,
        sort=sort,
        category=category,
        sites=sites,
        keyword=keyword,
        substring=substring,
        category_filter=category_filter,
        hidden=hidden,
        hidden_inline=hidden_inline,
    )


def fast_json(model: BaseModel) -> Response:
    """兼容 re-export：实现见 app.api.json_response。"""
    from app.api.json_response import fast_json as _fast_json

    return _fast_json(model)


def fast_json_dict(payload) -> Response:
    """兼容 re-export：实现见 app.api.json_response。"""
    from app.api.json_response import fast_json_dict as _fast_json_dict

    return _fast_json_dict(payload)


# ------------------------------------------------------------------
# 移动端检测 + 分页（AC-023）
# ------------------------------------------------------------------

def _detect_mobile(request: Request) -> bool:
    """双轨检测移动端：User-Agent 解析 + device 查询参数。"""
    ua = request.headers.get("User-Agent", "")
    device_param = request.query_params.get("device", "")
    return (
        device_param == "mobile"
        or "Mobile" in ua
        or "Android" in ua
        or "iPhone" in ua
        or "iPad" in ua
    )


def _get_page_size(request: Request, pg_size: int | None) -> int:
    """计算每页条数。pg_size 显式传值优先，其次按设备类型取默认值。"""
    if pg_size is not None:
        return min(max(pg_size, 1), MAX_PAGE_SIZE)
    if _detect_mobile(request):
        return DEFAULT_MOBILE_PAGE_SIZE
    return DEFAULT_DESKTOP_PAGE_SIZE


# ------------------------------------------------------------------
# 首页分类区块 API 常量
# ------------------------------------------------------------------

HOME_SECTION_LIMIT = 8
HOME_SECTION_SCAN_LIMIT = HOME_SECTION_LIMIT * 5
