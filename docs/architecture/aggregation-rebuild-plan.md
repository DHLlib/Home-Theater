# 聚合表全量重建：影子表 + 分桶 + 原子换表（方案）

> 状态：已实现（2026-12-16；测试库验证通过，待真实库副本压测/合并）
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
- 一次性 `DELETE` 全部聚合行（当前约 40.9 万视频、162 万来源），且写入过程持续维护 10+ 个索引，
  产生大量 WAL、表和索引膨胀；实际行数以执行前统计为准。
- 重建前的 `sync_video_cache_norm_titles` 会分批读取标题并提交已变更的 `norm_title`，但当前没有
  同事务登记新旧标题到 dirty 队列。若后续重建失败，缓存规范名已变而旧聚合表仍在，可能留下待修复差异。
  应将规范名变更作为有版本的一次性迁移，并在更新缓存时同事务登记旧/新标题；平时全量重建不重复扫描
  全部标题计算规范名。
- 这次全量重建不是日常定时任务：正常爬虫/清理通过 `aggregated_dirty_titles` 按标题增量刷新；
  全量路径主要由聚合表为空时的启动自愈和 `rebuild_aggregated.py` 手动触发。因此，重建改造
  主要改善维护耗时、长事务和失败恢复，不会直接加快稳定状态下的首页/搜索 SQL。
- 当前主聚合数据在同一事务中提交。PostgreSQL MVCC 下，重建未提交时普通读请求仍能读旧数据；
  因此“构建期间旧数据可读”不是影子表相对现实现有的新增能力。影子方案的价值在于缩短写事务、
  降低失败重做范围及控制投影锁；最终 DDL 切换仍需短暂拿到强表锁。
- `rebuild_aggregated.py` 的说明仍写着重建时列表可能短暂变空/不全，与当前视频/来源同事务提交
  的实现不符，应随本方案实现一并修正文案。推荐表在主表提交后另行重建，当前有单独的空表窗口，
  这是需要实际修复的用户可见问题。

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
hidden 由后台刷新重建，收藏/进度行会被级联删除。增量路径也会先按 `norm_title` 删除
`aggregated_videos` 行再插回，因此相同级联不只发生在全量重建时。项目所有者已明确接受：
为优化而重建聚合读模型时，允许清除旧聚合 ID 关联的数据。此项不再是阻止影子换表的条件，
但必须在维护任务说明和验收中明确列出受影响表，不能把数据清理伪装成无损更新。

### 1.3 已确认的产品前提

- 允许全量重建更换 `aggregated_videos.id`（不保留旧 id）。
- 收藏/播放进度等旧数据的清除已获接受；不要求为旧聚合 ID 做映射或回填。是否保留
  `title/year` 行由实现成本决定，不再作为性能约束。下载任务的播放关联可置空，任务记录和下载文件
  不属于聚合影子表清理范围。
- `video_cache` 是本地重建输入，不删除；站点配置、分类挂载和任务历史也不属于本方案的清理目标。
- 序列保持单调递增，不重置到旧 ID 范围；这样可避免 ID 复用造成客户端缓存误命中。

## 2. 设计目标

1. 从 24 分钟单事务改为**可分桶、可续跑、可观测、可取消**的重建流程。
2. 发布前继续由旧聚合表服务读取；新数据构建完成后原子切换，避免跨表混代。此目标是保持一致性，
   不把“读路径首次可用”当作相对当前 MVCC 事务实现的收益。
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
- 边界按来源行数分布估算并允许单个大标题造成不均衡；不要只按不同标题的数量均分。
- 桶过滤条件必须进入该桶涉及的全部 CTE，包括 `year_freq`、`best_year` 和 `source_rows`；否则每桶
  可能重扫全量 `video_cache`，抵消分桶收益。每阶段需用真实数据副本检查 `EXPLAIN (ANALYZE, BUFFERS)`。
