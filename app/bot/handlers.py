"""
Handle the three supported bot commands.
"""

from functools import partial

from telegram import Update
from telegram.ext import ContextTypes

from app.bot.delivery import DeliveryStatus, deliver, deliver_many
from app.core.config import Config
from app.i18n.messages import translate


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
            await deliver(
                partial(update.message.reply_text, translate("commands.start"))
            )

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Report that no monitoring source is configured.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        if update.message:
            await deliver(
                partial(update.message.reply_text, translate("status.not_configured"))
            )

    async def test(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Deliver a test notification per configured recipient and report counts.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        results = await deliver_many(
            self._recipient_ids,
            partial(
                context.bot.send_message, text=translate("commands.test.notification")
            ),
        )
        confirmed = sum(
            result.status is DeliveryStatus.CONFIRMED for result in results.values()
        )
        if update.message:
            await deliver(
                partial(
                    update.message.reply_text,
                    translate("commands.test.summary").format(
                        confirmed=confirmed,
                        unconfirmed=len(self._recipient_ids) - confirmed,
                    ),
                )
            )
