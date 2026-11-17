"""
Construct and run the private Telegram application.
"""

import logging
import time
from functools import partial
from typing import Any

from telegram import MessageEntity, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    ContextTypes,
    TypeHandler,
)

from app.bot.access import is_allowed
from app.bot.delivery import deliver_many
from app.bot.handlers import CommandHandlers
from app.core.config import Config
from app.i18n.messages import translate
from app.schedules.handlers import ScheduleHandlers
from app.schedules.monitor import Monitor
from app.utils.logging import LOGGER_NAME

_ACCESS_ALERT_COOLDOWN_SECONDS = 300


class _Application(Application[Any, Any, Any, Any, Any, Any]):
    async def start(self) -> None:
        """
        Start processing updates and report successful startup.

        :raises RuntimeError: If the application cannot be started.
        """
        await super().start()
        monitor = self.bot_data.get("schedule_monitor")
        if isinstance(monitor, Monitor):
            monitor.start()
        logging.getLogger(LOGGER_NAME).info(
            "Bot is ready. Waiting for commands. Stop with Ctrl+C."
        )

    async def stop(self) -> None:
        """
        Stop schedule work before draining Telegram operations.

        :raises RuntimeError: If the application is not running.
        """
        monitor = self.bot_data.get("schedule_monitor")
        if isinstance(monitor, Monitor):
            await monitor.stop()
        await super().stop()


async def _error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    category = "telegram" if isinstance(context.error, TelegramError) else "unexpected"
    logging.getLogger(LOGGER_NAME).error("Telegram operation failed (%s).", category)
    raise ApplicationHandlerStop


def build_application(config: Config) -> Application[Any, Any, Any, Any, Any, Any]:
    """
    Build an application with centralized authorization.

    :param config: Validated configuration.
    :return: Registered Telegram application.
    """
    application = (
        Application.builder()
        .application_class(_Application)
        .token(config.telegram_bot_token)
        .build()
    )
    if (yasno := config.yasno) is not None:
        application.bot_data["schedule_monitor"] = Monitor(
            yasno,
            application.bot.send_message,
            recipient_ids=config.allowed_telegram_user_ids,
        )
    handlers = CommandHandlers(config)
    next_alert = 0.0

    async def _guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        nonlocal next_alert
        if is_allowed(update, config.allowed_telegram_user_ids):
            return
        message = update.message
        if (
            message
            and not message.business_connection_id
            and message.from_user
            and message.chat.type == "private"
            and message.chat.id == message.from_user.id
            and message.from_user.id not in config.allowed_telegram_user_ids
            and any(
                entity.type == MessageEntity.BOT_COMMAND and entity.offset == 0
                for entity in message.entities
            )
            and time.monotonic() >= next_alert
        ):
            next_alert = time.monotonic() + _ACCESS_ALERT_COOLDOWN_SECONDS
            text = translate("access.rejected").format(user_id=message.from_user.id)
            if message.from_user.username:
                text += "\n" + translate("access.username").format(
                    username=message.from_user.username
                )
            await deliver_many(
                config.allowed_telegram_user_ids,
                partial(context.bot.send_message, text=text),
            )
        raise ApplicationHandlerStop

    application.add_handler(TypeHandler(Update, _guard, block=True), group=-1)

    async def _status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        selected = (
            ScheduleHandlers()
            if isinstance(context.application.bot_data.get("schedule_monitor"), Monitor)
            else handlers
        )
        await selected.status(update, context)

    for command in ("start", "status", "test"):
        application.add_handler(
            CommandHandler(
                command, _status if command == "status" else getattr(handlers, command)
            )
        )
    application.add_error_handler(_error)
    return application


def run_bot(config: Config) -> None:
    """
    Run standard polling until shutdown.

    :param config: Validated configuration.
    :raises Exception: If construction or polling fails.
    """
    logging.getLogger(LOGGER_NAME).info("Connecting to Telegram...")
    build_application(config).run_polling(
        drop_pending_updates=True, allowed_updates=["message"], bootstrap_retries=0
    )
