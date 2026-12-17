"""视频目录查询与过滤（列表 / 搜索 / 分类解析 / 封面补全）。

集中存放 API 层可复用的查询逻辑；本模块不依赖 ``app.api``，也不处理
HTTP 请求对象、进程内缓存与缓存失效事件——那些留在 API 侧，由
``app.api.videos.common`` 负责适配。
"""
from __future__ import annotations

from sqlalchemy import (
    desc,
    exists,
    func,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.constants import AGGREGATION_RAW_LIMIT_MULTIPLIER
from app.models import (
    AggregatedSource,
    AggregatedVideoV3,
    HiddenVideo,
    Site,
    SiteCategoryLink,
    SystemCategory,
    VideoCache,
    VideoCategory,
)
from app.schemas import (
    AggregatedListResponse,
    AggregatedVideo,
    SourceRef,
)
from app.services.catalog.aggregator import (
    _aggregate_records,
)

# 伪分类名：视频级分类为空（没有任何来源命中别名）时使用
UNCATEGORIZED_CATEGORY = "未分类"


# ------------------------------------------------------------------
# 隐藏判定的事实条件
#
# 后台投影 hidden_videos 就绪时读表；投影不新鲜（冷启动、重建失败或刚
# 变更配置）时用下面这组条件按事实内联过滤，绝不 fail-open。内联条件只
# 作用于当前扫描窗口（分页上限 5×per_page），不会全表展开。
# ------------------------------------------------------------------

def hidden_keep_clauses(video_id_column):
    """返回「视频未被禁用站点/禁用分类隐藏」的 SQLAlchemy 条件。"""
    enabled_sites = select(Site.id).where(Site.enabled.is_(True))
    has_enabled_source = exists(
        select(AggregatedSource.id).where(
            AggregatedSource.aggregated_video_id == video_id_column,
            AggregatedSource.site_id.in_(enabled_sites),
        )
    )
    parent = aliased(SystemCategory)
    in_disabled_category = exists(
        select(VideoCategory.video_id)
        .join(SystemCategory, SystemCategory.id == VideoCategory.category_id)
        .outerjoin(parent, parent.id == SystemCategory.parent_id)
        .where(
            VideoCategory.video_id == video_id_column,
            or_(
                SystemCategory.enabled.is_(False),
                parent.enabled.is_(False),
            ),
        )
    )
    return has_enabled_source, ~in_disabled_category

# ------------------------------------------------------------------
# 字段过滤 + 分页常量（AC-023）
# ------------------------------------------------------------------

ALLOWED_FIELDS = {"id", "title", "year", "poster_url", "sources"}
MAX_PAGE_SIZE = 100
DEFAULT_DESKTOP_PAGE_SIZE = 20
DEFAULT_MOBILE_PAGE_SIZE = 12


# ------------------------------------------------------------------
# 分类过滤映射
# ------------------------------------------------------------------

async def load_category_filter_maps(db: AsyncSession) -> tuple[dict, dict, dict]:
    """加载系统分类和站点分类映射数据用于首页"全部"过滤。

    返回 (system_by_name, system_by_id, site_mappings)。
    纯查询，进程内缓存由调用方（API 层）负责。
    """
    # 系统分类
    result = await db.execute(select(SystemCategory))
    system_by_name: dict[str, dict] = {}
    system_by_id: dict[int, dict] = {}
    for c in result.scalars().all():
        info = {"id": c.id, "enabled": c.enabled, "parent_id": c.parent_id, "sort": c.sort}
        system_by_name[c.name] = info
        system_by_id[c.id] = info

    # 站点级禁用映射已随手动挂载方案退役；保留空映射兼容现有过滤函数。
    site_mappings: dict = {}

    return system_by_name, system_by_id, site_mappings


async def disabled_site_ids(db: AsyncSession) -> list[int]:
    """被禁用的站点 id（禁用即从分类/首页隐藏其内容）。"""
    result = await db.execute(select(Site.id).where(Site.enabled.is_(False)))
    return [row[0] for row in result.all()]


def video_has_enabled_source(
    sources: list[SourceRef],
    system_by_name: dict[str, dict],
    system_by_id: dict[int, dict],
    site_mappings: dict[int, dict[str, dict]],
) -> bool:
    """检查聚合视频是否至少有一个 source 映射到启用的分类。

    规则（保守策略——无法判断时保留）：
    1. source.type_id 为 None → 保留
    2. 该站点无此 remote_id 的映射 → 保留
    3. 映射 enabled=False → 过滤掉此 source
    4. 映射指向的系统分类不存在 → 保留
    5. 系统分类 enabled=False → 过滤掉此 source
    6. 系统分类的父分类 enabled=False → 过滤掉此 source
    7. 至少一个 source 保留 → 视频保留
    """
    for s in sources:
        type_id = getattr(s, "type_id", None)
        if type_id is None:
            return True

        mappings = site_mappings.get(s.site_id, {})
        mapping = mappings.get(str(type_id))
        if mapping is None:
            return True

        if mapping.get("enabled") is False:
            continue

        sys_cat = system_by_name.get(mapping.get("system_name", ""))
        if sys_cat is None:
            return True

        if sys_cat.get("enabled") is False:
            continue

        parent_id = sys_cat.get("parent_id")
        if parent_id is not None:
            parent = system_by_id.get(parent_id)
            if parent is not None and parent.get("enabled") is False:
                continue

        return True

    return False


# ------------------------------------------------------------------
# 字段过滤 + 封面补全
# ------------------------------------------------------------------

def filter_fields(items: list[dict], fields: str | None) -> list[dict]:
    """白名单字段过滤。fields 为逗号分隔字段名，非法字段静默忽略。
    无有效字段时返回完整字段（防御性处理）。"""
    if not fields:
        return items

    requested = {f.strip() for f in fields.split(",")}
    valid = requested & ALLOWED_FIELDS
    if not valid:
        return items

    return [{k: v for k, v in item.items() if k in valid} for item in items]


async def enrich_poster_urls(
    db: AsyncSession, items: list[AggregatedVideo]
) -> None:
    """为聚合结果补充多源封面 URL 列表，用于前端 fallback。"""
    if not items:
        return

    titles = list({item.title for item in items})
    result = await db.execute(
        select(VideoCache.title, VideoCache.poster_url).where(
            VideoCache.title.in_(titles),
            VideoCache.poster_url.isnot(None),
            VideoCache.poster_url != "",
        )
    )

    poster_map: dict[str, list[str]] = {}
    for title, poster_url in result.all():
        if title not in poster_map:
            poster_map[title] = []
        if poster_url not in poster_map[title]:
            poster_map[title].append(poster_url)

    for item in items:
        urls = poster_map.get(item.title, [])
        item.poster_urls = urls
        # 若主 poster_url 为空，取第一个可用 fallback
        if urls and not item.poster_url:
            item.poster_url = urls[0]


# ------------------------------------------------------------------
# 分类解析
# ------------------------------------------------------------------

async def resolve_system_category_names(
    db: AsyncSession, category: str, expand_children: bool = True
) -> set[str]:
    """系统分类名 → 启用的系统分类名集合（父分类自动展开子类）。"""
    target = {category}
    if expand_children:
        parent_id = (
            await db.execute(
                select(SystemCategory.id).where(
                    SystemCategory.name == category,
                    SystemCategory.parent_id.is_(None),
                )
            )
        ).scalar_one_or_none()
        if parent_id is not None:
            children = await db.execute(
                select(SystemCategory.name).where(
                    SystemCategory.parent_id == parent_id,
                    SystemCategory.enabled.is_(True),
                )
            )
            target |= {row[0] for row in children.all()}

    enabled_rows = await db.execute(
        select(SystemCategory.name).where(
            SystemCategory.name.in_(target),
            SystemCategory.enabled.is_(True),
        )
    )
    return {row[0] for row in enabled_rows.all()}


async def resolve_system_category_ids(
    db: AsyncSession, category: str, expand_children: bool = True
) -> set[int]:
    """系统分类名 → 启用的分类 ID 集合（父分类自动展开子类）。"""
    cat = (
        await db.execute(
            select(SystemCategory).where(SystemCategory.name == category).limit(1)
        )
    ).scalar_one_or_none()
    if cat is None:
        return set()
    ids = {cat.id} if cat.enabled else set()
    if expand_children and cat.parent_id is None:
        children = await db.execute(
            select(SystemCategory.id).where(
                SystemCategory.parent_id == cat.id,
                SystemCategory.enabled.is_(True),
            )
        )
        ids |= {row[0] for row in children.all()}
    return ids


async def resolve_remote_categories(
    db: AsyncSession, site: Site, category: str | None, expand_children: bool = True
) -> list[str | int]:
    """把系统分类名转回该站点已挂载的 remote_id 列表。"""
    if not category:
        return []
    target_names = {category}
    if expand_children:
        parent_result = await db.execute(
            select(SystemCategory.id).where(
                SystemCategory.name == category,
                SystemCategory.parent_id.is_(None),
            )
        )
        parent_id = parent_result.scalar_one_or_none()
        if parent_id is not None:
            child_result = await db.execute(
                select(SystemCategory.name).where(
                    SystemCategory.parent_id == parent_id,
                    SystemCategory.enabled.is_(True),
                )
            )
            target_names.update({row[0] for row in child_result.all()})

    rows = (
        await db.execute(
            select(SiteCategoryLink.remote_id)
            .join(
                SystemCategory,
                SystemCategory.id == SiteCategoryLink.system_category_id,
            )
            .where(
                SiteCategoryLink.site_id == site.id,
                SystemCategory.name.in_(target_names),
                SystemCategory.enabled.is_(True),
            )
        )
    ).all()
    return [row[0] for row in rows]


# ------------------------------------------------------------------
# 公共查询 + 聚合 + 分页
# ------------------------------------------------------------------

def normalize_sort(sort: str | None) -> str:
    return sort if sort in {"updated", "year"} else "updated"


async def query_and_aggregate(
    db: AsyncSession,
    filters: list[tuple[int, int | None]],
    wd: str | None,
    mode: str,
    pg: int | None = 1,
    per_page: int = DEFAULT_DESKTOP_PAGE_SIZE,
    sort: str = "updated",
) -> AggregatedListResponse:
    """Query VideoCache with filters/keyword, aggregate dedup, and paginate."""
    if not filters:
        return AggregatedListResponse(items=[], failed_sources=[])

    # 构建分类过滤集合，用于过滤 sources
    filter_set: set[tuple[int, int | None]] = set(filters)

    conditions = []
    for site_id, type_id in filters:
        if type_id is not None:
            conditions.append(
                (VideoCache.site_id == site_id) & (VideoCache.type_id == type_id)
            )
        else:
            conditions.append(VideoCache.site_id == site_id)

    query = select(VideoCache).where(or_(*conditions))
    if wd:
        keyword = wd.strip()
        # ILIKE 搜索：中文友好，无需 tsvector（避免 180 万条数据回填超时）
        query = query.where(VideoCache.title.ilike(f"%{keyword}%"))
    # 按指定字段排序：更新时间（默认）或年份；null 值自然排到最后。
    if sort == "year":
        query = query.order_by(
            VideoCache.year.is_(None).asc(),
            desc(VideoCache.year),
            desc(VideoCache.id),
        )
    else:
        query = query.order_by(desc(VideoCache.source_updated_at), desc(VideoCache.id))

    # 限制原始记录数，避免全表加载到内存做聚合。
    # 同一视频可能在多站点出现，放大后保证聚合后有足够结果。
    page = pg or 1
    raw_limit = per_page * AGGREGATION_RAW_LIMIT_MULTIPLIER
    raw_offset = (page - 1) * raw_limit
    query = query.limit(raw_limit).offset(raw_offset)

    result = await db.execute(query)
    records = result.scalars().all()

    # 聚合去重（含 year=None 回填）
    sorted_items = _aggregate_records(records)

    # 按请求字段做最终排序，保证同一聚合桶内多来源合并后的顺序正确。
    if sort == "year":
        ordered = [item for _, _, item, _ in sorted_items]
        aggregated = sorted(
            ordered,
            key=lambda item: (
                item["year"] is None,
                -(item["year"] or 0),
            ),
        )
    else:
        aggregated = [item for _, _, item, _ in sorted_items]

    # 分类过滤：只保留符合当前分类的 sources
    if filter_set and not wd:
        filtered_aggregated = []
        for item in aggregated:
            filtered_sources = [
                s for s in item["sources"]
                if (s["site_id"], s.get("type_id")) in filter_set
            ]
            if filtered_sources:
                item["sources"] = filtered_sources
                filtered_aggregated.append(item)
        aggregated = filtered_aggregated

    # 聚合后取前 per_page 条即可；原始记录的分页已在查询层面完成
    page_items = aggregated[:per_page]

    if mode == "source":
        raw_items = []
        for r in records[:per_page]:
            raw_items.append({
                "title": r.title,
                "year": r.year,
                "poster_url": r.poster_url,
                "sources": [{
                    "site_id": r.site_id,
                    "original_id": r.original_id,
                    "type": r.type_name,
                    "remarks": r.remarks,
                    "updated_at": r.source_updated_at,
                }],
            })
        response = AggregatedListResponse(
            items=[AggregatedVideo(**item) for item in raw_items],
            failed_sources=[],
        )
        await enrich_poster_urls(db, response.items)
        return response

    response = AggregatedListResponse(
        items=[AggregatedVideo(**item) for item in page_items],
        failed_sources=[],
    )
    await enrich_poster_urls(db, response.items)
    return response


# ------------------------------------------------------------------
# 预聚合表查询（关键词变换与索引对齐）
# ------------------------------------------------------------------

def like_escaped(value: str) -> str:
    """转义 LIKE 元字符，用户输入按字面匹配（\\ % _）。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def doubled_keyword(value: str) -> str:
    """关键字「每字符重复两次」，与 doubled_title_column() 的标题变换对齐。"""
    return "".join(ch * 2 for ch in value.lower())


def doubled_title_column():
    """标题「每字符重复两次」表达式，配合 trigram 索引服务 2 字子串搜索。

    必须与 main.py 的 ix_aggregated_videos_title_doubled_trgm 索引表达式一致。
    """
    return func.regexp_replace(
        func.lower(AggregatedVideoV3.title), "(.)", r"\1\1", "g"
    )


async def query_aggregated_cache(
    db: AsyncSession,
    pg: int | None = 1,
    per_page: int = DEFAULT_DESKTOP_PAGE_SIZE,
    site_id: int | None = None,
    sort: str = "updated",
    category: str | None = None,
    sites: list[Site] | None = None,
    keyword: str | None = None,
    substring: bool = False,
    *,
    category_filter: tuple[dict, dict, dict] | None = None,
    hidden: bool = False,
    hidden_inline: bool = False,
) -> AggregatedListResponse | None:
    """从中间表 aggregated_videos / aggregated_sources 读取预聚合缓存。

    分类过滤映射与隐藏集合由调用方（API 层缓存）准备好后传入；若表为空
    （首次启动未初始化），返回 None 让调用方 fallback。

    当 category 非空时，按各站点该分类的 (site_id, type_id) 过滤；所有站点都
    无该分类映射时返回空响应（非 None），避免误触发 fallback 到实时聚合路径。
    """
    try:
        system_by_name, system_by_id, site_mappings = category_filter or ({}, {}, {})

        base_query = select(AggregatedVideoV3)

        # 孤儿聚合行（aggregated_sources 里一条来源都没有）不进入列表：
        # 这种卡片打不开也播不了；更关键的是 Python 侧再丢弃它们会让分页窗口
        # 错位——窗口扫 100 行只输出 20 条，相邻页大面积返回重复视频，
        # 前端按 id 做 key 时冲突，表现为同一张卡重复、网格留空位。
        base_query = base_query.where(
            exists(
                select(AggregatedSource.id).where(
                    AggregatedSource.aggregated_video_id == AggregatedVideoV3.id
                )
            )
        )

        # 禁用站点/分类隐藏：投影新鲜时读表；否则按事实内联过滤（fail-closed）。
        if hidden_inline:
            base_query = base_query.where(
                *hidden_keep_clauses(AggregatedVideoV3.id)
            )
        elif hidden:
            base_query = base_query.where(
                ~exists(
                    select(HiddenVideo.video_id).where(
                        HiddenVideo.video_id == AggregatedVideoV3.id
                    )
                )
            )

        if site_id is not None:
            subq = (
                select(AggregatedSource.aggregated_video_id)
                .where(AggregatedSource.site_id == site_id)
                .subquery()
            )
            base_query = base_query.where(AggregatedVideoV3.id.in_(subq))

        # 分类过滤：新投影 video_categories；未分类 = 投影中没有行。
        if category:
            if category == UNCATEGORIZED_CATEGORY:
                base_query = base_query.where(
                    ~exists(
                        select(VideoCategory.video_id).where(
                            VideoCategory.video_id == AggregatedVideoV3.id
                        )
                    )
                )
            else:
                category_ids = await resolve_system_category_ids(db, category)
                if not category_ids:
                    return AggregatedListResponse(items=[], failed_sources=[])
                base_query = base_query.join(
                    VideoCategory,
                    VideoCategory.video_id == AggregatedVideoV3.id,
                ).where(VideoCategory.category_id.in_(category_ids))

        kw = keyword.strip() if keyword else ""
        if kw:
            if len(kw) < 3 and not substring:
                # pg_trgm 只对 3 字以上生效；1–2 字改用前缀匹配，走 lower(title)
                # 的 text_pattern_ops 索引，避免全表扫描（321ms → 毫秒级）
                base_query = base_query.where(
                    func.lower(AggregatedVideoV3.title).like(
                        f"{like_escaped(kw.lower())}%"
                    )
                )
            elif len(kw) < 3:
                # 2 字子串：pg_trgm 从 2 字模式里提取不出 trigram，直接 ILIKE 会退化成
                # 18 万行顺序扫描（实测 276ms，冷缓存 1.2s）。这里改走「字符加倍」表达式
                # 索引：标题与关键字都把每个字符重复一次（'白蛇' → '白白蛇蛇'），
                # 4 个字符足以提取 trigram，GIN 索引可用（实测 1ms）。
                # 表达式必须与 main.py 建索引时完全一致，否则用不上索引。
                doubled = doubled_keyword(kw)
                base_query = base_query.where(
                    doubled_title_column().like(f"%{like_escaped(doubled)}%")
                )
            else:
                base_query = base_query.where(
                    AggregatedVideoV3.title.ilike(f"%{like_escaped(kw)}%")
                )

        page = pg or 1
        # 继承既有分页语义：offset 按「输出条数」步进。
        offset = (page - 1) * per_page
        max_window = per_page * 5

        # 窗口自适应：常见路径没有会被丢弃的行（站点映射已退役、孤儿行已在
        # SQL 排除），先只取 per_page 条，避免为 5 倍行数加载 ORM 来源对象
        # （实测 8 并发下每请求约 50ms 的纯 Python 开销）。若确实因二次过滤
        # 欠填，再逐步放大到原来的 5 倍窗口。
        scan_window = per_page
        while True:
            if sort == "year":
                # 必须写成 `year DESC NULLS LAST`，不能写 `(year IS NULL) ASC, year DESC`：
                # 后者是个表达式，用不上 (year DESC NULLS LAST, id DESC) 索引，18 万行
                # 要整表排序（实测 136ms）；改写后走 index-only scan，0.5ms。
                order_by = [
                    AggregatedVideoV3.year.desc().nullslast(),
                    desc(AggregatedVideoV3.id),
                ]
            elif category and category != UNCATEGORIZED_CATEGORY:
                # 与分类投影索引保持一致；否则 PostgreSQL 会用主表 updated 索引
                # 扫描并逐行探测投影，分类页会慢一个数量级。
                order_by = [
                    VideoCategory.latest_updated_at.desc().nullslast(),
                    desc(AggregatedVideoV3.id),
                ]
            else:
                order_by = [
                    desc(AggregatedVideoV3.latest_updated_at),
                    desc(AggregatedVideoV3.id),
                ]

            result = await db.execute(
                base_query.order_by(*order_by)
                .limit(scan_window)
                .offset(offset)
                .options(selectinload(AggregatedVideoV3.sources_rel))
            )
            rows = result.scalars().all()

            # 首次取不到行：第 1 页等价于聚合表没有匹配；越界页才需要探测
            # 是否存在任意行，以保留原来空表返回 None（实时 fallback）的语义。
            if not rows and scan_window == per_page:
                if page == 1:
                    if category:
                        return AggregatedListResponse(items=[], failed_sources=[])
                    return None
                if not category:
                    probe = await db.execute(
                        base_query.with_only_columns(AggregatedVideoV3.id).limit(1)
                    )
                    if probe.first() is None:
                        return None

            # 构建分类过滤集合（已退役：视频级分类直接过滤，来源全部保留）
            items = []
            for r in rows:
                sources = [
                    SourceRef(
                        site_id=s.site_id,
                        site_name=s.site_name,
                        original_id=s.original_id,
                        type=s.type_name,
                        type_id=s.type_id,
                        category=None,
                        remarks=s.remarks,
                        updated_at=s.updated_at,
                    )
                    for s in r.sources_rel
                ]

                # AC-031: 分类禁用过滤——所有 source 都被禁用时整体过滤
                if not video_has_enabled_source(
                    sources, system_by_name, system_by_id, site_mappings
                ):
                    continue

                # site_id 已在 SQL 层过滤，这里做双重保险
                if site_id is not None:
                    sources = filter_sources_by_site_id(sources, site_id)

                # 过滤后无来源则跳过
                if not sources:
                    continue

                items.append(
                    AggregatedVideo(
                        id=r.id,
                        title=r.title,
                        year=r.year,
                        poster_url=r.poster_url,
                        sources=sources,
                        source_count=len(sources),
                    )
                )
                if len(items) >= per_page:
                    break

            if (
                len(items) >= per_page
                or len(rows) < scan_window
                or scan_window >= max_window
            ):
                break
            scan_window = min(scan_window * 2, max_window)

        response = AggregatedListResponse(items=items, failed_sources=[])
        await enrich_poster_urls(db, response.items)
        return response
    except Exception:
        # 表未初始化或异常时 fallback
        return None


# ------------------------------------------------------------------
# JSONB sources 按 site_id 过滤
# ------------------------------------------------------------------

def filter_sources_by_site_id(
    sources: list[SourceRef], site_id: int | None
) -> list[SourceRef]:
    """Python 端按 site_id 过滤 sources（双重保险）。"""
    if site_id is None:
        return sources
    return [s for s in sources if s.site_id == site_id]
