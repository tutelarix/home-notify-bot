"""
Handle schedule commands independently of general bot commands.
"""

from datetime import UTC, datetime
from functools import partial

from telegram import Update
from telegram.ext import ContextTypes

from app.bot.delivery import deliver
from app.schedules.monitor import Monitor
from app.schedules.status import StatusSnapshot, format_status


class ScheduleHandlers:
    """
    Render the existing schedule view from cached monitor evidence.
    """

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Report one in-memory schedule view to the caller.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        if update.message:
            await deliver(
                partial(
                    update.message.reply_text,
                    format_status(
                        monitor.status
                        if isinstance(
                            monitor := context.application.bot_data.get(
                                "schedule_monitor"
                            ),
                            Monitor,
                        )
                        else StatusSnapshot(),
                        now=datetime.now(UTC),
                    ),
                    parse_mode="HTML",
                )
            )
