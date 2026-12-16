from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.constants import DOWNLOAD_BATCH_MAX_EPISODES, PLAYBACK_EVENT_BATCH_LIMIT


class Episode(BaseModel):
    ep_name: str
    url: str
    suffix: str
    index: int
    # 播放前探测结果：True=可达，False=线路不通，None=未探测（本地代理/超出探测预算）
    reachable: bool | None = None


class PlaybackMediaIn(BaseModel):
    url: str = Field(..., min_length=1, max_length=4096)
    width: int = Field(..., ge=1, le=16384)
    height: int = Field(..., ge=1, le=16384)
    video_bitrate: int | None = Field(default=None, ge=1, le=1_000_000_000)
    codec: str | None = Field(default=None, max_length=64)


class PlaybackEventIn(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=64)
    session_id: str = Field(..., min_length=1, max_length=64)
    site_id: int
    original_id: str = Field(..., min_length=1, max_length=255)
    episode_index: int = Field(..., ge=0)
    event_type: Literal["attempt", "first_frame", "stall", "fatal_error", "ended"]
    first_frame_ms: int | None = Field(default=None, ge=0, le=300000)
    error: str | None = Field(default=None, max_length=500)
    media: PlaybackMediaIn | None = None


class PlaybackEventBatch(BaseModel):
    events: list[PlaybackEventIn] = Field(
        ..., min_length=1, max_length=PLAYBACK_EVENT_BATCH_LIMIT
    )


class SourceRef(BaseModel):
    site_id: int
    site_name: str | None = None
    original_id: str
    type: str | None = None
    type_id: int | None = None
    category: str | None = None
    remarks: str | None = None
    updated_at: str | None = None


class AggregatedVideo(BaseModel):
    id: int | None = None
    title: str
    year: int | None = None
    poster_url: str | None = None
    poster_urls: list[str] | None = None
    sources: list[SourceRef]
    source_count: int = 1


class AggregatedListResponse(BaseModel):
    items: list[AggregatedVideo]
    failed_sources: list[dict] = Field(default_factory=list)


class HomeSection(BaseModel):
    category: str
    items: list[AggregatedVideo]


class HomeSectionsResponse(BaseModel):
    sections: list[HomeSection]


class SourceDetail(BaseModel):
    site_id: int
    site_name: str | None = None
    original_id: str
    title: str
    year: int | None = None
    poster_url: str | None = None
    intro: str | None = None
    area: str | None = None
    actors: str | None = None
    director: str | None = None
    type_name: str | None = None
    episodes: list[Episode] = Field(default_factory=list)


class DetailRequest(BaseModel):
    title: str
    year: int | None = None
    sources: list[SourceRef]


class DetailResponse(BaseModel):
    title: str
    year: int | None = None
    sources: list[SourceDetail]
    # 视频级系统分类（聚合表算出来的），用于详情页展示「系统怎么归的类」
    system_category: str | None = None


class DownloadTaskCreate(BaseModel):
    site_id: int
    original_id: str
    episode_index: int
    episode_name: str
    url: str
    suffix: str
    title: str
    year: int | None = None


class DownloadBatchItem(BaseModel):
    episode_index: int
    episode_name: str
    url: str
    suffix: str


class DownloadBatchCreate(BaseModel):
    site_id: int
    original_id: str
    title: str
    year: int | None = None
    episodes: list[DownloadBatchItem] = Field(
        max_length=DOWNLOAD_BATCH_MAX_EPISODES
    )


class DownloadBatchResult(BaseModel):
    created: list[int] = Field(default_factory=list)
    skipped: list[int] = Field(default_factory=list)
    recreated: list[int] = Field(default_factory=list)


class DownloadTaskOut(BaseModel):
    id: int
    title: str
    episode_index: int
    episode_name: str
    source_site_id: int
    source_video_id: str
    url: str
    suffix: str
    file_path: str
    total_bytes: int | None
    downloaded_bytes: int
    total_segments: int | None
    downloaded_segments: int
    status: str
    error: str | None
    created_at: str | None = None
    updated_at: str | None = None


