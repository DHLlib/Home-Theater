# 聚合一致性与中断恢复

> 状态：已实现（2026-12-01）
> 适用代码：`backend/app/services/catalog/aggregator.py`、`backend/app/api/videos_cleanup.py`、`backend/app/main.py`

## 1. 问题背景

聚合表由两张表组成：

```text
video_cache（事实/缓存）
  → aggregated_videos（视频维度，按 norm_title + year 唯一）
  → aggregated_sources（来源维度，按 video + site + original_id 唯一）
```

列表、搜索和详情只返回至少有一个可用来源的视频。如果视频行已提交、来源行还没写入，就会出现：

- **孤儿视频**：有 `aggregated_videos`，没有任何 `aggregated_sources`；搜索直接看不到。
- **来源不全**：`source_count` 是 27，实际只有部分来源；播放缺源。
- **陈旧来源**：`aggregated_sources` 指向已经删除的 `video_cache`；视频可能还显示，但来源失效。

2026-11-29/30 的全量重建被进程重启打断，`aggregated_videos` 先提交、`aggregated_sources` 未写完，留下了约 39.6 万条孤儿视频；《伟大的长征》就是其中之一。

## 2. 不变量

必须同时满足：

1. 全量重建：清空、视频写入、来源写入在**同一个事务**；
2. 增量聚合：删除旧组、视频写入、来源写入在**同一个事务**；
3. 失败/进程退出时整体回滚，不留下半成品；
4. 清理删除 `video_cache` 与写恢复标记在**同一个事务**；
5. 启动后能修复历史孤儿，并能重放未完成的清理刷新；
6. 陈旧来源只做低频审计，默认不自动删除。

## 3. 事务边界

### 3.1 全量重建

```text
BEGIN
  DELETE aggregated_sources
  DELETE aggregated_videos
  INSERT aggregated_videos
  INSERT aggregated_sources
COMMIT
```

- `_clear_aggregated_tables()` 不提交。
- `_rebuild_aggregated_tables_pg()` 只在来源写完后提交一次。
- 提交前读请求仍通过 MVCC 看到旧聚合数据，不会出现“清空后全站空白”。
- 任一步失败：`ROLLBACK`，旧数据保留。

### 3.2 增量聚合

```text
BEGIN
  DELETE 受影响的 aggregated_videos（级联来源）
  INSERT/upsert 新视频
  INSERT 新来源
  更新远程分类计数
COMMIT
```

- 视频批次和来源批次不再中途 `commit`。
- 失败调用 `rollback`，受影响标题恢复旧数据。
- 正常写入不按「受影响标题超过阈值就降级」处理：所有受影响的 `norm_title` 先查进
  `aggregated_dirty_titles`，由唯一聚合 worker 按 `AGGREGATION_DIRTY_BATCH_SIZE`
  分批调用增量更新；全量重建只保留给空表自愈/脚本/显式调用，本身也是原子的。

## 4. 清理恢复标记

### 4.1 写入

清理任务确认删除一批 `video_cache` 时，在**同一个数据库事务**内登记聚合待办：

```text
DELETE video_cache（确认失效的 id）
INSERT INTO aggregated_dirty_titles (norm_title, updated_at)
  ON CONFLICT (norm_title) DO UPDATE updated_at
COMMIT（由清理批次统一提交）
```

如果进程在提交前退出，缓存删除和待办一起回滚；提交后退出，待办保留可重放。
`cleanup_recovery_titles` 只作为升级前遗留标记，启动时搬入待办表后删除。

### 4.2 启动恢复

启动后台任务按顺序执行（聚合 worker 在后台持续消费待办）：

```text
聚合表为空？
  是 → 全量重建
  否 → 旧 cleanup_recovery_titles 迁入 aggregated_dirty_titles 并删除旧标记
       → 聚合 worker 按批消费（刷新被阻塞/失败时待办保留，稍后重试）
```

### 4.3 清理正常结束

清理本身不再在结束时刷新聚合；受影响标题由聚合 worker 异步消费，删行与登记待办同事务。

## 5. 孤儿来源修复

启动时检查：

```sql
SELECT count(*) FROM aggregated_videos av
WHERE NOT EXISTS (
  SELECT 1 FROM aggregated_sources s
  WHERE s.aggregated_video_id = av.id
);
```

有孤儿时：

1. 获取事务级 advisory lock（与增量/全量聚合同一把锁）；
2. `LOCK TABLE aggregated_videos, aggregated_sources IN SHARE MODE`；
3. 按 `video_cache` 重新插入缺失来源（`ON CONFLICT DO NOTHING`）；
4. 修正 `source_count`；
5. 提交并记录修复数量。

正常启动时孤儿为 0，检查本身不写入。

## 6. 陈旧来源审计

定义：`aggregated_sources` 的 `(site_id, original_id)` 在 `video_cache` 中不存在。

```sql
SELECT count(*)
FROM aggregated_sources s
WHERE NOT EXISTS (
  SELECT 1 FROM video_cache vc
  WHERE vc.site_id = s.site_id
    AND vc.original_id = s.original_id
);
```

策略：

- 启动时最多每 24 小时检查一次，时间戳存 `app_config.aggregation_stale_audit_at`；
- **只读报告，不自动删除**；
- 同时纳入 `backend/scripts/audit_aggregated.py`，非零时退出码为 1；
- 清理中断的精确恢复由恢复标记负责，全表审计只作为未知原因的兜底。

不在启动时每次都全表审计，避免 1.6M 来源表的重复扫描和缓存暂缺时的误删。

## 7. 启动顺序

```text
init_db（自动创建 cleanup_recovery_titles）
  → 空表全量重建
  → 重放 cleanup_recovery_titles
  → 修复孤儿来源
  → 24h 陈旧来源审计
```

全部在后台任务中执行，不阻塞 API 就绪。聚合 advisory lock 保证同一时间只有一个重建/修复。

## 8. 运维手册

| 现象 | 检查 |
|---|---|
| 视频搜索不到，但缓存里有 | 查孤儿：`aggregated_videos` 无来源 |
| 视频还在，播放缺源 | 查 `source_count` 与真实来源数 |
| 清理后重启，来源仍指向旧数据 | 查 `cleanup_recovery_titles` 和启动日志 |
| 审计报告陈旧来源 > 0 | 先确认缓存是否完整，再决定是否手工清理；不要直接全表删 |

命令：

```powershell
backend\.venv\Scripts\python.exe backend\scripts\audit_aggregated.py
```

## 9. 回归测试

`backend/test/test_aggregation_integrity.py` 覆盖：

- 全量重建来源写入失败时旧数据整体保留；
- 增量聚合成功时视频与来源一起可见；
- 增量来源写入失败时旧组回滚；
- 启动孤儿修复补来源并修正 `source_count`；
- 清理删除缓存时写入恢复标记；
- 陈旧来源审计只报告、不删除。

## 10. 已知边界

- 全量重建现在是长事务（百万级来源约十几分钟到二十分钟）；读请求不阻塞，但会占用数据库连接/WAL，建议低峰执行。
- 陈旧来源审计只报告，不自动删除。
- 清理恢复标记只覆盖 `cache.cleanup`；其它路径造成的陈旧来源由审计发现。
- 多进程部署仍依赖 PostgreSQL advisory lock；当前单机部署假设不变。
