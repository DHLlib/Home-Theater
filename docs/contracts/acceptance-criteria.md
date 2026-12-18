> ⚠️ 历史快照：本分支已全面 PostgreSQL 化，下文 SQLite 相关描述仅为当时记录。
>
# Acceptance Criteria — Home Theater Sprint-001

**项目**: Home Theater
**版本**: 0.1.0
**模式**: Reverse（逆向纳入已有代码）

---

## AC-001 站点管理

**Given** 用户访问「设置」页面
**When** 用户新增/编辑/删除采集站，配置 base_url，启用/禁用或调整排序
**Then** 系统持久化站点配置，列表按 sort 顺序返回，支持连通性探测；新增站点自动拉取一次远程分类快照

---

## AC-002 分类映射（手动挂载）

**Given** 用户已有一个站点和系统小类
**When** 用户在分类设置页按站点勾选远程分类并挂到小类
**Then** 后端保存 `(site_id, remote_id) → 小类` 的唯一关系，定向重算相关视频；只能挂小类；改名保留挂载；删除分类时相关视频直接变为未分类，不迁移、不重新投票

**And** 历史 `category_aliases`、旧 `site_category_mappings`、`site_category_overrides`、`sites.categories` 在升级时一次性清空；之后不再自动匹配、不再全量回填

**And** 挂载与解绑请求都写入后端 `category_link_jobs` 队列并立即返回 202；单个工作协程按顺序执行，用户无需等待上一项完成即可继续提交；前端轮询任务状态

**And** 性能预算：每次挂载与解绑 HTTP 202 响应必须小于 1 秒，验收记录 p50 / p95 / max，不得用平均值掩盖单次超标；后台排队与 worker 执行耗时单独记录

**And** 视频分类只存于 `video_categories` 稀疏投影，由 `aggregated_sources.remote_category_id` 与挂载关系投票生成；未分类 = 无投影行，不再保留 `aggregated_videos.system_category` 或同步触发器

---

## AC-003 首页视频聚合列表

**Given** 后台已刮削多个站点的视频数据到 VideoCache
**When** 用户打开首页或切换分类/时间筛选
**Then** 系统从本地 VideoCache 查询并按 normalize_title + year 聚合去重展示；支持 source/aggregated 双模式切换

---

## AC-004 视频搜索

**Given** 用户输入搜索关键字
**When** 用户发起搜索请求
**Then** 系统基于本地 VideoCache LIKE 查询并按相同规则聚合展示结果

---

## AC-005 视频详情

**Given** 用户在列表中点击某视频
**When** 系统请求详情时
**Then** 优先查 VideoCache（7 天 TTL），未命中则实时回源；返回封面、简介、演员、导演、选集列表；feifan/360zy 后缀统一替换为 ffm3u8

---

## AC-006 播放地址解析

**Given** 资源站返回 play_url_raw 字段
**When** 系统解析播放地址时
**Then** 严格按「集数$地址$后缀」格式解析，不足 3 段抛 ValueError；feifan 分享页解析为真实 m3u8 并替换后缀为 ffm3u8

---

## AC-007 显式选源

**Given** 用户点击播放或下载
**When** 系统准备加载视频时
**Then** 强制弹出 SourcePicker，不允许自动默认选中；用户必须显式点选一个来源并确认后才能继续

---

## AC-008 xgplayer 播放

**Given** 用户进入播放页并显式选择了来源
**When** 用户播放视频时
**Then** xgplayer 加载视频，支持 HLS/m3u8 和 MP4，内置手势控制、自动隐藏控件、进度恢复

> 历史：2026-06-04 从 ckplayer 迁移至 xgplayer v3 + xgplayer-hls.js

---

## AC-009 播放进度记录与恢复

**Given** 用户正在播放视频
**When** 播放过程中每 15 秒，以及页面卸载时
**Then** 系统上报当前进度（unload 时用 sendBeacon 兜底）；下次进入同一视频时按进度恢复播放

---