- 来源回连应使用与唯一键一致、可用索引的年份表达式，并实测查询计划。当前来源 SQL 的
  `IS NOT DISTINCT FROM` 与唯一索引表达式 `(COALESCE(year, -1))` 口径不同，不应默认能走预期索引。

### 3.2 影子表与阶段

影子表（固定名字，重建前清空/重建，同一时间只允许一个 rebuild）：

- `aggregated_videos_next`
- `aggregated_sources_next`
- `video_categories_next`

不创建 `hidden_videos_next`：换表时清空旧 hidden 行并重绑外键，随后失效隐藏缓存、调度现有后台刷新。
隐藏投影过期期间沿用 `video_query` 的内联过滤兜底。`recommended_videos` 仅十几条，保留正式表，
在发布事务内根据影子主表重建，避免旧 ID 卡片和当前“先提交 DELETE、后提交 INSERT”的空表窗口。

阶段顺序（每步完成后提交并更新 rebuild 状态）：

1. **preflight**：检查磁盘/连接/锁；计算桶边界；创建影子表结构（加载阶段不建二级索引）；
   建立统一维护任务及每桶进度状态。按 `pg_total_relation_size` 预估旧表 + 影子表 + 索引的峰值空间。
2. **videos**：按桶 `INSERT INTO aggregated_videos_next ...`，每批/每桶一个事务。
   桶内仍用现有聚合 SQL（`COLLATE "C"` 分组、title 投票、year 回填、source_count 统计）。
3. **建 videos 需要的索引**：供 sources 阶段 join 的键索引先建；其余索引最后统一建。
   唯一索引定义须与 `COLLATE "C"` 分组语义一致。当前 `main.py` 和测试 fixture 的
   `uix_aggregated_videos_norm_year` DDL 没有显式 `COLLATE "C"`，需核实实际数据库定义并统一；
   单靠同名 `CREATE INDEX IF NOT EXISTS` 不会校验或修正已有索引定义。
4. **sources**：按桶 `INSERT INTO aggregated_sources_next ...`，经
   `(norm_title, year)` join 影子视频；桶提交并记进度。
5. **派生表**：用影子 sources + 当前分类挂载关系构建 `video_categories_next`；期间只在该阶段
   持有分类投影锁并协调分类 CRUD/挂载，避免整个 24 分钟都暂停分类写入。清理影子表中已不存在的
   `site_id` / `remote_category_id` 引用。hidden 在发布时失效并由既有后台任务刷新；推荐表在发布
   事务内小批量重建。
6. **收尾校验**：校验影子视频数与来源数、孤儿视频数（应为 0）、`source_count` 回填；
   按明确维护的索引 DDL 清单创建其余索引/约束，并用 `pg_get_indexdef`、`pg_constraint`
   对比生产定义；不把运行时目录的盲目克隆当作定义来源。清单包含表达式、collation、trgm、
   partial、INCLUDE、排序方向和 FK 行为。
7. **swap（单事务，见 3.3）**。
8. **post-swap**：`refresh_remote_source_counts`、`invalidate_hidden_caches`、
   `invalidate_category_caches`、bump aggregation generation、通知 worker 排空 dirty；
   成功提交后立即删除旧聚合表，默认不保留 `_old` 备份以控制磁盘峰值时长。

用户可见的触发、进度、取消与恢复优先复用 `maintenance_jobs`；桶边界/阶段/进度/时间/错误
可放任务 `details` 或独立的每桶状态表。避免另建一套与统一维护页重复的任务 API。

### 3.3 换表协议

重建全程由 advisory lock 防止并发 rebuild；聚合 worker 不消费 dirty（见 3.5）。
swap 是一个**短事务**：

1. 获取旧表/影子表的必要锁（重命名/删除需要 ACCESS EXCLUSIVE；日常查询很短，
   必要时重试，不在构建期长时间持锁）。
