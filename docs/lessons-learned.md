> ⚠️ 历史快照：本分支已全面 PostgreSQL 化，下文 SQLite 相关描述仅为当时记录。
>
# 错题本 — Home Theater 项目踩坑记录

> 遇到异常时，优先从本文档中搜索相似症状，再尝试新方案。

---

## 1. 端口冲突：WinError 10013

**症状**：`uvicorn app.main:app --host 0.0.0.0 --port 8000` 报错 `WinError 10013: 以一种访问权限不允许的方式做了一个访问套接字的尝试`。

**原因**：Windows 上其他进程已占用 8000 端口。

**解决**：更换端口。本项目最终统一使用 **8181**（前端 `vite.config.ts` 代理目标同步改为 `http://localhost:8181`）。

```bash
# 查找占用端口的进程
netstat -ano | grep 8000
# 强制终止
taskkill //PID <PID> //F
# 启动时使用新端口
cd backend && uvicorn app.main:app --host 0.0.0.0 --port 8181 --reload
```

---

## 2. fetch-categories 返回 404

**症状**：`GET /api/sites/{id}/fetch-categories` 返回 `404 Not Found`。

**原因**：接口定义为 `POST`，但测试时误用 `GET`。

**解决**：使用 `POST`：
```bash
curl -X POST "http://localhost:8181/api/sites/3/fetch-categories"
```

---

## 3. 分类查询返回 0 条结果（父分类陷阱）

**症状**：`t=1`（电影片）查询返回 `total: 0`，但 `ac=list` 不带 `t` 能返回数万条。

**原因**：AppleCMS `class` 数组包含**父分类**（`type_pid=0`：电影片、连续剧、综艺片、动漫片）和**子分类**（`type_pid>0`：动作片、科幻片等）。`t` 参数**只能查询子分类**，父分类 ID 作为 `t` 永远返回空。

**验证**：
```bash
# 父分类 → 0 条
curl "https://cj.ffzyapi.com/api.php/provide/vod/?ac=list&t=1"
# 子分类 → 有数据
curl "https://cj.ffzyapi.com/api.php/provide/vod/?ac=list&t=6"  # 动作片
```

**解决**：`fetch_remote_categories` 中过滤 `type_pid=0`：
```python
type_pid = raw.get("type_pid")
if type_pid == 0 or type_pid == "0":
    continue
```

**教训**：站点返回的分类列表 ≠ 可直接查询的分类。必须用 `type_pid` 区分父子。

---

## 4. 360zy 分类参数：中文名 vs 数字 ID

**症状**：360zy `t=1` 返回 0 条，但 `t=电影`（URL 编码后）返回 20 条。

**原因**：360zy 的**父分类**支持中文名查询（`t=电影`），但**子分类**必须用数字 ID（`t=6`）。

**验证**：
```bash
# 父分类中文名 → 有效（但只返回少量数据）
curl "https://360zy.com/api.php/provide/vod/?ac=list&t=电影"
# 子分类数字 ID → 有效（返回完整列表）
curl "https://360zy.com/api.php/provide/vod/?ac=list&t=6"
```

**解决**：统一使用子分类的数字 ID 查询，不依赖中文名。`fetch-categories` 过滤父分类后，前端只映射子分类。

---

## 5. ffzy 分类参数行为误解

**症状**：误以为 ffzy 不支持 `t` 参数，因为 `t=1`、`t=电影`、`t=电影片` 都返回 0。

**原因**：
1. 测试时混用了不同域名（`cj.ffzyapi.com` vs `api.ffzyapi.com`）
2. 用了父分类 ID（`t=1`）而不是子分类 ID（`t=6`）

**验证**：
```bash
curl "https://cj.ffzyapi.com/api.php/provide/vod/?ac=list&t=6"  # 动作片 → 4468 条
```

**解决**：确认 ffzy 完全支持 `t` 参数，但必须是**子分类的数字 ID**。

---

## 6. 后端代码修改后 API 行为未变

**症状**：修改了 `backend/app/api/sites.py` 的 `fetch_remote_categories` 逻辑，但 API 仍返回旧数据（包含父分类）。

**原因**：旧 Python/uvicorn 进程仍在运行，没有加载新代码。Windows 上 `taskkill` 可能未彻底终止，或进程被自动重启。

**解决**：
```bash
# 1. 强制终止所有 Python 进程
taskkill //F //IM python.exe

# 2. 清理 Python 字节码缓存
rm -rf backend/app/api/__pycache__

# 3. 重新启动
cd backend && uvicorn app.main:app --host 0.0.0.0 --port 8181 --reload
```

**教训**：修改后端代码后如果行为未变，**先怀疑进程是否真正重启**，不要反复检查代码逻辑。

---

## 7. 前端分类筛选用错 API 参数

**症状**：`GET /api/videos?t=动作片` 返回 20 条不相关的视频（如战争片）。

**原因**：`t` 参数是**透传给资源站的原始参数**，系统分类查询应该用 `category` 参数。

**解决**：
```bash
# 错误：t 直接透传，360zy 把"动作片"当成原始参数处理
curl "http://localhost:8181/api/videos?t=动作片"

# 正确：category 走系统分类映射逻辑
curl "http://localhost:8181/api/videos?category=动作片"
```

**教训**：前端分类筛选必须使用 `category=`，不是 `t=`。

---

## 8. curl 发送复杂 JSON 解析失败

**症状**：`curl -X PUT -d '{"categories": [...]}'` 返回 `There was an error parsing the body`。

**原因**：命令行直接传复杂 JSON，shell 对引号、特殊字符的转义容易出错。

**解决**：将 JSON 写入文件，用 `--data-binary @file`：
```bash
cat > /tmp/body.json << 'EOF'
{"categories":[{"remote_id":"6","name":"动作片"}]}
EOF
curl -X PUT -H "Content-Type: application/json" --data-binary @/tmp/body.json \
  "http://localhost:8181/api/sites/3/categories"
```

---

## 9. git init 位置错误

**症状**：在项目根目录执行 `git status` 显示 `not a git repository`，但 `frontend/.git` 存在。

**原因**：`git init` 误在前端子目录执行。

**解决**：
```bash
# 删除错误位置的仓库
rm -rf frontend/.git
# 在项目根目录重新初始化
cd "D:\workspace_py\Home Theater"
git init
```

---

## 10. CategoryBar 展开按钮跑到第二行

**症状**：分类折叠时，"⬇️ 展开更多" 按钮显示在第二行（被截断区域外）。

**原因**：展开按钮作为独立 DOM 元素放在 flex 容器下方，自然另起一行。

**解决**：按钮改为 `position: absolute` 定位到容器右上角，容器右侧预留 `paddingRight` 避免分类按钮被遮挡。

---

## 11. 数据库列缺失导致后端启动崩溃（已 PG 化，仅作历史参考）

**症状**：`scheduler.py` 报错 `sqlite3.OperationalError: no such column: sites.auto_disabled_at`。

**原因**：`models.py` 新增了 `auto_disabled_at` 列，但现有 SQLite 数据库文件没有该列。`_ensure_columns` 虽然会尝试补列，但某些场景下（如并发启动或字段类型不匹配）可能补列失败。

**解决**：
```bash
# 1. 停止后端进程
# 2. 删除旧数据库（数据会丢失，仅开发阶段适用）
rm backend/data/app.db
# 3. 重新启动后端，Base.metadata.create_all 会重建所有表
```

**教训**：开发阶段新增模型字段后，如果 `_ensure_columns` 未覆盖或补列失败，最直接的方式是删库重建。

---

## 12. SourceClient 改为 async context manager 后的语法陷阱

**症状**：修改 `source_client.py` 后，后端启动报错 `SyntaxError` 或运行时 `AttributeError: 'SourceClient' object has no attribute 'aclose'`。

**原因**：
1. `_get` 方法内部仍保留旧的 `async with httpx.AsyncClient(...) as client:` 块，与实例级 `_client` 冲突
2. 忘记实现 `__aenter__` / `__aexit__` / `aclose()`

**正确写法**：
```python
class SourceClient:
    def __init__(self, ...):
        self._client = httpx.AsyncClient(...)

    async def aclose(self):
        await self._client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.aclose()

    async def _get(self, params):
        # 直接使用实例级 client，不要再 async with
        resp = await self._client.get(self.base_url, params=params)
        ...
```

**教训**：把 `httpx.AsyncClient` 从函数级移到实例级时，必须同时：
- 删除函数内部的 `async with httpx.AsyncClient(...)`
- 添加 `aclose` + `__aenter__` / `__aexit__`
- 所有调用处改为 `async with SourceClient(...) as client:`

---

## 13. health.py try/except 作用域外移

**症状**：修改 `health.py` 后，执行 probe 时报 `SyntaxError: 'try' block expected` 或运行时异常无法被捕获。

**原因**：使用 `Edit` 工具时，`try` 块被截断，`except` 跑到了 `async with` 外面。

**正确结构**：
```python
async with SourceClient(...) as client:
    try:
        data = await client._get({"ac": "list", "pg": 1})
        # ...
    except httpx.TimeoutException:
        return ProbeResult(ok=False, error="timeout")
    except Exception as exc:
        return ProbeResult(ok=False, error=str(exc))
```

**教训**：使用 Edit 工具修改嵌套结构时，务必读取修改后的完整文件，确认 `try/except` 的缩进和配对正确。

---

## 14. videos.py fetch_one try 块未闭合

**症状**：修改 `videos.py` 后，后端启动报 `SyntaxError`：`try` 块没有匹配的 `except`/`finally`。

**原因**：`Edit` 替换时，新字符串中的 `try` 块被意外截断或重复，导致 Python 语法错误。

**解决**：对复杂嵌套函数（如 `fetch_one` 闭包），宁可重写整个函数，也不要做局部字符串替换。

---

## 15. 多进程残留进程无法通过常规工具终止

**症状**：`netstat` 显示端口被占用，但 `taskkill`、`wmic`、`Stop-Process`、`os.kill` 都返回"找不到进程"或"拒绝访问"。

**原因**：uvicorn 以多进程模式（`--workers` 或 `multiprocessing`）启动时，父进程 PID 在某些 Windows 工具中不可见，子进程（`spawn_main` fork）才是真正的监听进程。

