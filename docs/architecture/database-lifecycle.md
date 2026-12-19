# 数据库初始化、更新与启动

Home Theater 把数据库生命周期拆成三种独立操作，避免每次进程启动都重复执行
建表、索引和一次性数据迁移。

## 三种操作

### 1. 首次安装：`init`

```powershell
.\init.cmd
# 或
backend\.venv\Scripts\python.exe backend\scripts\init_db.py
```

- 只允许目标库中还没有任何 Home Theater 应用表时执行；
- 执行 `create_all`、扩展、索引、种子分类和当前版本的全部迁移；
- 最后写入 `app_config.schema_version`；
- 已有数据库会拒绝执行，避免误清空/误迁移。

### 2. 版本更新：`update`

```powershell
.\update.cmd
# 或
backend\.venv\Scripts\python.exe backend\scripts\update_db.py
```

- 用于升级程序后的已有数据库；
- 只执行尚未应用的迁移版本（当前包含 version 1 基线和 version 2 的
  `video_embeddings` 可选语义检索表）；
- 迁移互斥使用 PostgreSQL advisory lock；
- 支持只检查不写入：

```powershell
.\update.cmd --check
# 或
backend\.venv\Scripts\python.exe backend\scripts\update_db.py --check
```

更新前建议停止后端并备份数据库。更新脚本不会在应用启动时自动执行。

### 3. 启动：`start`

```powershell
.\start.cmd
# 或
.\start.ps1
```

应用 lifespan 只做运行时工作：

- 日志、TLS、数据库连通性；
- 校验 `app_config.schema_version`，不匹配立即失败并提示先执行 `update`；
- 恢复中断任务、启动维护/聚合/分类队列等 worker；
- 启动 LISTEN、SSE、调度器和下载协调器。

启动不再执行 `create_all`、DDL、默认分类播种、历史数据迁移或序列修复。

## 历史数据一次性清洗

资源站历史简介中的 HTML 标签不由 schema migration 处理，使用独立的一次性脚本：

```powershell
# 只统计，不写库
backend\.venv\Scripts\python.exe backend\scripts\clean_intro_html.py --dry-run

# 清洗 video_cache.intro / video_meta_external.intro
backend\.venv\Scripts\python.exe backend\scripts\clean_intro_html.py
```

脚本按主键分批、可重复执行，只更新确实带 HTML/实体标记的行，不修改
`cached_at`，也不会影响聚合投影。抓取链路本身在入库前独立清洗新数据。

## 迁移开发约定

- 迁移实现集中在 `backend/app/services/database/setup.py`；
- 新迁移追加到 `MIGRATIONS`，版本号递增；
- 同步修改 `backend/app/constants.py` 的 `DATABASE_SCHEMA_VERSION`；
- 每个迁移必须可重复执行或在版本落后时能安全补跑；
- 破坏性迁移必须先写备份/回滚说明，并在发布说明中明确提示。

## Docker

首次安装：

```bash
docker compose build
docker compose up -d db
docker compose run --rm app python scripts/init_db.py
docker compose up -d
```

升级程序后：

```bash
docker compose build
docker compose run --rm app python scripts/update_db.py
docker compose up -d
```

## 当前未包含的运行时预热

以下任务仍会在启动后进入后台，但不属于 schema/一次性数据初始化：

- 关系词频统计预热；
- 隐藏集合刷新；
- 聚合表为空时的后台重建；
- 维护历史和中断任务恢复。

后续如需降低低配机器启动后的峰值，可再将这些任务改为延迟、空闲或按需触发。
