"""
Test setup and startup through the deployment script's public entry point.
"""

import getpass
import importlib.util
import logging
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from app.core.config import load_config

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts/deploy.py"
_TOKEN = "123456:FICTIONAL_DEPLOY_TOKEN"
_IDS = "111111111,222222222"
_Deployment = tuple[ModuleType, Path, Mock, Mock, Mock]


def _enter(monkeypatch: pytest.MonkeyPatch, *answers: str) -> Mock:
    reader = Mock(
        side_effect=tuple(
            value
            for answer in answers
            for value in ((answer, "y") if answer == _IDS else (answer,))
        )
    )
    monkeypatch.setattr("builtins.input", reader)
    return reader


@pytest.fixture
def deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> Iterator[_Deployment]:
    """
    Load an unpacked project with mocked input and external processes.

    :yields: Module, project directory, installer, launcher, and bot process.
    """
    project = tmp_path / "Unpacked version with spaces"
    (project / "scripts").mkdir(parents=True)
    (project / "app").mkdir()
    script = project / "scripts/deploy.py"
    shutil.copyfile(_SCRIPT, script)
    for filename in ("pyproject.toml", "uv.lock", "app/__main__.py"):
        (project / filename).write_text("# Fictional project file\n")
    spec = importlib.util.spec_from_file_location("deployment_under_test", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    installer = Mock(return_value=subprocess.CompletedProcess([], 0))
    process = Mock()
    process.wait.return_value = 0
    monkeypatch.setattr("subprocess.run", installer)
    launcher = Mock(return_value=process)
    monkeypatch.setattr("subprocess.Popen", launcher)
    monkeypatch.setattr("shutil.which", lambda name: "uv" if name == "uv" else None)
    monkeypatch.setattr("getpass.getpass", Mock(return_value=_TOKEN))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/fictional/external/environment")
    monkeypatch.setenv("VIRTUAL_ENV", "/fictional/active/environment")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "INHERITED_MUST_NOT_BE_USED")
    for key in ("DEYE_HOST", "DEYE_PORT", "DEYE_UNIT_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    logger = logging.getLogger("home_notify_bot.deployment")
    monkeypatch.setattr(logger, "propagate", False)
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger=logger.name)
    try:
        yield module, project, installer, launcher, process
    finally:
        logger.removeHandler(caplog.handler)


