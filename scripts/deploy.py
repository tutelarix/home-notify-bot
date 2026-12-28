# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "keyring>=25,<26",
#     "platformdirs>=4,<5",
#     "pyobjc-framework-Security>=12,<14; sys_platform == 'darwin'",
#     "pywin32-ctypes>=0.2.3,<1; sys_platform == 'win32'",
#     "secretstorage>=3.2,<4; sys_platform == 'linux'",
# ]
# ///
"""
Set up and start the accompanying bot version on macOS, Ubuntu, or Windows.
"""

import getpass
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import warnings
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from stat import S_ISDIR, S_ISREG

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.config import (
    SVITLOBOT_KEY_ENV,
    CloudflareTurnConfig,
    ConfigError,
    DeyeConfig,
    HikvisionConfig,
    HikvisionRecorder,
    YasnoConfig,
    parse_hikvision_viewers,
    parse_telegram_user_ids,
    recording_links_conflict,
    sqlite_file_uri,
    validate_svitlobot_key,
)
from app.core.deployment_settings import (
    CredentialStoreUnavailable,
    DeploymentSettings,
    delete_hikvision_password,
    delete_hikvision_turn,
    delete_settings,
    delete_svitlobot_key,
    delete_token,
    load_hikvision_password,
    load_hikvision_turn,
    load_settings,
    load_svitlobot_key,
    load_token,
    save_hikvision_password,
    save_hikvision_turn,
    save_settings,
    save_svitlobot_key,
    save_token,
    settings_lock,
    settings_lock_path,
    settings_path,
    user_data_directory,
)
from app.schedules.yasno_history_schema import (
    HistorySchemaError,
    initialize_history_database,
    validate_history_schema,
)

_ADDRESS_ERROR_EXIT_CODE = 2
_RATE_LIMIT_EXIT_CODE = 4
_HISTORY_FILENAME = "notification-history.sqlite"
_INVALID_HISTORY_DATABASE = "Choose a valid SQLite history database or a new file."
_UNWRITABLE_HISTORY_LOCATION = "Cannot write to the selected history location."
_PRIVATE_DIRECTORY_MODE = 0o700
_PRIVATE_FILE_MODE = 0o600
_TOKEN_PATTERN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
_SETTINGS_CHANGED = "Settings changed in another session. Retry the action."
_TOKEN_CHANGED = "The saved Telegram token changed. Retry Start."
_TOKEN_AVAILABLE = "A saved Telegram token is now available. Retry Start."
_MANUAL_START = "Run uv run --no-project scripts/deploy.py without --start."
_START_TOKEN_REQUIRED = f"Unable to read a valid saved Telegram token. {_MANUAL_START}"
_SAVE_CHANGE_PROMPT = "Save this change? [Y/n]: "
_DEYE_ENVIRONMENT_KEYS = ("DEYE_HOST", "DEYE_PORT", "DEYE_UNIT_ID")
_HIKVISION_ENVIRONMENT_KEYS = (
    "HIKVISION_ADDRESS",
    "HIKVISION_USERNAME",
    "HIKVISION_PASSWORD",
    "HIKVISION_VIEWER_EMAILS",
    "HIKVISION_VIEWER_DATA_DIRECTORY",
    "HIKVISION_TURN_KEY_ID",
    "HIKVISION_TURN_API_TOKEN",
)


class _SettingsAction(Enum):
    BACK = "0"
    REPLACE_TELEGRAM_TOKEN = "1"
    EDIT_RECIPIENTS = "2"
    TOGGLE_YASNO = "3"
    EDIT_YASNO_ADDRESS = "4"
    TOGGLE_DEYE = "5"
    EDIT_DEYE_ADDRESS = "6"
    EDIT_HISTORY_PATH = "7"
    FORGET_TELEGRAM_TOKEN = "8"
    RESET = "9"
    TOGGLE_HIKVISION = "10"
    REPLACE_HIKVISION_PASSWORD = "11"
    FORGET_HIKVISION_PASSWORD = "12"
    EDIT_HIKVISION_CONNECTION = "13"
    HIKVISION_REMOTE_VIEWING = "14"
    TOGGLE_SVITLOBOT = "15"
    SET_SVITLOBOT_KEY = "16"
    FORGET_SVITLOBOT_KEY = "17"


class _RemoteViewingAction(Enum):
    BACK = "0"
    VIEWERS = "1"
    NGROK_SETUP = "2"
    TURN = "3"
    DISABLE = "4"


class _TurnAction(Enum):
    BACK = "0"
    SAVE = "1"
    CLEAR = "2"


class _TurnStatus(Enum):
    NOT_CONFIGURED = "Not configured"
    SAVED = "Saved"
    MISSING = "Credentials missing"
    INVALID = "Credentials invalid"
    DISABLED = "Stored, disabled"
    UNAVAILABLE = "Credential store unavailable"


_SETTINGS_MENU = (
    "\nSettings\n\n"
    "Telegram\n"
    f"{_SettingsAction.REPLACE_TELEGRAM_TOKEN.value}) Replace Telegram token\n"
    f"{_SettingsAction.EDIT_RECIPIENTS.value}) Edit allowed Telegram user IDs\n\n"
    "YASNO\n"
    f"{_SettingsAction.TOGGLE_YASNO.value}) Enable or disable YASNO\n"
    f"{_SettingsAction.EDIT_YASNO_ADDRESS.value}) Edit YASNO address\n\n"
    "Deye\n"
    f"{_SettingsAction.TOGGLE_DEYE.value}) Enable or disable Deye\n"
    f"{_SettingsAction.EDIT_DEYE_ADDRESS.value}) Edit Deye logger address\n\n"
    "SvitloBot\n"
    f"{_SettingsAction.TOGGLE_SVITLOBOT.value}) Enable or disable SvitloBot\n"
    f"{_SettingsAction.SET_SVITLOBOT_KEY.value}) Set or replace channel key\n"
    f"{_SettingsAction.FORGET_SVITLOBOT_KEY.value}) Forget channel key\n\n"
    "Hikvision\n"
    f"{_SettingsAction.TOGGLE_HIKVISION.value}) Enable or disable Hikvision\n"
    f"{_SettingsAction.REPLACE_HIKVISION_PASSWORD.value}) Replace Hikvision password\n"
    f"{_SettingsAction.FORGET_HIKVISION_PASSWORD.value}) Forget Hikvision password\n"
    f"{_SettingsAction.EDIT_HIKVISION_CONNECTION.value}) Edit Hikvision connection\n"
    f"{_SettingsAction.HIKVISION_REMOTE_VIEWING.value}) Hikvision remote viewing\n\n"
    "YASNO notification history\n"
    f"{_SettingsAction.EDIT_HISTORY_PATH.value}) Edit history path\n\n"
    "Maintenance\n"
    f"{_SettingsAction.FORGET_TELEGRAM_TOKEN.value}) Forget Telegram token\n"
    f"{_SettingsAction.RESET.value}) Reset settings\n\n"
    f"{_SettingsAction.BACK.value}) Back\n\nChoose an action: "
)

