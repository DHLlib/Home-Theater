"""采集写库的统一互斥（catalog lane）。

两条约束：

- **独占 lane**：全量抓取、videolist 补全、缓存清理、删除站点、采集过滤清理。
  同一时间只允许一个；持有 PostgreSQL advisory lock，跨进程生效。
- **共享 lane**：增量抓取按站点持有共享锁 + 站点排他锁。多个站点可并行，
  但任何独占 lane 持有期间都不能进入。

进程内的 asyncio.Lock 只用于快速失败与状态展示；真正的互斥由 PG advisory lock
负责。锁连接在操作期间保持打开（会话级锁），不占用业务 session。
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import text

from app.constants import (
    AGGREGATION_CONCURRENT_OPERATION_PREFIXES,
    AGGREGATION_CONCURRENT_OPERATIONS,
    CATALOG_OPERATION_LOCK_KEY,
    SITE_CRAWL_LOCK_KEY,
)
from app.db import engine

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 0.1

_operation_lock = asyncio.Lock()
_operation_in_progress: str | None = None
_operation_conn = None


def is_operation_in_progress() -> str | None:
    """本进程当前持有的独占操作名（跨进程占用无法从内存判断）。"""
    return _operation_in_progress


def is_aggregation_blocked_by_operation(operation: str | None) -> bool:
    """聚合刷新是否会与当前独占操作冲突。

    全量刮削、videolist 补全、缓存清理、采集过滤清理只改 video_cache 并登记
    dirty，允许唯一聚合 worker 并行消费；删站等直接改聚合表的操作仍严格互斥。
    未列入白名单的未知操作按阻塞处理。
    """
    if not operation:
        return False
    if operation in AGGREGATION_CONCURRENT_OPERATIONS:
        return False
    return not operation.startswith(AGGREGATION_CONCURRENT_OPERATION_PREFIXES)


async def _try_exclusive(deadline: float):
    conn = await engine.connect()
    try:
        while True:
            ok = (
                await conn.execute(
                    text("select pg_try_advisory_lock(:k)"),
                    {"k": CATALOG_OPERATION_LOCK_KEY},
                )
            ).scalar()
            await conn.commit()
            if ok:
                return conn
            if time.monotonic() >= deadline:
                await conn.close()
                return None
            await asyncio.sleep(_POLL_INTERVAL)
    except BaseException:
        await conn.close()
        raise


async def acquire_operation_lock(operation: str, timeout: float = 300) -> bool:
    """获取全局独占操作锁：进程内锁 + PG advisory lock 都拿到才算成功。"""
    global _operation_in_progress, _operation_conn
    wait = max(timeout, 0.0)
    deadline = time.monotonic() + wait
    try:
        await asyncio.wait_for(_operation_lock.acquire(), timeout=wait)
    except asyncio.TimeoutError:
        logger.warning("获取全局操作锁超时: %s", operation)
        return False

    try:
        conn = await _try_exclusive(time.monotonic() + max(deadline - time.monotonic(), 0.0))
    except Exception:
        _operation_lock.release()
        raise
    if conn is None:
        _operation_lock.release()
        logger.warning("获取全局操作锁超时: %s", operation)
        return False

    _operation_conn = conn
    _operation_in_progress = operation
    logger.info("全局操作锁已获取: %s", operation)
    return True


async def release_operation_lock(operation: str) -> None:
    """释放全局独占操作锁；不是当前持有者时为空操作。"""
    global _operation_in_progress, _operation_conn
    if _operation_in_progress != operation:
        return
    conn = _operation_conn
    _operation_conn = None
    _operation_in_progress = None
    if conn is not None:
        try:
            await conn.execute(
                text("select pg_advisory_unlock(:k)"),
                {"k": CATALOG_OPERATION_LOCK_KEY},
            )
            await conn.commit()
        except Exception:  # noqa: BLE001
            logger.warning("释放全局操作锁失败（连接关闭后锁也会释放）", exc_info=True)
        finally:
            await conn.close()
    _operation_lock.release()
    logger.info("全局操作锁已释放: %s", operation)


@asynccontextmanager
async def catalog_shared_guard(
    site_id: int, *, timeout: float
) -> AsyncIterator[bool]:
    """增量抓取的共享 lane：站点排他 + catalog 共享，冲突时等待到 timeout。"""
    if is_operation_in_progress() is not None:
        yield False
        return

    deadline = time.monotonic() + max(timeout, 0.0)
    conn = await engine.connect()
    site_locked = False
    shared_locked = False
    try:
        while True:
            if not site_locked:
                site_locked = bool(
                    (
                        await conn.execute(
                            text("select pg_try_advisory_lock(:k, :s)"),
                            {"k": SITE_CRAWL_LOCK_KEY, "s": site_id},
                        )
                    ).scalar()
                )
            if site_locked and not shared_locked:
                shared_locked = bool(
                    (
                        await conn.execute(
                            text("select pg_try_advisory_lock_shared(:k)"),
                            {"k": CATALOG_OPERATION_LOCK_KEY},
                        )
                    ).scalar()
                )
            await conn.commit()
            if site_locked and shared_locked:
                break
            if time.monotonic() >= deadline:
                if site_locked:
                    await conn.execute(
                        text("select pg_advisory_unlock(:k, :s)"),
                        {"k": SITE_CRAWL_LOCK_KEY, "s": site_id},
                    )
                    await conn.commit()
                await conn.close()
                yield False
                return
            await asyncio.sleep(_POLL_INTERVAL)

        try:
            yield True
        finally:
            try:
                if shared_locked:
                    await conn.execute(
                        text("select pg_advisory_unlock_shared(:k)"),
                        {"k": CATALOG_OPERATION_LOCK_KEY},
                    )
                if site_locked:
                    await conn.execute(
                        text("select pg_advisory_unlock(:k, :s)"),
                        {"k": SITE_CRAWL_LOCK_KEY, "s": site_id},
                    )
                await conn.commit()
            except Exception:  # noqa: BLE001
                logger.warning("释放采集共享锁失败", exc_info=True)
            finally:
                await conn.close()
    except BaseException:
        try:
            await conn.close()
        except Exception:  # noqa: BLE001
            pass
        raise