def test_setup_and_repeated_start_from_another_directory_without_git(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, project, installer, launcher, process = deployment
    local = project / ".env.local"
    local.write_text("fictional local configuration\n")
    before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    for host in ("logger.example.invalid", ""):
        _enter(
            monkeypatch,
            "1",
            _IDS,
            "Fictional Street",
            "7",
            "",
            host,
        )
        assert module.main() == 0
    assert installer.call_count == 4
    assert process.wait.call_count == 2
    assert installer.call_args_list[0].args[0] == ["uv", "sync", "--locked", "--no-dev"]
    assert installer.call_args_list[0].kwargs["cwd"] == project
    environment = installer.call_args_list[0].kwargs["env"]
    assert "TELEGRAM_BOT_TOKEN" not in environment
    assert "UV_PROJECT_ENVIRONMENT" not in environment
    assert "VIRTUAL_ENV" not in environment
    launch = launcher.call_args
    assert launch.args[0] == [
        "uv",
        "run",
        "--locked",
        "--no-dev",
        "python",
        "-m",
        "app",
    ]
    assert launch.kwargs["cwd"] == project
    assert launch.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
        project / "notification-history.sqlite"
    )
    assert launch.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == _TOKEN
    assert launch.kwargs["env"]["ALLOWED_TELEGRAM_USER_IDS"] == _IDS
    assert (
        launcher.call_args_list[0].kwargs["env"]["DEYE_HOST"]
        == "logger.example.invalid"
    )
    assert "DEYE_HOST" not in launch.kwargs["env"]
    assert not (project / ".git").exists()
    assert before == {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    assert _TOKEN not in caplog.text


def test_failed_sync_never_starts_and_can_be_retried(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, installer, _, process = deployment
    installer.side_effect = subprocess.CalledProcessError(2, ["uv", "sync"])
    _enter(monkeypatch, "1")
    assert module.main() == 1
    process.wait.assert_not_called()
    installer.side_effect = None
    _enter(
        monkeypatch,
        "1",
        _IDS,
        "Fictional Street",
        "7",
        str(Path.cwd() / "history.sqlite"),
        "",
    )
    assert module.main() == 0
    assert installer.call_count == 3
    process.wait.assert_called_once()


def test_missing_project_files_stops_before_sync(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, project, installer, _, _ = deployment
    (project / "uv.lock").unlink()
    _enter(monkeypatch, "1")
    assert module.main() == 1
    installer.assert_not_called()


@pytest.mark.parametrize("interrupted,exit_code", [(False, 7), (True, 0)])
def test_bot_exit_and_graceful_interrupt_are_propagated(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    interrupted: bool,
    exit_code: int,
) -> None:
    module, _, _, _, process = deployment
    process.wait.side_effect = (
        [KeyboardInterrupt(), exit_code] if interrupted else [exit_code]
    )
    _enter(
        monkeypatch,
        "1",
        _IDS,
        "Fictional Street",
        "7",
        str(Path.cwd() / "history.sqlite"),
        "",
    )
    assert module.main() == exit_code
    assert process.wait.call_count == (2 if interrupted else 1)


@pytest.mark.parametrize(
    "failure,exit_code", [(getpass.GetPassWarning, 1), (KeyboardInterrupt, 130)]
)
def test_hidden_input_failure_never_starts_and_can_be_retried(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    failure: type[BaseException],
    exit_code: int,
) -> None:
    module, _, _, _, process = deployment
    monkeypatch.setattr("getpass.getpass", Mock(side_effect=failure))
    _enter(monkeypatch, "1")
    assert module.main() == exit_code
    process.wait.assert_not_called()
    monkeypatch.setattr("getpass.getpass", Mock(return_value=_TOKEN))
    _enter(
        monkeypatch,
        "1",
        _IDS,
        "Fictional Street",
        "7",
        str(Path.cwd() / "history.sqlite"),
        "",
    )
    assert module.main() == 0


def test_exit_leaves_project_untouched(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, installer, _, process = deployment
    reader = _enter(monkeypatch, "0")
    assert module.main() == 0
    menu = reader.call_args.args[0]
    assert "\n1) Set up and start\n" in menu
    assert "\n0) Exit\n" in menu
    installer.assert_not_called()
    process.wait.assert_not_called()


def test_entry_point_runs_on_minimum_python() -> None:
    interpreter = shutil.which("python3.10")
    if interpreter is None:
        pytest.skip("Python 3.10 is not installed")
    result = subprocess.run(
        [interpreter, str(_SCRIPT)],
        input="0\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "0) Exit" in result.stdout


def test_invalid_tokens_are_retried_without_exposure(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module, project, installer, launcher, _ = deployment
    invalid = ["\x16" + _TOKEN, _TOKEN + " ", "FICTIONAL_INVALID_TOKEN", ""]
    reader = Mock(side_effect=[*invalid, _TOKEN])
    monkeypatch.setattr("getpass.getpass", reader)
    _enter(
        monkeypatch,
        "1",
        _IDS,
        "Fictional Street",
        "7",
        str(Path.cwd() / "history.sqlite"),
        "",
    )
    assert module.main() == 0
    assert reader.call_count == len(invalid) + 1
    assert installer.call_count == 2
    launcher.assert_called_once()
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == _TOKEN
    assert "control characters" in caplog.text
    assert "whitespace" in caplog.text
    assert "Invalid token format" in caplog.text
    captured = capsys.readouterr()
    output = caplog.text + captured.out + captured.err
    assert _TOKEN not in output
    assert "FICTIONAL_INVALID_TOKEN" not in output
    assert _IDS not in output
    assert not any(
        _TOKEN.encode() in p.read_bytes() for p in project.rglob("*") if p.is_file()
    )


def test_deployment_reports_stages_and_process_exit(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, _, process = deployment
    process.wait.return_value = 7
    _enter(
        monkeypatch,
        "1",
        _IDS,
        "Fictional Street",
        "7",
        str(Path.cwd() / "history.sqlite"),
        "",
    )
    assert module.main() == 7
    messages = [record.getMessage() for record in caplog.records]
    stages = [
        "Checking project files and uv...",
        "Project files and uv are ready.",
        "Installing runtime dependencies...",
        "Runtime dependencies are ready.",
        "Waiting for bot token input (hidden).",
        "Waiting for allowed recipient IDs.",
    ]
    assert messages[: len(stages)] == stages
    assert messages[-1] == "Bot process exited (code=7)."


def test_address_retry_does_not_send_credentials_to_checker(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, runner, launcher, _ = deployment
    runner.side_effect = [
        subprocess.CompletedProcess([], 0),
        subprocess.CompletedProcess([], 2),
        subprocess.CompletedProcess([], 0),
    ]
    _enter(
        monkeypatch,
        "1",
        _IDS,
        "Wrong Fictional Street",
        "7",
        "y",
        "Fictional Street",
        "8",
        str(Path.cwd() / "history.sqlite"),
        "",
    )
    assert module.main() == 0
    for call in runner.call_args_list[1:]:
        assert call.args[0][-1] == "app.schedules.check_address"
        assert "TELEGRAM_BOT_TOKEN" not in call.kwargs["env"]
        assert "ALLOWED_TELEGRAM_USER_IDS" not in call.kwargs["env"]
    assert launcher.call_args.kwargs["env"]["YASNO_STREET"] == "Fictional Street"
    assert launcher.call_args.kwargs["env"]["YASNO_HOUSE"] == "8"


@pytest.mark.parametrize("code", [2, 3, 4])
def test_failed_address_check_does_not_start_bot(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, runner, launcher, _ = deployment
    runner.side_effect = [
        subprocess.CompletedProcess([], 0),
        subprocess.CompletedProcess([], code),
    ]
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "n")
    assert module.main() == 1
    launcher.assert_not_called()
    if code == 3:
        assert "does not mean the address is absent" in caplog.text
    assert _TOKEN not in caplog.text


def test_setup_without_yasno(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, installer, launcher, _ = deployment
    monkeypatch.setattr("builtins.input", Mock(side_effect=["1", _IDS, "n", ""]))
    assert module.main() == 0
    assert installer.call_count == 1
    assert "YASNO_STREET" not in launcher.call_args.kwargs["env"]


@pytest.mark.parametrize("answer", ["maybe", "n\u200b", "\u043d"])
def test_invalid_yasno_choice_repeats_without_address_input(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: str,
) -> None:
    module, _, installer, launcher, _ = deployment
    reader = Mock(side_effect=["1", _IDS, answer, "n", ""])
    monkeypatch.setattr("builtins.input", reader)
    assert module.main() == 0
    assert reader.call_args_list[2] == reader.call_args_list[3]
    assert installer.call_count == 1
    environment = launcher.call_args.kwargs["env"]
    assert all(
        key not in environment
        for key in ("YASNO_STREET", "YASNO_HOUSE", "NOTIFICATION_HISTORY_PATH")
    )
    assert "Enter y, n, or press Enter." in caplog.text
    assert "YASNO schedules disabled." in caplog.text


@pytest.mark.parametrize("answer", ["", "y", " Y "])
def test_valid_yasno_choice_enables_address_input(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    module, _, installer, launcher, _ = deployment
    monkeypatch.setattr(
        "builtins.input",
        Mock(side_effect=["1", _IDS, answer, "Fictional Street", "7", "", ""]),
    )
    assert module.main() == 0
    assert installer.call_count == 2
    assert launcher.call_args.kwargs["env"]["YASNO_STREET"] == "Fictional Street"


@pytest.mark.parametrize(
    ("inherited", "entered", "expected", "enable_yasno"),
    [
        pytest.param(None, " 192.0.2.10 ", "192.0.2.10", False, id="new-ip"),
        pytest.param(
            None,
            "logger.example.invalid",
            "logger.example.invalid",
            True,
            id="with-yasno",
        ),
        pytest.param(None, " ", None, False, id="skip"),
        pytest.param("", "", None, False, id="skip-empty-environment"),
        pytest.param(
            "old.example.invalid", "", "old.example.invalid", False, id="accept"
        ),
        pytest.param(
            "old.example.invalid",
            "new.example.invalid",
            "new.example.invalid",
            False,
            id="replace",
        ),
        pytest.param(
            "https://fictional-user:FICTIONAL_PASSWORD@logger.example.invalid",
            "new.example.invalid",
            "new.example.invalid",
            False,
            id="replace-invalid-inherited-value",
        ),
    ],
)
def test_deye_prompt_configures_only_the_bot_launch(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    inherited: str | None,
    entered: str,
    expected: str | None,
    enable_yasno: bool,
) -> None:
    module, _, installer, launcher, _ = deployment
    if inherited is not None:
        monkeypatch.setenv("DEYE_HOST", inherited)
    monkeypatch.setenv("DEYE_PORT", "1502")
    monkeypatch.setenv("DEYE_UNIT_ID", "7")
    yasno_answers = ["y", "Fictional Street", "7", ""] if enable_yasno else ["n"]
    reader = Mock(side_effect=["1", _IDS, *yasno_answers, entered])
    monkeypatch.setattr("builtins.input", reader)

    assert module.main() == 0
    assert reader.call_count == 3 + len(yasno_answers)
    prompt = reader.call_args.args[0]
    if inherited:
        assert prompt == (
            "Deye logger IP or hostname (Enter to accept configured address): "
        )
    else:
        assert prompt == "Deye logger IP or hostname (Enter to skip): "

    launcher.assert_called_once()
    environment = launcher.call_args.kwargs["env"]
    config = load_config(environment)
    assert installer.call_count == (2 if enable_yasno else 1)
    assert (config.yasno is not None) is enable_yasno
    if expected is None:
        assert config.deye is None
        assert all(
            key not in environment for key in ("DEYE_HOST", "DEYE_PORT", "DEYE_UNIT_ID")
        )
    else:
        assert config.deye is not None
        assert (config.deye.host, config.deye.port, config.deye.unit_id) == (
            expected,
            1502,
            7,
        )
