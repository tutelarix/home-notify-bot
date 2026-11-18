import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.utils.logging import configure_logging


@pytest.fixture(autouse=True)
def _close_handlers() -> Iterator[None]:
    yield
    logger = logging.getLogger("home_notify_bot")
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()


def test_console_routing_and_json_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = configure_logging(tmp_path)
    logger.info("Configuration verified.")
    logger.error("Configuration error.")
    captured = capsys.readouterr()
    assert captured.out == "INFO: Configuration verified.\n"
    assert captured.err == "ERROR: Configuration error.\n"
    records = [
        json.loads(line)
        for line in (tmp_path / "home-notify-bot.jsonl").read_text().splitlines()
    ]
    assert [record["level"] for record in records] == ["INFO", "ERROR"]
    assert records[0]["message"] == "Configuration verified."
    assert records[0]["logger"] == "home_notify_bot"


def test_log_rotation_keeps_bounded_history(tmp_path: Path) -> None:
    logger = configure_logging(tmp_path, max_bytes=400, backup_count=2)
    for number in range(20):
        logger.info("Event %s: %s", number, "x" * 80)
    paths = sorted(tmp_path.glob("home-notify-bot.jsonl*"))
    assert len(paths) == 3
    records = [
        json.loads(line) for path in paths for line in path.read_text().splitlines()
    ]
    assert any(record["message"].startswith("Event 19:") for record in records)
    assert not any(record["message"].startswith("Event 0:") for record in records)


def test_library_diagnostics_are_suppressed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(tmp_path)
    for name in (
        "telegram.ext",
        "httpx",
        "httpcore.connection",
        "pymodbus",
        "pymodbus.logging",
    ):
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)
        try:
            raise RuntimeError("FICTIONAL_SECRET_TOKEN")
        except RuntimeError:
            logger.exception("https://example.invalid/FICTIONAL_SECRET_TOKEN")
    captured = capsys.readouterr()
    assert (
        "FICTIONAL_SECRET_TOKEN"
        not in captured.out
        + captured.err
        + (tmp_path / "home-notify-bot.jsonl").read_text()
    )
