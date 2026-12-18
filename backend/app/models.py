from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import ARRAY, Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, LargeBinary, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    type_annotation_map = {
        dict: JSON,
        list: JSON,
    }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SystemCategory(Base):
    __tablename__ = "system_categories"
    __table_args__ = (
        Index("ix_system_categories_parent", "parent_id"),
        UniqueConstraint("parent_id", "name", name="uix_system_category_parent_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    parent_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("system_categories.id"), nullable=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    sort: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# 小类名全局唯一：分类投影使用 category_id，旧 API 仍允许按名称过滤。
Index(
    "uix_system_category_small_name",
    SystemCategory.name,
    unique=True,
    postgresql_where=SystemCategory.parent_id.isnot(None),
)


class Site(Base):
    __tablename__ = "sites"
    __table_args__ = (Index("ix_sites_enabled_sort", "enabled", "sort"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    uid: Mapped[str] = mapped_column(
        String(36),
        unique=True,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
        server_default=text("gen_random_uuid()::text"),
    )
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    base_url: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    categories: Mapped[Optional[list[dict]]] = mapped_column(JSON, nullable=True)
    auto_disabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class SiteProbeLog(Base):
    """站点探测日志：记录每次健康探测的结果。"""

    __tablename__ = "site_probe_logs"
    __table_args__ = (
        Index("ix_site_probe_logs_site_id", "site_id"),
        Index("ix_site_probe_logs_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    ok: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    response_time_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class SiteCategoryMapping(Base):
    __tablename__ = "site_category_mappings"
    __table_args__ = (
        UniqueConstraint("site_id", "remote_id", name="uix_site_remote_id"),
        Index("ix_site_category_mappings_site_id", "site_id"),
        Index("ix_site_category_mappings_system_name", "system_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    remote_id: Mapped[str] = mapped_column(String, nullable=False)
    remote_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    system_name: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class CategoryAlias(Base):
    """远程分类名 → 系统分类（全局生效）。

    替代按站点的 SiteCategoryMapping：远程类名跨站高度重复（实测 98 个名字 vs
    805 条站点映射），按名字配一次即可，新站点命中即自动生效。
    """

    __tablename__ = "category_aliases"

    # 归一化后的类名（去空白、全半角/大小写折叠），作为主键
    name_key: Mapped[str] = mapped_column(String, primary_key=True)
    system_name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    # 归一化前实际出现过的写法，SQL 按 type_name 过滤时要用
    raw_names: Mapped[Optional[list[str]]] = mapped_column(
        ARRAY(String), nullable=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # auto = 规则/多数票推断，manual = 用户确认
    source: Mapped[str] = mapped_column(String, default="auto", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class SiteCategoryOverride(Base):
    """站点级例外：同名类名在某站点语义不同时才需要（预计个位数）。"""

    __tablename__ = "site_category_overrides"
    __table_args__ = (
        UniqueConstraint("site_id", "name_key", name="uix_site_override_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    name_key: Mapped[str] = mapped_column(String, nullable=False)
    system_name: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class SiteRemoteCategory(Base):
    """站点远程分类快照（手动挂载页的左侧树来源）。

    只存子分类；父分类仅作为分组信息保存在 parent_name / parent_remote_id。
    刷新时 upsert 并更新 last_seen_at；本轮未返回的行保留，供「已挂载但站点
    已不返回」的标记使用。
    """

    __tablename__ = "site_remote_categories"
    __table_args__ = (
        UniqueConstraint("site_id", "remote_id", name="uix_site_remote_category"),
        Index("ix_site_remote_categories_site", "site_id"),
        Index("ix_site_remote_categories_site_seen", "site_id", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    remote_id: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    parent_remote_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    parent_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    sort: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    source_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class SiteCategoryLink(Base):
    """站点远程分类 → 系统小类的唯一挂载关系。

    一个 (site_id, remote_id) 只能挂到一个小类；一个小类可以挂多个站点的
    多个远程分类。删除小类时由外键级联删除，视频级分类在同一事务里直接置空。
    """

    __tablename__ = "site_category_links"
    __table_args__ = (
        UniqueConstraint("site_id", "remote_id", name="uix_site_category_link"),
        UniqueConstraint("remote_category_id", name="uix_site_category_link_remote"),
        Index("ix_site_category_links_site", "site_id"),
        Index("ix_site_category_links_category", "system_category_id"),
        Index("ix_site_category_links_remote_category", "remote_category_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    remote_id: Mapped[str] = mapped_column(String, nullable=False)
    remote_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    remote_category_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("site_remote_categories.id", ondelete="CASCADE"),
        nullable=True,
    )
    system_category_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("system_categories.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class CategoryLinkJob(Base):
    """后端分类挂载队列：HTTP 只入队，工作协程串行执行并定向重算视频。"""
    __tablename__ = "category_link_jobs"
    __table_args__ = (
        Index("ix_category_link_jobs_state_created", "state", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    label: Mapped[str] = mapped_column(String, nullable=False, default="")
    items: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    state: Mapped[str] = mapped_column(String, default="queued", nullable=False)
    affected_videos: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class VideoCategory(Base):
    """稀疏视频分类投影：只保存已分类视频，未分类 = 没有行。

    分类改名只改 system_categories；删除分类由 FK 级联删除投影行。
    分类挂载只写这里，不再重写 aggregated_videos 宽表。
    """

    __tablename__ = "video_categories"
    __table_args__ = (
        Index(
            "ix_video_categories_list",
            "category_id",
            "latest_updated_at",
            "video_id",
        ),
        Index(
            "ix_video_categories_list_desc",
            "category_id",
            text("latest_updated_at DESC NULLS LAST"),
            text("video_id DESC"),
        ),
    )

    video_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("aggregated_videos.id", ondelete="CASCADE"),
        primary_key=True,
    )
    category_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("system_categories.id", ondelete="CASCADE"),
        nullable=False,
    )
    latest_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )


class HiddenVideo(Base):
    """禁用站点唯一来源的视频物化集合，供列表/统计做 anti-join。"""

    __tablename__ = "hidden_videos"

    video_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("aggregated_videos.id", ondelete="CASCADE"),
        primary_key=True,
    )


class Favorite(Base):
    __tablename__ = "favorites"
    __table_args__ = (UniqueConstraint("title", "year", name="uix_favorite_title_year"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("aggregated_videos.id", ondelete="CASCADE"), nullable=True
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    poster_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    sources: Mapped[Optional[list[dict]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class PlayProgress(Base):
    __tablename__ = "play_progress"
    __table_args__ = (
        # year 可为 NULL，普通唯一约束对 NULL 不生效（NULL 互不相等），
        # 无年份的片会反复插入新行；必须用 NULLS NOT DISTINCT（PG 15+）。
        Index(
            "uix_progress_title_year",
            "title",
            "year",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_progress_updated_at", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("aggregated_videos.id", ondelete="CASCADE"), nullable=True
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    source_site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    source_video_id: Mapped[str] = mapped_column(String, nullable=False)
    episode_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    episode_name: Mapped[str] = mapped_column(String, default="", nullable=False)
    position_seconds: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    duration_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow
    )


class PlaybackEvent(Base):
    __tablename__ = "playback_events"
    __table_args__ = (
        Index("ix_playback_events_source_created", "site_id", "original_id", "created_at"),
        Index("ix_playback_events_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    session_id: Mapped[str] = mapped_column(String, nullable=False)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    original_id: Mapped[str] = mapped_column(String, nullable=False)
    episode_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    first_frame_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class SourceMediaInfo(Base):
    """当前视频在某一来源、某一集上的真实媒体参数。"""

    __tablename__ = "source_media_info"

    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True
    )
    original_id: Mapped[str] = mapped_column(String, primary_key=True)
    episode_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    url_hash: Mapped[str] = mapped_column(String, default="", nullable=False)
    width: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    height: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    video_bitrate: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    codec: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    evidence: Mapped[str] = mapped_column(String, nullable=False)
    method: Mapped[str] = mapped_column(String, nullable=False)
    probe_ok: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class DownloadTask(Base):
    __tablename__ = "download_tasks"
    __table_args__ = (Index("ix_download_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("aggregated_videos.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    episode_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    episode_name: Mapped[str] = mapped_column(String, default="", nullable=False)
    source_site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    source_video_id: Mapped[str] = mapped_column(String, nullable=False)
    url: Mapped[str] = mapped_column(String, nullable=False)
    suffix: Mapped[str] = mapped_column(String, nullable=False)
    file_path: Mapped[str] = mapped_column(String, nullable=False)
    total_bytes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    downloaded_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_segments: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    downloaded_segments: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(
        String, default="queued", nullable=False, index=True
    )
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow
    )


class VideoCache(Base):
    __tablename__ = "video_cache"
    __table_args__ = (
        UniqueConstraint("site_id", "original_id", name="uix_video_cache"),
        Index("ix_video_cache_title_year", "title", "year"),
        Index("ix_video_cache_type", "site_id", "type_id"),
        Index("ix_video_cache_site_detail", "site_id", "has_detail"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_id: Mapped[int] = mapped_column(Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False)
    original_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    norm_title: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    poster_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    intro: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    area: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    actors: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    director: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    play_url_raw: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_updated_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    cached_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    type_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    type_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    remarks: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    play_from: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    has_detail: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    tags: Mapped[Optional[list[str]]] = mapped_column(ARRAY(Text), nullable=True)
    # 最近一次补全尝试的失败原因；仅 has_detail=False 时有意义。
    # 用于把“上游失败”和“尚未补全”分开统计。
    detail_error: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    detail_failed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    search_vector: Mapped[Optional[TSVECTOR]] = mapped_column(TSVECTOR, nullable=True)


class AggregatedVideo(Base):
    """物化视图映射（只读）。

    对应物化视图 mv_aggregated_videos，由 SQL 脚本创建和维护。
    保留兼容历史数据；新查询优先使用 AggregatedVideoV3 表。
    """

    __tablename__ = "mv_aggregated_videos"
    __table_args__ = {"info": {"is_view": True}}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    poster_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    sources: Mapped[list[dict]] = mapped_column(JSON, default=list)
    types: Mapped[Optional[list[str]]] = mapped_column(ARRAY(String), nullable=True)
    latest_updated_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)


class CleanupCandidate(Base):
    """清除失效资源时的「待确认」记录。

    资源站一次没返回某个 id 可能是站点抖动，也可能是真的下架了；这里记下缺失
    轮次，连续两轮都缺失才真删，避免把有效缓存误清掉。
    """

    __tablename__ = "cleanup_candidates"
    __table_args__ = (
        Index("ix_cleanup_candidates_site_id", "site_id"),
    )

    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True
    )
    original_id: Mapped[str] = mapped_column(String, primary_key=True)
    miss_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class CleanupRecoveryTitle(Base):
    """清理删除缓存后、聚合刷新前崩溃时的待刷新标题。

    与 video_cache 删除写在同一个事务里；启动时按这些标题做增量聚合，
    成功后清除。重复清理同一标题只保留一行。
    """

    __tablename__ = "cleanup_recovery_titles"

    norm_title: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow
    )


class AggregatedDirtyTitle(Base):
    """聚合待办：写入 video_cache 的任务在同一事务里登记受影响的 norm_title。

    由唯一的聚合 worker 消费；刷新被阻塞/重启时记录仍留在表里，可重放。
    """

    __tablename__ = "aggregated_dirty_titles"

    norm_title: Mapped[str] = mapped_column(String, primary_key=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )


class SiteCrawlState(Base):
    """每站点一行的抓取进度（替代 AppConfig 里的全局 crawler_state JSON）。"""

    __tablename__ = "site_crawl_states"

    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_full_crawl: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_incremental: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_vod_time: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    categories: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )


class SiteMaintenanceState(Base):
    """每站点一行的维护调度计划（健康检测 / 更新检测到期时间）。"""

    __tablename__ = "site_maintenance_states"

    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True
    )
    next_health_at: Mapped[Optional[float]] = mapped_column(
        Float, nullable=True, index=True
    )
    next_check_at: Mapped[Optional[float]] = mapped_column(
        Float, nullable=True, index=True
    )
    interval: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    miss_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_check_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )


class PendingCrawlSite(Base):
    """增量抓取持久队列：每站点最多一行，检测到更新就入队。

    worker 用 claimed_at 认领，处理完删除；崩溃遗留超过
    CRAWLER_QUEUE_CLAIM_STALE_SECONDS 后可被重新认领。
    """

    __tablename__ = "pending_crawl_sites"

    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True
    )
    enqueued_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False, index=True
    )
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    claimed_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    not_before: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)


class AggregatedVideoV3(Base):
    """聚合视频中间表 v3（替代物化视图，PostgreSQL 下使用）。"""
    __tablename__ = "aggregated_videos"
    __table_args__ = (
        Index(
            "ix_aggregated_videos_updated_id",
            text("latest_updated_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    poster_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    norm_title: Mapped[str] = mapped_column(String, nullable=False, index=True)
    latest_updated_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    cached_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    sources_rel: Mapped[list["AggregatedSource"]] = relationship(
        "AggregatedSource", back_populates="video", lazy="selectin", cascade="all, delete-orphan"
    )


class AggregatedSource(Base):
    """聚合视频来源中间表。"""

    __tablename__ = "aggregated_sources"
    __table_args__ = (
        UniqueConstraint(
            "aggregated_video_id", "site_id", "original_id",
            name="uix_aggregated_source",
        ),
        Index("ix_aggregated_sources_site_id", "site_id"),
        Index("ix_aggregated_sources_type_id", "site_id", "type_id"),
        Index("ix_aggregated_sources_remote_category", "remote_category_id", "aggregated_video_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    aggregated_video_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("aggregated_videos.id", ondelete="CASCADE"), nullable=False
    )
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    original_id: Mapped[str] = mapped_column(String, nullable=False)
    site_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    type_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    type_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    remote_category_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("site_remote_categories.id", ondelete="SET NULL"),
        nullable=True,
    )
    remarks: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    updated_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    video: Mapped["AggregatedVideoV3"] = relationship("AggregatedVideoV3", back_populates="sources_rel")


class RecommendedVideo(Base):
    """预计算推荐视频中间表（替代 mv_recommended_videos 物化视图）。

    aggregated_video_id 指回 aggregated_videos.id，给前端提供稳定的卡片 key
    （标题+年份在数据重复时会让 React key 冲突）。不建外键：聚合行被清理后
    只留下悬空 id 不影响展示，下次重建会整体刷新。
    """

    __tablename__ = "recommended_videos"
    __table_args__ = (Index("ix_recommended_parent", "parent_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    aggregated_video_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    poster_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    latest_updated_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    sources: Mapped[list[dict]] = mapped_column(JSON, default=list)
    parent_name: Mapped[str] = mapped_column(String, nullable=False)
    rn: Mapped[int] = mapped_column(Integer, nullable=False)


class VideoExternalId(Base):
    """聚合影片与外部元数据站点的匹配结果（当前只有 TMDB）。

    只增不改：不覆盖 aggregated_videos / video_cache 的任何字段。
    work_key = norm_title + '|' + year（无年份为空）是稳定作品键：增量聚合
    会删除并重建 aggregated_videos 行、id 会变，只有 (标题, 年份) 不变。
    """

    __tablename__ = "video_external_ids"
    __table_args__ = (
        UniqueConstraint("provider", "work_key", name="uix_video_external_work"),
        Index("ix_video_external_lookup", "provider", "external_id"),
        Index("ix_video_external_video", "video_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    work_key: Mapped[str] = mapped_column(String, nullable=False)
    external_id: Mapped[str] = mapped_column(String(32), nullable=False)
    media_type: Mapped[str] = mapped_column(String(8), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    match_method: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    matched_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class VideoMetaExternal(Base):
    """外部站点补全后的规范元数据（不参与现有列表/详情返回）。"""

    __tablename__ = "video_meta_external"
    __table_args__ = (
        UniqueConstraint("provider", "work_key", name="uix_video_meta_work"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    work_key: Mapped[str] = mapped_column(String, nullable=False)
    external_id: Mapped[str] = mapped_column(String(32), nullable=False)
    media_type: Mapped[str] = mapped_column(String(8), nullable=False)
    title_zh: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    original_title: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    intro: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    genres: Mapped[Optional[list[str]]] = mapped_column(ARRAY(String), nullable=True)
    keywords: Mapped[Optional[list[str]]] = mapped_column(ARRAY(String), nullable=True)
    collection_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    collection_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    poster_path: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    popularity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    cast_ids: Mapped[Optional[list[str]]] = mapped_column(ARRAY(Text), nullable=True)
    cast_names: Mapped[Optional[list[str]]] = mapped_column(ARRAY(Text), nullable=True)
    director_ids: Mapped[Optional[list[str]]] = mapped_column(ARRAY(Text), nullable=True)
    director_names: Mapped[Optional[list[str]]] = mapped_column(ARRAY(Text), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class VideoEmbedding(Base):
    """TMDB 作品的本地语义检索向量（派生数据，可随时删除重建）。

    以 TMDB 作品（external_id + media_type）为主键，而不是会随聚合重建
    变化的 aggregated_videos.id。work_key 保存当前代表版本的稳定键，搜索
    命中后再通过它解析到聚合卡片；解析失败的悬空行会被同步任务清理。
    """

    __tablename__ = "video_embeddings"
    __table_args__ = (
        Index("ix_video_embeddings_work_key", "work_key"),
        Index("ix_video_embeddings_updated_at", "updated_at"),
    )

    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    media_type: Mapped[str] = mapped_column(String(8), primary_key=True)
    work_key: Mapped[str] = mapped_column(String(512), nullable=False)
    dim: Mapped[int] = mapped_column(Integer, nullable=False)
    vector: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class VideoEnrichmentMiss(Base):
    """补全未命中/跳过的记录：用于运维统计与后续重试，不参与展示。"""

    __tablename__ = "video_enrichment_misses"
    __table_args__ = (
        UniqueConstraint("provider", "work_key", name="uix_enrichment_miss_work"),
        Index("ix_enrichment_miss_reason", "reason"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    work_key: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reason: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    last_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class MaintenanceJob(Base):
    """统一维护任务：刮削 / videolist 补全 / 缓存清理等长任务的持久化状态。

    单进程个人部署，协调器（services/maintenance.py）进程内调度，DB 行是
    恢复与历史依据：重启时 queued/running 遗留任务由 recover_interrupted
    标记为 interrupted。site_id 不建外键，站点删除后历史任务仍可查。
    """

    __tablename__ = "maintenance_jobs"
    __table_args__ = (
        Index("ix_maintenance_jobs_kind", "kind"),
        Index("ix_maintenance_jobs_state", "state"),
        Index("ix_maintenance_jobs_created_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)  # uuid4 hex
    kind: Mapped[str] = mapped_column(String, nullable=False)
    trigger: Mapped[str] = mapped_column(String, default="manual", nullable=False)
    state: Mapped[str] = mapped_column(String, default="queued", nullable=False)
    site_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    progress_completed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    progress_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    details: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class MaintenanceTask(Base):
    """维护 Job 下的站点级子任务。

    Job 负责用户可见的一次操作，Task 负责单个站点/阶段的执行状态。
    不建外键，保留站点删除后的历史；协调器重启时随 Job 一起展示。
    """

    __tablename__ = "maintenance_tasks"
    __table_args__ = (
        Index("ix_maintenance_tasks_job_id", "job_id"),
        Index("ix_maintenance_tasks_state", "state"),
        Index("ix_maintenance_tasks_site_id", "site_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)  # uuid4 hex
    job_id: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    site_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    site_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    state: Mapped[str] = mapped_column(String, default="queued", nullable=False)
    progress_completed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    progress_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    details: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AppConfig(Base):
    __tablename__ = "app_config"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow
    )


class SiteHealthCounter(Base):
    """站点健康计数器：持久化连续失败/成功计数，避免重启丢失。"""
    __tablename__ = "site_health_counters"
    __table_args__ = (
        Index("ix_site_health_counters_site_id", "site_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    failure_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    recovery_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow
    )
