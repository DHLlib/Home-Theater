# 性能优化方案：SQL、索引、缓存与并发调度

> 状态：方案评审（2026-12-16）；2026-12-17 决定不改 PostgreSQL 配置/数据盘，仅实施软件部分，第一批已完成
> 适用：FastAPI + PostgreSQL 16 + React 前端；当前按单进程部署理解
> 关联：`docs/architecture/aggregation-rebuild-plan.md`、`AGENTS.md` §9、§15

## 1. 结论摘要

当前性能瓶颈不是 Python/Rust 语言本身，按投入产出比排序：

1. **PostgreSQL 内存参数和存储介质**：数据库约 4.2 GB，机器有约 48 GB 内存，但
   `shared_buffers` 只有 128 MB；PG 数据目录位于 D 盘机械硬盘（C 盘为 SSD）。
2. **后台重复全表扫描**：爬虫统计每 15 分钟两次全表扫描 `video_cache`；隐藏集合
   最多每 5 分钟全量重建；关系词频统计每 2 小时强制全量刷新；推荐表随每个增量
   聚合批次重建。
3. **增量聚合写路径**：Python 加载 ORM 记录分组，dirty 积压时吞吐受限；
   `refresh_remote_source_counts` 每次子查询都聚合全量 `aggregated_sources`。
4. **索引与数据库维护**：存在多个高度重叠索引、大体积低使用率 GIN 索引、缺少
   重建后显式 `ANALYZE`、autovacuum 未按写密集表调整、维护任务历史无裁剪。
5. **并发调度**：全量刮削等独占锁会长时间挡住聚合 worker，dirty 队列积压；后台
   任务没有统一的预算/夜间窗口/交互优先策略。

不把“整体用 Rust 重写”列入近期方案：当前主要成本是 PostgreSQL 查询、建索引、
磁盘/内存访问和上游网络，重写后端语言不会改变这些成本；如后续发现明确的纯 CPU
热点，再考虑用 Rust 写局部模块或 PyO3 扩展。

## 2. 现状基线（2026-12-16 生产库观测）

### 2.1 硬件与 PostgreSQL 配置

| 项目 | 当前值 |
|---|---|
| 主机内存 | 47.9 GB（空闲约 37 GB） |
| 数据库大小 | 约 4.2 GB |
| 存储 | D 盘 HDD（932 GB 机械盘），C 盘 SSD（224 GB）；PG 数据目录在 D 盘 |
| `shared_buffers` | 128 MB |
| `effective_cache_size` | 4 GB |
| `work_mem` | 4 MB |
| `maintenance_work_mem` | 64 MB |
| `max_connections` | 100 |
| `autovacuum_vacuum_scale_factor` | 0.2 |
| `autovacuum_analyze_scale_factor` | 0.1 |
| `random_page_cost` | 4 |
| `effective_io_concurrency` | 0 |
| `jit` | on |

数据库只有 4.2 GB，理论上可以大量常驻内存；当前配置明显偏保守。
`pg_stat_statements` 尚未安装。

### 2.2 数据量与访问统计

- `video_cache`：约 162 万行；表约 1.66 GB，索引约 873 MB。
- `aggregated_videos`：约 40.9 万行；表约 94 MB，索引约 282 MB。
- `aggregated_sources`：约 161.9 万行；表约 178 MB，索引约 385 MB。
- `video_categories`：约 33.2 万行；表约 17 MB，索引约 35 MB。
- `video_meta_external`：约 121,468 行、约 191 MB；`video_enrichment_misses`：
  约 206,670 行、约 68 MB。
- `hidden_videos`：约 13 万行。
- `maintenance_jobs`：38,280 行，全部为终态记录，约 11 MB，尚无保留策略。

累计统计（非单次请求，需 `pg_stat_statements` 精确归因）：

- `video_cache`：`seq_scan=7,673`，`seq_tup_read≈38.9 亿`；
- `video_cache` 索引中 `actors_trgm` 约 273 MB，统计期内约 108 次扫描；
  `director_trgm` 约 47 MB，约 108 次扫描；
- `ix_video_cache_site_detail` 约 31 MB，累计索引读取约 12.7 亿项。

