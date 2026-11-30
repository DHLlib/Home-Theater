# REFACTOR-DATA-001 数据模型与读模型重构方案

## 文档信息

| 字段 | 值 |
|---|---|
| 编号 | REFACTOR-DATA-001 |
| 状态 | 方案，关键决策已确认，待实施 |
| 目标 | 高性能、可演进、可核对的数据层 |
| 范围 | PostgreSQL schema、数据流、后台任务、读模型、迁移 |
| 非目标 | 分库分表、替换 PostgreSQL、拆微服务、引入独立 OLAP 引擎 |

### 方案前提

- 单用户部署，当前数据规模约 4.5 GB：
  - `video_cache` 146 万行
  - `aggregated_sources` 146 万行
  - `aggregated_videos` 40.3 万行
  - `site_remote_categories` 791 行
  - `site_category_links` 178 行
  - 系统分类 12 个 live 行
- 线上现有 API 与前端不改调用方式；分类名仍可作为 API 参数和展示字段，但内部主键全部改为 ID。
- 允许在线迁移、双写、影子对比；不接受“停机重建后一把切换”。

---

## 1. 目标与验收指标

### 1.1 性能目标

以当前实测为基线：

| 操作 | 当前 | 目标 | 提升 |
|---|---:|---:|---:|
| 分类挂载，11.5k 视频 | 24s | **2–4s** | 6–10x |
| 分类挂载，37k 视频 | 54s | **5–8s** | 7–11x |
| 分类重命名，17.4k 视频 | 18.2s | **< 50ms** | > 360x |
| 分类删除 | 数秒到十几秒 | **< 1s** | 20–60x |
| `/remotes` | 2–7s | **p95 < 150ms** | 20–50x |
| 分类筛选 Top 20 | 0.6ms | **p95 < 5ms** | 保持 |
| 分类计数 | 7ms | **p95 < 10ms** | 保持/提升 |
| 来源表索引体积 | 1,027 MB | **下降 30–50%** | 结构性 |
| 分类写 WAL/索引写放大 | 基线 | **下降 80–90%** | 结构性 |

### 1.2 方案可行性预演（已在当前库验证）

- 当前分类重命名 17,440 行：**18.2s**
- 临时窄投影表更新 17,440 行：**0.301s**
- 当前分类筛选 Top 20：**0.6ms**
- 当前 `/remotes`：**2–7s**
- 当前分类挂载 11,499 行：**24s**

这说明收益不是理论估算：把分类归属从 `aggregated_videos` 的宽表索引更新，移到单表窄投影，单个 UPDATE 组件即可获得约 **60x** 的改善；加上投票查询、锁和 WAL 的收益，挂载目标 2–4s 是保守值。

### 1.3 一致性目标

- 分类投影与旧字段全量对比差异为 0。
- 分类筛选、计数、首页分类分区、分类栏使用同一份投影。
- `audit_aggregated.py` 全指标为 0。
- 迁移前后逐分类比对：
  - 视频集合
  - 分类计数
  - 未分类计数
  - 挂载关系
- 允许投影在数秒内最终一致，不允许长期漂移；提供全量重建命令。

### 1.4 已确认决策

评审确认的三个前提：

1. **无法确认远程分类 ID 是否全部为数字**  
   结论：**不再假设 remote_id 可转整数**。使用 `site_remote_categories.id` 作为唯一关联键；`remote_id` 只保留为文本展示/匹配字段。数字来源通过一次性匹配写入 `remote_category_id`，非数字远程分类允许存在，但不参与来源投票。

2. **小类名称全局唯一**  
   增加部分唯一索引：

   ```sql
   CREATE UNIQUE INDEX CONCURRENTLY uix_system_category_small_name
       ON system_categories (name)
       WHERE parent_id IS NOT NULL;
   ```

   迁移前先跑重复检查；有重复先人工合并或改名。这样分类名可以作为 API 的稳定外部输入，内部仍使用 ID。

3. **历史记录可以清空**  
   不迁移旧的收藏、播放进度和播放遥测：
   - `favorites`：清空
   - `play_progress`：清空
   - `playback_events`：清空
   - `download_tasks`：清空终态历史；仍在运行/暂停中的任务保留并单独迁移
   - `recommended_videos`：如无人工维护数据，清空或按新模型重建

   迁移前备份；清空属于用户已授权的破坏性操作，执行时单独记录时间和影响行数。

