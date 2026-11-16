"""
Read and validate application configuration.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    """
    Configuration error safe to display to the user.
    """


@dataclass(frozen=True, slots=True)
class Config:
    telegram_bot_token: str = field(repr=False)
    allowed_telegram_user_ids: tuple[int, ...]
    yasno_street: str = field(default="", repr=False)
    yasno_house: str = field(default="", repr=False)
    notification_history_path: Path | None = field(default=None, repr=False)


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
    raw_ids = env.get("ALLOWED_TELEGRAM_USER_IDS", "")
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
    street = env.get("YASNO_STREET", "").strip()
    house = env.get("YASNO_HOUSE", "").strip()
    if not street or not house:
        raise ConfigError("YASNO_STREET and YASNO_HOUSE are required.")
    history = Path(env.get("NOTIFICATION_HISTORY_PATH", ""))
    if not history.is_absolute() or not history.name:
        raise ConfigError(
            "NOTIFICATION_HISTORY_PATH: an absolute file path is required."
        )
    return Config(token, tuple(ids), street, house, history)