**解决**：终止子进程而非父进程：
```bash
# 1. 找到所有 Python 子进程
wmic process where "name='python.exe'" get ProcessId,CommandLine

# 2. 找到包含 "multiprocessing.spawn" 的子进程 PID
# 3. 用 taskkill 终止子进程
taskkill /F /PID <子进程PID>
```

**教训**：Windows 上 uvicorn 多进程的子进程才是真正的服务进程，kill 子进程才能释放端口。

---

## 16. VideoCard poster 加载策略反复

**症状**：先移除 `getDetail` 调用（期望列表 API 自带 poster_url），结果首页所有封面图消失；恢复后通过优化方案解决。

**原因**：
1. 列表 API 返回的 `poster_url` 大部分为空
2. 详情 API 才有完整的 `poster_url`
3. 完全依赖列表 API 的 poster 会导致大面积空白

**最终方案**：
- 保留 `IntersectionObserver` + `getDetail` 按需加载
- `rootMargin: "200px"` 提前预加载
- 失败时重试 1 次（2 秒后）
- `img onError` 兜底回退到占位图

**教训**：不要假设列表 API 和详情 API 的字段完整度相同。先分析数据分布，再决定加载策略。

---

## 44. 清除失效资源同步跑 2100 次外部请求，前端必然超时

**症状**：点「清除失效资源」几秒后弹「清除失败」，但后端日志显示任务仍在跑。

**原因**：接口同步跑完才返回。21 个站点 × 每站 2000 条 ÷ 每批 20 ≈ 2100 次外部请求，前端 30 秒超时，用户看到的是假失败。

**解决**：改成后台任务，POST 立即返回，新增 `/cleanup-expired/status` 轮询进度（站点数/已检查/已删除/ETA），并支持 `/cancel` 停止、游标落库断点续跑。

**效果**：POST 20–30ms 返回，进度条实时更新；单轮可跑完全站约 85 万条（约 55 分钟）。

**教训**：耗时不确定的外部请求任务不要放在请求路径里；「超时」对用户等于「失败」，但对后端不等于没执行。

---

## 45. 资源站 videolist 的 ids 上限是 20，批量 50 会误判失效

**症状**：把清理批量从 20 提到 50 后，单站 1996 条里 1196 条被判「失效」。

**原因**：资源站只返回前 20 条，剩下 30 条被当成「站点没返回」。如果直接删，会误删大量有效缓存。

**解决**：批量固定 20；加防御——请求数 > 20 且返回数恰好等于 20 时视为截断，不判缺失。清理同时改为「连续两轮缺失才删」。

**效果**：同样 1996 条，误判从 1196 条降到 0。

**教训**：第三方 API 的隐性上限不会报错，只会少返回；批量参数要用「返回条数 vs 请求条数」做自检。

---

## 46. 聚合同名视频出现 11.7 万组重复：year 回填在分组之后

**症状**：首页同一部片子出现 2–10 张卡片，虚拟列表还留空位；重启无效。

**原因**：重建 SQL 先按 `(norm_title, year)` 分组，再把 `year=NULL` 的桶回填成 `best_year`，回填后与已有的同 key 行撞车；表上没有唯一约束，于是静默写入重复行。前端卡片 key 用「标题-年份」，重复 key 导致渲染空位。

**解决**：重建 SQL 改为「先回填 year，再分组」；补 `(norm_title, COALESCE(year,-1))` 唯一索引；前端卡片 key 改用聚合行 id。存量重复用一次性脚本合并（保留来源最多的一行，来源去重后迁移）。

**效果**：234,695 行重复 → 0，`source_count` 不一致 234,680 → 0。

**教训**：「先去重后补字段」的顺序错误会让去重白做；唯一约束是这类 bug 的兜底，但要在数据修好后再建。

---

## 47. 聚合重建的 sources SQL 跑 30 分钟：OR 条件让规划器只能嵌套循环

**症状**：全量重建卡在 `INSERT INTO aggregated_sources` 半小时不结束；换机器也一样。

**原因**：两条：① 年份匹配写成 JOIN 的 `OR` 条件（`vc.year IS NULL AND av.year = byw.best_year`），无法走 hash join，退化成 100 万 × 25 万的嵌套循环；② `SET LOCAL enable_mergejoin = off` 只作用于当前事务，中间 `commit` 之后失效，sources 语句又踩到 PG 的 `mergejoin input data is out of order`。

**解决**：先把 `COALESCE(year, best_year)` 算好，再按 `(norm_title, year)` 做等值 join；每次 commit 后重新 `SET LOCAL enable_mergejoin = off`。

**效果**：sources 重建 30 分钟以上 → 170 秒。

**教训**：JOIN 条件里出现 `OR`/函数就等于放弃 hash join；`SET LOCAL` 是事务级的，跨 commit 要重新设置。

---

## 48. 重启后 8000 端口不监听：分类回填逐行 UPDATE 卡住启动

**症状**：进程在、端口不监听、日志停在「自增序列已同步」，页面打不开。

**原因**：全量重建把 26 万行的 `system_category` 写成 NULL，启动时回填是逐行 `UPDATE ... WHERE id = :b_id`，26 万次往返要十几分钟，lifespan 一直不结束。

**解决**：回填改成按批一条 `UPDATE ... FROM unnest(ids, cats)`；并在全量重建后立即回填，不把开销留到下次启动。

**效果**：152,178 行 362 秒补完；启动恢复正常。

**教训**：启动路径里禁止 N+1；「进程在但端口不通」优先怀疑 lifespan 里的慢操作。

---

## 49. CDN 不按并发限速，而按单连接 + UA 风控

**症状**：同一部片子，串行下载 6 个分片 145KB/s，并发 6 个连接 735KB/s；但脚本探测偶尔返回 `403 Forbidden By WAF`。

**原因**：① 限速是**每连接**的，浏览器/播放器默认串行拉分片，所以慢；② 403 是 UA 风控——`httpx` 默认 UA 必 403，Chrome UA 就 200，与并发数无关（实测 32 并发也全 200）。

**解决**：播放加速走后端代理，并发 2/4/8/16 档位预取后续分片；请求统一带浏览器 UA + 站点 Referer。注意不要用「Range 分块并行」加速单分片——每片 4 个请求会触发限流（实测 502）。

**效果**：分片缓存命中 47–105ms；二次播放 1.0s（未启用 8.8s）。

**教训**：先测限速粒度（单连接 vs 单 IP）再决定并发方案；第三方 CDN 的 403 先看 UA，别急着加退避。

---

## 50. 增量聚合偶发唯一键冲突：并发写同一 (norm_title, year)

**症状**：爬虫轮次随机报 `重复键违反唯一约束 uix_aggregated_videos_norm_year`，整批 500 条回滚；同一标题在 03:36、03:39 连续失败。

**原因**：增量聚合是「按标题删旧行 → 插入新行」两步。另一条写入路径（清理任务的聚合刷新）在删与插之间把同一个 key 写了回去，插入就撞唯一索引。

**解决**：插入改为 `INSERT ... ON CONFLICT (norm_title, COALESCE(year,-1)) DO UPDATE`，同键改为覆盖更新；插入后按 norm_title 回查 id 继续写 sources。

**效果**：真实标题集（41 个，含报错标题）增量刷新 0.2 秒成功；全库重复 0、source_count 不一致 0。

**教训**：「先删后插」在并发下不是原子操作；有唯一索引的写入路径应直接用 upsert。

---

## 快速检索表

| 关键词 | 对应问题 |
|--------|---------|
| 端口、8000、10013 | #1 端口冲突 |
| 404、fetch-categories | #2 404 + #3 父分类 |
| 分类、0 条、total:0 | #3 父分类陷阱 |
| 中文、电影、t= | #4 360zy 中文名 |
| 代码改了没效果 | #6 进程未重启 |
| 动作片、返回不对 | #7 用错参数 |
| curl、JSON、解析 | #8 curl JSON |
| git、not a repo | #9 git init 位置 |
| 展开、第二行 | #10 按钮位置 |
| auto_disabled_at、no such column | #11 数据库列缺失 |
| SourceClient、SyntaxError、aclose | #12 async context manager 语法陷阱 |
| try/except、SyntaxError | #13 + #14 作用域/闭合错误 |
| netstat、找不到进程、拒绝访问 | #15 多进程残留 |
| 封面、poster、空白 | #16 VideoCard poster 策略 |
| feifan、不支持播放、格式 | #17 feifan 后缀解析差异 |
| 下载、卡顿、DB 事务 | #18 下载批量 commit |

---

## 17. feifan 后缀：详情页播放 vs 直接刷新播放器行为不一致

**症状**：从详情页点击播放提示"暂不支持播放该格式 (feifan)"，但直接刷新播放器页面或从播放器内部切换却能正常播放。

**原因**：`video_detail` 接口（`POST /api/videos/detail`，详情页调用）返回的 episodes 中，`feifan` 后缀**没有被解析**成真实 m3u8 地址。而 `get_episodes` 接口（`GET /api/play/episodes`，播放器直接调用）会正确把 `feifan` 解析为 `ffm3u8`。

播放器优先使用详情页传递过来的 `episodes`（避免重复请求），所以当详情页传了原始 `feifan` suffix 时，ckplayer 不认识这个格式。

**解决**：在 `video_detail` 返回前加入与 `play.py` 相同的后缀处理逻辑：
- `feifan` → 访问分享页解析真实 m3u8 地址，suffix 改为 `ffm3u8`
- `360zy` → suffix 统一改为 `ffm3u8`

```python
# 统一处理入口
for data in sources:
    if data.get("episodes"):
        data["episodes"] = await _normalize_episode_suffixes(data["episodes"])
```

**教训**：如果多个接口返回相同业务数据，务必确保它们的后处理逻辑一致。差异会导致"有时候能用有时候不能"的诡异现象。

---

## 18. 下载任务卡顿：数据库事务过于频繁（已 PG 化，仅作历史参考）

**症状**：下载大文件时，进度更新明显卡顿，CPU 占用不高但 IO 等待时间长。

**原因**：下载器每个 chunk（64KB）都 `await session.commit()` 一次。一个 1GB 文件会产生约 1.6 万次数据库事务，SQLite 成为瓶颈。

**解决**：改为批量 commit：
- 直接下载：每 5 秒或每 100 个 chunk commit 一次
- m3u8 .ts 下载：每 5 秒或每 10 个片段 commit 一次
- 暂停状态检查从每个 chunk 改为每 3 秒

