"""
Test setup and startup through the deployment script's public entry point.
"""

import asyncio
import getpass
import importlib.util
import json
import logging
import multiprocessing
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import IO, Any
from unittest.mock import Mock

import pytest

from app.bot.application import build_application
from app.bot.hikvision_recording import HikvisionRecordings
from app.bot.yasno_history import History
from app.core.config import (
    HIKVISION_RECORDING_LINKS_FILENAME,
    CloudflareTurnConfig,
    Config,
    HikvisionRecorder,
    load_config,
)
from app.core.deployment_settings import (
    DeploymentSettings,
    load_hikvision_password,
    load_settings,
    load_token,
    save_hikvision_password,
    save_hikvision_turn,
    save_settings,
    save_token,
)
from app.hikvision.hikvision_client import CameraSource, HikvisionClient
from app.hikvision.hikvision_models import CameraEvent, EventKind

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts/deploy.py"
_TOKEN = "123456:FICTIONAL_DEPLOY_TOKEN"
_IDS = "111111111,222222222"
_TOKEN_SERVICE = "home-notify-bot"
_TOKEN_ACCOUNT = "telegram-bot-token"
_TURN_ACCOUNT = "hikvision-cloudflare-turn"
_TURN_ENV = ("HIKVISION_TURN_KEY_ID", "HIKVISION_TURN_API_TOKEN")
_Deployment = tuple[ModuleType, Path, Mock, Mock, Mock]


def _enter(monkeypatch: pytest.MonkeyPatch, *answers: str) -> Mock:
    entries = iter(
        value
        for answer in answers
        for value in ((answer, "y") if answer == _IDS else (answer,))
    )
    reader = Mock(
        side_effect=lambda prompt: (
            "n"
            if answers[:1] == ("1",) and prompt == "Enable Hikvision? [Y/n]: "
            else next(entries)
        )
    )
    monkeypatch.setattr("builtins.input", reader)
    return reader


def _stored_token_identity(backend: Mock) -> tuple[str, str]:
    service, account, _ = backend.set_password.call_args.args
    return str(service), str(account)


def _load_release(project: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "deployment_under_test", project / "scripts/deploy.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def settings_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Mock, Mock]:
    directory = tmp_path / "User data" / "home-notify-bot"
    user_data_dir = Mock(return_value=str(directory))
    platformdirs = ModuleType("platformdirs")
    platformdirs.__dict__["user_data_dir"] = user_data_dir
    monkeypatch.setitem(sys.modules, "platformdirs", platformdirs)

    credentials: dict[tuple[str, str], str] = {}

    def _store(service: str, username: str, token: str) -> None:
        credentials[service, username] = token

    def _delete(service: str, username: str) -> None:
        del credentials[service, username]

    backend = Mock()
    backend.get_password.side_effect = lambda service, username: credentials.get(
        (service, username)
    )
    backend.set_password.side_effect = _store
    backend.delete_password.side_effect = _delete
    for module_name, class_name in (
        ("keyring.backends.macOS", "Keyring"),
        ("keyring.backends.Windows", "WinVaultKeyring"),
        ("keyring.backends.SecretService", "Keyring"),
    ):
        module = ModuleType(module_name)
        setattr(module, class_name, Mock(return_value=backend))
        monkeypatch.setitem(sys.modules, module_name, module)

    def _update_keychain(query: dict[str, str], attributes: dict[str, bytes]) -> int:
        key = query["service"], query["account"]
        if key not in credentials:
            return -25300
        backend.set_password(*key, attributes["value"].decode())
        return 0

    def _add_keychain(
        attributes: dict[str, str | bytes], _result: None
    ) -> tuple[int, None]:
        value = attributes["value"]
        assert isinstance(value, bytes)
        backend.set_password(
            attributes["service"], attributes["account"], value.decode()
        )
        return 0, None

    security = ModuleType("Security")
    interaction_allowed = True

    def _set_interaction(allowed: bool) -> int:
        nonlocal interaction_allowed
        interaction_allowed = allowed
        return 0

    security.__dict__.update(
        kSecClass="class",
        kSecClassGenericPassword="generic-password",
        kSecAttrService="service",
        kSecAttrAccount="account",
        kSecValueData="value",
        errSecSuccess=0,
        errSecItemNotFound=-25300,
        SecItemUpdate=Mock(side_effect=_update_keychain),
        SecItemAdd=Mock(side_effect=_add_keychain),
        SecKeychainGetUserInteractionAllowed=Mock(
            side_effect=lambda _: (0, interaction_allowed)
        ),
        SecKeychainSetUserInteractionAllowed=Mock(side_effect=_set_interaction),
    )
    monkeypatch.setitem(sys.modules, "Security", security)
    backend.scheme = "default"
    backend.schemes = {"default": {"service": "service", "username": "username"}}
    del backend.preferred_collection
    collection = Mock()
    collection.is_locked.return_value = False

    def _search_items(attributes: dict[str, str]) -> Iterator[Mock]:
        secret = backend.get_password(attributes["service"], attributes["username"])
        if secret is not None:
            yield Mock(get_secret=Mock(return_value=secret.encode("utf-8")))

    collection.search_items.side_effect = _search_items
    secretstorage = ModuleType("secretstorage")
    secretstorage.__dict__.update(
        dbus_init=Mock(return_value=Mock()), Collection=Mock(return_value=collection)
    )
    monkeypatch.setitem(sys.modules, "secretstorage", secretstorage)

    class _CredentialNotFound(OSError):
        winerror = 1168

    def _read_windows_credential(TargetName: str, Type: int) -> dict[str, str | bytes]:
        for account in (
            _TOKEN_ACCOUNT,
            "hikvision-recorder",
            _TURN_ACCOUNT,
            "svitlobot-channel-key",
        ):
            token = backend.get_password(TargetName, account)
            if token is not None:
                return {
                    "UserName": account,
                    "CredentialBlob": token.encode("utf-16-le"),
                }
        raise _CredentialNotFound

    def _write_windows_credential(credential: dict[str, str | int], flags: int) -> None:
        backend.set_password(
            credential["TargetName"],
            credential["UserName"],
            credential["CredentialBlob"],
        )

    def _delete_windows_credential(TargetName: str, Type: int) -> None:
        stored = _read_windows_credential(TargetName, Type)
        backend.delete_password(TargetName, stored["UserName"])

    win32cred = ModuleType("win32ctypes.pywin32.win32cred")
    win32cred.__dict__.update(
        CRED_TYPE_GENERIC=1,
        CRED_PERSIST_LOCAL_MACHINE=2,
        CredRead=Mock(side_effect=_read_windows_credential),
        CredWrite=Mock(side_effect=_write_windows_credential),
        CredDelete=Mock(side_effect=_delete_windows_credential),
    )
    pywintypes = ModuleType("win32ctypes.pywin32.pywintypes")
    pywintypes.__dict__["error"] = _CredentialNotFound
    for module in (win32cred, pywintypes):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return directory, user_data_dir, backend


@pytest.fixture
def deployment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    settings_backend: tuple[Path, Mock, Mock],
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
    module = _load_release(project)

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
    for key in ("DEYE_HOST", "DEYE_PORT", "DEYE_UNIT_ID", "TIME_ZONE"):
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
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, project, installer, launcher, process = deployment
    local = project / ".env.local"
    local.write_text("fictional local configuration\n")
    before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    _enter(
        monkeypatch, "1", _IDS, "Fictional Street", "7", "logger.example.invalid", ""
    )
    assert module.main() == 0
    _enter(monkeypatch, "1")
    assert module.main() == 0
    assert installer.call_count == 3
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
        settings_backend[0] / "notification-history.sqlite"
    )
    assert launch.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == _TOKEN
    assert launch.kwargs["env"]["ALLOWED_TELEGRAM_USER_IDS"] == _IDS
    assert (
        launcher.call_args_list[0].kwargs["env"]["DEYE_HOST"]
        == "logger.example.invalid"
    )
    assert launch.kwargs["env"]["DEYE_HOST"] == "logger.example.invalid"
    assert not (project / ".git").exists()
    assert before == {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    assert _TOKEN not in caplog.text


@pytest.mark.parametrize("interrupted,exit_code", [(False, 7), (True, 0)])
@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_start_option_uses_the_same_launch_as_the_menu(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    interrupted: bool,
    exit_code: int,
    platform: str,
) -> None:
    module, project, installer, launcher, process = deployment
    monkeypatch.setattr(sys, "platform", platform)
    _enter(
        monkeypatch, "1", _IDS, "Fictional Street", "7", "logger.example.invalid", ""
    )
    assert module.main() == 0
    directory, _, _ = settings_backend
    settings = load_settings(directory)
    assert settings is not None
    save_settings(
        directory,
        replace(
            settings,
            hikvision=HikvisionRecorder("recorder.example.invalid", "operator"),
            hikvision_enabled=True,
        ),
    )
    _enter(monkeypatch, "1")
    assert module.main() == 0
    expected_install = installer.call_args
    expected_launch = launcher.call_args
    installer.reset_mock()
    launcher.reset_mock()
    process.wait.reset_mock()
    caplog.clear()
    process.wait.side_effect = (
        [KeyboardInterrupt(), exit_code] if interrupted else [exit_code]
    )
    menu = _enter(monkeypatch)
    hidden = Mock(side_effect=AssertionError("Unexpected token prompt"))
    monkeypatch.setattr("getpass.getpass", hidden)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    script = project / "scripts/deploy.py"
    monkeypatch.setattr(sys, "argv", [str(script), "--start"])

    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(script), run_name="__main__")

    assert result.value.code == exit_code
    menu.assert_not_called()
    hidden.assert_not_called()
    assert installer.call_args_list == [expected_install]
    assert launcher.call_args_list == [expected_launch]
    assert process.wait.call_count == (2 if interrupted else 1)
    assert "Hikvision password is missing." in caplog.text
    assert "HIKVISION_PASSWORD" not in launcher.call_args.kwargs["env"]
    assert "Launching bot. Waiting for Telegram startup. Logs:" in caplog.text
    assert _TOKEN not in caplog.text