_LOGGER = logging.getLogger("home_notify_bot.deployment")
_ENVIRONMENT_KEYS_TO_CLEAR = (
    "YASNO_STREET",
    "YASNO_HOUSE",
    "NOTIFICATION_HISTORY_PATH",
    "TELEGRAM_BOT_TOKEN",
    "ALLOWED_TELEGRAM_USER_IDS",
    "UV_PROJECT_ENVIRONMENT",
    "VIRTUAL_ENV",
    "UV_ENV_FILE",
    "UV_PROJECT",
    "UV_WORKING_DIR",
    SVITLOBOT_KEY_ENV,
    *_HIKVISION_ENVIRONMENT_KEYS,
)


class _DeploymentError(Exception):
    pass


@dataclass(frozen=True)
class _Deployment:
    directory: Path
    environment: dict[str, str] = field(repr=False)
    uv: str
    data_directory: Path


def _read_token() -> str:
    while True:
        _LOGGER.info("Waiting for bot token input (hidden).")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                token = getpass.getpass("Bot token (hidden): ")
            except getpass.GetPassWarning:
                raise _DeploymentError(
                    "Hidden token entry needs an interactive terminal."
                ) from None
        if any(ord(character) < 32 or ord(character) == 127 for character in token):
            _LOGGER.warning(
                "Token contains control characters. Paste again using the terminal's Paste menu."
            )
        elif any(character.isspace() for character in token):
            _LOGGER.warning("Token must not contain whitespace. Enter it again.")
        elif not _TOKEN_PATTERN.fullmatch(token):
            _LOGGER.warning(
                "Invalid token format. Enter the complete BotFather token again."
            )
        else:
            return token


def _read_deye(default_host: str = "") -> DeyeConfig | None:
    prompt = (
        "Deye logger IP or hostname (Enter to accept configured address, - to skip): "
        if default_host
        else "Deye logger IP or hostname (Enter to skip): "
    )
    host = input(prompt).strip() or default_host
    return DeyeConfig(host) if host and host != "-" else None


def _read_hikvision_password(recorder: HikvisionRecorder) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass("Hikvision recorder password (hidden): ")
        except getpass.GetPassWarning:
            raise _DeploymentError(
                "Hidden password entry needs an interactive terminal."
            ) from None
    return HikvisionConfig(recorder, password).password


def _read_hikvision_turn() -> CloudflareTurnConfig:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key_id = getpass.getpass("Cloudflare TURN key ID (hidden): ")
            api_token = getpass.getpass("Cloudflare TURN API token (hidden): ")
        except getpass.GetPassWarning:
            raise _DeploymentError(
                "Hidden TURN credential entry needs an interactive terminal."
            ) from None
    return CloudflareTurnConfig(key_id, api_token)


def _read_hikvision_recorder(
    previous: HikvisionRecorder | None = None,
) -> HikvisionRecorder:
    suffix = " (Enter to keep): " if previous is not None else ": "
    address = input(f"Hikvision recorder IP, hostname, or HTTP(S) URL{suffix}").strip()
    username = input(f"Hikvision recorder username{suffix}").strip()
    if previous is not None:
        address = address or previous.address
        username = username or previous.username
    return HikvisionRecorder(address, username)


def _read_hikvision() -> HikvisionConfig:
    recorder = _read_hikvision_recorder()
    password = _read_hikvision_password(recorder)
    viewers = (
        _read_hikvision_viewers()
        if _choose_enabled("Enable Hikvision remote viewing? [y/N]: ", default=False)
        else ()
    )
    return HikvisionConfig(recorder, password, viewers)


def _read_hikvision_viewers() -> tuple[str, ...]:
    while True:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                raw = getpass.getpass(
                    "Allowed Gmail addresses (comma-separated, hidden, Enter to cancel): "
                )
            except getpass.GetPassWarning:
                raise _DeploymentError(
                    "Hidden email entry needs an interactive terminal."
                ) from None
        try:
            return parse_hikvision_viewers(raw)
        except ConfigError as error:
            _LOGGER.warning("%s", error)


def _save_new_hikvision(
    directory: Path,
    settings: DeploymentSettings,
    credentials: HikvisionConfig,
    *,
    previous: HikvisionRecorder | None = None,
) -> None:
    previous_password = (
        load_hikvision_password(directory, previous) if previous is not None else None
    )
    save_hikvision_password(directory, credentials.recorder, credentials.password)
    try:
        save_settings(directory, settings)
    except OSError:
        try:
            if previous is not None and previous_password is not None:
                save_hikvision_password(directory, previous, previous_password)
            else:
                delete_hikvision_password(directory)
        except CredentialStoreUnavailable:
            if previous_password is not None:
                _LOGGER.error(
                    "The previous Hikvision password could not be restored. Replace it in Settings."
                )
            else:
                _LOGGER.error(
                    "Hikvision password could not be removed. Retry Forget Hikvision password in Settings."
                )
        raise


