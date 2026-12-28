"""
Read and validate application configuration.
"""

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_YASNO_SOURCE_TIME_ZONE = "Europe/Kyiv"
_DEFAULT_TIME_ZONE = _YASNO_SOURCE_TIME_ZONE
HIKVISION_RECORDING_LINKS_FILENAME = "hikvision-recording-links.sqlite"
HIKVISION_RECORDING_SIDECAR_SUFFIXES = ("-journal", "-shm", "-wal")
SVITLOBOT_KEY_ENV = "SVITLOBOT_CHANNEL_KEY"
_TURN_CREDENTIAL = re.compile(r"[A-Za-z0-9_-]+")


def sqlite_file_uri(path: Path) -> str:
    """
    Convert an absolute path to a file URI for SQLite.

    :param path: Absolute path to the database.
    :return: SQLite file URI with an empty authority, also for UNC paths.
    """
    uri = path.as_uri()
    if not uri.startswith("file:///"):
        return f"file:////{uri.removeprefix('file://')}"
    return uri


def recording_links_conflict(directory: Path, history_path: Path) -> bool:
    """
    Check whether the private recording store could overwrite YASNO history.

    :param directory: Private directory for the recording link store.
    :param history_path: Configured YASNO history path.
    :return: Whether the path is reserved or cannot be checked safely.
    """
    try:
        target = history_path.resolve()
        directory = directory.resolve()
        for suffix in ("", *HIKVISION_RECORDING_SIDECAR_SUFFIXES):
            reserved = directory / f"{HIKVISION_RECORDING_LINKS_FILENAME}{suffix}"
            if target == reserved.resolve() or _is_same_file(target, reserved):
                return True
            if target.name.casefold() == reserved.name.casefold() and (
                target.parent == directory or _is_same_file(target.parent, directory)
            ):
                return True
    except (OSError, RuntimeError, ValueError):
        return True
    return False


def _is_same_file(left: Path, right: Path) -> bool:
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


def _default_time_zone() -> ZoneInfo:
    return ZoneInfo(_DEFAULT_TIME_ZONE)


def yasno_source_zone(time_zone: ZoneInfo) -> ZoneInfo:
    """
    Resolve the source's schedule calendar when wiring the YASNO integration.

    :param time_zone: Application time zone, reused when it matches the source.
    :return: Zone used for YASNO calendar dates and interval boundaries.
    """
    if time_zone.key == _YASNO_SOURCE_TIME_ZONE:
        return time_zone
    return ZoneInfo(_YASNO_SOURCE_TIME_ZONE)


class ConfigError(ValueError):
    """
    Configuration error safe to display to the user.
    """


@dataclass(frozen=True, slots=True)
class YasnoConfig:
    """
    Hold schedule-source configuration independently of Telegram credentials.
    """

    street: str = field(repr=False)
    house: str = field(repr=False)
    history_path: Path = field(repr=False)


_DEFAULT_MODBUS_PORT = 502
_DEFAULT_MODBUS_UNIT_ID = 1
_MAX_TCP_PORT = 65535
_MAX_MODBUS_UNIT_ID = 247
_MAX_HOSTNAME_LENGTH = 253
_IPV4_LIKE = re.compile(r"[0-9]+(?:\.[0-9]+){3}")
_HOST_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_IPV6_SCOPE = re.compile(r"[a-zA-Z0-9_.-]+")
_EMAIL_LOCAL_PART = re.compile(r"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*")
_GMAIL_DOMAIN = "gmail.com"


def _is_host(host: str) -> bool:
    if ":" in host:
        try:
            address = IPv6Address(host)
        except ValueError:
            return False
        return (
            address.scope_id is None
            or _IPV6_SCOPE.fullmatch(address.scope_id) is not None
        )
    name = host.removesuffix(".")
    if _IPV4_LIKE.fullmatch(name):
        try:
            IPv4Address(host)
        except ValueError:
            return False
        return True
    return len(name) <= _MAX_HOSTNAME_LENGTH and all(
        _HOST_LABEL.fullmatch(label) for label in name.split(".")
    )


