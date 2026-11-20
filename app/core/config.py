"""
Read and validate application configuration.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_YASNO_SOURCE_TIME_ZONE = "Europe/Kyiv"
_DEFAULT_TIME_ZONE = _YASNO_SOURCE_TIME_ZONE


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


def _is_deye_host(host: str) -> bool:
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
        if not _is_deye_host(self.host):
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
class Config:
    telegram_bot_token: str = field(repr=False)
    allowed_telegram_user_ids: tuple[int, ...]
    yasno_street: str = field(default="", repr=False)
    yasno_house: str = field(default="", repr=False)
    notification_history_path: Path | None = field(default=None, repr=False)
    deye: DeyeConfig | None = field(default=None, repr=False)
    time_zone: ZoneInfo = field(default_factory=_default_time_zone, repr=False)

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
    try:
        time_zone = ZoneInfo(env.get("TIME_ZONE", _DEFAULT_TIME_ZONE).strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("TIME_ZONE: a valid IANA time zone is required.") from None
    deye = _load_deye(env)
    street = env.get("YASNO_STREET", "").strip()
    house = env.get("YASNO_HOUSE", "").strip()
    if not any(
        env.get(key, "").strip()
        for key in ("YASNO_STREET", "YASNO_HOUSE", "NOTIFICATION_HISTORY_PATH")
    ):
        return Config(token, ids, deye=deye, time_zone=time_zone)
    if not street or not house:
        raise ConfigError("YASNO_STREET and YASNO_HOUSE are required.")
    history = Path(env.get("NOTIFICATION_HISTORY_PATH", ""))
    if not history.is_absolute() or not history.name:
        raise ConfigError(
            "NOTIFICATION_HISTORY_PATH: an absolute file path is required."
        )
    return Config(token, ids, street, house, history, deye=deye, time_zone=time_zone)


def _load_deye(env: Mapping[str, str]) -> DeyeConfig | None:
    if not any(key in env for key in ("DEYE_HOST", "DEYE_PORT", "DEYE_UNIT_ID")):
        return None
    try:
        port = int(env.get("DEYE_PORT", str(_DEFAULT_MODBUS_PORT)))
        unit_id = int(env.get("DEYE_UNIT_ID", str(_DEFAULT_MODBUS_UNIT_ID)))
    except ValueError:
        raise ConfigError("DEYE_PORT and DEYE_UNIT_ID must be integers.") from None
    return DeyeConfig(env.get("DEYE_HOST", "").strip(), port, unit_id)