4. **站点身份与 URL 解耦**  
   - `sites.base_url` 是可变地址，不是身份。
   - 增加不可变 `sites.uid`；UUIDv5 只使用 `site.uid + remote_id`。
   - 站点换域名、http→https、CDN 变更只改 `base_url`，不改变任何远程分类 ID、link、source 或视频分类。
   - 不同资源站/分类体系不复用同一个 site，而是新建 site。

---

## 2. 当前模型的问题

### 2.1 身份不统一

- `aggregated_videos.system_category` 存分类名称，不存 ID。
- `site_remote_categories` 有 `id`，但 `site_category_links` 存 `(site_id, remote_id, remote_name)` 字符串。
- `aggregated_sources.type_id` 是 integer，`site_category_links.remote_id` 是 varchar。
- `Favorite`、`PlayProgress`、`DownloadTask` 使用 title/year/source，不引用稳定的 `video_id`。

后果：

- 分类改名/删除重写大表。
- 同名小类在视频上无法区分。
- join 被迫 cast，索引失效。
- 视频在收藏、进度、下载、聚合表之间身份不一致。

### 2.2 派生数据与事实数据混在一起

- `video_cache` 同时是抓取 staging、详情回源、聚合输入、清理对象。
- `aggregated_videos` / `aggregated_sources` 同时是读模型和后台写目标。
- `system_category`、`source_count`、`latest_updated_at` 都是派生字段。
- 更新入口分散在爬虫、聚合器、分类 API、维护任务。

后果：

- 无法回答“谁是唯一真相”。
- 任何派生字段都可能滞后。
- 只能靠 audit/backfill 补偿。
- 每次批量修改都造成宽表写放大。

### 2.3 过度索引与类型债

- `aggregated_sources`：146 万行，索引 1,027 MB，是堆的 3.9 倍。
- `aggregated_videos`：40.3 万行，索引 555 MB，是堆的 2.9 倍。
- `aggregated_sources` 累计插入 2,876 万、更新 2,960 万。
- `aggregated_videos` 累计更新 674 万。
- `latest_updated_at`、`source_updated_at`、`AggregatedSource.updated_at` 是 varchar。
- `models.py` 声明的索引数量与真实库不一致：
  - `AggregatedVideoV3` 声明 3 个索引，真实 11 个。
  - `AggregatedSource` 声明 2 个索引，真实 8 个。
- 无 Alembic，schema 靠 `create_all` + 手写 DDL，新的空库与生产库不是同一个 schema。

### 2.4 读模型未独立

- `/remotes` 每次在 146 万来源上聚合。
- 分类计数、首页分区也在读事实表。
- 报表型查询和事务型查询没有物理边界。

### 2.5 历史包袱

- `aggregated_videos_dup_backup` 遗留 11.7 万行。
- `site_category_mappings`、`category_aliases`、`site_category_overrides` 旧模型仍在。
- `mv_aggregated_videos` / `AggregatedVideo` 旧物化视图模型。
- `Site.categories` JSON 字段。
- `recommended_videos` 重复 title/year/poster，无 FK。
- `maintenance_jobs` 9,085 行历史任务，缺少保留策略。

---

## 3. 目标模型

### 3.1 分层

```text
staging        video_cache
                ↓
facts          sites / system_categories / site_remote_categories /
               aggregated_videos / aggregated_sources
                ↓
projections    video_categories / remote_category_stats / category_stats
                ↓
API reads      lists / counts / settings / home sections
```

原则：

- `staging` 可清理，不作为业务真相。
- `facts` 是规范化事实，只有聚合器和命令 worker 可以写。
- `projections` 是可重建读模型，只有投影 worker 可以写。
- API 进程只读 facts/projections，只写命令表。

### 3.2 核心实体

```text
site(id, name, base_url, enabled, sort, ...)

system_category(id, parent_id FK self, name, sort, enabled)
    unique(parent_id, name)
    unique(name) where parent_id is not null   -- 小类名全局唯一

site_remote_category(
    id,                -- 唯一关联键
    site_id FK,
    remote_id,         -- 文本，兼容非数字；仅展示/匹配
    name,
    parent_remote_id,
    parent_name,
    sort,
    last_seen_at timestamptz
)
    unique(site_id, remote_id)

site_category_link(
    remote_category_id PK FK,
    system_category_id FK,
    created_at,
    updated_at
)

video(
    id,
    norm_title,
    year,
    title,
    poster_url,
    latest_updated_at timestamptz,
    source_count,
    cached_at
)
    unique(norm_title, year)

source(
    id,
    aggregated_video_id FK,
    site_id FK,
    remote_category_id FK NULL,   -- 非数字远程分类无来源时为空
    original_id,
    remarks,
    updated_at timestamptz
)
    unique(aggregated_video_id, site_id, original_id)

video_category(
    video_id PK FK,
    category_id FK NULL,
    latest_updated_at timestamptz,
    updated_at timestamptz
)
```

