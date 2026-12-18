<p align="center">
  <img src="docs/assets/logo.svg" width="96" alt="Home Theater logo" />
</p>

<h1 align="center">Home Theater</h1>

<p align="center">
  <a href="README.md">简体中文</a> · <a href="README.en.md">English</a>
</p>

<p align="center">
  <strong>个人视频聚合与探索系统</strong><br />
  多站采集 · 聚合去重 · 知识图谱 · 显式选源
</p>

<p align="center">
  <img alt="version" src="https://img.shields.io/badge/version-0.1.0-4ADE80" />
  <img alt="last commit" src="https://img.shields.io/github/last-commit/DHLlib/Home-Theater?branch=master" />
  <img alt="license" src="https://img.shields.io/github/license/DHLlib/Home-Theater" />
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" />
  <img alt="React" src="https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black" />
  <img alt="TypeScript" src="https://img.shields.io/badge/TypeScript-5-3178C6?logo=typescript&logoColor=white" />
  <img alt="PostgreSQL" src="https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white" />
  <img alt="Docker" src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white" />
</p>

<p align="center">
  <a href="#功能">功能</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#常用命令">常用命令</a> ·
  <a href="#技术栈">技术栈</a> ·
  <a href="#文档">文档</a>
</p>

<p align="center">
  <img src="docs/assets/screenshots/home.png" width="860" alt="首页：分类卡片" />
</p>

面向本机或局域网使用，无账号体系，纯 Python + React 部署。播放和下载始终由用户**显式选择来源**。

> 截图来自实际运行，片名、来源和评分仅作示例。

## 界面

### 探索（知识图谱）

搜索一部片作为种子，展开一张星座图：节点是相关作品，连线表示共享关键词、类型或合集。相关度越高，节点离中心越近。

<p align="center">
  <img src="docs/assets/screenshots/explore.png" width="860" alt="探索页：星座图与完整详情卡" />
</p>

- 默认展示 20 部相关作品，点击任意节点可切换中心；
- 左下角是完整详情卡：海报、导演/演员、类型、简介、**选源播放 / 下载 / 收藏**、来源与选集，可折叠；
- 拖动节点整理布局，窗口缩放会重新计算圈层。

### 详情

来源分类（采集站原始类名）与系统分类（聚合后的归类结果）并列展示；补全成功后显示 TMDB 类型、关键词、本地标签和简介。

<p align="center">
  <img src="docs/assets/screenshots/detail.png" width="720" alt="详情：标签、简介与来源" />
</p>

### 分类设置

两级系统分类：大类只做分组，小类挂载远程分类。按站点列出远程类名，手动挂到小类；一个远程分类只能挂一个小类，同一远程类名在不同站点可以挂到不同小类。未挂载的内容进入「未分类」。

<p align="center">
  <img src="docs/assets/screenshots/category-settings.png" width="860" alt="分类设置：左侧系统分类，右侧远程分类" />
</p>

## 功能

### 采集与聚合

- 多站并发采集 `ac=list` / `ac=videolist`，按 `normalize_title + year` 聚合去重；
- 预聚合表 `aggregated_videos` + `aggregated_sources`，首页、搜索、分类列表优先读本地；
- 聚合写入原子：全量重建和增量刷新都在单事务内完成视频与来源，进程中断不会留下孤儿行；
- 启动自愈：空表自动重建、清理恢复标记重放、孤儿来源补齐；
- 站点健康探测与自动禁用/恢复；增量抓取有页数上限，避免和前台抢资源；
- 陈旧来源审计为只读任务，异常只报告、不误删。

### 分类

- 系统分类为两级结构，大类只做分组，只有小类能挂远程分类；
- 远程分类快照来自各站 `ac=list`，按 `site_id + remote_id` 唯一；
- 挂载关系按站点独立维护；视频级分类是由来源 votes 得到的稀疏投影，未挂载不投票；
- 挂载/解绑走后台任务队列，接口立即返回任务 id，前端轮询进度；
- 历史自动映射、智能匹配和模板服务已退役，当前只做手动挂载。

### TMDB 补全

