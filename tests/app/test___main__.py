import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("valid", [False])
def test_main_validates_configuration(valid: bool, tmp_path: Path) -> None:
    env = os.environ.copy()
    env.update(
        TELEGRAM_BOT_TOKEN="FAKE_CLI_TOKEN",
        ALLOWED_TELEGRAM_USER_IDS="123,456,789" if valid else "FAKE_CLI_TOKEN,2",
        PYTHONIOENCODING="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "app"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == (0 if valid else 1)
    if valid:
        assert "Configuration verified." in result.stdout
        assert result.stderr == ""
    else:
        assert result.stdout == ""
        assert "ALLOWED_TELEGRAM_USER_IDS" in result.stderr
    content = (tmp_path / "logs/home-notify-bot.jsonl").read_text(encoding="utf-8")
    records = [json.loads(line) for line in content.splitlines()]
    assert [record["level"] for record in records] == ["INFO" if valid else "ERROR"]
    assert "FAKE_CLI_TOKEN" not in result.stdout + result.stderr + content


def test_main_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from unittest.mock import Mock

    from app.__main__ import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:FICTIONAL_SECRET")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "123")
    monkeypatch.setenv("YASNO_STREET", "Fictional Street")
    monkeypatch.setenv("YASNO_HOUSE", "7")
    monkeypatch.setenv("NOTIFICATION_HISTORY_PATH", str(tmp_path / "history.sqlite"))
    runtime = Mock()
    monkeypatch.setattr("app.__main__.run_bot", runtime)
    assert main() == 0
    runtime.assert_called_once()
    runtime.side_effect = RuntimeError("123456:FICTIONAL_SECRET")
    assert main() == 1
    assert (
        "FICTIONAL_SECRET" not in (tmp_path / "logs/home-notify-bot.jsonl").read_text()
    )
