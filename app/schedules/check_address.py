"""
Verify deployment address input without Telegram credentials or bot startup.
"""

import asyncio
import logging
import os

import httpx

from app.schedules.yasno import Address, SourceError, YasnoClient

_LOGGER = logging.getLogger("home_notify_bot.address_check")
_ADDRESS_ERROR = 2
_SOURCE_ERROR = 3
_RATE_LIMIT = 4


async def check_address(address: Address, client: httpx.AsyncClient) -> int:
    """
    Validate address lookup with bounded requests and safe diagnostics.

    :param address: Exact Kyiv street name and house number.
    :param client: Externally owned HTTP client.
    :return: Zero on success, two for unmatched/ambiguous input, three for source
        failure, or four for rate limiting.
    """
    try:
        await YasnoClient(client).resolve(address)
    except SourceError as error:
        if error.category == "address_missing":
            _LOGGER.error(
                "Address was not found. Enter the exact YASNO street name and house number in Ukrainian."
            )
            return _ADDRESS_ERROR
        if error.category == "address_ambiguous":
            _LOGGER.error(
                "Address is ambiguous. Enter the complete YASNO street name and house number in Ukrainian."
            )
            return _ADDRESS_ERROR
        if error.category == "rate_limit":
            _LOGGER.error("YASNO rate limit reached. Try deployment again later.")
            return _RATE_LIMIT
        _LOGGER.error(
            "Unable to verify address with YASNO (category=%s, http_status=%s).",
            error.category,
            error.status_code,
        )
        return _SOURCE_ERROR
    _LOGGER.info("YASNO address verified.")
    return 0


async def _run() -> int:
    address = Address(
        os.environ.get("YASNO_STREET", "").strip(),
        os.environ.get("YASNO_HOUSE", "").strip(),
    )
    if not address.street or not address.house:
        _LOGGER.error("YASNO_STREET and YASNO_HOUSE are required.")
        return _ADDRESS_ERROR
    async with httpx.AsyncClient() as client:
        return await check_address(address, client)


def main() -> int:
    """
    Check environment address values without exposing them in logs.

    :return: Address check exit code, or 130 when interrupted.
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    # Suppress HTTP URLs and query strings in dependency diagnostics.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:
        return 130
    except Exception:  # noqa: BLE001 - never expose raw transport errors or input
        _LOGGER.error("Unable to complete YASNO address verification.")
        return _SOURCE_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
