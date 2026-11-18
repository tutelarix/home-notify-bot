"""
Handle schedule commands independently of general bot commands.
"""

from datetime import UTC, datetime
from functools import partial
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.constants import MessageLimit
from telegram.ext import ContextTypes

from app.bot.delivery import deliver
from app.bot.yasno_monitor import Monitor
from app.bot.yasno_status import format_status_messages
from app.i18n.messages import translate


class ScheduleHandlers:
    """
    Render the existing schedule view from cached monitor evidence.
    """

    def __init__(self, *, source_zone: ZoneInfo, time_zone: ZoneInfo) -> None:
        """
        Configure the schedule calendar and its display zone.

        :param source_zone: Calendar zone of YASNO source data.
        :param time_zone: Zone used for visible timestamps.
        """
        self._source_zone = source_zone
        self._time_zone = time_zone

    async def power_schedule(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """
        Report the detailed cached YASNO schedule to the caller.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        if update.message:
            monitor = context.application.bot_data.get("schedule_monitor")
            messages = (
                format_status_messages(
                    monitor.status,
                    now=datetime.now(UTC),
                    max_text_length=MessageLimit.MAX_TEXT_LENGTH,
                    source_zone=self._source_zone,
                    time_zone=self._time_zone,
                )
                if isinstance(monitor, Monitor)
                else (translate("schedule.not_configured"),)
            )
            for text in messages:
                await deliver(
                    partial(update.message.reply_text, text, parse_mode="HTML")
                )
