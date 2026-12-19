"""首次安装：初始化一个空的 Home Theater 数据库。

只在数据库没有应用表时可用；已有数据库升级请运行 update_db.py。
后端启动不再执行建表与一次性迁移。

用法：
    backend\\.venv\\Scripts\\python.exe backend\\scripts\\init_db.py
"""
from __future__ import annotations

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
from app.services.database.setup import init_database  # noqa: E402


async def main() -> int:
    try:
        applied = await init_database()
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] 数据库初始化失败: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()

    print(
        f"数据库初始化完成，schema version={DATABASE_SCHEMA_VERSION}"
        f"（应用迁移版本: {applied}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