```python
last_commit = time.monotonic()
chunk_counter = 0
async for chunk in resp.aiter_bytes(CHUNK_SIZE):
    # ...
    chunk_counter += 1
    if now - last_commit >= 5 or chunk_counter >= 100:
        await session.commit()
        last_commit = now
        ---

## 19. 搜索后整页空白：VirtualGrid 直接 new ResizeObserver 导致未捕获异常

**症状**：在首页顶部搜索框输入关键词（如 `瑞克和`）并回车后，页面瞬间变成全白；浏览器控制台显示 `ReferenceError: ResizeObserver is not defined`，堆栈指向 `VirtualGrid.tsx`。

**原因**：`VirtualGrid` 组件在 `useEffect` 中无条件执行 `new ResizeObserver(...)`。部分浏览器环境（旧内核、某些 TV/盒子浏览器、SSR/测试环境）未实现 `ResizeObserver`，该异常在 React 渲染阶段抛出且未被任何 Error Boundary 捕获，导致整棵组件树被卸载，出现白屏。

**解决**：在 `VirtualGrid` 中先判断 `ResizeObserver` 是否存在，缺失时退化到 `window resize` 事件监听，保证组件至少能正常渲染：

```tsx
update();
if (typeof ResizeObserver === "undefined") {
  window.addEventListener("resize", update);
  return () => window.removeEventListener("resize", update);
}
const ro = new ResizeObserver(update);
ro.observe(el);
ro.observe(document.body);
return () => ro.disconnect();
```

**教训**：任何浏览器原生 API（ResizeObserver、IntersectionObserver、matchMedia 等）使用前都应有兜底，否则在低端或特殊客户端上会变成致命白屏。测试环境（jsdom）缺少这些 API，正好能暴露这类问题。

**教训**：高频 IO 循环中不要把数据库事务放在热路径上。批量提交能显著提升吞吐量。

---

## 19. SSE 替代轮询：前后端实时通讯优化

**症状**：下载页面每 2 秒轮询 `listDownloads()`，产生大量不必要的 HTTP 请求；大文件下载时进度更新有延迟感。

**原因**：前端使用 `setInterval(() => listDownloads(), 2000)` 轮询，后端即使无变化也返回完整任务列表。并发下载多个文件时请求量倍增。

**解决**：引入 SSE（Server-Sent Events）替代轮询：
- 后端 `event_bus.py`：基于 `asyncio.Queue` 的内存发布-订阅，支持多客户端
- 后端 `sse.py`：`GET /api/sse` 返回 `text/event-stream`，30 秒心跳保活
- 下载器/调度器/下载 API 在状态变化时 `publish(Event(...))`
- 前端 `sse.ts`：单例 `EventSource`，自动重连，按事件类型订阅
- `Downloads.tsx`：首次加载调 API，后续由 SSE 事件驱动增量更新

```python
# 后端：下载进度变化时推送
publish(Event("download_progress", {
    "task_id": task_id,
    "downloaded_bytes": task.downloaded_bytes,
    "total_bytes": task.total_bytes,
    "downloaded_segments": task.downloaded_segments,
    "total_segments": task.total_segments,
    "status": task.status,
}))
```

```typescript
// 前端：监听事件增量更新
onSseEvent("download_progress", (ev) => {
  setTasks((prev) =>
    prev.map((t) =>
      t.id === ev.task_id
        ? { ...t, downloaded_bytes: ev.downloaded_bytes, /* ... */ }
        : t
    )
  );
});
```

**教训**：
1. SSE 是 HTTP 上的单向推送，比 WebSocket 轻量，适合"服务端主动通知客户端"场景
2. 内存中的 Queue 在单进程模式下足够；多实例部署时需替换为 Redis Pub/Sub
3. 心跳间隔不要太短（30 秒即可），避免不必要的网络流量
4. 前端首次加载仍需 REST API 获取完整状态，SSE 只负责后续增量更新

---

## 20. 首页每次刷新数据变化（排序抖动）

**症状**：首页每次刷新，视频列表顺序完全不同，不是同一批视频。

**原因**：首页查询 `ORDER BY cached_at DESC`，而 `cached_at` 在多种场景下被频繁刷新为当前时间：
1. **增量更新**：所有扫描到的记录（包括未变化的）都被 upsert，`cached_at` 刷为当前时间
2. **查看详情**：`video_detail` 回源后写入缓存，`cached_at` 刷为当前时间
3. **detail upsert 覆盖**：crawler 的 videolist 补全阶段覆盖 `cached_at`

这导致"最近被缓存"的视频浮到顶部，而非"最近被资源站更新"的视频。

**排查过程**：
1. 先验证后端查询本身是否稳定 → 多次运行结果一致 ✓
2. 检查数据库写入 → 发现 `check_updates` 触发增量更新，site 1 写入约 900 条新记录
3. 检查 `source_updated_at` 分布 → 1920 条为 NULL（被 detail upsert 覆盖导致）

**解决**：
1. 首页排序从 `cached_at DESC` 改为 `source_updated_at DESC`（资源站实际更新时间）
2. 增量更新时跳过 `source_updated_at` 未变化的记录，避免不必要更新 `cached_at`
3. `video_detail` 和 `_batch_upsert_detail_fields` 中，不将 `source_updated_at` 覆盖为 None

**教训**：
- 缓存表的 `cached_at` 只应代表"何时写入缓存"，不应作为业务排序依据
- 批量 upsert 时，未变化记录应跳过，避免产生大量无意义的写入
- detail 阶段补充的字段不应覆盖 list 阶段已正确写入的元数据

---

## 21. SQLAlchemy `scalars()` 在 SELECT 多列时只返回第一列

**症状**：`crawler_stats` API 返回 500 错误，`site_map = {s.id: s.name for s in sites_result.scalars().all()}` 报 `AttributeError: 'int' object has no attribute 'id'`。

**原因**：`select(Site.id, Site.name)` 配合 `.scalars().all()` 时，SQLAlchemy 的 `scalars()` 只返回结果集的第一列（即 `id` 整数），而非行对象。

**解决**：多列查询使用 `.all()` 获取完整行元组：
```python
site_map = {sid: name for sid, name in sites_result.all()}
```

**教训**：`scalars()` 只对单列 `SELECT` 或 ORM 实体查询有意义；多列查询必须用 `.all()` 然后解包元组。

---

## 22. VideoCache 5000 行上限导致分类覆盖不全

**症状**：资源站有几万个视频，但某些分类（如纪录片、短片）只显示寥寥几条，甚至为空。

**原因**：全局 5000 条 LRU 淘汰策略下，热门分类（国产剧、综艺等）更新频繁，不断刷新 `cached_at`，挤占了冷门分类的配额。全量刮削遍历了所有分类，但最终只保留"最新的 5000 条"，导致冷门分类数据被提前淘汰。

**解决**：取消 5000 行上限。`_evict_if_overflow` 和 `_evict_video_cache_overflow` 改为空操作。

**教训**：
- 缓存上限必须结合**实际使用场景**来设定，不能拍脑袋定一个数字
- 本机/局域网部署，SQLite 处理几十万条记录性能完全可接受，不应人为限制数据量（已 PG 化，仅作历史参考）
- 如果必须设上限，应按"分类"或"站点"分别限制，而不是全局一刀切
- 用户体验（数据完整）比磁盘空间节省更重要

---

## 快速检索表

| 关键词 | 对应问题 |
|--------|---------|
| 端口、8000、10013 | #1 端口冲突 |
| 404、fetch-categories | #2 404 + #3 父分类 |
| 分类、0 条、total:0 | #3 父分类陷阱 |
| 中文、电影、t= | #4 360zy 中文名 |
| 代码改了没效果 | #6 进程未重启 |
| 动作片、返回不对 | #7 用错参数 |
| curl、JSON、解析 | #8 curl JSON |
| git、not a repo | #9 git init 位置 |
| 展开、第二行 | #10 按钮位置 |
| auto_disabled_at、no such column | #11 数据库列缺失 |
| SourceClient、SyntaxError、aclose | #12 async context manager 语法陷阱 |
| try/except、SyntaxError | #13 + #14 作用域/闭合错误 |
| netstat、找不到进程、拒绝访问 | #15 多进程残留 |
| 封面、poster、空白 | #16 VideoCard poster 策略 |
| feifan、不支持播放、格式 | #17 feifan 后缀解析差异 |
| 下载、卡顿、DB 事务 | #18 下载批量 commit |
| SSE、轮询、实时 | #19 SSE 替代轮询 |
| 首页刷新、数据变化、排序 | #20 首页排序抖动 |
| scalars、多列、AttributeError | #21 SQLAlchemy scalars 陷阱 |
| 5000、上限、分类不全 | #22 VideoCache 上限导致分类覆盖不全 |
| 全屏、横屏、夸克 | #23 夸克浏览器不支持 screen.orientation.lock |
| 模糊、画质、HLS | #24 HLS ABR 自动降码率 |

---

## 23. 夸克浏览器全屏后不会自动横屏

**症状**：在夸克浏览器中播放视频并点击全屏按钮，画面仍保持竖屏，两侧留有巨大黑边。

**原因**：夸克浏览器（以及微信内置浏览器等部分国产 Android 浏览器）**不支持** `screen.orientation.lock()` API。标准全屏 API 只能把元素铺满屏幕，但无法改变设备的物理方向。

**解决**：使用 CSS 伪横屏作为降级方案：

1. `useFullscreen.ts` 中检测 `supportsOrientationLock()`，不支持时设置 `isFakeLandscape = true`
2. `Player.tsx` 从 `useFullscreen` 解构 `isFakeLandscape`，条件添加 `fake-landscape` 类
3. `global.css` 中定义 `.fake-landscape`：

```css
.fake-landscape {
  position: fixed !important;
  top: 0 !important;
  left: 100vw !important;
  width: 100vh !important;
  height: 100vw !important;
  transform: rotate(90deg) !important;
  transform-origin: top left !important;
  z-index: 9999 !important;
}
```

原理：元素初始位置放在屏幕右上角外侧 (`left: 100vw`)，宽高交换后绕左上角旋转 90°，正好填满整个屏幕。

**教训**：
- 国产浏览器（夸克、微信、UC 等）对 Web API 的支持度参差不齐，全屏/方向/触摸事件都可能与 Chrome 不同
- 必须准备降级方案，不能依赖单一 API
- iOS Safari 的 `video.webkitEnterFullscreen()` 系统级全屏会自动横屏，不需要伪横屏

---

## 快速检索表

| 关键词 | 对应问题 |
|--------|---------|
| 端口、8000、10013 | #1 端口冲突 |
| 404、fetch-categories | #2 404 + #3 父分类 |
| 分类、0 条、total:0 | #3 父分类陷阱 |
| 中文、电影、t= | #4 360zy 中文名 |
| 代码改了没效果 | #6 进程未重启 |
| 动作片、返回不对 | #7 用错参数 |
| curl、JSON、解析 | #8 curl JSON |
| git、not a repo | #9 git init 位置 |
| 展开、第二行 | #10 按钮位置 |
| auto_disabled_at、no such column | #11 数据库列缺失 |
| SourceClient、SyntaxError、aclose | #12 async context manager 语法陷阱 |
| try/except、SyntaxError | #13 + #14 作用域/闭合错误 |
| netstat、找不到进程、拒绝访问 | #15 多进程残留 |
| 封面、poster、空白 | #16 VideoCard poster 策略 |
| feifan、不支持播放、格式 | #17 feifan 后缀解析差异 |
| 下载、卡顿、DB 事务 | #18 下载批量 commit |
| SSE、轮询、实时 | #19 SSE 替代轮询 |
| 首页刷新、数据变化、排序 | #20 首页排序抖动 |
| scalars、多列、AttributeError | #21 SQLAlchemy scalars 陷阱 |
| 5000、上限、分类不全 | #22 VideoCache 上限导致分类覆盖不全 |
| 全屏、横屏、夸克 | #23 夸克浏览器不支持 screen.orientation.lock |
| 模糊、画质、HLS | #24 HLS ABR 自动降码率 |

---

## 24. HLS ABR 自动降码率导致播放中画面变模糊

**症状**：播放过程中（尤其是画面复杂、运动剧烈时），视频会突然变模糊，过一会儿又恢复清晰，反复切换。

**原因**：hls.js 默认启用 ABR（Adaptive Bitrate，自适应码率）。当网络波动或 buffer 不足时，ABR 算法会自动切换到低码率流（level 0），导致画质骤降。画面复杂时码率需求更高，更容易触发降级。

**解决**：播放器初始化后获取 hls.js 实例，强制锁定最高级别：

```typescript
const lockMax = () => {
  try {
    const hlsPlugin = player.getPlugin?.("hlsJs") || player.plugins?.hlsJs;
    const hls = hlsPlugin?.hls || hlsPlugin?.core;
    if (hls && Array.isArray(hls.levels) && hls.levels.length > 1) {
      hls.currentLevel = hls.levels.length - 1; // 锁定最高码率
      return true;
    }
  } catch { /* 单码率流忽略 */ }
  return false;
};