2. 从 `pg_constraint` 动态枚举所有指向旧 `aggregated_videos` 的入向外键，并与显式允许清理的清单
   比对；禁止只依赖硬编码名称。删除/重建这些外键：
   - `favorites.fk_favorites_video`
   - `play_progress.fk_play_progress_video`
   - `download_tasks.fk_download_tasks_video`
   - 旧 `aggregated_sources` / `video_categories` / `hidden_videos` 的入向 FK；新来源、分类影子表
     的 FK 与正式目标表按最终名称重建并校验。`hidden_videos` 保留正式表但在发布时清空并重绑。
3. 把旧表改名/删除、影子表改为正式名：
   - `aggregated_videos` / `aggregated_sources` / `video_categories`。
   - 先释放旧索引/约束名字，再把新索引/约束改回正式名字（启动时的
     `CREATE INDEX IF NOT EXISTS` 依赖正式名字，不能留临时名字）。
4. 序列归属：`aggregated_videos_id_seq` / `aggregated_sources_id_seq` 先
   `OWNED BY NONE`，新表默认值继续用同一序列；新表接上后再 `OWNED BY 新表.id`，
   避免 `DROP TABLE` 连带删除序列；id 不从旧 id 复用。
5. 清理旧引用：
   - `favorites` / `play_progress` 的旧聚合 ID 关联数据允许清除；`download_tasks.video_id` 置空，
     不删除任务记录或下载文件；具体清理范围作为维护任务说明展示；
   - 重建/切换 `video_categories`，清空 `hidden_videos` 并重绑到新表，原子更新 `recommended_videos`；
   - 清理换表前已消失的 site/remote 引用并做孤儿检查。
6. 重建入向外键（`favorites`、`play_progress`、`download_tasks`），
   以 `NOT VALID` + 后续/同事务校验的方式尽量缩短 swap 阻塞时间；
   同步更新所有缓存失效。
7. 旧表处理：用户接受旧聚合数据清理，默认在 swap 事务中释放旧表名并在成功提交后立即 DROP；
   不保留 `_old` 回滚副本。若未来运维需要回滚副本，必须重新估算磁盘并单独开启该模式。

### 3.4 外部表/派生表处理

| 对象 | 重建期间 | 换表时/换表后 |
|---|---|---|
| `favorites` | 不读写 | 允许删除旧聚合关联的收藏行；明确展示数据清理范围 |
| `play_progress` | 不读写 | 允许删除旧聚合关联的进度行；明确展示数据清理范围 |
| `download_tasks` | 不读写 | `video_id` 置空，不删除任务、文件或历史 |
| `video_categories` | 分类 CRUD/挂载可在主表分桶期间继续 | 分类投影阶段短暂排队；与主表一起换名 |
| `hidden_videos` | 保留旧表至发布 | 发布事务清空旧 ID 行并重绑 FK；失效内存缓存，走现有内联过滤兜底并后台刷新 |
| `recommended_videos` | 保留正式表 | 发布事务内按影子数据重建，确保新列表不读到旧 ID 快照；删除与插入同事务 |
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
- 分类挂载队列可在视频/来源分桶期间继续处理；进入 `video_categories_next` 构建前，先持有投影锁，
  按当前最新的 `site_category_links` / `system_categories` 构建，再与影子主表一并切换。队列任务只在
  该阶段短暂等待，任务行保留，发布后继续处理。所有会改变投影输入的分类 CRUD 也必须遵守同一锁。
- `system_categories` 的删除/移动会级联或修改 `video_categories`；分类挂载的
  attach/detach 会修改 `system_category_links`。这些入口在分类投影构建和 swap 的短阶段需排队，
  不能在分类影子快照形成后继续提交，否则会发布过期投影。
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
  lock_timeout 重试。分桶阶段沿用现有刷新；swap 时用短 `lock_timeout` 等待正在运行的刷新事务，
  清空 hidden 行并重绑 FK。换表后失效内存缓存，沿用内联过滤兜底并调度刷新；无需整场重建都暂停。

