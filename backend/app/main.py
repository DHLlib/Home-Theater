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
    embedding,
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
from app.db import async_session_factory, engine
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
    recover_pending_cleanup_titles,
    repair_orphan_aggregate_sources,
)
from app.services.database_setup import assert_schema_current


async def check_db_connection() -> None:
    """启动前检查数据库连通性，graceful 启动。"""
    from sqlalchemy import text
    async with engine.begin() as conn:
        await conn.execute(text("SELECT 1"))




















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








@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    # 启动时先把 TLS 上下文建好：Windows 上首次建上下文可能要几秒到几十秒，
    # 放在请求路径里会直接卡住事件循环（曾导致整站 45 秒无响应）。
    await asyncio.to_thread(get_ssl_context)
    await shutdown_enhancements()
    await check_db_connection()
    await assert_schema_current()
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
    from app.services.embedding.runtime import start_embedding_worker

    await start_embedding_worker()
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
    from app.services.embedding.runtime import stop_embedding_worker

    await stop_embedding_worker()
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
app.include_router(embedding.router, prefix="/api")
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