// ready 时尝试，失败则轮询最多 5 秒
if (!lockMax()) {
  let attempts = 0;
  const timer = setInterval(() => {
    if (lockMax() || ++attempts > 50) clearInterval(timer);
  }, 100);
}
```

**教训**：
- hls.js 的 `startLevel: -1` 不是"最高级别"，而是"自动选择"
- `capLevelToPlayerSize: false` 只能防止窗口尺寸限制，不能阻止带宽自适应
- 要彻底避免降码率，必须在 manifest 解析后显式设置 `currentLevel`
- 单码率流（levels.length === 1）不存在此问题，安全忽略

---

## 25. SQLite `database is locked` — 刮削期间前端请求报错（已 PG 化，仅作历史参考）

**症状**：首次启动全量刮削时，前端请求 `/api/sites`、`/api/play/progress` 等接口报 500，`OperationalError: database is locked`。

**原因**：
1. SQLite 默认 journal 模式为 DELETE，写入时独占整个数据库文件
2. 6 个站点并发刮削 + 每 100 条 commit 一次，写入队列堆积
3. 前端请求的读写操作与刮削任务争抢锁，没有 busy_timeout 时立即报错

**解决**：三层防线
1. **WAL 模式**：`PRAGMA journal_mode=WAL`，读写并发，写入不阻塞读取
2. **busy_timeout**：`PRAGMA busy_timeout=30000` + `connect_args={"timeout": 30.0}`，锁等待 30 秒
3. **降低刮削争用**：
   - 全量刮削站点并发 6 → 2
   - 批量写入 100 条 → 500 条，减少 commit 频率
   - commit 后 `await asyncio.sleep(0)` 主动让出事件循环
   - 预聚合缓存刷新拆分为"只读聚合 + 短写事务"两阶段

```python
# db.py 引擎配置
engine = create_async_engine(
    settings.db_url,
    echo=False,
    connect_args={"timeout": 30.0},
    pool_pre_ping=True,
)

# init_db 中启用 WAL
await conn.execute(text("PRAGMA journal_mode=WAL"))
await conn.execute(text("PRAGMA busy_timeout=30000"))
```

**教训**：
- SQLite 不是 PostgreSQL，并发写入能力有限，不能照搬多站点并发设计
- WAL 模式是 SQLite 并发的基础，但写入仍串行，高频 commit 会产生排队
- `asyncio.sleep(0)` 在 async/await 程序中是让出事件循环的有效手段
- 长事务必须拆分为"计算在内存 + 写入最小化"

---

## 26. 首页导航冻结 — IndexedDB 阻塞 UI 状态更新

**症状**：首次启动后，从详情页点击【首页】返回，页面卡死在骨架屏，无网络请求发出，浏览器标签页无响应。

**原因**：`Home.tsx` `loadPage` 中 `setCachedAggregated` 放在 `try` 块内：
1. 如果 IndexedDB 被锁（如另一个标签页正在清理过期缓存），`getCachedAggregated` 卡住
2. 即使请求成功，`setCachedAggregated` 卡住会阻止 `finally` → `setLoading(false)` 执行
3. 用户看到无限骨架屏，且无法交互

**解决**：
1. `cache.ts`：所有 IndexedDB 操作加 `withTimeout(..., 3000)`，3 秒超时后静默失败
2. `Home.tsx`：`setCachedAggregated` 移出 `try` 块，改为 fire-and-forget
3. `client.ts`：`listVideos`/`searchVideos` 添加 15 秒 `AbortController` 超时

```typescript
// cache.ts：超时包装
async function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return Promise.race([
    promise,
    new Promise<T>((_, reject) =>
      setTimeout(() => reject(new Error("IndexedDB timeout")), ms)
    ),
  ]);
}

// Home.tsx：fire-and-forget
if (cacheResult) {
  setCachedAggregated(cacheParams, { items: cacheResult.items }).catch(() => {});
}
```

**教训**：
- IndexedDB 是异步但非确定性的，可能被其他标签页/进程阻塞
- 缓存写入是锦上添花，绝不能阻塞核心 UI 状态更新
- `try/finally` 中不要放非关键路径的异步操作

---

## 27. 新站点播放提示"暂不支持播放该格式"

**症状**：添加新站点后，点击播放提示 `暂不支持播放该格式 (dytt)` / `(155m3u8)` / `(xlyun)` 等。

**原因**：
1. 后端 `play.py` 只对 `feifan` 做了解析，新站点的 `dytt`、`155m3u8`、`xlyun` 等后缀未处理
2. 前端 `VideoPlayer.tsx` 的 M3U8 检测只匹配固定后缀（`m3u8`、`ffm3u8`、`ckplayer`）

**解决**：
1. 后端 `play.py` 后缀归一化：所有 `*m3u8`、`*yun`、`360zy`、`dytt` → `ffm3u8`
2. 前端 VideoPlayer 放宽检测：`suffix.endsWith("m3u8") || suffix.endsWith("yun")`

```python
# play.py
for i, e in enumerate(episodes):
    suffix_lower = e.suffix.lower()
    if suffix_lower.endswith("m3u8") or suffix_lower.endswith("yun"):
        episodes[i] = replace(e, suffix="ffm3u8")
    elif suffix_lower == "360zy":
        episodes[i] = replace(e, suffix="ffm3u8")
```

```typescript
// VideoPlayer.tsx
const isM3u8 =
  suffixLower.endsWith("m3u8") ||
  suffixLower.endsWith("yun") ||
  urlLower.endsWith(".m3u8") ||
  urlLower.includes(".m3u8?");
```

**教训**：
- 站点后缀命名没有统一规范，不能假设只有已知后缀存在
- 用 `.endsWith()` 匹配模式比白名单枚举更鲁棒
- 后端和前端的格式检测逻辑必须保持一致，否则会出现"后端返回了但前端不认识"的情况

---

## 28. ffmpeg 是可选依赖

**说明**：
m3u8 下载完成后，后端会尝试把 `.ts` 片段合并为 MP4。优先使用 `ffmpeg -f concat -safe 0 -i concat.txt -c copy output.mp4`，如果 ffmpeg 未安装、不在 PATH 中或执行失败，则自动降级为**按顺序直接拼接 `.ts` 文件字节**。

**影响**：
- 有 ffmpeg：合并更稳，能处理多数标准/非标准 MPEG-TS 流
- 无 ffmpeg：仅对编码参数完全一致的 TS 片段有效；若片段间编码不同，拼出的 MP4 可能无法播放

**结论**：
## 29. 删除站点后聚合中间表又被全量重建

**症状**：
站点删除日志已经显示 `site_delete_completed`，但几秒后 `aggregator.py` 又打印 `开始重建聚合中间表...`，执行了一次全量重建。

**原因**：
1. `site_deleter.py` 直接调用 `refresh_aggregated_view(...affected_norm_titles=...)` 做增量刷新，但它没有更新 `AppConfig` 里的 `aggregated_cache_computed_at` 时间戳。
2. 刮削器 `crawler._refresh_aggregated_cache()` 是周期性触发的聚合刷新入口，内部有 60 秒防抖。它会检查 `aggregated_cache_computed_at`：如果时间戳比较旧，且当前 `_pending_norm_titles` 为空，就会调用 `refresh_aggregated_view(affected_norm_titles=None)`，这等同于**全量重建**。
3. 站点删除后，第 2 步刚好满足条件，于是 crawler 又把已经刷新好的聚合表全量重建了一遍。

**解决**：
`crawler._refresh_aggregated_cache()` 在消费 pending 集合后，如果没有任何待刷新的 `norm_title`，直接返回，不再触发全量重建。全量重建只保留给显式调用（如 `main.py` 启动时表为空、或手动清理缓存后）。

```python
to_refresh = self._pending_norm_titles
self._pending_norm_titles = set()
if not to_refresh:
    return

