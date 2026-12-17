"""更新已有 Home Theater 数据库到当前代码所需结构。

后端启动不再执行建表与一次性迁移；升级程序后运行本脚本。
--check 只校验版本，不执行迁移，可被启动脚本用于快速失败。

用法：
    backend\\.venv\\Scripts\\python.exe backend\\scripts\\update_db.py
    backend\\.venv\\Scripts\\python.exe backend\\scripts\\update_db.py --check
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
os.chdir(BACKEND_DIR)
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.constants import DATABASE_SCHEMA_VERSION  # noqa: E402
from app.db import engine  # noqa: E402
from app.services.database_setup import (  # noqa: E402
    assert_schema_current,
    update_database,
)


async def main() -> int:
    parser = argparse.ArgumentParser(description="更新 Home Theater 数据库结构")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验数据库结构版本，不执行迁移",
    )
    args = parser.parse_args()

    try:
        if args.check:
            await assert_schema_current()
            return 0
        applied = await update_database()
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] 数据库更新失败: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()

    if applied:
        print(
            f"数据库更新完成，schema version={DATABASE_SCHEMA_VERSION}"
            f"（应用迁移版本: {applied}）"
        )
    else:
        print(f"数据库结构已是最新版本: schema version={DATABASE_SCHEMA_VERSION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
