"""退役聚合索引清理迁移测试。"""
from sqlalchemy import text

import app.main as main_module
from conftest import engine


async def test_drop_obsolete_aggregate_indexes(monkeypatch):
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_video_categories_updated "
                "ON video_categories (updated_at)"
            )
        )

    monkeypatch.setattr(main_module, "engine", engine)
    await main_module._drop_obsolete_aggregate_indexes()

    async with engine.connect() as conn:
        remaining = await conn.scalar(
            text(
                "SELECT count(*) FROM pg_indexes "
                "WHERE indexname = 'ix_video_categories_updated'"
            )
        )
    assert remaining == 0