@pytest.mark.parametrize(
    "failure",
    ["no-settings", "bad-settings", "not-saved", "missing", "invalid", "unavailable"],
)
def test_start_option_reports_missing_configuration_without_input(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    module, _, installer, launcher, _ = deployment
    directory, _, backend = settings_backend
    if failure != "no-settings":
        save_settings(
            directory,
            DeploymentSettings(
                recipients=(111111111, 222222222),
                telegram_token_saved=failure != "not-saved",
            ),
        )
    private_detail = "FICTIONAL_PRIVATE_CREDENTIAL_DETAIL"
    if failure == "bad-settings":
        (directory / "settings.json").write_text(private_detail, encoding="utf-8")
    elif failure == "invalid":
        save_token(directory, private_detail)
    elif failure == "unavailable":
        backend.get_password.side_effect = RuntimeError(private_detail)
    menu = _enter(monkeypatch)
    hidden = Mock(side_effect=AssertionError("Unexpected token prompt"))
    monkeypatch.setattr("getpass.getpass", hidden)

    assert module.main(["--start"]) == 1

    menu.assert_not_called()
    hidden.assert_not_called()
    installer.assert_not_called()
    launcher.assert_not_called()
    assert "uv run --no-project scripts/deploy.py" in caplog.text
    assert "without --start" in caplog.text
    expected_reason = {
        "no-settings": "First-time setup",
        "bad-settings": "Unable to load saved settings",
    }.get(failure, "Telegram token")
    assert expected_reason in caplog.text
    assert private_detail not in caplog.text


def test_start_option_checks_the_token_again_after_installing_dependencies(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, installer, launcher, _ = deployment
    directory, _, backend = settings_backend
    save_settings(
        directory,
        DeploymentSettings(recipients=(111111111,), telegram_token_saved=True),
    )
    save_token(directory, _TOKEN)

    def _install(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        backend.get_password.side_effect = None
        backend.get_password.return_value = None
        return subprocess.CompletedProcess([], 0)

    installer.side_effect = _install
    menu = _enter(monkeypatch)
    hidden = Mock(side_effect=AssertionError("Unexpected token prompt"))
    monkeypatch.setattr("getpass.getpass", hidden)

    assert module.main(["--start"]) == 1

    menu.assert_not_called()
    hidden.assert_not_called()
    installer.assert_called_once()
    launcher.assert_not_called()
    assert "Unable to read a valid saved Telegram token." in caplog.text


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_start_option_does_not_request_credential_store_unlock(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    platform: str,
) -> None:
    module, _, installer, launcher, _ = deployment
    directory, _, backend = settings_backend
    save_settings(
        directory,
        DeploymentSettings(recipients=(111111111,), telegram_token_saved=True),
    )
    monkeypatch.setattr(sys, "platform", platform)
    security = sys.modules["Security"]
    collection = sys.modules["secretstorage"].__dict__["Collection"].return_value
    collection.is_locked.return_value = True

    def _locked_read(*args: str) -> str:
        if platform == "darwin":
            assert not security.__dict__["SecKeychainGetUserInteractionAllowed"](None)[
                1
            ]
        raise RuntimeError("FICTIONAL_UNAVAILABLE_WITHOUT_UNLOCK")

    backend.get_password.side_effect = Mock(side_effect=_locked_read)
    menu = _enter(monkeypatch)
    hidden = Mock(side_effect=AssertionError("Unexpected token prompt"))
    monkeypatch.setattr("getpass.getpass", hidden)

    assert module.main(["--start"]) == 1

    if platform == "darwin":
        assert security.__dict__["SecKeychainGetUserInteractionAllowed"](None)[1]
        assert [
            call.args
            for call in security.__dict__[
                "SecKeychainSetUserInteractionAllowed"
            ].call_args_list
        ] == [(False,), (True,)]
    else:
        backend.get_password.assert_not_called()
        collection.unlock.assert_not_called()
        collection.search_items.assert_not_called()
    menu.assert_not_called()
    hidden.assert_not_called()
    installer.assert_not_called()
    launcher.assert_not_called()
    assert "Unable to read a valid saved Telegram token." in caplog.text


@pytest.mark.parametrize("blocked", ["hikvision-recorder", _TURN_ACCOUNT, None])
def test_start_option_skips_optional_credentials_that_require_approval(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    blocked: str | None,
) -> None:
    module, _, _, launcher, _ = deployment
    monkeypatch.setattr(sys, "platform", "darwin")
    directory, _, backend = settings_backend
    recorder = HikvisionRecorder("recorder.example.invalid", "operator")
    password = "FICTIONAL_RECORDER_PASSWORD"
    turn = CloudflareTurnConfig("FICTIONAL_KEY", "FICTIONAL_TURN_TOKEN")
    save_settings(
        directory,
        DeploymentSettings(
            recipients=(111111111,),
            telegram_token_saved=True,
            hikvision=recorder,
            hikvision_enabled=True,
            hikvision_viewer_emails=("viewer@gmail.com",),
            hikvision_turn_saved=True,
        ),
    )
    save_token(directory, _TOKEN)
    save_hikvision_password(directory, recorder, password)
    save_hikvision_turn(directory, turn)
    security = sys.modules["Security"]
    lookup = backend.get_password.side_effect
    approval = Mock()

    def _read(service: str, account: str) -> str | None:
        if account.split(":", 1)[0] == blocked:
            if not security.__dict__["SecKeychainGetUserInteractionAllowed"](None)[1]:
                raise RuntimeError("FICTIONAL_KEYCHAIN_ACCESS_DENIED")
            approval()
        result = lookup(service, account)
        assert result is None or isinstance(result, str)
        return result

    backend.get_password.side_effect = _read
    menu = _enter(monkeypatch)

    assert module.main(["--start"]) == 0

    approval.assert_not_called()
    menu.assert_not_called()
    env = launcher.call_args.kwargs["env"]
    assert env["TELEGRAM_BOT_TOKEN"] == _TOKEN
    if blocked == "hikvision-recorder":
        assert "HIKVISION_PASSWORD" not in env
        assert "Hikvision will be skipped." in caplog.text
    else:
        assert env["HIKVISION_PASSWORD"] == password
    if blocked is None:
        assert tuple(env[key] for key in _TURN_ENV) == (turn.key_id, turn.api_token)
    else:
        assert all(key not in env for key in _TURN_ENV)
    if blocked == _TURN_ACCOUNT:
        assert "Hikvision TURN is disabled" in caplog.text
    assert "FICTIONAL_KEYCHAIN_ACCESS_DENIED" not in caplog.text


@pytest.mark.parametrize(
    "yasno_enabled,deye_enabled",
    [(True, True), (True, False), (False, True), (False, False)],
)
def test_first_setup_prompts_in_order(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    yasno_enabled: bool,
    deye_enabled: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    deye_host = "logger.example.invalid" if deye_enabled else ""
    address = ["y", "Fictional Street", "7"] if yasno_enabled else ["n"]
    history_path = directory / "custom-notification-history.sqlite"
    answers = iter(
        [
            "1",
            _IDS,
            *address,
            deye_host,
            "",
            "http://recorder.example.invalid",
            "fictional-operator",
            "",
            *([str(history_path)] if yasno_enabled else []),
        ]
    )
    prompts = Mock()
    reader = Mock(side_effect=lambda prompt: next(answers))
    hidden = Mock(side_effect=[_TOKEN, "fictional-recorder-password"])
    prompts.attach_mock(reader, "input")
    prompts.attach_mock(hidden, "hidden")
    monkeypatch.setattr("builtins.input", reader)
    monkeypatch.setattr("getpass.getpass", hidden)

    assert module.main() == 0

    calls = [(call[0], call.args[0]) for call in prompts.mock_calls]
    assert [method for method, _ in calls[:3]] == ["input", "hidden", "input"]
    assert calls[2][1].startswith("Allowed numeric Telegram user IDs")
    assert calls[3][1] == "Enable YASNO schedules? [Y/n]: "
    if yasno_enabled:
        assert calls[4][1].endswith("Kyiv street: ")
        assert calls[5][1] == "House number: "
    deye_prompt = 6 if yasno_enabled else 4
    assert calls[deye_prompt][1].startswith("Deye logger IP or hostname")
    assert calls[deye_prompt + 1 : deye_prompt + 6] == [
        ("input", "Enable Hikvision? [Y/n]: "),
        ("input", "Hikvision recorder IP, hostname, or HTTP(S) URL: "),
        ("input", "Hikvision recorder username: "),
        ("hidden", "Hikvision recorder password (hidden): "),
        ("input", "Enable Hikvision remote viewing? [y/N]: "),
    ]
    if yasno_enabled:
        assert calls[-1][1].startswith("Notification history database")
        assert str(directory / "notification-history.sqlite") in calls[-1][1]
    assert len(calls) == deye_prompt + (7 if yasno_enabled else 6)
    config = load_config(launcher.call_args.kwargs["env"])
    saved = json.loads((directory / "settings.json").read_text(encoding="utf-8"))
    if yasno_enabled:
        assert config.yasno is not None and config.yasno.history_path == history_path
        assert saved["notification_history_path"] == str(history_path)
    else:
        assert config.yasno is None
        assert saved["notification_history_path"] is None
    assert (config.deye is not None) is deye_enabled
    assert config.hikvision is not None
    assert f"YASNO: {'enabled' if yasno_enabled else 'disabled'}." in caplog.text
    assert "Telegram token: configured." in caplog.text


@pytest.mark.parametrize(
    "action",
    [
        "host",
        "history",
        "existing-history",
        "legacy-history",
        "interrupted-legacy-history",
        "token",
    ],
)
def test_settings_edits_only_the_selected_value(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    module, _, installer, launcher, _ = deployment
    directory, _, backend = settings_backend
    _enter(
        monkeypatch, "1", _IDS, "Fictional Street", "7", "logger.example.invalid", ""
    )
    assert module.main() == 0
    path = directory / "settings.json"
    expected = json.loads(path.read_text(encoding="utf-8"))
    new_history = directory / "new-history.sqlite"
    new_token = "123456:FICTIONAL_REPLACEMENT"
    replacement = _TOKEN
    if action == "host":
        choice = ["6", "new-logger.example.invalid"]
        expected["deye_host"] = "new-logger.example.invalid"
        prompt = "Deye logger IP or hostname"
    elif action.endswith("history"):
        if action != "history":
            with History(new_history) as history:
                assert history.claim("existing-event", 111111111)
        if action in ("legacy-history", "interrupted-legacy-history"):
            with closing(sqlite3.connect(new_history)) as database:
                database.execute("PRAGMA user_version = 0")
                if action == "interrupted-legacy-history":
                    database.execute("DROP TABLE markers")
        choice = ["7", str(new_history)]
        expected["notification_history_path"] = str(new_history)
        prompt = "Notification history database"
    else:
        choice = ["1"]
        replacement = new_token
        prompt = "Replace the saved Telegram token?"
    hidden = Mock(return_value=new_token)
    monkeypatch.setattr("getpass.getpass", hidden)
    reader = _enter(
        monkeypatch, "2", *choice, "y" if action == "token" else "", "0", "1"
    )

    assert module.main() == 0

    assert reader.call_args_list[2].args[0].startswith(prompt)
    assert reader.call_count == len(choice) + 4
    assert hidden.call_count == (1 if action == "token" else 0)
    assert installer.call_count == 3
    assert json.loads(path.read_text(encoding="utf-8")) == expected
    assert backend.set_password.call_count == (2 if action == "token" else 1)
    env = launcher.call_args.kwargs["env"]
    assert env["TELEGRAM_BOT_TOKEN"] == replacement
    assert env["DEYE_HOST"] == expected["deye_host"]
    assert env["NOTIFICATION_HISTORY_PATH"] == expected["notification_history_path"]
    if action == "history":
        assert not new_history.exists()
    elif action.endswith("history"):
        with History(new_history) as history:
            assert history.outcome("existing-event", 111111111) == "unconfirmed"
            assert not history.claim("existing-event", 111111111)
            history.set_marker("recovered", "true")
        with closing(sqlite3.connect(new_history)) as database:
            assert database.execute(
                "SELECT identity, recipient FROM notifications"
            ).fetchall() == [("existing-event", 111111111)]
            assert database.execute("SELECT name, value FROM markers").fetchall() == [
                ("recovered", "true")
            ]
            if action in ("legacy-history", "interrupted-legacy-history"):
                assert database.execute("PRAGMA user_version").fetchone() == (0,)


def _interrupt_history_write(path: Path) -> None:
    database = sqlite3.connect(path)
    database.execute("PRAGMA journal_mode=DELETE")
    database.execute("PRAGMA synchronous=FULL")
    # Make the transaction write pages to disk before the abrupt exit.
    database.execute("PRAGMA cache_size=2")
    database.execute("BEGIN IMMEDIATE")
    database.execute(
        "UPDATE notifications SET outcome=? WHERE identity=?",
        ("interrupted-write", "retained-event"),
    )
    database.executemany(
        "INSERT INTO markers VALUES (?, ?)",
        ((str(index), "x" * 8192) for index in range(40)),
    )
    os._exit(0)


def test_first_setup_recovers_history_after_an_interrupted_transaction(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    history_path = tmp_path / "previous release history.sqlite"
    with History(history_path) as history:
        assert history.claim("retained-event", 111111111)

    process = multiprocessing.get_context("spawn").Process(
        target=_interrupt_history_write, args=(history_path,)
    )
    process.start()
    try:
        process.join(timeout=10)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        process.close()

    with closing(
        sqlite3.connect(f"{history_path.as_uri()}?mode=ro", uri=True)
    ) as database:
        with pytest.raises(sqlite3.OperationalError) as error:
            database.execute("SELECT outcome FROM notifications")
        assert error.value.sqlite_errorname == "SQLITE_READONLY_ROLLBACK"

    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", str(history_path))

    assert module.main() == 0

    settings = json.loads((directory / "settings.json").read_text(encoding="utf-8"))
    assert settings["notification_history_path"] == str(history_path)
    assert launcher.call_args.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
        history_path
    )
    assert not history_path.with_name(f"{history_path.name}-journal").exists()
    with History(history_path) as history:
        assert history.outcome("retained-event", 111111111) == "unconfirmed"
        assert history.marker("0") is None
        assert not history.claim("retained-event", 111111111)


def test_first_setup_validates_unc_history_without_a_uri_authority(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module, _, _, launcher, _ = deployment
    history_path = tmp_path / "existing history.sqlite"
    with History(history_path) as history:
        assert history.claim("retained-event", 111111111)
    monkeypatch.setattr(
        Path,
        "as_uri",
        Mock(return_value="file://files.example.invalid/share/history%20%23%25.sqlite"),
    )
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", str(history_path))

    with closing(sqlite3.connect(history_path)) as database:
        connect = Mock(return_value=database)
        monkeypatch.setattr("sqlite3.connect", connect)
        assert module.main() == 0

    connect.assert_called_once_with(
        "file:////files.example.invalid/share/history%20%23%25.sqlite?mode=rw",
        uri=True,
    )
    assert launcher.call_args.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
        history_path
    )


@pytest.mark.parametrize(
    ("file_kind", "error"),
    [
        ("text", "Choose a valid SQLite history database or a new file."),
        ("schema", "The history database schema is incompatible."),
        ("normalized-path", "The history database schema is incompatible."),
        ("extra-unique", "The history database schema is incompatible."),
        ("claim-constraint", "The history database cannot reserve notifications."),
        ("result-retry", "The history database cannot record delivery results."),
        ("result-update", "The history database cannot record delivery results."),
        ("marker-insert", "The history database cannot write schedule markers."),
        ("marker-update", "The history database cannot write schedule markers."),
        ("missing-versioned-markers", "The history database schema is incompatible."),
        ("version", "The history database schema version is unsupported."),
        ("directory", "Cannot write to the selected history location."),
        ("read-only", "Cannot write to the selected history location."),
    ],
)
def test_edit_history_path_rejects_an_unusable_destination(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    file_kind: str,
    error: str,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    settings = directory / "settings.json"
    previous = settings.read_bytes()
    invalid_file = directory / "unusable-history.sqlite"
    write_probe_cases = ("result-update", "marker-insert", "marker-update")
    if file_kind == "text":
        invalid_file.write_bytes(b"Fictional non-database content")
    elif file_kind in ("schema", "normalized-path"):
        with closing(sqlite3.connect(invalid_file)) as database:
            database.execute("CREATE TABLE markers (unrelated TEXT)")
            database.execute("PRAGMA user_version = 1")
            assert database.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
    elif file_kind in ("claim-constraint", "result-retry"):
        constraint = (
            "outcome != 'unconfirmed'"
            if file_kind == "claim-constraint"
            else "outcome != 'confirmed' OR attempts = 1"
        )
        with closing(sqlite3.connect(invalid_file)) as database:
            database.executescript(
                f"""
                CREATE TABLE notifications (
                    identity TEXT NOT NULL,
                    recipient INTEGER NOT NULL,
                    outcome TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (identity, recipient),
                    CHECK ({constraint})
                );
                CREATE TABLE markers (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                PRAGMA user_version = 1;
                """
            )
            assert database.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
    elif file_kind in (
        "version",
        "extra-unique",
        "missing-versioned-markers",
        "read-only",
        *write_probe_cases,
    ):
        with History(invalid_file) as history:
            assert history.claim("existing-event", 111111111)
            if file_kind in write_probe_cases:
                history.set_marker("existing-marker", "true")
        if file_kind == "version":
            with closing(sqlite3.connect(invalid_file)) as database:
                database.execute("PRAGMA user_version = 99")
        elif file_kind == "extra-unique":
            with closing(sqlite3.connect(invalid_file)) as database:
                database.execute(
                    "CREATE UNIQUE INDEX identity_only ON notifications(identity)"
                )
        elif file_kind == "missing-versioned-markers":
            with closing(sqlite3.connect(invalid_file)) as database:
                database.execute("DROP TABLE markers")
        elif file_kind == "result-update":
            with closing(sqlite3.connect(invalid_file)) as database:
                database.execute(
                    """
                    CREATE TRIGGER block_result_write BEFORE UPDATE ON notifications
                    BEGIN
                        SELECT RAISE(ABORT, 'Fictional result write blocked');
                    END
                    """
                )
        elif file_kind in ("marker-insert", "marker-update"):
            operation = "INSERT" if file_kind == "marker-insert" else "UPDATE"
            with closing(sqlite3.connect(invalid_file)) as database:
                database.execute(
                    f"""
                    CREATE TRIGGER block_marker_write BEFORE {operation} ON markers
                    BEGIN
                        SELECT RAISE(ABORT, 'Fictional marker write blocked');
                    END
                    """
                )
        else:
            open_file = Path.open

            def _open(
                self: Path, mode: str = "r", *args: Any, **kwargs: Any
            ) -> IO[Any]:
                if self == invalid_file and mode == "r+b":
                    raise PermissionError("Fictional file permission error")
                return open_file(self, mode, *args, **kwargs)

            monkeypatch.setattr(Path, "open", _open)
    if file_kind == "directory":
        monkeypatch.setattr(
            "tempfile.NamedTemporaryFile",
            Mock(side_effect=PermissionError("Fictional directory permission error")),
        )
    contents = invalid_file.read_bytes() if invalid_file.exists() else None
    entered_path = invalid_file
    if file_kind == "normalized-path":
        entered_path = directory / "missing" / ".." / invalid_file.name
    _enter(monkeypatch, "2", "7", str(entered_path), "0", "1")

    assert module.main() == 0

    assert error in caplog.text
    assert "Settings saved." not in caplog.text
    assert str(invalid_file) not in caplog.text
    assert settings.read_bytes() == previous
    if contents is None:
        assert not invalid_file.exists()
    elif file_kind == "result-retry":
        with closing(sqlite3.connect(invalid_file)) as database:
            assert database.execute("SELECT * FROM notifications").fetchall() == []
            assert database.execute("SELECT * FROM markers").fetchall() == []
    elif file_kind in write_probe_cases:
        with closing(sqlite3.connect(invalid_file)) as database:
            assert database.execute(
                "SELECT identity, recipient, outcome, attempts FROM notifications"
            ).fetchall() == [("existing-event", 111111111, "unconfirmed", 0)]
            assert database.execute("SELECT name, value FROM markers").fetchall() == [
                ("existing-marker", "true")
            ]
    else:
        assert invalid_file.read_bytes() == contents
    assert launcher.call_args.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
        directory / "notification-history.sqlite"
    )


@pytest.mark.parametrize("replace_probe", [False, True])
def test_new_history_path_rejected_by_sqlite_keeps_previous_setting(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    replace_probe: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    settings = directory / "settings.json"
    previous = settings.read_bytes()
    candidate = directory / "new-history #%.sqlite"
    replacement = directory / "concurrent-file.sqlite"
    replacement.write_bytes(b"Fictional file created separately")
    expected_uri = f"{candidate.resolve().as_uri()}?mode=rw"

    def _reject(database: str, *, uri: bool) -> sqlite3.Connection:
        assert database == expected_uri and uri
        assert candidate.is_file()
        if replace_probe:
            replacement.replace(candidate)
        raise sqlite3.OperationalError("Fictional SQLite open error")

    connect = Mock(side_effect=_reject)
    monkeypatch.setattr(sqlite3, "connect", connect)
    _enter(monkeypatch, "2", "7", str(candidate), "0", "1")

    assert module.main() == 0

    connect.assert_called_once_with(expected_uri, uri=True)
    assert settings.read_bytes() == previous
    assert str(candidate) not in caplog.text
    assert "Fictional SQLite open error" not in caplog.text
    assert launcher.call_args.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
        directory / "notification-history.sqlite"
    )
    if replace_probe:
        assert candidate.read_bytes() == b"Fictional file created separately"
        assert "The selected history file changed during validation." in caplog.text
    else:
        assert not candidate.exists()
        assert "Cannot write to the selected history location." in caplog.text


def test_first_setup_accepts_an_empty_writable_history_file(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module, _, _, launcher, _ = deployment
    history_path = tmp_path / "empty-history.sqlite"
    history_path.touch()
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", str(history_path))

    assert module.main() == 0

    assert launcher.call_args.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
        history_path
    )
    assert history_path.stat().st_size == 0
    with History(history_path) as history:
        assert history.claim("event", 111111111)
    with closing(sqlite3.connect(history_path)) as database:
        assert database.execute("PRAGMA user_version").fetchone() == (1,)


@pytest.mark.parametrize(
    ("filename", "use_symlink"),
    [
        ("settings.json", False),
        ("SETTINGS.JSON", False),
        ("settings.lock", False),
        ("SETTINGS.LOCK", False),
        ("SETTINGS.LOCK", True),
        (HIKVISION_RECORDING_LINKS_FILENAME, False),
    ],
)
def test_first_setup_reserves_launcher_files(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    filename: str,
    use_symlink: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    candidate = directory / filename
    if use_symlink:
        directory.mkdir(parents=True)
        alias = directory / "history-alias.sqlite"
        _symlink(alias, candidate)
        candidate = alias
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", str(candidate))

    assert module.main() == 1

    assert (
        "Choose a history file separate from the launcher's internal files."
        in caplog.text
    )
    assert str(candidate) not in caplog.text
    assert not (directory / "settings.json").exists()
    assert not (directory / "settings.lock").exists()
    backend.set_password.assert_not_called()
    launcher.assert_not_called()


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        if os.name != "nt":
            raise
        pytest.skip("Creating symlinks is unavailable on this Windows runner")


@pytest.mark.parametrize("target_kind", ["missing", "denied", "writable"])
def test_edit_history_path_checks_the_directory_of_a_symlink_target(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    target_kind: str,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    settings = directory / "settings.json"
    previous = settings.read_bytes()
    target_dir = directory / "target"
    target = target_dir / "history.sqlite"
    alias = directory / "alias.sqlite"
    _symlink(alias, target)
    if target_kind != "missing":
        target_dir.mkdir()
    if target_kind == "denied":
        check_write = Mock(side_effect=PermissionError("Fictional target permission"))
        monkeypatch.setattr("tempfile.NamedTemporaryFile", check_write)
    confirmation = ["y"] if target_kind == "writable" else []
    _enter(monkeypatch, "2", "7", str(alias), *confirmation, "0", "1")

    assert module.main() == 0

    expected_history_path = directory / "notification-history.sqlite"
    if target_kind == "denied":
        assert "Cannot write to the selected history location." in caplog.text
        check_write.assert_called_once_with(dir=target_dir.resolve())
    elif target_kind == "missing":
        assert "The history file's parent directory must already exist." in caplog.text
        assert not target_dir.exists()
    else:
        expected_history_path = alias
        changed = json.loads(previous)
        changed["notification_history_path"] = str(alias)
        assert json.loads(settings.read_bytes()) == changed
    if target_kind != "writable":
        assert settings.read_bytes() == previous
    assert not target.exists()
    assert launcher.call_args.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
        expected_history_path
    )


@pytest.mark.parametrize("stored_path", [False, True])
def test_history_path_with_nul_reports_a_safe_error(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stored_path: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    path = directory / "settings.json"
    invalid = str(directory / "private\x00history.sqlite")
    launcher.reset_mock()
    if stored_path:
        settings = json.loads(path.read_text(encoding="utf-8"))
        settings["notification_history_path"] = invalid
        path.write_text(json.dumps(settings), encoding="utf-8")
        _enter(monkeypatch, "1")
    else:
        _enter(monkeypatch, "2", "7", invalid, "0", "0")
    previous = path.read_bytes()

    assert module.main() == (1 if stored_path else 0)

    expected = (
        "Unable to load saved settings."
        if stored_path
        else "The history database path could not be resolved."
    )
    assert expected in caplog.text
    assert "history.sqlite" not in caplog.text
    assert path.read_bytes() == previous
    launcher.assert_not_called()


def test_edit_history_path_rejects_cyclic_symlink_and_stays_in_menu(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    settings = directory / "settings.json"
    previous = settings.read_bytes()
    loop = directory / "history-loop.sqlite"
    _symlink(loop, loop)
    _enter(monkeypatch, "2", "7", str(loop), "0", "1")

    assert module.main() == 0

    assert "The history database path could not be resolved." in caplog.text
    assert str(loop) not in caplog.text
    assert settings.read_bytes() == previous
    assert launcher.call_args.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
        directory / "notification-history.sqlite"
    )


@pytest.mark.parametrize(
    "filename", ["settings.lock", HIKVISION_RECORDING_LINKS_FILENAME]
)
def test_start_preserves_history_except_launcher_lock_file(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    filename: str,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    db_path = directory / filename
    with History(db_path) as history:
        assert history.claim("existing-event", 111111111)
    contents = db_path.read_bytes()
    settings_path = directory / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["notification_history_path"] = str(db_path)
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    launcher.reset_mock()
    _enter(monkeypatch, "1")

    result = module.main()
    assert str(db_path) not in caplog.text
    assert db_path.read_bytes() == contents
    if filename != "settings.lock":
        assert result == 0
        assert launcher.call_args.kwargs["env"]["NOTIFICATION_HISTORY_PATH"] == str(
            db_path
        )
        return

    assert result == 1
    assert (
        "Choose a history file separate from the launcher's internal files."
        in caplog.text
    )
    launcher.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "interrupted_transaction"),
    [
        (HIKVISION_RECORDING_LINKS_FILENAME, False),
        (HIKVISION_RECORDING_LINKS_FILENAME, True),
        (f"{HIKVISION_RECORDING_LINKS_FILENAME}-journal", False),
        (f"{HIKVISION_RECORDING_LINKS_FILENAME}-wal", False),
        ("custom-history.sqlite", False),
    ],
)
async def test_recording_during_yasno_pause_preserves_saved_history(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    interrupted_transaction: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    settings = load_settings(directory)
    assert settings is not None and settings.yasno is not None
    saved_history = directory / filename
    saved_history.touch()
    recorder = HikvisionRecorder("recorder.example.invalid", "fictional-operator")
    viewers = ("hnb.fixture.first.a9317c08@gmail.com",)
    save_settings(
        directory,
        replace(
            settings,
            yasno=replace(settings.yasno, history_path=saved_history),
            hikvision=recorder,
            hikvision_enabled=True,
            hikvision_viewer_emails=viewers,
        ),
    )
    save_hikvision_password(directory, recorder, "fictional-recorder-password")

    _enter(monkeypatch, "2", "3", "n", "y", "0", "1")
    assert module.main() == 0
    config = load_config(launcher.call_args.kwargs["env"])
    assert config.yasno is None
    assert config.hikvision is not None and config.hikvision.viewer_emails == viewers
    ready = asyncio.Event()

    async def camera_sources(self: HikvisionClient) -> dict[int, CameraSource]:
        ready.set()
        return {2: CameraSource("fixture-device", 1, "Entry")}

    services: list[HikvisionRecordings] = []

    def capture_service(*args: Any, **kwargs: Any) -> HikvisionRecordings:
        service = HikvisionRecordings(*args, **kwargs)
        services.append(service)
        return service

    monkeypatch.setattr(HikvisionClient, "camera_sources", camera_sources)
    monkeypatch.setattr("app.bot.application.HikvisionRecordings", capture_service)

    async def recording_ffmpeg() -> str:
        return "fictional-ffmpeg"

    monkeypatch.setattr(
        "app.bot.hikvision_recording.recording_ffmpeg", recording_ffmpeg
    )

    async def record_event(runtime: Config) -> bool:
        services.clear()
        ready.clear()
        build_application(runtime)
        for service in services:
            await service.start()
            try:
                await asyncio.wait_for(ready.wait(), timeout=2)
                event = CameraEvent(
                    2,
                    datetime.now(UTC) + timedelta(seconds=1),
                    EventKind.INTRUSION,
                    "Entry",
                )
                assert service.register(event) is not None
            finally:
                await service.stop()
        return bool(services)

    recording_enabled = await record_event(config)

    _enter(monkeypatch, "2", "3", "y", "y", "0", "1")
    assert module.main() == 0
    resumed = load_config(launcher.call_args.kwargs["env"])
    assert resumed.yasno is not None and resumed.yasno.history_path == saved_history
    with History(saved_history) as history:
        assert history.claim("retained-event", 111111111)
    assert recording_enabled == (filename == "custom-history.sqlite")
    if recording_enabled:
        assert (directory / HIKVISION_RECORDING_LINKS_FILENAME).stat().st_size > 0
    else:
        new_history = directory / "new-history.sqlite"
        _enter(monkeypatch, "2", "7", str(new_history), "y", "0", "1")
        assert module.main() == 0
        relocated = load_config(launcher.call_args.kwargs["env"])
        assert (
            relocated.yasno is not None and relocated.yasno.history_path == new_history
        )
        original_paths = [saved_history]
        if interrupted_transaction:
            process = multiprocessing.get_context("spawn").Process(
                target=_interrupt_history_write, args=(saved_history,)
            )
            process.start()
            try:
                process.join(timeout=10)
                assert process.exitcode == 0
            finally:
                if process.is_alive():
                    process.kill()
                    process.join(timeout=5)
                process.close()
            original_paths.append(
                saved_history.with_name(saved_history.name + "-journal")
            )
        original_contents = [path.read_bytes() for path in original_paths]
        assert await record_event(relocated)
        assert [path.read_bytes() for path in original_paths] == original_contents

        with History(saved_history) as history:
            assert not history.claim("retained-event", 111111111)

        saved_history.replace(new_history)
        assert await record_event(relocated)
        assert (directory / HIKVISION_RECORDING_LINKS_FILENAME).stat().st_size > 0
        with History(new_history) as history:
            assert not history.claim("retained-event", 111111111)


def test_cancelling_settings_edits_keeps_previous_settings_and_token(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    _enter(
        monkeypatch, "1", _IDS, "Fictional Street", "7", "logger.example.invalid", ""
    )
    assert module.main() == 0
    path = directory / "settings.json"
    previous = path.read_bytes()
    monkeypatch.setattr(
        "getpass.getpass", Mock(return_value="123456:FICTIONAL_REPLACEMENT")
    )
    _enter(monkeypatch, "2", "6", "new-logger.example.invalid", "n", "1", "n", "0", "1")

    assert module.main() == 0

    assert path.read_bytes() == previous
    backend.set_password.assert_called_once()
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == _TOKEN


def test_macos_failed_keychain_update_preserves_previous_token(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    _, _, backend = settings_backend
    monkeypatch.setattr(sys, "platform", "darwin")
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    security = sys.modules["Security"]
    security.SecItemUpdate.side_effect = None
    security.SecItemUpdate.return_value = -25293

    def _fail_after_delete(service: str, username: str, _token: str) -> None:
        backend.delete_password(service, username)
        raise PermissionError("FICTIONAL_BACKEND_FAILURE")

    backend.set_password.side_effect = _fail_after_delete
    new_token = "123456:FICTIONAL_REPLACEMENT"
    monkeypatch.setattr("getpass.getpass", Mock(return_value=new_token))
    _enter(monkeypatch, "2", "1", "y", "0", "1")

    assert module.main() == 0

    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == _TOKEN
    assert security.SecItemUpdate.call_count == 2
    security.SecItemAdd.assert_called_once()
    backend.delete_password.assert_not_called()
    assert "The system credential store is unavailable." in caplog.text
    assert _TOKEN not in caplog.text and new_token not in caplog.text


def test_windows_replace_updates_primary_and_removes_legacy_copy(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, _, launcher, _ = deployment
    _, _, backend = settings_backend
    monkeypatch.setattr(sys, "platform", "win32")
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    service, account = _stored_token_identity(backend)
    legacy = f"{account}@{service}"
    backend.set_password(legacy, account, _TOKEN)
    new_token = "123456:FICTIONAL_REPLACEMENT"
    monkeypatch.setattr("getpass.getpass", Mock(return_value=new_token))
    _enter(monkeypatch, "2", "1", "y", "0", "1")

    assert module.main() == 0

    assert service.startswith(f"{_TOKEN_SERVICE}:")
    assert account == _TOKEN_ACCOUNT
    assert backend.get_password(service, account) == new_token
    assert backend.get_password(legacy, account) is None
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == new_token
    native = sys.modules["win32ctypes.pywin32.win32cred"]
    assert [call.args[0]["TargetName"] for call in native.CredWrite.call_args_list] == [
        service
    ] * 2


@pytest.mark.parametrize("forget_first", [False, True])
def test_windows_start_never_recovers_legacy_copy_when_primary_is_absent(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    forget_first: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    _, _, backend = settings_backend
    monkeypatch.setattr(sys, "platform", "win32")
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    service, account = _stored_token_identity(backend)
    legacy = f"{account}@{service}"
    backend.set_password(legacy, account, _TOKEN)
    backend.delete_password(service, account)
    if forget_first:
        _enter(monkeypatch, "2", "8", "0", "0")
        assert module.main() == 0
        assert backend.get_password(legacy, account) is None

    new_token = "123456:FICTIONAL_REPLACEMENT"
    hidden = Mock(return_value=new_token)
    monkeypatch.setattr("getpass.getpass", hidden)
    reader = _enter(monkeypatch, "1")
    assert module.main() == 0

    hidden.assert_called_once()
    reader.assert_called_once()
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == new_token
    assert backend.get_password(legacy, account) is None


def test_replace_token_requires_first_setup(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, _, _ = deployment
    directory, _, backend = settings_backend
    hidden = Mock(side_effect=AssertionError("Do not prompt before first setup"))
    monkeypatch.setattr("getpass.getpass", hidden)
    _enter(monkeypatch, "2", "1", "0", "0")

    assert module.main() == 0

    hidden.assert_not_called()
    backend.set_password.assert_not_called()
    assert "Select Start to complete the initial setup first." in caplog.text
    assert not (directory / "settings.json").exists()


def test_history_path_visible_in_setup_but_absent_from_start_diagnostics(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module, _, _, _, _ = deployment
    directory, _, _ = settings_backend
    history = directory / "private-history.sqlite"
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", str(history))
    assert module.main() == 0
    assert str(history) in capsys.readouterr().out
    assert str(history) not in caplog.text
    caplog.clear()
    _enter(monkeypatch, "1")

    assert module.main() == 0

    assert str(history) not in capsys.readouterr().out
    assert str(history) not in caplog.text
    assert "YASNO history configured." in caplog.text


def test_saved_settings_start_with_one_time_token_when_keyring_is_locked(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    path = directory / "settings.json"
    previous = path.read_bytes()
    backend.get_password.reset_mock()
    backend.get_password.side_effect = RuntimeError("FICTIONAL_PRIVATE_BACKEND_DETAIL")
    token = "123456:FICTIONAL_ONE_TIME"
    hidden = Mock(return_value=token)
    monkeypatch.setattr("getpass.getpass", hidden)
    reader = _enter(monkeypatch, "1")

    assert module.main() == 0

    reader.assert_called_once()
    hidden.assert_called_once()
    assert backend.get_password.call_count == 2
    backend.set_password.assert_called_once()
    assert path.read_bytes() == previous
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == token
    assert "FICTIONAL_PRIVATE_BACKEND_DETAIL" not in caplog.text
    assert token not in caplog.text


def test_partial_reset_does_not_activate_old_token_for_new_settings(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    identity = _stored_token_identity(backend)

    delete = backend.delete_password.side_effect
    save = backend.set_password.side_effect
    backend.delete_password.side_effect = PermissionError("Fictional locked store")
    _enter(monkeypatch, "2", "9", "y", "0", "0")
    assert module.main() == 0
    path = directory / "settings.json"
    assert not path.exists()
    new_token = "123456:FICTIONAL_NEW_TOKEN"
    hidden = Mock(return_value=new_token)
    monkeypatch.setattr("getpass.getpass", hidden)
    backend.set_password.side_effect = PermissionError("Fictional locked store")
    _enter(monkeypatch, "1", "333333333", "n", "")
    assert module.main() == 0
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == new_token

    backend.delete_password.side_effect = delete
    backend.set_password.side_effect = save
    assert backend.get_password(*identity) == _TOKEN
    hidden.reset_mock()
    reader = _enter(monkeypatch, "1")
    assert module.main() == 0

    reader.assert_called_once()
    hidden.assert_called_once()
    env = launcher.call_args.kwargs["env"]
    assert env["TELEGRAM_BOT_TOKEN"] == new_token
    assert env["ALLOWED_TELEGRAM_USER_IDS"] == "333333333"
    assert json.loads(path.read_text(encoding="utf-8"))["telegram_token_saved"] is True
    hidden.reset_mock()
    _enter(monkeypatch, "1")
    assert module.main() == 0
    hidden.assert_not_called()
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == new_token


def test_saved_settings_without_token_marker_prompt_once(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    path = directory / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    del settings["telegram_token_saved"]
    path.write_text(json.dumps(settings), encoding="utf-8")
    token = "123456:FICTIONAL_CONFIRMED_TOKEN"
    hidden = Mock(return_value=token)
    monkeypatch.setattr("getpass.getpass", hidden)
    _enter(monkeypatch, "1")
    assert module.main() == 0
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == token
    _enter(monkeypatch, "1")
    assert module.main() == 0
    hidden.assert_called_once()


def test_linux_data_directories_do_not_share_tokens(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, _, launcher, _ = deployment
    first_directory, user_data_dir, _ = settings_backend
    monkeypatch.setattr(sys, "platform", "linux")
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    user_data_dir.return_value = str(
        first_directory.parent / "second" / "home-notify-bot"
    )
    second_token = "123456:FICTIONAL_OTHER_BOT"
    monkeypatch.setattr("getpass.getpass", Mock(return_value=second_token))
    _enter(monkeypatch, "1", "222222222", "n", "")
    assert module.main() == 0
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == second_token

    user_data_dir.return_value = str(first_directory)
    hidden = Mock(
        side_effect=AssertionError("Expected the first profile's saved token")
    )
    monkeypatch.setattr("getpass.getpass", hidden)
    _enter(monkeypatch, "1")
    assert module.main() == 0
    env = launcher.call_args.kwargs["env"]
    assert env["TELEGRAM_BOT_TOKEN"] == _TOKEN
    assert env["ALLOWED_TELEGRAM_USER_IDS"] == "111111111"


def test_upgrade_from_shared_credential_prompts_only_for_token(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, _, launcher, _ = deployment
    _, _, backend = settings_backend
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    backend.delete_password(*_stored_token_identity(backend))
    backend.set_password(_TOKEN_SERVICE, _TOKEN_ACCOUNT, _TOKEN)
    token = "123456:FICTIONAL_SCOPED_TOKEN"
    hidden = Mock(return_value=token)
    monkeypatch.setattr("getpass.getpass", hidden)

    reader = _enter(monkeypatch, "1")
    assert module.main() == 0

    reader.assert_called_once()
    hidden.assert_called_once()
    env = launcher.call_args.kwargs["env"]
    assert env["TELEGRAM_BOT_TOKEN"] == token
    assert env["ALLOWED_TELEGRAM_USER_IDS"] == "111111111"
    assert backend.get_password(_TOKEN_SERVICE, _TOKEN_ACCOUNT) == _TOKEN
    hidden.reset_mock()
    _enter(monkeypatch, "1")
    assert module.main() == 0
    hidden.assert_not_called()
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == token


@pytest.mark.parametrize("setup_complete", [False, True])
def test_concurrent_recipient_change_stops_start_without_overwriting_settings(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    setup_complete: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    path = directory / "settings.json"
    current = json.loads(path.read_text(encoding="utf-8"))
    current["telegram_token_saved"] = False
    if setup_complete:
        path.write_text(json.dumps(current), encoding="utf-8")
    else:
        path.unlink()
    launcher.reset_mock()
    backend.set_password.reset_mock()

    def _token_during_edit(_prompt: str) -> str:
        current["allowed_telegram_user_ids"] = [333333333]
        path.write_text(json.dumps(current), encoding="utf-8")
        return "123456:FICTIONAL_PENDING_TOKEN"

    monkeypatch.setattr("getpass.getpass", _token_during_edit)
    _enter(monkeypatch, "1", *([] if setup_complete else ["111111111", "n", ""]))

    assert module.main() == 1

    assert json.loads(path.read_text(encoding="utf-8")) == current
    assert "Settings changed in another session." in caplog.text
    launcher.assert_not_called()
    backend.set_password.assert_not_called()


@pytest.mark.parametrize("initially_locked", [False, True])
def test_start_preserves_token_saved_in_settings_during_its_prompt(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    initially_locked: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    identity = _stored_token_identity(backend)
    settings = directory / "settings.json"
    previous = settings.read_bytes()
    _enter(monkeypatch, "2", "8", "0", "0")
    assert module.main() == 0
    assert backend.get_password(*identity) is None
    launcher.reset_mock()
    backend.set_password.reset_mock()
    read_credential = backend.get_password.side_effect
    if initially_locked:
        backend.get_password.side_effect = PermissionError("Fictional locked store")
    newer_token = "123456:FICTIONAL_NEWER_TOKEN"

    def _token_entered_after_settings_update(_prompt: str) -> str:
        backend.get_password.side_effect = read_credential
        with monkeypatch.context() as second_session:
            second_session.setattr("getpass.getpass", Mock(return_value=newer_token))
            _enter(second_session, "2", "1", "y", "0", "0")
            assert module.main() == 0
        return "123456:FICTIONAL_PENDING_TOKEN"

    monkeypatch.setattr("getpass.getpass", _token_entered_after_settings_update)
    _enter(monkeypatch, "1")

    assert module.main() == 1

    message = (
        "A saved Telegram token is now available. Retry Start."
        if initially_locked
        else "The saved Telegram token changed. Retry Start."
    )
    assert message in caplog.text
    assert newer_token not in caplog.text
    assert settings.read_bytes() == previous
    backend.set_password.assert_called_once_with(*identity, newer_token)
    launcher.assert_not_called()
    hidden = Mock(side_effect=AssertionError("Expected the new stored token"))
    monkeypatch.setattr("getpass.getpass", hidden)
    _enter(monkeypatch, "1")
    assert module.main() == 0
    hidden.assert_not_called()
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == newer_token


@pytest.mark.parametrize("history_kind", ["default", "custom", "legacy"])
def test_new_release_directory_preserves_settings_and_history(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    history_kind: str,
) -> None:
    module, project, installer, launcher, _ = deployment
    directory, _, backend = settings_backend
    history_path = directory / "notification-history.sqlite"
    if history_kind == "legacy":
        old_release = tmp_path / "Previous release before persistent setup"
        old_release.mkdir()
        history_path = old_release / "notification-history.sqlite"
        with History(history_path) as history:
            assert history.claim("legacy-event", 111111111)
    elif history_kind == "custom":
        history_path = tmp_path / "custom-history.sqlite"
    _enter(
        monkeypatch,
        "1",
        _IDS,
        "Fictional Street",
        "7",
        "logger.example.invalid",
        "" if history_kind == "default" else str(history_path),
    )
    assert module.main() == 0
    first = load_config(launcher.call_args.kwargs["env"])
    assert first.yasno is not None and first.yasno.history_path == history_path
    if history_kind != "legacy":
        with History(history_path) as history:
            assert history.claim("legacy-event", 111111111)
    previous = (directory / "settings.json").read_bytes()

    second_release = tmp_path / "New release with a different name"
    shutil.copytree(project, second_release)
    new_module = _load_release(second_release)
    monkeypatch.setenv("DEYE_HOST", "different-inherited.example.invalid")
    monkeypatch.setenv("NOTIFICATION_HISTORY_PATH", str(tmp_path / "wrong.sqlite"))
    hidden = Mock(side_effect=AssertionError("The saved token should be reused"))
    monkeypatch.setattr("getpass.getpass", hidden)
    reader = _enter(monkeypatch, "1")

    assert new_module.main() == 0

    reader.assert_called_once()
    hidden.assert_not_called()
    backend.set_password.assert_called_once()
    assert installer.call_count == 3
    assert launcher.call_args.kwargs["cwd"] == second_release
    assert load_config(launcher.call_args.kwargs["env"]) == first
    assert (directory / "settings.json").read_bytes() == previous
    with History(history_path) as history:
        assert not history.claim("legacy-event", 111111111)


def test_disabling_integrations_persists_without_discarding_the_history_path(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    _enter(
        monkeypatch, "1", _IDS, "Fictional Street", "7", "logger.example.invalid", ""
    )
    assert module.main() == 0
    monkeypatch.setenv("DEYE_HOST", "other.example.invalid")
    monkeypatch.setenv("DEYE_PORT", "1502")
    monkeypatch.setenv("YASNO_STREET", "Other Fictional Street")
    _enter(monkeypatch, "2", "3", "n", "y", "5", "n", "y", "0", "1")

    assert module.main() == 0

    saved = json.loads((directory / "settings.json").read_text(encoding="utf-8"))
    assert saved["yasno_enabled"] is False and saved["deye_enabled"] is False
    assert saved["notification_history_path"] == str(
        directory / "notification-history.sqlite"
    )
    env = launcher.call_args.kwargs["env"]
    assert load_config(env).yasno is None and load_config(env).deye is None
    assert "DEYE_PORT" not in env


def test_forgetting_token_preserves_configuration_and_only_prompts_for_token(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    identity = _stored_token_identity(backend)
    settings = directory / "settings.json"
    previous = settings.read_bytes()
    history_path = directory / "notification-history.sqlite"
    with History(history_path) as history:
        assert history.claim("retained-event", 111111111)
    token = "123456:FICTIONAL_NEW_TOKEN"
    hidden = Mock(return_value=token)
    monkeypatch.setattr("getpass.getpass", hidden)
    reader = _enter(monkeypatch, "2", "8", "8", "0", "1")

    assert module.main() == 0

    assert reader.call_count == 5
    assert "Local Telegram token removed." in caplog.text
    assert "Local Telegram token is already absent." in caplog.text
    hidden.assert_called_once()
    backend.delete_password.assert_called_once_with(*identity)
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == token
    assert settings.read_bytes() == previous
    with History(history_path) as history:
        assert not history.claim("retained-event", 111111111)


@pytest.mark.parametrize("confirm", [False, True])
def test_reset_requires_confirmation_and_keeps_yasno_history(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    confirm: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    _enter(monkeypatch, "1", _IDS, "Fictional Street", "7", "", "")
    assert module.main() == 0
    history_path = directory / "notification-history.sqlite"
    with History(history_path) as history:
        assert history.claim("retained-event", 111111111)
    answers = iter(["2", "9", "y" if confirm else "", "0", "0"])

    def _answer(prompt: str) -> str:
        if "Remove the saved settings" in prompt:
            assert str(history_path) in prompt
            assert str(history_path) not in caplog.text
        return next(answers)

    monkeypatch.setattr("builtins.input", _answer)
    assert module.main() == 0
    assert (directory / "settings.json").exists() is (not confirm)
    assert backend.delete_password.call_count == int(confirm)
    assert launcher.call_count == 1
    with History(history_path) as history:
        assert not history.claim("retained-event", 111111111)
    if confirm:
        reader = _enter(monkeypatch, "1", "111111111", "n", "")
        assert module.main() == 0
        assert (
            reader.call_args_list[1]
            .args[0]
            .startswith("Allowed numeric Telegram user IDs")
        )
        assert "NOTIFICATION_HISTORY_PATH" not in launcher.call_args.kwargs["env"]


@pytest.mark.parametrize("failed_item", ["settings", "token"])
def test_partial_reset_reports_the_failure_and_is_safe_to_retry(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failed_item: str,
) -> None:
    module, _, _, _, _ = deployment
    directory, _, backend = settings_backend
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0
    identity = _stored_token_identity(backend)
    path = directory / "settings.json"
    protected_error = "FICTIONAL_PRIVATE_BACKEND_DETAIL"
    delete_password = backend.delete_password.side_effect
    unlink = Path.unlink

    def _unlink(candidate: Path, missing_ok: bool = False) -> None:
        if candidate == path:
            raise PermissionError(protected_error)
        unlink(candidate, missing_ok=missing_ok)

    with monkeypatch.context() as blocked:
        if failed_item == "settings":
            blocked.setattr(Path, "unlink", _unlink)
        else:
            backend.delete_password.side_effect = RuntimeError(protected_error)
        _enter(blocked, "2", "9", "y", "0", "0")
        assert module.main() == 0

    assert protected_error not in caplog.text
    if failed_item == "settings":
        assert "retry Reset settings" in caplog.text
        assert "Local Telegram token removed." in caplog.text
        assert path.exists()
    else:
        assert "Settings file removed." in caplog.text
        assert "retry Forget Telegram token" in caplog.text
        assert not path.exists()
    backend.delete_password.side_effect = delete_password
    _enter(monkeypatch, "2", "9", "y", "0", "0")

    assert module.main() == 0

    assert not path.exists()
    assert backend.get_password(*identity) is None
    assert (
        "Local Telegram token is already absent."
        if failed_item == "settings"
        else "Settings file is already absent."
    ) in caplog.text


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
        "",
        str(Path.cwd() / "history.sqlite"),
    )
    assert module.main() == 0
    assert installer.call_count == 3
    process.wait.assert_called_once()


@pytest.mark.parametrize("use_default", [True, False])
@pytest.mark.parametrize("credential_platform", ["darwin", "linux", "win32"])
def test_setup_saves_settings_and_token_outside_release(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    use_default: bool,
    credential_platform: str,
) -> None:
    module, _, installer, launcher, _ = deployment
    directory, user_data_dir, backend = settings_backend
    monkeypatch.setattr(sys, "platform", credential_platform)
    history = (
        directory / "notification-history.sqlite"
        if use_default
        else directory / "existing.sqlite"
    )
    _enter(
        monkeypatch,
        "1",
        _IDS,
        "Fictional Street",
        "7",
        "logger.example.invalid",
        "" if use_default else str(history),
    )

    assert module.main() == 0

    user_data_dir.assert_called_once_with(
        "home-notify-bot", appauthor=False, roaming=False
    )
    service, account = _stored_token_identity(backend)
    if credential_platform == "win32":
        assert service.startswith(f"{_TOKEN_SERVICE}:")
        assert account == _TOKEN_ACCOUNT
    else:
        assert service == _TOKEN_SERVICE
        assert account.startswith(f"{_TOKEN_ACCOUNT}:")
    backend.set_password.assert_called_once_with(service, account, _TOKEN)
    path = directory / "settings.json"
    content = path.read_text(encoding="utf-8")
    assert json.loads(content) == {
        "schema_version": 1,
        "allowed_telegram_user_ids": [111111111, 222222222],
        "telegram_token_saved": True,
        "yasno_enabled": True,
        "yasno_street": "Fictional Street",
        "yasno_house": "7",
        "notification_history_path": str(history),
        "deye_enabled": True,
        "deye_host": "logger.example.invalid",
        "hikvision_enabled": False,
        "hikvision_address": None,
        "hikvision_username": None,
        "hikvision_viewer_emails": [],
        "hikvision_turn_saved": False,
        "svitlobot_enabled": False,
        "svitlobot_key_saved": False,
    }
    assert _TOKEN not in content + caplog.text
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
        assert directory.stat().st_mode & 0o777 == 0o700
    assert all(
        "TELEGRAM_BOT_TOKEN" not in call.kwargs["env"]
        for call in installer.call_args_list
    )
    assert _TOKEN not in launcher.call_args.args[0]


def test_unavailable_keyring_uses_hidden_token_for_this_launch(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    backend.set_password.side_effect = RuntimeError(
        f"Fictional backend error containing {_TOKEN}"
    )
    monkeypatch.setattr("builtins.input", Mock(side_effect=["1", _IDS, "n", "", "n"]))

    assert module.main() == 0

    assert "Using the hidden token for this launch only" in caplog.text
    path = directory / "settings.json"
    assert _TOKEN not in path.read_text(encoding="utf-8") + caplog.text
    settings = json.loads(path.read_text(encoding="utf-8"))
    assert settings["yasno_enabled"] is False and settings["deye_enabled"] is False
    assert settings["notification_history_path"] is None
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == _TOKEN
    assert _TOKEN not in launcher.call_args.args[0]


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_hikvision_setup_restart_replace_forget(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    platform: str,
) -> None:
    module, _, installer, launcher, _ = deployment
    directory, _, backend = settings_backend
    monkeypatch.setattr(sys, "platform", platform)
    address = "http://recorder.example.invalid"
    username = "fictional-operator"
    password = " fictional-recorder-password "
    replacement = "fictional-new-password"
    monkeypatch.setattr("getpass.getpass", Mock(side_effect=[_TOKEN, password]))
    monkeypatch.setattr(
        "builtins.input",
        Mock(side_effect=["1", _IDS, "n", "", "y", address, username, ""]),
    )
    assert module.main() == 0
    settings = (directory / "settings.json").read_text(encoding="utf-8")
    assert json.loads(settings)["hikvision_enabled"]
    assert password not in settings
    assert launcher.call_args.kwargs["env"]["HIKVISION_PASSWORD"] == password
    assert all(password not in repr(call) for call in installer.call_args_list)
    assert password not in repr(launcher.call_args.args)

    monkeypatch.setattr("getpass.getpass", Mock(return_value=replacement))
    _enter(monkeypatch, "2", "11", "y", "0", "1")
    assert module.main() == 0
    env = launcher.call_args.kwargs["env"]
    assert env["HIKVISION_PASSWORD"] == replacement
    assert env["TELEGRAM_BOT_TOKEN"] == _TOKEN

    backend.set_password.side_effect = RuntimeError(replacement)
    monkeypatch.setattr(
        "getpass.getpass", Mock(return_value="fictional-failed-replacement")
    )
    _enter(monkeypatch, "2", "11", "y", "0", "1")
    assert module.main() == 0
    assert launcher.call_args.kwargs["env"]["HIKVISION_PASSWORD"] == replacement

    # Old releases can save the shared settings without the newer recorder fields.
    path = directory / "settings.json"
    path.write_text(
        json.dumps(
            {
                key: value
                for key, value in json.loads(path.read_text(encoding="utf-8")).items()
                if not key.startswith("hikvision_")
            }
        ),
        encoding="utf-8",
    )
    for name in ("HIKVISION_ADDRESS", "HIKVISION_USERNAME", "HIKVISION_PASSWORD"):
        monkeypatch.setenv(name, "INHERITED_MUST_NOT_BE_USED")
    _enter(monkeypatch, "2", "12", "y", "0", "1")
    assert module.main() == 0
    env = launcher.call_args.kwargs["env"]
    assert env["TELEGRAM_BOT_TOKEN"] == _TOKEN
    assert all(not name.startswith("HIKVISION_") for name in env)
    assert "Hikvision password removed." in caplog.text
    assert all(
        value not in caplog.text for value in (address, username, password, replacement)
    )


@pytest.mark.parametrize(
    "scenario", ["address", "username", "unchanged", "cancel", "settings error"]
)
def test_edit_hikvision_connection_preserves_other_settings(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    old = HikvisionRecorder("recorder.example.invalid", "old-operator")
    original_password = "fictional-original-password"
    new_password = "fictional-new-password"
    monkeypatch.setattr(
        "getpass.getpass", Mock(side_effect=[_TOKEN, original_password])
    )
    monkeypatch.setattr(
        "builtins.input",
        Mock(
            side_effect=[
                "1",
                _IDS,
                "y",
                "Fictional Street",
                "7",
                "logger.example.invalid",
                "y",
                old.address,
                old.username,
                "",
                "",
            ]
        ),
    )
    assert module.main() == 0
    path = directory / "settings.json"
    original = json.loads(path.read_bytes())
    address = (
        "new-recorder.example.invalid"
        if scenario in {"address", "cancel", "settings error"}
        else ""
    )
    username = "new-operator" if scenario == "username" else ""
    new = HikvisionRecorder(address or old.address, username or old.username)
    entries = ["2", "13", address, username]
    if scenario != "unchanged":
        entries.append("n" if scenario == "cancel" else "")
    entries.extend(("0", "1"))

    def deny_settings_write(file: Path, target: Path) -> Path:
        assert target == path
        assert load_hikvision_password(directory, new) == new_password
        raise PermissionError

    if scenario == "settings error":
        monkeypatch.setattr(Path, "replace", deny_settings_write)
    reader = _enter(monkeypatch, *entries)
    hidden = Mock(return_value=new_password)
    monkeypatch.setattr("getpass.getpass", hidden)
    assert module.main() == 0

    saved = json.loads(path.read_bytes())
    if scenario in {"address", "username"}:
        assert saved == original | {
            "hikvision_address": new.address,
            "hikvision_username": new.username,
        }
        assert load_hikvision_password(directory, new) == new_password
        assert load_hikvision_password(directory, old) is None
        active, active_password = new, new_password
    else:
        assert saved == original
        assert load_hikvision_password(directory, old) == original_password
        active, active_password = old, original_password
    if scenario == "unchanged":
        hidden.assert_not_called()
    else:
        hidden.assert_called_once_with("Hikvision recorder password (hidden): ")
    env = launcher.call_args.kwargs["env"]
    assert env["HIKVISION_ADDRESS"] == active.address
    assert env["HIKVISION_USERNAME"] == active.username
    assert env["HIKVISION_PASSWORD"] == active_password
    assert env["TELEGRAM_BOT_TOKEN"] == _TOKEN
    assert all(
        value not in caplog.text + repr(reader.call_args_list)
        for value in (
            old.address,
            old.username,
            original_password,
            new_password,
        )
    )


def test_hikvision_settings_save_failure_keeps_previous_settings_and_credentials(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    monkeypatch.setattr("builtins.input", Mock(side_effect=["1", _IDS, "n", "", "n"]))
    assert module.main() == 0
    path = directory / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    for key in ("hikvision_enabled", "hikvision_address", "hikvision_username"):
        settings.pop(key)
    path.write_text(json.dumps(settings), encoding="utf-8")
    original = path.read_bytes()
    backend.set_password.reset_mock()
    with monkeypatch.context() as context:

        def fail_settings_write(file: Path, target: Path) -> Path:
            assert target == path
            raise PermissionError

        context.setattr(Path, "replace", fail_settings_write)
        context.setattr(
            "builtins.input",
            Mock(
                side_effect=[
                    "2",
                    "10",
                    "y",
                    "2001:db8::1",
                    "fictional-operator",
                    "",
                    "y",
                    "0",
                    "0",
                ]
            ),
        )
        context.setattr("getpass.getpass", Mock(return_value="fictional-password"))
        assert module.main() == 0
        assert path.read_bytes() == original
        service, account, _ = backend.set_password.call_args.args
        assert backend.get_password(service, account) is None
        assert "Unable to access the settings file" in caplog.text

    monkeypatch.setattr(
        "builtins.input",
        Mock(
            side_effect=[
                "2",
                "10",
                "y",
                "2001:db8::1",
                "fictional-operator",
                "",
                "y",
                "0",
                "1",
            ]
        ),
    )
    monkeypatch.setattr("getpass.getpass", Mock(return_value="fictional-password"))
    assert module.main() == 0
    assert (
        launcher.call_args.kwargs["env"]["HIKVISION_ADDRESS"] == "http://[2001:db8::1]"
    )

    service, account, entry = backend.set_password.call_args.args
    backend.set_password(
        service, account, entry.replace("fictional-password", "bad\0password")
    )
    _enter(monkeypatch, "1")
    assert module.main() == 0
    assert "HIKVISION_PASSWORD" not in launcher.call_args.kwargs["env"]
    assert "saved Hikvision password is invalid" in caplog.text
    assert launcher.call_args.kwargs["env"]["TELEGRAM_BOT_TOKEN"] == _TOKEN


def test_hikvision_settings_write_failure_during_setup_starts_without_hikvision(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    path = directory / "settings.json"
    address = "http://recorder.example.invalid"
    username = "fictional-operator"
    password = "fictional-new-password"
    recorder = HikvisionRecorder(address, username)
    save_hikvision_password(directory, recorder, "fictional-stale-password")
    replace_path = Path.replace

    def fail_hikvision_settings_write(file: Path, target: Path) -> Path:
        if (
            target == path
            and json.loads(file.read_text(encoding="utf-8"))["hikvision_enabled"]
        ):
            base_settings = load_settings(directory)
            assert base_settings is not None and not base_settings.hikvision_enabled
            assert load_hikvision_password(directory, recorder) == password
            raise OSError
        return replace_path(file, target)

    monkeypatch.setattr(Path, "replace", fail_hikvision_settings_write)
    monkeypatch.setattr("getpass.getpass", Mock(side_effect=[_TOKEN, password]))
    monkeypatch.setattr(
        "builtins.input",
        Mock(
            side_effect=[
                "1",
                _IDS,
                "y",
                "Fictional Street",
                "7",
                "logger.example.invalid",
                "y",
                address,
                username,
                "",
                "",
            ]
        ),
    )

    result = module.main()
    assert load_hikvision_password(directory, recorder) is None
    assert result == 0
    launcher.assert_called_once()
    config = load_config(launcher.call_args.kwargs["env"])
    assert config.telegram_bot_token == _TOKEN
    assert config.allowed_telegram_user_ids == (111111111, 222222222)
    assert config.yasno is not None and config.yasno.street == "Fictional Street"
    assert config.deye is not None and config.deye.host == "logger.example.invalid"
    assert config.hikvision is None
    settings = load_settings(directory)
    assert settings is not None and settings.telegram_token_saved
    assert settings.yasno_enabled and settings.yasno == config.yasno
    assert settings.deye_enabled and settings.deye == config.deye
    assert not settings.hikvision_enabled and settings.hikvision is None
    assert load_token(directory) == _TOKEN
    assert "Unable to save the Hikvision settings" in caplog.text


def test_hikvision_failed_initial_password_write_requires_fresh_setup(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    address = "http://recorder.example.invalid"
    username = "fictional-operator"
    recorder = HikvisionRecorder(address, username)
    save_hikvision_password(directory, recorder, "fictional-previous-password")
    store = backend.set_password.side_effect
    backend.set_password.side_effect = OSError
    monkeypatch.setattr(
        "getpass.getpass", Mock(side_effect=[_TOKEN, "failed-password"])
    )
    monkeypatch.setattr(
        "builtins.input",
        Mock(side_effect=["1", _IDS, "n", "", "y", address, username, ""]),
    )
    assert module.main() == 0
    assert "HIKVISION_PASSWORD" not in launcher.call_args.kwargs["env"]

    backend.set_password.side_effect = store
    monkeypatch.setattr("getpass.getpass", Mock(side_effect=["new-password", _TOKEN]))
    monkeypatch.setattr(
        "builtins.input",
        Mock(side_effect=["2", "10", "y", address, username, "", "y", "0", "1"]),
    )
    assert module.main() == 0
    assert launcher.call_args.kwargs["env"]["HIKVISION_PASSWORD"] == "new-password"


def test_hikvision_viewers_are_optional_and_can_be_replaced_on_restart(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    first = "hnb.fixture.first.a9317c08@gmail.com"
    second = "hnb.fixture.second.a9317c08@gmail.com"
    env_key = "HIKVISION_VIEWER_EMAILS"
    monkeypatch.setenv(env_key, "unknown@example.invalid")
    entered = Mock(
        side_effect=[_TOKEN, "fictional-recorder-password", f"{first}, {second}"]
    )
    monkeypatch.setattr("getpass.getpass", entered)
    monkeypatch.setattr(
        "builtins.input",
        Mock(
            side_effect=[
                "1",
                _IDS,
                "n",
                "",
                "y",
                "recorder.example.invalid",
                "fictional-operator",
                "y",
            ]
        ),
    )
    assert module.main() == 0
    saved = load_settings(directory)
    assert saved is not None and saved.hikvision_viewer_emails == (first, second)
    assert entered.call_args.args[0].startswith("Allowed Gmail addresses")
    env = launcher.call_args.kwargs["env"]
    assert env[env_key] == f"{first},{second}"
    config = load_config(env)
    assert config.hikvision is not None and config.hikvision.viewer_emails == (
        first,
        second,
    )
    assert first not in repr(saved) and first not in repr(config.hikvision)

    _enter(monkeypatch, "1")
    assert module.main() == 0
    assert launcher.call_args.kwargs["env"][env_key] == f"{first},{second}"
    assert entered.call_count == 3

    writes = backend.set_password.call_count
    monkeypatch.setattr("getpass.getpass", Mock(return_value=first))
    _enter(monkeypatch, "2", "14", "1", "", "0", "0", "1")
    assert module.main() == 0
    assert launcher.call_args.kwargs["env"][env_key] == f"{first},{second}"
    edited = Mock(side_effect=["fixture@example.invalid", first])
    monkeypatch.setattr("getpass.getpass", edited)
    _enter(monkeypatch, "2", "14", "1", "y", "0", "0", "1")
    assert module.main() == 0
    assert edited.call_count == 2
    assert launcher.call_args.kwargs["env"][env_key] == first
    assert backend.set_password.call_count == writes

    blank = Mock(return_value="")
    monkeypatch.setattr("getpass.getpass", blank)
    _enter(monkeypatch, "2", "14", "1", "4", "", "0", "0", "1")
    assert module.main() == 0
    blank.assert_called_once()
    assert launcher.call_args.kwargs["env"][env_key] == first

    blank.reset_mock()
    _enter(monkeypatch, "2", "14", "4", "y", "0", "0", "1")
    assert module.main() == 0
    blank.assert_not_called()
    assert env_key not in launcher.call_args.kwargs["env"]
    disabled = load_settings(directory)
    assert disabled is not None and disabled.hikvision_enabled
    assert disabled.hikvision_viewer_emails == ()

    reader = _enter(monkeypatch, "2", "14", "2", "0", "0", "0")
    assert module.main() == 0
    blank.assert_not_called()
    menu = reader.call_args_list[2].args[0]
    assert "Viewer access: Disabled" in menu
    assert "1) Enable remote viewing" in menu
    assert "Disable remote viewing" not in menu
    assert "ngrok config check" in caplog.text

    monkeypatch.setattr("getpass.getpass", Mock(return_value=second))
    _enter(monkeypatch, "2", "14", "1", "y", "0", "0", "1")
    assert module.main() == 0
    assert launcher.call_args.kwargs["env"][env_key] == second
    assert first not in caplog.text and second not in caplog.text


def test_invalid_or_legacy_viewer_settings_keep_hikvision_alerts_enabled(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    monkeypatch.setattr(
        "getpass.getpass", Mock(side_effect=[_TOKEN, "fictional-password"])
    )
    monkeypatch.setattr(
        "builtins.input",
        Mock(
            side_effect=[
                "1",
                _IDS,
                "n",
                "",
                "y",
                "recorder.example.invalid",
                "fictional-operator",
                "n",
            ]
        ),
    )
    assert module.main() == 0
    settings_file = directory / "settings.json"
    data = json.loads(settings_file.read_bytes())
    del data["hikvision_viewer_emails"]
    bad = "invalid-and-private-value"

    for state in (data, {**data, "hikvision_viewer_emails": [bad]}):
        settings_file.write_text(json.dumps(state), encoding="utf-8")
        _enter(monkeypatch, "1")
        assert module.main() == 0
        env = launcher.call_args.kwargs["env"]
        assert "HIKVISION_VIEWER_EMAILS" not in env
        assert env["HIKVISION_PASSWORD"] == "fictional-password"
    assert "saved viewer list is invalid" in caplog.text
    assert bad not in caplog.text


def _save_turn_test_settings(directory: Path) -> DeploymentSettings:
    recorder = HikvisionRecorder("recorder.example.invalid", "fictional-operator")
    settings = DeploymentSettings(
        recipients=(111111111,),
        telegram_token_saved=True,
        hikvision=recorder,
        hikvision_enabled=True,
        hikvision_viewer_emails=("hnb.fixture.turn@gmail.com",),
    )
    save_settings(directory, settings)
    save_token(directory, _TOKEN)
    save_hikvision_password(directory, recorder, "fictional-recorder-password")
    return settings


@pytest.mark.parametrize("credential_platform", ["darwin", "linux", "win32"])
def test_turn_settings_hide_save_replace_clear_and_reset_credentials(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    credential_platform: str,
) -> None:
    monkeypatch.setattr(sys, "platform", credential_platform)
    module, _, installer, launcher, _ = deployment
    directory, _, backend = settings_backend
    _save_turn_test_settings(directory)
    path = directory / "settings.json"
    original = path.read_bytes()
    first = ("fixture-first-key", "fixture-first-token")
    replacement = ("fixture-next-key", "fixture-next-token")
    hidden = Mock(side_effect=[*first, *replacement, *replacement])
    monkeypatch.setattr("getpass.getpass", hidden)
    for key in _TURN_ENV:
        monkeypatch.setenv(key, "inherited-value-must-not-be-used")

    reader = _enter(monkeypatch, "2", "14", "3", "y", "0", "0", "1")
    assert module.main() == 0
    assert "14) Hikvision remote viewing" in reader.call_args_list[1].args[0]
    assert "3) Add Cloudflare TURN credentials" in reader.call_args_list[2].args[0]
    assert "3) Manage Cloudflare TURN credentials" in reader.call_args_list[4].args[0]
    assert [call.args[0] for call in hidden.call_args_list] == [
        "Cloudflare TURN key ID (hidden): ",
        "Cloudflare TURN API token (hidden): ",
    ]
    service, account, _ = backend.set_password.call_args.args
    assert tuple(launcher.call_args.kwargs["env"][key] for key in _TURN_ENV) == first
    enabled = path.read_bytes()
    assert json.loads(enabled) == {**json.loads(original), "hikvision_turn_saved": True}

    reader = _enter(monkeypatch, "2", "14", "3", "1", "y", "0", "0", "1")
    assert module.main() == 0
    assert "1) Replace credentials" in reader.call_args_list[3].args[0]
    assert (
        tuple(launcher.call_args.kwargs["env"][key] for key in _TURN_ENV) == replacement
    )
    assert path.read_bytes() == enabled

    _enter(monkeypatch, "2", "14", "3", "2", "", "0", "0", "1")
    assert module.main() == 0
    assert path.read_bytes() == enabled
    assert (
        tuple(launcher.call_args.kwargs["env"][key] for key in _TURN_ENV) == replacement
    )

    _enter(monkeypatch, "2", "14", "3", "2", "y", "0", "0", "1")
    assert module.main() == 0
    assert backend.get_password(service, account) is None
    assert all(key not in launcher.call_args.kwargs["env"] for key in _TURN_ENV)
    assert path.read_bytes() == original
    assert all(
        key not in call.kwargs["env"]
        for call in installer.call_args_list
        for key in _TURN_ENV
    )

    _enter(monkeypatch, "2", "14", "3", "y", "0", "9", "y", "0", "0")
    assert module.main() == 0
    assert not path.exists()
    assert backend.get_password(service, account) is None
    assert all(value.encode() not in enabled for value in (*first, *replacement))
    assert all(value not in caplog.text for value in (*first, *replacement))


def test_turn_store_failure_preserves_archive_and_notification_settings(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    turn_settings = _save_turn_test_settings(directory)
    hidden = Mock(side_effect=["fixture-turn-key", "fixture-turn-token"])
    monkeypatch.setattr("getpass.getpass", hidden)
    _enter(monkeypatch, "2", "14", "3", "y", "0", "0", "0")
    assert module.main() == 0
    turn_settings = replace(turn_settings, hikvision_turn_saved=True)
    service, account, _ = backend.set_password.call_args.args
    read = backend.get_password.side_effect
    private_error = "FICTIONAL_PRIVATE_TURN_STORE_DETAIL"

    def _read_unavailable_turn(target: str, username: str) -> str | None:
        if (target, username) == (service, account):
            raise RuntimeError(private_error)
        result: str | None = read(target, username)
        return result

    backend.get_password.side_effect = _read_unavailable_turn
    _enter(monkeypatch, "1")
    assert module.main() == 0
    config = load_config(launcher.call_args.kwargs["env"])
    assert config.allowed_telegram_user_ids == turn_settings.recipients
    assert config.hikvision is not None
    assert config.hikvision.turn is None
    assert config.hikvision.password == "fictional-recorder-password"
    assert config.hikvision.viewer_emails == turn_settings.hikvision_viewer_emails
    assert config.hikvision.viewer_data_directory == directory
    assert load_settings(directory) == turn_settings
    assert "Hikvision TURN is disabled" in caplog.text
    assert private_error not in caplog.text

    save_settings(directory, replace(turn_settings, hikvision_viewer_emails=()))
    backend.get_password.reset_mock()
    caplog.clear()
    _enter(monkeypatch, "1")
    assert module.main() == 0
    config = load_config(launcher.call_args.kwargs["env"])
    assert config.hikvision is not None and config.hikvision.password
    assert config.hikvision.turn is None and not config.hikvision.viewer_emails
    assert (service, account) not in [
        call.args for call in backend.get_password.call_args_list
    ]
    assert "Hikvision TURN" not in caplog.text


@pytest.mark.parametrize("add_again", [True, False], ids=["add-again", "clear"])
def test_missing_saved_turn_warns_and_can_be_added_again_or_cleared(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    add_again: bool,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    settings = replace(_save_turn_test_settings(directory), hikvision_turn_saved=True)
    save_settings(directory, settings)
    hidden = Mock(side_effect=["fixture-recovery-key", "fixture-recovery-token"])
    monkeypatch.setattr("getpass.getpass", hidden)

    _enter(monkeypatch, "1")
    assert module.main() == 0
    config = load_config(launcher.call_args.kwargs["env"])
    assert config.hikvision is not None and config.hikvision.turn is None
    assert config.hikvision.viewer_emails == settings.hikvision_viewer_emails
    assert config.hikvision.viewer_data_directory == directory
    assert load_settings(directory) == settings
    assert "saved credentials are missing" in caplog.text
    assert "Manage Cloudflare TURN credentials > Add credentials" in caplog.text
    hidden.assert_not_called()

    caplog.clear()
    turn_action = "1" if add_again else "2"
    reader = _enter(monkeypatch, "2", "14", "3", turn_action, "y", "0", "0", "1")
    assert module.main() == 0
    assert "Cloudflare TURN: Credentials missing" in reader.call_args_list[2].args[0]
    assert "3) Manage Cloudflare TURN credentials" in reader.call_args_list[2].args[0]
    assert "1) Add credentials" in reader.call_args_list[3].args[0]
    assert "2) Clear credentials" in reader.call_args_list[3].args[0]
    env = launcher.call_args.kwargs["env"]
    if add_again:
        assert "Cloudflare TURN: Saved" in reader.call_args_list[5].args[0]
        assert tuple(env[key] for key in _TURN_ENV) == (
            "fixture-recovery-key",
            "fixture-recovery-token",
        )
    else:
        assert "Cloudflare TURN: Not configured" in reader.call_args_list[5].args[0]
        assert all(key not in env for key in _TURN_ENV)
        hidden.assert_not_called()
    assert load_settings(directory) == replace(settings, hikvision_turn_saved=add_again)
    assert "saved credentials are missing" not in caplog.text
    assert "fixture-recovery-key" not in caplog.text
    assert "fixture-recovery-token" not in caplog.text


def test_turn_can_clear_a_stored_entry_after_failed_removal(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, _, _ = deployment
    directory, _, backend = settings_backend
    initial = _save_turn_test_settings(directory)
    hidden = Mock(side_effect=["fixture-turn-key", "fixture-turn-token"])
    monkeypatch.setattr("getpass.getpass", hidden)
    _enter(monkeypatch, "2", "14", "3", "y", "0", "0", "0")
    assert module.main() == 0
    service, account, _ = backend.set_password.call_args.args
    delete = backend.delete_password.side_effect
    backend.delete_password.side_effect = RuntimeError("FICTIONAL_PRIVATE_STORE_ERROR")
    hidden.reset_mock()

    _enter(monkeypatch, "2", "14", "3", "2", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) == initial
    assert backend.get_password(service, account) is not None
    assert "retry Clear credentials" in caplog.text
    assert "FICTIONAL_PRIVATE_STORE_ERROR" not in caplog.text

    backend.delete_password.side_effect = delete
    reader = _enter(monkeypatch, "2", "14", "3", "2", "y", "0", "0", "0")
    assert module.main() == 0
    assert "Cloudflare TURN: Stored, disabled" in reader.call_args_list[2].args[0]
    assert "3) Manage Cloudflare TURN credentials" in reader.call_args_list[2].args[0]
    assert "2) Clear credentials" in reader.call_args_list[3].args[0]
    assert "3) Add Cloudflare TURN credentials" in reader.call_args_list[5].args[0]
    assert backend.get_password(service, account) is None
    hidden.assert_not_called()


def test_reset_discards_turn_opt_in_when_keyring_removal_fails(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    _save_turn_test_settings(directory)
    monkeypatch.setattr(
        "getpass.getpass",
        Mock(side_effect=["fixture-reset-key", "fixture-reset-token"]),
    )
    _enter(monkeypatch, "2", "14", "3", "y", "0", "0", "0")
    assert module.main() == 0
    service, account, _ = backend.set_password.call_args.args
    delete = backend.delete_password.side_effect
    private_error = "FICTIONAL_TURN_RESET_ERROR"

    def _delete_unavailable_turn(target: str, username: str) -> None:
        if (target, username) == (service, account):
            raise RuntimeError(private_error)
        delete(target, username)

    backend.delete_password.side_effect = _delete_unavailable_turn
    _enter(monkeypatch, "2", "9", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) is None
    assert backend.get_password(service, account) is not None
    assert "Settings file removed." in caplog.text
    assert "retry Reset settings" in caplog.text
    assert private_error not in caplog.text

    monkeypatch.setattr(
        "getpass.getpass",
        Mock(
            side_effect=[_TOKEN, "new-recorder-password", "hnb.fixture.turn@gmail.com"]
        ),
    )
    monkeypatch.setattr(
        "builtins.input",
        Mock(
            side_effect=[
                "1",
                _IDS,
                "n",
                "",
                "y",
                "recorder.example.invalid",
                "fictional-operator",
                "y",
            ]
        ),
    )
    backend.get_password.reset_mock()
    assert module.main() == 0
    settings = load_settings(directory)
    assert settings is not None and not settings.hikvision_turn_saved
    # Older settings files also default to opting out, even with a stray entry.
    path = directory / "settings.json"
    data = json.loads(path.read_bytes())
    del data["hikvision_turn_saved"]
    path.write_text(json.dumps(data), encoding="utf-8")
    _enter(monkeypatch, "1")
    assert module.main() == 0
    for call in launcher.call_args_list:
        config = load_config(call.kwargs["env"])
        assert config.hikvision is not None
        assert config.hikvision.turn is None
        assert config.hikvision.viewer_data_directory == directory
        assert config.hikvision.password == "new-recorder-password"
    assert (service, account) not in [
        call.args for call in backend.get_password.call_args_list
    ]

    backend.delete_password.side_effect = delete
    _enter(monkeypatch, "2", "9", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) is None
    assert backend.get_password(service, account) is None


def test_reset_with_unavailable_keyring_still_removes_settings_without_turn(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, _, _ = deployment
    directory, _, backend = settings_backend
    save_settings(directory, DeploymentSettings(recipients=(111111111,)))
    private_error = "FICTIONAL_LOCKED_KEYRING_DETAIL"
    backend.get_password.side_effect = RuntimeError(private_error)

    _enter(monkeypatch, "2", "9", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) is None
    assert "Settings file removed." in caplog.text
    assert private_error not in caplog.text


def test_invalid_deye_host_does_not_save_configuration(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    module, _, _, launcher, _ = deployment
    directory, _, backend = settings_backend
    invalid_host = "https://fictional-user:FICTIONAL_PASSWORD@logger.example.invalid"
    monkeypatch.setattr(
        "builtins.input", Mock(side_effect=["1", _IDS, "n", invalid_host])
    )

    assert module.main() == 1

    assert "DEYE_HOST" in caplog.text
    assert "FICTIONAL_PASSWORD" not in caplog.text
    assert not directory.exists()
    backend.set_password.assert_not_called()
    launcher.assert_not_called()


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
        "",
        str(Path.cwd() / "history.sqlite"),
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
        "",
        str(Path.cwd() / "history.sqlite"),
    )
    assert module.main() == 0


def test_exit_leaves_project_untouched(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, installer, _, process = deployment
    reader = _enter(monkeypatch, "0")
    assert module.main() == 0
    menu = reader.call_args.args[0]
    assert "\n1) Start\n" in menu
    assert "\n2) Settings\n" in menu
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
        "",
        str(Path.cwd() / "history.sqlite"),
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
        "",
        str(Path.cwd() / "history.sqlite"),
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
        "",
        str(Path.cwd() / "history.sqlite"),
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


@pytest.mark.parametrize(
    ("confirmation", "expected"), [("", "111111111"), ("y", "333333333")]
)
def test_recipient_settings_require_explicit_confirmation(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    confirmation: str,
    expected: str,
) -> None:
    module, _, _, launcher, _ = deployment
    _enter(monkeypatch, "1", "111111111", "n", "")
    assert module.main() == 0

    reader = _enter(monkeypatch, "2", "2", "333333333", confirmation, "0", "1")
    assert module.main() == 0

    assert any(
        call.args == ("Save these Telegram recipients? [y/N]: ",)
        for call in reader.call_args_list
    )
    assert launcher.call_args.kwargs["env"]["ALLOWED_TELEGRAM_USER_IDS"] == expected


def test_setup_without_yasno(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, installer, launcher, _ = deployment
    monkeypatch.setattr("builtins.input", Mock(side_effect=["1", _IDS, "n", "", "n"]))
    hidden = Mock(return_value=_TOKEN)
    monkeypatch.setattr("getpass.getpass", hidden)
    assert module.main() == 0
    assert installer.call_count == 1
    environment = launcher.call_args.kwargs["env"]
    assert "YASNO_STREET" not in environment
    assert all(not key.startswith("HIKVISION_") for key in environment)
    hidden.assert_called_once()


@pytest.mark.parametrize("answer", ["maybe", "n\u200b", "\u043d"])
def test_invalid_yasno_choice_repeats_without_address_input(
    deployment: _Deployment,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: str,
) -> None:
    module, _, installer, launcher, _ = deployment
    reader = Mock(side_effect=["1", _IDS, answer, "n", "", "n"])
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
        Mock(side_effect=["1", _IDS, answer, "Fictional Street", "7", "", "n", ""]),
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
    yasno_answers = ["y", "Fictional Street", "7"] if enable_yasno else ["n"]
    history_answers = [""] if enable_yasno else []
    reader = Mock(
        side_effect=["1", _IDS, *yasno_answers, entered, "n", *history_answers]
    )
    monkeypatch.setattr("builtins.input", reader)

    assert module.main() == 0
    assert reader.call_count == 4 + len(yasno_answers) + len(history_answers)
    prompt = reader.call_args_list[2 + len(yasno_answers)].args[0]
    if inherited:
        assert prompt == (
            "Deye logger IP or hostname (Enter to accept configured address, - to skip): "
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


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_svitlobot_channel_key_settings_and_start(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    platform: str,
) -> None:
    from app.core.config import SVITLOBOT_KEY_ENV, DeyeConfig
    from app.core.deployment_settings import load_svitlobot_key

    monkeypatch.setattr(sys, "platform", platform)
    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    initial = DeploymentSettings(
        (123,),
        deye=DeyeConfig("logger.example.invalid"),
        deye_enabled=True,
        telegram_token_saved=True,
    )
    save_settings(directory, initial)
    save_token(directory, _TOKEN)
    path = directory / "settings.json"
    old = json.loads(path.read_text(encoding="utf-8"))
    old.pop("svitlobot_enabled")
    old.pop("svitlobot_key_saved")
    path.write_text(json.dumps(old), encoding="utf-8")
    key = "fictional-channel-key"
    replaced = "fictional-replacement-key"
    monkeypatch.setenv(SVITLOBOT_KEY_ENV, "inherited-must-not-be-used")
    hidden = Mock(side_effect=[key, replaced, replaced])
    monkeypatch.setattr(getpass, "getpass", hidden)

    _enter(monkeypatch, "2", "16", "y", "0", "1")
    assert module.main() == 0
    assert load_svitlobot_key(directory) == key
    assert SVITLOBOT_KEY_ENV not in launcher.call_args.kwargs["env"]
    assert key not in path.read_text(encoding="utf-8")

    _enter(monkeypatch, "2", "16", "n", "16", "y", "15", "y", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) == replace(
        initial, svitlobot_enabled=True, svitlobot_key_saved=True
    )
    assert load_svitlobot_key(directory) == replaced

    menu = _enter(monkeypatch)
    hidden.reset_mock()
    assert module.main(["--start"]) == 0
    menu.assert_not_called()
    hidden.assert_not_called()
    child = launcher.call_args.kwargs["env"]
    assert child[SVITLOBOT_KEY_ENV] == replaced
    assert not (directory / "svitlobot").exists()
    assert load_config(child).svitlobot is not None
    assert replaced not in repr(load_config(child))
    assert replaced not in repr(launcher.call_args.args)

    _enter(monkeypatch, "2", "15", "n", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) == replace(initial, svitlobot_key_saved=True)
    assert load_svitlobot_key(directory) == replaced
    _enter(monkeypatch, "2", "15", "y", "y", "17", "n", "17", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) == initial
    assert load_svitlobot_key(directory) is None
    assert key not in caplog.text and replaced not in caplog.text


def test_svitlobot_unavailable_key_keeps_autostart_and_reset_working(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.core.config import SVITLOBOT_KEY_ENV, DeyeConfig
    from app.core.deployment_settings import (
        CredentialStoreUnavailable,
        load_svitlobot_key,
        save_svitlobot_key,
    )

    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    initial = DeploymentSettings(
        (123,),
        deye=DeyeConfig("logger.example.invalid"),
        deye_enabled=True,
        telegram_token_saved=True,
        svitlobot_enabled=True,
        svitlobot_key_saved=True,
    )
    save_settings(directory, initial)
    save_token(directory, _TOKEN)
    save_svitlobot_key(directory, "fictional-channel-key")
    monkeypatch.setattr(
        module,
        "load_svitlobot_key",
        Mock(side_effect=CredentialStoreUnavailable("unavailable")),
    )
    menu = _enter(monkeypatch)
    assert module.main(["--start"]) == 0
    menu.assert_not_called()
    assert "SvitloBot: Disabled. The credential store is unavailable." in caplog.text
    assert SVITLOBOT_KEY_ENV not in launcher.call_args.kwargs["env"]
    _enter(monkeypatch, "2", "9", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) is None
    assert load_svitlobot_key(directory) is None


def test_manual_start_may_request_access_to_svitlobot_key(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import SVITLOBOT_KEY_ENV, DeyeConfig
    from app.core.deployment_settings import CredentialStoreUnavailable

    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    save_settings(
        directory,
        DeploymentSettings(
            (123,),
            deye=DeyeConfig("logger.example.invalid"),
            deye_enabled=True,
            telegram_token_saved=True,
            svitlobot_enabled=True,
            svitlobot_key_saved=True,
        ),
    )
    save_token(directory, _TOKEN)

    def read_key(path: Path, *, allow_prompt: bool) -> str:
        if not allow_prompt:
            raise CredentialStoreUnavailable("The fictional key requires confirmation.")
        return "fictional-channel-key"

    load_key = Mock(side_effect=read_key)
    monkeypatch.setattr(module, "load_svitlobot_key", load_key)

    _enter(monkeypatch, "1")
    assert module.main() == 0
    load_key.assert_called_once_with(directory, allow_prompt=True)
    assert (
        launcher.call_args.kwargs["env"][SVITLOBOT_KEY_ENV] == "fictional-channel-key"
    )

    load_key.reset_mock()
    menu = _enter(monkeypatch)
    assert module.main(["--start"]) == 0
    menu.assert_not_called()
    load_key.assert_called_once_with(directory, allow_prompt=False)
    assert SVITLOBOT_KEY_ENV not in launcher.call_args.kwargs["env"]


def test_svitlobot_reset_cannot_reactivate_an_old_key(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import SVITLOBOT_KEY_ENV, DeyeConfig
    from app.core.deployment_settings import (
        CredentialStoreUnavailable,
        load_svitlobot_key,
    )

    module, _, _, launcher, _ = deployment
    directory, _, _ = settings_backend
    initial = DeploymentSettings(
        (123,),
        deye=DeyeConfig("logger.example.invalid"),
        deye_enabled=True,
        telegram_token_saved=True,
    )
    save_settings(directory, initial)
    old_key = "fictional-old-channel-key"
    monkeypatch.setattr(getpass, "getpass", Mock(return_value=old_key))
    _enter(monkeypatch, "2", "16", "y", "15", "y", "y", "0", "0")
    assert module.main() == 0
    monkeypatch.setattr(
        module,
        "delete_svitlobot_key",
        Mock(side_effect=CredentialStoreUnavailable("unavailable")),
    )

    _enter(monkeypatch, "2", "9", "y", "0", "0")
    assert module.main() == 0
    assert load_settings(directory) is None
    assert load_svitlobot_key(directory) == old_key

    save_settings(directory, initial)
    save_token(directory, _TOKEN)
    _enter(monkeypatch, "2", "15", "y", "y", "0", "0")
    assert module.main() == 0
    _enter(monkeypatch)
    assert module.main(["--start"]) == 0
    assert SVITLOBOT_KEY_ENV not in launcher.call_args.kwargs["env"]

    new_key = "fictional-new-channel-key"
    monkeypatch.setattr(getpass, "getpass", Mock(return_value=new_key))
    _enter(monkeypatch, "2", "16", "y", "0", "0")
    assert module.main() == 0
    _enter(monkeypatch)
    assert module.main(["--start"]) == 0
    assert launcher.call_args.kwargs["env"][SVITLOBOT_KEY_ENV] == new_key


def test_svitlobot_forget_explains_a_credential_removal_failure(
    deployment: _Deployment,
    settings_backend: tuple[Path, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.core.deployment_settings import (
        CredentialStoreUnavailable,
        load_svitlobot_key,
        save_svitlobot_key,
    )

    module, _, _, _, _ = deployment
    directory, _, _ = settings_backend
    initial = DeploymentSettings(
        (123,), svitlobot_enabled=True, svitlobot_key_saved=True
    )
    save_settings(directory, initial)
    save_svitlobot_key(directory, "fictional-channel-key")
    monkeypatch.setattr(
        module,
        "delete_svitlobot_key",
        Mock(
            side_effect=CredentialStoreUnavailable(
                "The fictional store is unavailable."
            )
        ),
    )
    _enter(monkeypatch, "2", "17", "y", "0", "0")

    assert module.main() == 0
    assert load_settings(directory) == replace(
        initial, svitlobot_enabled=False, svitlobot_key_saved=False
    )
    assert load_svitlobot_key(directory) == "fictional-channel-key"
    assert "SvitloBot is disabled on the next Start." in caplog.text
    assert "The channel key could not be removed." in caplog.text
    assert "retry Forget channel key" in caplog.text
    assert "fictional-channel-key" not in caplog.text