@dataclass(frozen=True, slots=True)
class DeyeConfig:
    """
    Hold a local read-only Modbus endpoint without authentication credentials.
    """

    host: str = field(repr=False)
    port: int = _DEFAULT_MODBUS_PORT
    unit_id: int = _DEFAULT_MODBUS_UNIT_ID

    def __post_init__(self) -> None:
        """
        Validate the local endpoint without connecting to it.

        :raises ConfigError: If host, port or unit ID is invalid.
        """
        if not _is_host(self.host):
            raise ConfigError(
                "DEYE_HOST: use a hostname or bare IP address and set the port separately."
            )
        if type(self.port) is not int or not 1 <= self.port <= _MAX_TCP_PORT:
            raise ConfigError("DEYE_PORT: a valid TCP port is required.")
        if (
            type(self.unit_id) is not int
            or not 1 <= self.unit_id <= _MAX_MODBUS_UNIT_ID
        ):
            raise ConfigError("DEYE_UNIT_ID: a unit ID between 1 and 247 is required.")


@dataclass(frozen=True, slots=True)
class HikvisionRecorder:
    """
    Hold recorder connection settings safe to persist without its password.
    """

    address: str = field(repr=False)
    username: str = field(repr=False)

    def __post_init__(self) -> None:
        """
        Validate the recorder origin and username without making a connection.

        :raises ConfigError: If the origin or username is invalid.
        """
        address = self.address
        if address and "://" not in address:
            host = f"[{address}]" if ":" in address and _is_host(address) else address
            address = f"http://{host}"
        try:
            origin = urlsplit(address)
            valid = (
                origin.scheme in ("http", "https")
                and origin.hostname is not None
                and _is_host(origin.hostname)
                and origin.username is None
                and origin.path in ("", "/")
                and not origin.query
                and not origin.fragment
                and origin.port != 0
                and not any(
                    character.isspace() or ord(character) < 32 or character in "\\?#"
                    for character in address
                )
            )
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError(
                "HIKVISION_ADDRESS: use an IP, hostname or HTTP(S) origin without credentials."
            )
        if (
            not self.username.strip()
            or ":" in self.username
            or not self.username.isprintable()
        ):
            raise ConfigError(
                "HIKVISION_USERNAME: a valid recorder username is required."
            )
        object.__setattr__(
            self, "address", f"{origin.scheme}://{origin.netloc.lower()}"
        )


@dataclass(frozen=True, slots=True)
class CloudflareTurnConfig:
    """
    Hold credentials for Cloudflare TURN without exposing either value in repr.
    """

    key_id: str = field(repr=False)
    api_token: str = field(repr=False)

    def __post_init__(self) -> None:
        """
        Validate the credential pair for use in the API path and header.

        :raises ConfigError: If either value is empty or uses unsafe characters.
        """
        if not _TURN_CREDENTIAL.fullmatch(self.key_id):
            raise ConfigError(
                "Cloudflare TURN key ID must use letters, digits, '-' or '_'."
            )
        if not _TURN_CREDENTIAL.fullmatch(self.api_token):
            raise ConfigError(
                "Cloudflare TURN API token must use letters, digits, '-' or '_'."
            )


@dataclass(frozen=True, slots=True)
class HikvisionConfig:
    """
    Hold the recorder and runtime credentials for the Hikvision integration.
    """

    recorder: HikvisionRecorder = field(repr=False)
    password: str = field(repr=False)
    viewer_emails: tuple[str, ...] = field(default=(), repr=False)
    viewer_data_directory: Path | None = field(default=None, repr=False)
    turn: CloudflareTurnConfig | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """
        Validate the password and optional remote viewer list.

        :raises ConfigError: If the password or viewer list is invalid.
        """
        if not self.password or "\0" in self.password:
            raise ConfigError("HIKVISION_PASSWORD: a non-empty password is required.")
        if self.viewer_emails != parse_hikvision_viewers(",".join(self.viewer_emails)):
            raise ConfigError("Use the exact Gmail addresses for remote viewing.")


@dataclass(frozen=True, slots=True)
class SvitloBotConfig:
    """
    Hold the optional channel credential.
    """

    channel_key: str = field(repr=False)

    def __post_init__(self) -> None:
        """
        Validate the configuration without querying the service.

        :raises ConfigError: If the channel key is invalid.
        """
        validate_svitlobot_key(self.channel_key)