def _read_yasno_address(
    deployment: _Deployment,
    previous: YasnoConfig | None = None,
) -> tuple[str, str]:
    while True:
        street = input(
            "\nEnter the full street name in Ukrainian, including its prefix, "
            "exactly as shown by YASNO.\n"
            "Example: вул. Прикладна\n"
            + ("Kyiv street (Enter to keep): " if previous else "Kyiv street: ")
        ).strip()
        house = input(
            "House number (Enter to keep): " if previous else "House number: "
        ).strip()
        if previous is not None:
            street = street or previous.street
            house = house or previous.house
            if (street, house) == (previous.street, previous.house):
                return street, house
        if not street or not house:
            _LOGGER.warning("Street and house are required. Enter them again.")
            continue
        _LOGGER.info("Checking address with YASNO...")
        checked = subprocess.run(
            [
                deployment.uv,
                "run",
                "--locked",
                "--no-dev",
                "python",
                "-m",
                "app.schedules.check_address",
            ],
            cwd=deployment.directory,
            env=dict(deployment.environment, YASNO_STREET=street, YASNO_HOUSE=house),
            check=False,
        )
        if checked.returncode == 0:
            return street, house
        if checked.returncode == _RATE_LIMIT_EXIT_CODE:
            raise _DeploymentError("YASNO rate limit reached. Retry later.")
        if checked.returncode == _ADDRESS_ERROR_EXIT_CODE:
            _LOGGER.warning("Address was not found or is ambiguous.")
        else:
            _LOGGER.warning(
                "YASNO address verification failed; this does not mean the address is absent."
            )
        if input("Enter the address again? [y/N]: ").strip().lower() != "y":
            raise _DeploymentError("Address verification cancelled.")


def _same_existing_file(path: Path, other: Path) -> bool:
    try:
        return path.samefile(other)
    except FileNotFoundError:
        return False


def _history_file_status(
    path: Path, data_directory: Path
) -> tuple[Path, os.stat_result | None]:
    if "\0" in str(path):
        raise _DeploymentError("The history database path could not be resolved.")
    try:
        resolved = path.resolve()
        directory = data_directory.resolve()
        in_data_directory = resolved.parent == directory or _same_existing_file(
            resolved.parent, directory
        )
        for reserved in (
            settings_path(directory),
            settings_lock_path(directory),
        ):
            if (
                (
                    in_data_directory
                    and resolved.name.casefold() == reserved.name.casefold()
                )
                or resolved == reserved.resolve()
                or _same_existing_file(resolved, reserved)
            ):
                raise _DeploymentError(
                    "Choose a history file separate from the launcher's internal files."
                )
        try:
            return resolved, resolved.stat()
        except FileNotFoundError:
            return resolved, None
    except (OSError, RuntimeError):
        raise _DeploymentError(
            "The history database path could not be resolved."
        ) from None


@contextmanager
def _temporary_history_file(path: Path) -> Iterator[None]:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, _PRIVATE_FILE_MODE)
    try:
        original = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    try:
        yield
    finally:
        with suppress(FileNotFoundError):
            if not os.path.samestat(original, path.lstat()):
                raise _DeploymentError(
                    "The selected history file changed during validation."
                )
            path.unlink()


def _read_history_path(default: Path, data_directory: Path) -> Path:
    entered = input(
        f"Notification history database [{default}] (Enter to use this path): "
    ).strip()
    path = Path(entered) if entered else default
    if not path.is_absolute() or not path.name:
        raise _DeploymentError("An absolute history file path is required.")
    target, existing = _history_file_status(path, data_directory)
    if recording_links_conflict(data_directory, target):
        raise _DeploymentError(
            "Choose a history file separate from the launcher's internal files."
        )
    if existing is not None and S_ISDIR(existing.st_mode):
        raise _DeploymentError("An absolute history file path is required.")
    target_parent = target.parent
    in_data_directory = target_parent == data_directory.resolve()
    if not in_data_directory and not target_parent.is_dir():
        raise _DeploymentError(
            "The history file's parent directory must already exist."
        )
    if existing is not None and not S_ISREG(existing.st_mode):
        raise _DeploymentError(_INVALID_HISTORY_DATABASE)

    try:
        if in_data_directory:
            target_parent.mkdir(
                mode=_PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True
            )
        # SQLite needs to be able to create journal files in this directory.
        with tempfile.NamedTemporaryFile(dir=target_parent):
            pass
        if existing is not None:
            with target.open("r+b"):
                pass
    except OSError:
        raise _DeploymentError(_UNWRITABLE_HISTORY_LOCATION) from None

    new_file = existing is None
    try:
        database_uri = sqlite_file_uri(target)
        probe_file = _temporary_history_file(target) if new_file else nullcontext()
        # A writable connection lets SQLite recover an interrupted transaction.
        with (
            probe_file,
            closing(sqlite3.connect(f"{database_uri}?mode=rw", uri=True)) as database,
        ):
            if new_file:
                initialize_history_database(database)
            else:
                if database.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                    raise _DeploymentError(_INVALID_HISTORY_DATABASE)
                validate_history_schema(database)
    except HistorySchemaError as error:
        raise _DeploymentError(str(error)) from None
    except OSError:
        raise _DeploymentError(_UNWRITABLE_HISTORY_LOCATION) from None
    except sqlite3.Error:
        error_message = (
            _UNWRITABLE_HISTORY_LOCATION if new_file else _INVALID_HISTORY_DATABASE
        )
        raise _DeploymentError(error_message) from None
    return path


def _read_recipients() -> tuple[int, ...]:
    _LOGGER.info("Waiting for allowed recipient IDs.")
    recipients = input("Allowed numeric Telegram user IDs (comma-separated): ").strip()
    return parse_telegram_user_ids(recipients)


def _choose_enabled(prompt: str, *, default: bool) -> bool:
    while True:
        choice = input(prompt).strip().lower()
        if not choice:
            return default
        if choice in ("y", "n"):
            return choice == "y"
        _LOGGER.warning("Enter y, n, or press Enter.")


def _setup(
    deployment: _Deployment,
) -> tuple[DeploymentSettings, str, HikvisionConfig | None]:
    token = _read_token()
    recipients = _read_recipients()
    address = None
    if _choose_enabled("Enable YASNO schedules? [Y/n]: ", default=True):
        address = _read_yasno_address(deployment)
    else:
        _LOGGER.info("YASNO schedules disabled.")
    deye = _read_deye(deployment.environment.get("DEYE_HOST", "").strip())
    hikvision = (
        _read_hikvision()
        if _choose_enabled("Enable Hikvision? [Y/n]: ", default=True)
        else None
    )
    yasno = None
    if address is not None:
        street, house = address
        data_directory = deployment.data_directory
        history = _read_history_path(data_directory / _HISTORY_FILENAME, data_directory)
        yasno = YasnoConfig(street, house, history)
    settings = DeploymentSettings(
        recipients,
        yasno,
        deye,
        yasno is not None,
        deye is not None,
        hikvision=hikvision.recorder if hikvision is not None else None,
        hikvision_enabled=hikvision is not None,
        hikvision_viewer_emails=hikvision.viewer_emails
        if hikvision is not None
        else (),
    )
    return settings, token, hikvision