ok = await refresh_aggregated_view(db, affected_norm_titles=to_refresh)
```

**教训**：
增量刷新入口不要把 "无增量" 默认降级为全量重建，否则任何一次空 pending 都会触发昂贵重建。全量重建必须是显式决策。

---

## 30. 模型/类型漏导入 —— 运行时 NameError 潜伏 + 坏类型注解

**症状**：
ruff 静态检查报出两处 `F821 Undefined name`，但服务平时运行正常：
- `app/api/videos.py:495` 使用 `AggregatedSource`，全文件却从未导入它。
- `app/services/downloader.py:57,981` 函数签名用 `AsyncSession` 做类型注解，却未导入。

**原因**：
1. `videos.py` 的 `select(AggregatedSource...)` 只在 `site_id is not None` 分支执行 —— 这是个不常走的路径，平时测不到，但只要触发就 **`NameError` 崩溃**。模型 `AggregatedSource` 真实存在于 `models.py:259`，纯属 `from app.models import (...)` 导入块漏写。
2. `downloader.py` 文件头有 `from __future__ import annotations`，注解被延迟为字符串、不在运行时求值，所以漏导入 `AsyncSession` 平时不报错；但类型检查器解析注解时就会失败，IDE/类型提示是坏的。

**解决**：
两处都补齐导入即可：
- `videos.py` models 导入块加入 `AggregatedSource`。
- `downloader.py` 加 `from sqlalchemy.ext.asyncio import AsyncSession`。

**教训**：
- `from __future__ import annotations` 会掩盖注解里的漏导入，运行时不炸不代表正确。
- 冷门分支（`if x is not None:` 这类）的 `NameError` 靠手测很难发现，**静态检查（ruff `--select F`）是唯一可靠的早期拦截**。项目无 CI lint 时，重构后手动跑一次 `ruff check app --select F` 成本极低，能直接抓出这类潜伏问题。

---

## 31. 首页下拉到底回弹 / 重复视频 —— 预聚合分页 offset 与扫描窗口步长不匹配

**症状**：Ctrl+F5 冷加载后，首页下拉到底自动回弹到顶部，连续 4 次，第 5 次才稳。Console 同时刷出大量 `Encountered two children with the same key`（如 `后门-1960`、`黑江与江间-2026`），警告均发生在 `fetchNextPage` 调用栈内。

**排查过程**：先怀疑前端虚拟列表 `useWindowVirtualizer` 缺 `scrollMargin`（容器 `offsetTop=990` 未传给虚拟器）。加临时日志复现后发现：滚动过程本身平滑、`scrollY` 顺利到达 `maxScroll`，**没有**在滚动中回弹；duplicate-key 警告才是真凶，且全部发生在到底触发 `fetchNextPage` 之后。`scrollMargin` 缺失只造成行定位偏差，不引发回弹。

**根因**：`backend/app/api/videos.py` 的 `_query_aggregated_cache` 中，扫描窗口放大 5 倍用于分类禁用过滤缓冲（`limit(per_page*5)`），但 `offset` 只按 `per_page` 步进：
```python
offset = (page - 1) * per_page          # 步长 per_page
query.limit(per_page * 5).offset(offset) # 窗口宽 per_page*5
```
相邻页 `[offset, offset+5*per_page)` 重叠 `4*per_page` 条 → 第 2 页重发第 1 页大部分项 → 前端 `pages.flat()` 出现重复 key。重复数据导致 React 重挂节点 + 文档高度抖动 → 浏览器把 scrollY 钳回顶部 = 回弹。重复堆叠很快逼近内存封顶 `MAX_INFINITE_ITEMS` 或 offset 越界返回空页 → `getNextPageParam` 返回 undefined → 不再 fetch → 第 5 次不再回弹。

**第一次修复（后被证明不完整）**：`e37110a` 让 offset 与扫描窗口同步步进，并去掉输出截断。这消除了当时的页间重叠，却把只输出 `per_page` 条与跳过 `scan_window` 行组合在一起，造成翻页跳空。

**后续纠正**：
- `3ac8715`（2026-11-08）把 offset 改回按输出条数步进，并补三页互斥且并集完整的测试。
- `e5462cd`（2026-11-16）发现无来源聚合行仍会在 Python 侧被整条丢弃，再次造成页间重叠；改为在 SQL 中用 `EXISTS` 排除孤儿行。

**当前规则**：不要再单独套用某个 offset 公式。分页必须同时验证「跨页不重复、联合不遗漏、顺序稳定、末页可终止」，并覆盖二次过滤与超过一个扫描窗口的数据。孤儿行等数据问题另用 `backend/scripts/audit_aggregated.py` 检查。

**教训**：
- 反向修复说明前一次验收的不变量不完整，必须补齐相反方向的症状，而不是只改回旧公式。
- "下拉回弹"未必是滚动/虚拟列表 bug。先用日志确认回弹发生的**时机**（滚动中 vs fetch 后），再定位——本例真凶是数据层重复，不是渲染层。
- React 的 `duplicate key` 警告是数据重复的强信号，出现在 `fetchNextPage` 栈里即指向分页接口跨页返回重复；测试中也不能把它当噪音忽略。

---

## 32. 进播放页白屏崩溃 —— React #300：早期 return 后还有 useEffect

**症状**：生产构建（`npm run build` + FastAPI 静态托管）下，点击视频进播放页时整页崩溃，显示 react-router 兜底页 `Unexpected Application Error!`，错误 `Minified React error #300`。开发模式（`npm run dev`）不复现。栈帧全在压缩后的 `react-vendor`（`nu`/`oa`/`Cd`...），看不出组件。

**排查过程**：先解码 #300 = "Rendered fewer hooks than expected. This may be caused by an accidental early return statement."（两次渲染 hook 数不一致）。排除多份 React 实例（`npm ls react` 全 deduped 18.3.1）。逐一审 Player 依赖链（`Player.tsx`/`useFullscreen`/`VideoPlayer`/`useIsMobile`/`App`/`router`）hooks 均规范，未中。卡点是**生产构建默认无 sourcemap**，minified 栈帧无法还原。临时给 `vite.config.ts` 加 `build.sourcemap: true` 重新构建，浏览器 Console 栈帧立刻点名 `PosterImage.tsx:94`（`handleError` 里 `setCurrentIndex`）。

**根因**：`PosterImage.tsx` 在 hooks 中间夹了**早期 return**——`if (candidates.length === 0 || currentIndex >= candidates.length) return placeholder` 之后还有一个 `useEffect`（检查 `img.complete`）。正常路径渲染 9 个 hook；当所有候选封面加载失败（生产环境外链封面 `dytt-img.com`/`ddmf.net` 大量 `ERR_CONNECTION_TIMED_OUT`），`handleError` 把 `currentIndex` 自增到 `>= candidates.length`，重渲染命中早期 return，只跑了 8 个 hook → 比上次少 1 个 → #300。dev 不崩是因加载时序/缓存不同，没稳定走到候选耗尽这条路径。

**解决**：把早期 return 之后的 `useEffect`（连同它依赖的 `src`/`handleLoad`/`handleError`）整体上移到早期 return **之前**，保证所有 hook 每次渲染都无条件、同序执行。effect 内部已有 `if (img && img.complete && ...)` 防护，早期 return 场景下 `imgRef` 为 null 自然跳过，行为不变。

**教训**：
- **hooks 必须全部在任何 `return` 之前无条件调用**。条件渲染的早期 return 只能放在所有 hook 之后；需要条件逻辑就放进 effect 内部，不要把 hook 留在 return 下方。
- **这类 bug 常只在生产暴露**：触发它需要走到某条罕见渲染路径（本例是封面全部失败），dev 下时序不同往往碰不到。
- **定位 minified React 报错的第一步是拿 sourcemap**：临时 `build.sourcemap: true` 重新构建，浏览器即可还原到真实文件行号——比逐文件盲读 hooks 高效得多。诊断完记得还原该临时配置。
- 外链封面失败是常态（资源站图床不稳），任何"按候选列表逐个 fallback"的组件都要确保 fallback 耗尽时不破坏 hook 顺序。

---

## 33. 修复 ResizeObserver 兜底后首页又白屏：收藏状态接口 422 + Toast 渲染对象

**症状**：修复 VirtualGrid 的 ResizeObserver 兜底后，首页能加载出内容，但立刻白屏。控制台先报 `GET /api/favorites/status?title=...&year= 422 (Unprocessable Content)`，随后是 `Minified React error #31: Objects are not valid as a React child`。

**原因（两层）**：
1. `VideoCard` 调用 `/api/favorites/status` 时把 `year` 传成了空字符串（`year=`）。后端 `year: int | None` 无法解析空字符串，返回 422。
2. 422 响应体是 `{detail: [{type, loc, msg, input}]}`，`api/client.ts` 直接拿 `data.detail` 当字符串传给 `toastError`，结果 Toast 组件尝试渲染一个数组/对象，触发 React #31 错误，整棵树被卸载。

**解决**：
- `frontend/src/api/favorites.ts`：`year` 为 `null`/`undefined` 时直接省略该查询参数，不传 `year=`。
- `frontend/src/api/client.ts`：错误处理中对 `data.detail` 做类型判断，非字符串时降级为 `JSON.stringify(data.detail || data)`，避免 Toast 渲染对象。

```ts
const detail =
  typeof data.detail === "string"
    ? data.detail
    : data.msg || JSON.stringify(data.detail || data);
const err = new ApiError(resp.status, detail || `${resp.status} error`);
```

**教训**：
- 可选查询参数为 `null` 时，前端应**省略参数**而不是传空字符串，否则 FastAPI 会按声明类型解析失败。
- 错误提示文案永远不要假设后端 `detail` 一定是字符串；结构化校验错误会直接让 UI 崩溃。

---

## 34. start-dev.ps1 报 UnexpectedAttribute / 无法运行

**症状**：运行 `.​start-dev.ps1 -Detach` 报错 `UnexpectedAttribute`，或脚本启动时提示属性表达式无效。

