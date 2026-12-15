# 聚合表全量重建：影子表 + 分桶 + 原子换表（方案）

> 状态：方案评审中（2026-12-16，未实现）
> 适用代码：`backend/app/services/catalog/aggregator.py`、`backend/scripts/rebuild_aggregated.py`、`backend/app/main.py`、`backend/app/api/videos/*`、`backend/app/api/category_settings.py`、`backend/app/services/catalog/video_category_projection.py`、`backend/app/services/enrichment/service.py`

## 1. 背景与现状

### 1.1 当前实现

全量重建入口是 `refresh_aggregated_view(db)`（不带 `affected_norm_titles` 时）→
`rebuild_aggregated_tables(db)` → `_rebuild_aggregated_tables_pg(db, commit=False)`：

```text
BEGIN
  DELETE FROM aggregated_sources
  DELETE FROM aggregated_videos
  INSERT INTO aggregated_videos ... GROUP BY norm_title, year
  INSERT INTO aggregated_sources ... JOIN aggregated_videos
  UPDATE source_count 回填
  refresh_remote_source_counts
  backfill_video_categories
COMMIT
```

- 当前数据量：33 个站点，`video_cache` 162 万行，`aggregated_videos` 40.9 万行，
  `aggregated_sources` 162 万行，`video_categories` 33.2 万行；全量重建约 24 分钟。
- 整个重建是一个事务：中途失败/进程退出会全部回滚；事务一直持有
  `CATEGORY_PROJECTION_ADVISORY_LOCK` 的 xact 锁，分类挂载任务会被卡到重建结束。
- 一次性 `DELETE` 60 多万行主表行 + 150 多万行来源行，且写入过程持续维护 10+ 个索引，
  产生大量 WAL、表和索引膨胀。

### 1.2 已验证的引用关系

指向 `aggregated_videos(id)` 的外键（`pg_constraint` 实测）：

| 表 | 行为 | 行数 |
|---|---|---|
| `aggregated_sources.aggregated_video_id` | CASCADE | 162 万 |
| `video_categories.video_id` | CASCADE | 33.2 万 |
| `hidden_videos.video_id` | CASCADE | 4.8 万 |
| `favorites.video_id` | CASCADE | 4 |
| `play_progress.video_id` | CASCADE | 81 |
| `download_tasks.video_id` | SET NULL | 0 |

`aggregated_sources` 另外有 FK：`site_id → sites`、`remote_category_id → site_remote_categories`，
以及唯一约束 `(aggregated_video_id, site_id, original_id)`。

无外键但保存了聚合行 id 的表：

- `recommended_videos.aggregated_video_id`（展示用，无 FK）
- `video_external_ids.video_id`（仅元数据索引/统计用，查询以 `work_key` 为主）
- `video_enrichment_misses.video_id`（仅未命中记录用，唯一键是 `provider + work_key`）

数据库里没有视图/触发器依赖 `aggregated_videos`/`aggregated_sources`；`mv_aggregated_videos`
是遗留普通表，不参与当前读写；`aggregated_videos_dup_backup` 是历史备份表，不触碰。

注意：当前 `_clear_aggregated_tables()` 的 `DELETE FROM aggregated_videos` 会触发上述
级联：`favorites`、`play_progress`、`hidden_videos`、`video_categories` 会被一起删除，
`download_tasks.video_id` 会被置空。分类投影随后由 `backfill_video_categories` 重建，
hidden 由后台刷新重建，但收藏/进度会直接丢失。这是现状里的一个隐患，新方案要显式
处理这些引用，不能再依赖级联副作用。

### 1.3 已确认的产品前提

- 允许全量重建更换 `aggregated_videos.id`（不保留旧 id）。
- `favorites`/`play_progress` 等用户数据丢失可接受；但仍按“尽量保留 title/year 行、清空
  过期 `video_id`”处理，成本可忽略，不把它们作为性能约束。
- `video_cache` 不删除：重建只从本地 cache 重算，不需要重新爬站点。

## 2. 设计目标

