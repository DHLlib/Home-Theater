# System Context — Home Theater v0.1.1

**最后更新**: 2026-12-18

**环境**: Python 3.13, FastAPI, React 18, Vite 5, PostgreSQL 16, xgplayer v3

---

## 基线 AC（23/23，均已实现）

| AC | 状态 | 后端文件 | 前端文件 |
|----|------|---------|---------|
| AC-001 站点管理 | ✅ | `api/sites.py` | `pages/Ops.tsx`、`components/ops/SiteOpsSheet.tsx` |
| AC-002 分类映射 | ✅ | `api/category_settings.py`, `api/system_categories.py`, `services/category_links.py` | `components/category-settings/CategorySettings.tsx` |
| AC-003 首页聚合 | ✅ | `api/videos.py`, `services/aggregator.py` | `pages/Home.tsx` |
| AC-004 视频搜索 | ✅ | `api/videos.py` | `pages/Home.tsx` |
| AC-005 视频详情 | ✅ | `api/videos.py`, `services/resolver.py` | `pages/DetailModal.tsx` |
| AC-006 播放地址解析 | ✅ | `services/parser.py`, `services/resolver.py` | — |
| AC-007 显式选源 | ✅ | — | `components/SourcePicker.tsx` |
| AC-008 xgplayer 播放 | ✅ | — | `components/VideoPlayer.tsx`, `pages/Player.tsx` |
| AC-009 播放进度 | ✅ | `api/progress.py` | `pages/Player.tsx` |
| AC-010 收藏管理 | ✅ | `api/favorites.py` | `pages/Favorites.tsx` |
| AC-011 下载任务管理 | ✅ | `api/downloads.py` | `pages/Downloads.tsx` |
| AC-012 断点续传下载 | ✅ | `services/downloader.py` | — |
| AC-013 站点健康监控 | ✅ | `services/scheduler.py`, `services/health.py` | `pages/Ops.tsx`、`components/ops/SiteOpsSheet.tsx` |
| AC-014 VideoCache | ✅ | `api/videos.py`, `models.py` | — |
| AC-015 前端 IndexedDB 缓存 | ✅ | — | `utils/cache.ts` |
| AC-016 SSE 推送 | ✅ | `api/sse.py`, `services/event_bus.py` | `api/sse.ts` |
| AC-017 局域网部署 | ✅ | `main.py`, `config.py` | — |
| AC-018 刮削日志 | ✅ | `services/crawler.py` | `pages/Ops.tsx`、`components/ops/CrawlLogs.tsx` |
| AC-019 刮削看板 | ✅ | `api/videos.py` | `pages/Ops.tsx`、`components/ops/TrendPanel.tsx` |
| AC-020 手动触发刮削 | ✅ | `api/videos.py` | `pages/Ops.tsx`、`components/ops/TaskRecords.tsx` |
| AC-021 移动端响应式 | ✅ | — | `mobile/`, `styles/global.css` |
| AC-022 播放器手势控制 | ✅ | — | `components/VideoPlayer.tsx` |
| AC-023 网络传输优化 | ✅ | `main.py`, `api/videos.py` | `utils/cache.ts` |

## 2026-11 新增能力