- 后台静默补全，不影响列表和播放；补全结果存 `video_meta_external`，未命中记 `video_enrichment_misses`；
- 作品身份用稳定的 `norm_title + 年份`（`work_key`），聚合行 id 变化不会导致重复补全；
- 初次全量扫描自动启动、可断点续跑；后续聚合新增作品自动入队；
- 存类型、关键词、合集、中文简介，以及 cast / director 的 **TMDB person ID** 和本地化姓名；
- 解说、预告片、花絮等非正片作品不参与匹配，避免复用原片的 TMDB 元数据；
- 人物相关性按 person ID 匹配，中英文名、译名差异不会影响结果；本地演员名只作为未补全作品的兜底；
- 未配置 `TMDB_API_KEY` 时自动关闭，核心功能不受影响。

人物 ID 回填（只补 credits，不改其它字段）：

```powershell
cd backend
.\.venv\Scripts\python.exe scripts\backfill_credits.py --limit 20000
```

### 本地语义搜索（可选组件）

- 默认关闭。启用后才安装 `onnxruntime` / `numpy` / `tokenizers`，并下载
  `bge-small-zh-v1.5` ONNX int8 模型（约 24 MB）；不引入 PyTorch；
- 后台为 TMDB 已补全作品建索引，向量写入 `video_embeddings` 表，CPU 精确检索，
  不依赖 pgvector；
- 仅当标题检索完全没有结果时回退到语义结果；播放和下载仍由用户显式选源；
- 索引范围是 TMDB 作品的 `external_id + media_type` 去重集合，TMDB 简介优先，
  缺失时用清洗后的来源站简介；没有简介的作品只生成元数据文档；
- 首次建索引在 CPU 上可能耗时较久；可通过 `EMBEDDING_THREADS` 和
  `EMBEDDING_SYNC_INTERVAL_SECONDS` 控制资源；
- 状态接口：`GET /api/embedding/status`。

Windows 首次运行 `init.cmd` 时会询问是否启用；之后也可以单独运行：

```powershell
.\setup-embedding.cmd          # 交互选择启用/停用
.\setup-embedding.cmd -Check   # 只检查依赖、模型和编码自检
```

Docker（NAS）使用可选 compose 覆盖：

```bash
docker compose -f docker-compose.yml -f docker-compose.embedding.yml build
docker compose -f docker-compose.yml -f docker-compose.embedding.yml run --rm app \
  python scripts/setup_embedding.py --enable --skip-deps-install
docker compose -f docker-compose.yml -f docker-compose.embedding.yml up -d
```

### 相关性计算

探索页的相关性不是简单的标签重合，而是加权余弦：

```
关键词：idf(词)          （全库词频，泛标签直接丢弃）
类型：  idf(类型) × 2/3
本地标签：idf(标签)
cos = 共享特征点积 / 两个向量模长
score = min(1, cos + 0.35 × 同合集)
```

- 相似度低于 0.08 不连边；
- 连边条件：同合集，或同导演，或 ≥2 位同演员，或 1 位同演员 + 共享类型/标签，或 ≥2 个稀有关键词，或 1 个稀有关键词 + 共享类型/标签，或 1 个稀有本地标签 + 共享类型，或 ≥2 个稀有本地标签；
- 同导演额外加 0.15；分数为 0–1，直接决定节点到中心的距离。

### 本地标签扩源

资源站的 `vod_tag` / `vod_class` 清洗后写入 `video_cache.tags`：

- 归一「动作片 → 动作」，丢弃 `HD`、`国语`、`更新至第 N 集`、地区、短剧等噪声；
- 过滤片名碎片和长尾噪声（出现次数 < 8 的标签不进相关性）；
- 启动时建 GIN 索引；回填脚本只更新已有缓存行：

```powershell
cd backend
.\.venv\Scripts\python.exe scripts\backfill_tags.py --site-id 28
```

脚本每处理一页写一次 `.tmp/backfill_tags_<site>.json` 游标，中断后重跑会从游标续跑。

### 播放与下载

- 显式选源播放 / 下载，xgplayer 支持 HLS / MP4 / WebM；
- 播放保护：播放期间爬虫、清理、后台探测与下载自动退让；
- 设置页共享「按需画质分析 / 播放保护 / 轻量画质增强」开关；
- 可选播放加速：m3u8 分片经本机后端多连接拉取并缓存，绕过资源站单连接限速；
- 播放进度记忆、收藏、断点续传下载；m3u8 并发分片下载，ffmpeg 合并失败时降级拼接。

### 运维