def _save_configured_token(
    deployment: _Deployment, settings: DeploymentSettings, token: str
) -> None:
    save_token(deployment.data_directory, token)
    if not settings.telegram_token_saved:
        save_settings(
            deployment.data_directory, replace(settings, telegram_token_saved=True)
        )


def _save_launch_token(
    deployment: _Deployment,
    settings: DeploymentSettings,
    token: str,
    *,
    expected_saved_token: str | None,
    allow_token_save: bool,
) -> bool:
    try:
        if (
            settings.telegram_token_saved
            and load_token(deployment.data_directory) != expected_saved_token
        ):
            raise _DeploymentError(
                _TOKEN_CHANGED if allow_token_save else _TOKEN_AVAILABLE
            )
        if allow_token_save:
            _save_configured_token(deployment, settings, token)
    except CredentialStoreUnavailable:
        _LOGGER.warning(
            "The system credential store is unavailable. Using the hidden token for this launch only."
        )
        return False
    return allow_token_save


@contextmanager
def _unchanged_settings(
    data_directory: Path, expected: DeploymentSettings | None
) -> Iterator[None]:
    with settings_lock(data_directory):
        if load_settings(data_directory) != expected:
            raise _DeploymentError(_SETTINGS_CHANGED)
        yield


def _require_saved_token(data_directory: Path) -> str:
    try:
        token = load_token(data_directory, allow_prompt=False)
    except CredentialStoreUnavailable:
        raise _DeploymentError(_START_TOKEN_REQUIRED) from None
    if token is None or not _TOKEN_PATTERN.fullmatch(token):
        raise _DeploymentError(_START_TOKEN_REQUIRED)
    return token


def _start(deployment: _Deployment, *, interactive: bool) -> int:
    data_directory = deployment.data_directory
    try:
        saved_settings = load_settings(data_directory)
    except ConfigError as error:
        if not interactive:
            raise _DeploymentError(f"{error} {_MANUAL_START}") from None
        raise
    if not interactive:
        if saved_settings is None:
            raise _DeploymentError(f"First-time setup is required. {_MANUAL_START}")
        if not saved_settings.telegram_token_saved:
            raise _DeploymentError(_START_TOKEN_REQUIRED)
        # Check before dependency installation, then reread under the launch lock.
        _require_saved_token(data_directory)
    if saved_settings and saved_settings.yasno_enabled and saved_settings.yasno:
        _history_file_status(saved_settings.yasno.history_path, data_directory)
    _LOGGER.info("Installing runtime dependencies...")
    subprocess.run(
        [deployment.uv, "sync", "--locked", "--no-dev"],
        cwd=deployment.directory,
        env=deployment.environment,
        check=True,
    )
    _LOGGER.info("Runtime dependencies are ready.")
    allow_token_save = True
    saved_token = None
    new_hikvision = None
    if saved_settings is None:
        settings, token, new_hikvision = _setup(deployment)
    else:
        settings = saved_settings
        if settings.telegram_token_saved:
            process = None
            with _unchanged_settings(data_directory, saved_settings):
                try:
                    saved_token = (
                        load_token(data_directory)
                        if interactive
                        else _require_saved_token(data_directory)
                    )
                except CredentialStoreUnavailable:
                    _LOGGER.warning(
                        "The system credential store is unavailable. Enter a hidden token for this launch only."
                    )
                    allow_token_save = False
                else:
                    if saved_token is not None and _TOKEN_PATTERN.fullmatch(
                        saved_token
                    ):
                        process = _launch(
                            deployment,
                            settings,
                            saved_token,
                            token_saved=True,
                            allow_credential_prompt=interactive,
                        )
            if process is not None:
                return _wait_for_exit(process)
        token = _read_token()

    with _unchanged_settings(data_directory, saved_settings):
        first_setup = saved_settings is None
        if first_setup:
            # Persist the new settings before authorizing any saved credential.
            initial = replace(
                settings,
                hikvision=None,
                hikvision_enabled=False,
                hikvision_viewer_emails=(),
            )
            save_settings(data_directory, initial)
            if new_hikvision is not None:
                try:
                    _save_new_hikvision(data_directory, settings, new_hikvision)
                except (CredentialStoreUnavailable, OSError) as error:
                    item = "settings" if isinstance(error, OSError) else "password"
                    _LOGGER.warning(
                        "Unable to save the Hikvision %s. Hikvision will be skipped. Set it up again in Settings.",
                        item,
                    )
                    settings = initial
        token_saved = _save_launch_token(
            deployment,
            settings,
            token,
            expected_saved_token=saved_token,
            allow_token_save=allow_token_save,
        )
        process = _launch(
            deployment,
            settings,
            token,
            token_saved=token_saved,
            first_setup=first_setup,
        )
    return _wait_for_exit(process)


def _launch(
    deployment: _Deployment,
    settings: DeploymentSettings,
    token: str,
    *,
    token_saved: bool,
    first_setup: bool = False,
    allow_credential_prompt: bool = True,
) -> subprocess.Popen[bytes]:
    runtime_environment = dict(
        deployment.environment,
        TELEGRAM_BOT_TOKEN=token,
        ALLOWED_TELEGRAM_USER_IDS=",".join(map(str, settings.recipients)),
    )
    yasno = settings.yasno if settings.yasno_enabled else None
    deye = settings.deye if settings.deye_enabled else None
    if yasno is not None:
        runtime_environment.update(
            YASNO_STREET=yasno.street,
            YASNO_HOUSE=yasno.house,
            NOTIFICATION_HISTORY_PATH=str(yasno.history_path),
        )
    if deye is not None:
        runtime_environment["DEYE_HOST"] = deye.host
    else:
        for key in _DEYE_ENVIRONMENT_KEYS:
            runtime_environment.pop(key, None)
    _configure_hikvision_environment(
        deployment.data_directory,
        settings,
        runtime_environment,
        allow_credential_prompt=allow_credential_prompt,
    )
    _configure_svitlobot_environment(
        deployment.data_directory,
        settings,
        runtime_environment,
        allow_credential_prompt=allow_credential_prompt,
    )
    _LOGGER.info(
        "Telegram token: %s.", "configured" if token_saved else "this launch only"
    )
    _LOGGER.info(
        "YASNO: %s. Deye: %s.",
        "enabled" if yasno is not None else "disabled",
        "enabled" if deye is not None else "disabled",
    )
    if yasno is not None and first_setup:
        # The initial setup displays the chosen path as UI, outside diagnostics.
        sys.stdout.write(f"YASNO history database {yasno.history_path}\n")
        sys.stdout.flush()
    elif yasno is not None:
        _LOGGER.info("YASNO history configured.")
    _LOGGER.info(
        "Launching bot. Waiting for Telegram startup. Logs: %s",
        deployment.directory / "logs",
    )
    return subprocess.Popen(
        [deployment.uv, "run", "--locked", "--no-dev", "python", "-m", "app"],
        cwd=deployment.directory,
        env=runtime_environment,
    )


