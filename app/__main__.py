"""
Run the private Telegram bot.
"""

import logging
import os

from app.bot.application import run_bot
from app.core.config import SVITLOBOT_KEY_ENV, ConfigError, load_config
from app.utils.diagnostics import log_runtime_error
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
    finally:
        os.environ.pop(SVITLOBOT_KEY_ENV, None)
    try:
        run_bot(config)
    except Exception as error:  # noqa: BLE001 - prevent unsafe library exception output
        log_runtime_error(logger, error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