- 后台维护任务统一走 `maintenance_jobs`：全量/增量抓取、videolist 补全、失效资源清理；
- 任务可取消、可恢复，重启后遗留活动任务标记为 `interrupted`；
- 统一操作锁避免抓取与清理并发写聚合；
- 深色/浅色双主题、响应式布局；移动端只读浏览；
- 事件循环看门狗与慢请求日志用于排查卡顿。

## 技术栈

| 层级 | 技术 |
|---|---|
| 后端 | Python 3.13、FastAPI、SQLAlchemy 2.0 async、asyncpg、httpx |
| 前端 | React 18、TypeScript、Vite、TanStack Query、react-router-dom、framer-motion |
| 知识图谱 | d3-force + Canvas 2D |
| 播放器 | xgplayer v3 + xgplayer-hls.js |
| 数据库 | PostgreSQL 16+（pg_trgm、数组类型、GIN 索引） |
| 部署 | uvicorn / Docker Compose |

## 快速开始

前提：Python 3.11+、Node.js 18+、PostgreSQL 16+。

**推荐的 Windows 首次部署路径**：准备 PostgreSQL 和数据库账号后，将
`backend/.env.example` 复制为 `backend/.env` 并填写 `DATABASE_URL`，然后运行
`.\install.cmd`。脚本会创建虚拟环境、安装前后端依赖、初始化或校验数据库，并询问
是否启用可选的本地语义搜索；最后运行 `.\start.cmd`。

非交互安装用 `.\install.cmd -NoEmbedding`；明确需要语义搜索用
`.\install.cmd -WithEmbedding`。已有 `.env`、虚拟环境和数据库不会被覆盖。
以下保留手动步骤，便于排查和自定义部署。

### 1. 准备数据库

```sql
CREATE DATABASE home_theater;
CREATE USER home_theater WITH PASSWORD 'your_password';
GRANT ALL PRIVILEGES ON DATABASE home_theater TO home_theater;
```

### 2. 配置环境

```powershell
cd backend
copy .env.example .env
# 编辑 .env，至少设置 DATABASE_URL
```

关键变量：

| 变量 | 说明 |
|---|---|
| `DATABASE_URL` | PostgreSQL 连接串，格式 `postgresql+asyncpg://user:pass@host:5432/home_theater` |
| `PORT` | 后端端口，默认 8000 |
| `DEFAULT_DOWNLOAD_ROOT` | 下载根目录 |
| `TMDB_API_KEY` | TMDB API Key；留空则关闭补全 |
| `TMDB_ENRICH_RPS` | 补全请求速率，默认 6 |
| `TMDB_SCAN_CONCURRENCY` | 补全并发，默认 6 |
| `MAX_CONCURRENT_DOWNLOADS` | 最大同时下载数 |

### 3. 安装依赖

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\pip install -e .

cd ..\frontend
npm install
```

### 4. 初始化/更新数据库

首次安装（数据库为空时执行一次）：

```powershell
.\init.cmd
```

升级程序后（已有数据库）：

```powershell
.\update.cmd
```

启动脚本不再执行建表、索引和一次性数据迁移；未初始化或版本不匹配时会快速失败并提示先运行上述脚本。

首次安装还会询问是否启用可选的本地语义搜索（embedding）；也可以稍后运行
`.\setup-embedding.cmd` 完成同样的选择。该组件需要额外依赖、模型下载和首次建索引，
低配 NAS 建议保持关闭。

### 5. 启动

```powershell
# Windows 一键启动（生产模式：构建前端并由后端托管）
.\start.cmd

# 开发模式：后端 8000 + 前端 5173 热更新
.\start.cmd -Dev

# 停止
.\stop.cmd
```

`start.cmd` 是绕过 PowerShell 执行策略的包装器，参数与 `start.ps1` 一致。

手动启动：

```powershell
# 后端
cd backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000

# 另开一个终端：前端开发服务
cd frontend
npm run dev
```

Docker：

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
```

启用可选的本地语义搜索：

```bash
docker compose -f docker-compose.yml -f docker-compose.embedding.yml build
docker compose -f docker-compose.yml -f docker-compose.embedding.yml run --rm app \
  python scripts/setup_embedding.py --enable --skip-deps-install
docker compose -f docker-compose.yml -f docker-compose.embedding.yml up -d
```

打开 `http://localhost:8000`（生产）或 `http://localhost:5173`（开发），在「设置 → 站点」添加采集站。

## 常用命令

