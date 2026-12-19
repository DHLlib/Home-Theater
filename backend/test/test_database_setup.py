"""数据库 schema 版本读取与启动校验测试。"""
import pytest

from app.constants import DATABASE_SCHEMA_VERSION, SCHEMA_VERSION_KEY
from app.models import AppConfig
from app.services.database import setup as database_setup


async def test_schema_version_helpers(db_session):
    assert await database_setup.get_schema_version() == 0
    with pytest.raises(RuntimeError):
        await database_setup.assert_schema_current()

    db_session.add(
        AppConfig(key=SCHEMA_VERSION_KEY, value=str(DATABASE_SCHEMA_VERSION))
    )
    await db_session.commit()

    assert await database_setup.get_schema_version() == DATABASE_SCHEMA_VERSION
    await database_setup.assert_schema_current()


async def test_schema_version_rejects_newer_database(db_session):
    db_session.add(
        AppConfig(key=SCHEMA_VERSION_KEY, value=str(DATABASE_SCHEMA_VERSION + 1))
    )
    await db_session.commit()

    with pytest.raises(RuntimeError, match="结构版本过高"):
        await database_setup.assert_schema_current()
