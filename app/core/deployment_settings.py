"""
Persist launcher settings and store the Telegram credential in a system keyring.
"""

import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol

from app.core.config import (
    ConfigError,
    DeyeConfig,
    YasnoConfig,
    parse_telegram_user_ids,
)
from app.core.windows_credentials import WindowsCredentials

_APPLICATION_ID = "home-notify-bot"
_TOKEN_ACCOUNT = "telegram-bot-token"
_SETTINGS_FILENAME = "settings.json"
_SETTINGS_LOCK_FILENAME = "settings.lock"
_SCHEMA_VERSION = 1
_PRIVATE_DIRECTORY_MODE = 0o700
_PRIVATE_FILE_MODE = 0o600
_SYSTEM_KEYRINGS = {
    "darwin": ("keyring.backends.macOS", "Keyring"),
    "linux": ("keyring.backends.SecretService", "Keyring"),
}


@dataclass(frozen=True, slots=True)
class DeploymentSettings:
    """
    Hold launcher settings and retain integration details while disabled.
    """

    recipients: tuple[int, ...] = field(repr=False)
    yasno: YasnoConfig | None = field(default=None, repr=False)
    deye: DeyeConfig | None = field(default=None, repr=False)
    yasno_enabled: bool = False
    deye_enabled: bool = False
    telegram_token_saved: bool = False


class CredentialStoreUnavailable(RuntimeError):
    """
    Report that the protected system credential operation could not complete.
    """


class _Keyring(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def delete_password(self, service: str, username: str) -> None: ...


@contextmanager
def _credential_operation() -> Iterator[None]:
    try:
        yield
    except Exception:  # noqa: BLE001 - backend failures vary and may include secrets
        raise CredentialStoreUnavailable(
            "The system credential store is unavailable."
        ) from None


def _system_keyring() -> _Keyring:
    # Select only the native stores, independently of keyring's global settings.
    module_name, backend_name = _SYSTEM_KEYRINGS[sys.platform]
    backend: _Keyring = getattr(import_module(module_name), backend_name)()
    return backend


def user_data_directory() -> Path:
    """
    Resolve the stable user data directory without creating it.

    :return: Absolute per-user path shared by all release directories.
    :raises OSError: If the platform does not provide an absolute data path.
    """
    platformdirs = import_module("platformdirs")
    directory = Path(
        platformdirs.user_data_dir(_APPLICATION_ID, appauthor=False, roaming=False)
    )
    if not directory.is_absolute():
        raise OSError("The user data directory must be absolute.")
    return directory


def settings_path(directory: Path) -> Path:
    """
    Locate the settings file shared by the user's releases.

    :param directory: Platform data directory for the current user.
    :return: Path to the settings file.
    """
    return directory / _SETTINGS_FILENAME


def settings_lock_path(directory: Path) -> Path:
    """
    Locate the persistent lock file shared by the user's launchers.

    :param directory: Platform data directory for the current user.
    :return: Path to the lock file.
    """
    return directory / _SETTINGS_LOCK_FILENAME


@contextmanager
def settings_lock(directory: Path) -> Iterator[None]:
    """
    Serialize launcher updates and startup checks for one data directory.

    :param directory: Platform data directory for the current user.
    :yields: Access for a short settings operation.
    :raises ConfigError: If the settings lock cannot be acquired.
    """
    directory.mkdir(mode=_PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    descriptor = os.open(
        settings_lock_path(directory), os.O_RDWR | os.O_CREAT, _PRIVATE_FILE_MODE
    )
    with os.fdopen(descriptor, "r+b"):
        try:
            if os.name == "nt":
                msvcrt = import_module("msvcrt")
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                fcntl = import_module("fcntl")
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ConfigError(
                "Unable to lock settings. Retry when other deployment actions finish."
            ) from None
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_UN)


def _decode_settings(data: object) -> DeploymentSettings:
    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != _SCHEMA_VERSION
    ):
        raise ValueError
    recipients = data.get("allowed_telegram_user_ids")
    if not isinstance(recipients, list) or any(
        type(value) is not int for value in recipients
    ):
        raise ValueError
    ids = parse_telegram_user_ids(",".join(map(str, recipients)))
    yasno_enabled = data.get("yasno_enabled")
    deye_enabled = data.get("deye_enabled")
    telegram_token_saved = data.get("telegram_token_saved", False)
    if (
        not isinstance(yasno_enabled, bool)
        or not isinstance(deye_enabled, bool)
        or not isinstance(telegram_token_saved, bool)
    ):
        raise TypeError
    street, house, history = (
        data.get(key)
        for key in ("yasno_street", "yasno_house", "notification_history_path")
    )
    yasno = None
    if (street, house, history) != (None, None, None):
        if (
            not isinstance(street, str)
            or not street.strip()
            or not isinstance(house, str)
            or not house.strip()
            or not isinstance(history, str)
            or "\0" in history
        ):
            raise ValueError
        path = Path(history)
        if not path.is_absolute() or not path.name:
            raise ValueError
        yasno = YasnoConfig(street, house, path)
    host = data.get("deye_host")
    if host is not None and not isinstance(host, str):
        raise ValueError
    deye = DeyeConfig(host) if host is not None else None
    if (yasno_enabled and yasno is None) or (deye_enabled and deye is None):
        raise ValueError
    return DeploymentSettings(
        ids, yasno, deye, yasno_enabled, deye_enabled, telegram_token_saved
    )


