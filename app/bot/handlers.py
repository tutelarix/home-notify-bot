"""
Handle the three supported bot commands.
"""

import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.core.config import Config
from app.i18n.messages import translate
from app.utils.logging import LOGGER_NAME


class CommandHandlers:
    """
    Keep command recipient configuration per application.
    """

    def __init__(self, config: Config) -> None:
        """
        Initialize command handlers.

        :param config: Validated application configuration.
        """
        self._recipient_ids = config.allowed_telegram_user_ids

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Describe available commands to the caller.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        if update.message:
            await update.message.reply_text(translate("commands.start"))

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Report current application capabilities.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        if update.message:
            await update.message.reply_text(translate("commands.status"))

    async def test(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Attempt one notification per configured recipient and report counts.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        confirmed = 0
        for recipient in self._recipient_ids:
            try:
                await context.bot.send_message(
                    recipient, translate("commands.test.notification")
                )
                confirmed += 1
            except TelegramError:
                logging.getLogger(LOGGER_NAME).warning("Test notification unconfirmed.")
        if update.message:
            await update.message.reply_text(
                translate("commands.test.summary").format(
                    confirmed=confirmed,
                    unconfirmed=len(self._recipient_ids) - confirmed,
                )
            )
