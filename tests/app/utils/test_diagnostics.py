"""
Verify safe public runtime diagnostics.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from httpx import InvalidURL
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    TelegramError,
    TimedOut,
)

from app.utils.diagnostics import log_runtime_error
from app.utils.logging import configure_logging


@contextmanager
def _diagnostic_logger(tmp_path: Path) -> Iterator[logging.Logger]:
    """
    Configure temporary console and file diagnostics.

    :param tmp_path: Temporary directory provided by pytest.
    :yields: Configured logger, cleaned up after the test.
    """
    logger = configure_logging(tmp_path / "logs")
    try:
        yield logger
    finally:
        for handler in logger.handlers[:]:
            handler.close()
            logger.removeHandler(handler)


@pytest.mark.parametrize(
    "error_type,category",
    [
        (InvalidToken, "token"),
        (Conflict, "conflict"),
        (Forbidden, "access"),
        (BadRequest, "request"),
        (NetworkError, "network"),
        (TimedOut, "network"),
        (TelegramError, "telegram"),
        (RuntimeError, "runtime"),
        (ValueError, "unexpected"),
    ],
)
def test_runtime_failure_logs_safe_type_and_category(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    error_type: type[Exception],
    category: str,
) -> None:
    secret = "123456:FICTIONAL_SECRET"
    with _diagnostic_logger(tmp_path) as logger:
        log_runtime_error(logger, error_type(secret))
    captured = capsys.readouterr()
    content = (tmp_path / "logs/home-notify-bot.jsonl").read_text(encoding="utf-8")
    expected = f"category={category}, type={error_type.__name__}"
    assert expected in captured.err
    assert expected in content
    assert captured.out == ""
    assert secret not in captured.err + content
    assert "Traceback" not in captured.err + content


def test_nested_failure_logs_safe_cause_and_hint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "123456:FICTIONAL_SECRET"
    cause = InvalidURL("https://api.telegram.org/bot" + secret)
    failure = NetworkError(secret)
    failure.__cause__ = cause
    with _diagnostic_logger(tmp_path) as logger:
        log_runtime_error(logger, failure)
    captured = capsys.readouterr()
    content = (tmp_path / "logs/home-notify-bot.jsonl").read_text(encoding="utf-8")
    for text in (captured.err, content):
        assert "cause_chain=NetworkError -> InvalidURL" in text
        assert "Check token input" in text
        assert secret not in text
        assert "https://api.telegram.org/bot" not in text
        assert "Traceback" not in text


def test_unknown_error_names_and_cyclic_causes_do_not_expose_secrets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "FICTIONAL_SECRET"
    failure = type(secret, (Exception,), {})(secret)
    cause = InvalidURL(secret)
    failure.__cause__ = cause
    cause.__cause__ = failure
    with _diagnostic_logger(tmp_path) as logger:
        log_runtime_error(logger, failure)
    captured = capsys.readouterr()
    content = (tmp_path / "logs/home-notify-bot.jsonl").read_text(encoding="utf-8")
    assert "cause_chain=Exception -> InvalidURL" in content
    assert secret not in captured.out + captured.err + content