### 3.3 关键设计决定

#### A. 分类身份

- 所有关联使用 `system_categories.id`。
- `video_category.category_id` 可以为 NULL，表示未分类。
- 分类重命名只改 `system_categories.name`，不触达视频。
- 分类删除使用 `ON DELETE SET NULL`，符合“删除分类后视频变为未分类、不迁移、不重新投票”的现有业务语义。
- 如果当前 API 继续用分类名过滤：
  - 先按名称解析为 ID；
  - 小类名称全局唯一（已确认），所以小类名到 ID 的解析没有歧义；
  - 大类名称只在展示/分组使用，过滤使用小类 ID。

#### B. 远程分类身份

- `site_remote_category.id` 是唯一关联键。
- `site_category_link.remote_category_id` 引用它。
- `source.remote_category_id` 引用它，避免每次按 `(site_id, type_id)` 字符串比较。
- 不再增加/依赖 `remote_id_int`，也不假设 remote_id 全部能转整数：
  - `remote_id` 保留文本，继续用 `unique(site_id, remote_id)` 保证快照唯一。
  - 数字来源通过 `site_remote_categories.remote_id = aggregated_sources.type_id::text` 一次性匹配，写入 `source.remote_category_id`。
  - 非数字 remote_id 的远程分类可以正常存在、展示、挂载；因为 `aggregated_sources.type_id` 只能是整数，它们天然没有来源投票，分类计数为 0。
  - 迁移报告列出非数字 remote_id，便于人工确认是否有历史脏数据。
- 快照刷新只更新 `site_remote_categories`，link 和 source 通过 FK 保持稳定；如果快照删除远程分类，link 级联删除，source 的 `remote_category_id` 置空。

#### C. 视频身份与历史记录

- `aggregated_videos.id` 是唯一视频 ID。
- 按已确认的决策，**不迁移历史用户记录**：
  - `favorites` 清空，新 schema 使用 `video_id` FK。
  - `play_progress` 清空，新 schema 使用 `video_id` FK。
  - `playback_events` 清空。
  - `download_tasks` 只保留非终态任务；终态历史清空。非终态任务如果无法映射 `video_id`，保留原快照并标记，不阻塞迁移。
  - `recommended_videos` 没有人工维护数据则清空/重建。
- 这样不再需要 `norm_title + year` 模糊回填，消除了旧记录匹配失败的边界。
- 迁移前备份；清空操作单独记录影响行数，作为一次已授权的数据清理。

### 3.4 读模型

#### `video_categories`

```sql
CREATE TABLE video_categories (
    video_id integer PRIMARY KEY
        REFERENCES aggregated_videos(id) ON DELETE CASCADE,
    category_id integer NULL
        REFERENCES system_categories(id) ON DELETE SET NULL,
    latest_updated_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX CONCURRENTLY ix_video_categories_list
    ON video_categories (category_id, latest_updated_at DESC, video_id DESC);

CREATE INDEX CONCURRENTLY ix_video_categories_uncat
    ON video_categories (video_id)
    WHERE category_id IS NULL;
```

用途：

- 分类筛选、分类计数、首页分类分区、分类栏。
- 分类列表 join `aggregated_videos` 取标题/海报；每页 20 行，join 成本可忽略。
- 不再让 `aggregated_videos` 承担分类写入。

#### `remote_category_stats`

```sql
CREATE TABLE remote_category_stats (
    remote_category_id integer PRIMARY KEY
        REFERENCES site_remote_categories(id) ON DELETE CASCADE,
    linked_category_id integer NULL
        REFERENCES system_categories(id) ON DELETE SET NULL,
    source_count integer NOT NULL DEFAULT 0,
    sample_titles jsonb NOT NULL DEFAULT '[]'::jsonb,
    last_seen_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
```

用途：