def _configure_svitlobot_environment(
    directory: Path,
    settings: DeploymentSettings,
    environment: dict[str, str],
    *,
    allow_credential_prompt: bool,
) -> None:
    if not settings.svitlobot_enabled:
        _LOGGER.info("SvitloBot: Disabled.")
        return
    if not settings.deye_enabled or settings.deye is None:
        _LOGGER.warning("SvitloBot: Disabled. Enable Deye to report GRID state.")
        return
    if not settings.svitlobot_key_saved:
        _LOGGER.warning("SvitloBot: Disabled. Set the channel key in Settings.")
        return
    try:
        key = load_svitlobot_key(directory, allow_prompt=allow_credential_prompt)
        if key is not None:
            validate_svitlobot_key(key)
    except CredentialStoreUnavailable:
        _LOGGER.warning("SvitloBot: Disabled. The credential store is unavailable.")
        return
    except ConfigError:
        _LOGGER.warning(
            "SvitloBot: Disabled. Replace the invalid channel key in Settings."
        )
        return
    if key is None:
        _LOGGER.warning("SvitloBot: Disabled. Set the channel key in Settings.")
        return
    environment[SVITLOBOT_KEY_ENV] = key
    _LOGGER.info("SvitloBot: Enabled.")


def _configure_hikvision_environment(
    directory: Path,
    settings: DeploymentSettings,
    environment: dict[str, str],
    *,
    allow_credential_prompt: bool,
) -> None:
    recorder = settings.hikvision
    if not settings.hikvision_enabled or recorder is None:
        return
    try:
        password = load_hikvision_password(
            directory, recorder, allow_prompt=allow_credential_prompt
        )
    except CredentialStoreUnavailable:
        _LOGGER.warning(
            "The credential store is unavailable. Hikvision will be skipped."
        )
        return
    if not password:
        _LOGGER.warning(
            "Hikvision password is missing. Replace it in Settings to enable Hikvision."
        )
        return
    if "\0" in password:
        _LOGGER.warning(
            "The saved Hikvision password is invalid. Replace it in Settings."
        )
        return
    environment.update(
        HIKVISION_ADDRESS=recorder.address,
        HIKVISION_USERNAME=recorder.username,
        HIKVISION_PASSWORD=password,
    )
    if settings.hikvision_viewer_emails:
        environment["HIKVISION_VIEWER_EMAILS"] = ",".join(
            settings.hikvision_viewer_emails
        )
        if settings.yasno is not None and recording_links_conflict(
            directory, settings.yasno.history_path
        ):
            _LOGGER.warning(
                "Hikvision event recordings are unavailable with the configured YASNO history path."
            )
        else:
            environment["HIKVISION_VIEWER_DATA_DIRECTORY"] = str(directory)
        if settings.hikvision_turn_saved:
            _configure_hikvision_turn_environment(
                directory, environment, allow_credential_prompt=allow_credential_prompt
            )
    _LOGGER.info("Hikvision: enabled.")


def _configure_hikvision_turn_environment(
    directory: Path, environment: dict[str, str], *, allow_credential_prompt: bool
) -> None:
    try:
        turn = load_hikvision_turn(directory, allow_prompt=allow_credential_prompt)
    except CredentialStoreUnavailable:
        _LOGGER.warning(
            "Hikvision TURN is disabled because the credential store is unavailable."
        )
    except ConfigError:
        _LOGGER.warning(
            "Hikvision TURN is disabled because the saved credentials are invalid. Replace them in Settings."
        )
    else:
        if turn is None:
            _LOGGER.warning(
                "Hikvision TURN is disabled because the saved credentials are missing. "
                "Choose Settings > Hikvision remote viewing > Manage Cloudflare TURN credentials > Add credentials."
            )
        else:
            environment.update(
                HIKVISION_TURN_KEY_ID=turn.key_id,
                HIKVISION_TURN_API_TOKEN=turn.api_token,
            )


def _wait_for_exit(process: subprocess.Popen[bytes]) -> int:
    # The terminal delivers Ctrl+C to both processes. Wait for the bot to finish.
    while True:
        try:
            code = process.wait()
            _LOGGER.log(
                logging.INFO if code == 0 else logging.ERROR,
                "Bot process exited (code=%s).",
                code,
            )
            return code
        except KeyboardInterrupt:
            _LOGGER.info("Waiting for bot shutdown.")


def _edit_settings(
    deployment: _Deployment, settings: DeploymentSettings, action: _SettingsAction
) -> DeploymentSettings:
    yasno, deye = settings.yasno, settings.deye
    match action:
        case _SettingsAction.EDIT_RECIPIENTS:
            return replace(settings, recipients=_read_recipients())
        case _SettingsAction.TOGGLE_YASNO:
            prompt = (
                "Enable YASNO schedules? [Y/n]: "
                if settings.yasno_enabled
                else "Enable YASNO schedules? [y/N]: "
            )
            enabled = _choose_enabled(prompt, default=settings.yasno_enabled)
            if enabled and yasno is None:
                street, house = _read_yasno_address(deployment)
                directory = deployment.data_directory
                history = _read_history_path(directory / _HISTORY_FILENAME, directory)
                yasno = YasnoConfig(street, house, history)
            return replace(settings, yasno=yasno, yasno_enabled=enabled)
        case _SettingsAction.EDIT_YASNO_ADDRESS:
            if yasno is None:
                raise _DeploymentError("Enable YASNO first to add an address.")
            street, house = _read_yasno_address(deployment, previous=yasno)
            return replace(settings, yasno=replace(yasno, street=street, house=house))
        case _SettingsAction.TOGGLE_DEYE:
            prompt = (
                "Enable Deye? [Y/n]: "
                if settings.deye_enabled
                else "Enable Deye? [y/N]: "
            )
            enabled = _choose_enabled(prompt, default=settings.deye_enabled)
            if enabled and deye is None:
                deye = _read_deye()
            return replace(
                settings, deye=deye, deye_enabled=enabled and deye is not None
            )
        case _SettingsAction.EDIT_DEYE_ADDRESS:
            host = input("Deye logger IP or hostname (Enter to keep): ").strip()
            return replace(settings, deye=DeyeConfig(host)) if host else settings
        case _SettingsAction.EDIT_HISTORY_PATH:
            if yasno is None:
                raise _DeploymentError("Enable YASNO first to choose a history path.")
            history = _read_history_path(yasno.history_path, deployment.data_directory)
            return replace(settings, yasno=replace(yasno, history_path=history))
        case _:
            raise _DeploymentError("Unknown action.")