## AC-010 收藏管理

**Given** 用户浏览视频列表或详情
**When** 用户添加/查看/删除收藏
**Then** 系统按 title + year 去重存储；重复添加返回 409；收藏列表支持删除和跳转详情

---

## AC-011 下载任务管理

**Given** 用户在详情页选择了来源并发起下载
**When** 用户创建/暂停/恢复/删除下载任务
**Then** 系统管理任务状态机（queued → downloading → paused/done/error），下载根目录一次性配置，删除时可选同时删除文件

---

## AC-012 断点续传下载（HTTP Range + m3u8 .ts）

**Given** 用户创建了下载任务
**When** 下载 worker 执行任务时
**Then** 直接文件使用 HTTP Range 断点续传；m3u8 解析 .ts 片段并发下载（最多 5 个），跳过已存在片段；完成后 ffmpeg 合并，缺失时降级为二进制拼接

---

## AC-013 站点健康监控与自动禁用

**Given** 系统已配置多个采集站
**When** 每 10 分钟执行健康探测时
**Then** 连续 3 次失败自动禁用站点，连续 2 次成功自动恢复；通过 SSE 实时推送健康状态变化

---

## AC-014 VideoCache 缓存管理

**Given** 系统频繁写入视频详情缓存
**When** 数据量增长时
**Then** 完整保留所有刮削数据（本机/局域网部署，磁盘空间不是瓶颈）；支持手动清理全部缓存

---

## AC-015 前端 IndexedDB 缓存

**Given** 用户浏览首页、详情、播放页
**When** 前端请求数据时
**Then** 聚合列表缓存 TTL 5 分钟，详情/选数缓存 TTL 10 分钟；启动时自动清理过期条目

---

## AC-016 下载进度实时推送（SSE）

**Given** 用户查看下载任务列表
**When** 下载进度变化或任务状态变化时
**Then** 服务端通过 SSE 实时推送 download_progress / download_status / site_health 事件；前端自动重连（3s）

---

## AC-017 局域网部署与静态托管

**Given** 项目部署在局域网服务器
**When** 用户通过局域网 IP 或 localhost 访问时
**Then** FastAPI 绑定 0.0.0.0，CORS 允许所有来源，vite build 产物由 FastAPI 静态托管，缓存头按文件类型区分（HTML 禁缓存、JS/CSS 60s、静态资源 1d）

---

## AC-018 刮削日志

**Given** 系统正在执行全量或增量刮削
**When** 每处理完一页数据时
**Then** 后端记录一条日志（站点、分类、页码、类型、新增数、更新数、耗时），内存保留最近 50 条；用户在设置页可查看日志列表

**Given** 用户访问「设置」页面
**When** 用户展开「刮削日志」区域
**Then** 展示最近 50 条刮削记录，包含时间、站点、分类、页码、新增数、更新数、耗时

---

## AC-019 刮削看板

**Given** 系统已刮削视频数据到 VideoCache
**When** 用户访问「设置 → 刮削日志」页面
**Then** 在日志列表上方显示刮削看板，包含：总刮削数量、各站点分别数量、已补全详情数量、最近更新时间

---

## AC-020 手动触发刮削

**Given** 用户访问「设置 → 刮削日志」页面
**When** 用户点击「重新全量刮削」按钮并确认
**Then** 后端立即启动全量刮削，遍历所有站点的所有分类

**Given** 用户访问「设置 → 刮削日志」页面
**When** 用户点击某个站点的「增量」按钮
**Then** 后端立即对该站点启动增量更新，从第一页开始遇旧即停

---

## AC-021 移动端响应式布局与导航

**Given** 用户通过手机/平板访问系统
**When** 打开任意页面时
**Then** 页面布局自适应屏幕宽度：
- 首页网格降至 2-3 列（手机），卡片尺寸缩小
- 详情页两栏变单栏堆叠
- 播放器全宽，控制按钮 >= 44px
- 导航栏 < 768px 时折叠为底部 Tab 栏
- 触摸目标最小 44x44px，消除 hover 依赖