| 能力 | 关键实现 | 说明 |
|---|---|---|
| 手动分类挂载 | `services/category_links.py`, `api/category_settings.py` | 站点远程分类 → 小类；按站点唯一，一远程只挂一个小类，一小类可挂多个 |
| 后端分类队列 | `services/category_link_queue.py`, `category_link_jobs` | 挂载/解绑只入队返回 202，单工作协程串行执行与重算；前端轮询任务状态 |
| 远程分类快照 | `site_remote_categories` + `/api/category-settings/refresh` | 从 `ac=list` 拉取全部分类；爬虫用最新快照抓取，映射不影响抓取范围 |
| 视频级分类 | `video_categories` + `aggregated_sources.remote_category_id` | 按整数远程分类 ID 投票；未分类 = 无投影行；只写实际变化的投影行 |
| 分类删除 | `api/system_categories.py` | 解挂载 + 视频置 NULL + 删分类，不迁移、不重新投票 |
| 出厂分类播种 | `main._init_default_categories` | 空库首次播种；`app_config.system_categories_seeded` 防删除后复活 |
| 禁用站点隐藏内容 | `videos._hidden_video_filter` | 禁用站点从列表/搜索/分类计数中隐藏 |
| 浅色主题 | `styles/theme.css`, `lib/theme.ts` | 深色 `cinema` / 浅色 `light`，偏好持久化 |
| 启动自愈 | `main.CacheControlStaticFiles` + `lazyWithRetry` | 旧 HTML 引用失效 chunk 时自动重载，不再白屏 |
| 默认分类首页 | `api/videos.py`、`components/HomeCategorySections.tsx`、`hooks/useHomeSections.ts` | 顶级分类按系统排序动态生成，每类最多 8 条最新视频；首页分类栏也显示 0 内容分类（弱化样式，点击进入空态）；不展示推荐或混合视频墙 |
| 播放兜底 | `VideoPlayer` 12s 缓冲提示 / 30s 判定 + `play.py` 线路探测 | 无首帧先提示「线路较慢」，30 秒才报失败；校验 HTTP 状态，HEAD 受限时 Range GET 复核 |
| 高清 / 稳定双推荐 | `source_media_info`、`media_metadata.py`、`source_quality.py` | 每片每源区分声明/检测/实测；高清看媒体参数，稳定看本机播放证据；不自动选源 |
| 按需媒体分析 | `media_analysis.py`、`useAutoMediaAnalysis` | 打开详情自动逐批分析，每批最多 2 源；关闭详情停止后续，不全库采样、不下载未选源分片 |
| 播放保护与轻量增强 | `playback_guard.py`、`playback_enhancement.py` | 播放时后台任务退让；可选 Lanczos + Unsharp，单 ffmpeg 进程、失败回退原源 |
| 分类设置单页 | `components/category-settings/CategorySettings.tsx` | 左系统树 + 右已挂载/可挂载（按站点分组）；新增/改名/删除、启用/禁用、手动勾选挂载、搜索结果全选、后端队列状态、0 内容分类保留 |
| 分类软禁用 | `system_categories.enabled`、`hidden_videos`、`video_categories` | 父分类禁用联动子类；视频从首页/列表/搜索/推荐/详情隐藏；只改可见性，不删除分类、映射或视频，重新启用恢复；启停后失效隐藏集合与前端查询缓存 |
| 清除失效资源 | `videos.cleanup_expired` + `cleanup_candidates` 表 | 全站游标分页后台任务，连续两轮缺失才删；三档滑动条限速；可停止续跑；删除缓存与 `cleanup_recovery_titles` 标记同事务 |
| 播放加速 | `services/stream_accel.py`, `api/play.py` | m3u8 分片经后端并发预取 + LRU 缓存，绕过 CDN 单连接限速；默认关闭 |
| 聚合并发与原子性 | `aggregator.py` advisory lock + upsert + 单事务 | 跨进程串行重建；全量/增量的视频与来源同事务提交，失败整体回滚，不再产生孤儿行 |
| 聚合中断恢复 | `main._bootstrap_aggregated_tables`、`cleanup_recovery_titles`、`repair_orphan_aggregate_sources` | 空表重建；清理标记重放；孤儿来源后台补齐并校正 `source_count` |
| 聚合陈旧来源审计 | `audit_stale_aggregate_sources`、`scripts/audit_aggregated.py` | 启动时最多每 24h 只读检查来源是否仍指向 `video_cache`；只报告，不自动删除 |
| 性能与可观测 | `services/tls.py`、共享客户端池、`event_loop_lag`、`slow_request` | 见 §15 性能检查清单 |
| 统一站点运维 | `services/maintenance.py`、`api/maintenance.py`、`hooks/useMaintenance.ts`、`pages/Ops.tsx`、`components/ops/*` | 全量/增量/补全/清理统一 job_id、去重、取消、进度与中断恢复；SSE + GET 快照；手动探测写健康日志但不改变自动禁用计数 |
| videolist 批量补全进度 | `crawler.run_fill_job` + `detail.fill` 任务 | 手动与每日本地 04:00 定时共用协调器；`details.fill` 保留 FillStatus；401/403 单站熔断，WAF 人机校验按 10/30/60 秒退避重试；取消与重启中断分别展示 |
| 资源站请求健壮性 | `services/source_client.py`、`services/crawler.py` | `ids` 保持字面逗号（避开把 `%2C` 判为可疑请求的 WAF）；`SourceChallengeError` 区分人机校验与接口 403；补全退避重试、列表抓取中止本轮；网络错误文案带中文原因 |
| 站点判重与删除排队 | `services/site_urls.py`、`api/sites.py`、`services/site_deleter.py`、`utils/batchSniff.ts`、`components/BatchSniffDialog.tsx` | 地址归一化（忽略 scheme/默认端口/末尾斜杠/主机大小写）+ 名称宽松判重（去图标/标点）；空站点删除不等全局锁，有数据站点排队最多 15 分钟并上报阻塞任务；重复点击幂等 |
| 批量嗅探 TVBox 配置 | `utils/batchSniff.ts`、`api/sites.py` batch-probe | 支持 `[{name,url}]`、`[{name,api}]`、`{api_site:{...}}` 三种输入，上限 100；跳过时结果写明「已存在：<站点名>」 |
| 本地语义搜索（可选组件） | `services/embedding/`、`api/embedding.py`、`video_embeddings`、`setup-embedding` | 默认关闭；启用后装 ONNX Runtime 并下载 BGE 量化模型，后台为 TMDB 已补全作品建索引；标题检索完全无结果时回退语义分页；不引入 PyTorch，不使用 pgvector |