#### TMDB

- `video_meta_external`/`video_external_ids` 以 `work_key` 为主，跨重建稳定；无 FK 的
  `video_id` 字段会变旧只是统计/溯源信息。
- **库内扫描游标是 `aggregated_videos.id`**（`enrichment/service.py` 的
  `start_scan/after_id/_scan_loop`）。当前序列不会随 `DELETE` 重置；若新表继续使用单调递增的
  正式序列，旧 cursor 通常会导致重扫新 ID，而不是跳过新行。不要默认从 0 重扫；发布时验证
  cursor 与新 ID 范围，允许按 `work_key` 幂等跳过已匹配项。若未来重用 ID 或更换序列，再暂停扫描
  并迁移游标；长期可改用稳定作品键游标。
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
- 应用启动时若发现 rebuilding 状态，先检查 run lease/heartbeat：有效租约才暂停聚合 worker；
  租约过期且未 swap 时，将任务标为 interrupted、丢弃或续跑影子表并恢复 dirty 消费；若 swap
  与任务状态已在同一事务提交，则继续 post-swap 收尾。不能让离线脚本进程死掉后 worker 永久停摆。

### 3.7 性能策略

- 无主表大范围逐行 DELETE；影子表插入 + 批量建索引，避免 24 分钟主表事务及级联写放大。
- 桶事务大小受控，便于内存管理和失败重试；parallel index build / `maintenance_work_mem`
  可按机器调整。
- 影子表加载阶段可 `SET LOCAL synchronous_commit = off`（崩溃时影子可丢弃/重跑，
  主表不变），swap 事务使用正常提交。
- 桶数与每桶行数通过真实库测量调整；重建前后跑 `audit_aggregated.py` 验证不变量。
- **收益预估（待真实数据副本压测）**：当前约 24 分钟。若旧表删除和逐行索引维护占主要耗时，
  影子堆表加载、一次性建索引预计可缩短约 10%–35%（约 16–22 分钟）；若 SQL 扫描、分组和磁盘
  读取占主要耗时，则可能只快 0%–15%，甚至因重复桶扫描/并发 IO 持平或变慢。此范围是容量规划
  假设，不是承诺值。稳定状态下首页/搜索查询不变，不能预期直接提速；重建时的 IO 竞争可能抬高
  请求 p95，需和重建耗时一起验收。
- 约 162 万来源按每桶约 10 万行约为 16–17 桶；均匀时单桶工作量约对应现有总工作的 1/16，
  这只表示失败重做范围，不等于每桶固定 1.5 分钟。标题倾斜、索引计划和 IO 会改变实际耗时。
- 分类投影锁目标从覆盖完整重建，缩短为影子分类投影构建及发布阶段；需单独测量，初始验收目标
  为分类操作等待不超过 1 分钟。构建期间旧分类数据仍可读，分类写入在短投影阶段排队。
- 限制：构建峰值需要容纳一整份影子聚合数据及索引；旧代在切换前必须保留。swap 事务中将旧表
  改名并释放正式索引名，提交后立即 drop 临时旧表，不保留回滚副本。重建期间 DB IO/CPU 会升高，
  可低优先级限速并安排在低峰。

## 4. 对系统其他功能的影响清单

