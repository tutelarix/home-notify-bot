"""
Construct and run the private Telegram application.
"""

import logging
import time
from collections.abc import Callable, Coroutine
from contextlib import ExitStack, suppress
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from telegram import MessageEntity, Update
from telegram.constants import MessageLimit
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    TypeHandler,
    Updater,
)

from app.bot.access import is_allowed
from app.bot.delivery import deliver_many
from app.bot.deye_monitor import InverterMonitor
from app.bot.handlers import (
    BATTERY_DETAILS_CALLBACK_PATTERN,
    POWER_STATS_CALLBACK_PATTERN,
    CommandHandlers,
)
from app.bot.hikvision_monitor import HikvisionMonitor
from app.bot.hikvision_recording import HikvisionRecordings
from app.bot.hikvision_viewer import HikvisionViewer
from app.bot.svitlobot_notices import SvitloBotNotices
from app.bot.yasno_handlers import ScheduleHandlers
from app.bot.yasno_monitor import Monitor
from app.core.config import Config, recording_links_conflict, yasno_source_zone
from app.hikvision.hikvision_archive import ffmpeg_process_slots
from app.hikvision.hikvision_turn import CloudflareTurn
from app.hikvision.hikvision_webrtc import HikvisionWebRTC
from app.i18n.messages import translate
from app.svitlobot.client import SvitloBotClient
from app.svitlobot.reporter import GridReporter
from app.utils.logging import LOGGER_NAME
from app.utils.runtime_temp import release_temp_directory

_ACCESS_ALERT_COOLDOWN_SECONDS = 300
_YASNO_RESPONSE_TIMEOUT_SECONDS = 10
_SVITLOBOT_APP_MAX_LENGTH = 32


class _SvitloBotUpdater(Updater):
    def __init__(self, updater: Updater, stop_reporter: Callable[[], None]) -> None:
        super().__init__(updater.bot, updater.update_queue)
        self._stop_reporter = stop_reporter

    def stop(self) -> Coroutine[Any, Any, None]:
        """
        Stop new GRID requests before the event loop resumes to drain polling.

        :return: The normal Telegram polling shutdown coroutine.
        """
        self._stop_reporter()
        return super().stop()


class _Application(Application[Any, Any, Any, Any, Any, Any]):
    def __init__(
        self, *, updater: Updater | None, svitlobot_enabled: bool, **kwargs: Any
    ) -> None:
        if svitlobot_enabled and updater is not None:
            updater = _SvitloBotUpdater(updater, self._request_reporter_stop)
        super().__init__(updater=updater, **kwargs)

    def _request_reporter_stop(self) -> None:
        reporter = self.bot_data.get("svitlobot_reporter")
        if isinstance(reporter, GridReporter):
            reporter.request_stop()

    async def start(self) -> None:
        """
        Start processing updates and report successful startup.

        :raises RuntimeError: If the application cannot be started.
        """
        await super().start()
        svitlo_notices = self.bot_data.get("svitlobot_notices")
        if isinstance(svitlo_notices, SvitloBotNotices):
            svitlo_notices.start()
        reporter = self.bot_data.get("svitlobot_reporter")
        if isinstance(reporter, GridReporter):
            reporter.start()
        monitor = self.bot_data.get("schedule_monitor")
        if isinstance(monitor, Monitor):
            monitor.start()
        inverter = self.bot_data.get("inverter_monitor")
        if isinstance(inverter, InverterMonitor):
            inverter.start()
        hikvision = self.bot_data.get("hikvision_monitor")
        if isinstance(hikvision, HikvisionMonitor):
            hikvision.start()
        viewer = self.bot_data.get("hikvision_viewer")
        if isinstance(viewer, HikvisionViewer):
            viewer.start()
        logging.getLogger(LOGGER_NAME).info(
            "Bot is ready. Waiting for commands. Stop with Ctrl+C."
        )

    async def stop(self) -> None:
        """
        Stop integration work before draining Telegram operations.

        :raises RuntimeError: If the application is not running.
        """
        reporter = self.bot_data.get("svitlobot_reporter")
        if isinstance(reporter, GridReporter):
            await reporter.stop()
        svitlo_notices = self.bot_data.get("svitlobot_notices")
        if isinstance(svitlo_notices, SvitloBotNotices):
            await svitlo_notices.stop()
        viewer = self.bot_data.get("hikvision_viewer")
        if isinstance(viewer, HikvisionViewer):
            await viewer.stop()
        hikvision = self.bot_data.get("hikvision_monitor")
        if isinstance(hikvision, HikvisionMonitor):
            await hikvision.stop()
        monitor = self.bot_data.get("schedule_monitor")
        if isinstance(monitor, Monitor):
            await monitor.stop()
        inverter = self.bot_data.get("inverter_monitor")
        if isinstance(inverter, InverterMonitor):
            await inverter.stop()
        await super().stop()


async def _error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    category = "telegram" if isinstance(context.error, TelegramError) else "unexpected"
    logging.getLogger(LOGGER_NAME).error("Telegram operation failed (%s).", category)
    raise ApplicationHandlerStop