### 2.3 后台任务与日志观测

- 日志中累计约 **1,522 次增量聚合批次**；每一批都会触发一次
  `rebuild_recommended_videos`（删除并重新插入 15 行推荐表）。
- `refresh_remote_source_counts` 当前会给 `site_remote_categories` 全表计数：
  其分组子查询没有站点过滤。手工对比：
  - 全量 `GROUP BY site_id, type_id`：约 **527 ms**；
  - 单站过滤后的同型查询：约 **306 ms**（`site_id=1`，约 8.2 万来源）。
- 全量刮削持全局 catalog 独占锁的观测窗口约 31 分钟；期间聚合 worker 不消费
  dirty，`aggregated_dirty_titles` 曾积到约 **10,618** 行。
- 历史慢请求日志中，`/api/videos/detail`、`/api/play/sources/analyze`、
  `/api/sites/{id}/probe` 的慢主要来自上游资源站网络；探测约 5 秒是超时预算，
  不是 SQL 慢。
- 关系统计缓存 TTL 6 小时，但 `stats_refresh_loop` 每 2 小时强制全量刷新；
  `_people_stats` 对 `video_cache.actors/director` 做全量正则拆分，`_local_tag_stats`
  对 tags 做全量 unnest。
- 隐藏集合代码中最大刷新间隔 5 分钟（`_HIDDEN_REFRESH_INTERVAL=300`），
  在存在禁用站点/分类且列表活跃时会周期全量 DELETE/INSERT。

## 3. SQL 与查询优化

### 3.1 `refresh_remote_source_counts`：站点过滤下推到子查询

位置：`backend/app/services/catalog/category_links.py`

当前实现只在最外层 `UPDATE` 使用 `rc.site_id = ANY(...)`，子查询仍然对所有来源
做 `GROUP BY site_id, type_id`。增量聚合会针对受影响站点批频繁调用。

建议：

- 当传入 `site_ids` 时，在子查询内同时加 `AND site_id = ANY(...)`；
- 或拆成两步：只重算受影响 `site_id` 的远程分类计数；
- 配合 `(site_id, type_id)` 索引验证 `EXPLAIN`，必要时在换表/批量写入后
  `VACUUM ANALYZE` 以启用 index-only scan。

预期：单站场景明显降低每次增量批次的全表聚合成本；这是低风险优先项。

### 3.2 `update_stats_cache`：合并两次全表扫描

位置：`backend/app/services/ingest/crawler_state.py`

当前每 15 分钟最多计算一次：

1. 按 `site_id` 聚合 `count / has_detail / detail_error`；
2. 再对全表做一次 `count / with_detail / max(source_updated_at)`。

建议：

- 一次扫描按 site 统计，并带上 `max(source_updated_at)`；全局 total、with_detail
  由 site 行求和得到，避免第二次全表扫描；
- `aggregated_count` 可从重建/换表维护的计数或 `pg_class.reltuples` 近似值获取，
  或降低刷新频率；
- 统计只服务 Ops 看板，建议刷新间隔从 15 分钟改为 30–60 分钟；保留
  `computed_at` 展示，必要时支持页面手动刷新；
- 若 Ops 页面是唯一使用方，可考虑改为“页面打开且缓存超过阈值才后台刷新”。

### 3.3 推荐表重建节流

位置：`backend/app/services/catalog/aggregator.py::refresh_aggregated_view`

每次增量刷新结束时都会调用 `rebuild_recommended_videos`，导致每个 dirty 批次
多一次查询/删除/插入/提交。建议：

- 推荐表按时间节流（例如 30–60 秒最多一次），或聚合 worker 消费完当前 dirty
  批次后再重建；
- `/api/videos/recommended` 读取端短缓存；
- 减少无变化时的写入（比较结果后再决定是否 DELETE/INSERT）。

### 3.4 增量聚合改为 SQL 集合运算

位置：`backend/app/services/catalog/aggregator.py::incrementally_update_aggregated_tables`

当前会读取 `VideoCache` ORM 对象，在 Python 中按 `(norm_title, year)` 分组、
回填年份、选标题，再分批 INSERT。dirty 队列积压时 CPU 和数据库往返都较高。