- `/remotes` 只读 791 行维表 + 统计。
- 挂载状态从 link 投影，不再每次扫 146 万来源。
- 样例只在抓取/聚合后更新，不在请求中计算。

#### `category_stats`

```sql
CREATE TABLE category_stats (
    category_id integer PRIMARY KEY
        REFERENCES system_categories(id) ON DELETE CASCADE,
    video_count integer NOT NULL DEFAULT 0,
    remote_count integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);
```

如果 `video_categories` 的索引足够快，也可以先不建此表；`category_stats` 适合首页/设置页频繁打开的场景。

### 3.5 删除/降级历史结构

迁移完成后删除：

- `aggregated_videos.system_category`
- `site_category_links.site_id / remote_id / remote_name`
- `aggregated_sources.site_name / type_name`（如无展示需求）
- `Site.categories`
- `site_category_mappings`
- `category_aliases`
- `site_category_overrides`
- `mv_aggregated_videos` / `AggregatedVideo` 模型
- `aggregated_videos_dup_backup`
- 旧分类索引 `/remotes` 相关临时索引

---

## 4. 数据流与一致性

### 4.1 写入路径

```text
爬虫
  → video_cache（staging）
  → aggregator：upsert aggregated_videos / aggregated_sources
  → 写 outbox 事件（video/source changed）
  → projection worker：更新 video_categories / remote_category_stats

分类设置
  → API 写 category_link_jobs（命令）
  → category worker：更新 site_category_links
  → 写 outbox 事件（link changed）
  → projection worker：更新 video_categories

分类改名/删除
  → API 写 system_categories
  → 写 outbox 事件（category changed）
  → projection worker：改名不更新视频；删除只做窄投影置空
```

### 4.2 投影 worker

- 独立进程，不跑在 FastAPI 事件循环里。
- 使用任务表的 `FOR UPDATE SKIP LOCKED`。
- 每批 2,000–5,000 个视频一个事务，提交后再处理下一批。
- `statement_timeout` 限制单条 SQL。
- 分类挂载任务本身只写 link；投影更新异步，任务状态分阶段：
  - `queued`
  - `linking`
  - `projecting`
  - `done`
  - `failed`
- 大任务允许 `cancel`，在批次边界退出。
- 全部投影支持幂等重跑；失败可按 `video_id` 范围重试。

### 4.3 全量重建

提供一个命令：

```text
python -m app.scripts.rebuild_video_categories --batch-size 5000
```

- 从 facts 重新计算全部 `video_categories`。
- 不碰 `aggregated_videos`。
- 可分批、可中断、可继续。
- 完成后与旧字段/旧统计对比。

### 4.4 一致性策略

- 投影采用最终一致，目标延迟 < 5 秒。
- API 读到的分类允许短暂旧值；但分类设置页的挂载操作必须：
  - 写入 link 成功；
  - 投影任务已入队；
  - UI 乐观更新；
  - 任务完成后刷新。
- 定时核对：
  - 抽样 1,000 个视频，比较投影与实时投票结果；
  - 全量 `audit` 每日/每周运行。
- 所有写 link/删除分类的操作必须写 outbox；禁止只改表不发事件。

---

## 5. 迁移方案

迁移必须在线、可回滚、可核对。

### Phase 0：基线与止血

目标：先让后续优化可测量。

- 安装 `pg_stat_statements`、`auto_explain`。
- 备份数据库，记录基线：
  - 分类挂载 11.5k / 37k
  - 分类重命名
  - `/remotes` p50/p95
  - 分类筛选/计数
  - 索引使用率、表膨胀、autovacuum
- 删除 `aggregated_videos_dup_backup`、空的旧表。
- 检查 `video_cache` 的 autovacuum 与膨胀。
- 所有批处理加 `statement_timeout`。
- 不改变业务语义。

验收：基线报告、备份可恢复、无业务变化。

### Phase 1：远程分类身份

1. **不新增 `remote_id_int`，不做数字假设。**
2. 继续使用 `site_remote_categories.id` 作为唯一关联键，保留 `unique(site_id, remote_id)` 文本唯一约束。
3. 给 `site_category_links` 加 `remote_category_id`，按 `(site_id, remote_id)` 精确文本回填；非数字 remote_id 也能正常挂载。
4. 给 `aggregated_sources` 加 `remote_category_id`：
   - 按 `site_remote_categories.remote_id = aggregated_sources.type_id::text` 匹配；
   - 非数字远程分类自然没有 source，不回填；
   - 输出非数字 remote_id 报告，供人工确认。