---

## AC-022 播放器触摸交互与手势控制

**Given** 用户在移动端播放视频
**When** 使用触摸操作播放器时
**Then** 支持：双击暂停/播放，左右滑动快进/快退，全屏切换，控制栏自动隐藏/唤出

---

## AC-023 网络传输优化

**Given** 用户通过移动网络访问
**When** 系统传输数据时
**Then** 后端启用 Gzip 压缩 JSON 响应；列表 API 支持 `fields` 参数精简字段；分页移动端默认 12 条。前端封面图懒加载、虚拟滚动、移动端缩小缓存 TTL

---

## AC-024 source_client 日志精细化

**Given** 后端通过 `source_client` 发起资源站请求
**When** 请求完成并记录日志时
**Then** 日志中包含 `op` 字段标识操作场景：
- `op=home_list` — 首页聚合列表查询
- `op=search` — 搜索查询
- `op=crawler_full` — 刮削器全量刮削
- `op=crawler_incremental` — 刮削器增量检测
- `op=health_probe` — 站点健康探测
- `op=detail_resolve` — 详情页实时回源
- `op=play_resolve` — 播放地址解析

---

## AC-025 批量站点嗅探

**Given** 用户访问「运维 → 批量嗅探」弹窗
**When** 粘贴站点配置并点击「嗅探并添加」
**Then** 系统并发探测每个 API 地址，返回逐条结果（成功/失败 + 延迟），探测成功的自动添加到站点列表，并提交一次 lifecycle 全量刮削

**输入格式**（三选一，最多 100 条）：

```json
[
  {"name": "非凡资源", "url": "http://ffzy5.tv/api.php/provide/vod"}
]
```

```json
[
  {"name": "非凡资源", "api": "https://api.ffzyapi.com/api.php/provide/vod"}
]
```

```json
{
  "cache_time": 7200,
  "api_site": {
    "ffzyapi.com": {
      "name": "🎬非凡资源",
      "api": "https://api.ffzyapi.com/api.php/provide/vod",
      "detail": "https://cj.ffzyapi.com"
    }
  }
}
```

**约束**：
- 并发探测最多 5 个同时进行，单站 6 秒预算；整批请求前端超时 120 秒
- 仅支持 http/https 协议，防止 SSRF；探测逻辑复用 `health.probe`
- 判重键（任一命中即跳过，不重复建站）：
  - API 地址归一化后比较：忽略 `http/https`、默认端口、主机大小写、末尾斜杠
  - 名称先比完全一致，再比去掉 🎬/🔞 等图标、空白、标点后的宽松 key
  - 同一批内的重复地址只添加第一条
- 跳过时结果里写明「已存在：<已有站点名>」；`added=false`
- 探测失败（不可达、非 JSON、超时）不入库，并给出可读原因
- 新站添加后与单站添加一致：自动智能匹配分类、记录 `site.discover`、触发全量刮削

---

## AC-026 智能分类映射（已退役）

**2026-11 起移除**：分类不再自动匹配。远程分类只能由用户在分类设置页手动挂到小类；旧别名、智能匹配与模板服务已删除，历史数据启动时一次性清空。以下旧场景仅作历史记录，不再验收。

---

## AC-027 分类层级展示与手动挂载

**Given** 资源站返回的分类包含父分类（type_pid=0）和子分类（type_pid>0）
**When** 用户在分类设置页查看可挂载远程分类
**Then** 按站点 → 父分类分组展示子分类，用户可按组折叠/展开
**And** 仅子分类（type_pid>0）可勾选挂到系统小类；系统大类只做分组
**And** 一个远程分类只能挂一个小类；一个小类可挂多个远程分类；不同站点同名分类可挂不同小类

---

## AC-028 分类映射模板预设（已退役）

**2026-11 起移除**：不再按资源站模板自动填充。迁移后用户从空的挂载关系开始，按站点手动勾选；远程分类快照可一键刷新。