def load_settings(directory: Path) -> DeploymentSettings | None:
    """
    Read and validate the launcher's persistent settings.

    :param directory: Platform data directory for the current user.
    :return: Saved settings or None if the file is absent.
    :raises ConfigError: If the saved file is unreadable or invalid.
    """
    try:
        return _decode_settings(
            json.loads(settings_path(directory).read_text(encoding="utf-8"))
        )
    except FileNotFoundError:
        return None
    except (OSError, TypeError, ValueError, RecursionError):
        raise ConfigError(
            "Unable to load saved settings. Use Settings to reset them or restore the settings file."
        ) from None


def save_settings(directory: Path, configuration: DeploymentSettings) -> None:
    """
    Atomically replace the private configuration file with the selected settings.

    :param directory: Absolute platform data directory for the current user.
    :param configuration: Validated settings selected in deployment.
    :raises OSError: If the settings file cannot be created or replaced.
    """
    yasno, deye = configuration.yasno, configuration.deye
    settings = {
        "schema_version": _SCHEMA_VERSION,
        "allowed_telegram_user_ids": configuration.recipients,
        "telegram_token_saved": configuration.telegram_token_saved,
        "yasno_enabled": configuration.yasno_enabled,
        "yasno_street": yasno.street if yasno is not None else None,
        "yasno_house": yasno.house if yasno is not None else None,
        "notification_history_path": str(yasno.history_path)
        if yasno is not None
        else None,
        "deye_enabled": configuration.deye_enabled,
        "deye_host": deye.host if deye is not None else None,
    }
    directory.mkdir(mode=_PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(settings, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        temporary.replace(settings_path(directory))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def delete_settings(directory: Path) -> bool:
    """
    Remove the saved settings file.

    :param directory: Platform data directory for the current user.
    :return: Whether a file was removed.
    :raises OSError: If the file could not be removed.
    """
    try:
        settings_path(directory).unlink()
    except FileNotFoundError:
        return False
    return True


def _credential_names(directory: Path) -> tuple[str, str]:
    # Resolve aliases to the same user data directory without disclosing its path.
    scope = sha256(os.fsencode(os.path.normcase(directory.resolve()))).hexdigest()
    if sys.platform == "win32":
        # Windows generic credentials are indexed by target, independent of username.
        return f"{_APPLICATION_ID}:{scope}", _TOKEN_ACCOUNT
    return _APPLICATION_ID, f"{_TOKEN_ACCOUNT}:{scope}"


def load_token(directory: Path) -> str | None:
    """
    Get the launcher credential from the protected system store.

    :param directory: Data directory whose token should be read.
    :return: The stored token or None if the entry is absent.
    :raises CredentialStoreUnavailable: If the store cannot read the entry.
    """
    with _credential_operation():
        service, username = _credential_names(directory)
        if sys.platform == "win32":
            return WindowsCredentials().get_password(service, username)
        return _system_keyring().get_password(service, username)


def _save_macos_token(service: str, username: str, token: str) -> None:
    security = import_module("Security")
    query = {
        security.kSecClass: security.kSecClassGenericPassword,
        security.kSecAttrService: service,
        security.kSecAttrAccount: username,
    }
    value = {security.kSecValueData: token.encode("utf-8")}
    # Keyring's macOS setter deletes the existing item before adding a new one.
    status = security.SecItemUpdate(query, value)
    if status == security.errSecItemNotFound:
        status, _ = security.SecItemAdd({**query, **value}, None)
    if status != security.errSecSuccess:
        raise OSError("The Keychain write failed.")


def save_token(directory: Path, token: str) -> None:
    """
    Save the Telegram token using the platform's protected credential store.

    :param directory: Data directory whose token should be saved.
    :param token: Token from the launcher's hidden prompt.
    :raises CredentialStoreUnavailable: If the protected store cannot save the token.
    """
    with _credential_operation():
        service, username = _credential_names(directory)
        if sys.platform == "darwin":
            _save_macos_token(service, username, token)
        elif sys.platform == "win32":
            WindowsCredentials().set_password(service, username, token)
        else:
            _system_keyring().set_password(service, username, token)


def delete_token(directory: Path) -> bool:
    """
    Forget the local token entry if it exists.

    :param directory: Data directory whose token should be removed.
    :return: Whether a credential was removed.
    :raises CredentialStoreUnavailable: If the local entry could not be removed.
    """
    with _credential_operation():
        service, username = _credential_names(directory)
        if sys.platform == "win32":
            return WindowsCredentials().delete_password(service, username)
        backend = _system_keyring()
        if backend.get_password(service, username) is None:
            return False
        backend.delete_password(service, username)
    return True
