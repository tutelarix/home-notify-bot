"""
Resolve bot message keys from packaged translation catalogs.
"""

import json
import re
from importlib.resources import files
from importlib.resources.abc import Traversable
from typing import cast

_DEFAULT_LOCALE = "uk"


def _catalog_directory() -> Traversable:
    return files("app.i18n").joinpath("locales")


def _load_catalog(locale: str) -> dict[str, str]:
    resource = _catalog_directory().joinpath(f"{locale}.json")
    data = json.loads(resource.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in data.items()
    ):
        raise ValueError(f"Invalid message catalog: {locale}.")
    return cast(dict[str, str], data)


def translate(key: str, *, locale: str = _DEFAULT_LOCALE) -> str:
    """
    Look up a bot message, falling back to Ukrainian when needed.

    :param key: Message key to look up in the catalogs.
    :param locale: Requested language; defaults to Ukrainian.
    :return: The requested translation or its Ukrainian fallback.
    :raises KeyError: If the key is absent from the default catalog.
    :raises ValueError: If a loaded catalog contains invalid JSON or message data.
    :raises OSError: If a required catalog cannot be read.
    """
    if not re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", locale):
        locale = _DEFAULT_LOCALE
    if locale != _DEFAULT_LOCALE:
        try:
            catalog = _load_catalog(locale)
        except FileNotFoundError:
            catalog = {}
        if key in catalog:
            return catalog[key]
    return _load_catalog(_DEFAULT_LOCALE)[key]