5. 用 `NOT VALID` 加 FK，再 `VALIDATE CONSTRAINT`。
6. 投票查询改为：
   - `source.remote_category_id = link.remote_category_id`
   - 不再出现 `source.type_id::text` / `link.remote_id` 的 join。
7. 双写：新写入 link/source 同时维护旧列。
8. 基准：分类重算查询从 2–13 秒级降到亚秒/秒级。

验收：分类重算基准、FK 校验、旧列与新列一致、非数字 ID 报告、186 测试通过。

### Phase 2：分类投影与历史清理

0. **迁移前清理已确认的历史数据**（先备份）：
   - `favorites`：清空
   - `play_progress`：清空
   - `playback_events`：清空
   - `download_tasks`：删除终态历史，非终态单独处理
   - `recommended_videos`：按实际使用决定清空/重建
1. **小类名称全局唯一预检查**：
   - 查询同名小类；
   - 如有重复，先人工合并/改名；
   - 建部分唯一索引 `system_categories(name) WHERE parent_id IS NOT NULL`。
2. **孤儿分类名预检查**：
   - `aggregated_videos.system_category` 中不属于 `system_categories.name` 的旧值；
   - 迁移报告列出；无法归类的一律按未分类处理，不自动创建分类。
3. **时间字段预检查**：
   - `latest_updated_at`、`source_updated_at`、`AggregatedSource.updated_at` 的 varchar 值能否解析为 timestamptz；
   - 不能解析的落到 `1970-01-01` 或 NULL，并记录数量。
4. 建 `video_categories`，按 `system_category` 名称映射回填；小类名唯一，映射无歧义。
5. 双写：分类变更同时写旧 `system_category` 与新投影。
6. 影子读：所有分类筛选、计数、首页分区同时读新旧，逐分类比较。
7. 切换读路径：
   - 视频列表
   - 分类计数
   - 首页分类分区
   - 分类栏
8. 切换写路径：
   - 分类挂载只写 link + 投影任务
   - 分类改名只改维表
   - 分类删除只做 `ON DELETE SET NULL`
9. 新用户表使用 `video_id`：
   - `favorites(video_id FK, ...)`
   - `play_progress(video_id FK, ...)`
   - `download_tasks(video_id FK NULL, ...)`
   - 历史已清空，不再做 title/year 回填。
10. 保留旧 `system_category` 一个版本，作为回滚路径。

验收：全分类 0 差异、挂载 11.5k < 4s、重命名 < 50ms、筛选不退化。

### Phase 3：/remotes 与统计读模型

1. 建 `remote_category_stats`、必要时 `category_stats`。
2. 在快照刷新、聚合、链接变更后更新统计。
3. `/remotes` 切换为读统计表。
4. 保留旧实时查询作为 fallback/核对。
5. 验收：`/remotes` p95 < 150ms；统计与旧查询差异为 0。

### Phase 4：清理

1. 删除旧列、旧索引、旧表、旧模型。
2. `VACUUM (ANALYZE)` / `REINDEX`。
3. 更新 `models.py`、Alembic 基线、文档、测试。
4. 再做一次全量核对。

验收：186 后端测试、109 前端测试、audit 0、性能目标全达标。

---

## 6. 迁移工程细节

### 6.1 在线 DDL

- 新列一律先 `ADD COLUMN ... NULL`。
- 索引使用 `CREATE INDEX CONCURRENTLY`。
- Alembic 中 `CONCURRENTLY` 必须放在 autocommit block，不能包在普通迁移事务里。
- FK 先 `NOT VALID`，后台 `VALIDATE CONSTRAINT`。
- 大表回填按主键/ID 范围分批，每批 5,000–10,000 行，单独事务。
- 避免 `ALTER COLUMN TYPE` 直接改 146 万行；使用新列回填后切换。
- 不持有长事务；每批提交。
- 回填期间旧读路径继续工作，新路径只做影子读。

### 6.2 API 兼容

- 保持 `/api/videos`、`/api/category-settings`、`/api/system-categories` 的响应字段名。
- 分类过滤参数继续支持小类名称；后端解析为 ID：
  - 小类名称全局唯一，解析无歧义；
  - 未找到名称 → 返回空结果或 400（按现有 API 语义）；
  - 大类名称只用于展示/分组，不用于分类过滤。
