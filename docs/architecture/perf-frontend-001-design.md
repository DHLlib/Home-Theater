# PERF-FRONTEND-001 前端性能优化方案

## 文档信息

| 字段 | 值 |
|---|---|
| 编号 | PERF-FRONTEND-001 |
| 状态 | 方案，待实施 |
| 目标 | 降低首屏请求数、消除卡片级 N+1、控制长列表 DOM、建立性能门禁 |
| 范围 | React 数据层、列表渲染、图片、网络取消、性能观测 |
| 非目标 | SSR/Next.js、微前端、引入全局状态库、重写设计系统 |

---

## 1. 当前基线

### 1.1 实测数据

在生产首页实际测量：

```text
API 请求总数：20
其中 /api/favorites/status：16
页面卡片数：16
页面分区数：2
```

16 张卡片 = 16 个收藏状态请求。  
当前只有 2 个有内容的分区；如果 10 个大类都有 8 条内容，按 `HOME_SECTION_LIMIT=8` 会变成 **80 个收藏请求**。

搜索页更严重：

- 每页 20 条
- 最多可加载 1000 条
- 每张桌面卡片一个收藏请求
- 当前 `videos.map(...)` 未虚拟化

### 1.2 构建基线

最近一次生产构建：

| 产物 | 原始 | gzip |
|---|---:|---:|
| 主入口 `index` | 213.79 KB | 65.78 KB |
| React vendor | 207.98 KB | 67.76 KB |
| UI vendor（framer-motion） | 128.78 KB | 42.35 KB |
| 全局 CSS | 59.61 KB | 10.67 KB |
| 播放器 vendor | 657.67 KB | 195.42 KB |

结论：

- 首屏 JS 约 **186 KB gzip**，可接受，不是当前主要瓶颈。
- 播放器 vendor 大，但只在播放器路由加载，属于合理懒加载。
- 真正的问题是 **请求放大、非虚拟化路径、重复分类拉取、卡片级开销和缺少性能门禁**。

---

## 2. 目标 SLO

### 2.1 请求预算

| 页面/场景 | 当前 | 目标 |
|---|---:|---:|
| 首页初始 API | 20 | **≤ 5** |
| 首页每张卡片的收藏请求 | 1 | **0** |
| 首页最坏收藏请求（10 分类 × 8 条） | 80 | **0** |
| 搜索页首屏 API | 1 + 20 收藏 | **≤ 5** |
| 分类页首屏 API | 1 + 20 收藏 | **≤ 5** |
| 分类/统计请求 | 2–3 次裸 fetch | **1 次共享 Query** |

### 2.2 渲染预算

| 指标 | 目标 |
|---|---:|
| 首页默认分区 DOM 卡片 | 保持现状，≤ 10 分区 × 8 |
| 搜索/分类页同时挂载卡片 | **≤ 40** |
| 移动端分类页同时挂载卡片 | **≤ 40** |
| 首屏 LCP（本机生产） | **< 2.5s** |
| INP | **< 200ms** |
| CLS | **< 0.1** |
| 首屏 JS gzip | **≤ 200 KB** |
| 新增性能回归 | 0 |

### 2.3 正确性目标

- 收藏状态在首页、搜索、详情、收藏页之间一致。
- 收藏操作乐观更新，不出现“点完还显示未收藏”。
- 分类新增/改名/删除后，相关 Query 缓存正确失效。
- 虚拟列表滚动位置、浏览器后退、无障碍焦点不退化。
- 首屏图片优先级不导致大量非首屏图片提前下载。

---

## 3. 核心原则

> **页面拥有数据，卡片只负责渲染。**

具体规则：

1. 列表项组件不得自己调用业务 API。
2. 同一类数据只允许一个 Query 入口。
3. 超过 40 个卡片的列表必须虚拟化或分批挂载。
4. 首屏图片可以 eager；非首屏一律 lazy。
5. 所有列表查询必须支持取消旧请求。
6. 每个性能优化都必须有可测量的请求数/DOM 数/LCP 证据。

---

## 4. 改动一：消灭收藏 N+1

### 4.1 现状

[VideoCard.tsx](../frontend/src/components/VideoCard.tsx) 内部：

```tsx
useEffect(() => {
  getFavoriteStatus(item.title, item.year).then(...)
}, [item.title, item.year]);
```

每张卡片一个请求。收藏状态也没有共享，多个位置同一部片可能不一致。

### 4.2 目标

- 列表页收藏请求：**0 个卡片级请求**
- 整个页面最多 **1 个收藏集合请求**
- 详情页复用同一份缓存
- toggle 后所有卡片同步更新