1. 从 24 分钟单事务改为**可分桶、可续跑、可观测、可取消**的重建流程。
2. 读路径全程可用：构建期间读旧表，最后一次短事务切换；不出现“半个库新、半个库旧”。
3. 大表插入期间不维护二级索引：影子表堆表写入 + 最后批量建索引。
4. 不靠重建期间的全局下线来保证正确性：爬虫继续写 `video_cache`，变更由
   `aggregated_dirty_titles` 记录，换表后由聚合 worker 补齐。
5. 所有被替换的表、外键、序列、索引/约束在换表时保持一致，启动时的
   `CREATE INDEX IF NOT EXISTS`/ORM 不产生重复索引或断链。

## 3. 方案

### 3.1 分桶策略（按 norm_title 范围，不用哈希取模）

- 桶必须按作品组切：同一个 `(norm_title, year)` 不能跨桶。
- 用 `norm_title` 的有序区间分桶：重建开始时取 `DISTINCT norm_title` 的少量分位点作为边界，
  每桶条件 `norm_title >= :lo AND norm_title < :hi`（首尾开口），可走现有
  `ix_video_cache_norm_title` 索引。
- 不引入 `hashtext(norm_title) % N` 过滤：当前表上没有对应索引，等于每桶全表扫描
  `video_cache`；范围桶能直接用 btree，也不增加爬虫写入时的索引维护成本。
- 桶数量按目标行数自适应（例如每桶约 10 万条 `video_cache` 行），启动时计算后持久化；
  桶边界在本次 rebuild 状态里固定。

### 3.2 影子表与阶段

影子表（固定名字，重建前清空/重建，同一时间只允许一个 rebuild）：

- `aggregated_videos_next`
- `aggregated_sources_next`
- `video_categories_next`
- `hidden_videos_next`
- `recommended_videos_next`（表很小，也可以换表后立即重建；为原子读一致建议一并切换）

阶段顺序（每步完成后提交并更新 rebuild 状态）：

1. **preflight**：检查磁盘/连接/锁；计算桶边界；创建影子表结构（只保留列默认值/序列，
   不建二级索引）；写入 `rebuild_state`。
2. **videos**：按桶 `INSERT INTO aggregated_videos_next ...`，每批/每桶一个事务。
   桶内仍用现有聚合 SQL（`COLLATE "C"` 分组、title 投票、year 回填、source_count 统计）。
3. **建 videos 需要的索引**：至少建 `(norm_title, COALESCE(year,-1))` 唯一索引和
   `norm_title` 索引，供 sources 阶段 join；其余索引最后统一建。
4. **sources**：按桶 `INSERT INTO aggregated_sources_next ...`，经
   `(norm_title, year)` join 影子视频；桶提交并记进度。
5. **派生表**：用影子 sources + 当前分类挂载关系构建 `video_categories_next`；
   用影子 sources/video_categories 构建 `hidden_videos_next`；构建前清理影子表中
   已不存在的 `site_id` / `remote_category_id` 引用；最后构建 `recommended_videos_next`。
6. **收尾校验**：校验影子视频数与来源数、孤儿视频数（应为 0）、`source_count` 回填；
   对影子表批量创建其余所有索引/唯一约束（从生产库 `pg_indexes`/`pg_constraint`
   的完整清单克隆，包含表达式索引、trgm 索引、INCLUDE 索引）。
7. **swap（单事务，见 3.3）**。
8. **post-swap**：`refresh_remote_source_counts`、`invalidate_hidden_caches`、
   `invalidate_category_caches`、bump aggregation generation、通知 worker 排空 dirty；
   旧表清理/备份按 3.4 处理。

所有阶段都可从持久化状态续跑；桶边界/阶段/进度/时间/错误均落表（建议
`aggregation_rebuild_state` 单行表，或 `app_config` key）。

### 3.3 换表协议

重建全程由 advisory lock 防止并发 rebuild；聚合 worker 不消费 dirty（见 3.5）。
swap 是一个**短事务**：

1. 获取旧表/影子表的必要锁（重命名/删除需要 ACCESS EXCLUSIVE；日常查询很短，
   必要时重试，不在构建期长时间持锁）。
