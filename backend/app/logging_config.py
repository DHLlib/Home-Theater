import logging
import os
from logging.handlers import RotatingFileHandler

from app.config import settings
from app.constants import LOG_BACKUP_COUNT, LOG_MAX_BYTES

LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "logs")

# 日志分类映射：前缀 -> 文件名
LOG_CATEGORIES: list[tuple[str, str]] = [
    ("app.api.", "api.log"),
    ("app.services.sources.source_client", "source.log"),
    ("app.services.operations.scheduler", "crawler.log"),
    ("app.services.ingest.crawler", "crawler.log"),
    ("app.services.downloads.downloader", "download.log"),
]
DEFAULT_LOG = "app.log"


def _level_from_string(level: str) -> int:
    return getattr(logging, level.upper(), logging.INFO)


class _NamePrefixFilter(logging.Filter):
    def __init__(self, prefixes: str | tuple[str, ...]):
        super().__init__()
        self.prefixes = (prefixes,) if isinstance(prefixes, str) else prefixes

    def filter(self, record: logging.LogRecord) -> bool:
        return any(record.name.startswith(prefix) for prefix in self.prefixes)


class _DefaultFilter(logging.Filter):
    def __init__(self, prefixes: list[str]):
        super().__init__()
        self.prefixes = prefixes

    def filter(self, record: logging.LogRecord) -> bool:
        return not any(record.name.startswith(p) for p in self.prefixes)


def _make_handler(log_file: str, level: int, formatter: logging.Formatter) -> RotatingFileHandler:
    path = os.path.join(LOG_DIR, log_file)
    handler = _SafeRotatingFileHandler(
        path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(formatter)
    return handler


class _SafeRotatingFileHandler(RotatingFileHandler):
    """Windows 上日志被 tail/杀软/其他进程短暂占用时，轮转失败不能打断日志。

    RotatingFileHandler 默认在 rename 失败时抛 OSError，logging 会打印
    「--- Logging error ---」并把异常带到业务栈里。这里保留当前文件继续写，
    等下一次达到阈值再尝试轮转。
    """

    def doRollover(self) -> None:  # type: ignore[override]
        try:
            super().doRollover()
        except OSError:
            if self.stream is None:
                self.stream = self._open()


def setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)

    level = _level_from_string(settings.log_level)

    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(fmt, datefmt=datefmt)

    categorized_prefixes: list[str] = []
    for prefix, _filename in LOG_CATEGORIES:
        categorized_prefixes.append(prefix)

    # 同一日志文件只能有一个 handler。scheduler/crawler 都写 crawler.log，
    # 如果各建一个 RotatingFileHandler，Windows 轮转时另一个句柄仍占用文件，
    # 必然触发 PermissionError（见日志抢占问题）。
    handlers_by_file: dict[str, list[str]] = {}
    for prefix, filename in LOG_CATEGORIES:
        handlers_by_file.setdefault(filename, []).append(prefix)

    category_handlers: list[RotatingFileHandler] = []
    for filename, prefixes in handlers_by_file.items():
        handler = _make_handler(filename, level, formatter)
        handler.addFilter(_NamePrefixFilter(tuple(prefixes)))
        category_handlers.append(handler)

    default_handler = _make_handler(DEFAULT_LOG, level, formatter)
    default_handler.addFilter(_DefaultFilter(categorized_prefixes))

    class _ExcludeCrawlerFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            return not record.name.startswith((
                "app.services.sources.source_client",
                "app.services.operations.scheduler",
                "app.services.ingest.crawler",
            ))

    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)
    console_handler.addFilter(_ExcludeCrawlerFilter())

    # 第三方库噪音控制（仅在根级别 >= INFO 时生效）
    if level >= logging.INFO:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers = []
    root.addHandler(default_handler)
    for h in category_handlers:
        root.addHandler(h)
    root.addHandler(console_handler)
