"""分类缓存失效事件。

服务层不直接 import API 层。API 在启动导入时注册自己的缓存失效函数，
队列 worker 只发出事件，由 API 侧完成进程内缓存清理。
"""
from __future__ import annotations

import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)

_invalidators: list[Callable[[], None]] = []
_hidden_invalidators: list[Callable[[], None]] = []


def register_category_cache_invalidator(invalidator: Callable[[], None]) -> None:
    if invalidator not in _invalidators:
        _invalidators.append(invalidator)


def register_hidden_cache_invalidator(invalidator: Callable[[], None]) -> None:
    if invalidator not in _hidden_invalidators:
        _hidden_invalidators.append(invalidator)


def invalidate_category_caches() -> None:
    for invalidator in list(_invalidators):
        try:
            invalidator()
        except Exception:  # noqa: BLE001 - 缓存清理失败不能回滚已完成任务
            logger.exception("分类缓存失效失败")


def invalidate_hidden_caches() -> None:
    for invalidator in list(_hidden_invalidators):
        try:
            invalidator()
        except Exception:  # noqa: BLE001 - 缓存清理失败不能回滚已完成任务
            logger.exception("隐藏视频缓存失效失败")