2. 删除指向旧 `aggregated_videos` 的外键：
   - `favorites.fk_favorites_video`
   - `play_progress.fk_play_progress_video`
   - `download_tasks.fk_download_tasks_video`
   - 影子表内 `aggregated_sources_next` / `video_categories_next` / `hidden_videos_next`
     的 FK 建在影子表之间，换名后自然指向新表，不需要重建。
3. 把旧表改名/删除、影子表改为正式名：
   - `aggregated_videos` / `aggregated_sources` / `video_categories` /
     `hidden_videos` / `recommended_videos`（若一并切换）。
   - 先释放旧索引/约束名字，再把新索引/约束改回正式名字（启动时的
     `CREATE INDEX IF NOT EXISTS` 依赖正式名字，不能留临时名字）。
4. 序列归属：`aggregated_videos_id_seq` / `aggregated_sources_id_seq` 先
   `OWNED BY NONE`，新表默认值继续用同一序列；新表接上后再 `OWNED BY 新表.id`，
   避免 `DROP TABLE` 连带删除序列；id 不从旧 id 复用。
5. 清理旧引用：
   - `favorites` / `play_progress` / `download_tasks` 的 `video_id` 置空
     （title/year 主键仍在，接口不返回该列，功能不受影响）；
   - 重建/切换 `video_categories`、`hidden_videos`、`recommended_videos`，不再引用旧 id；
   - 清理换表前已消失的 site/remote 引用并做孤儿检查。
6. 重建入向外键（`favorites`、`play_progress`、`download_tasks`），
   以 `NOT VALID` + 后续/同事务校验的方式尽量缩短 swap 阻塞时间；
   同步更新所有缓存失效。
7. 旧表处理：可以在 swap 后改名为 `*_old` 保留一小段时间用于回滚，但正式索引/约束
   名字必须先释放给新表；建议文档规定保留策略，之后单独事务 DROP，避免长期占用磁盘。

### 3.4 外部表/派生表处理

| 对象 | 重建期间 | 换表时/换表后 |
|---|---|---|
| `favorites` | 不读写 | 去掉旧 FK；`video_id` 置空；title/year/来源 JSON 保留 |
| `play_progress` | 不读写 | 去掉旧 FK；`video_id` 置空；title/year 进度保留 |
| `download_tasks` | 不读写 | 去掉旧 FK；`video_id` 置空（原本就是 SET NULL 语义） |
| `video_categories` | 影子表构建 | 与主表一起换名；分类队列在重建期间暂停 |
| `hidden_videos` | 影子表构建 | 一起换名；`hidden` 内存缓存失效；后台刷新在重建期间暂停 |
| `recommended_videos` | 影子表构建或换表后立即重建 | 需要新 id；不能留旧 id 卡片 |
| `video_external_ids` / `video_enrichment_misses` | 可继续写入 | 无 FK，`video_id` 可能指向旧 id；业务读取以 `work_key` 为准，允许作为统计字段残留 |
| `mv_aggregated_videos` / `aggregated_videos_dup_backup` | 不读写 | 不动，不参与当前路径 |

### 3.5 并发与一致性

#### 聚合 worker / dirty 队列

- 重建期间聚合 worker 必须**只允许写 `video_cache` 的任务继续登记 `aggregated_dirty_titles`，
  不允许消费**；这是为了重建桶读 cache 的时点不同时，重建结束后能补齐变更。
- 暂停必须**跨越进程重启**：advisory lock 在进程退出后释放，不能只依赖内存；需要持久化
  rebuild 状态，worker 启动时发现状态为 rebuilding 就不消费 dirty，直到 rebuild 完成/取消。
- 重建期间 crawler/fill/cleanup/采集过滤清理/删站仍可写 `video_cache` 并登记 dirty；
  它们的 cache 变更会在 swap 后被 worker 重算。重建前的旧表继续服务读请求。

#### 分类挂载/系统分类

- `category_link_queue` 的重算使用 `pg_advisory_xact_lock(CATEGORY_PROJECTION_ADVISORY_LOCK)`；
  重建是多事务长流程，不能在整段流程持有 xact 锁。
