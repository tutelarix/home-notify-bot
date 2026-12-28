"""
Observe real Deye GRID decisions without a channel key or SvitloBot requests.
"""

import asyncio
import logging
import os
from collections.abc import Callable
from zoneinfo import ZoneInfo

from app.bot.deye_monitor import InverterMonitor
from app.core.config import ConfigError, DeyeConfig, parse_time_zone
from app.svitlobot.client import PingResult
from app.svitlobot.reporter import GridReporter
from app.utils.logging import LOGGER_NAME, suppress_transport_logs

_LOGGER = logging.getLogger(LOGGER_NAME)


async def _observe(config: DeyeConfig, time_zone: ZoneInfo) -> None:
    async def preview(present: bool, can_send: Callable[[], bool]) -> PingResult:
        if not can_send():
            return PingResult("obsolete")
        _LOGGER.info("Would send %s.", "channelPing" if present else "channelPingOff")
        return PingResult("success", 200)

    reporter = GridReporter(preview)
    inverter = InverterMonitor(
        config,
        time_zone=time_zone,
        on_grid=reporter.observe,
    )
    reporter.start()
    inverter.start()
    _LOGGER.info(
        "Observing Deye with a simulated SvitloBot transport. Stop with Ctrl+C."
    )
    try:
        await asyncio.Future[None]()
    finally:
        await reporter.stop()
        await inverter.stop()


def main() -> int:
    """
    Run the manual instrumentation on a configured Deye endpoint.

    :return: Zero on shutdown, or one if the local configuration is invalid.
    """
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s"
    )
    suppress_transport_logs()
    try:
        config = DeyeConfig(
            os.environ.get("DEYE_HOST", "").strip(),
            port=int(os.environ.get("DEYE_PORT", "502")),
            unit_id=int(os.environ.get("DEYE_UNIT_ID", "1")),
        )
    except ConfigError, ValueError:
        _LOGGER.error(
            "Set a valid DEYE_HOST and, if required, DEYE_PORT and DEYE_UNIT_ID."
        )
        return 1
    try:
        time_zone = parse_time_zone(os.environ.get("TIME_ZONE"))
    except ConfigError as error:
        _LOGGER.error("%s", error)
        return 1
    try:
        asyncio.run(_observe(config, time_zone))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