### 4.3 方案

现有后端已经有：

```text
GET /api/favorites
```

直接利用，不需要后端改动：

```ts
// api/favorites.ts
export const listFavorites = () => get<Favorite[]>("/api/favorites");
```

新增 `useFavoritesQuery`：

```ts
export function useFavoritesQuery() {
  return useQuery({
    queryKey: ["favorites"],
    queryFn: listFavorites,
    staleTime: 5 * 60 * 1000,
  });
}
```

新增 `FavoritesProvider` 或轻量 Context：

```tsx
const { data: favorites = [] } = useFavoritesQuery();
const keys = useMemo(
  () => new Set(favorites.map((f) => `${f.title}::${f.year ?? "null"}`)),
  [favorites]
);
```

`VideoCard` 不再请求，只从 Context 读：

```tsx
const favorited = useIsFavorite(item.title, item.year);
```

`toggleFavorite` 更新 Query 缓存：

```text
toggle 成功
  → 乐观更新 ["favorites"] 缓存
  → 同步收藏页
  → 失败回滚
```

### 4.4 数量上限兜底

单用户收藏量通常很小。如果未来超过 2,000 条：

- 增加 `POST /api/favorites/status/batch`，一次传最多 200 个 `(title, year)`；
- 或列表接口直接返回 `favorited` 字段；
- 前端按页批量请求，禁止回到每卡一次。

### 4.5 验收

- 首页 `getFavoriteStatus` 调用数：**0**
- 首页 `GET /api/favorites`：**1**
- 搜索页首屏收藏请求：**1**
- 收藏/取消收藏后列表所有同片卡片同步
- 收藏页仍正常工作

---

## 5. 改动二：统一分类数据

### 5.1 现状

- [Home.tsx](../frontend/src/pages/Home.tsx) 用 `useEffect + listSystemCategories()`
- [CategoryBar.tsx](../frontend/src/components/CategoryBar.tsx) 自己再拉 `listSystemCategories()` + `getCategoryStats()`
- [MobileHome.tsx](../frontend/src/mobile/pages/MobileHome.tsx) 用 `useQuery(["systemCategories"])`

同一份数据存在三条获取路径，缓存和刷新策略不一致。

### 5.2 目标

```text
useSystemCategoriesQuery()
useCategoryStatsQuery()
```

- 全站共享 queryKey
- 5 分钟缓存
- 分类设置变更后主动 invalidate
- `visibilitychange` 不再裸 fetch

### 5.3 实施

```ts
export function useSystemCategoriesQuery() {
  return useQuery({
    queryKey: ["systemCategories"],
    queryFn: listSystemCategories,
    staleTime: 5 * 60 * 1000,
  });
}

export function useCategoryStatsQuery() {
  return useQuery({
    queryKey: ["categoryStats"],
    queryFn: getCategoryStats,
    staleTime: 60 * 1000,
  });
}
```

替换：

- `Home` 的 `useEffect` → `useSystemCategoriesQuery`
- `CategoryBar` 的裸 fetch → 两个 Query
- `MobileHome` 保留 `useQuery`，改用共享 queryKey

分类设置页在新增/改名/删除后：

```ts
queryClient.invalidateQueries({ queryKey: ["systemCategories"] });
queryClient.invalidateQueries({ queryKey: ["categoryStats"] });
```

### 5.4 验收

- 首页分类请求：**1 次**
- 分类筛选页分类 + 统计请求：**≤ 2 次**
- 窗口重新可见不重复裸拉
- 分类修改后其他页面能看到更新

---

## 6. 改动三：长列表虚拟化

### 6.1 缺口

当前没有虚拟化的路径：

1. [Search.tsx](../frontend/src/pages/Search.tsx)：`videos.map`
2. [Home.tsx](../frontend/src/pages/Home.tsx) 的 URL 搜索模式：`videos.map`
3. [MobileHome.tsx](../frontend/src/mobile/pages/MobileHome.tsx) 的分类页：`allSection.map`
4. 首页默认分区不虚拟化，但最多 10 × 8，可暂不处理

### 6.2 方案

抽出可复用的 `InfiniteVirtualGrid`：

```text
useVideosInfinite
  + 现有 VirtualGrid
  + IntersectionObserver sentinel
  + 虚拟可见行
```

使用位置：

- Search 页：替换 `videos.map`
- Home 搜索模式：替换 `videos.map`
- Mobile 分类页：使用移动 minWidth（如 130）的虚拟网格
- 分类/全部视频：已有 `VirtualGrid`，保持