| 功能/模块 | 依赖 | 影响与处理 |
|---|---|---|
| 首页/分类/搜索/详情/播放 | 读 `aggregated_videos/sources/categories/hidden/recommended` | 分桶期间读旧表；swap 短事务切换；发布后 bump generation 并使前端缓存失效。现有读路径已有 MVCC 旧版本可见性 |
| 分类设置/分类映射 | `video_categories`、`system_categories`、`site_category_links`、`site_remote_categories` | 主表分桶期间继续处理；分类投影构建与发布时短暂排队；`refresh_remote_source_counts` 换表后重算 |
| 隐藏禁用站点/分类 | `hidden_videos` + 内存缓存 | swap 时清空并重绑 FK；失效缓存，后台刷新；刷新前用列表内联过滤兜底 |
| 首页推荐 | `recommended_videos.aggregated_video_id` | 保留正式表；发布事务内按新影子表原子重建，不能暴露旧 ID 卡片 |
| 收藏/播放进度/下载 | `favorites/play_progress/download_tasks.video_id` FK | 用户已接受清除旧聚合 ID 关联的收藏/进度；下载记录和文件保留，`video_id` 置空 |
| 探索/关系图 | `/api/discovery/related/{id}`、`meta/{id}`、前端缓存 id | 换表后旧 id 失效；详情元信息已走稳定键；需要前端缓存失效/刷新，过期 id 优雅降级 |
| TMDB 补全/扫描 | `video_id` 参数与 scan `after_id` cursor；`work_key` 元数据 | `work_key` 稳定；保留单调递增序列时按新 ID 范围验证 cursor，不默认从 0 重扫；按需补全不依赖 id 稳定 |
| 聚合 worker / dirty | `aggregated_dirty_titles`、`_aggregated_advisory_guard` | 重建全程暂停消费（跨重启也要暂停）；爬虫/补全等继续登记；swap 后排空；否则重建期间净变更会丢 |
| 爬虫/补全/清理/过滤清理/删站 | 写 `video_cache`、登记 dirty；写站点/远程分类 | 正常允许；并发改动靠 dirty + swap 后 worker 补齐；删站/远端分类清理需要在收尾清理影子孤儿引用 |
| 站点健康/维护调度/运维页 | 写 `site_probe_logs`、`crawler_stats` 等，不写聚合 | 不受数据结构影响；DB 负载会上升；rebuild 可作为维护任务/脚本提供状态与取消 |
| 分类远端刷新 API/爬虫快照 | `site_remote_categories` 增删改 | 可在主表分桶期间继续；分类投影阶段按最新挂载构建，收尾清理已删除的 site/remote 引用 |
| `audit_aggregated.py` / 维护脚本 | 依赖聚合表不变量 | swap 后必须再跑并全 0；`rebuild_aggregated.py`、`normalize_years.py` 走新入口；旧脚本兼容 CLI 输出 |
| 序列/索引/启动迁移 | `_ensure_pg_trgm_indexes` 等启动 `CREATE INDEX IF NOT EXISTS` | 影子索引必须用正式名字克隆/改名，否则重启会建重复索引；序列先解绑归属再 drop 旧表 |
| 数据库存储/WAL | 影子表 + 索引 | 构建期间接近双份聚合表占用；需要预估磁盘；完成后 drop 旧表回收 |
| 外部/旧对象 | `mv_aggregated_videos`、`aggregated_videos_dup_backup` | 无依赖且当前不读；不动；不把它们混入影子切换 |

## 5. 需要实现/改造的代码点

1. 将重建接入现有 `maintenance_jobs` 任务状态/进度/取消/历史 API；新增每桶持久化状态与 lease recovery。
2. 新增影子表构建/换表服务，替代 `refresh_aggregated_view` 的全量重建分支；保留 CLI 兼容入口。
3. 明确维护索引 DDL 清单并比对 `pg_get_indexdef`；统一 `COLLATE "C"` 的分组键、唯一索引和测试 fixture。
4. 持久化 rebuild 状态 + 聚合 worker 的“重建中不消费”判定（含启动恢复）；dirty 写入仍与缓存变更同事务。
5. 分类投影阶段短锁协调；hidden 延用后台刷新与内联过滤；推荐表改为发布事务内原子更新。
6. 影子表收尾清理（site/remote 引用、孤儿视频、`source_count`、远端计数）。
7. 前端 aggregation generation / IndexedDB 缓存失效策略（或等价的服务端版本号机制）。
8. `scripts/rebuild_aggregated.py` / `normalize_years.py` 适配新流程、进度输出；
   `audit_aggregated.py` 纳入重建后验收。
