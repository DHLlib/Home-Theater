from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+asyncpg://localhost:5432/home_theater"
    host: str = "0.0.0.0"
    port: int = 8000
    default_download_root: str | None = None
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    log_level: str = "INFO"

    # 站点探测 / 自适应检测（秒 / 次数）
    probe_interval: int = 600
    fail_threshold: int = 3
    recover_threshold: int = 2
    check_base_interval: int = 300
    check_max_interval: int = 3600

    # 下载 / 推流 / 缓存
    max_concurrent_downloads: int = 10
    sse_heartbeat_interval: int = 30
    play_cache_ttl_seconds: int = 7 * 24 * 3600  # 7 天

    # TMDB 后台静默补全（可选；key 为空则完全禁用）。
    # base 用 api.tmdb.org：api.themoviedb.org 在部分网络环境下被 DNS 污染。
    tmdb_api_key: str = ""
    tmdb_api_base: str = "https://api.tmdb.org/3"
    tmdb_image_base: str = "https://media.themoviedb.org/t/p"
    tmdb_enrich_enabled: bool = True
    tmdb_enrich_rps: float = 6.0
    tmdb_scan_concurrency: int = 3
    tmdb_auto_initial_scan: bool = True

    # 本地语义检索（可选组件）。关闭时不会导入 onnxruntime，也不读取模型。
    # 模型文件默认位于 backend/models/<embedding_model>/。
    embedding_enabled: bool = False
    embedding_model: str = "bge-small-zh-v1.5"
    embedding_model_dir: str | None = None
    embedding_threads: int = 4
    embedding_batch_size: int = 8
    embedding_sync_interval_seconds: int = 1800

    # 分类映射读路径：true 走数据库中间表，false 回退 JSON
    # 分类映射已改为按站点手动挂载，旧 USE_CATEGORY_MAPPING_TABLE 不再读取。

    @property
    def db_url(self) -> str:
        return self.database_url


settings = Settings()