- 视频响应中的 `system_category` 由 `video_categories JOIN system_categories` 得到。
- 未分类仍用 `category=未分类` 伪分类名，后端转 `category_id IS NULL`。

### 6.3 前端

- 若 API 保持兼容，前端基本不改。
- 分类设置页可增加一个“投影同步中”的轻量状态，但非必须。
- 搜索/首页/移动端分类过滤的请求参数不变。

---

## 7. 影响面

| 层级 | 影响 | 风险 |
|---|---|---|
| 数据库 schema | 新表、新列、FK、索引、旧列删除 | 高 |
| 数据迁移 | 40.3 万视频、146 万来源、791 远程、178 link | 高 |
| 分类 API/service | `category_links.py`、`category_link_queue.py`、`system_categories.py` | 高 |
| 视频读路径 | `videos.py`、首页分区、分类栏、统计 | 高 |
| 聚合器/爬虫 | 写 `remote_category_id`、outbox、投影触发 | 中高 |
| 收藏/进度/下载 | 历史清空；新表用 `video_id`；终态下载清理 | 中 |
| 前端 | API 兼容则低；分类名唯一后无歧义 | 低中 |
| 测试 | 等价性、迁移、性能、并发 | 中 |
| 运维 | Alembic、worker 进程、监控、回滚 | 中高 |

### 高风险点

1. **投影一致性**：分类投影必须在爬虫/聚合器更新来源时也更新，不能只在挂载时更新。
2. **同名小类**：已确认小类名全局唯一；迁移前仍必须检查历史数据，发现重复先合并/改名，再建部分唯一索引。
3. **历史清空**：收藏/进度/遥测/终态下载会被清空。迁移前必须备份，并记录清空行数；非终态下载单独迁移，不能误删运行中任务。
4. **分类筛选回归**：从单表过滤变 join，必须用覆盖索引并做 p95 对比。
5. **索引清理回归**：来源表索引有大量扫描，不能按“看起来重复”直接删；先看 `pg_stat_user_indexes`。
6. **非数字 remote_id**：允许存在，但不参与来源投票；需要迁移报告和 UI 上的 0 内容展示，不能让它导致约束失败。

---

## 8. 代码变更地图

| 文件/模块 | 变更 |
|---|---|
| `backend/app/models.py` | 新表/列/FK；删除旧模型；索引与真实 schema 对齐 |
| `backend/app/db.py` | Alembic 接入；迁移启动检查 |
| `backend/app/services/category_links.py` | 按 remote_category_id 投票；写投影；分块 |
| `backend/app/services/category_link_queue.py` | 任务阶段、分块、outbox、重试 |
| `backend/app/api/category_settings.py` | link 使用 remote_category_id；`/remotes` 读统计 |
| `backend/app/api/system_categories.py` | 改名/删除只改维表/投影 |
| `backend/app/api/videos.py` | 分类筛选/计数/首页分区 join 投影 |
| `backend/app/services/aggregator.py` | 写 remote_category_id；发 outbox；重建投影 |
| `backend/app/services/crawler.py` | 快照 ID 映射；来源 remote_category_id（不再引入 remote_id_int） |
| `backend/app/main.py` | worker 拆分/启动；移除 API 进程中的重任务 |
| `backend/app/api/favorites.py` / `progress.py` / `downloads.py` | 新 `video_id` 引用；历史清空；终态任务清理 |
| `frontend/src/api/*` | 类型如无 API 变化可不改；新增投影状态可选 |
| `backend/test/*` | 等价性、迁移、并发、性能回归 |
| `docs/architecture/*`、`docs/registry/*` | schema/API/验收条件同步 |

---

## 9. 测试与验收

### 9.1 等价性测试

- 对每个分类，比较：
  - 旧 `system_category = name` 的视频集合
  - 新 `video_categories` join 的视频集合
- 对未分类、分类计数、首页分区做同样比较。
- 迁移前后抽样 10% 视频做实时投票核对。

### 9.2 迁移测试

- 空库迁移 → 与生产 schema 对比（表、列、索引、约束）。
- 生产快照迁移 → 双写 → 回滚 → 再迁移。
- 非数字 remote_id、同名分类、缺失分类、孤儿 link 的边界用例。

### 9.3 性能测试

