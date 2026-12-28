"""
Persist launcher settings and store secrets in the protected system keyring.
"""

import json
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol

from app.core.config import (
    CloudflareTurnConfig,
    ConfigError,
    DeyeConfig,
    HikvisionRecorder,
    YasnoConfig,
    parse_hikvision_viewers,
    parse_telegram_user_ids,
    validate_svitlobot_key,
)
from app.core.windows_credentials import WindowsCredentials

_APPLICATION_ID = "home-notify-bot"
_TOKEN_ACCOUNT = "telegram-bot-token"
_HIKVISION_ACCOUNT = "hikvision-recorder"
_HIKVISION_TURN_ACCOUNT = "hikvision-cloudflare-turn"
_SVITLOBOT_ACCOUNT = "svitlobot-channel-key"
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
    hikvision: HikvisionRecorder | None = field(default=None, repr=False)
    hikvision_enabled: bool = False
    hikvision_viewer_emails: tuple[str, ...] = field(default=(), repr=False)
    hikvision_turn_saved: bool = False
    svitlobot_enabled: bool = False
    svitlobot_key_saved: bool = False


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
    recorder_address = data.get("hikvision_address")
    recorder_username = data.get("hikvision_username")
    hikvision_enabled = data.get("hikvision_enabled", False)
    if not isinstance(hikvision_enabled, bool):
        raise TypeError
    hikvision = None
    if (recorder_address, recorder_username) != (None, None):
        if not isinstance(recorder_address, str) or not isinstance(
            recorder_username, str
        ):
            raise ValueError
        hikvision = HikvisionRecorder(recorder_address, recorder_username)
    if (
        (yasno_enabled and yasno is None)
        or (deye_enabled and deye is None)
        or (hikvision_enabled and hikvision is None)
    ):
        raise ValueError
    return DeploymentSettings(
        ids,
        yasno,
        deye,
        yasno_enabled,
        deye_enabled,
        telegram_token_saved,
        hikvision=hikvision,
        hikvision_enabled=hikvision_enabled,
        hikvision_viewer_emails=_decode_viewers(
            data.get("hikvision_viewer_emails", [])
        ),
        hikvision_turn_saved=data.get("hikvision_turn_saved") is True,
        svitlobot_enabled=data.get("svitlobot_enabled") is True,
        svitlobot_key_saved=data.get("svitlobot_key_saved") is True,
    )


def _decode_viewers(data: object) -> tuple[str, ...]:
    try:
        if not isinstance(data, list) or not all(
            isinstance(email, str) and email and "," not in email for email in data
        ):
            raise ConfigError("Invalid viewer list.")
        return parse_hikvision_viewers(",".join(data))
    except ConfigError:
        logging.getLogger("home_notify_bot.deployment").warning(
            "Hikvision remote viewing is disabled because the saved viewer list is invalid."
        )
        return ()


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
    hikvision = configuration.hikvision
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
        "hikvision_enabled": configuration.hikvision_enabled,
        "hikvision_address": hikvision.address if hikvision is not None else None,
        "hikvision_username": hikvision.username if hikvision is not None else None,
        "hikvision_viewer_emails": configuration.hikvision_viewer_emails,
        "hikvision_turn_saved": configuration.hikvision_turn_saved,
        "svitlobot_enabled": configuration.svitlobot_enabled,
        "svitlobot_key_saved": configuration.svitlobot_key_saved,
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


def _credential_names(directory: Path, account: str) -> tuple[str, str]:
    # Resolve aliases to the same user data directory without disclosing its path.
    scope = sha256(os.fsencode(os.path.normcase(directory.resolve()))).hexdigest()
    if sys.platform == "win32":
        # Windows generic credentials are indexed by target, independent of username.
        suffix = f":{account}" if account != _TOKEN_ACCOUNT else ""
        return f"{_APPLICATION_ID}:{scope}{suffix}", account
    return _APPLICATION_ID, f"{account}:{scope}"