虚拟化后：

- 同时挂载卡片 ≤ 约 30–40
- 滚动仍然连续
- 分页 sentinel 继续工作
- 滚动位置恢复逻辑保留

### 6.3 验收

- 搜索页加载 1000 条时 DOM 视频卡 ≤ 40
- 移动端分类页加载 1000 条时 DOM 视频卡 ≤ 40
- 滚动位置、返回、加载更多不退化
- 键盘/tab 焦点不会跳到被回收的节点上

---

## 7. 改动四：图片优先级与封面缓存

### 7.1 首屏图片

当前所有卡片都：

```tsx
loading="lazy"
```

首屏第一排应该：

```tsx
priority
loading="eager"
fetchPriority="high"
```

实现：

- `PosterImage` 增加 `priority?: boolean`
- `VideoCard` 增加 `priority?: boolean`
- Home 分区把第一排/前 4–8 个设为 priority
- 搜索/分类虚拟列表只给首屏可见行 priority
- 其余保持 lazy

### 7.2 封面成功缓存

[PosterImage.tsx](../frontend/src/components/PosterImage.tsx) 每张卡都查一次 IndexedDB。  
加一层模块级内存 Map：

```ts
const posterMemory = new Map<string, string | null>();
```

- 先查内存
- 未命中再查 IndexedDB
- 成功后写入内存
- 按 TTL 或页面生命周期清理

这样同一封面在首页、搜索、详情之间复用不再反复打开 IndexedDB。

### 7.3 验收

- 首屏图片不再全部 lazy
- 非首屏图片不提前加载
- 同一封面 IndexedDB 查询次数显著下降
- LCP 不差于当前基线

---

## 8. 改动五：降低卡片级成本

### 8.1 `useIsMobile` 每卡订阅

[VideoCard.tsx](../frontend/src/components/VideoCard.tsx) 每个卡片调用 `useIsMobile()`，产生多次 matchMedia 订阅。

改为：

- 父列表传入 `isMobile`
- 或仅用 CSS 媒体查询控制 overlay
- 或使用一个全局布局 Context

### 8.2 framer-motion

- `layoutId` 共享元素动画保留在“卡片 → 详情”链路
- 列表页只对可见卡片启用
- 非必要分区（例如首页默认分区之间的重复封面）关闭 `sharedLayout`

### 8.3 验收

- 每页 matchMedia 订阅 ≤ 1
- 卡片组件不再包含 API 调用
- 滚动帧率不低于基线

---

## 9. 改动六：请求取消与缓存细化

### 9.1 现状

`useVideosInfinite` 的 queryFn 没有接收 `signal`，切换分类/搜索时旧请求继续跑。

### 9.2 方案

`client.ts` 的 `get/post` 接受外部 `signal`，与内部超时 controller 合并。

```ts
queryFn: async ({ pageParam = 1, signal }) => {
  return listVideos({ ...params, pg: pageParam }, signal);
}
```

同时：

- 搜索/分类切换使用 `placeholderData: keepPreviousData`，避免空白闪烁
- 取消的请求不弹 toast
- TanStack Query 的 `signal` 优先于自建 timeout

### 9.3 缓存策略

- 全局 `refetchOnWindowFocus: false`
- `crawlerStatus` 保留 10s 轮询
- 首页分区/分类/收藏各自设置 `staleTime`
- 设置页修改分类后主动 invalidate，而不是靠 focus 重拉

### 9.4 清理

[utils/cache.ts](../frontend/src/utils/cache.ts) 中的 `getCachedAggregated` / `setCachedAggregated` 目前没有调用方，属于死代码：

- 要么删除
- 要么明确接入首页缓存

不要保留“看起来有缓存、实际未使用”的层。

---

## 10. 改动七：性能观测与门禁

### 10.1 运行时指标

增加 web-vitals 采集（或原生 PerformanceObserver）：

- LCP
- INP
- CLS
- TTFB

开发环境打印，生产环境写入日志/控制台摘要；不引入第三方分析 SDK。

### 10.2 请求数断言

在测试或 Playwright 场景中记录：

- 首页初始 API 请求数
- `/api/favorites/status` 调用数
- 搜索页首屏 API 数
- DOM 视频卡数量

建议断言：

```text
home.apiRequests <= 5
home.favoriteStatusCalls === 0
search.apiRequests <= 5
search.mountedCards <= 40
mobileCategory.mountedCards <= 40
```

### 10.3 Bundle 预算