---

## API 端点清单

### Sites (`/api/sites`)
- `GET    /api/sites` → list_sites
- `POST   /api/sites` → create_site（名称 + 归一化地址判重，重复返回 409；新增站点自动拉取一次远程分类快照）
- `PATCH  /api/sites/{site_id}` → update_site（启用/禁用会失效隐藏缓存）
- `DELETE /api/sites/{site_id}` → delete_site（立即返回；后台删除，空站点直接删，有数据站点排队等全局锁并上报阻塞者）
- `POST   /api/sites/{site_id}/probe` → probe_site
- `POST   /api/sites/probe-batch` → probe_sites_batch（NDJSON 逐站返回，结果写健康日志）
- `POST   /api/sites/batch-probe` → batch_probe（新站嗅探、按归一化地址 + 名称宽松判重、跳过写明已有站点、自动添加、记录 site.discover、触发 lifecycle 全量；单次最多 100 条）
- `GET    /api/sites/export` / `POST /api/sites/import` → 站点配置导入导出（旧的 categories/mappings 字段仅兼容，不再参与分类决策）

### Videos (`/api/videos`)
- `GET    /api/videos` → list_videos（聚合表，`category=`/`sort=`/`mode=`）
- `GET    /api/videos/search` → search_videos（短词前缀索引 + 回退）
- `GET    /api/videos/recommended` → recommended_videos（60s 缓存；默认首页不展示）
- `GET    /api/videos/home-sections` → 默认首页分区，返回 `{sections: [{category, items}]}`（启用顶级分类按系统排序，每类最多 8 条最新聚合视频，仅非空分区）
- `GET    /api/videos/categories/stats` → category_stats（分类计数 + 未分类数，60s 缓存；0 内容分类也会出现在前端分类栏）
- `POST   /api/videos/detail` → video_detail（缓存优先，过期 stale-while-revalidate）
- `GET    /api/videos/crawler/status` → crawler_status
- `POST   /api/videos/crawler/full` → trigger_full
- `POST   /api/videos/crawler/incremental/{site_id}` → trigger_incremental
- `GET    /api/videos/crawler/stats` → crawler_stats
- `GET    /api/videos/crawler/logs` → crawler_logs
- `POST   /api/videos/crawler/fill-videolist` → 启动批量补全 videolist 后台任务，立即返回 `{message, site_id, started, status}`（started=false 表示已有任务在运行）
- `GET    /api/videos/crawler/fill-videolist/status` → 补全任务 FillStatus（运行期间前端轮询；终态 done/partial/failed/interrupted 才刷新统计）
- `DELETE /api/videos/cache` → clear_video_cache
- `POST   /api/videos/cleanup-expired` → 启动全站失效清理后台任务（`speed=eco|normal|fast`，`dry_run`）
- `GET    /api/videos/cleanup-expired/status` → 清理进度（站点数/已检查/已删除/待确认/ETA）
- `POST   /api/videos/cleanup-expired/cancel` → 停止清理并保留游标