**原因**：
1. PowerShell 的 `[CmdletBinding()]` / `param()` 块之前不能出现可执行语句；`start-dev.ps1` 原先把 `[Console]::OutputEncoding = ...` 放在了文件最开头，导致解析失败。
2. 修复位置时写成了 `[System.Text.Encoding]::Encoding::UTF8`，多了一个 `Encoding`，会抛出运行时错误。

**解决**：
- 将 `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8` 放在 `param()` 块之后。
- 修正表达式为 `[System.Text.Encoding]::UTF8`。

```powershell
[CmdletBinding()]
param(
    [switch]$Detach
)

[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
```

**教训**：
- PowerShell 脚本中 `param()` 必须是第一个非注释标记；任何可执行语句（包括属性赋值）都必须在它之后。
- 复制类型表达式时注意核对限定符，多余的 `::Encoding` 会产生非终止错误，仍应清理。

---

## 35. 分类设置 SiteTabs 滚轮无法横向滚动 + 主题色硬编码

**症状**：
1. 鼠标悬停在「设置 → 分类设置」的站点标签栏上，用滚轮无法滚动查看后面的站点。
2. 在绯红主题下，分类映射的「已映射」边框/标签仍显示绿色，与主题不协调。

**原因**：
1. 标签栏是 `overflow-x: auto` 且隐藏了滚动条；浏览器默认不会把垂直滚轮事件转换为横向滚动。
2. 之前的实现直接写死了 `rgba(52, 211, 153, …)`（绿）和 `rgba(239, 68, 68, …)`（红），没有使用主题 CSS 变量。

**解决**：
- 在 `SiteTabs` 容器上监听 `onWheel`：
  ```tsx
  onWheel={(e) => {
    const el = e.currentTarget;
    if (el.scrollWidth <= el.clientWidth) return;
    const atLeft = el.scrollLeft <= 0;
    const atRight = el.scrollLeft >= el.scrollWidth - el.clientWidth - 1;
    if ((e.deltaY > 0 && !atRight) || (e.deltaY < 0 && !atLeft)) {
      el.scrollLeft += e.deltaY;
      e.preventDefault();
    }
  }}
  ```
  到达边界后把事件还给页面，不影响页面纵向滚动。
- 分类设置的全部样式迁移到 `frontend/src/components/category-settings/CategorySettings.css`，颜色统一使用 `var(--primary)` / `var(--danger)` / `var(--primary-dim)` / `var(--danger-dim)`，适配 `:root`（深黑影院绿）与 `[data-theme="crimson"]`（绯红）两套主题。

**教训**：
- 横向滚动容器必须显式处理滚轮事件，否则用户只能拖拽或按 Shift 滚轮。
- 项目同时存在两套主题，任何新增 UI 都应使用语义 CSS 变量，禁止硬编码绿/红色值。

---

## 36. 整站「请求超时」其实是事件循环被 ssl 建上下文冻结

**症状**：详情弹窗转圈 45 秒后提示「请求超时」；同一时间所有接口一起变慢，爬虫日志里还出现 `ConnectTimeout elapsed=46.63s`（远大于 8 秒超时）。重启后依旧。

**原因**：每次 `httpx.AsyncClient(...)` 都会调用 `ssl.create_default_context()`，这台 Windows 加载系统证书存储要 **8–45 秒**，期间事件循环被完全占住——所有定时器（包括 httpx 自己的超时）都无法触发，于是表现为「全部接口超时」。

**定位方法**：
- 加事件循环看门狗，发现 `event_loop_lag 44.8s` / `45.5s`；
- `DEBUG_LOOP_LAG=1` 启动后用 faulthandler 每 3 秒 dump 线程栈，主线程停在
  `ssl.create_default_context → httpx.create_ssl_context → AsyncClient.__init__ → resolver.resolve_share_page`。

**解决**：新增 `app/services/tls.py` 提供进程级共享 `SSLContext`，所有 httpx 客户端传
`verify=get_ssl_context()`；启动时 `await asyncio.to_thread(get_ssl_context)` 预热。

**教训**：接口超时不一定是网络；先看事件循环 lag。凡是「新建客户端」都会重建 TLS 上下文，必须共享。

---

## 37. 每个请求新建 httpx 客户端 = 每次都重新 TLS 握手

**症状**：同一采集站连续请求，单次 1.5 秒；爬虫一轮上百页就产生上百次握手、大量连接重置。

**原因**：`SourceClient.__init__` 里直接 `httpx.AsyncClient(...)`，没有连接复用。

**解决**：模块级客户端池，按 `(site_id, base_url, timeout)` 复用；`aclose()` 改为空操作，退出时统一
`close_shared_clients()`。

**效果**：同站连续请求 1565ms → 191ms。

**教训**：HTTP 客户端是「连接池」不是「一次请求」；交互路径更不能再叠加 3 次重试。

---

## 38. 45 万行取回 Python 循环，把事件循环卡了 4 秒

**症状**：打开「设置 → 分类」要等 4.7 秒；同时段看门狗记录 `event_loop_lag 3.5s`。

**原因**：`alias_usage()` 把 `aggregated_sources` 的 45.7 万行全部取回，在 Python 里循环去重计数。

**解决**：改成 SQL 聚合 `GROUP BY type_name + count(distinct site_id)`，数据库只返回约 130 行，再做归一化合并。

**效果**：冷请求 4730ms → 32ms。

**教训**：统计类逻辑先想 SQL；确实要在 Python 里算且数据量大时，用 `asyncio.to_thread` 或分批 `await sleep(0)` 让出循环。

---

## 39. 增量抓取没有页数上限，和前台请求抢资源

**症状**：单个站点一次增量能连续抓 100+ 页（日志 page 22 → 100），期间页面明显变慢。

**原因**：增量循环条件是「本页条数不足阈值才停」，站点历史页多时会一直翻。

**解决**：新增 `CRAWLER_INCREMENTAL_MAX_PAGES = 30`，超出后本轮结束、下一轮继续。

**教训**：后台任务必须有页数/批次/时长上限；对共享上游（采集站、数据库）的任务尤其如此。

---

## 40. 前端错误风暴：自动重试 + toast 堆叠

**症状**：后端一卡，右上角瞬间堆出十几条「请求超时，请检查后端服务是否响应」。

**原因**：详情请求默认 `retry: 1` + 客户端 30s 超时，一次失败变成两轮 30 秒等待；toast 没有去重和数量上限。

**解决**：详情 `retry: false`、超时 15s；toast 同消息 4 秒内只保留一条、最多同时 3 条。

**教训**：交互请求不要自动重试；错误提示要合并，否则一次故障会被放大成「满屏报错」。

---

## 41. 1–2 字搜索 pg_trgm 不生效

**症状**：搜两个字（如「职来」）要 1.3 秒，3 个字只要 16ms。

**原因**：pg_trgm 的 GIN 索引只对 ≥3 个字符的 `%kw%` 有效；2 字查询退化为全表顺序扫描。

**解决**（两步，第二步才根治）：

1. `len(kw) < 3` 时先走 `lower(title) LIKE 'kw%'`（`text_pattern_ops` 前缀索引），前缀无结果再回退子串——只能把 2 字中缀从 1350ms 降到 327ms，回退仍然是顺序扫。
2. 给标题建「字符加倍」表达式索引：索引 `regexp_replace(lower(title), '(.)', '\1\1', 'g')`，查询时把关键字也加倍（`白蛇` → `白白蛇蛇`）。4 个字符足够提取 trigram，GIN 索引重新可用，且对任意 2 字子串都成立。

**效果**：2 字中缀 276ms → 1ms（接口 348ms → 45ms）；索引 38MB，建一次 9s。

**教训**：索引是否生效取决于查询形态；trigram 的「3 字符下限」可以用等长变换绕过，只要变换对标题和关键字一致且函数 immutable。

---

## 42. 分类别名面板冷启 2 秒（GROUP BY 外排）

**症状**：打开分类设置面板，第一次要 ~2 秒，之后一分钟内都是几十毫秒（60s 统计缓存）。

**原因**：`alias_usage()` 对 `aggregated_sources` 做 `group by type_name, count(distinct site_id)`，45 万行没有可用索引 → Seq Scan + `external merge Disk: 12MB` 排序，单次 2.0s，且期间占着连接。

**解决**：加 `ix_aggregated_sources_type_name ON aggregated_sources (type_name, site_id)`，让 PG 走 index-only scan 并按索引顺序分组，省掉排序。

**效果**：1.99s → 0.26s（接口冷启 1.9s → 0.3s，热 32ms）。

**教训**：统计类 `GROUP BY` 也要看执行计划，`Sort Method: external merge` 就是要补覆盖索引的信号；补索引比在应用层加缓存更根本。

---

## 43. `ORDER BY (year IS NULL) ASC, year DESC` 用不上索引

**症状**：首页默认排序 55ms，切到「按年份」245ms，深度翻页也不变差——说明每次都在整表排序。

**原因**：`(year IS NULL) AS 表达式` 参与排序时，`(year, id)` 索引无法提供排序顺序，18 万行必须 Gather Merge + Sort。

**解决**：改写为等价的 `year DESC NULLS LAST, id DESC`，并建 `ix_aggregated_videos_year_desc ON aggregated_videos (year DESC NULLS LAST, id DESC)`。

**效果**：DB 136ms → 0.5ms（index-only scan），接口 245ms → 54ms。

**教训**：`ORDER BY` 里出现表达式（`IS NULL`、`COALESCE`、`CASE`）就等于放弃索引顺序；SQL 有等价写法（`NULLS LAST`）时要优先用它。

---

## 快速检索表