- 方案：重建状态置位后，分类队列 worker 在领取任务前检查状态，遇到 rebuilding 时
  把任务保留为等待/不执行；重建结束后按当前新表重算。
- `system_categories` 的删除/移动会级联或修改 `video_categories`；分类挂载的
  attach/detach 会修改 `system_category_links`。这些入口需要在重建期间被暂停或排队
  （或至少禁止删除/移动分类），否则影子 `video_categories_next` 会引用已删除分类或
  使用过期挂载关系。
- `site_remote_categories` 的 crawler/手动刷新会新增分类、删除“未挂载旧行”；
  影子 sources 里的 `remote_category_id` 可能因此失效。收尾阶段必须清理影子表中
  已不存在的 `remote_category_id`（置 NULL）与 site 引用；更稳妥的是重建状态期间
  让远端分类刷新等待或将其操作排队。
- `refresh_remote_source_counts` 依赖 `aggregated_sources`；放到 swap 之后对新表执行
  （分类树上的来源计数短暂滞后可接受），或作为 swap 后第一件事。

#### 站点删除 / 站点新增

- 站点删除会级联删 `video_cache`、站点相关聚合来源，并发删站时影子表可能保留
  已删站点的行。收尾必须删除影子表中不再有 site 的 sources，并清理无来源的视频；
  站点删除登记的 dirty 标题也在 swap 后由 worker 补齐。
- 站点新增/新站全量 crawl 继续写 cache+dirty 即可。

#### hidden 后台刷新

- `refresh_hidden_videos` 每 5 分钟后台 DELETE/INSERT `hidden_videos`，还会做
  lock_timeout 重试；重建期间必须暂停（或让它只写下一张影子隐藏表），否则换表时
  会争锁/写入旧表；换表后 `invalidate_hidden_caches` 并让正常刷新继续。

#### TMDB

- `video_meta_external`/`video_external_ids` 以 `work_key` 为主，跨重建稳定；无 FK 的
  `video_id` 字段会变旧只是统计/溯源信息。
- **库内扫描游标是 `aggregated_videos.id`**（`enrichment/service.py` 的
  `start_scan/after_id/_scan_loop`）：重建换 id 后旧 cursor 会跳过/错位，甚至断点续跑
  逻辑失效。方案要求：重建前暂停 TMDB 库内扫描（或换表后重置 scan 状态/游标，并从 0
  重新扫描），正在跑的 `enrich_video(video_id)` 任务容忍行不存在/按 work_key 重做。
- 按需补全（详情页触发）以标题/年份/work_key 获取作品信息，不依赖稳定聚合 id；
  重建期间短暂查询到旧行/无行应容忍。

#### 读取缓存与前端

- 服务端：`_hidden_cache`、分类计数/分类投影缓存必须在 swap 后失效；`video_query`
  在 hidden 投影失效时会走内联过滤，不会 fail-open。
- 前端 IndexedDB 缓存、React Query 缓存和 Explore 页面里保存的 `aggregated_videos.id`
  会在换 id 后过期：
  - 详情页已经改为按 `title + year` 取元信息（`getWorkMeta`），列表卡片重新拉取后
    使用新 id；播放/下载按 title/year/来源 id 不受影响。
  - `/api/discovery/related/{video_id}`、旧 `getVideoMeta(id)`、收藏/最近里的
    `video_id` 可能指向旧 id。建议换表后 bump 一个 `aggregated_generation`
    并在列表接口/前端缓存层比对，清空 aggregated 缓存或让 Explore 用新列表刷新；
    至少保证过期 id 的请求按「找不到」优雅降级，不弹误导性的错误或让页面崩。
- 后端 API 的 `id` 是展示层 id；换表后客户端刷新即可。这个行为在方案里显式记录，
  不做“id 永远稳定”的假设。

### 3.6 崩溃/中断与进度