def build_application(
    config: Config, *, hikvision_media: bool = True
) -> Application[Any, Any, Any, Any, Any, Any]:
    """
    Build an application with centralized authorization.

    :param config: Validated configuration.
    :param hikvision_media: Whether temporary storage is available for camera media.
    :return: Registered Telegram application.
    """
    application = (
        Application.builder()
        .application_class(
            _Application, {"svitlobot_enabled": config.svitlobot is not None}
        )
        .token(config.telegram_bot_token)
        .build()
    )
    time_zone = config.time_zone
    source_zone = time_zone
    if (yasno := config.yasno) is not None:
        source_zone = yasno_source_zone(time_zone)
        application.bot_data["schedule_monitor"] = Monitor(
            yasno,
            partial(
                application.bot.send_message,
                read_timeout=_YASNO_RESPONSE_TIMEOUT_SECONDS,
            ),
            recipient_ids=config.allowed_telegram_user_ids,
            max_text_length=MessageLimit.MAX_TEXT_LENGTH,
            source_zone=source_zone,
            time_zone=time_zone,
        )
    if config.deye is not None:
        reporter = _configure_svitlobot(application, config)
        application.bot_data["inverter_monitor"] = InverterMonitor(
            config.deye,
            send=application.bot.send_message,
            edit=application.bot.edit_message_text,
            recipient_ids=config.allowed_telegram_user_ids,
            time_zone=time_zone,
            on_grid=reporter.observe if reporter is not None else None,
        )
    if config.hikvision is not None:
        ffmpeg_slots = ffmpeg_process_slots()
        viewer = None
        webrtc = None
        if hikvision_media and config.hikvision.viewer_emails:
            turn = config.hikvision.turn
            if turn is not None:
                recorder = config.hikvision.recorder
                webrtc = HikvisionWebRTC(
                    recorder.address,
                    recorder.username,
                    config.hikvision.password,
                    CloudflareTurn(turn.key_id, turn.api_token),
                )
            directory = config.hikvision.viewer_data_directory
            recordings = None
            if directory is not None:
                history_path = config.notification_history_path
                if history_path is not None and recording_links_conflict(
                    directory, history_path
                ):
                    logging.getLogger(LOGGER_NAME).warning(
                        "Hikvision event recordings are unavailable with the configured YASNO history path."
                    )
                else:
                    recordings = HikvisionRecordings(
                        config.hikvision, directory, ffmpeg_slots=ffmpeg_slots
                    )
            viewer = HikvisionViewer(
                config.hikvision.viewer_emails,
                recordings=recordings,
                webrtc=webrtc,
            )
            application.bot_data["hikvision_viewer"] = viewer
        application.bot_data["hikvision_monitor"] = HikvisionMonitor(
            config.hikvision,
            application.bot,
            recipient_ids=config.allowed_telegram_user_ids,
            time_zone=time_zone,
            ffmpeg_slots=ffmpeg_slots,
            archive_enabled=hikvision_media,
            register_recording=viewer.register_recording
            if viewer is not None
            else None,
            register_live=viewer.register_live
            if viewer is not None and webrtc is not None
            else None,
            wait_for_live=viewer.wait_for_live
            if viewer is not None and webrtc is not None
            else None,
        )
    handlers = CommandHandlers(config, source_zone=source_zone)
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

    for command in ("start", "status", "inverter", "power_stats"):
        application.add_handler(CommandHandler(command, getattr(handlers, command)))
    application.add_handler(CommandHandler("cameras", handlers.cameras, block=False))
    application.add_handler(
        CommandHandler(
            "power_schedule",
            ScheduleHandlers(
                source_zone=source_zone, time_zone=time_zone
            ).power_schedule,
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            handlers.power_stats_callback, pattern=POWER_STATS_CALLBACK_PATTERN
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            handlers.battery_details, pattern=BATTERY_DETAILS_CALLBACK_PATTERN
        )
    )
    application.add_error_handler(_error)
    return application


def _configure_svitlobot(
    application: Application[Any, Any, Any, Any, Any, Any], config: Config
) -> GridReporter | None:
    if config.svitlobot is None:
        return None
    try:
        label = f"Home Notify Bot {version('home-notify-bot')}"
    except PackageNotFoundError:
        label = ""
    if not label or len(label) > _SVITLOBOT_APP_MAX_LENGTH:
        logging.getLogger(LOGGER_NAME).warning(
            "SvitloBot is disabled: application version is unavailable or unsupported."
        )
        return None
    client = SvitloBotClient(config.svitlobot.channel_key, label)
    notices = SvitloBotNotices(
        config.allowed_telegram_user_ids,
        application.bot.send_message,
        time_zone=config.time_zone,
        grid_available=lambda: reporter.confirmed_presence,
    )
    reporter = GridReporter(
        client.send,
        on_result=notices.observe_result,
        on_grid=notices.observe_grid,
    )
    application.bot_data["svitlobot_notices"] = notices
    application.bot_data["svitlobot_reporter"] = reporter
    return reporter


def run_bot(config: Config) -> None:
    """
    Run standard polling until shutdown.

    :param config: Validated configuration.
    :raises Exception: If construction or polling fails.
    """
    logger = logging.getLogger(LOGGER_NAME)
    with ExitStack() as working_files:
        try:
            working_files.enter_context(
                release_temp_directory(Path.cwd(), prepare=config.hikvision is not None)
            )
        except OSError:
            logger.warning(
                "Cannot use the release temporary directory. Check tmp/ and its permissions."
            )
            if config.hikvision is not None:
                logger.warning(
                    "Hikvision media are unavailable. Camera text alerts remain active."
                )
                with suppress(OSError):
                    working_files.enter_context(
                        release_temp_directory(Path.cwd(), prepare=False)
                    )
            application = build_application(config, hikvision_media=False)
        else:
            application = build_application(config)
        logger.info("Connecting to Telegram...")
        application.run_polling(
            drop_pending_updates=True,
            allowed_updates=["message", "callback_query"],
            bootstrap_retries=0,
        )
