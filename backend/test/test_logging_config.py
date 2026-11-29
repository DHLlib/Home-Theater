import logging
from pathlib import Path

import pytest

from app import logging_config


def _detach_handlers() -> None:
    logging.getLogger().handlers = []


def test_shared_log_file_uses_one_handler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(logging_config, "LOG_DIR", str(tmp_path))
    root = logging.getLogger()
    old_handlers = root.handlers[:]
    old_level = root.level
    _detach_handlers()
    try:
        logging_config.setup_logging()
        crawler_handlers = [
            handler
            for handler in logging.getLogger().handlers
            if isinstance(handler, logging_config._SafeRotatingFileHandler)
            and handler.baseFilename.endswith("crawler.log")
        ]
        assert len(crawler_handlers) == 1

        logging.getLogger("app.services.operations.scheduler").info("scheduler line")
        logging.getLogger("app.services.ingest.crawler").info("crawler line")
        for handler in logging.getLogger().handlers:
            handler.flush()

        content = (tmp_path / "crawler.log").read_text(encoding="utf-8")
        assert "scheduler line" in content
        assert "crawler line" in content
    finally:
        for handler in root.handlers:
            handler.close()
        logging.getLogger().handlers = old_handlers
        logging.getLogger().setLevel(old_level)


def test_rollover_failure_keeps_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "crawler.log"
    handler = logging_config._SafeRotatingFileHandler(
        path, maxBytes=1, backupCount=1, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    record = logging.LogRecord(
        "app.services.scheduler",
        logging.INFO,
        __file__,
        1,
        "after failed rollover",
        (),
        None,
    )

    handler.emit(record)
    monkeypatch.setattr(
        logging_config.os,
        "rename",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("locked")),
    )

    handler.doRollover()
    handler.emit(record)
    handler.flush()
    handler.close()

    assert "after failed rollover" in path.read_text(encoding="utf-8")