| 关键词 | 对应问题 |
|--------|---------|
| 端口、8000、10013 | #1 端口冲突 |
| 404、fetch-categories | #2 404 + #3 父分类 |
| 分类、0 条、total:0 | #3 父分类陷阱 |
| 中文、电影、t= | #4 360zy 中文名 |
| 代码改了没效果 | #6 进程未重启 |
| 动作片、返回不对 | #7 用错参数 |
| curl、JSON、解析 | #8 curl JSON |
| git、not a repo | #9 git init 位置 |
| 展开、第二行 | #10 按钮位置 |
| auto_disabled_at、no such column | #11 数据库列缺失 |
| SourceClient、SyntaxError、aclose | #12 async context manager 语法陷阱 |
| try/except、SyntaxError | #13 + #14 作用域/闭合错误 |
| netstat、找不到进程、拒绝访问 | #15 多进程残留 |
| 封面、poster、空白 | #16 VideoCard poster 策略 |
| feifan、不支持播放、格式 | #17 feifan 后缀解析差异 |
| 下载、卡顿、DB 事务 | #18 下载批量 commit |
| SSE、轮询、实时 | #19 SSE 替代轮询 |
| 首页刷新、数据变化、排序 | #20 首页排序抖动 |
| scalars、多列、AttributeError | #21 SQLAlchemy scalars 陷阱 |
| 5000、上限、分类不全 | #22 VideoCache 上限导致分类覆盖不全 |
| 全屏、横屏、夸克 | #23 夸克浏览器不支持 screen.orientation.lock |
| 模糊、画质、HLS | #24 HLS ABR 自动降码率 |
| database is locked、sqlite | #25 SQLite 并发锁（已 PG 化，仅作历史参考） |
| 首页、无响应、骨架屏 | #26 导航冻结（IndexedDB） |
| 不支持播放、格式、dytt | #27 新站点播放格式兼容 |
| ffmpeg、m3u8、合并 | #28 ffmpeg 是可选依赖 |
| 删除站点、重建、聚合 | #29 删除站点后聚合中间表又被全量重建 |
| NameError、F821、漏导入、annotations | #30 模型/类型漏导入 |
| 回弹、下拉到底、duplicate key、重复视频 | #31 预聚合分页 offset 错位 |
| React error #300、白屏、播放页崩溃、hooks、sourcemap | #32 早期 return 后还有 useEffect |
| start-dev、UnexpectedAttribute、CmdletBinding、PowerShell | #34 start-dev.ps1 解析错误 |
| 分类设置、SiteTabs、滚轮、横向滚动 | #35 横向滚动与主题变量 |
| CategorySettings、CSS 变量、绯红主题、主题色 | #35 横向滚动与主题变量 |
| 超时、整站卡住、ConnectTimeout、45 秒 | #36 事件循环被 ssl 建上下文冻结 |
| 采集站、连续请求、1.5 秒、握手 | #37 每请求新建 httpx 客户端 |
| 分类设置、4 秒、45 万行、event_loop_lag | #38 Python 大循环阻塞事件循环 |
| 增量、翻页、100 页、变慢 | #39 增量抓取无页数上限 |
| 满屏超时、toast 堆叠、重试 | #40 错误风暴：重试 + toast 堆叠 |
| 搜索、2 个字、1.3 秒、pg_trgm | #41 短词搜索索引失效 |
| 别名面板、2 秒、GROUP BY、external merge | #42 统计缺覆盖索引 |
| 按年份、排序、245ms、ORDER BY 表达式 | #43 表达式排序用不上索引 |
| 清理、超时、清除失败 | #44 同步长任务改后台 + 轮询 |
| ids、20、误删 | #45 第三方批量上限 |
| 重复卡片、空位、11 万 | #46 year 回填顺序 + 唯一索引 |
| 重建、30 分钟、mergejoin | #47 OR 条件退化成嵌套循环 |
| 重启、端口不监听、启动卡住 | #48 回填 N+1 |
| CDN、慢、403、并发 | #49 单连接限速 + UA 风控 |
| 唯一约束、增量聚合失败 | #50 改 upsert |
| 补全、失败、已补 0、跳过、403、Just a moment | #52 Cloudflare 人机校验被当成站点封禁 |
| 增量、列表、分类、百度云、403、重试放大 | #52 列表抓取被挑战时按分类硬试 |
| 删除中、卡住、全局操作锁、重复添加、URL 去重 | #53 站点 URL 判重与删除排队 |

---

## 51. 详情自动分析缓存命中后持续请求同一批

**症状**：打开详情后自动分批分析媒体信息，缓存逐渐覆盖第一批后，前端仍持续发送相同的分析请求。

**根因**：每批接口都从完整候选列表的前两个开始。第一批命中缓存后虽然被跳过，但响应仍按「总数 - 本批处理数」计算剩余量；下一批没有游标，仍收到相同候选，导致 `remaining` 永远不变。

**解决**：请求增加 `offset`，响应返回 `next_offset/total`；剩余数按全局游标计算，缓存命中也计入已处理。前端只从 `next_offset` 继续，若 `remaining > 0` 但游标未前进则立即停止；同视频同游标的在途请求共享，避免 StrictMode 重复挂载造成重复分析。

**验证**：覆盖三个来源跨两批、第一批缓存命中、游标不动即停、关闭详情不续跑和 StrictMode 在途共享；真实浏览器需确认请求最终结束，而不只检查推荐出现。

**教训**：自动续跑的分批任务必须同时验证「缓存命中、游标前进、最终结束」。只测第一批成功和推荐出现，会把持续请求藏在正常 UI 后面。

---

## 52. videolist 补全 3 秒「失败」、跳过 1.2 万条 —— `ids` 逗号被编码成 `%2C` 触发 Cloudflare

**症状**：在运维页「手动 / 启动 / 生命周期」点「videolist 补全」，无尽ME 的任务 2~3 秒就结束，红色「失败」，已补 0 · 跳过 12,851，任务记录里看不到任何原因。

**排查**：
1. 任务详情 `error` 只有 `site=无尽ME HTTP 403`。先以为 403 是站点封禁，但同一时刻手动请求该站单 id 返回 200、HTTP 头里是 Cloudflare 的 `Just a moment...` 挑战页，说明是 WAF 人机校验。
2. 对照「我们发出的 URL」和「能通的 URL」才找到真凶：`SourceClient` 用 httpx 的 `params=` 传参，httpx 默认把逗号编码成 `%2C`，实际请求是 `ids=100111%2C100153%2C...`；把它换成字面逗号 `ids=100111,100153,...`，同一秒内返回 200。A/B 各测两次：`%2C` 两次全 403，字面逗号两次全 200——**不是随机风控，是这条 WAF 规则针对 %2C**。
3. 因此旧的「一次 403 就熔断整站」不只是反应过度，而是把可修复的请求格式问题当成站点故障：12,851 条待补一次没试就全记 skipped。给挑战加 10/30/60 秒等待重试同样没用——请求格式不变，重试永远还是 403（实测等待 100 秒后仍被拦）。

**解决**：
- `SourceClient._get` 改为先 `urlencode(params, safe=",")` 再拼完整 URL，`ids` 的逗号保持字面量；`wd` 等中文参数仍正常百分号编码。这是根治。
- `SourceClient` 识别挑战页（`cf-mitigated: challenge`，或 HTML 里的 `Just a moment` / `cf_chl_opt`）→ 抛 `SourceChallengeError`（`SourceHttpError` 子类）；返回 JSON 的 403 仍按真封禁处理。补全遇到挑战按 `WAF_CHALLENGE_BACKOFF_SECONDS = (10, 30, 60)` 原地等待重试，连续 4 次仍不过才熔断，等待用 `_sleep_or_stop` 保证取消不用等满 60 秒。这是兜底，不是主修复。
- 提前返回前先 `_flush_details()` 落库已拿到的详情（顺带修掉原实现里「同一批已取到、遇 403 后整批丢弃」）；已补到数据再被熔断时整体状态为 `partial` 而不是 `failed`。
- 运维任务记录对已结束任务也展示 `job.error`，避免页面上只剩一个红「失败」。

**验证**：单元测试覆盖「挑战页 / `cf-mitigated` / JSON 403 / WAF 硬拦截」「ids 字面逗号且 `wd` 仍编码」「短时挑战重试成功」「持续挑战熔断」「有进度后熔断记 partial」「列表被抓时中止整轮」。真实补全：无尽ME 12,851 条待补 → 已补 12,812、失败 20、跳过 0，站点待补全归零；残留 20 条再补一次全部成功。

**影响面（同日按日志复盘）**：

- `%2C` 规则只命中了无尽ME：日志里 1,308 次 403 的 URL 全部含 `%2C`；其余 13 个站点各约 2 万次请求里 0 个 403。也就是说**所有站点都暴露在这条 bug 下**（补全、增量补详情、批量清理都走同一个 `SourceClient`），但只有配了这类 WAF 规则的站会真的失败。
- 日志还暴露了同一类信号的另一条路径：`ac=list` 被 Cloudflare 挑战。百度云资源 810 次、无尽资源 17 次、魔都资源 2 次，全部 `challenge=True`、与 `ids` 无关；百度云那次是**每个分类的第一页都被拦**（54 个分类 × 3 次重试 = 162 次请求/轮，约每分钟 42 次），风控越打越热，整轮永远补不回来。
- 第二条路径现在也按「站点级信号」处理：`_fetch_list_page` 遇到挑战先等一次（10 秒）再试，仍被拦就抛给 `run_incremental`，整站中止本轮并报「站点人机校验拦截（HTTP 403），本轮已中止」，等下一轮调度重试；不再按分类逐个硬试。

**教训**：
- 排查第三方 403 时，先把**我们实际发出的 URL** 打印出来和能通的 URL 逐字节对比。库的「智能编码」很容易改变协议里的分隔符语义。
- 403 不等于封禁，也不等于「等一会儿就好」。先分清是格式/风控触发的挑战页还是接口封禁；对挑战应退避重试，但重试不能替代找触发条件。
- 「一次修复」要顺着调用链看影响面：同一个 `SourceClient` 被补全、增量、清理共用，修的是共享出口，验证也要覆盖其它调用方。
- httpx 的网络异常 `str` 常为空（`ConnectTimeout` / `ReadError`），错误文案必须带上异常类型，否则站点面板只剩「失败：」，分不清超时、被重置还是域名不可达。
- 任何提前 `return` 之前都必须先落库已经拿到的数据。
- 前端只显示「失败」而不显示原因，用户只能看到 0 和跳过数；失败原因必须能在任务记录里直接看到。

---

## 53. 重复站点删不掉：URL 判重太弱 + 删除被全局锁拖死

**症状**：批量嗅探后又出现一个「🎬非凡资源」，明明库里已有「非凡资源」；点删除后卡片一直停在「删除中…」，重试很多次都删不掉。

