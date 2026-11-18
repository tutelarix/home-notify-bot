"""
Handle general private bot commands.
"""

from datetime import UTC, datetime
from functools import partial

from telegram import Update
from telegram.ext import ContextTypes

from app.bot.delivery import DeliveryStatus, deliver, deliver_many
from app.bot.yasno_monitor import Monitor
from app.bot.yasno_status import format_schedule_overview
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
        self._schedule_enabled = config.yasno is not None

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Describe available commands to the caller.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        if update.message:
            text = translate("commands.start")
            if self._schedule_enabled:
                text += "\n" + translate("commands.start.power_schedule")
            await deliver(partial(update.message.reply_text, text))

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Summarize the cached schedule for the configured address.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        if update.message:
            schedule = context.application.bot_data.get("schedule_monitor")
            text = (
                format_schedule_overview(schedule.status, now=datetime.now(UTC))
                if isinstance(schedule, Monitor)
                else translate("status.not_configured")
            )
            await deliver(partial(update.message.reply_text, text, parse_mode="HTML"))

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
