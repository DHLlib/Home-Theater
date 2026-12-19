import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.constants import OBSOLETE_AGGREGATE_INDEXES
from app.models import Base

TEST_DATABASE_URL = os.environ.get(
    "TEST_DB_URL",
    settings.database_url.rsplit("/", 1)[0] + "/home_theater_test",
)

engine = create_async_engine(
    TEST_DATABASE_URL,
    echo=False,
    # 操作锁/聚合 advisory lock 会额外占一个连接；给测试留出余量
    pool_size=6,
    max_overflow=2,
    pool_pre_ping=True,
)

async_session_factory = async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture(scope="session", autouse=True)
async def _prepare_database():
    """会话级 fixture：建表、安装 pg_trgm 扩展。"""
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        await conn.run_sync(Base.metadata.create_all)
        # 生产库由 main.py 的启动迁移创建；测试库需要同一条表达式唯一索引，
        # 否则增量聚合的 ON CONFLICT 无法命中。
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uix_aggregated_videos_norm_year "
                'ON aggregated_videos (norm_title COLLATE "C", (coalesce(year, -1)))'
            )
        )
        # create_all/drop_all 不会清理旧触发器函数；继承旧测试库时必须显式升级，
        # 否则残留同步逻辑会绕过新模型并掩盖缺失的投影写入。
        await conn.execute(
            text("DROP TRIGGER IF EXISTS trg_sync_video_categories_insert ON aggregated_videos")
        )
        await conn.execute(
            text("DROP TRIGGER IF EXISTS trg_sync_video_categories_update ON aggregated_videos")
        )
        await conn.execute(text("DROP FUNCTION IF EXISTS sync_video_categories_from_legacy()"))
        await conn.execute(text("DROP INDEX IF EXISTS ix_aggregated_videos_cat_updated"))
        await conn.execute(text("DROP INDEX IF EXISTS ix_aggregated_videos_category"))
        for index_name in OBSOLETE_AGGREGATE_INDEXES:
            await conn.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
        await conn.execute(
            text("ALTER TABLE aggregated_videos DROP COLUMN IF EXISTS system_category")
        )
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture(autouse=True)
def _isolate_maintenance_dependencies(monkeypatch):
    """维护任务及其测试只能使用测试库，事件不发送到开发环境。"""
    from app.api import sites, videos_admin, videos_cleanup
    from app.api.videos import common as videos_common
    from app.services.enrichment import service as enrichment_service
    from app.services.operations import scheduler
    from app.services.catalog import aggregator as aggregator_module
    from app.services.shared import catalog_lock
    from app.services.sites import site_deleter
    from app.services.operations.maintenance import maintenance_coordinator
    from app.services.shared.notify_sender import notify_sender
    from app.services.database import setup as database_setup_module

    for module in (sites, videos_common, videos_admin, videos_cleanup, scheduler, site_deleter):
        monkeypatch.setattr(module, "async_session_factory", async_session_factory)
    # 补全服务也只在测试库读写，避免测试触发真实补全写开发库
    monkeypatch.setattr(enrichment_service, "async_session_factory", async_session_factory)
    videos_common._hidden_cache = None
    videos_common._hidden_stale = True
    videos_common._hidden_backoff_until = 0.0
    videos_common._hidden_generation = None
    videos_common._hidden_generation_checked_at = 0.0
    # 上一个测试可能排了后台重建任务，不能让它跑在下一个测试的库上。
    pending_hidden_refresh = videos_common._hidden_refresh_task
    if pending_hidden_refresh is not None and not pending_hidden_refresh.done():
        pending_hidden_refresh.cancel()
    videos_common._hidden_refresh_task = None
    monkeypatch.setattr(maintenance_coordinator, "_db_factory", async_session_factory)
    # 聚合/互斥锁的 advisory lock 连到测试库，不能锁到开发库
    monkeypatch.setattr(aggregator_module, "engine", engine)
    monkeypatch.setattr(catalog_lock, "engine", engine)
    monkeypatch.setattr(
        database_setup_module, "async_session_factory", async_session_factory
    )
    monkeypatch.setattr(database_setup_module, "engine", engine)

    async def _discard_event(channel, event):
        return None

    monkeypatch.setattr(notify_sender, "send", _discard_event)


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """每个测试独立 session：开始前 truncate 所有业务表保证隔离。"""
    async with async_session_factory() as session:
        async with session.begin():
            for table in reversed(Base.metadata.sorted_tables):
                await session.execute(
                    text(f"TRUNCATE TABLE {table.name} RESTART IDENTITY CASCADE")
                )
        await session.commit()
        yield session