9. 明确列出此任务清理的收藏/进度数据；不得删除 `video_cache`、站点配置或下载文件。
10. 测试与回归：见第 6 节。

## 6. 验收标准与测试计划（实现后）

- 功能回归：
  - 重建期间首页/列表/搜索/详情/播放可用（返回旧表数据），swap 后返回新数据；
  - 数据清理范围准确：只按任务说明清理被接受的收藏/进度关联数据，不误删 `video_cache`、站点配置、下载任务或文件；
  - hidden/categories/recommended 与新聚合表一致；列表不出现禁用站点/分类；
  - 分类挂载队列在分桶期间可继续处理；投影阶段排队的任务不丢，并在发布后正确重算；
  - 爬虫/清理/过滤清理在重建期间继续写入，swap 后 dirty 被 worker 排空，最终聚合与
    cache 一致（`audit_aggregated.py` 全 0）；
  - 保持序列单调递增时，TMDB 扫描 cursor 不错误跳过新 ID；已补全条目按 `work_key` 幂等跳过；
  - 前端 stale id 的 detail/related 请求有确定降级行为，不误报“视频不存在”。
- 故障测试：桶中途杀进程后重启续跑；swap 前后崩溃恢复；rebuild 期间 SQL 错误回滚
  不影响旧表；并发运行 crawl/cleanup/site delete/category job 的压力场景。
- 数据校验：videos/sources 数量、唯一约束、孤儿、source_count、FK 校验；
  `audit_aggregated.py` 所有指标为 0；启动后重复运行不产生重复索引/序列错误。
- 性能：在真实数据副本上记录各阶段耗时、WAL、IO、磁盘峰值、锁等待、dirty backlog，以及首页/搜索 p95；
  与当前 24 分钟基线比较。目标：全量重建至少快 20% 或明确证明瓶颈不在索引维护；分类写入等待不超过 1 分钟；
  重建期间接口无超时，p95 相对空闲基线退化不超过 15%。阈值是首轮验收目标，需在副本压测后确认。

## 7. 待定/确认项

1. 已定：通过现有维护任务页触发并显示进度/取消；CLI 入口保留。
2. 已定：成功 swap 后直接删除旧聚合表，不默认留备份；需要临时备份时另行估算磁盘。
3. 已定：站点/采集写入可在分桶期间继续登记 dirty；分类挂载/CRUD 只在分类投影与 swap 阶段短暂排队。
4. 已定：swap 后 bump generation 并清理前端聚合缓存；旧 ID 接口需优雅降级。
5. 待定：具体桶目标行数/默认桶数及实际收益，以真实库副本压测决定。

## 8. 实现落地备注（2026-12-16）

实现代码：`backend/app/services/catalog/aggregation_rebuild.py`、`backend/app/main.py`、
`backend/app/services/catalog/aggregator.py`、`backend/app/services/catalog/aggregation_queue.py`、
`backend/app/api/maintenance.py`、`backend/app/api/system_categories.py`、
`backend/app/api/videos/common.py`、`backend/scripts/rebuild_aggregated.py`、
`backend/scripts/normalize_years.py`。

- 默认参数：每桶目标 100,000 条 `video_cache` 行，最多 64 桶；重建状态/心跳存
  `app_config`，聚合 advisory lock 仍是跨进程主互斥；换表后 `aggregation_generation`
  自增，供其他进程的隐藏投影缓存感知。
- **与 3.3 的差异**：旧聚合表在 swap 事务内直接 `DROP`（PostgreSQL 元数据操作，不扫行），
  以在同一事务中原子释放正式索引/约束名；没有采用“提交后再延迟 drop”。影子表在换表前已建好
  全部索引/约束，旧表只有数据与旧索引，drop 是事务内短操作。若真实库上实测该 drop 明显拉长
  swap 锁，再改成“旧表改名 + 索引改名，提交后异步 drop”的折中路径。