def _forget_token(data_directory: Path) -> None:
    try:
        removed = delete_token(data_directory)
    except CredentialStoreUnavailable:
        _LOGGER.error(
            "Telegram token could not be removed. Check the system credential store and retry Forget Telegram token."
        )
        return
    if removed:
        _LOGGER.info("Local Telegram token removed.")
    else:
        _LOGGER.info("Local Telegram token is already absent.")


def _reset_settings(data_directory: Path) -> None:
    unreadable = False
    try:
        settings = load_settings(data_directory)
    except ConfigError:
        settings = None
        unreadable = True
        _LOGGER.warning("The saved history path could not be read.")
    history = (
        f"Reset keeps the YASNO history database at {settings.yasno.history_path}."
        if settings is not None and settings.yasno is not None
        else "Reset keeps any YASNO history databases on disk."
    )
    if not _choose_enabled(
        f"{history}\nRemove the saved settings and local credentials? [y/N]: ",
        default=False,
    ):
        _LOGGER.info("Reset cancelled.")
        return
    with settings_lock(data_directory):
        try:
            current = load_settings(data_directory)
        except ConfigError:
            if not unreadable:
                raise _DeploymentError(_SETTINGS_CHANGED) from None
        else:
            if unreadable or current != settings:
                raise _DeploymentError(_SETTINGS_CHANGED)
        try:
            delete_svitlobot_key(data_directory)
        except CredentialStoreUnavailable:
            _LOGGER.error(
                "The SvitloBot channel key could not be removed. "
                "Unlock the credential store and retry Reset settings."
            )
        try:
            delete_hikvision_turn(data_directory)
        except CredentialStoreUnavailable:
            _LOGGER.error(
                "Cloudflare TURN credentials could not be removed. "
                "Unlock the credential store and retry Reset settings."
            )
        try:
            delete_hikvision_password(data_directory)
        except CredentialStoreUnavailable:
            _LOGGER.error(
                "Hikvision password could not be removed. Unlock the credential store and retry Forget Hikvision password."
            )
        try:
            removed = delete_settings(data_directory)
        except OSError:
            _LOGGER.error(
                "Settings file could not be removed. Check file permissions and retry Reset settings."
            )
        else:
            _LOGGER.info(
                "Settings file removed."
                if removed
                else "Settings file is already absent."
            )
        _forget_token(data_directory)


def _edit_hikvision(
    deployment: _Deployment, settings: DeploymentSettings, action: _SettingsAction
) -> None:
    directory = deployment.data_directory
    recorder = settings.hikvision
    if action is _SettingsAction.TOGGLE_HIKVISION:
        default = settings.hikvision_enabled
        prompt = "Enable Hikvision? [Y/n]: " if default else "Enable Hikvision? [y/N]: "
        enabled = _choose_enabled(prompt, default=default)
        credentials = _read_hikvision() if enabled and recorder is None else None
        updated = replace(
            settings,
            hikvision_enabled=enabled,
            hikvision=credentials.recorder if credentials is not None else recorder,
            hikvision_viewer_emails=credentials.viewer_emails
            if credentials is not None
            else settings.hikvision_viewer_emails,
        )
        if updated != settings and _choose_enabled(_SAVE_CHANGE_PROMPT, default=True):
            with _unchanged_settings(directory, settings):
                if credentials is not None:
                    _save_new_hikvision(directory, updated, credentials)
                else:
                    save_settings(directory, updated)
            _LOGGER.info("Settings saved.")
        return
    if recorder is None:
        raise _DeploymentError("Enable Hikvision first to add a recorder.")
    if action is _SettingsAction.EDIT_HIKVISION_CONNECTION:
        edited = _read_hikvision_recorder(recorder)
        if edited == recorder:
            _LOGGER.info("Settings unchanged.")
            return
        credentials = HikvisionConfig(edited, _read_hikvision_password(edited))
        if _choose_enabled(_SAVE_CHANGE_PROMPT, default=True):
            with _unchanged_settings(directory, settings):
                _save_new_hikvision(
                    directory,
                    replace(settings, hikvision=edited),
                    credentials,
                    previous=recorder,
                )
            _LOGGER.info("Settings saved.")
        return
    if action is _SettingsAction.REPLACE_HIKVISION_PASSWORD:
        password = _read_hikvision_password(recorder)
        if _choose_enabled(
            "Replace the saved Hikvision password? [y/N]: ", default=False
        ):
            with _unchanged_settings(directory, settings):
                save_hikvision_password(directory, recorder, password)
            _LOGGER.info("Hikvision password saved.")


def _forget_hikvision_password(directory: Path) -> None:
    if _choose_enabled("Forget the saved Hikvision password? [y/N]: ", default=False):
        with settings_lock(directory):
            removed = delete_hikvision_password(directory)
        _LOGGER.info(
            "Hikvision password removed."
            if removed
            else "Hikvision password is already absent."
        )


def _turn_status(directory: Path, settings: DeploymentSettings) -> _TurnStatus:
    try:
        stored = load_hikvision_turn(directory)
    except CredentialStoreUnavailable:
        return _TurnStatus.UNAVAILABLE
    except ConfigError:
        return (
            _TurnStatus.INVALID
            if settings.hikvision_turn_saved
            else _TurnStatus.DISABLED
        )
    if stored is None:
        return (
            _TurnStatus.MISSING
            if settings.hikvision_turn_saved
            else _TurnStatus.NOT_CONFIGURED
        )
    return _TurnStatus.SAVED if settings.hikvision_turn_saved else _TurnStatus.DISABLED