| 命令 | 说明 |
|---|---|
| `python scripts/verify.py` | 提交前质量门：静态检查 + 前端测试 |
| `python scripts/verify.py --full` | 完整验收：后端 PostgreSQL 测试 + 生产构建 |
| `python scripts/verify.py --install-hook` | 安装本地 pre-commit 质量门 |
| `backend/.venv/Scripts/python.exe backend/scripts/audit_aggregated.py` | 聚合一致性 + 陈旧来源只读审计 |
| `python backend/scripts/init_db.py` | 首次初始化空数据库（已有库拒绝执行） |
| `python backend/scripts/update_db.py` | 升级已有数据库结构 |
| `python backend/scripts/update_db.py --check` | 只校验数据库结构版本，不写库 |
| `python backend/scripts/clean_intro_html.py --dry-run` | 统计历史简介中的 HTML 标记 |
| `python backend/scripts/clean_intro_html.py` | 一次性清洗历史简介 HTML |
| `cd backend; pytest` | 后端测试 |
| `cd frontend; npm run typecheck; npm run test` | 前端类型检查与测试 |
| `cd frontend; npm run build` | 构建前端 |
| `.\init.cmd` / `.\update.cmd` / `.\start.cmd` / `.\stop.cmd` | Windows 初始化、更新、启停 |

后端测试使用独立数据库（`DATABASE_URL` 库名加 `_test` 后缀，可用 `TEST_DB_URL` 覆盖），每个用例前清空业务表。

## 项目结构

```
Home-Theater/
├── backend/
│   ├── app/
│   │   ├── api/            # 路由：videos、play、downloads、sites、maintenance…
│   │   ├── services/
│   │   │   ├── ingest/     # 抓取、落库、聚合写入
│   │   │   ├── catalog/    # 聚合中间表、分类、推荐
│   │   │   ├── enrichment/ # TMDB 补全（client / matcher / service）
│   │   │   ├── discovery/  # 知识图谱相关性
│   │   │   ├── playback/   # 播放、加速、画质分析、播放保护
│   │   │   └── operations/ # 维护任务、调度、健康探测
│   │   ├── models.py       # SQLAlchemy ORM
│   │   └── main.py         # 应用入口、生命周期、启动自愈
│   ├── scripts/            # 补全、标签回填、审计等运维脚本
│   └── test/               # pytest
├── frontend/
│   └── src/
│       ├── pages/          # 首页、搜索、详情、探索、设置、运维…
│       ├── components/     # 卡片、详情、来源选择、探索图…
│       └── api/            # HTTP 客户端
├── docs/                   # 部署、设计、架构、踩坑记录
├── contracts/              # 验收条件
├── scripts/verify.py       # 统一质量门
├── start.ps1 / stop.ps1    # Windows 启停
└── docker-compose.yml
```

## 数据流

1. 调度器/维护任务按站点拉取分类和视频列表，写入 `video_cache`；
2. 聚合器按 `(norm_title, year)` 生成 `aggregated_videos` + `aggregated_sources`；
3. 补全 worker 为新增作品查询 TMDB，写入 `video_meta_external`；
4. 探索页按关键词/类型/本地标签计算加权余弦，返回种子与相关节点；
5. 前端读取本地聚合数据渲染首页、搜索与详情；播放/下载走显式选源。

## 已知限制

- 资源站可用性、速度和播放格式不受本项目控制，失效资源需要等待清理任务回收；
- TMDB 对国产网络电影、地方剧和冷门老片覆盖有限，未命中的作品没有 TMDB 标签，只能依赖本地标签；
- 探索页的相关性仍是词袋 + 本地标签模型，不懂同义词和语义；本地 embedding 语义搜索是独立可选组件（默认关闭，先覆盖 TMDB 已补全作品，暂不覆盖全部未补全资源）；
- 本系统没有登录和权限控制，仅建议在本机或可信局域网运行；
- 移动端只提供浏览，分类映射等配置在桌面端完成。

## 许可证

本项目采用 [MIT License](LICENSE)，Copyright © 2026 DHLlib。

## 文档

- [部署与 PostgreSQL 初始化](docs/setup.md)
- [设计系统](DESIGN.md)
- [产品定位](PRODUCT.md)
- [贡献与质量门](CONTRIBUTING.md)
- [踩坑记录](docs/lessons-learned.md)
- [架构与恢复流程](docs/architecture/)