class PlayProgressIn(BaseModel):
    title: str
    year: int | None = None
    source_site_id: int
    source_video_id: str
    episode_index: int
    episode_name: str
    position_seconds: int
    duration_seconds: int | None = None


class PlayProgressOut(BaseModel):
    id: int
    title: str
    year: int | None = None
    source_site_id: int
    source_video_id: str
    episode_index: int
    episode_name: str
    position_seconds: int
    duration_seconds: int | None = None
    updated_at: str | None = None


class FavoriteIn(BaseModel):
    title: str
    year: int | None = None
    poster_url: str | None = None
    sources: list[SourceRef] = Field(default_factory=list)


class FavoriteOut(BaseModel):
    id: int
    title: str
    year: int | None = None
    poster_url: str | None = None
    sources: list[SourceRef] = Field(default_factory=list)
    created_at: str | None = None


class ProbeResult(BaseModel):
    ok: bool
    latency_ms: int | None = None
    error: str | None = None


class SiteProbeResult(BaseModel):
    site_id: int
    site_name: str
    url: str
    ok: bool
    latency_ms: int | None = None
    error: str | None = None


class SiteProbeLogEntry(BaseModel):
    id: int
    site_id: int
    ok: bool
    error: str | None = None
    latency_ms: int | None = None
    created_at: str | None = None


class SiteHealthOut(BaseModel):
    site_id: int
    site_name: str
    enabled: bool
    auto_disabled_at: str | None = None
    latest_probe: SiteProbeLogEntry | None = None
    recent_logs: list[SiteProbeLogEntry] = Field(default_factory=list)
    availability_24h: float = 0.0


class ProbeSitesBatchRequest(BaseModel):
    site_ids: list[int] | None = None


class CategoryMapping(BaseModel):
    remote_id: str
    name: str
    enabled: bool = True


class SiteCategoriesOut(BaseModel):
    site_id: int
    categories: list[CategoryMapping]


class SiteCategoriesUpdate(BaseModel):
    categories: list[CategoryMapping]


class FailedSource(BaseModel):
    site_id: int | None = None
    site_name: str | None = None
    error: str


class SiteCreate(BaseModel):
    name: str = Field(..., min_length=1)
    base_url: str = Field(..., min_length=1)
    enabled: bool = True
    sort: int = 0


class SitePatch(BaseModel):
    name: str | None = None
    base_url: str | None = None
    enabled: bool | None = None
    sort: int | None = None
    categories: list[dict] | None = None


class SiteExportMapping(BaseModel):
    remote_id: str
    remote_name: str | None = None
    system_name: str
    enabled: bool = True


class SiteExportSite(BaseModel):
    name: str
    base_url: str
    enabled: bool = True
    sort: int = 0
    categories: list[dict] | None = None
    mappings: list[SiteExportMapping] = []


class SiteExportOut(BaseModel):
    version: int = 1
    exported_at: str
    sites: list[SiteExportSite]


class SiteImportSite(BaseModel):
    name: str = Field(..., min_length=1)
    base_url: str = Field(..., min_length=1)
    enabled: bool = True
    sort: int = 0
    categories: list[dict] | None = None
    mappings: list[SiteExportMapping] = []


class SiteImportIn(BaseModel):
    sites: list[SiteImportSite]
    mode: str = "skip"  # skip | overwrite


class SiteImportResult(BaseModel):
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = []


class CrawlerLog(BaseModel):
    timestamp: str
    site_id: int
    site_name: str
    category: str
    page: int
    crawl_type: str
    items_count: int
    new_count: int
    update_count: int
    duration_ms: int


class CrawlerLogsResponse(BaseModel):
    logs: list[CrawlerLog]


class BatchCheckItem(BaseModel):
    name: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)


class BatchCheckResult(BaseModel):
    name: str
    url: str
    ok: bool
    latency_ms: int | None
    error: str | None
    exists: bool


class BatchCheckResponse(BaseModel):
    results: list[BatchCheckResult]