**排查**：
1. 库里的两条记录：`http://api.ffzyapi.com/api.php/provide/vod/` 与 `https://api.ffzyapi.com/api.php/provide/vod`——同一接口，但 scheme、末尾斜杠不同。批量嗅探只比 `base_url.rstrip("/")` 原字符串，单站添加**根本没有判重**，所以都能加进去。
2. 删除卡住是另一回事：日志 `删除站点失败：全局操作锁被占用 site_id=27`。删除任务最多等全局操作锁 60 秒就放弃；当时 6 个新站点的全量刮削（`crawl.full`）正持锁跑着，可能持续几十分钟，于是每次点删除都在 60 秒后失败，卡片停在「删除中…」。日志里还有两条 `site_delete_started`——重复点击会起多个后台任务。

**解决**：
- 新增 `site_url_key()`：忽略 scheme、默认端口、末尾斜杠与主机大小写，判重用它；单站添加、批量嗅探、导入三处统一按它去重，添加重复地址直接 409 并指出已有站点名。
- 删除拆两条路径：**没有缓存/聚合数据的站点直接删**（不需要聚合刷新，不必等全局锁）；有数据的站点排队等锁，最多 15 分钟，每 10 秒通过 SSE 上报「等待其他任务结束：crawl.full」，不再用裸的「删除中…」。
- 同一站点删除任务在途时重复点击只执行一次（进程内 pending 集合）。
- 前端展示删除任务的实时 message（如「等待其他任务结束：crawl.full」），终态时清掉提示。

**验证**：9 条后端用例覆盖 URL 归一化、单站重复 409、批量嗅探跳过同地址不同 scheme、空站点持锁时仍能删除、有数据站点等锁失败上报阻塞者、重复点击只跑一次；前端补「删除排队提示」用例。

**教训**：
- 判重键要先归一化再比较，`rstrip("/")` 这种半成品归一化比没有更危险——它让人以为已经去重了。
- 后台任务不要「超时即失败」地抢全局锁：要么排队并说明在等谁，要么用不占全局锁的快速路径，否则用户只能反复点、界面永远停在中间态。
- 中间态文案必须来自任务本身（SSE message），前端硬编码的「删除中…」无法区分「正在删」和「在排队」。

**补充（同日）**：用户粘同一份 TVBox 配置仍感觉「没去重」，复查发现两件事——① 那次嗅探发生在修复前（日志 `batch_probe total=47 added=6`），修复后还没跑过；② 判重只比原字符串和完整名称，`🎬量子资源`（cj.lzcaiji.com）与已有 `量子资源`（cj.lziapi.com）这种「同品牌换域名」会漏。现在名称比较去掉 🎬/🔞/空格/标点（`site_name_key`），跳过时结果里写明「已存在：<站点名>」，同批内重复地址也只有真正入库的那条标 added。

---

## 54. 《伟大的长征》消失：全量重建中断留下 39.6 万孤儿视频

**症状**：搜索不到《伟大的长征》，但资源站和 `video_cache` 里都有这部片；聚合表 `aggregated_videos` 也有记录，`source_count=27`，搜索接口却返回空。

**排查**：

1. 直接查聚合表，视频行正常；查 `aggregated_sources`，这部片的来源行是 0。
2. 全库统计发现 399,418 条聚合视频只有 17,752 条来源，约 39.6 万条视频没有来源。列表/搜索要求至少一个启用来源，所以这些视频全部被过滤。
3. 日志显示 11 月 29–30 日全量重建多次被进程重启打断：`_rebuild_aggregated_tables_pg` 先 `commit` 视频，再写来源；重启落在两者之间时，视频保留、来源没有。
4. 启动逻辑只检查“聚合视频表是否为空”，不检查孤儿，所以重启后不会自愈。

**解决**：

- 全量重建的「清空 + 视频 + 来源」改为同一事务，只在来源写完后提交一次；失败整体回滚。
- 增量聚合同样去掉视频/来源的中间 `commit`，按受影响标题整批提交。
- 新增启动孤儿来源修复，补齐后校正 `source_count`。
- 清理删除 `video_cache` 时，与 `cleanup_recovery_titles` 恢复标记同事务写入；启动按标记重放聚合刷新，成功后才删标记。
- 增加 24 小时低频陈旧来源只读审计；只报告，不自动删除。
- 手工补齐当前 1,610,655 条来源，孤儿归零；《伟大的长征》恢复 27 个来源。

**验证**：后端 219 项、前端 118 项通过；`audit_aggregated.py` 所有指标为 0；真实重启后搜索《伟大的长征》正常；专项测试覆盖全量/增量回滚、清理标记和陈旧来源审计。

**教训**：

- 两阶段提交只保证每一步原子，不保证跨步骤一致；“视频先提交、来源后提交”本身就是不一致窗口。
- 启动自愈不能只判断“表是否为空”，还要有孤儿、陈旧来源等数据不变量检查。
- 长任务需要持久化恢复意图，不能把“待刷新标题”只放在内存里。
- 百万级中间表修复先跑只读审计确认范围，再小事务、分批或单事务修复；不要用“重建”掩盖数据损坏。

设计说明见 [聚合一致性与中断恢复](architecture/aggregation-recovery.md)。

---

## 55. 全局交互延迟：8 并发长尾不在 SQL，而在 ORM 行数、响应编码与请求内重建

**症状**：单用户接口正常（列表 74ms、分类概览 346ms），8 并发混合压测 p95 1.39s、max 1.69s；`health` 始终 80–190ms，无 `event_loop_lag`，说明不是事件循环冻结。

**排查**：

1. `EXPLAIN ANALYZE` 列表主查询 1.7ms，但服务端日志显示每个列表请求内部耗时 0.4–0.9s。
2. 单接口 8 并发吞吐仅 10.7 rps；Python 进程总 CPU 只有 0.56 核，说明大量时间在等数据库或做 CPU 工作，不是网络层。
3. `cProfile` 显示每请求约 53ms 花在 `selectinload`：扫描窗口固定为 `per_page×5`，为 100 行视频预加载来源对象，最终只输出 20 条。
4. 响应编码是第二热点：未声明 `response_model` 的接口走 `jsonable_encoder`，列表 6.2ms、403KB 远程分类响应更慢。
5. 隐藏集合投影重建原本在请求内执行；改为后台后，冷启动/配置变更期间会 fail-open 泄漏禁用内容。

**解决**：

- 列表扫描窗口改为自适应：默认 `per_page`，二次过滤欠填时才放大到 5 倍。
- 列表/首页/远程分类改用原生序列化（`model_dump_json` / `json.dumps` + `Response`），列表编码 6.2ms → 0.5ms。
- 隐藏投影不新鲜时按事实内联过滤（fail-closed）；列表/详情/推荐严格过滤，计数接口在已有旧投影时读表，避免过渡期 2s 尖峰。
- 详情分享解析共享客户端，进程内并发上限 4；下载删除移入 `asyncio.to_thread`，批量集数上限 500。
- 分类概览 6 条 SQL 合并为 1 条。

**验证**：单用户 p95 全部 < 290ms（列表 74→40ms、远程分类 153→74ms、分类概览 346→258ms）；8 并发整体 p50 620→436ms、吞吐翻倍。**8 并发合成负载 p95 仍约 1.1–1.4s**，剩余为数据库/CPU 型重查询，属于容量问题而非代码阻塞。

**教训**：

- “SQL 很快”不代表接口很快：ORM 预加载行数、Pydantic 编码、请求内后台重建都可能占大头，先用 `cProfile` 与 `pg_stat_activity` 分清 CPU 与 I/O。
- 分页窗口不要为“可能的过滤”固定放大 5 倍；没有过滤的路径应按需取数。
- 大响应不要依赖通用编码器；返回 `Response` 前确认生命周期钩子与 `response_model` 不再生效。
- 把重建移出请求路径时，必须同时决定“投影未就绪时读什么”，否则会以可见性错误换延迟。

---

## 56. 详情显示“暂无可用源信息”：请求失败被当成了没有源

**症状**：首页/搜索的「007之八爪女 Octopussy」卡片有 1 个来源，点开后却显示“暂无可用源信息”，选源播放和下载都不可用；后端数据与资源站均正常，重新打开往往又恢复。

**排查**：

1. 数据库：该视频来自猫眼资源（`site_id=25`，`original_id=130956`），`video_cache.has_detail=true` 且有完整 m3u8 播放串。
2. 手工请求 `/api/videos/detail`：200、68ms、返回 1 个来源 1 集，数据无缺失。
3. 前端：`DetailContent` 只有 `!isLoading && detail.length === 0` 一个分支，请求失败、超时、`enabled=false` 全部落到“暂无可用源信息”；`useDetailQuery` 只暴露 `data/isLoading`，`retry:false` 且无手动重试。
4. `useDetailQuery` 的 `enabled` 要求 `sources.length > 0`，但后端本来支持 `sources` 为空时按 `title+year` 回退 `VideoCache`；收藏页、直开详情等入口因此永远不请求。
5. 后端只在 `failed_sources` 里给失败原因，前端完全没用；全失败时还返回 502，与“空数组”语义混在一起。

**解决**：

- `useDetailQuery` 暴露 `isError/error/refetch`，`enabled` 放宽为标题非空；queryKey 加入来源指纹。
- 桌面与移动端详情拆分四态：加载中 / 有来源 / 失败（原因+重试）/ 成功后为空；部分来源失败时保留可用来源并单独提示。
- 后端把失败原因归一化为中文（请求超时、站点不可达、详情为空、播放串解析失败等），逐源记录 warning 日志，统一返回 200 + `failed_sources`。
- 播放器集数加载失败/空数组不再永久“加载中…”，显示明确状态并可重试；来源面板失败也可重试。
- `?detail=1` 丢失 state 时显示“详情入口已失效”，不再静默空白；选源空态文案改为“来源信息未加载或暂无来源，请关闭后重试”。

**验证**：后端 249 项、前端 143 项通过；浏览器注入 500 后显示「源信息加载失败 + 原因 + 重试」，恢复网络点重试立即回到完整详情。

**教训**：

- “没有数据”不能由“请求失败”推断；空态与错误态必须是两个分支，错误态要带原因和重试。
- 查询 hook 不暴露 `isError/refetch` 时，所有消费方只能把失败渲染成空，移动端和播放器会重复踩同一个坑。
- `enabled` 条件不要把“参数为空”当成“不该请求”，先确认后端是否已有回退能力。
- 后端失败原因要可读并落日志；只把原始异常塞进响应，前端既看不懂也不敢展示。
