"""项目级常量。业务相关的固定数值集中在此，避免魔法数字分散在代码中。"""

# ------------------------------------------------------------------
# HTTP / 网络
# ------------------------------------------------------------------

HTTP_TIMEOUT_DEFAULT = 8.0
HTTP_TIMEOUT_DOWNLOAD = 30.0
HTTP_TIMEOUT_RESOLVE = 15.0
DETAIL_EPISODE_RESOLVE_CONCURRENCY = 4  # 单次详情内分享页解析并发上限；客户端池再限制全局网络扇出
HTTP_TIMEOUT_FFMPEG = 300.0

# ------------------------------------------------------------------
# 重试策略
# ------------------------------------------------------------------

RETRY_MAX_ATTEMPTS = 3
RETRY_BASE_DELAY_SECONDS = 1.0

# 站点 WAF（Cloudflare 等）人机校验的等待梯度：挑战通常是短时的（数十秒到两分钟），
# 补全任务按此梯度原地等待后重试同一批，而不是把整站判死、丢掉 1 万多条待补条目。
WAF_CHALLENGE_BACKOFF_SECONDS = (10.0, 30.0, 60.0)

# ------------------------------------------------------------------
# 下载器
# ------------------------------------------------------------------

DOWNLOAD_CHUNK_SIZE = 64 * 1024
DOWNLOAD_TS_CONCURRENCY = 5
DOWNLOAD_WORKER_EMPTY_SLEEP = 5
DOWNLOAD_WORKER_TASK_INTERVAL = 1
DOWNLOAD_DB_COMMIT_INTERVAL = 5
DOWNLOAD_PAUSE_CHECK_INTERVAL = 1
DOWNLOAD_BATCH_COMMIT_CHUNKS = 100
DOWNLOAD_BATCH_COMMIT_SEGMENTS = 10
DOWNLOAD_BATCH_MAX_EPISODES = 500

# ------------------------------------------------------------------
# 刮削器
# ------------------------------------------------------------------

CRAWLER_BATCH_INSERT_SIZE = 500
CRAWLER_BATCH_VIDEOLIST_SIZE = 200
CRAWLER_PAGE_SIZE_THRESHOLD = 20
CRAWLER_PAGE_CONCURRENCY = 5
# 单次增量抓取最多翻多少页：站点历史页可能上百页，不设上限会长时间
# 占满网络与数据库，和用户请求抢资源
CRAWLER_INCREMENTAL_MAX_PAGES = 30
CRAWLER_VIDEOLIST_BATCH_SIZE = 20
CRAWLER_SITE_CONCURRENCY = 6
CRAWLER_BOOTSTRAP_SITE_CONCURRENCY = 2  # 新站 bootstrap 同时处理的站点数

# 每日自动全量补 videolist 的时间（本地时间）
CRAWLER_FILL_VIDEOLIST_HOUR = 4
CRAWLER_FILL_VIDEOLIST_MINUTE = 0

# ------------------------------------------------------------------
# 日志
# ------------------------------------------------------------------

LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# ------------------------------------------------------------------
# 智能分类匹配（AC-026）
# ------------------------------------------------------------------

SMART_MATCH_AUTO_THRESHOLD = 0.7    # 置信度 ≥ 此值直接自动映射
SMART_MATCH_SUGGEST_THRESHOLD = 0.3  # 置信度 ≥ 此值显示为建议，< 此值为未识别

# ------------------------------------------------------------------
# 站点批量探测
# ------------------------------------------------------------------

BATCH_PROBE_LIMIT = 100              # 单次批量探测/嗅探最多站点数（并发 5、单站 6 秒预算）
BATCH_PROBE_CONCURRENCY = 5          # 批量探测并发请求数
BATCH_PROBE_TIMEOUT = 6.0            # 单站检测有界总超时（秒），超时按该站失败处理

# 删除站点时等待全局操作锁的上限（秒）与轮询间隔：
# 全量刮削可能长时间持锁，删除要排队等待并持续上报「在等谁」，
# 而不是 60 秒后直接失败、前端一直停在「删除中…」。
SITE_DELETE_LOCK_WAIT_SECONDS = 15 * 60
SITE_DELETE_LOCK_POLL_SECONDS = 10.0

# ------------------------------------------------------------------
# 统一维护任务协调器
# ------------------------------------------------------------------