- 进度状态持久化：阶段、桶号/总桶数、桶边界、每桶开始/结束时间、错误、run_id。
- 支持在换表前的桶边界取消；已完成的桶不重做（影子表数据保留），下次从当前桶续跑。
- 换表事务本身很短，失败则影子表仍保留，可重试 swap。
- 应用启动时若发现 rebuilding 状态：继续暂停聚合 worker；由 rebuild 任务/脚本显式续跑
  或取消（取消时丢弃影子表并清状态，才恢复 dirty 消费）。不能让离线脚本进程死掉
  后 worker 永久停摆。

### 3.7 性能策略

- 无大范围 DELETE；影子表插入 + 批量建索引，避免 24 分钟事务与巨量 undo/vacuum。
- 桶事务大小受控，便于内存管理和失败重试；parallel index build / `maintenance_work_mem`
  可按机器调整。
- 影子表加载阶段可 `SET LOCAL synchronous_commit = off`（崩溃时影子可丢弃/重跑，
  主表不变），swap 事务使用正常提交。
- 桶数与每桶行数通过真实库测量调整；重建前后跑 `audit_aggregated.py` 验证不变量。
- 限制：磁盘需要容纳影子表 + 索引（当前主聚合表约 2.7GB、索引另计；扩容前需预检
  空间）；重建期间 DB IO/CPU 会升高，可安排在低峰。

## 4. 对系统其他功能的影响清单

| 功能/模块 | 依赖 | 影响与处理 |
|---|---|---|
| 首页/分类/搜索/详情/播放 | 读 `aggregated_videos/sources/categories/hidden/recommended` | 构建期间继续读旧表；swap 短事务切换；期间无“空库”窗口；swap 后缓存需失效 |
| 分类设置/分类映射 | `video_categories`、`system_categories`、`site_category_links`、`site_remote_categories` | 分类队列重建期间暂停/排队；分类 CRUD 的删除/移动需要禁止或等待；`refresh_remote_source_counts` 换表后重算；影子 categories 与主表一起切换 |
| 隐藏禁用站点/分类 | `hidden_videos` + 内存缓存 | 影子表重建并一起切换；暂停后台 hidden 刷新；换表后失效缓存；列表内联过滤作为兜底 |
| 首页推荐 | `recommended_videos.aggregated_video_id` | 换表后重建/影子切换，不能保留旧 id；推荐卡片按新 id 展示 |
| 收藏/播放进度/下载 | `favorites/play_progress/download_tasks.video_id` FK | 去掉旧 FK，`video_id` 置空，title/year 数据保留；下载响应与前端收藏/进度类型不依赖 `video_id`（收藏/进度接口可能序列化整个 ORM 行，但消费端不用该列）；播放/进度键不依赖它；下载历史不受影响（用户已接受可丢失） |
| 探索/关系图 | `/api/discovery/related/{id}`、`meta/{id}`、前端缓存 id | 换表后旧 id 失效；详情元信息已走稳定键；需要前端缓存失效/刷新，过期 id 优雅降级 |
| TMDB 补全/扫描 | `video_id` 参数与 scan `after_id` cursor；`work_key` 元数据 | `work_key` 稳定；扫描必须暂停并重置/按新表重新开始；按需补全不依赖 id 稳定；miss/ext id 字段允许陈旧 |
| 聚合 worker / dirty | `aggregated_dirty_titles`、`_aggregated_advisory_guard` | 重建全程暂停消费（跨重启也要暂停）；爬虫/补全等继续登记；swap 后排空；否则重建期间净变更会丢 |
| 爬虫/补全/清理/过滤清理/删站 | 写 `video_cache`、登记 dirty；写站点/远程分类 | 正常允许；并发改动靠 dirty + swap 后 worker 补齐；删站/远端分类清理需要在收尾清理影子孤儿引用 |
| 站点健康/维护调度/运维页 | 写 `site_probe_logs`、`crawler_stats` 等，不写聚合 | 不受数据结构影响；DB 负载会上升；rebuild 可作为维护任务/脚本提供状态与取消 |
| 分类远端刷新 API/爬虫快照 | `site_remote_categories` 增删改 | 重建期间需要等待/收尾清理 shadow `remote_category_id`；分类队列和影子 `video_categories_next` 不能引用已删分类 |
| `audit_aggregated.py` / 维护脚本 | 依赖聚合表不变量 | swap 后必须再跑并全 0；`rebuild_aggregated.py`、`normalize_years.py` 走新入口；旧脚本兼容 CLI 输出 |
| 序列/索引/启动迁移 | `_ensure_pg_trgm_indexes` 等启动 `CREATE INDEX IF NOT EXISTS` | 影子索引必须用正式名字克隆/改名，否则重启会建重复索引；序列先解绑归属再 drop 旧表 |
| 数据库存储/WAL | 影子表 + 索引 | 构建期间接近双份聚合表占用；需要预估磁盘；完成后 drop 旧表回收 |
| 外部/旧对象 | `mv_aggregated_videos`、`aggregated_videos_dup_backup` | 无依赖且当前不读；不动；不把它们混入影子切换 |