- **与 3.6 的差异**：桶边界/阶段进度会持久化，单桶提交可限制失败面；但用户取消、换表前失败或
  进程退出后，当前实现选择清理影子表与状态并恢复聚合 worker，不保留半成品做跨进程断点续跑
  （避免 worker 长期停摆；租约恢复走“丢弃”分支）。如需要跨进程 resume，可在此状态结构上
  增加 paused 状态与全量重放保护后再开启。
- **hidden_videos**：发布时清空并重绑 FK，不建影子表；聚合重建成功后在进程内失效缓存，
  同时 `aggregation_generation` 变化会让其他进程（例如 CLI 触发的重建）在下次隐藏过滤时
  自动失效并走内联过滤，因此 CLI 与后台维护任务都不会读到“旧 fresh 标记 + 空表”。
- **TMDB**：使用与旧表相同的 `aggregated_videos_id_seq`，序列保持单调；旧扫描 cursor 重新
  扫描新 id 时按 `work_key` 幂等跳过，未暂停扫描。
- **前端**：`/api/discovery/related/{old_id}` 返回 404 时 Explore 会清掉旧选择并提示重新搜索，
  关联请求改为 silent，避免聚合重建时旧页面弹误导性“视频不存在” toast；详情元信息已走
  `title + year` 稳定键。
- **唯一索引**：启动迁移把 `uix_aggregated_videos_norm_year` 换成
  `COLLATE "C"` 定义，与分组 SQL/测试 fixture/main.py 建索引语句一致；影子 sources 回连改
  为 `COALESCE(year, -1)` + `COLLATE "C"`，避免 `IS NOT DISTINCT FROM` 回连退化。
- **真实数据副本压测（2026-12-16）**：用独立库 `home_theater_rebuild_bench` 恢复
  `video_cache` 1,618,610 行、33 站及分类配置；旧聚合表为空时首次重建 **326.4s**；
  随后在旧聚合表已填满的情况下再跑一次 **272.5s**（含旧表 drop 与完整 swap）。
  本次 17 桶（每桶目标 10 万行）：视频分桶约 46–57s，视频索引约 75–82s，
  来源分桶约 67–102s，来源索引/校验约 55–65s，分类投影 + 换表约 19s，
  其中 swap 约 1.6s。结果
  videos=409,327、sources=1,618,610、categories=332,550、recommended=15；
  `audit_aggregated.py` 所有一致性指标为 0。原 24 分钟基线在旧实现上测得，新实现
  在此副本环境已大幅低于该基线；共读/API p95、WAL/磁盘峰值尚未单独采样。
  同快照对照：生产旧表为 videos=409,116 / sources=1,618,292，而 `video_cache` 有
  1,618,610 行（`aggregated_dirty_titles` 当时为 0）；副本重建得到 409,327 /
  1,618,610，说明旧聚合表确实少了 318 条来源，清表重建可以从本地 cache 修复。
  当前验证还包括测试库的新重建回归（8 个）、聚合/维护/分类/隐藏/探索既有测试和
  前端 typecheck/vitest/build。
- **旧库 318 条来源缺失的根因（2026-12-16 追查）**：2026-12-13 的两个长重建窗口
  （19:56–20:16、22:01–22:45）期间，`app.log` 中有 94 次“另一个进程正在重建聚合表，
  跳过本次刷新”；持久 dirty 队列在 12-15 才引入，当时被跳过的变更没有落盘，重建结束后
  不会重放，因此部分后来未被再次更新的标题永久缺失。318 条来源、211 个视频组的差值
  与该机制一致；旧聚合表已换掉且未备份，无法逐行还原名单。换表重建修复了存量。
  同时补修了当前仍会把缓存变更漏出聚合队列的写入路径：详情接口缓存 insert/update、
  详情后台刷新新增行、清空视频缓存接口，都改为同步写 `norm_title` 并登记 dirty。