class BatchAddItem(BaseModel):
    name: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)


class BatchAddResult(BaseModel):
    name: str
    url: str
    ok: bool
    site_id: int | None = None
    error: str | None = None


class BatchAddResponse(BaseModel):
    added: int
    skipped: int
    results: list[BatchAddResult]


class SiteStat(BaseModel):
    site_id: int
    site_name: str
    enabled: bool = True
    count: int
    with_detail: int
    without_detail: int
    pending_detail: int = 0
    upstream_failed: int = 0


class HistoryPoint(BaseModel):
    """历史统计快照点"""
    ts: str
    total: int
    with_detail: int


class CrawlerStatsResponse(BaseModel):
    total: int
    by_site: list[SiteStat]
    with_detail: int
    without_detail: int
    pending_detail: int = 0
    upstream_failed: int = 0
    disabled_without_detail: int = 0
    aggregated_count: int
    last_updated_at: str | None = None
    history: list[HistoryPoint] = Field(default_factory=list)
    computed_at: str | None = None


class FillVideolistRequest(BaseModel):
    site_id: int | None = None


class FillSiteStatus(BaseModel):
    site_id: int
    site_name: str
    state: str  # pending/running/done/partial/blocked/failed
    missing: int = 0
    filled: int = 0
    failed: int = 0
    skipped: int = 0
    error: str | None = None


class FillStatus(BaseModel):
    state: str  # idle/running/done/partial/failed/interrupted
    current_site_id: int | None = None
    current_site_name: str | None = None
    completed_sites: int = 0
    total_sites: int = 0
    missing: int = 0
    filled: int = 0
    failed: int = 0
    skipped: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    sites: list[FillSiteStatus] = Field(default_factory=list)


class FillVideolistResponse(BaseModel):
    message: str
    site_id: int | None = None
    started: bool = False
    status: FillStatus = Field(default_factory=FillStatus)


# ===== 统一维护任务（MaintenanceJob）=====

MaintenanceKind = Literal[
    "crawl.full", "crawl.incremental", "detail.fill", "cache.cleanup",
    "aggregation.rebuild", "site.bootstrap", "site.discover"
]
MaintenanceState = Literal[
    "queued", "waiting", "running", "done", "partial", "failed",
    "skipped", "cancelled", "interrupted",
]
MaintenanceTrigger = Literal["manual", "scheduled", "startup", "lifecycle"]


class MaintenanceJobOut(BaseModel):
    id: str
    kind: str
    state: str
    trigger: str
    site_id: int | None = None
    cancel_requested: bool = False
    progress_completed: int = 0
    progress_total: int = 0
    details: dict = Field(default_factory=dict)
    error: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    # 重复提交时命中已有活动任务，返回该任务的快照并置 True
    deduplicated: bool | None = None
    # waiting 状态的可读原因；由 API 从 details/error 提取
    wait_reason: str | None = None
    # 等待队列中的位置（从 1 开始）；仅 waiting 任务有值
    queue_position: int | None = None


class MaintenanceTaskOut(BaseModel):
    id: str
    job_id: str
    kind: str
    site_id: int | None = None
    site_name: str | None = None
    state: str
    progress_completed: int = 0
    progress_total: int = 0
    details: dict = Field(default_factory=dict)
    error: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


class MaintenanceJobCreate(BaseModel):
    site_id: int | None = None
    dry_run: bool = False
    speed: Literal["eco", "normal", "fast"] = "eco"


class SiteMaintenanceStatus(BaseModel):
    site_id: int
    site_name: str
    enabled: bool
    health: dict | None = None
    last_crawl_at: str | None = None
    total: int = 0
    with_detail: int = 0
    without_detail: int = 0
    pending_detail: int = 0
    upstream_failed: int = 0
    disabled_without_detail: int = 0
    next_check_at: str | None = None
    last_check_status: str | None = None
    active_job_ids: list[str] = Field(default_factory=list)


class MaintenanceQueueSummary(BaseModel):
    active: int = 0
    running: int = 0
    waiting: int = 0
    queued: int = 0