## 5. 需要实现/改造的代码点

1. 新增 rebuild 状态与影子表构建/换表服务（替代 `_rebuild_aggregated_tables_pg` 的
   无 `commit` 路径/`refresh_aggregated_view` 全量分支），保留对外入口语义。
2. 完整索引/约束克隆与校验清单；换表事务、序列归属、入向外键处理。
3. 持久化 rebuild 状态 + 聚合 worker 的“重建中不消费”判定（含启动恢复）。
4. 分类队列 worker、分类 CRUD、hidden 后台刷新、TMDB 扫描的暂停/等待判定。
5. 影子表收尾清理（site/remote 引用、孤儿视频、`source_count`、远端计数）。
6. 前端 aggregation generation / IndexedDB 缓存失效策略（或等价的服务端版本号机制）。
7. `scripts/rebuild_aggregated.py` / `normalize_years.py` 适配新流程、进度输出；
   `audit_aggregated.py` 纳入重建后验收。
8. 测试与回归：见第 6 节。

## 6. 验收标准与测试计划（实现后）

- 功能回归：
  - 重建期间首页/列表/搜索/详情/播放可用（返回旧表数据），swap 后返回新数据；
  - 收藏/进度/下载记录不因重建异常消失（title/year 行保留，video_id 允许为 NULL）；
  - hidden/categories/recommended 与新聚合表一致；列表不出现禁用站点/分类；
  - 分类挂载队列在重建后正确重算；重建期间提交的挂载任务不丢；
  - 爬虫/清理/过滤清理在重建期间继续写入，swap 后 dirty 被 worker 排空，最终聚合与
    cache 一致（`audit_aggregated.py` 全 0）；
  - 重建期间/之后 TMDB 扫描按约定暂停/重启，不出现按旧 id 的错误续跑；
  - 前端 stale id 的 detail/related 请求有确定降级行为，不误报“视频不存在”。
- 故障测试：桶中途杀进程后重启续跑；swap 前后崩溃恢复；rebuild 期间 SQL 错误回滚
  不影响旧表；并发运行 crawl/cleanup/site delete/category job 的压力场景。
- 数据校验：videos/sources 数量、唯一约束、孤儿、source_count、FK 校验；
  `audit_aggregated.py` 所有指标为 0；启动后重复运行不产生重复索引/序列错误。
- 性能：在真实数据副本上记录各阶段耗时与 WAL/表膨胀；与当前 24 分钟基线比较；
  调桶数与 `maintenance_work_mem` 后给出实测。

## 7. 待定/确认项

1. 重建通过维护任务/运维接口触发还是仍主要用于脚本？是否需要前端进度/取消面板。
2. 旧表是否短暂保留作备份（占用磁盘）还是 swap 后直接清理。
3. 重建期间分类 CRUD、分类挂载、站点删除等写操作的策略：等待重建结束（浏览器提示），
   还是允许排队到重建后执行；避免长期后台耦合。
4. 前端 stale `aggregated_videos.id` 的处理方式（generation bump 清理 IndexedDB，
   还是 Explore 相关接口接受 title/year 兜底）。
5. 具体桶目标行数/默认桶数（以真实库压测后确定）。
