# Home Theater 部署指南

本分支已完全 PostgreSQL 化，不再保留 SQLite 路径。部署前请先安装并初始化 PostgreSQL。

## 系统要求

- Python 3.11+（推荐 3.13）
- Node.js 18+ 及 npm
- PostgreSQL 16+
- ffmpeg（可选）：用于 m3u8 下载后的 TS 片段合并；未安装时会降级为直接字节拼接
- 本地语义搜索（可选）：额外安装 ONNX Runtime 等依赖并下载约 24 MB 模型；纯 CPU 可用，
  首次建索引可能耗时数小时，低配 NAS 建议不启用

## 安装 PostgreSQL

### Windows

**方式一 — 官网安装包（推荐）**：
1. 访问 https://www.postgresql.org/download/windows/
2. 下载 PostgreSQL 16+ 安装包
3. 按向导安装，记住为 `postgres` 用户设置的密码，端口保持默认 `5432`

**方式二 — Chocolatey**：
```powershell
choco install postgresql
```

**方式三 — Scoop**：
```powershell
scoop install postgresql
```

### Linux（Ubuntu/Debian）

```bash
sudo sh -c 'echo "deb http://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" > /etc/apt/sources.list.d/pgdg.list'
wget --quiet -O - https://www.postgresql.org/media/keys/ACCC4CF8.asc | sudo apt-key add -
sudo apt update
sudo apt install postgresql-16
sudo systemctl enable postgresql
sudo systemctl start postgresql
```

### macOS

```bash
brew install postgresql@16
brew services start postgresql@16
```

### Docker（快速体验）

```bash
docker run -d \
  --name home-theater-pg \
  -e POSTGRES_DB=home_theater \
  -e POSTGRES_USER=home_theater \
  -e POSTGRES_PASSWORD=your_password \
  -p 5432:5432 \
  -v pgdata:/var/lib/postgresql/data \
  postgres:16
```

## 初始化数据库

使用 psql：

```powershell
psql -U postgres
```

```sql
CREATE DATABASE home_theater;
CREATE USER home_theater WITH PASSWORD 'your_password';
GRANT ALL PRIVILEGES ON DATABASE home_theater TO home_theater;
\q
```

验证连接：

```bash
psql postgresql://home_theater:your_password@localhost:5432/home_theater -c "SELECT version();"
```

## 配置环境变量

```powershell
cd backend
copy .env.example .env
```

编辑 `.env`：

```env
DATABASE_URL=postgresql+asyncpg://home_theater:your_password@localhost:5432/home_theater
PORT=8000
LOG_LEVEL=INFO
DEFAULT_DOWNLOAD_ROOT=D:\Downloads
```

可选的本地语义搜索配置（默认关闭；也可用安装脚本自动写入）：

```env
EMBEDDING_ENABLED=false
EMBEDDING_MODEL=bge-small-zh-v1.5
EMBEDDING_MODEL_DIR=
EMBEDDING_THREADS=4
EMBEDDING_BATCH_SIZE=8
EMBEDDING_SYNC_INTERVAL_SECONDS=1800
```

## 一键首次部署（Windows，推荐）

准备 PostgreSQL 和数据库账号，按上一节创建 `backend/.env` 并填好 `DATABASE_URL`，
然后运行：

```powershell
.\install.cmd
```

脚本会创建 `backend/.venv`（若不存在）、安装后端基础依赖和前端依赖、复制缺失的
`.env` 模板、初始化空数据库或校验已有数据库，并在交互式首次安装时询问是否启用
本地语义搜索。默认不安装 embedding 可选依赖和模型；已有配置不会被覆盖。

```powershell
.\install.cmd -NoEmbedding      # 非交互/明确不启用
.\install.cmd -WithEmbedding    # 非交互/明确启用
```

完成后运行 `.\start.cmd`。后续升级仍使用 `update.cmd`；需要改变语义搜索选择时
使用 `setup-embedding.cmd`。

