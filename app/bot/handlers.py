"""
Handle general private bot commands.
"""

from datetime import UTC, datetime
from functools import partial
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from app.bot.delivery import DeliveryStatus, deliver, deliver_many
from app.bot.deye_formatting import (
    format_battery_details,
    format_inverter,
    format_inverter_overview,
    format_power_stats,
)
from app.bot.deye_monitor import InverterMonitor
from app.bot.hikvision_viewer import HikvisionViewer
from app.bot.yasno_monitor import Monitor
from app.bot.yasno_status import format_schedule_overview
from app.core.config import Config
from app.hikvision.hikvision_client import HikvisionError
from app.i18n.messages import translate

_STATS_TODAY = "power_stats:today"
_STATS_YESTERDAY = "power_stats:yesterday"
POWER_STATS_CALLBACK_PATTERN = r"\Apower_stats:(today|yesterday)\Z"
_BATTERY_DETAILS_CALLBACK = "inverter:batteries"
BATTERY_DETAILS_CALLBACK_PATTERN = rf"\A{_BATTERY_DETAILS_CALLBACK}\Z"


def _stats_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    translate("inverter.stats.today"), callback_data=_STATS_TODAY
                ),
                InlineKeyboardButton(
                    translate("inverter.stats.yesterday"),
                    callback_data=_STATS_YESTERDAY,
                ),
            ]
        ]
    )


class CommandHandlers:
    """
    Keep command recipient configuration per application.
    """

    def __init__(self, config: Config, *, source_zone: ZoneInfo) -> None:
        """
        Initialize command handlers.

        :param config: Validated application configuration.
        :param source_zone: Calendar zone of YASNO source data.
        """
        self._recipient_ids = config.allowed_telegram_user_ids
        self._time_zone = config.time_zone
        self._source_zone = source_zone
        self._schedule_enabled = config.yasno is not None
        self._inverter_enabled = config.deye is not None
        hikvision = config.hikvision
        self._hikvision_enabled = hikvision is not None
        self._live_viewing_configured = bool(
            hikvision and hikvision.viewer_emails and hikvision.turn is not None
        )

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
            if self._inverter_enabled:
                text += "\n" + translate("commands.start.inverter")
                text += "\n" + translate("commands.start.power_stats")
            if self._live_viewing_configured:
                text += "\n" + translate("commands.start.cameras")
            await deliver(partial(update.message.reply_text, text))

    async def cameras(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Send protected direct links to the caller's currently online cameras.

        :param update: Authorized private message.
        :param context: Telegram callback context.
        """
        if update.message is None:
            return
        viewer = context.application.bot_data.get("hikvision_viewer")
        markup = None
        text_key = "hikvision.viewer.live_unavailable"
        if not self._hikvision_enabled:
            text_key = "hikvision.cameras.not_configured"
        elif isinstance(viewer, HikvisionViewer):
            try:
                result = await viewer.camera_links()
            except HikvisionError:
                text_key = "hikvision.cameras.list_unavailable"
            else:
                if result is not None and result.links:
                    text_key = "hikvision.cameras.title"
                    label = translate("hikvision.cameras.button")
                    markup = InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    label.format(camera=link.name), url=link.url
                                )
                            ]
                            for link in result.links
                        ]
                    )
                elif result is not None:
                    text_key = (
                        "hikvision.cameras.empty"
                        if result.all_offline
                        else "hikvision.cameras.list_unavailable"
                    )
        await deliver(
            partial(
                update.message.reply_text,
                translate(text_key),
                parse_mode="HTML",
                reply_markup=markup,
                protect_content=True,
            )
        )

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Summarize the configured sources using their cached observations.

        :param update: Authorized update.
        :param context: Telegram callback context.
        """
        if update.message:
            data = context.application.bot_data
            inverter = data.get("inverter_monitor")
            schedule = data.get("schedule_monitor")
            sections = []
            if isinstance(inverter, InverterMonitor):
                sections.append(
                    format_inverter_overview(inverter.status, time_zone=self._time_zone)
                )
            if isinstance(schedule, Monitor):
                sections.append(
                    format_schedule_overview(
                        schedule.status,
                        now=datetime.now(UTC),
                        source_zone=self._source_zone,
                        time_zone=self._time_zone,
                    )
                )
            text = "\n\n".join(sections) or translate("status.not_configured")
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

    async def inverter(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """
        Reply with cached inverter measurements without performing hardware reads.

        :param update: Authorized private message.
        :param context: Telegram callback context.
        """
        if update.message:
            monitor = context.application.bot_data.get("inverter_monitor")
            markup = None
            if isinstance(monitor, InverterMonitor):
                text = format_inverter(monitor.status, time_zone=self._time_zone)
                markup = InlineKeyboardMarkup.from_button(
                    InlineKeyboardButton(
                        translate("inverter.batteries.button"),
                        callback_data=_BATTERY_DETAILS_CALLBACK,
                    )
                )
            else:
                text = translate("inverter.not_configured")
            await deliver(
                partial(
                    update.message.reply_text,
                    text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            )

    async def battery_details(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """
        Acknowledge the battery button and send one separate cached reply.

        :param update: Authorized private callback.
        :param context: Telegram callback context.
        """
        query = update.callback_query
        if query is None or query.data != _BATTERY_DETAILS_CALLBACK:
            return
        message = query.message
        if (
            not isinstance(message, Message)
            or message.from_user is None
            or message.from_user.id != context.bot.id
        ):
            return
        await deliver(query.answer)
        monitor = context.application.bot_data.get("inverter_monitor")
        text = (
            format_battery_details(monitor.status, time_zone=self._time_zone)
            if isinstance(monitor, InverterMonitor)
            else translate("inverter.not_configured")
        )
        await deliver(partial(message.reply_text, text, parse_mode="HTML"))

    async def power_stats(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """
        Reply with today's cached Deye statistics and a day selector.

        :param update: Authorized private message.
        :param context: Telegram callback context.
        """
        if update.message is None:
            return
        monitor = context.application.bot_data.get("inverter_monitor")
        if not isinstance(monitor, InverterMonitor):
            await deliver(
                partial(update.message.reply_text, translate("inverter.not_configured"))
            )
            return
        await deliver(
            partial(
                update.message.reply_text,
                format_power_stats(monitor.statistics(), time_zone=self._time_zone),
                parse_mode="HTML",
                reply_markup=_stats_keyboard(),
            )
        )

    async def power_stats_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """
        Acknowledge the day selection and replace its statistics only in the owner chat.

        :param update: Authorized private callback.
        :param context: Telegram callback context.
        """
        query = update.callback_query
        if query is None or query.data not in (_STATS_TODAY, _STATS_YESTERDAY):
            return
        message = query.message
        if (
            not isinstance(message, Message)
            or message.from_user is None
            or message.from_user.id != context.bot.id
        ):
            return
        await deliver(query.answer)
        monitor = context.application.bot_data.get("inverter_monitor")
        if not isinstance(monitor, InverterMonitor):
            text = translate("inverter.not_configured")
            markup = None
        else:
            text = format_power_stats(
                monitor.statistics(yesterday=query.data == _STATS_YESTERDAY),
                time_zone=self._time_zone,
            )
            markup = _stats_keyboard()
        if message.text_html != text or message.reply_markup != markup:
            await deliver(
                partial(
                    query.edit_message_text,
                    text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            )