建议：

- 把全量重建的 CTE 抽成可按 `norm_title` 集合过滤的 SQL 版本；
- 删除旧组、插入视频/来源、`source_count` 对账在同一事务内用集合 SQL 完成；
- Python 仅负责批调度、进度、异常和后续分类/推荐等派生步骤。

注意：需要保证与全量重建完全一致的年份回填、标题排序、year NULL/`-1` 语义和
分类投影一致性；先用回归测试和真实库副本比较结果，再替换执行路径。

### 3.5 hidden 投影增量维护

位置：`backend/app/api/videos/common.py`

当前定期全量扫描来源表并重建 `hidden_videos`。建议：

- 站点/分类启用状态变化时做全量重建（低频）；
- 聚合/分类投影变化时，只对受影响的 `video_id` 计算并更新 hidden 行；
- 全量刷新间隔视正确性要求调整到 15–30 分钟，作为兜底；
- 换表后仍需保证 hidden 失效，并避免旧进程读到空表（已有 generation 机制）。

### 3.6 关系词频与 TMDB 统计

位置：`backend/app/services/discovery/relations.py`

- `stats_refresh_loop` 每 2 小时强制刷新，且 TTL 为 6 小时；可降低强制刷新频率，
  或把统计结果持久化到表里，避免每次重建内存字典时重扫千万行；
- 启动时 `warm_stats()` 与 hidden 预热、启动迁移等多个全量任务不要完全重叠，
  可以错峰/延迟；
- TMDB 扫描和词频刷新在低峰运行，或在用户正在看片时暂停/降速。

### 3.7 其他查询细节

- 列表查询目前先运行一次 `probe` 再分页；可按条件合并，只在需要 raw fallback
  时探测；
- `/api/videos/home-sections` 每次执行两次候选查询再加载来源，建议短 TTL 响应缓存；
- 列表现有排序（`latest_updated_at DESC, id DESC`、分类排序、year 排序）是否需要
  复合索引，应先对典型请求做 `EXPLAIN ANALYZE`，不要凭感觉加索引；
- `detail`、`play/sources/analyze`、站点探测慢项主要是外部网络，优化方向应是连接
  复用、超时/重试预算和交互路径取消，而不是 SQL。

## 4. PostgreSQL 配置、索引与维护

### 4.1 内存与存储配置（高优先级）

当前数据库 4.2 GB、宿主内存 48 GB，但 `shared_buffers=128 MB`。建议先备份配置，
在测试/低峰窗口调整并观察：

- `shared_buffers`：**4–8 GB**（先从 4 GB 观察，避免一次过大）；
- `effective_cache_size`：**16–24 GB**（按 OS 实际缓存能力）；
- `work_mem`：全局 **16 MB** 左右；聚合重建、统计、批量查询会话单独加大；
- `maintenance_work_mem`：**512 MB–1 GB**，主要用于重建建索引/大排序；
- `jit`：用典型查询对比开启/关闭成本后再决定，不盲目修改；
- `random_page_cost=4` 对当前 D 盘机械盘是合理的；如果数据库数据目录或 WAL
  迁到 SSD，再调整为更低值；
- 迁移数据目录/WAL 到 C 盘 SSD 可能对随机读写有显著帮助，但需要停机、备份、
  调整 PostgreSQL 服务和权限；列入待确认项，不直接执行。

### 4.2 显式 ANALYZE / VACUUM

- 聚合重建在影子表建完索引后、换表前执行 `ANALYZE` 影子表，避免新表依赖
  autovacuum 的偶然时机；
- 重建/批量维护会话设置更高 `maintenance_work_mem`；
- 对 `video_cache` 这类高频更新大表调整 autovacuum（例如降低
  `autovacuum_vacuum_scale_factor`、`autovacuum_analyze_scale_factor`），
  并评估 off-peak `VACUUM (ANALYZE)`；
- 当前 `video_cache` 约有 9.7 万 dead tuple，上一次 autovacuum 距观测时间较久，
  需要结合写入量观察。

### 4.3 索引策略：先测量，后精简

建议先把 `pg_stat_statements`、索引使用统计至少观察几天，再把索引映射到具体
查询和页面，不根据换表后一小时的数据直接删除索引。

