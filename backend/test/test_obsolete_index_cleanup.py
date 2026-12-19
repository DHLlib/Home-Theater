"""退役聚合索引清理迁移测试。"""
from sqlalchemy import text

from app.services.database import setup as database_setup
from conftest import engine


async def test_drop_obsolete_aggregate_indexes(monkeypatch):
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_video_categories_updated "
                "ON video_categories (updated_at)"
            )
        )

    monkeypatch.setattr(database_setup, "engine", engine)
    await database_setup._drop_obsolete_aggregate_indexes()

    async with engine.connect() as conn:
        remaining = await conn.scalar(
            text(
                "SELECT count(*) FROM pg_indexes "
                "WHERE indexname = 'ix_video_categories_updated'"
            )
        )
    assert remaining == 0