### Maintenance (`/api/maintenance`)
- `GET    /api/maintenance/overview` → 站点健康、详情缺口、最近刮削与调度快照
- `GET    /api/maintenance/jobs` → 统一任务历史/活动任务（limit、active_only）
- `POST   /api/maintenance/jobs/{kind}` → 提交 crawl.full / crawl.incremental / detail.fill / cache.cleanup
- `GET    /api/maintenance/jobs/{job_id}` → 任务快照（含 details.fill / details.cleanup）
- `POST   /api/maintenance/jobs/{job_id}/cancel` → 合作式取消
- `maintenance_progress` SSE 只提示刷新快照，活动任务有 2 秒低频兜底轮询；旧 crawler/cleanup API 仍可用

### Category Settings (`/api/category-settings`)
- `GET    /api/category-settings/overview` → 系统分类树（含 videos/remotes 计数）+ 汇总
- `GET    /api/category-settings/remotes` → 远程分类快照（按站点、挂载状态、样例、stale）
- `POST   /api/category-settings/links` → 批量挂载入队（立即返回 202 + job_id；后台串行执行）
- `GET    /api/category-settings/jobs/{job_id}` → 挂载/解绑任务状态（queued/running/done/failed、affected_videos、error）
- `GET    /api/category-settings/queue` → 后端队列 queued/running 计数
- `DELETE /api/category-settings/links` → 批量解除挂载入队（立即返回 202 + job_id；后台串行执行）
- `POST   /api/category-settings/refresh` → 重新拉取所有站点远程分类快照
- `POST   /api/category-settings/sites/{site_id}/refresh` → 单站刷新

### System Categories (`/api/system-categories`)
- `GET    /api/system-categories` → 分类树（两类：大类只分组，小类可挂载）
- `POST   /api/system-categories` / `PATCH` / `DELETE` → 新增/改名/调序/删除；删除不迁移，相关视频直接变未分类

### Play (`/api/play`)
- `GET    /api/play/sources` → 播放源列表（高清/稳定双推荐 + 媒体证据）
- `POST   /api/play/sources/analyze` → 当前视频按需媒体分析（每次最多 2 源）
- `POST   /api/play/events` → 批量上报播放事件（event_id 幂等，首帧可带实测媒体参数）
- `POST   /api/play/heartbeat` → 播放会话心跳，后台任务退让
- `GET    /api/play/episodes` → 集列表（仅首集做可达性探测，缓存 3 分钟）
- `GET    /api/play/enhance/capability` → 本机增强能力
- `POST   /api/play/enhance` → 当前来源轻量增强；`GET /enhance/{session}/{file}` 读取，`DELETE` 停止
- `GET    /api/play/proxy-m3u8` → m3u8 去广告代理
- `GET    /api/play/accel/m3u8` → 播放加速：改写 playlist 分片地址（需开启加速）
- `GET    /api/play/accel/segment` → 播放加速：分片代理（并发预取 + LRU 缓存 + Range 透传）

### Downloads (`/api/downloads`)
- `GET/POST /api/downloads`，`POST /{task_id}/pause|resume`，`DELETE /{task_id}`

### Progress (`/api/progress`)
- `POST /api/progress`，`GET /api/progress/recent`，`GET /api/progress`

### Favorites (`/api/favorites`)
- `GET/POST /api/favorites`，`DELETE /api/favorites/{fav_id}`，`GET /api/favorites/status`

### Settings (`/api/settings`)
- `GET/PUT /api/settings/download-root`
- `GET/PUT /api/settings/ad-filter-enabled` → m3u8 去广告开关
- `GET/PUT /api/settings/stream-accel` → 播放加速开关与档位（1/2/3/4 → 2/4/8/16 并发）
- `GET/PUT /api/settings/playback-features` → 按需画质分析、播放保护、轻量增强共享开关
- `GET/PUT /api/settings/max-concurrent-downloads`

### Embedding (`/api/embedding`)
- `GET /api/embedding/status` → 组件是否启用/可用、模型目录、后台同步进度、索引作品数；不返回密钥

### SSE / Health
- `GET /api/sse`，`GET /api/health`

---

## 前端路由清单

