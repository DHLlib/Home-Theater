"""维护 Job 的站点级子任务记录。

Task 不是独立 worker，而是把 execute 过程中的站点边界、状态和错误持久化，
让任务中心可以展开 Job 查看每个站点的执行结果。后续若改成独立调度，
可以在这个表层上增加租约和 claim，不需要改前端契约。
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update

from app.models import MaintenanceTask, Site, _utcnow

logger = logging.getLogger(__name__)

TERMINAL_STATES = frozenset(
    {"done", "partial", "failed", "skipped", "cancelled", "interrupted"}
)


def _iso(dt) -> str | None:
    return dt.isoformat() + "Z" if dt is not None else None


def task_to_dict(row: MaintenanceTask) -> dict:
    return {
        "id": row.id,
        "job_id": row.job_id,
        "kind": row.kind,
        "site_id": row.site_id,
        "site_name": row.site_name,
        "state": row.state,
        "progress_completed": row.progress_completed,
        "progress_total": row.progress_total,
        "details": row.details or {},
        "error": row.error,
        "created_at": _iso(row.created_at),
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
    }


class TaskTracker:
    """为单个 Job 写入站点级 Task；DB 失败不能拖垮实际采集。"""

    def __init__(
        self,
        db_factory: Any,
        job_id: str,
        kind: str,
    ) -> None:
        self._db_factory = db_factory
        self.job_id = job_id
        self.kind = kind
        self._ids: dict[int | None, str] = {}

    async def ensure(self, site_id: int | None, site_name: str | None = None) -> str | None:
        cached = self._ids.get(site_id)
        if cached is not None:
            return cached
        try:
            async with self._db_factory() as db:
                stmt = select(MaintenanceTask).where(
                    MaintenanceTask.job_id == self.job_id,
                    MaintenanceTask.kind == self.kind,
                    MaintenanceTask.site_id.is_(None)
                    if site_id is None
                    else MaintenanceTask.site_id == site_id,
                )
                row = (await db.execute(stmt)).scalar_one_or_none()
                if row is None:
                    row = MaintenanceTask(
                        id=uuid4().hex,
                        job_id=self.job_id,
                        kind=self.kind,
                        site_id=site_id,
                        site_name=site_name,
                        state="queued",
                        details={},
                    )
                    db.add(row)
                    await db.commit()
                    await db.refresh(row)
                self._ids[site_id] = row.id
                return row.id
        except Exception:
            logger.exception(
                "维护子任务创建失败 job=%s kind=%s site=%s",
                self.job_id,
                self.kind,
                site_id,
            )
            return None

    async def ensure_many(self, sites: Iterable[Site]) -> None:
        for site in sites:
            await self.ensure(site.id, site.name)

    async def _update(self, site_id: int | None, values: dict) -> None:
        task_id = self._ids.get(site_id)
        if task_id is None:
            task_id = await self.ensure(site_id)
        if task_id is None:
            return
        try:
            async with self._db_factory() as db:
                await db.execute(
                    update(MaintenanceTask)
                    .where(MaintenanceTask.id == task_id)
                    .values(**values)
                )
                await db.commit()
        except Exception:
            logger.exception(
                "维护子任务更新失败 job=%s kind=%s site=%s",
                self.job_id,
                self.kind,
                site_id,
            )

    async def start(
        self,
        site_id: int | None,
        *,
        site_name: str | None = None,
        progress_total: int = 0,
    ) -> None:
        task_id = await self.ensure(site_id, site_name)
        if task_id is None:
            return
        await self._update(
            site_id,
            {
                "state": "running",
                "started_at": _utcnow(),
                "finished_at": None,
                "error": None,
                "progress_total": progress_total,
            },
        )

    async def finish(
        self,
        site_id: int | None,
        state: str,
        *,
        error: str | None = None,
        details: dict | None = None,
        progress_completed: int | None = None,
        progress_total: int | None = None,
    ) -> None:
        values: dict = {
            "state": state if state in TERMINAL_STATES else "done",
            "finished_at": _utcnow(),
            "error": (error[:500] if error else None),
        }
        if details is not None:
            values["details"] = details
        if progress_completed is not None:
            values["progress_completed"] = progress_completed
        if progress_total is not None:
            values["progress_total"] = progress_total
        await self._update(site_id, values)

    async def finish_pending(self, state: str, error: str | None = None) -> None:
        """取消/中断时把尚未启动的 Task 一次性收尾。"""
        if state not in TERMINAL_STATES:
            state = "cancelled"
        try:
            async with self._db_factory() as db:
                await db.execute(
                    update(MaintenanceTask)
                    .where(
                        MaintenanceTask.job_id == self.job_id,
                        MaintenanceTask.kind == self.kind,
                        MaintenanceTask.state == "queued",
                    )
                    .values(
                        state=state,
                        error=error[:500] if error else None,
                        finished_at=_utcnow(),
                    )
                )
                await db.commit()
        except Exception:
            logger.exception(
                "维护子任务收尾失败 job=%s kind=%s", self.job_id, self.kind
            )


async def list_tasks(db, job_id: str) -> list[dict]:
    rows = (
        await db.execute(
            select(MaintenanceTask)
            .where(MaintenanceTask.job_id == job_id)
            .order_by(MaintenanceTask.created_at, MaintenanceTask.id)
        )
    ).scalars().all()
    return [task_to_dict(row) for row in rows]