def _manage_hikvision_turn(
    directory: Path, settings: DeploymentSettings, status: _TurnStatus
) -> None:
    if status is _TurnStatus.UNAVAILABLE and not settings.hikvision_turn_saved:
        raise _DeploymentError(
            "Unlock the system credential store and reopen Hikvision remote viewing."
        )
    if status is not _TurnStatus.NOT_CONFIGURED:
        save_label = (
            "Add credentials"
            if status is _TurnStatus.MISSING
            else "Replace credentials"
        )
        choice = input(
            "\nCloudflare TURN credentials\n\n"
            f"{_TurnAction.SAVE.value}) {save_label}\n"
            f"{_TurnAction.CLEAR.value}) Clear credentials\n"
            f"{_TurnAction.BACK.value}) Back\n\nChoose an action: "
        ).strip()
        if choice == _TurnAction.BACK.value:
            return
        if choice == _TurnAction.CLEAR.value:
            _clear_hikvision_turn(directory, settings)
            return
        if choice != _TurnAction.SAVE.value:
            raise _DeploymentError("Unknown action.")

    turn = _read_hikvision_turn()
    if _choose_enabled(
        "Save these Cloudflare TURN credentials? [y/N]: ", default=False
    ):
        with _unchanged_settings(directory, settings):
            save_hikvision_turn(directory, turn)
            if not settings.hikvision_turn_saved:
                save_settings(directory, replace(settings, hikvision_turn_saved=True))
        _LOGGER.info("Cloudflare TURN credentials saved. They apply on the next Start.")


def _clear_hikvision_turn(directory: Path, settings: DeploymentSettings) -> None:
    if not _choose_enabled(
        "Clear saved Cloudflare TURN credentials? [y/N]: ", default=False
    ):
        return
    with _unchanged_settings(directory, settings):
        if settings.hikvision_turn_saved:
            save_settings(directory, replace(settings, hikvision_turn_saved=False))
        try:
            removed = delete_hikvision_turn(directory)
        except CredentialStoreUnavailable:
            raise _DeploymentError(
                "Cloudflare TURN is disabled. Unlock the credential store, open the Cloudflare TURN item under Hikvision remote viewing, and retry Clear credentials."
            ) from None
    _LOGGER.info(
        "Cloudflare TURN credentials cleared."
        if removed
        else "Cloudflare TURN credentials are already absent."
    )


def _manage_remote_viewing(directory: Path, settings: DeploymentSettings) -> None:
    turn_status = _turn_status(directory, settings)
    while True:
        viewers = settings.hikvision_viewer_emails
        viewer_status = "Configured" if viewers else "Disabled"
        viewer_label = (
            "Edit allowed Gmail addresses" if viewers else "Enable remote viewing"
        )
        turn_action = "Add" if turn_status is _TurnStatus.NOT_CONFIGURED else "Manage"
        disable = (
            f"{_RemoteViewingAction.DISABLE.value}) Disable remote viewing\n"
            if viewers
            else ""
        )
        choice = input(
            "\nHikvision remote viewing\n"
            f"Viewer access: {viewer_status}\nCloudflare TURN: {turn_status.value}\n\n"
            f"{_RemoteViewingAction.VIEWERS.value}) {viewer_label}\n"
            f"{_RemoteViewingAction.NGROK_SETUP.value}) Show ngrok setup instructions\n"
            f"{_RemoteViewingAction.TURN.value}) {turn_action} Cloudflare TURN credentials\n"
            f"{disable}"
            f"{_RemoteViewingAction.BACK.value}) Back\n\nChoose an action: "
        ).strip()
        if choice == _RemoteViewingAction.BACK.value:
            return
        if choice == _RemoteViewingAction.NGROK_SETUP.value:
            _LOGGER.info(
                "Install ngrok for your operating system. Run these commands in the terminal as the user who launches the bot:\n"
                '  ngrok config add-authtoken "YOUR_AUTHTOKEN"\n'
                "  ngrok config check\n"
                "Find your authtoken at https://dashboard.ngrok.com/get-started/your-authtoken. "
                "With Hikvision remote viewing enabled, the bot starts ngrok when you choose Start."
            )
            continue
        if choice == _RemoteViewingAction.TURN.value:
            _manage_hikvision_turn(directory, settings, turn_status)
            updated = load_settings(directory)
            if updated is None:
                raise _DeploymentError(_SETTINGS_CHANGED)
            settings = updated
            turn_status = _turn_status(directory, settings)
            continue
        if choice == _RemoteViewingAction.VIEWERS.value:
            if settings.hikvision is None:
                raise _DeploymentError("Enable Hikvision first to add a recorder.")
            new_viewers = _read_hikvision_viewers()
            if (
                not new_viewers
                or new_viewers == viewers
                or not _choose_enabled(
                    "Save these Hikvision viewers? [y/N]: ", default=False
                )
            ):
                continue
        elif choice == _RemoteViewingAction.DISABLE.value and viewers:
            if not _choose_enabled(
                "Disable Hikvision remote viewing? [y/N]: ", default=False
            ):
                continue
            new_viewers = ()
        else:
            raise _DeploymentError("Unknown action.")

        with _unchanged_settings(directory, settings):
            settings = replace(settings, hikvision_viewer_emails=new_viewers)
            save_settings(directory, settings)
        _LOGGER.info("Settings saved. The viewer list applies on the next Start.")