- 首屏 JS gzip ≤ 200 KB
- player chunk 保持 lazy
- 新增依赖必须说明体积
- 超过预算的 chunk 必须在 PR/提交说明中记录

### 10.4 性能脚本

建议增加：

```text
npm run perf:audit
npm run perf:lighthouse
```

- `perf:audit`：启动生产构建，跑首页/搜索页请求数和 DOM 断言
- `perf:lighthouse`：LCP/INP/CLS 报告
- 项目没有 CI，至少作为合并前手动门禁

---

## 11. 实施阶段

### Phase 0：基线

- 记录首页/搜索/分类页的请求数、DOM 数、LCP/INP/CLS
- 记录当前构建体积
- 建立测试脚本骨架

### Phase 1：数据层 P0

- `useFavoritesQuery` + Context
- `VideoCard` 移除 `getFavoriteStatus`
- `useSystemCategoriesQuery` / `useCategoryStatsQuery`
- 替换 Home/CategoryBar/MobileHome 裸 fetch
- 验收首页 API 20 → ≤ 5

### Phase 2：虚拟化 P1

- `InfiniteVirtualGrid`
- Search
- Home 搜索模式
- Mobile 分类页
- 验收 DOM ≤ 40

### Phase 3：图片与卡片 P1

- `priority` 首屏图片
- 封面内存缓存
- 移除每卡 `useIsMobile`
- framer-motion 收紧

### Phase 4：网络与缓存 P2

- signal 取消
- keepPreviousData
- refetchOnWindowFocus 策略
- 删除死缓存

### Phase 5：性能门禁

- web-vitals
- Playwright/请求数断言
- bundle 预算
- 合并前性能报告

---

## 12. 影响面

| 模块 | 影响 | 风险 |
|---|---|---|
| `VideoCard` | 移除 API 调用，收藏状态来自 Context | 中：收藏状态同步 |
| `favorites` API | 新增共享 Query；toggle 乐观更新 | 中 |
| `CategoryBar` / `Home` / `MobileHome` | 统一分类 Query | 中：缓存失效 |
| `Search` / Home 搜索 / Mobile 分类 | 虚拟化 | 中：滚动/焦点 |
| `PosterImage` / `VideoCard` | 图片优先级/内存缓存 | 低 |
| `client.ts` / `useVideosInfinite` | 请求取消 | 中 |
| 全局 QueryClient | focus/refetch 策略 | 低 |
| 测试/构建 | 新性能门禁 | 低 |

### 高风险点

1. **收藏缓存一致性**：列表、详情、收藏页必须共用同一 Query；toggle 后失效/乐观更新。
2. **分类缓存失效**：设置页增删改后必须主动 invalidate。
3. **虚拟化滚动恢复**：现有 `useScrollRestoration` 与 `VirtualGrid` 需要联调。
4. **首屏图片优先级过多**：只给首屏可见卡片，否则会拖慢网络。
5. **请求取消误报错**：取消不应触发 toast。

---

## 13. 验收指标

### P0

- 首页 API 请求：**20 → ≤ 5**
- 首页卡片收藏请求：**16 → 0**
- 最坏 80 张卡片收藏请求：**80 → 0**
- 分类数据请求：**2–3 → 1**
- 收藏/取消收藏全站状态一致

### P1

- 搜索页 1000 条结果时 DOM 卡片：**1000 → ≤ 40**
- 移动端分类页 1000 条结果时 DOM 卡片：**1000 → ≤ 40**
- 首屏图片优先加载，非首屏 lazy
- LCP/INP/CLS 不低于基线

### P2

- 分类/搜索切换无旧请求继续跑
- 窗口 focus 不再触发全站查询风暴
- 首屏 JS gzip ≤ 200 KB
- 性能脚本可在本地一键运行

---

## 14. 不做什么

- 不引入 Redux/Zustand：TanStack Query + Context 足够。
- 不引入 SSR/Next.js：当前是单用户 SPA，收益不足以抵消改造成本。
- 不做微前端。
- 不重写设计系统/视觉。
- 不为 16 张卡片的首页默认分区强行上复杂虚拟列表；优先解决搜索/分类/移动端。
- 不加 Service Worker/PWA；当前不是首屏瓶颈。
- 不把所有图片 eager；只给首屏。

---

## 15. 一句话

当前前端不是“包太大”，而是**列表项承担了数据请求**。  
先把收藏和分类改成页面级 Query，再把长列表虚拟化，最后补图片优先级和性能门禁；首屏请求可以从 **20 降到 4–5**，搜索/移动端 DOM 可以从 **上千降到几十**。