- 分类挂载 11.5k / 37k 视频，记录 p50/p95/max。
- 分类重命名/删除。
- `/remotes` 并发 10、50 请求。
- 首页/分类筛选 Top 20、计数。
- 爬虫/聚合写入期间的 API 延迟。
- 用 `EXPLAIN (ANALYZE, BUFFERS)` 保存关键查询计划。

### 9.4 发布门禁

- 后端 186 + 新增测试全过。
- 前端 109 + typecheck + build。
- `audit_aggregated.py` 全 0。
- 投影/旧字段差异 0。
- 性能目标达标。
- 备份可恢复，回滚演练通过。

---

## 10. 回滚方案

- 迁移期间旧列/旧表保留，不做破坏性删除。
- 读路径使用 feature flag：
  - `category_read_projection`
  - `remote_read_stats`
- 双写至少保留一个发布周期。
- 回滚步骤：
  1. 关闭读投影开关，切回旧字段。
  2. 停止新 worker，保留队列。
  3. 旧字段仍由双写维护，业务不中断。
  4. 修复后重放 outbox/投影任务。
- 只有在完整验收后才删除旧列和旧索引。
- 迁移前做完整 pg_dump；大表变更前额外确认备份可恢复。

---

## 11. 已关闭与剩余决策

### 已关闭

1. **远程分类 ID 是否全为数字？**  
   不假设。使用 `site_remote_categories.id` 作为关联键；非数字 remote_id 允许存在，但不参与来源投票，迁移报告列出。

2. **小类名称是否全局唯一？**  
   已确认全局唯一。建部分唯一索引，迁移前检查重复。

3. **收藏/进度的历史归属？**  
   已确认可清空。清空 favorites、play_progress、playback_events 和 download_tasks 终态历史；非终态下载单独处理。

### 剩余决策

1. **投影更新是 outbox 还是触发器？**  
   建议 outbox：应用层可控、可重试、可观测；触发器会把一致性逻辑藏进数据库，排障困难。

2. **worker 是否独立进程？**  
   本方案建议独立进程。即使 schema 不变，独立 worker 也能显著降低 API 被后台任务拖慢的概率。

3. **非终态下载任务的处理**  
   迁移时若存在运行中/暂停任务，按 `site_id + original_id` 映射到新 `video_id`；映射失败则保留原任务快照并标记，不删除。

---

## 12. 不做什么

- 不分区、不分库：当前 146 万来源、40 万视频，PostgreSQL 单库足够。
- 不拆微服务：问题在数据边界，不在服务边界。
- 不继续加索引：来源表索引已经是堆的 3.9 倍。
- 不靠缓存掩盖：缓存可以优化读，但不能修复写放大和一致性。
- 不用更大超时：超时是症状，不是方案。
- 不换数据库：同样的模型换库只会重复问题。

---

## 附录 A：远程分类 ID 生成策略

### A.1 结论

可以做，而且这是标准做法，叫：

- **确定性自然键哈希**（deterministic natural-key hash）
- **命名空间 UUID**（UUIDv5）
- **稳定代理键 + 自然键唯一约束**

但对当前单库、791 个远程分类、146 万来源的规模，**最推荐仍然是现有的整数代理键**：

```text
site_remote_categories.id  ← 内部关联键，4 bytes
unique(site_id, remote_id)  ← 自然键，保证幂等 upsert
```

原因：

- 整数 join 比 UUID 快、索引小。
- 维度只有 791 行，查一次/缓存成本可以忽略。
- `INSERT ... ON CONFLICT (site_id, remote_id) DO UPDATE ... RETURNING id` 可以直接拿到 ID。
- 不需要为“数字/非数字”做任何假设；`remote_id` 保持文本。

### A.2 如果确实想要确定性 ID

推荐用 **UUIDv5**，不是 Hashids，也不是 64 位截断哈希：

```python
import uuid

NAMESPACE = uuid.UUID("...固定的项目命名空间...")
uid = uuid.uuid5(NAMESPACE, f"{site_stable_key}:{remote_id}")
```

存储：

```sql
site_remote_categories.uid uuid NOT NULL UNIQUE
```

用途：

- 在抓取阶段、数据库行还没插入前就能算出稳定的外部 ID。
- 跨环境/跨库导入时保持同一分类的 ID 一致。
- 作为幂等键：`ON CONFLICT (uid) DO UPDATE`。

注意：