候选方向：

- `video_cache.actors_trgm`（273 MB）和 `director_trgm`（47 MB）体积大、统计期内
  仅约 108 次使用；确认 Explore/关系查询的实际价值后，评估是否保留、缩小或
  改为其他召回路径（例如优先走 TMDB 数组索引）；
- `aggregated_sources` 上存在多个前缀重叠索引（`site_type_id`、`site_type_video`、
  `site_video`、`type_name`、`type_id` 等，共约 220 MB）；按端点映射后合并；
- `ix_video_cache_site_detail` 当前读取量很大，但 99.9% 的行 `has_detail=true`；
  可评估 partial index（如 `WHERE has_detail = false`）或覆盖已有统计查询的索引；
- 列表排序、分类/站点过滤是否缺复合索引，先用 `EXPLAIN ANALYZE` 验证；
- 清理 `aggregated_videos_dup_backup`、`category_aliases` 等遗留对象（确认无
  依赖后）；`maintenance_jobs` 增加保留策略（终态任务保留 7 天/最近 N 条）；
- 若确定 TMDB 数据不需要，可清空/归档 `video_enrichment_misses`、
  `video_meta_external` 等大表；这会同时减少磁盘和统计扫描。

### 4.4 统计信息与计划稳定性

- 每个重建/重大批量写入后检查 `pg_stats`、`last_analyze`、`last_autoanalyze`；
- 对关键列表/分类/关系查询保留 `EXPLAIN (ANALYZE, BUFFERS)` 基线，作为回归；
- 索引精简前记录接口 p95 与计划变化。

## 5. 缓存方案

### 5.1 后端进程内缓存

新增或强化的缓存：

- `/api/videos/home-sections`：按 generation/分类与站点变更版本 + 短 TTL（15–30 秒）；
- `/api/discovery/related/{seed}`：按稳定工作键（`norm_title + year` 或 work_key）+ TTL，
  不用聚合 id 做长期键；聚合重建后按 generation 失效；
- `/api/videos/recommended`：推荐表本身只有 15 行，减少重建次数 + 读取短缓存；
- 分类筛选映射、分类统计已有 60 秒缓存；保持并确保分类/站点变更事件主动失效；
- `_hidden_video_filter` 当前每个请求读取一次 `aggregation_generation`，可加
  1–5 秒短缓存或由进程内事件更新，避免每次列表请求多一次 DB 往返；
- 缓存值必须带版本/代际，跨进程（例如 CLI 触发的重建）通过持久化
  `aggregation_generation` 之类版本号失效。

不建议目前引入 Redis：单进程、低并发部署下，进程内缓存 + PostgreSQL 版本标记
足够；多进程部署前先解决调度、SSE、内存缓存一致性问题。

### 5.2 数据库缓存与预计算

- 预计算放在数据库中、需要低频刷新的统计（crawler stats、关系词频、分类统计）
  可考虑快照表/物化表，避免每次全量扫描；
- 现有 `recommended_videos` 就是预计算读模型，应保持低频刷新；
- 若后台任务和交互查询共享缓存，要避免后台全表扫描把热点页挤出内存。

### 5.3 前端与静态资源

- 首页/列表可按后端 generation 版本做短期 IndexedDB/React Query 缓存；
- 海报图片增加服务端缓存/缩略图（WebP、尺寸裁剪、失败回退）对首屏体验的提升
  通常大于 SQL 微调；
- API 可加 ETag/304；静态资源已有 hash 文件，保持长期缓存；
- 前端已做虚拟列表、海报懒加载，继续避免一次性加载大图片。

## 6. 并发调度

### 6.1 锁粒度与聚合 worker

现状：`crawl.full`、`detail.fill`、`cache.cleanup`、删站、过滤清理持有全局
catalog 独占锁；聚合 worker 在独占操作期间暂停消费。观测到一次全量刮削持有
锁约 31 分钟，dirty 队列积压约 1 万条。

可选方案（需逐项验证并发语义）：

1. 区分操作类型：只写 `video_cache`、不改聚合/分类投影的操作，允许聚合 worker
   以低优先级并发运行；涉及删站/分类等操作继续严格互斥；