| 路由 | 页面 | 说明 |
|------|------|------|
| `/` | Home | 默认顶级分类分区 + 吸顶分类锚点（0 内容分类弱化显示，点击进空态）；搜索/分类筛选复用完整聚合列表，详情弹窗 |
| `/search` | Search | 搜索结果 |
| `/ops` | Ops | 运维：概览、站点卡片/弹层、全局刮削/补全/清理、任务记录、刮削日志 |
| `/favorites` | Favorites | 收藏 |
| `/progress` | Progress | 最近播放 |
| `/downloads` | Downloads | 下载任务，SSE 实时进度 |
| `/settings` | Settings | 分类手动挂载、下载目录（`?tab=categories` / `?tab=download`） |
| `/player` | Player | xgplayer 播放、进度恢复、换源 |

`/dashboard`、`/settings?tab=sites`、`/settings?tab=logs` 均重定向到 `/ops`；移动端底栏新增「运维」，手机壳层 6 项（首页 / 搜索 / 收藏 / 下载 / 运维 / 我的）。

移动端在 `frontend/src/mobile/` 下另有一套页面与路由，共用 `hooks/`、`api/`。

---

## 数据库模型

| 模型 | 表名 | 核心约束 |
|------|------|---------|
| Site | `sites` | `name` UNIQUE，`enabled+sort` 索引 |
| VideoCache | `video_cache` | `(site_id, original_id)` UNIQUE，`norm_title+year` 索引，`title` trgm GIN |
| AggregatedVideoV3 | `aggregated_videos` | `(norm_title, COALESCE(year,-1))` UNIQUE（`uix_aggregated_videos_norm_year`），`latest_updated_at` 索引；分类只在 `video_categories` |
| AggregatedSource | `aggregated_sources` | `(aggregated_video_id, site_id)` UNIQUE，`type_name` 索引 |
| RecommendedVideo | `recommended_videos` | 推荐数据，定期重建；默认首页不再展示 |
| SystemCategory | `system_categories` | 名称 UNIQUE，父子层级 |
| SiteRemoteCategory | `site_remote_categories` | `(site_id, remote_id)` UNIQUE；`last_seen_at` 标记最新快照 |
| SiteCategoryLink | `site_category_links` | `(site_id, remote_id)` UNIQUE；`system_category_id` FK 小类，删除级联 |
| CategoryAlias / SiteCategoryOverride / SiteCategoryMapping | 旧表 | 仅保留历史表，启动一次性清空，不再读写 |
| Favorite | `favorites` | `(title, year)` UNIQUE |
| PlayProgress | `play_progress` | `(title, year)` UNIQUE（NULLS NOT DISTINCT），`updated_at` 索引 |
| PlaybackEvent | `playback_events` | `event_id` UNIQUE；`(site_id, original_id, created_at)` 索引；90 天保留 |
| SourceMediaInfo | `source_media_info` | `(site_id, original_id, episode_index)` 主键；声明/检测/实测分辨率、码率、编码与探测时间 |
| DownloadTask | `download_tasks` | `status`/`created_at` 索引 |
| SiteProbeLog | `site_probe_logs` | 手动/自动探测记录；手动探测不触发自动禁用计数 |
| MaintenanceJob | `maintenance_jobs` | UUID 字符串 PK；`kind/state/created_at` 索引；站点删除后保留历史 |
| CleanupCandidate | `cleanup_candidates` | `(site_id, original_id)` PK；记录连续缺失轮次，两轮确认后才删除 |
| AggregatedDirtyTitle | `aggregated_dirty_titles` | `norm_title` PK；写入 `video_cache` 的同事务登记，唯一聚合 worker 分批消费 |
| SiteCrawlState | `site_crawl_states` | `site_id` PK；每站点抓取进度（`last_vod_time` + 分类状态 JSON），取代旧 `crawler_state` 全局 JSON |
| SiteMaintenanceState | `site_maintenance_states` | `site_id` PK；`next_health_at`/`next_check_at` 索引，维护调度每站点一行 |
| PendingCrawlSite | `pending_crawl_sites` | `site_id` PK；增量抓取持久队列（claimed_at/not_before/attempts） |
| AppConfig | `app_config` | `key` PK；含 `cleanup_cursor:<site_id>`、`stream_accel_enabled`、`stream_accel_level`、`ad_filter_enabled`、`fill_videolist_status`（旧补全接口快照）、`ingest_filter_rules`（采集过滤规则）、`manual_category_reset_v1`（历史分类映射清空标记）、`system_categories_seeded`（出厂分类播种标记）；`crawler_state`/`site_maintenance_schedule` 已迁移到分表，启动时自动删除旧 key |
| VideoEmbedding | `video_embeddings` | `(model, external_id, media_type)` PK；`(model)` 查询；保存代表 `work_key`、float32 向量 BYTEA、模型维度、内容哈希；派生数据可清空重建 |