MAINTENANCE_PROGRESS_FLUSH_SECONDS = 1.0    # 进度持久化 / SSE 推送节流间隔（终态不受限）
MAINTENANCE_LIST_LIMIT_MAX = 100            # list_jobs limit 上限
MAINTENANCE_SHUTDOWN_TIMEOUT_SECONDS = 10.0  # 关闭时等待任务合作取消的总预算
MAINTENANCE_DEFER_RETRY_SECONDS = 5.0        # 锁冲突等待后重试间隔（秒）
MAINTENANCE_DEFER_MAX_SECONDS = 21600.0      # 锁冲突最长等待时间（秒），超时判失败
MAINTENANCE_JOB_RETENTION_DAYS = 7           # 终态维护任务保留天数
MAINTENANCE_JOB_RETENTION_MAX = 1000         # 终态维护任务最多保留条数
MAINTENANCE_HISTORY_PRUNE_INTERVAL_SECONDS = 24 * 3600  # 维护历史裁剪间隔

# 采集通道预算（单进程内统一控制爬虫/补全/探测的并发站点数）
CRAWLER_CHANNEL_TOTAL = 8
CHANNEL_PRIORITY_INTERACTIVE = 10
CHANNEL_PRIORITY_MANUAL = 20
CHANNEL_PRIORITY_FILL = 25
CHANNEL_PRIORITY_BOOTSTRAP = 30
CHANNEL_PRIORITY_SCHEDULED = 40
CHANNEL_PRIORITY_FULL = 50
CHANNEL_PRIORITY_CLEANUP = 60
FULL_CRAWL_LOCK_TIMEOUT = 5.0                 # 全量刮削等待全局操作锁的上限（秒）
CLEANUP_PROGRESS_REPORT_SECONDS = 1.0         # 清理任务向协调器回报进度的间隔（秒）
CATEGORY_QUEUE_POLL_SECONDS = 0.35           # 分类挂载后端队列空闲轮询间隔（秒）
CATEGORY_PROJECTION_CHUNK_SIZE = 5000         # 分类投影每批重算的视频数
CATEGORY_PROJECTION_ADVISORY_LOCK = 911_011   # 聚合与分类任务共用的投影写锁
CLEANUP_LOCK_TIMEOUT = 5.0                    # 清理任务等待全局操作锁的上限（秒）

# ------------------------------------------------------------------
# 后台任务调度：目录级互斥、聚合待办与站点维护状态
# ------------------------------------------------------------------

# 采集写库互斥（PostgreSQL advisory lock 的 key，与聚合 911_010 / 投影 911_011 错开）
CATALOG_OPERATION_LOCK_KEY = 911_020          # 独占 lane：全量/补全/清理/删站/过滤清理
SITE_CRAWL_LOCK_KEY = 911_030                 # 站点级排他（两参数 advisory lock 的第一个 key）
DATABASE_MIGRATION_LOCK_KEY = 911_040         # 初始化/更新脚本互斥
DATABASE_SCHEMA_VERSION = 2                   # 当前程序要求的数据库结构版本
SCHEMA_VERSION_KEY = "schema_version"          # app_config 中的版本键
INCREMENTAL_CATALOG_LOCK_TIMEOUT = 15.0       # 增量等待共享 lane 的上限（秒）

# 聚合脏标题待办：所有写入方只入队，由唯一 worker 分批增量消费
AGGREGATION_DIRTY_BATCH_SIZE = 1500           # 单批增量处理的标题数
AGGREGATION_DIRTY_MARK_BATCH_SIZE = 2000      # 单条 INSERT 登记的标题数（避免超参数上限）
AGGREGATION_WORKER_POLL_SECONDS = 30.0        # 无待办时的兜底轮询间隔（秒）
AGGREGATION_WORKER_RETRY_SECONDS = 10.0       # 刷新被阻塞/失败后的重试间隔（秒）
RECOMMENDED_VIDEOS_REFRESH_INTERVAL_SECONDS = 60.0  # 增量聚合后推荐表最短重建间隔
CRAWLER_STATS_MIN_INTERVAL_SECONDS = 60 * 60  # 爬虫统计缓存最短刷新间隔
HIDDEN_REFRESH_INTERVAL_SECONDS = 60 * 60.0   # 隐藏集合兜底刷新间隔（秒）
HIDDEN_GENERATION_CACHE_TTL_SECONDS = 5.0     # generation 短缓存，避免每请求查 app_config
RELATION_STATS_REFRESH_SECONDS = 6 * 3600     # 关系词频统计强制刷新间隔
AGGREGATION_REBUILD_MAINTENANCE_WORK_MEM = "512MB"  # 重建建索引会话内存上限
AGGREGATION_CONCURRENT_OPERATION_PREFIXES = (
    "full_crawl_",
    "fill_videolist_",
    "cleanup_expired_",
)
AGGREGATION_CONCURRENT_OPERATIONS = frozenset({"ingest_filter_purge"})
OBSOLETE_AGGREGATE_INDEXES = (
    "ix_aggregated_videos_updated",
    "ix_aggregated_videos_year",
    "ix_video_categories_updated",
    "ix_aggregated_sources_site_type_id",
    "ix_aggregated_sources_site_type_video",
    "ix_aggregated_sources_site_video",
)
HOME_SECTIONS_CACHE_TTL_SECONDS = 10.0        # 首页分区响应短缓存
DISCOVERY_RELATED_CACHE_TTL_SECONDS = 60.0    # 探索页相关作品短缓存
DISCOVERY_RELATED_CACHE_MAX_ENTRIES = 256     # 相关作品缓存条目上限