class MaintenanceChannelSummary(BaseModel):
    limit: int = 0
    active: int = 0
    waiting: int = 0
    active_labels: dict[str, int] = Field(default_factory=dict)
    waiting_by_priority: dict[str, int] = Field(default_factory=dict)


class MaintenanceOverview(BaseModel):
    sites: list[SiteMaintenanceStatus] = Field(default_factory=list)
    jobs: list[MaintenanceJobOut] = Field(default_factory=list)
    schedules: dict = Field(default_factory=dict)
    queue: MaintenanceQueueSummary = Field(default_factory=MaintenanceQueueSummary)
    channel: MaintenanceChannelSummary = Field(default_factory=MaintenanceChannelSummary)


# ===== AC-026: 智能分类映射 Schema =====

class SmartMatchItem(BaseModel):
    remote_id: str
    remote_name: str
    suggested_system_name: str | None
    confidence: float = Field(..., ge=0.0, le=1.0)
    status: str  # auto_mapped | suggested | unrecognized | already_mapped
    flag: str | None = None  # adult_content | None


class SmartMatchSummary(BaseModel):
    total: int
    auto_mapped: int
    suggested: int
    unrecognized: int
    already_mapped: int


class SmartMatchResponse(BaseModel):
    site_id: int
    matches: list[SmartMatchItem]
    summary: SmartMatchSummary


# ===== AC-027: 分类层级展示 Schema =====

class CategoryMappingWithPid(BaseModel):
    """带子分类标记的分类映射"""
    remote_id: str
    name: str
    type_pid: str | None = None


class CategoryGroup(BaseModel):
    """父分类分组"""
    parent_id: str | None = None
    parent_name: str | None = None
    categories: list[CategoryMappingWithPid]


class SiteCategoriesFetchOut(BaseModel):
    """fetch-categories 新响应格式（层级分组）"""
    site_id: int
    groups: list[CategoryGroup]


# ===== AC-028: 分类映射模板预设 Schema =====

class TemplateMatchRules(BaseModel):
    site_name_keywords: list[str]
    url_keywords: list[str]


class CategoryTemplate(BaseModel):
    name: str
    match_rules: TemplateMatchRules
    mappings: dict[str, str]  # remote_id -> system_name


class TemplateApplySkipped(BaseModel):
    remote_id: str
    name: str
    reason: str  # "already_mapped"
    existing_system_name: str


class TemplateApplyUnrecognized(BaseModel):
    remote_id: str
    name: str


class TemplateApplySummary(BaseModel):
    total_in_template: int
    applied_count: int
    skipped_count: int
    unrecognized_count: int


class TemplateApplyResponse(BaseModel):
    site_id: int
    template_matched: bool
    template_name: str | None
    applied: list[CategoryMapping]
    skipped: list[TemplateApplySkipped]
    unrecognized: list[TemplateApplyUnrecognized]
    summary: TemplateApplySummary


class TemplatePreviewItem(BaseModel):
    remote_id: str
    name: str
    action: str  # "apply" | "skip"
    existing: str | None = None


class TemplatePreviewResponse(BaseModel):
    site_id: int
    template_matched: bool
    template_name: str | None
    would_apply: int
    would_skip: int
    would_unrecognized: int
    preview: list[TemplatePreviewItem]


# ===== SystemCategory: 系统分类（父子层级）=====

class SystemCategoryCreate(BaseModel):
    name: str = Field(..., min_length=1)
    parent_id: int | None = None
    sort: int = 0


class SystemCategoryUpdate(BaseModel):
    name: str | None = None
    parent_id: int | None = None
    sort: int | None = None
    enabled: bool | None = None


class SystemCategoryOut(BaseModel):
    id: int
    parent_id: int | None = None
    name: str
    sort: int
    enabled: bool = True
    created_at: str | None = None


class SystemCategoryTreeItem(BaseModel):
    id: int
    parent_id: int | None = None
    name: str
    sort: int
    enabled: bool = True
    children: list[SystemCategoryTreeItem] = Field(default_factory=list)