---

## AC-029 刮削日志改造

### 场景一：控制台静默

**Given** 后端刮削器正在运行
**When** 刮削器产生日志时
**Then** 日志只写入日志文件，不在控制台 stdout/stderr 输出

### 场景二：看板一级页面

**Given** 用户访问系统
**When** 用户点击底部/顶部导航的「看板」入口
**Then** 展示独立的看板页面，包含：
- 总刮削数量汇总卡片
- 已补全详情汇总卡片
- 站点资源明细表格（站点名、总数量、已刮削数量、已补全数量、刮削率/补全率）
- 最近更新时间

### 场景三：增量刮削按钮迁移

**Given** 用户访问「设置 → 站点管理」页面
**When** 查看每个站点行时
**Then** 在「检测」按钮旁边显示「增量」按钮
**And** 点击后触发该站点的增量刮削

### 影响

- AC-019 已过时：刮削看板从「设置 → 刮削日志」迁移到独立的「看板」页面
- AC-020 已过时：站点「增量」按钮从「设置 → 刮削日志」迁移到「设置 → 站点管理」

---

## REFACTOR-DB-001 数据库引擎迁移（SQLite → PostgreSQL）

**Given** 系统当前使用 SQLite 作为数据库
**When** 启动后端服务时
**Then** 系统连接到 PostgreSQL 数据库，所有表自动创建，驱动使用 asyncpg

**Given** 后端需要执行数据库操作
**When** 任何 API 或服务层发起查询
**Then** 通过 SQLAlchemy async ORM 操作 PostgreSQL，行为与 SQLite 一致

**Given** 开发者查看项目依赖
**When** 检查 pyproject.toml 时
**Then** `aiosqlite` 已移除，`asyncpg` 已添加

---

## AC-030 全文搜索优化（PostgreSQL tsvector）

**Given** 用户在搜索框输入关键词
**When** 系统执行搜索时
**Then** 使用 PostgreSQL tsvector + GIN 索引进行全文搜索，替代原有的 LIKE 模糊查询

**Given** 系统已刮削视频数据到 VideoCache
**When** 构建搜索索引时
**Then** 自动为 title、actors、director 等字段生成 tsvector，并创建 GIN 索引

**性能约束**：全文搜索查询响应时间 < 50ms（原 LIKE 查询 ~200ms）

---

## AC-031 物化视图预聚合（PostgreSQL MATERIALIZED VIEW）

**Given** 后台已刮削多个站点的视频数据到 VideoCache
**When** 用户打开首页时
**Then** 系统从 MATERIALIZED VIEW 读取预聚合结果，无需 Python 端实时聚合

**Given** 刮削器完成增量/全量更新
**When** 触发预聚合刷新时
**Then** 执行 `REFRESH MATERIALIZED VIEW CONCURRENTLY`，不阻塞并发读取

**Given** 聚合逻辑需要按 normalize_title + year 分组
**When** 物化视图定义中包含聚合 SQL 时
**Then** 年份回填逻辑在 SQL 层完成（同名记录中最频繁的非 None year）

**性能约束**：首页查询 < 20ms（原双缓冲方案 ~26ms，物化视图进一步优化）

---

## AC-032 LISTEN/NOTIFY 事件推送

**Given** 下载任务状态发生变化
**When** 下载 worker 更新任务状态时
**Then** 通过 PostgreSQL LISTEN/NOTIFY 向数据库通道发送事件

**Given** 前端已建立 SSE 连接
**When** 后端收到 NOTIFY 事件时
**Then** SSE 端点将事件实时推送给前端，无需轮询或内存 event_bus

**Given** 站点健康状态发生变化
**When** 健康探测器检测到状态变更时
**Then** 同样通过 LISTEN/NOTIFY 推送健康事件

---

## AC-033 JSONB 查询优化

**Given** VideoCache 和 AggregatedVideo 存储 JSON 数据
**When** 系统查询包含 JSON 字段的条件时
**Then** 使用 PostgreSQL JSONB 原生操作符（如 `@>`、`->>`）在数据库层过滤

