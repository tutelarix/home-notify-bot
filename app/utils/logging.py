"""
Console diagnostics and rotating JSON Lines logs for this application.
"""

import json
import logging
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "home_notify_bot"


class _BelowWarning(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        """
        Select records below the WARNING level for stdout.

        :param record: Log record to evaluate.
        :return: Whether the record should be emitted by this handler.
        """
        return record.levelno < logging.WARNING


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        """
        Serialize a log record as a JSON object with a UTC timestamp.

        :param record: Log record to serialize.
        :return: A JSON string without a trailing newline.
        """
        return json.dumps(
            {
                "timestamp": datetime.fromtimestamp(record.created, UTC)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z"),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            },
            ensure_ascii=False,
        )


def suppress_transport_logs() -> None:
    """
    Silence library logs that may expose transport addresses or credentials.
    """
    for name in ("telegram", "httpx", "httpcore", "pymodbus"):
        library_logger = logging.getLogger(name)
        library_logger.handlers = [logging.NullHandler()]
        library_logger.propagate = False


def configure_logging(
    log_directory: Path = Path("logs"),
    *,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
) -> logging.Logger:
    """
    Configure application console output and rotating JSON Lines logs.

    :param log_directory: Log directory, relative to the working directory if needed.
    :param max_bytes: File size threshold for rotation, in bytes.
    :param backup_count: Maximum number of rotated backup files to retain.
    :return: The configured application logger.
    :raises OSError: If the log directory or file cannot be created or opened.
    """
    suppress_transport_logs()
    logger = logging.getLogger(LOGGER_NAME)
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(logging.INFO)
    logger.propagate = False

    formatter = logging.Formatter("%(levelname)s: %(message)s")
    stdout = logging.StreamHandler(sys.stdout)
    stdout.addFilter(_BelowWarning())
    stdout.setFormatter(formatter)
    logger.addHandler(stdout)

    stderr = logging.StreamHandler(sys.stderr)
    stderr.setLevel(logging.WARNING)
    stderr.setFormatter(formatter)
    logger.addHandler(stderr)

    log_directory.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_directory / "home-notify-bot.jsonl",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(_JsonFormatter())
    logger.addHandler(file_handler)
    return logger