---

## 关键业务规则（当前实现）

1. **显式选源**：播放/下载前必须选来源，无默认选中。
2. **聚合去重**：`normalize_title(title) + year`；排序用资源站 `source_updated_at`。
3. **分类决策**：按来源的 `(site_id, remote_id)` 查挂载关系投票；未挂载来源不投票，平票按小类排序；不读取旧别名/站点例外。
4. **未分类**：不存在 `video_categories` 投影行，前端用「未分类」伪分类筛选。
5. **禁用站点**：从列表/搜索/分类计数中隐藏（id 列表缓存 60s，>1 万回退子查询）。
6. **缓存优先**：列表/搜索走聚合表；详情有缓存即返回，过期则后台刷新。
7. **播放探测**：交互请求超时 4s、不重试；每来源 6s 硬超时；探测结果缓存 3 分钟。
8. **健康监控**：每 10 分钟探测，连续 3 次失败禁用、连续 2 次成功恢复。
9. **进度上报**：每 15 秒，`beforeunload` 用 `sendBeacon` 兜底。
10. **来源推荐**：播放事件按 `event_id` 幂等写入；质量按来源聚合近 30 天数据，推荐只影响排序与标识，不自动选中。
11. **默认首页**：启用顶级分类按系统 `sort,id` 动态生成锚点；仅非空分区渲染，每类最多 8 条最新聚合视频；0 内容分类在锚点中弱化显示，点击进入分类页空态。分类锚点只滚动定位，「查看全部」、搜索与分类筛选仍使用现有完整列表。
12. **统一站点运维**：长任务写入 `maintenance_jobs` 并返回真实 job_id；手动/定时/启动/生命周期共用协调器；页/子批边界合作取消，重启后遗留活动任务标 interrupted。健康与更新同轮共享一次列表探测，网络错误不误判为无更新。
13. **批量补全 videolist**：新前端读取 `detail.fill` 的 `details.fill`；旧 API 的 FillStatus 快照仍兼容。WAF 人机校验按 10/30/60 秒退避重试同一批，连续四次仍被拦才熔断；接口 401/403 仍立即熔断，剩余条目计 skipped，其余站点继续；提前返回前先落库已取到的详情，有进度后熔断记 partial。取消与后端重启分别显示。
14. **站点判重**：地址按归一化 key（忽略 scheme/默认端口/末尾斜杠/主机大小写），名称先比完全一致再比「去图标/标点」宽松 key；单站添加、批量嗅探、导入三处共用，重复返回 409 或结果标「已存在：<站点名>」。不同域名的镜像站视为不同站点。
15. **站点删除**：接口立即返回，后台任务分两条路径——空站点（无 `video_cache`/`aggregated_sources`）直接删除，不等全局锁；有数据站点排队最多 15 分钟，每 10 秒 SSE 上报「等待其他任务结束：<阻塞任务>」。同站删除在途时重复点击只执行一次。
16. **本地语义搜索**：安装时可选、默认关闭；只索引 TMDB 已补全作品的 `external_id + media_type` 唯一集合，TMDB 简介优先、清洗后来源站简介兜底；标题检索无结果时才回退语义检索，标题结果不被语义结果混排；播放/下载不自动选源。

---

## 已知限制

- 维护协调器的活动任务表是进程内状态；只支持单进程后端，多进程需另行实现数据库租约与跨进程取消。
- 有数据站点的删除最多排队等待全局操作锁 15 分钟；全量刮削更久时会失败并提示稍后重试（删除尚未登记为 `maintenance_job`，不出现在任务记录里）。
- `failed_sources` 字段保留用于兼容旧前端。
- SSE 为单例 EventSource，每客户端 1 秒心跳；规模再大需换 WebSocket。
- 全量重建聚合表时的 Python 回填仍可能造成秒级 lag（待压测验证）。
- 2 字标题中间命中搜索需子串扫描（~300ms），前缀命中为 20ms 级。
- 本地语义搜索当前只覆盖 TMDB 已补全作品，语义结果在标题无命中时才启用；非 TMDB 作品的语义覆盖留给后续范围扩展。