def validate_svitlobot_key(key: str) -> None:
    """
    Check basic channel key syntax without exposing or testing the key.

    :param key: The value entered in the hidden prompt or read from storage.
    :raises ConfigError: If the key is empty or contains non-printable characters.
    """
    if not key.strip() or not key.isprintable():
        raise ConfigError(
            "Enter a non-empty SvitloBot channel key without control characters."
        )


@dataclass(frozen=True, slots=True)
class Config:
    telegram_bot_token: str = field(repr=False)
    allowed_telegram_user_ids: tuple[int, ...] = field(repr=False)
    yasno_street: str = field(default="", repr=False)
    yasno_house: str = field(default="", repr=False)
    notification_history_path: Path | None = field(default=None, repr=False)
    deye: DeyeConfig | None = field(default=None, repr=False)
    time_zone: ZoneInfo = field(default_factory=_default_time_zone, repr=False)
    hikvision: HikvisionConfig | None = field(default=None, repr=False)
    svitlobot: SvitloBotConfig | None = field(default=None, repr=False)

    @property
    def yasno(self) -> YasnoConfig | None:
        """
        Return configured schedule settings, or None when disabled.

        :return: Independent schedule configuration.
        """
        if self.notification_history_path is None:
            return None
        return YasnoConfig(
            self.yasno_street, self.yasno_house, self.notification_history_path
        )


def parse_telegram_user_ids(raw_ids: str) -> tuple[int, ...]:
    """
    Parse the recipient IDs shared by the launcher and bot configuration.

    :param raw_ids: Comma-separated Telegram user IDs.
    :return: Distinct positive IDs in the supplied order.
    :raises ConfigError: If any ID is missing, invalid, or duplicated.
    """
    if not raw_ids.strip():
        raise ConfigError("ALLOWED_TELEGRAM_USER_IDS: at least one ID is required.")
    values = raw_ids.split(",")
    ids: list[int] = []
    for value in values:
        value = value.strip()
        if not re.fullmatch(r"[0-9]+", value):
            raise ConfigError(
                "ALLOWED_TELEGRAM_USER_IDS: IDs must be positive integers."
            )
        try:
            number = int(value)
        except ValueError:
            raise ConfigError("ALLOWED_TELEGRAM_USER_IDS: invalid integer.") from None
        if number <= 0:
            raise ConfigError("ALLOWED_TELEGRAM_USER_IDS: IDs must be positive.")
        ids.append(number)
    if len(set(ids)) != len(ids):
        raise ConfigError("ALLOWED_TELEGRAM_USER_IDS: IDs must be different.")
    return tuple(ids)


def parse_hikvision_viewers(raw_emails: str) -> tuple[str, ...]:
    """
    Parse exact Gmail addresses, or an empty list to disable remote viewing.

    :param raw_emails: Comma-separated account email addresses.
    :return: Distinct email addresses in the supplied order.
    :raises ConfigError: If an address is invalid or repeated.
    """
    if not raw_emails.strip():
        return ()
    emails = tuple(email.strip() for email in raw_emails.split(","))
    for email in emails:
        local, _, domain = email.partition("@")
        if (
            not _EMAIL_LOCAL_PART.fullmatch(local)
            or len(local) > 64
            or domain != _GMAIL_DOMAIN
        ):
            raise ConfigError("Enter @gmail.com addresses separated by commas.")
    if len(set(emails)) != len(emails):
        raise ConfigError("Enter each Gmail address only once.")
    return emails


