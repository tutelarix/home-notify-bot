"""
Run the private Telegram bot.
"""

import logging

from app.bot.application import run_bot
from app.core.config import ConfigError, load_config
from app.utils.logging import LOGGER_NAME, configure_logging


def main() -> int:
    """
    Initialize logging, validate configuration, and run polling.

    :return: Zero on success, or one on a logging or configuration error.
    """
    try:
        logger = configure_logging()
    except OSError:
        logging.getLogger(LOGGER_NAME).error("Unable to initialize file logging.")
        return 1
    try:
        config = load_config()
    except ConfigError as error:
        logger.error("Configuration error: %s", error)
        return 1
    try:
        run_bot(config)
    except Exception:  # noqa: BLE001 - prevent unsafe library exception output
        logger.error("Telegram startup or runtime failed.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
