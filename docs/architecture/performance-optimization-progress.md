# 性能优化剩余项进度计划

> 更新：2026-12-17
> 范围：不改 PostgreSQL 配置、不迁移数据盘，先完成软件侧优化。
> 分支：`perf/drop-unused-indexes`（P3b）；其余优化已合入 master

## 执行规则

- 每个剩余项独立实现、独立验证、独立提交，提交后更新本清单状态。
- 不把多个独立优化混进同一个提交，避免回滚和归因困难。
- 破坏性或需要数据库结构变更的项目先标为待确认，不阻塞纯软件项。
- 推送、合并另行确认；不自动推送。

## 已完成

- [x] 第一批软件优化：来源计数站点过滤、爬虫统计合并降频、推荐表节流、hidden/关系统计降频、generation 短缓存、重建显式 ANALYZE（`16b2c96`）。
- [x] 增量聚合 SQL 集合化（`f7e4485`）。
- [x] hidden 投影增量维护、自动启停站点事件失效、全量 SQL 站点条件单次聚合（`9f221d1`）。
- [x] 首页分区 10 秒响应缓存、探索页相关作品 60 秒 LRU 缓存及失效事件（`949a49e`）。

## 剩余项

- [x] **P1 列表查询合并 probe**：去掉正常成功路径上先 `LIMIT 1` 探测再执行分页的重复查询，保留空表/越界页的既有 fallback 语义（`4a12908`）。
- [x] **P2 maintenance_jobs 历史裁剪**：保留终态任务最近 7 天且最多 1,000 条，启动时与每日维护循环执行，同步清理 `maintenance_tasks`，保留活动任务（`1ee4b38`）。
- [x] **P3 新增默认排序复合索引**：新增 `ix_aggregated_videos_updated_id`
  （`latest_updated_at DESC, id DESC`），并同步模型、启动 DDL 和影子重建索引清单。
  真实副本首屏列表查询由单列索引 + Incremental Sort 变为复合索引直扫
  （冷态首次约 188ms → 0.68ms；热态差异很小）。按用户确认只新增索引，不删除现有索引。
- [ ] **P3b 冗余索引删除（代码完成，待合并部署）**：移除
  `ix_aggregated_videos_updated`、`ix_aggregated_videos_year`、
  `ix_video_categories_updated`、`ix_aggregated_sources_site_type_id`、
  `ix_aggregated_sources_site_type_video`、`ix_aggregated_sources_site_video`
  的模型/启动/影子重建定义，并新增启动迁移逐项 `DROP INDEX IF EXISTS`；
  生产库已通过 `DROP INDEX CONCURRENTLY` 删除这 6 个索引，服务接口验证正常；
  代码仍需提交/合并部署，确保旧代码重启或旧影子重建不会把它们重新创建。
- [x] **P4 并发锁粒度调整**：聚合 worker/刷新允许在全量刮削、videolist 补全、缓存清理、采集过滤清理期间继续消费；`delete_site_*` 及未列入白名单的操作继续阻塞（`971ffa8`）。
- [x] **P5 关系统计刷新单飞**：per-provider 异步锁避免启动预热和并发首次请求重复全表扫描；当前已降频至 6 小时，持久化/物化表评估后暂不实施（`0e54e42`）。

## P3 索引观察记录

2026-12-17 对生产库 `pg_stat_user_indexes` 做了只读快照（服务当时仍在运行旧代码）：

- `aggregated_sources` 零扫描候选：`type_name`（12 MB）、`type_id`（12 MB）、
  `site_video`（37 MB）、`site_type_id`（66 MB）、`site_type_video`（72 MB）；
  `site_id` 只有 2 次扫描但读取 170 万行，`remote_category` 590 次、`uix_aggregated_source`
  13.6 万次、`ix_agg_sources_video_cover` 126 万次；
- `aggregated_videos` 零扫描候选：`year_desc`（11 MB）、`title_lower_pattern`
  （26 MB）、`work_key_expr`（28 MB）、`year`（2.9 MB）、`doubled_trgm`（77 MB）；
- `video_categories` 的 `updated` 索引零扫描；`video_cache` 的 `actors_trgm` /
  `director_trgm` 只读少但仍被探索页使用，不能仅按扫描次数删除。

本轮分支尚未合并部署，新加入的来源计数站点过滤、hidden 增量、列表 probe 合并等
会改变部分索引使用情况；以上只能作为候选清单，不能直接作为删除依据。确认允许
数据库结构变更后，需要在部署后再观察一轮再执行 DROP/CREATE INDEX。

## 明确不做

- PostgreSQL 内存/IO 参数调整和数据库重启（用户已确认不改数据库配置）。
- D 盘到 C 盘 SSD 的数据迁移。
- 整体后端重写为 Rust。
- 没有观测依据的索引删除或强制改写历史。