def parse_time_zone(value: str | None) -> ZoneInfo:
    """
    Resolve the configured IANA time zone or use the application default.

    :param value: Value of TIME_ZONE, or None when it is unset.
    :return: The application's time zone.
    :raises ConfigError: If the supplied value is invalid.
    """
    try:
        return _default_time_zone() if value is None else ZoneInfo(value.strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("TIME_ZONE: a valid IANA time zone is required.") from None


def load_config(environ: Mapping[str, str] | None = None) -> Config:
    """
    Load and validate application configuration.

    :param environ: Environment values; defaults to os.environ when omitted.
    :return: Validated configuration with one or more distinct user IDs.
    :raises ConfigError: If required values are missing or invalid.
    """
    env = os.environ if environ is None else environ
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    if not token.strip():
        raise ConfigError("TELEGRAM_BOT_TOKEN: a non-empty value is required.")
    ids = parse_telegram_user_ids(env.get("ALLOWED_TELEGRAM_USER_IDS", ""))
    time_zone = parse_time_zone(env.get("TIME_ZONE"))
    deye = _load_deye(env)
    hikvision = _load_hikvision(env)
    svitlobot = _load_svitlobot(env) if deye is not None else None
    street = env.get("YASNO_STREET", "").strip()
    house = env.get("YASNO_HOUSE", "").strip()
    if not any(
        env.get(key, "").strip()
        for key in ("YASNO_STREET", "YASNO_HOUSE", "NOTIFICATION_HISTORY_PATH")
    ):
        return Config(
            token,
            ids,
            deye=deye,
            time_zone=time_zone,
            hikvision=hikvision,
            svitlobot=svitlobot,
        )
    if not street or not house:
        raise ConfigError("YASNO_STREET and YASNO_HOUSE are required.")
    history = Path(env.get("NOTIFICATION_HISTORY_PATH", ""))
    if not history.is_absolute() or not history.name:
        raise ConfigError(
            "NOTIFICATION_HISTORY_PATH: an absolute file path is required."
        )
    return Config(
        token,
        ids,
        street,
        house,
        history,
        deye=deye,
        time_zone=time_zone,
        hikvision=hikvision,
        svitlobot=svitlobot,
    )


def _load_svitlobot(env: Mapping[str, str]) -> SvitloBotConfig | None:
    key = env.get(SVITLOBOT_KEY_ENV)
    if key is None:
        return None
    try:
        return SvitloBotConfig(key)
    except ConfigError:
        logging.getLogger("home_notify_bot").warning(
            "SvitloBot: Disabled. Its channel key is invalid."
        )
        return None


def _load_deye(env: Mapping[str, str]) -> DeyeConfig | None:
    if not any(key in env for key in ("DEYE_HOST", "DEYE_PORT", "DEYE_UNIT_ID")):
        return None
    try:
        port = int(env.get("DEYE_PORT", str(_DEFAULT_MODBUS_PORT)))
        unit_id = int(env.get("DEYE_UNIT_ID", str(_DEFAULT_MODBUS_UNIT_ID)))
    except ValueError:
        raise ConfigError("DEYE_PORT and DEYE_UNIT_ID must be integers.") from None
    return DeyeConfig(env.get("DEYE_HOST", "").strip(), port, unit_id)


def _load_hikvision(env: Mapping[str, str]) -> HikvisionConfig | None:
    address = env.get("HIKVISION_ADDRESS", "").strip()
    username = env.get("HIKVISION_USERNAME", "").strip()
    password = env.get("HIKVISION_PASSWORD", "")
    if not (address or username or password):
        return None
    try:
        viewers = parse_hikvision_viewers(env.get("HIKVISION_VIEWER_EMAILS", ""))
    except ConfigError:
        logging.getLogger("home_notify_bot").warning(
            "Hikvision remote viewing is disabled because the viewer list is invalid."
        )
        viewers = ()
    raw_viewer_directory = env.get("HIKVISION_VIEWER_DATA_DIRECTORY", "")
    directory = Path(raw_viewer_directory) if raw_viewer_directory else None
    if directory is not None and (
        not directory.is_absolute() or "\0" in raw_viewer_directory
    ):
        logging.getLogger("home_notify_bot").warning(
            "Hikvision event recording data directory is invalid."
        )
        directory = None
    return HikvisionConfig(
        HikvisionRecorder(address, username),
        password,
        viewers,
        directory,
        turn=_load_hikvision_turn(env),
    )


def _load_hikvision_turn(env: Mapping[str, str]) -> CloudflareTurnConfig | None:
    key_id = env.get("HIKVISION_TURN_KEY_ID")
    api_token = env.get("HIKVISION_TURN_API_TOKEN")
    if key_id is None and api_token is None:
        return None
    try:
        return CloudflareTurnConfig(key_id or "", api_token or "")
    except ConfigError:
        logging.getLogger("home_notify_bot").warning(
            "Hikvision TURN is disabled because its credentials are incomplete or invalid."
        )
        return None