# 全量重建：影子表分桶 + 原子换表
AGGREGATION_REBUILD_BUCKET_TARGET_ROWS = 100_000  # 每桶约多少条 video_cache 行
AGGREGATION_REBUILD_MAX_BUCKETS = 64              # 桶数上限
AGGREGATION_REBUILD_HEARTBEAT_SECONDS = 30.0      # 重建任务心跳间隔
AGGREGATION_REBUILD_LEASE_SECONDS = 180.0         # 心跳超过该时长视为进程失联
AGGREGATION_REBUILD_STATE_KEY = "aggregation_rebuild_state"
AGGREGATION_GENERATION_KEY = "aggregation_generation"
AGGREGATION_REBUILD_LOCK_TIMEOUT = "5s"           # swap 等待并发读/隐藏刷新释放锁的时间
AGGREGATION_REBUILD_SWAP_ATTEMPTS = 5
AGGREGATION_REBUILD_SWAP_RETRY_SECONDS = 2.0
VIDEO_CACHE_NORM_TITLE_VERSION_KEY = "video_cache_norm_title_version"
VIDEO_CACHE_NORM_TITLE_VERSION = "2026-12-16"

# 站点维护调度：给 next_health_at/next_check_at 加随机量，避免全站同刻到期
PROBE_JITTER_SECONDS = 30.0
CHECK_JITTER_SECONDS = 30.0

# 增量抓取持久队列：多 worker、按站点排他、FIFO 轮转
CRAWLER_INCREMENTAL_WORKERS = 2
CRAWLER_QUEUE_CLAIM_STALE_SECONDS = 30 * 60   # 认领后超时视为崩溃遗留，可重新认领
CRAWLER_QUEUE_RETRY_SECONDS = 60.0            # 等待 lane/异常后重新可认领的延迟
CRAWLER_QUEUE_POLL_SECONDS = 10.0             # 队列为空的等待间隔（秒）
CRAWLER_CHANNEL_POOL_LIMITS = {"crawl": 6, "probe": 2, "interactive": 5}
INGEST_PURGE_LOCK_TIMEOUT = 2.0               # 采集过滤清理等待独占 lane 的上限（秒）

# ------------------------------------------------------------------
# 播放质量反馈与来源推荐
# ------------------------------------------------------------------

PLAYBACK_EVENT_BATCH_LIMIT = 50
PLAYBACK_EVENT_RETENTION_DAYS = 90
PLAYBACK_QUALITY_WINDOW_DAYS = 30
PLAYBACK_QUALITY_MIN_ATTEMPTS = 1
PLAYBACK_QUALITY_MIN_SUCCESS_RATE = 0.65
PLAYBACK_QUALITY_COLD_SCORE = 50.0
PLAYBACK_QUALITY_SUCCESS_WEIGHT = 0.60
PLAYBACK_QUALITY_STARTUP_WEIGHT = 0.25
PLAYBACK_QUALITY_SMOOTHNESS_WEIGHT = 0.15
PLAYBACK_STARTUP_BEST_MS = 1500
PLAYBACK_STARTUP_WORST_MS = 30000

# 当前视频的媒体信息分析：单任务、逐级处理，不做全库主动采样
MEDIA_ANALYSIS_MAX_SOURCES = 2
MEDIA_ANALYSIS_TIMEOUT_SECONDS = 4.0
MEDIA_METADATA_TTL_SECONDS = 24 * 60 * 60
MEDIA_METADATA_FAILURE_TTL_SECONDS = 5 * 60
PLAYBACK_GUARD_HEARTBEAT_SECONDS = 10
PLAYBACK_GUARD_EXPIRY_SECONDS = 20
PLAYBACK_GUARD_POLL_SECONDS = 0.5
FEATURE_SETTINGS_CACHE_TTL_SECONDS = 5.0