def load_token(directory: Path, *, allow_prompt: bool = True) -> str | None:
    """
    Get the launcher credential from the protected system store.

    :param directory: Data directory whose token should be read.
    :param allow_prompt: Whether the system store may request user interaction.
    :return: The stored token or None if the entry is absent.
    :raises CredentialStoreUnavailable: If the store cannot read the entry.
    """
    return _load_secret(directory, _TOKEN_ACCOUNT, allow_prompt=allow_prompt)


def _read_macos_secret_without_prompt(service: str, username: str) -> str | None:
    security = import_module("Security")
    status, allowed = security.SecKeychainGetUserInteractionAllowed(None)
    if status != security.errSecSuccess:
        raise OSError("Unable to read the Keychain interaction setting.")
    if security.SecKeychainSetUserInteractionAllowed(False) != security.errSecSuccess:
        raise OSError("Unable to disable Keychain prompts.")
    try:
        return _system_keyring().get_password(service, username)
    finally:
        if (
            security.SecKeychainSetUserInteractionAllowed(allowed)
            != security.errSecSuccess
        ):
            raise OSError("Unable to restore the Keychain interaction setting.")


def _read_linux_secret_without_prompt(service: str, username: str) -> str | None:
    # Keyring's reader unlocks the collection and item. Use the same configured
    # collection and attribute scheme without invoking its unlocking behavior.
    backend = import_module("keyring.backends.SecretService").Keyring()
    scheme = backend.schemes[backend.scheme]
    attributes = {scheme["service"]: service, scheme["username"]: username}
    storage = import_module("secretstorage")
    with closing(storage.dbus_init()) as connection:
        if hasattr(backend, "preferred_collection"):
            collection = storage.Collection(connection, backend.preferred_collection)
        else:
            collection = storage.Collection(connection)
        if collection.is_locked():
            raise OSError("The Secret Service collection is locked.")
        item = next(collection.search_items(attributes), None)
        if item is None:
            return None
        return bytes(item.get_secret()).decode("utf-8")


def _load_secret(directory: Path, account: str, *, allow_prompt: bool) -> str | None:
    with _credential_operation():
        service, username = _credential_names(directory, account)
        if sys.platform == "win32":
            return WindowsCredentials().get_password(service, username)
        if not allow_prompt:
            if sys.platform == "darwin":
                return _read_macos_secret_without_prompt(service, username)
            return _read_linux_secret_without_prompt(service, username)
        return _system_keyring().get_password(service, username)


def _save_macos_secret(service: str, username: str, secret: str) -> None:
    security = import_module("Security")
    query = {
        security.kSecClass: security.kSecClassGenericPassword,
        security.kSecAttrService: service,
        security.kSecAttrAccount: username,
    }
    value = {security.kSecValueData: secret.encode("utf-8")}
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
    _save_secret(directory, _TOKEN_ACCOUNT, token)


def _save_secret(directory: Path, account: str, secret: str) -> None:
    with _credential_operation():
        service, username = _credential_names(directory, account)
        if sys.platform == "darwin":
            _save_macos_secret(service, username, secret)
        elif sys.platform == "win32":
            WindowsCredentials().set_password(service, username, secret)
        else:
            _system_keyring().set_password(service, username, secret)


def delete_token(directory: Path) -> bool:
    """
    Forget the local token entry if it exists.

    :param directory: Data directory whose token should be removed.
    :return: Whether a credential was removed.
    :raises CredentialStoreUnavailable: If the local entry could not be removed.
    """
    return _delete_secret(directory, _TOKEN_ACCOUNT)


def _delete_secret(directory: Path, account: str) -> bool:
    with _credential_operation():
        service, username = _credential_names(directory, account)
        if sys.platform == "win32":
            return WindowsCredentials().delete_password(service, username)
        backend = _system_keyring()
        if backend.get_password(service, username) is None:
            return False
        backend.delete_password(service, username)
    return True


def load_hikvision_password(
    directory: Path, recorder: HikvisionRecorder, *, allow_prompt: bool = True
) -> str | None:
    """
    Read the password for a configured recorder.

    :param directory: Launcher data directory.
    :param recorder: Recorder that owns the credential.
    :param allow_prompt: Whether the system store may request user interaction.
    :return: The password if present.
    :raises CredentialStoreUnavailable: If the protected store cannot be read.
    """
    entry = _load_secret(directory, _HIKVISION_ACCOUNT, allow_prompt=allow_prompt)
    if entry is None:
        return None
    identity, _, password = entry.partition("\n")
    return password if identity == _recorder_identity(recorder) else None