## 安装依赖

后端：

```bash
cd backend
pip install -e .
```

如需启用本地语义搜索，改为安装可选依赖（或在安装后运行 `setup-embedding`）：

```bash
cd backend
pip install -e ".[embedding]"
```

前端：

```bash
cd frontend
npm install
```

## 初始化/更新数据库

数据库初始化只执行一次，升级程序后单独执行更新；启动服务本身不再执行建表、索引或数据迁移。

首次安装（空数据库）：

```powershell
.\init.cmd
```

已有数据库升级：

```powershell
.\update.cmd
```

也可以直接运行底层脚本：

```powershell
backend\.venv\Scripts\python.exe backend\scripts\init_db.py
backend\.venv\Scripts\python.exe backend\scripts\update_db.py
backend\.venv\Scripts\python.exe backend\scripts\update_db.py --check
```

`update_db.py --check` 只检查结构版本，不写库；`start.ps1` 启动前会做同样的版本校验。更新前建议先停止后端并备份数据库。

首次运行 `init.cmd` 时会询问是否启用本地语义搜索。也可以随时运行：

```powershell
.\setup-embedding.cmd          # 交互启用/停用
.\setup-embedding.cmd -Check   # 只检查依赖、模型和编码自检
.\setup-embedding.cmd -Enable  # 非交互启用
.\setup-embedding.cmd -Disable # 只关功能，不卸载依赖/模型
```

启用后需要重启应用；若数据库结构版本落后，先运行 `update.cmd`（会创建
`video_embeddings` 表）。后台会自动开始首次建索引，进度见 `/api/embedding/status`。
`EMBEDDING_THREADS` 默认 4，CPU/内存紧张的 NAS 可保持 2–4。

## 启动

### Windows 一键脚本

```powershell
# 生产模式（单端口托管前后端）
.\start.ps1

# 开发模式（后端 8000 + 前端 5173 热更新）
.\start.ps1 -Dev

# 停止
.\stop.ps1
```

### 手动启动

后端（终端 1）：

```bash
cd backend
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

前端（终端 2）：

```bash
cd frontend
npm run dev
```

浏览器访问：`http://localhost:5173`

### 生产模式

```bash
cd frontend && npm run build
cd backend && python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

浏览器访问：`http://<本机IP>:8000`（局域网可用）或 `http://localhost.com:8000`（本机）

### Docker 一键部署

```bash
# 首次安装
docker compose build
docker compose up -d db
docker compose run --rm app python scripts/init_db.py
docker compose up -d

# 升级程序后
docker compose build
docker compose run --rm app python scripts/update_db.py
docker compose up -d

docker compose logs -f app
docker compose down
```

可选启用本地语义搜索（模型文件挂载到宿主的 `backend/models`）：

```bash
docker compose -f docker-compose.yml -f docker-compose.embedding.yml build
docker compose -f docker-compose.yml -f docker-compose.embedding.yml run --rm app \
  python scripts/update_db.py
docker compose -f docker-compose.yml -f docker-compose.embedding.yml run --rm app \
  python scripts/setup_embedding.py --enable --skip-deps-install
docker compose -f docker-compose.yml -f docker-compose.embedding.yml up -d
```

数据通过 Docker volume 持久化。

## 局域网访问

- 确保防火墙允许 `8000` 端口入站
- `localhost.com` 已解析到 `127.0.0.1`，本机可直接访问；断网无法解析时，在 `hosts` 文件添加 `127.0.0.1 localhost.com`

## 常见问题

| 问题 | 解决 |
|------|------|
| `psql: 连接被拒绝` | 检查 PostgreSQL 服务是否启动 |
| `密码认证失败` | 确认 `.env` 中的密码与安装时设置的一致 |
| `数据库不存在` | 先执行 `CREATE DATABASE home_theater;` |
| `端口 5432 被占用` | 修改 PostgreSQL 端口后，同步修改 `.env` 中的 `DATABASE_URL` |
