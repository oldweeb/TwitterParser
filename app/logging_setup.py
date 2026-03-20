from __future__ import annotations

import logging
import re
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from app.models import LoggingSection
from app.utils import ensure_directory


_DAY_PATTERN = re.compile(r"^\s*(\d+)\s+day[s]?\s*$", re.IGNORECASE)


def setup_logging(config: LoggingSection, log_level: str) -> None:
    ensure_directory(config.log_dir)
    rotation_days = _parse_days(config.rotation, "rotation")
    retention_days = _parse_days(config.retention, "retention")

    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        handler.close()

    root_logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    file_handler = TimedRotatingFileHandler(
        filename=str(Path(config.log_dir) / "app.log"),
        when="D",
        interval=rotation_days,
        backupCount=retention_days,
        encoding="utf-8",
        utc=True,
    )
    file_handler.setFormatter(formatter)

    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)

    logging.captureWarnings(True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)


def _parse_days(value: str, field_name: str) -> int:
    match = _DAY_PATTERN.match(value)
    if match is None:
        raise ValueError(
            f"Unsupported logging {field_name} value '{value}'. Expected '<n> day(s)'."
        )
    days = int(match.group(1))
    if days <= 0:
        raise ValueError(f"Logging {field_name} must be greater than zero.")
    return days