2. 全量刮削从全局 catalog 独占改为按站点持锁 + 共享 lane，减少对其他任务阻塞；
3. 保持锁策略不变，先通过 SQL 增量优化提升 worker 排空速度，并把全量刮削安排
   在维护窗口。

不能只删锁或放宽锁：必须验证删站、过滤清理、分类投影、dirty 快照的并发边界，
并通过回归测试。

### 6.2 后台任务预算与优先级

- 聚合 worker 每轮限制处理批次数，批间让出；按 dirty 队列长度自适应；
- 后台任务增加时间预算/速率限制：crawler stats、hidden 刷新、关系统计、
  TMDB 扫描、全量重建；
- 支持夜间/低峰窗口；用户正在播放（已有 `playback_guard`）或交互请求活跃时降低
  后台并发；
- 启动阶段错峰执行隐藏预热、关系统计、聚合启动自愈和迁移（当前多个全量任务
  可能在启动后重叠）；
- 任务失败/超时应退避，避免反复全表扫描。

### 6.3 连接池与进程模型

- 交互请求与后台任务当前共用连接池；可给后台任务设置独立并发上限/
  `statement_timeout`/`lock_timeout`，避免后台扫描把连接或 IO 占满；
- 单进程部署下不建议直接增加 uvicorn worker 数量；多 worker 前必须解决：
  - 内存缓存/SSE 广播一致性；
  - 调度器/维护协调器的单例假设；
  - advisory lock 目前可跨进程，但应用层状态不共享；
- 若未来 dirty 队列仍长期积压，可在按 `norm_title` 哈希分片、每片有独立锁的
  前提下增加聚合 worker；这应建立在 SQL 集合化和索引优化之后。

### 6.4 可观测性

- 安装 `pg_stat_statements`（需调整 `shared_preload_libraries` 并重启 PostgreSQL）
  获取按 SQL 的调用次数和总耗时；
- 记录：
  - 接口 p50/p95、慢请求原因（DB vs 外网）；
  - 各后台任务阶段耗时、锁持有时间；
  - `aggregated_dirty_titles` 队列长度、排空速度；
  - hidden 刷新耗时、关系统计刷新耗时；
  - 索引使用率、表/索引膨胀、autovacuum 状态；
  - 事件循环 lag（已有）；
- 每次优化前后用同一份真实数据副本或同一时间窗对比。

## 7. 实施顺序与验收

### 第一批：低风险、先收益

1. PostgreSQL 内存参数（4–8 GB `shared_buffers`、`effective_cache_size` 等），
   先在副本/低峰验证；必要时启用 `pg_stat_statements`；
2. 重建影子表显式 `ANALYZE`，重建会话提高 `maintenance_work_mem`；
3. `refresh_remote_source_counts` 子查询下推站点过滤；
4. `update_stats_cache` 合并扫描并评估 30–60 分钟刷新间隔；
5. 推荐表重建节流；
6. `maintenance_jobs` 终态记录裁剪、清理遗留表；
7. `_hidden_video_filter` 的 generation 查询加短缓存。

验收：`audit_aggregated.py` 仍全 0；列表/详情/搜索接口无明显回归；后台任务
平均 IO 和全表扫描次数下降；dirty 队列排空时间缩短。

### 第二批：中等改造

1. 增量聚合 SQL 集合化；
2. hidden 投影增量维护；
3. home-sections / discovery related 缓存 + generation 失效；
4. 索引使用观察（至少几天）后合并/删除/partial index 实验；
5. `video_cache` autovacuum 调参与 off-peak VACUUM；
6. 关系统计/TMDB 统计降频或持久化。

验收：脏队列排空速度、全量重建耗时、接口 p95、磁盘读写下降且不增加错误日志。

### 第三批：并发调度

1. 评估聚合 worker 与全量刮削的锁解耦；
2. 后台任务预算、夜间窗口、连接池隔离；
3. 若仍不足，再考虑聚合 worker 分片；
4. 多进程部署另行设计，不混入本批。

## 8. 回滚与风险控制