# 轻量增强仅服务当前选中的视频，单 ffmpeg 进程、单线程、实时读取
PLAYBACK_ENHANCEMENT_TARGET_HEIGHT = 1080
PLAYBACK_ENHANCEMENT_START_TIMEOUT_SECONDS = 12.0
PLAYBACK_ENHANCEMENT_IDLE_SECONDS = 30.0

# ------------------------------------------------------------------
# 外部元数据补全（TMDB，后台静默）
# ------------------------------------------------------------------

TMDB_TIMEOUT_SECONDS = 10.0
TMDB_MAX_QUERIES_PER_VIDEO = 3       # 每部片最多用几个标题变体去搜
TMDB_SEARCH_SIZE = 8                 # 每次搜索只看前 8 条候选
TMDB_MATCH_MIN_CONFIDENCE = 0.72     # 低于此值不落库（宁可缺不可错）
TMDB_MATCH_ALIAS_CONFIDENCE = 0.90   # 经 alternative_titles 校验后的置信度
TMDB_MATCH_TTL_DAYS = 180            # 匹配结果有效期，过期重新匹配
TMDB_MISS_MAX_ATTEMPTS = 3           # 自动重试的最大未命中次数
TMDB_MISS_RETRY_BASE_SECONDS = 24 * 3600  # 首次未命中后的冷却时间
TMDB_ENRICH_QUEUE_MAX = 500          # 内存队列上限，满了直接丢弃（静默）
TMDB_SCAN_BATCH = 200                # 库内扫描每次读取的候选数
TMDB_SCAN_STATE_KEY = "enrichment_scan_state"
TMDB_INITIAL_SCAN_DONE_KEY = "enrichment_initial_scan_done"
TMDB_CIRCUIT_FAILURES = 5            # 连续失败多少次熔断
TMDB_CIRCUIT_COOLDOWN_SECONDS = 1800.0
TMDB_RETRY_AFTER_MAX_SECONDS = 10.0

# 这些分类的内容没有任何外部影视库覆盖，直接跳过，省请求
TMDB_SKIP_TYPE_KEYWORDS = (
    "体育", "足球", "篮球", "NBA", "CBA", "斯诺克", "网球", "赛事",
    "自拍", "传媒", "伦理", "写真", "福利", "成人",
    "短剧", "微短剧",
)

# ------------------------------------------------------------------
# 本地语义检索（可选组件；默认关闭）
# ------------------------------------------------------------------

EMBEDDING_MODEL_FILE = "model_quantized.onnx"
EMBEDDING_MODEL_FILES = (
    EMBEDDING_MODEL_FILE,
    "tokenizer.json",
    "tokenizer_config.json",
    "config.json",
)
EMBEDDING_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："
EMBEDDING_DOCUMENT_VERSION = "v1"
EMBEDDING_MAX_SEQUENCE_LENGTH = 512
EMBEDDING_INTRO_MIN_CHARS = 20
EMBEDDING_INTRO_MAX_CHARS = 1200
EMBEDDING_MAX_GENRES = 8
EMBEDDING_MAX_KEYWORDS = 24
EMBEDDING_MAX_DIRECTORS = 2
EMBEDDING_MAX_CAST = 5
EMBEDDING_INTRO_PLACEHOLDERS = (
    "暂无内容",
    "暂无简介",
    "暂无剧情",
    "暂无介绍",
    "暂无",
    "内详",
    "剧情未知",
)
EMBEDDING_MAX_RESULTS = 200
EMBEDDING_DB_FLUSH_ROWS = 256
EMBEDDING_START_DELAY_SECONDS = 5.0
EMBEDDING_ERROR_RETRY_SECONDS = 300.0

# ------------------------------------------------------------------
# 视频列表 / 聚合查询
# ------------------------------------------------------------------

AGGREGATION_RAW_LIMIT_MULTIPLIER = 20  # 聚合查询时原始记录放大倍数
                                       # 同一视频可能在多站点出现，放大后保证聚合结果充足

# 「解说/预告/花絮」是独立视频，不是作品本体：聚合选代表作名时不优先用它们，
# TMDB 匹配也不用它们去对正片。写法同时满足 PostgreSQL ARE 与 Python re。
NON_WORK_TITLE_PATTERN = (
    r"影视解说|电影解说|预告片|花絮|速看|混剪|"
    r"[【\[\(（]解说[】\]\)）]|解说\s*$"
)

# ------------------------------------------------------------------
# HTTP 请求头
# ------------------------------------------------------------------

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