**Given** 详情页需要解析 sources 字段
**When** 查询某视频的所有来源时
**Then** 利用 JSONB 索引快速定位，无需在 Python 端遍历解析

---

## AC-034 批量导入优化（PostgreSQL COPY）

**Given** 刮削器正在执行全量刮削
**When** 写入 VideoCache 时
**Then** 使用 PostgreSQL COPY FROM 或高效 executemany 批量插入，替代逐条 INSERT

**性能约束**：批量写入吞吐量提升 5x+（原逐条 INSERT 受 SQLite 串行写入限制）

---

## AC-035 站点删除排队与幂等

**Given** 用户在站点弹层点击「删除站点」并二次确认
**When** 后端执行删除
**Then** 接口立即返回，后台任务按以下两条路径处理：

- **空站点**（无 `video_cache`、无 `aggregated_sources`）：直接禁用并删除，无需等待全局操作锁
- **有数据的站点**：排队等待全局操作锁，最多 15 分钟；每 10 秒通过 SSE `site_delete_progress` 上报「等待其他任务结束：<阻塞任务>」

**约束**：
- 删除进度事件带 `status`（running/completed/failed）与可读 `message`
- 前端站点卡片在删除中展示任务实时 message（默认「删除中…」），终态清理提示
- 同一站点删除任务在途时，重复点击只执行一次（进程内 pending 集合）
- 有数据站点超时仍未拿到锁时失败，站点与数据保留，提示「其他任务占用太久（<阻塞任务>），请稍后重试」

---

## AC-036 资源站请求健壮性

**Given** 后端通过 `SourceClient` 请求资源站（list / videolist）
**When** 遇到 WAF 拦截或网络异常
**Then** 按以下规则区分处理：

- `ids` 参数保持字面逗号（`ids=1,2,3`），不做 `%2C` 编码；`wd` 等参数仍正常百分号编码
- 响应为 4xx/5xx 且命中 WAF 人机校验页特征（`cf-mitigated: challenge`、`Just a moment`、`cf_chl_opt`）时抛 `SourceChallengeError`；返回 JSON 的 403 仍按接口封禁处理
- 补全（videolist）：按 10/30/60 秒原地退避重试同一批，连续四次仍被拦才熔断；等待期间可被取消信号打断
- 列表抓取（ac=list）：先等 10 秒重试一次，仍被拦则整站中止本轮（不再按分类逐个重试），任务报「站点人机拦截（HTTP 403），本轮已中止」
- 网络异常（超时 / 连接重置 / 不可达）的错误文案必须包含中文原因，不能只显示「失败：」

---

## AC-037 本地语义搜索（可选组件）

**Given** 用户按安装指南选择不启用本地语义搜索
**When** 应用启动并提供搜索
**Then** 不安装 `onnxruntime` / 模型依赖、不加载模型、不启动 embedding worker；启动和搜索行为保持原样

**Given** 用户在首次安装提示或 `setup-embedding` 脚本中选择启用
**When** 依赖、模型文件就绪并完成数据库结构更新
**Then** `EMBEDDING_ENABLED=true`，后台 worker 在 CPU 上为 TMDB 已补全作品建立 `video_embeddings` 索引；索引过程可中断后继续，且遵守播放保护

**Given** 语义索引已经就绪
**When** 用户搜索的标题/关键词没有任何命中
**Then** 搜索 API 回退到语义结果分页；如果标题有命中，则保持原有标题搜索行为，不混入语义结果

**And** 语义索引按稳定作品键存放，作品消失或版本变化后由同步任务清理/重建；没有可用简介的作品仍可使用标题检索

**And** 语义结果仍以现有聚合卡片返回，播放/下载继续要求用户显式选择来源；AI 不自动选源

**And** 状态接口提供 enabled / available / 索引进度 / 错误信息；安装脚本在启用前给出资源自检结果