- 改动前备份 PostgreSQL 配置/数据库（至少保留源站配置和缓存备份策略）；
- 每项优化独立分支、独立提交，可单独回滚；
- 任何新索引先验证使用率和写入影响；任何缓存必须可失效；
- SQL 语义改动（增量聚合、隐藏投影）必须用真实数据副本对比重建结果；
- 调整 `shared_buffers`/`work_mem` 需重启 PostgreSQL，选择低峰并记录变更前后
  指标；不要一次同时改多项再归因。

## 9. 待确认项

1. PostgreSQL 数据目录/WAL 是否迁到 C 盘 SSD？迁移窗口和备份方案；
2. `shared_buffers` 目标值（建议先 4 GB，观察后决定 8 GB）；
3. Ops 统计刷新间隔是否可接受 30–60 分钟；
4. hidden 投影可接受的最大陈旧时间（5 / 15 / 30 分钟）；
5. 全量刮削锁是否允许放宽，以及允许哪些操作与聚合 worker 并发；
6. TMDB 数据是否清理/归档（会影响 Explore 数据和统计）；
7. 本方案从第几批开始实施，以及是否先在真实库副本做基准对比。

## 10. 软件部分实施记录（2026-12-17）

按“不改 PostgreSQL 配置、不迁移数据盘、不重启 PostgreSQL”的范围，第一批已实施：

- `refresh_remote_source_counts` 的站点过滤下推至聚合子查询；
- `update_stats_cache` 合并为单次 `video_cache` 扫描，刷新间隔提高到 60 分钟；
- 增量聚合的推荐表重建增加 60 秒最短间隔；
- `hidden_videos` 兜底刷新间隔从 5 分钟提高到 60 分钟，并改为增量维护：
  聚合/分类变化时只重算受影响 `video_id`；站点自动禁用/恢复也会失效 hidden 缓存；
- 关系词频统计强制刷新从 2 小时提高到 6 小时；
- 列表请求读取 `aggregation_generation` 失败/成功结果增加 5 秒短缓存；
- 聚合影子表重建显式 `ANALYZE`，并在建索引会话内临时提高
  `maintenance_work_mem`（只影响重建会话，不改全局配置）。
- 增量聚合改为 SQL 集合运算：抽出共享的 `aggregation_sql.py`，按 dirty 的
  `norm_title` 数组过滤 `video_cache`，在同一事务内完成删除旧组、视频/来源写入、
  受影响组 `source_count` 对账、分类投影和远端计数刷新；与全量重建复用同一组 CTE。
- hidden 投影增量维护：`refresh_hidden_videos_for_ids` 在分类重算事务内更新受影响
  视频的 hidden 成员资格；全量刷新 SQL 的站点条件改为单次 `bool_and` 聚合。
- 读取缓存：`/api/videos/home-sections` 增加 10 秒响应缓存，
  `/api/discovery/related/{video_id}` 增加 60 秒、256 条 LRU 缓存；
  两者都注册现有分类/隐藏缓存失效事件，站点与系统分类 API 同时广播失效。
- 列表查询去掉正常路径上先 `LIMIT 1` probe 的重复查询；越界页空结果只在
  需要区分空表 fallback 时补探测。
- 维护任务历史裁剪：终态任务保留最近 7 天且最多 1,000 条，启动时和每日
  维护循环各执行一次，清理 Job 时同步清理没有外键的 `maintenance_tasks`。
- 聚合锁粒度：`refresh_aggregated_view` 和聚合 worker 在 `full_crawl_*`、
  `fill_videolist_*`、`cleanup_expired_*`、`ingest_filter_purge` 期间继续消费；
  删站和未知操作仍保持阻塞。
- 关系统计增加 per-provider 并发单飞，避免启动预热与探索页首次请求重复执行
  全表统计；持久化物化表留待有峰值证据时再评估。
- 新增 `ix_aggregated_videos_updated_id`（`latest_updated_at DESC, id DESC`），
  同步模型、启动 DDL 与影子重建索引清单；默认列表查询不再做增量排序。
  按用户确认只新增索引，不删除现有索引、不改 PostgreSQL 参数。

未实施、需单独确认：现有冗余索引的 `DROP INDEX`（P3b）。PostgreSQL 参数与
SSD 迁移已按用户决定明确不做。