def save_hikvision_password(
    directory: Path, recorder: HikvisionRecorder, password: str
) -> None:
    """
    Store or replace the recorder password in the protected store.

    :param directory: Launcher data directory.
    :param recorder: Recorder that owns the credential.
    :param password: Password from the hidden prompt.
    :raises CredentialStoreUnavailable: If the protected store cannot save the password.
    """
    _save_secret(
        directory, _HIKVISION_ACCOUNT, f"{_recorder_identity(recorder)}\n{password}"
    )


def delete_hikvision_password(directory: Path) -> bool:
    """
    Forget the recorder password in the protected store.

    :param directory: Launcher data directory.
    :return: Whether the password was present and removed.
    :raises CredentialStoreUnavailable: If the protected store cannot remove the password.
    """
    return _delete_secret(directory, _HIKVISION_ACCOUNT)


def _recorder_identity(recorder: HikvisionRecorder) -> str:
    return sha256(f"{recorder.address}\0{recorder.username}".encode()).hexdigest()


def load_hikvision_turn(
    directory: Path, *, allow_prompt: bool = True
) -> CloudflareTurnConfig | None:
    """
    Read the optional TURN credential pair from the protected store.

    :param directory: Launcher data directory.
    :param allow_prompt: Whether the system store may request user interaction.
    :return: The stored credential pair or None if the entry is absent.
    :raises ConfigError: If the saved credential pair is invalid.
    :raises CredentialStoreUnavailable: If the protected store cannot be read.
    """
    entry = _load_secret(directory, _HIKVISION_TURN_ACCOUNT, allow_prompt=allow_prompt)
    if entry is None:
        return None
    key_id, _, api_token = entry.partition("\n")
    return CloudflareTurnConfig(key_id, api_token)


def save_hikvision_turn(directory: Path, turn: CloudflareTurnConfig) -> None:
    """
    Store or replace both TURN credentials in a single protected entry.

    :param directory: Launcher data directory.
    :param turn: Validated TURN credential pair.
    :raises CredentialStoreUnavailable: If the protected store cannot save the pair.
    """
    _save_secret(directory, _HIKVISION_TURN_ACCOUNT, f"{turn.key_id}\n{turn.api_token}")


def delete_hikvision_turn(directory: Path) -> bool:
    """
    Forget the TURN credential pair in the protected store.

    :param directory: Launcher data directory.
    :return: Whether the pair was present and removed.
    :raises CredentialStoreUnavailable: If the protected store cannot remove the pair.
    """
    return _delete_secret(directory, _HIKVISION_TURN_ACCOUNT)


def load_svitlobot_key(directory: Path, *, allow_prompt: bool = False) -> str | None:
    """
    Read the channel key from the protected credential store.

    :param directory: Stable per-user data directory.
    :param allow_prompt: Whether an interactive launch may request access.
    :return: The channel key or None if no entry is saved.
    :raises CredentialStoreUnavailable: If protected storage cannot be read.
    """
    return _load_secret(directory, _SVITLOBOT_ACCOUNT, allow_prompt=allow_prompt)


def save_svitlobot_key(directory: Path, key: str) -> None:
    """
    Store or replace the channel key separately from other credentials.

    :param directory: Stable per-user data directory.
    :param key: The channel key from the hidden prompt.
    :raises ConfigError: If the key is empty or has control characters.
    :raises CredentialStoreUnavailable: If protected storage cannot be written.
    """
    validate_svitlobot_key(key)
    _save_secret(directory, _SVITLOBOT_ACCOUNT, key)


def delete_svitlobot_key(directory: Path) -> bool:
    """
    Forget the channel key.

    :param directory: Stable per-user data directory.
    :return: Whether the entry existed and was removed.
    :raises CredentialStoreUnavailable: If the saved entry cannot be removed.
    """
    return _delete_secret(directory, _SVITLOBOT_ACCOUNT)
