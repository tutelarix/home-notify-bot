"""
Validate configuration without starting a Telegram client.
"""

import logging

from app.core.config import ConfigError, load_config
from app.utils.logging import LOGGER_NAME, configure_logging


def main() -> int:
    """
    Initialize logging and validate application configuration.

    :return: Zero on success, or one on a logging or configuration error.
    """
    try:
        logger = configure_logging()
    except OSError:
        logging.getLogger(LOGGER_NAME).error("Unable to initialize file logging.")
        return 1
    try:
        load_config()
    except ConfigError as error:
        logger.error("Configuration error: %s", error)
        return 1
    logger.info("Configuration verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