def _edit_svitlobot(
    directory: Path, settings: DeploymentSettings, action: _SettingsAction
) -> None:
    if action is _SettingsAction.TOGGLE_SVITLOBOT:
        default = settings.svitlobot_enabled
        prompt = "Enable SvitloBot? [Y/n]: " if default else "Enable SvitloBot? [y/N]: "
        enabled = _choose_enabled(prompt, default=default)
        if enabled != default and _choose_enabled(_SAVE_CHANGE_PROMPT, default=True):
            with _unchanged_settings(directory, settings):
                save_settings(directory, replace(settings, svitlobot_enabled=enabled))
            _LOGGER.info("Settings saved. The change applies on the next Start.")
        else:
            _LOGGER.info("Settings unchanged.")
        return
    if action is _SettingsAction.SET_SVITLOBOT_KEY:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                key = getpass.getpass(
                    "SvitloBot channel key (hidden, Enter to cancel): "
                )
            except getpass.GetPassWarning:
                raise _DeploymentError(
                    "Hidden channel key entry needs an interactive terminal."
                ) from None
        if not key or not _choose_enabled(
            "Save this SvitloBot channel key? [y/N]: ", default=False
        ):
            _LOGGER.info("Channel key entry cancelled.")
            return
        with _unchanged_settings(directory, settings):
            save_svitlobot_key(directory, key.strip())
            if not settings.svitlobot_key_saved:
                save_settings(directory, replace(settings, svitlobot_key_saved=True))
        _LOGGER.info(
            "SvitloBot channel key saved. The change applies on the next Start."
        )
        return
    if not _choose_enabled(
        "Forget the SvitloBot channel key and disable transmission? [y/N]: ",
        default=False,
    ):
        _LOGGER.info("Channel key removal cancelled.")
        return
    with _unchanged_settings(directory, settings):
        if settings.svitlobot_enabled or settings.svitlobot_key_saved:
            save_settings(
                directory,
                replace(settings, svitlobot_enabled=False, svitlobot_key_saved=False),
            )
        try:
            delete_svitlobot_key(directory)
        except CredentialStoreUnavailable:
            _LOGGER.error(
                "SvitloBot is disabled on the next Start. The channel key could not be "
                "removed. Unlock the credential store and retry Forget channel key."
            )
            return
    _LOGGER.info(
        "SvitloBot channel key forgotten. The change applies on the next Start."
    )


def _settings(deployment: _Deployment) -> None:
    while True:
        choice = input(_SETTINGS_MENU).strip()
        try:
            action = _SettingsAction(choice)
        except ValueError:
            action = None
        if action is _SettingsAction.BACK:
            return
        try:
            if action is _SettingsAction.FORGET_TELEGRAM_TOKEN:
                with settings_lock(deployment.data_directory):
                    _forget_token(deployment.data_directory)
                continue
            if action is _SettingsAction.RESET:
                _reset_settings(deployment.data_directory)
                continue
            if action is _SettingsAction.FORGET_HIKVISION_PASSWORD:
                _forget_hikvision_password(deployment.data_directory)
                continue
            settings = load_settings(deployment.data_directory)
            if settings is None:
                raise _DeploymentError(
                    "Select Start to complete the initial setup first."
                )
            if action is None:
                raise _DeploymentError("Unknown action.")
            if action in (
                _SettingsAction.TOGGLE_SVITLOBOT,
                _SettingsAction.SET_SVITLOBOT_KEY,
                _SettingsAction.FORGET_SVITLOBOT_KEY,
            ):
                _edit_svitlobot(deployment.data_directory, settings, action)
                continue
            if action is _SettingsAction.HIKVISION_REMOTE_VIEWING:
                _manage_remote_viewing(deployment.data_directory, settings)
                continue
            if action in (
                _SettingsAction.TOGGLE_HIKVISION,
                _SettingsAction.REPLACE_HIKVISION_PASSWORD,
                _SettingsAction.EDIT_HIKVISION_CONNECTION,
            ):
                _edit_hikvision(deployment, settings, action)
                continue
            if action is _SettingsAction.REPLACE_TELEGRAM_TOKEN:
                token = _read_token()
                if _choose_enabled(
                    "Replace the saved Telegram token? [y/N]: ", default=False
                ):
                    with _unchanged_settings(deployment.data_directory, settings):
                        _save_configured_token(deployment, settings, token)
                    _LOGGER.info("Telegram token saved.")
                else:
                    _LOGGER.info("Token replacement cancelled.")
                continue
            updated = _edit_settings(deployment, settings, action)
            recipients_changed = updated.recipients != settings.recipients
            prompt = (
                "Save these Telegram recipients? [y/N]: "
                if recipients_changed
                else _SAVE_CHANGE_PROMPT
            )
            if updated != settings and _choose_enabled(
                prompt, default=not recipients_changed
            ):
                with _unchanged_settings(deployment.data_directory, settings):
                    save_settings(deployment.data_directory, updated)
                _LOGGER.info("Settings saved.")
            else:
                _LOGGER.info("Settings unchanged.")
        except (ConfigError, CredentialStoreUnavailable, _DeploymentError) as error:
            _LOGGER.error("%s", error)
        except OSError:
            _LOGGER.error("Unable to access the settings file or selected path.")


def main(argv: Sequence[str] = ()) -> int:
    """
    Set up and start the project containing this script.

    :param argv: Command-line arguments after the script name.
    :return: Bot exit code, one on deployment failure, or 130 on cancelled input.
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _ENVIRONMENT_KEYS_TO_CLEAR
    }
    try:
        arguments = tuple(argv)
        if arguments not in ((), ("--start",)):
            raise _DeploymentError("Run with --start or without arguments.")
        start_only = bool(arguments)
        while True:
            action = (
                "1"
                if start_only
                else input(
                    "\nDeployment\n\n1) Start\n2) Settings\n0) Exit\n\nChoose an action: "
                ).strip()
            )
            if action == "0":
                return 0
            if action not in ("1", "2"):
                raise _DeploymentError("Unknown action.")
            _LOGGER.info("Checking project files and uv...")
            uv = shutil.which("uv")
            if not uv:
                raise _DeploymentError("Install uv before running this script.")
            # Bind setup to the release containing the script.
            directory = Path(__file__).resolve().parent.parent
            if not all(
                (directory / name).is_file()
                for name in ("pyproject.toml", "uv.lock", "app/__main__.py")
            ):
                raise _DeploymentError(
                    "Required project files are missing. Use a complete checkout or archive."
                )
            _LOGGER.info("Project files and uv are ready.")
            deployment = _Deployment(directory, environment, uv, user_data_directory())
            if action == "1":
                return _start(deployment, interactive=not start_only)
            _settings(deployment)
    except (_DeploymentError, ConfigError) as error:
        _LOGGER.error("%s", error)
    except subprocess.CalledProcessError as error:
        _LOGGER.error(
            "Dependency installation failed (exit %s). Review the output before retrying.",
            error.returncode,
        )
    except (OSError, UnicodeError):
        _LOGGER.error(
            "Unable to access a deployment file, directory, or required executable."
        )
    except (EOFError, KeyboardInterrupt):
        _LOGGER.info("Deployment input cancelled.")
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