- `site_stable_key` 用 `sites.id` 或 `sites.uid`，**不要直接用可变 URL**。  
  站点换域名、http→https、末尾斜杠都会改变 URL 哈希。
- `remote_id` 用原始值，不要用分类名称；名称会变，ID 才是身份。
- UUID 是 16 bytes，索引比 int 大；如果未来按 UUID join 1.46M 来源，成本高于 int。
- 不要用 64 位截断哈希做唯一主键；当前 791 行没问题，但未来碰撞概率和符号位都是隐患。
- **Hashids 不是哈希**：它是可逆编码/混淆，不保证全局唯一，也不适合做关联键。

### A.3 站点 URL 变更的影响

如果把 `hash(site_url + remote_id)` 当作分类唯一身份，URL 变更会造成**身份事件**：

| 方案 | URL 修改后的影响 |
|---|---|
| URL 哈希作为 `uid`，且 `link/source` 直接引用 `uid` | **高**：该站点所有远程分类 UID 变化；旧 link/source 指向旧 UID；新抓取写入新 UID；若不整体 remap，会出现重复分类、挂载丢失、来源投票断裂 |
| URL 哈希作为 `uid`，但 link/source 仍用整数 `remote_category_id` | **低**：按 `(site_id, remote_id)` upsert 更新 `uid`，整数 id 不变；link/source 不受影响；只有外部系统持有的旧 UID 需要 alias |
| `hash(site_id 或 site_uid + remote_id)` | **无**：URL 变更只改 `sites.base_url`，分类身份不变 |
| 整数代理键 + 自然键 `(site_id, remote_id)` | **无** |

结论：

- **URL 是地址，不是身份。** 站点换域名、http→https、加 CDN 域名，不应该改变分类身份。
- 站点身份应使用不可变的 `sites.uid`（或当前单库内的 `sites.id`）。
- 如果确实需要 URL 参与抓取逻辑，只把 URL 存在 `sites.base_url`，必要时保留 URL 历史；不要进入分类哈希。
- 如果已经用了 URL 哈希，迁移方式：
  1. 给站点增加不可变 `uid`；
  2. 按 `(site_id, remote_id)` 找到原远程分类行；
  3. 原地更新 `uid`，保留整数 `id`；
  4. link/source 的整数 FK 不做变更；
  5. 为外部引用旧 UID 的系统保留 alias 映射。

### A.4 推荐组合

```text
site_remote_categories:
    id bigint PK          ← 内部 join 用
    uid uuid UNIQUE       ← 可选，抓取幂等/跨库稳定键
    site_id
    remote_id text
    unique(site_id, remote_id)
```

`site_category_links` / `aggregated_sources` 仍然存 `remote_category_id`（整数 FK）。  
如果抓取端需要先算 ID，流程是：

```text
抓取到 (site, remote_id)
    → 计算 uid
    → upsert site_remote_categories(uid, site_id, remote_id, name, ...)
    → 取回 id
    → source/link 写 remote_category_id
```

这样同时拥有：

- 抓取层的确定性身份
- 数据库层的整数 join 性能
- 文本 remote_id 的兼容性
- 非数字分类的支持

### A.5 它不能解决什么

- 不能替代分类投影/读模型；分类写放大仍要改。
- 不能修复 `video_categories` 缺失；那还是需要窄表。
- 不能解决 `source.type_id` 是整数导致的“非数字分类没有来源”问题；这是来源接口本身的限制。
- 不能减少 `/remotes` 的实时聚合；那需要统计读模型。

一句话：

> **哈希 ID 是好工具，但不是当前性能瓶颈的答案。当前最该做的是让 link/source 使用已有的整数维表 ID；确定性 UID 可以作为可选的抓取幂等键，而不是替代整数代理键。**


---

## 13. 执行顺序总结

```text
Phase 0  基线、备份、观测、止血
Phase 1  remote_category_id / 整数身份 / FK
Phase 2  video_categories 投影 / 双写 / 影子读
Phase 3  /remotes 与统计读模型
Phase 4  切写路径、清理旧列/旧索引/旧表
```

每个 Phase 都必须有：

- 可回滚点
- 性能基准
- 0 差异核对
- 旧路径可切回

最终目标不是“分类挂载快一点”，而是：

> **事实数据只写一次，读模型只读一次，分类变更不再重写 40 万行宽表，API 请求不再为后台批处理买单。**
