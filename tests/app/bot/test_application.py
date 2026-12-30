import asyncio
import json
import logging
import os
import tempfile
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from telegram import Update
from telegram.constants import MessageLimit
from telegram.error import TimedOut
from telegram.ext import Application
from telegram.request import HTTPXRequest
from test_handlers import make_update

from app.bot.application import build_application, run_bot
from app.bot.icons import OUTAGE_PERIOD_ICON, SUPPLY_PERIOD_ICON
from app.core.config import Config, HikvisionConfig, HikvisionRecorder, YasnoConfig
from app.hikvision.hikvision_client import HikvisionClient
from app.hikvision.hikvision_models import CameraEvent, EventKind
from app.i18n.messages import translate
from app.utils.logging import LOGGER_NAME

_REAL_SLEEP = asyncio.sleep


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "group",
        "supergroup",
        "mismatch",
        "edited",
        "missing",
        "text",
        "unknown",
        "business",
    ],
)
async def test_rejected_dispatch(bot_app: Any, kind: str) -> None:
    app, calls, _ = bot_app
    update = make_update(app, "/status")
    data = update.to_dict()
    if kind in ("group", "supergroup"):
        data["message"]["chat"]["type"] = kind
    elif kind == "mismatch":
        data["message"]["chat"]["id"] = 456
    elif kind == "edited":
        data["edited_message"] = data.pop("message")
    elif kind == "missing":
        data["message"].pop("from")
    elif kind == "business":
        data["business_message"] = data.pop("message")
    else:
        update = make_update(app, "hello" if kind == "text" else "/unknown")
        data = update.to_dict()
    await app.process_update(Update.de_json(data, app.bot))
    assert calls == []


@pytest.mark.asyncio
async def test_access_alert_global_cooldown(bot_app: Any, monkeypatch: Any) -> None:
    app, calls, outcomes = bot_app
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr("app.bot.application.time.monotonic", clock)
    alert = translate("access.rejected").format(user_id=789)
    outcomes[123, alert] = [TimedOut("failed alert")] * 3
    await app.process_update(make_update(app, "/unknown", 789))
    assert len(calls) == 4
    await app.process_update(make_update(app, "/status", 888))
    assert len(calls) == 4
    clock.return_value = 1300.0
    await app.process_update(make_update(app, "/status", 888))
    assert len(calls) == 6
    assert all(int(call["chat_id"]) in (123, 456) for call in calls)


def test_polling_options(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    application = Mock()
    monkeypatch.setattr(
        "app.bot.application.build_application", Mock(return_value=application)
    )
    run_bot(Config("123456:FAKE", (123,)))
    application.run_polling.assert_called_once_with(
        drop_pending_updates=True,
        allowed_updates=["message", "callback_query"],
        bootstrap_retries=0,
    )


def test_hikvision_polling_uses_release_temporary_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    release = tmp_path / "Renamed release"
    release.mkdir()
    monkeypatch.chdir(release)
    original = Path(tempfile.gettempdir())

    def poll(**kwargs: object) -> None:
        working = Path(tempfile.gettempdir())
        assert working.parent == release / "tmp"
        assert all(
            os.environ[variable] == str(working)
            for variable in ("TMPDIR", "TEMP", "TMP")
        )
        with tempfile.TemporaryDirectory() as folder:
            assert Path(folder).parent == working

    application = Mock()
    application.run_polling.side_effect = poll
    monkeypatch.setattr(
        "app.bot.application.build_application", Mock(return_value=application)
    )
    run_bot(
        Config(
            "123456:FAKE",
            (123,),
            hikvision=HikvisionConfig(
                HikvisionRecorder("recorder.example.invalid", "fictional-reader"),
                "fictional-password",
            ),
        )
    )

    assert Path(tempfile.gettempdir()) == original
    assert list((release / "tmp").iterdir()) == []


def test_polling_continues_when_release_temp_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    blocker = tmp_path / "tmp"
    blocker.write_text("keep", encoding="ascii")
    config = Config(
        "123456:FAKE",
        (123, 456),
        time_zone=ZoneInfo("UTC"),
        hikvision=HikvisionConfig(
            HikvisionRecorder("recorder.example.invalid", "fictional-reader"),
            "fictional-password",
            ("fixture@gmail.com",),
            viewer_data_directory=tmp_path,
        ),
    )
    locate_ffmpeg = Mock(return_value="fixture-ffmpeg")
    deliveries: list[dict[str, Any]] = []

    async def watch(self: HikvisionClient, **kwargs: Any) -> AsyncIterator[CameraEvent]:
        yield CameraEvent(
            3, datetime(2026, 1, 1, 12, 34, 56, tzinfo=UTC), EventKind.INTRUSION, "Hall"
        )
        await asyncio.Future[None]()

    async def names(self: HikvisionClient) -> dict[int, str]:
        return {3: "Hall"}

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        if url.endswith("/getMe"):
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            assert url.endswith("/sendMessage")
            params = dict(request_data.parameters)
            deliveries.append(params)
            result = {
                "message_id": len(deliveries),
                "date": 1,
                "chat": {"id": int(params["chat_id"]), "type": "private"},
                "text": params["text"],
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def poll(
        application: Application[Any, Any, Any, Any, Any, Any], **kwargs: Any
    ) -> None:
        async def run() -> None:
            assert "hikvision_viewer" not in application.bot_data
            async with application:
                await application.start()
                try:
                    async with asyncio.timeout(3):
                        while len(deliveries) < 2:
                            await _REAL_SLEEP(0.01)
                finally:
                    await application.stop()

        asyncio.run(run())

    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    monkeypatch.setattr("app.bot.hikvision_monitor.which", locate_ffmpeg)
    monkeypatch.setattr(Application, "run_polling", poll)
    run_bot(config)

    locate_ffmpeg.assert_not_called()
    assert {int(message["chat_id"]) for message in deliveries} == {123, 456}
    heading = translate("hikvision.heading").format(camera="Hall")
    event = translate("hikvision.intrusion").format(time="12:34:56")
    assert all(
        heading in message["text"]
        and event in message["text"]
        and not message.get("reply_markup")
        for message in deliveries
    )
    assert blocker.read_text(encoding="ascii") == "keep"
    assert "temporary directory" in caplog.text
    assert str(tmp_path) not in caplog.text


@pytest.mark.asyncio
async def test_alert_transport_failure_continues_remaining_recipients(
    bot_app: Any,
) -> None:
    app, calls, outcomes = bot_app
    alert = translate("access.rejected").format(user_id=789)
    outcomes[123, alert] = [ValueError("FICTIONAL_SECRET")] * 3
    await app.process_update(make_update(app, "/status", 789))
    assert Counter((int(call["chat_id"]), call["text"]) for call in calls) == {
        (123, alert): 3,
        (456, alert): 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [tuple(range(123, 133))], indirect=True)
async def test_access_alert_retries_independently_for_ten_recipients(
    bot_app: Any,
) -> None:
    app, calls, outcomes = bot_app
    alert = translate("access.rejected").format(user_id=789)
    outcomes[123, alert] = [TimedOut("fictional")] * 3
    outcomes[124, alert] = [TimedOut("fictional"), None]

    await app.process_update(make_update(app, "/status", 789))

    assert Counter((int(call["chat_id"]), call["text"]) for call in calls) == {
        (123, alert): 3,
        (124, alert): 2,
        **dict.fromkeys(((recipient, alert) for recipient in range(125, 133)), 1),
    }


@pytest.mark.asyncio
async def test_access_check_unexpected_failure_cannot_run_command(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, calls, _ = bot_app
    update = make_update(app, "/status")
    access_check = Mock(side_effect=ValueError("FICTIONAL_ACCESS_CHECK_FAILURE"))
    monkeypatch.setattr("app.bot.application.is_allowed", access_check)

    await app.process_update(update)

    access_check.assert_called_once_with(update, (123, 456))
    assert calls == []


@pytest.mark.asyncio
async def test_unexpected_alert_sender_failure_cannot_run_command(
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, calls, _ = bot_app
    sender = AsyncMock(side_effect=ValueError("FICTIONAL_SECRET"))
    monkeypatch.setattr(type(app.bot), "send_message", sender)
    await app.process_update(make_update(app, "/status", 789))
    assert calls == []
    assert sender.await_count == 2
    assert {item.args[0] for item in sender.await_args_list} == {123, 456}
    assert all("789" in item.kwargs["text"] for item in sender.await_args_list)


@pytest.mark.asyncio
async def test_unexpected_alert_component_failure_cannot_run_command(
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, calls, _ = bot_app
    monkeypatch.setattr(
        "app.bot.application.deliver_many",
        AsyncMock(side_effect=ValueError("fictional")),
    )
    await app.process_update(make_update(app, "/status", 789))
    assert calls == []


@pytest.mark.asyncio
async def test_cancelled_alert_cannot_run_command_and_consumes_cooldown(
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, calls, _ = bot_app
    started = asyncio.Event()
    active = 0
    attempts = 0
    loop = asyncio.get_running_loop()

    async def send(self: Any, recipient: int, *, text: str) -> None:
        nonlocal active, attempts
        attempts += 1
        active += 1
        started.set()
        try:
            await loop.create_future()
        finally:
            active -= 1

    monkeypatch.setattr(type(app.bot), "send_message", send)
    task = asyncio.create_task(app.process_update(make_update(app, "/status", 789)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert attempts == 2
    assert active == 0
    await app.process_update(make_update(app, "/status", 888))
    assert attempts == 2
    assert calls == []


@pytest.mark.asyncio
async def test_application_stop_drains_delivery_and_closes_transport(
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _, _ = bot_app
    started = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()
    sent: list[int] = []

    async def send(self: Any, chat_id: int, *, text: str, **kwargs: Any) -> None:
        sent.append(chat_id)
        started.set()
        await release.wait()

    monkeypatch.setattr(type(app.bot), "send_message", send)
    await app.start()
    stop = None
    try:
        await app.update_queue.put(make_update(app, "/status", 789))
        await started.wait()
        stop = asyncio.create_task(app.stop())
        turn = loop.create_future()
        loop.call_soon(turn.set_result, None)
        await turn
        assert not stop.done()
    finally:
        release.set()
        if stop is not None:
            await stop
        elif app.running:
            await app.stop()
    assert sorted(sent) == [123, 456]
    assert not app.running
    from telegram.request import HTTPXRequest

    shutdown = HTTPXRequest.shutdown
    closed: list[HTTPXRequest] = []

    async def close(request: HTTPXRequest) -> None:
        await shutdown(request)
        closed.append(request)

    monkeypatch.setattr(HTTPXRequest, "shutdown", close)
    await app.shutdown()
    assert len(closed) == 2
    assert app.bot.request in closed


@pytest.mark.asyncio
async def test_dispatch_logs_keep_retried_payloads_private(
    bot_app: Any,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.utils.logging import configure_logging

    app, _, outcomes = bot_app
    secret = "FICTIONAL_SECRET_PAYLOAD"
    logger = configure_logging(tmp_path)
    outcomes[123, translate("status.not_configured")] = [TimedOut(secret)] * 3
    try:
        await app.process_update(make_update(app, "/status " + secret))
        captured = capsys.readouterr()
        content = (tmp_path / "home-notify-bot.jsonl").read_text()
        assert secret not in captured.out + captured.err + content
        assert "FICTIONAL_TOKEN" not in captured.out + captured.err + content
        assert "attempts=3" in content
    finally:
        for handler in logger.handlers[:]:
            handler.close()
            logger.removeHandler(handler)


@pytest.mark.asyncio
async def test_ready_message_follows_successful_start(
    bot_app: Any, caplog: pytest.LogCaptureFixture
) -> None:
    app, _, _ = bot_app
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            assert "Bot is ready" not in caplog.text
            await app.start()
            try:
                assert app.running
                assert (
                    "Bot is ready. Waiting for commands. Stop with Ctrl+C."
                    in caplog.text
                )
            finally:
                await app.stop()
    finally:
        logger.removeHandler(caplog.handler)


@pytest.mark.asyncio
async def test_failed_start_does_not_report_ready(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = build_application(Config("123456:FICTIONAL_TOKEN", (123,)))
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            with pytest.raises(RuntimeError):
                await app.start()
            assert "Bot is ready" not in caplog.text
    finally:
        logger.removeHandler(caplog.handler)


@pytest.mark.asyncio
async def test_commands_remain_available_with_monitor_and_stop_closes_work(
    kyiv_zone: ZoneInfo, bot_app: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from app.bot.yasno_monitor import Monitor

    app, calls, _ = bot_app
    monkeypatch.setattr(asyncio, "sleep", _REAL_SLEEP)
    source_calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        source_calls.append(request.url.path)
        return httpx.Response(503)

    config = YasnoConfig("Fictional Street", "7", tmp_path / "history.sqlite")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        app.bot_data["schedule_monitor"] = Monitor(
            config,
            app.bot.send_message,
            recipient_ids=(123,),
            max_text_length=MessageLimit.MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        await app.start()
        await app.process_update(make_update(app, "/status"))
        await _REAL_SLEEP(0)
        await _REAL_SLEEP(0)
        await app.stop()
        assert not client.is_closed
    assert source_calls
    assert len(calls) == 1
    assert calls[0]["text"] == translate("status.fresh_waiting")


@pytest.mark.parametrize(
    ("enabled", "zone_name"),
    [(False, "Europe/Kyiv"), (True, "Europe/Kyiv"), (True, "UTC")],
)
def test_optional_yasno_monitor_receives_source_config(
    kyiv_zone: ZoneInfo,
    enabled: bool,
    zone_name: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import load_config

    environment = {
        "TELEGRAM_BOT_TOKEN": "123456:FICTIONAL_TOKEN",
        "ALLOWED_TELEGRAM_USER_IDS": "123,456",
        "TIME_ZONE": zone_name,
    }
    if enabled:
        environment.update(
            YASNO_STREET="Fictional Street",
            YASNO_HOUSE="7",
            NOTIFICATION_HISTORY_PATH=str(tmp_path / "history.sqlite"),
        )
    config = load_config(environment)
    factory = Mock()
    monkeypatch.setattr("app.bot.application.Monitor", factory)
    app = build_application(config)
    if enabled:
        factory.assert_called_once_with(
            config.yasno,
            ANY,
            recipient_ids=(123, 456),
            max_text_length=MessageLimit.MAX_TEXT_LENGTH,
            source_zone=kyiv_zone,
            time_zone=config.time_zone,
        )
        if zone_name == "Europe/Kyiv":
            assert factory.call_args.kwargs["source_zone"] is config.time_zone
        assert app.bot_data["schedule_monitor"] is factory.return_value
    else:
        factory.assert_not_called()
        assert "schedule_monitor" not in app.bot_data


@pytest.mark.asyncio
async def test_deye_failure_keeps_commands_available_and_shutdown_closes_reader(
    kyiv_zone: ZoneInfo,
    bot_app: Any,
) -> None:
    from datetime import UTC, datetime

    from app.bot.deye_monitor import InverterMonitor
    from app.bot.yasno_monitor import Monitor
    from app.bot.yasno_status import StatusSnapshot
    from app.core.config import DeyeConfig
    from app.inverter.deye_client import DeyeClient, DeyeReadError
    from app.inverter.deye_models import DeyeFailure

    app, calls, _ = bot_app
    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = DeyeReadError("fictional", reason=DeyeFailure.CONNECTION)
    polled = asyncio.Event()

    async def sleep(delay: float) -> None:
        polled.set()
        await asyncio.Event().wait()

    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        clock=lambda: datetime(2026, 11, 20, 18, 49, tzinfo=UTC),
        sleep=sleep,
        time_zone=kyiv_zone,
    )
    app.bot_data["inverter_monitor"] = monitor
    schedule = Mock(spec=Monitor)
    schedule.status = StatusSnapshot()
    app.bot_data["schedule_monitor"] = schedule
    await app.start()
    try:
        await asyncio.wait_for(polled.wait(), 1)
        await app.process_update(make_update(app, "/inverter"))
        await app.process_update(make_update(app, "/status"))
        assert translate("inverter.failure.connection") in calls[0]["text"]
        assert (
            translate("inverter.checked").format(time="20.11.2026 о 20:49")
            in calls[0]["text"]
        )
        assert "fictional" not in calls[0]["text"]
        assert translate("status.fresh_waiting") in calls[1]["text"]
        schedule.start.assert_called_once()
    finally:
        await app.stop()
    client.close.assert_awaited_once()
    schedule.stop.assert_awaited_once()


def test_optional_deye_monitor_receives_independent_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import DeyeConfig

    settings = DeyeConfig("inverter.example.invalid")
    factory = Mock()
    monkeypatch.setattr("app.bot.application.InverterMonitor", factory)
    config = Config(
        "123456:FICTIONAL_TOKEN", (123,), deye=settings, time_zone=ZoneInfo("UTC")
    )
    app = build_application(config)
    factory.assert_called_once_with(
        settings,
        send=app.bot.send_message,
        edit=app.bot.edit_message_text,
        recipient_ids=(123,),
        time_zone=config.time_zone,
        on_grid=None,
    )
    assert app.bot_data["inverter_monitor"] is factory.return_value
    assert "schedule_monitor" not in app.bot_data


@pytest.mark.asyncio
async def test_deye_commands_and_notices_use_same_verified_grid_source(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig
    from app.inverter.deye_client import DeyeClient
    from app.inverter.deye_models import Reading, decode_reading

    _, calls, _ = bot_app
    start = datetime(2026, 11, 20, 18, 42, tzinfo=UTC)
    elapsed = 0
    physical = iter((None, True, True, False, False, None))
    sleeping: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)

    def clock() -> datetime:
        return start + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
        registers[79] = 5000
        return decode_reading(registers, observed_at=clock())

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config,
                grid_presence=lambda _: next(physical),
                clock=clock,
                monotonic=lambda: elapsed,
                sleep=sleep,
                **kwargs,
            )

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    monkeypatch.setattr(DeyeClient, "read", AsyncMock(side_effect=read))
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            deye=DeyeConfig("inverter.example.invalid"),
        )
    )
    expected = (
        _GRID_UNKNOWN,
        _GRID_UNKNOWN,
        _GRID_AVAILABLE,
        _GRID_UNKNOWN,
        _GRID_UNAVAILABLE,
        _GRID_UNKNOWN,
    )
    async with app:
        await app.start()
        try:
            for index, grid_line in enumerate(expected):
                if index:
                    elapsed += 30
                    resume.release()
                assert await asyncio.wait_for(sleeping.get(), 1) == 30
                await app.process_update(make_update(app, "/status"))
                await app.process_update(make_update(app, "/inverter"))
                overview, details = [
                    call["text"].splitlines()
                    for call in calls
                    if not call["text"].startswith("⚡ <b>")
                ][-2:]
                assert overview[0] == details[1] == grid_line
        finally:
            await app.stop()

    assert [
        call["text"].splitlines()[0]
        for call in calls
        if call["text"].startswith("⚡ <b>")
    ] == [_GRID_LOST]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("busy", "message_key"),
    [
        (False, "inverter.failure.response"),
        (True, "inverter.failed"),
    ],
)
async def test_inverter_distinguishes_invalid_measurements_from_modbus_refusal(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch, busy: bool, message_key: str
) -> None:
    from datetime import UTC, datetime

    from pymodbus.client import AsyncModbusTcpClient
    from pymodbus.pdu import ExceptionResponse, ModbusPDU
    from pymodbus.pdu.register_message import ReadHoldingRegistersResponse

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig

    _, calls, _ = bot_app
    checked = datetime(2026, 11, 20, 18, 49, tzinfo=UTC)
    sleeping = asyncio.Event()

    async def sleep(_: float) -> None:
        sleeping.set()
        await asyncio.Event().wait()

    def response(address: int, *, count: int, device_id: int) -> ModbusPDU:
        if busy:
            return ExceptionResponse(3, 6, device_id, 1)
        return ReadHoldingRegistersResponse(
            dev_id=device_id,
            transaction_id=1,
            registers=[
                101 if register == 184 else 0
                for register in range(address, address + count)
            ],
        )

    transport = Mock(spec=AsyncModbusTcpClient, connected=True)
    transport.read_holding_registers = AsyncMock(side_effect=response)
    monkeypatch.setattr(
        "app.inverter.deye_client.AsyncModbusTcpClient", Mock(return_value=transport)
    )

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(config, clock=lambda: checked, sleep=sleep, **kwargs)

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            deye=DeyeConfig("inverter.example.invalid"),
        )
    )
    async with app:
        await app.start()
        try:
            await asyncio.wait_for(sleeping.wait(), 1)
            await app.process_update(make_update(app, "/inverter"))
        finally:
            await app.stop()

    (reply,) = calls
    assert reply["text"].splitlines() == [
        translate("inverter.title"),
        translate(message_key),
        translate("inverter.checked").format(time="20.11.2026 о 20:49"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("voltage_available", [True, False])
async def test_inverter_shows_cached_grid_input_and_load_output(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch, voltage_available: bool
) -> None:
    from datetime import UTC, datetime, timedelta

    from pymodbus.client import AsyncModbusTcpClient
    from pymodbus.pdu import ExceptionResponse, ModbusPDU
    from pymodbus.pdu.register_message import ReadHoldingRegistersResponse

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig
    from app.inverter.deye_client import DeyeClient

    _, calls, _ = bot_app
    observed_at = datetime(2026, 11, 20, 18, 42, tzinfo=UTC)
    elapsed = 0.0
    sleeping = asyncio.Event()

    def clock() -> datetime:
        return observed_at + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        assert delay == 30
        sleeping.set()
        await asyncio.Event().wait()

    async def read(address: int, *, count: int, device_id: int) -> ModbusPDU:
        if address == 150 and not voltage_available:
            return ExceptionResponse(3, 2)
        registers = {79: 5151, 150: 2280, 157: 2326, 178: 470, 190: 470, 192: 5000}
        return ReadHoldingRegistersResponse(
            dev_id=device_id,
            transaction_id=1,
            registers=[
                registers.get(register, 0)
                for register in range(address, address + count)
            ],
        )

    transport = Mock(spec=AsyncModbusTcpClient, connected=True)
    transport.read_holding_registers = AsyncMock(side_effect=read)

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            client = DeyeClient(
                config.host,
                port=config.port,
                unit_id=config.unit_id,
                client=transport,
                clock=clock,
                monotonic=lambda: elapsed,
            )
            super().__init__(
                config,
                client=client,
                clock=clock,
                monotonic=lambda: elapsed,
                sleep=sleep,
                **kwargs,
            )

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            deye=DeyeConfig("inverter.example.invalid"),
        )
    )
    voltage = translate("inverter.measurement.voltage")
    frequency = translate("inverter.measurement.frequency")
    grid_voltage = (
        voltage.format(value="228,0")
        if voltage_available
        else translate("inverter.measurement.unavailable")
    )
    async with app:
        await app.start()
        try:
            await asyncio.wait_for(sleeping.wait(), 1)
            poll_reads = transport.read_holding_registers.await_count
            assert poll_reads > 0
            await app.process_update(make_update(app, "/inverter"))
            elapsed = 36
            await app.process_update(make_update(app, "/inverter"))
            assert transport.read_holding_registers.await_count == poll_reads
        finally:
            await app.stop()

    fresh, stale = (call["text"] for call in calls)
    assert (
        translate("inverter.grid_input").format(
            power="0,00",
            voltage=grid_voltage,
            frequency=frequency.format(value="51,51"),
        )
        in fresh.splitlines()
    )
    assert (
        translate("inverter.load_output").format(
            power="0,47",
            voltage=voltage.format(value="232,6"),
            frequency=frequency.format(value="50,00"),
        )
        in fresh.splitlines()
    )
    assert _APARTMENT_DISCONNECTED in fresh.splitlines()
    assert (
        translate("inverter.battery").format(
            soc=0, detail=translate("inverter.battery.discharge").format(power="0,47")
        )
        in fresh.splitlines()
    )
    assert translate("inverter.checked").format(time="20.11.2026 о 20:42") in fresh
    assert _GRID_AVAILABLE in fresh.splitlines()
    assert translate("inverter.stale") not in fresh
    assert stale.splitlines() == [
        translate("inverter.title"),
        translate("inverter.stale"),
        translate("inverter.checked").format(time="20.11.2026 о 20:42"),
    ]


_GRID_AVAILABLE = f"⚡ {translate('inverter.grid_available')}"
_GRID_UNAVAILABLE = f"⚡ {translate('inverter.grid_unavailable')}"
_GRID_RETURNED = f"⚡ <b>{translate('inverter.grid_available')}</b>"
_GRID_LOST = f"⚡ <b>{translate('inverter.grid_unavailable')}</b>"
_GRID_UNKNOWN = translate("inverter.grid_unknown")
_APARTMENT_CONNECTED = f"🏠 {translate('inverter.apartment.connected')}"
_APARTMENT_DISCONNECTED = f"🏠 {translate('inverter.apartment.disconnected')}"
_APARTMENT_CONNECTED_EVENT = f"🏠 <b>{translate('inverter.apartment.connected')}</b>"
_APARTMENT_DISCONNECTED_EVENT = (
    f"🏠 <b>{translate('inverter.apartment.disconnected')}</b>"
)
_APARTMENT_UNKNOWN = f"🏠 {translate('inverter.apartment.unknown')}"
_FIRST_OBSERVED = translate("inverter.notice.observed").format(time="{first}")
_CHECK_OBSERVED = translate("inverter.notice.observed").format(time="{checked}")
_TRANSITION_TIME_UNKNOWN = translate("inverter.notice.time_unknown")
_DEYE_UNAVAILABLE = (translate("inverter.notice.unavailable"), _CHECK_OBSERVED)
_DEYE_RECOVERED = translate("inverter.notice.recovered")


def _same_day_battery_forecast(direction: str, time: str, duration: str) -> str:
    return translate(f"inverter.battery.estimate.{direction}").format(
        deadline=translate("inverter.battery.estimate.same_day").format(time=time),
        duration=duration,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "initial_duration", "updated_duration"),
    [
        ("charge", (3, 0), (1, 48)),
        ("delayed-charge", None, (1, 30)),
        ("discharge", (5, 48), (3, 28)),
        ("no-estimate", None, None),
        ("wrong-direction", None, None),
        ("missed-refresh", None, None),
        ("read-timeout-before-refresh", None, None),
        ("missed-poll-before-refresh", None, None),
        ("unknown-relay-before-refresh", None, None),
        ("end-time-changed", (3, 0), (3, 0)),
        ("refresh-after-midnight", (3, 0), (1, 48)),
        ("confirmation-after-midnight", (3, 0), (1, 48)),
        ("power-changed-same-duration", (3, 0), None),
        ("relay-reversed-for-one-poll", None, None),
        ("reversed", None, None),
        ("recipient-refused", None, (1, 30)),
        ("new-notice-rate-limited", None, (1, 30)),
        ("original-notice-rate-limited", None, (1, 30)),
        ("edit-rate-limit-expires", None, (1, 30)),
        ("relay-reversed-during-edit-retry", None, (1, 30)),
        ("charge-stopped-during-edit-retry", None, (1, 30)),
        ("battery-reversed-during-edit-retry", None, (1, 30)),
        ("slow-confirmation-retry-before-deadline", None, (1, 30)),
        ("slow-confirmation-retry-at-deadline", None, (1, 30)),
    ],
)
async def test_deye_relay_notice_refreshes_inverter_battery_line(
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
    initial_duration: tuple[int, int] | None,
    updated_duration: tuple[int, int] | None,
) -> None:
    from dataclasses import replace
    from datetime import timedelta

    from telegram.error import Forbidden, RetryAfter

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig
    from app.inverter.deye_client import DeyeClient
    from app.inverter.deye_models import Reading, decode_reading

    _, calls, outcomes = bot_app
    overnight = scenario.endswith("-after-midnight")
    start = (
        datetime(2026, 12, 3, 21, 58, tzinfo=UTC)
        if overnight
        else datetime(2026, 12, 3, 12, tzinfo=UTC)
    )
    if scenario == "confirmation-after-midnight":
        start += timedelta(seconds=30)
    sleeping: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)
    elapsed = 0
    connected = scenario != "discharge"
    relay, watts, amps = not connected, 0, 0
    frequency = 5000
    hold_retry = asyncio.Event()
    retry_scheduled = asyncio.Event()
    retry_in_transport = asyncio.Event()
    release_retry_transport = asyncio.Event()
    retry_transport_cancelled = asyncio.Event()
    hold_edit_in_transport = scenario in (
        "relay-reversed-during-edit-retry",
        "charge-stopped-during-edit-retry",
        "battery-reversed-during-edit-retry",
    )
    retry_at = {
        "edit-rate-limit-expires": 180,
        "relay-reversed-during-edit-retry": 178,
        "charge-stopped-during-edit-retry": 178,
        "battery-reversed-during-edit-retry": 178,
        "slow-confirmation-retry-before-deadline": 181,
        "slow-confirmation-retry-at-deadline": 184,
    }.get(scenario)
    read_delays = {90: 4, 150: 3} if scenario.startswith("slow-confirmation-") else {}

    async def wait_for_retry(delay: float) -> None:
        if delay == 28:
            retry_scheduled.set()
            await hold_retry.wait()
        else:
            await _REAL_SLEEP(delay)

    monkeypatch.setattr(asyncio, "sleep", wait_for_retry)
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    if hold_edit_in_transport:
        request = HTTPXRequest.do_request

        async def hold_edit_retry(
            transport: HTTPXRequest,
            url: str,
            method: str,
            request_data: Any = None,
            **kwargs: Any,
        ) -> tuple[int, bytes]:
            if (
                url.endswith("/editMessageText")
                and any(
                    entry["chat_id"] == 123 and "message_id" in entry for entry in calls
                )
                and int(request_data.parameters["chat_id"]) == 123
            ):
                retry_in_transport.set()
                try:
                    await release_retry_transport.wait()
                except asyncio.CancelledError:
                    retry_transport_cancelled.set()
                    raise
            return await request(transport, url, method, request_data, **kwargs)

        monkeypatch.setattr(HTTPXRequest, "do_request", hold_edit_retry)

    def clock() -> datetime:
        return start + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        nonlocal elapsed
        elapsed += read_delays.get(elapsed, 0)
        if scenario == "read-timeout-before-refresh" and elapsed == 120:
            raise TimeoutError("fixture")
        relay_register = int(relay)
        if scenario == "unknown-relay-before-refresh" and elapsed == 120:
            relay_register = 2
        registers = dict.fromkeys((70, 71, 76, 84, 150, 169, 178, 183), 0)
        registers.update(
            {
                79: frequency,
                184: 70,
                190: watts % 65536,
                191: amps * 100 % 65536,
                192: 5000,
                194: relay_register,
                204: 200,
                217: 12,
            }
        )
        if scenario == "power-changed-same-duration" and watts < 0:
            registers[191] = (-2005 if watts == -1100 else -1990) % 65536
        reading = decode_reading(registers, observed_at=clock())
        return replace(
            reading, active_fault_codes=(47,) if not connected and elapsed == 60 else ()
        )

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config, clock=clock, monotonic=lambda: elapsed, sleep=sleep, **kwargs
            )

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    monkeypatch.setattr(DeyeClient, "read", AsyncMock(side_effect=read))
    recipients = (123, 456)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            recipients,
            deye=DeyeConfig("inverter.example.invalid"),
            time_zone=ZoneInfo("Europe/Kyiv" if overnight else "UTC"),
        )
    )

    async def poll(seconds: int = 30) -> None:
        nonlocal elapsed
        if seconds:
            elapsed += seconds
            resume.release()
        expected_delay = 30 - read_delays.get(elapsed, 0)
        assert await asyncio.wait_for(sleeping.get(), 1) == expected_delay
        for _ in range(12):
            await _REAL_SLEEP(0)

    def expected_lines(
        duration: tuple[int, int] | None, power: str, deadline: str
    ) -> list[str]:
        lines = [
            _GRID_AVAILABLE,
            _APARTMENT_CONNECTED_EVENT if connected else _APARTMENT_DISCONNECTED_EVENT,
        ]
        if not connected:
            lines.append(translate("inverter.notice.fault_codes").format(codes="F47"))
        if duration is not None:
            hours, minutes = duration
            parts = [translate("schedule.hours").format(count=hours)]
            if minutes:
                parts.append(translate("schedule.minutes").format(count=minutes))
            direction = "charge" if connected else "discharge"
            detail = translate(f"inverter.battery.{direction}").format(power=power)
            lines.append(translate("inverter.battery").format(soc=70, detail=detail))
            duration_text = " ".join(parts)
            if overnight:
                lines.append(
                    translate(f"inverter.battery.estimate.{direction}").format(
                        deadline=translate(
                            "inverter.battery.estimate.later_day"
                        ).format(date="04.12", time=deadline),
                        duration=duration_text,
                    )
                )
            else:
                lines.append(
                    _same_day_battery_forecast(direction, deadline, duration_text)
                )
        time = "23:59" if overnight else "12:01"
        lines.append(
            translate("inverter.notice.observed").format(time=f"03.12.2026 о {time}")
        )
        return lines

    initial_deadline = {
        "discharge": "17:49",
        "power-changed-same-duration": "15:02",
        "refresh-after-midnight": "02:59",
        "confirmation-after-midnight": "03:00",
    }.get(scenario, "15:01")
    updated_deadline = {
        "charge": "13:50",
        "discharge": "15:31",
        "end-time-changed": "15:02",
        "refresh-after-midnight": "01:48",
        "confirmation-after-midnight": "01:49",
    }.get(scenario, "13:32")
    message = expected_lines(initial_duration, "1,00", initial_deadline)
    updated = expected_lines(
        updated_duration,
        "1,00" if scenario == "end-time-changed" else "2,00",
        updated_deadline,
    )
    gap_before_refresh = scenario in (
        "read-timeout-before-refresh",
        "missed-poll-before-refresh",
        "unknown-relay-before-refresh",
    )
    editable_recipients = (456,) if scenario == "recipient-refused" else recipients
    if scenario == "recipient-refused":
        outcomes[123, "\n".join(message)] = [Forbidden("fixture")]
    if scenario == "original-notice-rate-limited":
        outcomes[123, "\n".join(message)] = [RetryAfter(28)]
    if scenario == "new-notice-rate-limited":
        grid_notice = "\n".join(
            (
                _GRID_LOST,
                _APARTMENT_CONNECTED,
                _observed_grid_period(True, "12:00", "12:02", "2 хв"),
                translate("inverter.notice.observed").format(time="03.12.2026 о 12:02"),
            )
        )
        outcomes[123, grid_notice] = [RetryAfter(28)]

    def edits() -> list[dict[str, Any]]:
        return [entry for entry in calls if "message_id" in entry]

    async with app:
        await app.start()
        try:
            await poll(0)
            await poll()
            assert calls == []
            relay = connected
            if initial_duration is not None:
                watts, amps = (-1000, -20) if connected else (1000, 20)
            elif scenario == "wrong-direction":
                watts, amps = 1000, 20
            await poll()
            assert calls == []
            await poll()
            original_ids = {
                entry["chat_id"]: index for index, entry in enumerate(calls, start=1)
            }
            assert set(original_ids) == set(recipients)
            assert [entry["text"].splitlines() for entry in calls] == [message] * 2

            if (
                (updated_duration is not None and scenario != "end-time-changed")
                or gap_before_refresh
                or scenario == "missed-refresh"
            ):
                watts, amps = (-2000, -40) if connected else (2000, 40)
            elif scenario in ("reversed", "relay-reversed-for-one-poll"):
                relay, watts, amps = False, 1000, 20
            elif scenario == "power-changed-same-duration":
                watts = -1100
            if scenario == "new-notice-rate-limited":
                frequency = 0
            if retry_at is not None:
                assert updated_duration is not None
                text = "\n".join(updated)
                outcomes[123, text] = [RetryAfter(28)]
                caplog.set_level(logging.INFO, logger=LOGGER_NAME)
            if scenario != "missed-poll-before-refresh":
                await poll(30 - read_delays.get(90, 0))
            assert edits() == []
            if scenario == "relay-reversed-for-one-poll":
                relay, watts, amps = True, -2000, -40
            await poll(
                60
                if scenario in ("missed-refresh", "missed-poll-before-refresh")
                else 30
            )
            if scenario == "original-notice-rate-limited":
                assert retry_scheduled.is_set()
                assert [
                    (entry["chat_id"], entry["message_id"]) for entry in edits()
                ] == [(456, original_ids[456])]
                hold_retry.set()
                for _ in range(12):
                    await _REAL_SLEEP(0)
                original_ids[123] = next(
                    index
                    for index, entry in enumerate(calls, start=1)
                    if index > 2
                    and entry["chat_id"] == 123
                    and "message_id" not in entry
                )
            if updated_duration is None:
                assert edits() == []
                if gap_before_refresh:
                    assert len(calls) == 2
                    await app.process_update(make_update(app, "/inverter"))
                    duration = (
                        translate("schedule.hours").format(count=1)
                        + " "
                        + translate("schedule.minutes").format(count=30)
                    )
                    estimate = _same_day_battery_forecast("charge", "13:32", duration)
                    assert estimate in calls[-1]["text"]
                if scenario in (
                    "relay-reversed-for-one-poll",
                    "power-changed-same-duration",
                ):
                    assert len(calls) == 2
            else:
                assert {entry["chat_id"]: entry["message_id"] for entry in edits()} == {
                    recipient: original_ids[recipient]
                    for recipient in editable_recipients
                }
                assert len(edits()) == len(editable_recipients)
                assert all(entry["text"].splitlines() == updated for entry in edits())
                if scenario == "new-notice-rate-limited":
                    assert retry_scheduled.is_set()
                    assert sum(entry["text"] == grid_notice for entry in calls) == 2
                    hold_retry.set()
                else:
                    original_attempts = (
                        3 if scenario == "original-notice-rate-limited" else 2
                    )
                    assert len(calls) == original_attempts + len(editable_recipients)
                await app.process_update(make_update(app, "/inverter"))
                expected_battery = updated[-3:-1]
                if overnight:
                    expected_battery[-1] = _same_day_battery_forecast(
                        "charge",
                        updated_deadline,
                        translate("schedule.hours").format(count=1)
                        + " "
                        + translate("schedule.minutes").format(count=48),
                    )
                assert calls[-1]["text"].splitlines()[-3:-1] == expected_battery
            if hold_edit_in_transport:
                assert retry_scheduled.is_set()
                assert retry_at is not None
                elapsed = retry_at
                hold_retry.set()
                await asyncio.wait_for(retry_in_transport.wait(), 1)
                if scenario == "relay-reversed-during-edit-retry":
                    relay = False
                watts, amps = (
                    (0, 0)
                    if scenario == "charge-stopped-during-edit-retry"
                    else (1000, 20)
                )
                await poll(2)
                release_retry_transport.set()
                for _ in range(12):
                    await _REAL_SLEEP(0)
                assert len(edits()) == 2
                assert retry_transport_cancelled.is_set()
                if scenario == "charge-stopped-during-edit-retry":
                    await app.process_update(make_update(app, "/inverter"))
                    assert (
                        translate("inverter.battery").format(soc=70, detail="")
                        in calls[-1]["text"].splitlines()
                    )
            elif retry_at is not None:
                assert retry_scheduled.is_set()
                await poll(30 - read_delays.get(150, 0))
                elapsed = retry_at
                hold_retry.set()
                for _ in range(12):
                    await _REAL_SLEEP(0)
                if scenario == "slow-confirmation-retry-before-deadline":
                    assert len(edits()) == 3
                    assert edits()[-1]["chat_id"] == 123
                    assert edits()[-1]["message_id"] == original_ids[123]
                    assert (
                        "Deye battery estimate edit delivery confirmed (attempts=2)"
                        in caplog.text
                    )
                else:
                    assert len(edits()) == 2
                    assert (
                        "Deye battery estimate edit delivery confirmed"
                        not in caplog.text
                    )
                    assert (
                        "delivery ended (outcome=rejected, reason=rate_limit, attempts=1"
                        in caplog.text
                    )
            count = len(edits())
            if scenario != "reversed":
                watts, amps = (-3000, -60) if connected else (3000, 60)
            await poll()
            await poll()
            if scenario == "reversed":
                new_notice_ids = {
                    entry["chat_id"]: index
                    for index, entry in enumerate(calls[2:4], start=3)
                }
                assert set(new_notice_ids) == set(recipients)
                assert len(edits()) == 2
                assert {
                    entry["chat_id"]: entry["message_id"] for entry in edits()
                } == new_notice_ids
            else:
                assert len(edits()) == count
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_inverter_battery_estimates_through_application(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig
    from app.inverter.deye_client import DeyeClient
    from app.inverter.deye_models import Reading, decode_reading

    _, calls, _ = bot_app
    start = datetime(2026, 12, 3, 8, tzinfo=UTC)
    elapsed = 0
    sleeping: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)
    registers = dict.fromkeys((70, 71, 76, 79, 84, 150, 169, 183, 194), 0)
    registers.update(
        {
            157: 2312,
            178: 940,
            184: 72,
            190: 1000,
            191: 1920,
            192: 5000,
            204: 200,
            217: 12,
            10047: 956,
            10085: 965,
        }
    )

    def clock() -> datetime:
        return start + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        return decode_reading(registers, observed_at=clock())

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config, clock=clock, monotonic=lambda: elapsed, sleep=sleep, **kwargs
            )

    reader = AsyncMock(side_effect=read)
    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    monkeypatch.setattr(DeyeClient, "read", reader)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            deye=DeyeConfig("inverter.example.invalid"),
        )
    )

    async def poll(*, seconds: int = 30) -> None:
        nonlocal elapsed
        elapsed += seconds
        resume.release()
        assert await asyncio.wait_for(sleeping.get(), 1) == 30

    async def reply(command: str = "/inverter") -> list[str]:
        requests = reader.await_count
        await app.process_update(make_update(app, command))
        assert reader.await_count == requests
        return str(calls[-1]["text"]).splitlines()

    def battery_rows(lines: list[str]) -> list[str]:
        return lines[5:-1]

    completion_title = translate("inverter.charge_complete.title")
    async with app:
        await app.start()
        try:
            assert await asyncio.wait_for(sleeping.get(), 1) == 30
            assert await reply() == [
                "<b>Інвертор Deye</b>",
                "⚡ Електромережа недоступна",
                "🏠 Квартира відключена від електромережі",
                "⚡ Електромережа — витрата 0,00 кВт · 0,0 В · 0,00 Гц",
                "🏠 Квартира — використання 0,94 кВт · 231,2 В · 50,00 Гц",
                "🔋 Батареї: заряд 72% · витрата 1,00 кВт",
                "🕒 Вимкнення о <b>16:15</b> · ще <b>6 год 15 хв</b>",
                "🔄 Перевірено: 03.12.2026 о 10:00",
            ]
            assert await reply("/status") == [
                _GRID_UNAVAILABLE,
                _APARTMENT_DISCONNECTED,
                translate("inverter.soc").format(soc=72),
                _same_day_battery_forecast(
                    "discharge",
                    "16:15",
                    (
                        translate("schedule.hours").format(count=6)
                        + " "
                        + translate("schedule.minutes").format(count=15)
                    ),
                ),
            ]
            registers.update({190: 0, 191: 0})
            await poll()
            assert battery_rows(await reply()) == ["🔋 Батареї: заряд 72%"]
            assert (await reply("/status"))[2:] == [
                translate("inverter.soc").format(soc=72)
            ]
            registers.update({190: 1000, 191: 2880})
            await poll()
            assert battery_rows(await reply())[-1] == _same_day_battery_forecast(
                "discharge", "15:01", translate("schedule.hours").format(count=5)
            )
            elapsed += 36
            assert translate("inverter.stale") in await reply()
            assert (await reply("/status"))[1] == translate(
                "overview.soc_stale"
            ).format(soc=72)
            await poll(seconds=0)
            assert battery_rows(await reply())[-1] == _same_day_battery_forecast(
                "discharge",
                "14:11",
                translate("schedule.hours").format(count=4)
                + " "
                + translate("schedule.minutes").format(count=10),
            )

            registers.update({190: -150 % 65536, 191: 0})
            await poll()
            assert len(battery_rows(await reply())) == 1
            registers.update({190: 1000, 191: 1000})
            await poll()
            assert battery_rows(await reply())[-1] == _same_day_battery_forecast(
                "discharge", "22:02", translate("schedule.hours").format(count=12)
            )

            registers.update(
                {
                    79: 5000,
                    150: 2312,
                    169: 1850,
                    178: 430,
                    184: 70,
                    190: -1370 % 65536,
                    191: -2620 % 65536,
                    194: 1,
                }
            )
            await poll(seconds=7200 - elapsed)
            assert await reply() == [
                "<b>Інвертор Deye</b>",
                "⚡ Електромережа доступна",
                "🏠 Квартира підключена до електромережі",
                "⚡ Електромережа — витрата 1,85 кВт · 231,2 В · 50,00 Гц",
                "🏠 Квартира — використання 0,43 кВт · 231,2 В · 50,00 Гц",
                "🔋 Батареї: заряд 70% · використання на заряджання 1,37 кВт",
                "🕒 Повна зарядка о <b>14:17</b> · ще <b>2 год 17 хв</b>",
                "🔄 Перевірено: 03.12.2026 о 12:00",
            ]
            assert await reply("/status") == [
                _GRID_AVAILABLE,
                _APARTMENT_CONNECTED,
                translate("inverter.soc").format(soc=70),
                _same_day_battery_forecast(
                    "charge",
                    "14:17",
                    (
                        translate("schedule.hours").format(count=2)
                        + " "
                        + translate("schedule.minutes").format(count=17)
                    ),
                ),
            ]
            registers[184] = 100
            await poll()
            assert battery_rows(await reply()) == [
                "🔋 Батареї: заряд 100% · використання на заряджання 1,37 кВт"
            ]
            assert (await reply("/status"))[2:] == [
                translate("inverter.soc").format(soc=100)
            ]
            assert not any(
                entry["text"].startswith(completion_title) for entry in calls
            )

            await poll(seconds=15180 - elapsed)  # 14:13 local time.
            await poll()
            registers.update({169: 500, 184: 95, 190: -20 % 65536, 191: -40 % 65536})
            await poll()
            await poll()
            assert len(battery_rows(await reply())) == 2
            await poll()
            async with asyncio.timeout(1):
                while not any(
                    entry["text"].startswith(completion_title) for entry in calls
                ):
                    await _REAL_SLEEP(0)
            completed = await reply()
            assert completed == [
                "<b>Інвертор Deye</b>",
                "⚡ Електромережа доступна",
                "🏠 Квартира підключена до електромережі",
                "⚡ Електромережа — витрата 0,50 кВт · 231,2 В · 50,00 Гц",
                "🏠 Квартира — використання 0,43 кВт · 231,2 В · 50,00 Гц",
                "🔋 Батареї: заряд 95% · використання на заряджання 0,02 кВт",
                "🔄 Перевірено: 03.12.2026 о 14:15",
            ]
            for _ in range(3):
                await poll()
            assert (
                sum(entry["text"].startswith(completion_title) for entry in calls) == 1
            )

            registers.update({184: 94, 190: 500, 191: 1000})
            await poll()
            registers.update({190: -150 % 65536, 191: -300 % 65536})
            await poll()
            assert battery_rows(await reply()) == [
                "🔋 Батареї: заряд 94% · використання на заряджання 0,15 кВт",
                _same_day_battery_forecast(
                    "charge", "18:17", translate("schedule.hours").format(count=4)
                ),
            ]
            registers.update({184: 95, 190: -20 % 65536, 191: -40 % 65536})
            for _ in range(3):
                await poll()
            assert battery_rows(await reply()) == battery_rows(completed)
            assert (
                sum(entry["text"].startswith(completion_title) for entry in calls) == 1
            )
        finally:
            await app.stop()

        await app.start()
        try:
            assert await asyncio.wait_for(sleeping.get(), 1) == 30
            assert battery_rows(await reply()) == battery_rows(completed)
        finally:
            await app.stop()


def _observed_grid_period(
    present: bool, start: str, end: str, duration: str, *, overnight: bool = False
) -> str:
    key = (
        "inverter.notice.grid_period_overnight"
        if overnight
        else "inverter.notice.grid_period"
    )
    return translate(key).format(
        icon=SUPPLY_PERIOD_ICON if present else OUTAGE_PERIOD_ICON,
        start=start,
        end=end,
        duration=duration,
    )


def _approved_grid_day(
    *, overnight: bool
) -> tuple[tuple[tuple[int, int], ...], dict[int, tuple[str, ...]]]:
    # The offsets are minutes from 07:00 local time. Each interval is sampled
    # every 30 seconds, including through the daily closing reading overnight.
    returned_at = 1140 if overnight else 1005
    restored_period = (
        _observed_grid_period(
            False, "02.12.2026 · 23:00", "03.12.2026 · 02:00", "3 год", overnight=True
        )
        if overnight
        else _observed_grid_period(False, "23:00", "23:45", "45 хв")
    )
    runs = (
        (0, (5000, 1), ()),
        (360, (5000, 0), (_GRID_AVAILABLE, _APARTMENT_DISCONNECTED_EVENT)),
        (
            361,
            (0, 0),
            (
                _GRID_LOST,
                _APARTMENT_DISCONNECTED,
                _observed_grid_period(True, "07:00", "13:01", "6 год 1 хв"),
            ),
        ),
        (
            500,
            (5000, 0),
            (
                _GRID_RETURNED,
                _APARTMENT_DISCONNECTED,
                _observed_grid_period(False, "13:01", "15:20", "2 год 19 хв"),
            ),
        ),
        (505, (5000, 1), (_GRID_AVAILABLE, _APARTMENT_CONNECTED_EVENT)),
        (
            960,
            (0, 0),
            (
                _GRID_LOST,
                _APARTMENT_DISCONNECTED_EVENT,
                _observed_grid_period(True, "15:20", "23:00", "7 год 40 хв"),
            ),
        ),
        (
            returned_at,
            (5000, 1),
            (_GRID_RETURNED, _APARTMENT_CONNECTED_EVENT, restored_period),
        ),
    )
    ends = [*(item[0] for item in runs[1:]), returned_at + 1]
    samples = tuple(
        sample
        for (minute, sample, _), until in zip(runs, ends, strict=True)
        for _ in range(2 * (until - minute))
    )
    notices = {
        minute * 2 + 1: (*lines, _FIRST_OBSERVED) for minute, _, lines in runs if lines
    }
    return samples, notices


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("samples", "notices"),
    [
        pytest.param(*_approved_grid_day(overnight=False), id="approved-grid-notices"),
        pytest.param(
            *_approved_grid_day(overnight=True), id="approved-overnight-notice"
        ),
        pytest.param(
            ((0, 0),) * 120 + ((5000, 0),) * 2,
            {
                121: (
                    _GRID_RETURNED,
                    _APARTMENT_DISCONNECTED,
                    _observed_grid_period(False, "07:00", "08:00", "1 год"),
                    _FIRST_OBSERVED,
                )
            },
            id="outage-already-in-progress-at-startup",
        ),
        pytest.param(((5000, 0),), {}, id="first-reading-with-open-relay"),
        pytest.param(
            ((0, 0), (0, 0), (5000, 0)),
            {},
            id="commands-show-frequency-return-before-notice-confirmation",
        ),
        pytest.param(
            (
                (0, 0),
                (0, 0),
                *((4998, 0), (5002, 0)) * 5,
                (5000, 1, 1740, 0),
                (5000, 1, 1740, 0),
            ),
            {
                3: (
                    _GRID_RETURNED,
                    _APARTMENT_DISCONNECTED,
                    _observed_grid_period(False, "07:00", "07:01", "1 хв"),
                    _FIRST_OBSERVED,
                ),
                13: (_GRID_AVAILABLE, _APARTMENT_CONNECTED_EVENT, _FIRST_OBSERVED),
            },
            id="frequency-returns-before-relay-closes",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), (0, 0), (0, 0), (5000, 1), (5000, 1), (5000, 1)),
            {
                3: (
                    _GRID_LOST,
                    _APARTMENT_DISCONNECTED_EVENT,
                    _observed_grid_period(True, "07:00", "07:01", "1 хв"),
                    _FIRST_OBSERVED,
                ),
                5: (
                    _GRID_RETURNED,
                    _APARTMENT_CONNECTED_EVENT,
                    _observed_grid_period(False, "07:01", "07:02", "1 хв"),
                    _FIRST_OBSERVED,
                ),
            },
            id="simultaneous-transitions",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), (5000, 0), (5000, 0), (0, 0), (0, 0)),
            {
                3: (_GRID_AVAILABLE, _APARTMENT_DISCONNECTED_EVENT, _FIRST_OBSERVED),
                5: (
                    _GRID_LOST,
                    _APARTMENT_DISCONNECTED,
                    _observed_grid_period(True, "07:00", "07:02", "2 хв"),
                    _FIRST_OBSERVED,
                ),
            },
            id="relay-opens-before-frequency-is-lost",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), (0, 0), (5000, 0), (5000, 0)),
            {3: (_GRID_AVAILABLE, _APARTMENT_DISCONNECTED_EVENT, _FIRST_OBSERVED)},
            id="one-zero-frequency-sample-while-relay-opens",
        ),
        pytest.param(
            ((5000, 0), (5000, 0), (0, 0), (0, 0), (0, 0)),
            {
                3: (
                    _GRID_LOST,
                    _APARTMENT_DISCONNECTED,
                    _observed_grid_period(True, "07:00", "07:01", "1 хв"),
                    _FIRST_OBSERVED,
                )
            },
            id="grid-lost-with-relay-already-open",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), (5000, 0), (0, 0), (0, 0)),
            {
                3: (_GRID_UNKNOWN, _APARTMENT_DISCONNECTED_EVENT, _FIRST_OBSERVED),
                4: (
                    _GRID_LOST,
                    _APARTMENT_DISCONNECTED,
                    _observed_grid_period(True, "07:00", "07:01", "1 хв"),
                    _FIRST_OBSERVED,
                ),
            },
            id="grid-sample-disputed-when-relay-opens",
        ),
        pytest.param(((0, 0), (0, 0), (0, 0)), {}, id="disconnected-baseline"),
        pytest.param(
            ((5000, 1), (4999, 1), (0, 0), (5001, 1), (5000, 1)),
            {},
            id="transient-and-stable",
        ),
        pytest.param(
            ((0, 0), (0, 0), None, (0, 0), (0, 0)),
            {},
            id="short-gap-without-change",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), (0, 0), None, (0, 0), (0, 0), (5000, 0), (5000, 0)),
            {
                5: (
                    _GRID_LOST,
                    _APARTMENT_DISCONNECTED_EVENT,
                    _TRANSITION_TIME_UNKNOWN,
                ),
                7: (
                    _GRID_RETURNED,
                    _APARTMENT_DISCONNECTED,
                    _observed_grid_period(False, "07:02", "07:03", "1 хв"),
                    _FIRST_OBSERVED,
                ),
            },
            id="short-gap-resets-confirmation",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), *(None,) * 5, (0, 0), (0, 0), (0, 0)),
            {
                6: _DEYE_UNAVAILABLE,
                8: (
                    _DEYE_RECOVERED,
                    _GRID_LOST,
                    _APARTMENT_DISCONNECTED_EVENT,
                    _TRANSITION_TIME_UNKNOWN,
                    _CHECK_OBSERVED,
                ),
            },
            id="combined-recovery",
        ),
        pytest.param(
            ((0, 0), (0, 0), *(None,) * 5, (5000, 1), (5000, 1)),
            {
                6: _DEYE_UNAVAILABLE,
                8: (
                    _DEYE_RECOVERED,
                    _GRID_RETURNED,
                    _APARTMENT_CONNECTED_EVENT,
                    _TRANSITION_TIME_UNKNOWN,
                    _CHECK_OBSERVED,
                ),
            },
            id="combined-recovery-with-grid-and-relay-return",
        ),
        pytest.param(
            ((0, 0), (0, 0), *(None,) * 5, (0, 0), (0, 0), (0, 0)),
            {6: _DEYE_UNAVAILABLE, 8: (_DEYE_RECOVERED, _CHECK_OBSERVED)},
            id="recovery-without-transition",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), (65535, 0), (65535, 0), (0, 0), (0, 0)),
            {
                3: (_GRID_UNKNOWN, _APARTMENT_DISCONNECTED_EVENT, _FIRST_OBSERVED),
                5: (_GRID_LOST, _APARTMENT_DISCONNECTED, _TRANSITION_TIME_UNKNOWN),
            },
            id="invalid-frequency-does-not-interrupt-relay",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), (65535, 1), (5000, 0), (5000, 0), (5000, 0)),
            {4: (_GRID_AVAILABLE, _APARTMENT_DISCONNECTED_EVENT, _FIRST_OBSERVED)},
            id="frequency-reconfirmed-when-relay-opens",
        ),
        pytest.param(
            ((0, 0), (0, 0), (5000, 2), (5001, 2), (5000, 1), (5000, 1)),
            {
                3: (
                    _GRID_RETURNED,
                    _APARTMENT_UNKNOWN,
                    _observed_grid_period(False, "07:00", "07:01", "1 хв"),
                    _FIRST_OBSERVED,
                ),
                5: (
                    _GRID_AVAILABLE,
                    _APARTMENT_CONNECTED_EVENT,
                    _TRANSITION_TIME_UNKNOWN,
                ),
            },
            id="invalid-relay-does-not-interrupt-frequency",
        ),
        pytest.param(
            ((5000, 1), (5000, 1), (65535, 1), (0, 0), (0, 0)),
            {
                4: (
                    _GRID_LOST,
                    _APARTMENT_DISCONNECTED_EVENT,
                    "⚡ " + _TRANSITION_TIME_UNKNOWN,
                    "🏠 " + _FIRST_OBSERVED,
                )
            },
            id="combined-notice-keeps-each-transition-time",
        ),
        pytest.param(
            (
                (5000, 1),
                (5000, 1),
                (5000, 0, 0, 470),
                (5000, 0),
                (5000, 1),
                (5000, 1),
                (5000, 0),
                (5000, 0, 0, 470),
            ),
            {
                3: (_GRID_AVAILABLE, _APARTMENT_DISCONNECTED_EVENT, _FIRST_OBSERVED),
                5: (_GRID_AVAILABLE, _APARTMENT_CONNECTED_EVENT, _FIRST_OBSERVED),
                7: (
                    _GRID_AVAILABLE,
                    _APARTMENT_DISCONNECTED_EVENT,
                    _FIRST_OBSERVED,
                ),
            },
            id="relay-notifications-omit-battery-discharge",
        ),
    ],
)
async def test_deye_grid_and_relay_notifications_through_application(
    kyiv_zone: ZoneInfo,
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    samples: tuple[tuple[int, int] | tuple[int, int, int, int] | None, ...],
    notices: dict[int, tuple[str, ...]],
) -> None:
    await _assert_grid_notifications(
        kyiv_zone,
        bot_app,
        monkeypatch,
        samples,
        notices,
        start=datetime(2026, 12, 2, 5, tzinfo=UTC),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "frequency",
        "initial_relay",
        "first_fault_word",
        "confirmed_fault_word",
        "display_codes",
    ),
    [
        pytest.param(5000, 1, 0x4000, 0x0200, "F42, F47", id="relay-disconnection"),
        pytest.param(0, 0, 0, 0x4000, "F47", id="grid-disconnection-with-open-relay"),
        pytest.param(0, 1, 0x4000, 0x4200, "F42, F47", id="combined-disconnection"),
        pytest.param(5000, 1, 0x4000, 0, "F47", id="relay-fault-only-on-first-read"),
        pytest.param(0, 1, 0, 0, "", id="no-active-fault"),
        pytest.param(0, 1, 0x4000, None, "F47", id="confirmation-fault-read-failed"),
        pytest.param(0, 1, None, 0x4000, "F47", id="first-fault-read-failed"),
        pytest.param(
            0, 1, 0x4200, 0, "F42, F47", id="fault-cleared-before-confirmation"
        ),
    ],
)
async def test_deye_disconnection_uses_faults_from_both_polls(
    kyiv_zone: ZoneInfo,
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    frequency: int,
    initial_relay: int,
    first_fault_word: int | None,
    confirmed_fault_word: int | None,
    display_codes: str,
) -> None:
    lines = [
        _GRID_AVAILABLE if frequency else _GRID_LOST,
        _APARTMENT_DISCONNECTED_EVENT if initial_relay else _APARTMENT_DISCONNECTED,
    ]
    if display_codes:
        lines.append(
            translate("inverter.notice.fault_codes").format(codes=display_codes)
        )
    if not frequency:
        lines.append(_observed_grid_period(True, "12:59", "13:00", "1 хв"))
    lines.append(_FIRST_OBSERVED)
    await _assert_grid_notifications(
        kyiv_zone,
        bot_app,
        monkeypatch,
        ((5000, initial_relay), (5000, initial_relay), (frequency, 0), (frequency, 0)),
        {3: tuple(lines)},
        start=datetime(2026, 12, 3, 10, 59, 30, tzinfo=UTC),
        fault_words={
            0: 0x4200,
            1: 0x4200,
            2: first_fault_word,
            3: confirmed_fault_word,
        },
    )


@pytest.mark.asyncio
async def test_deye_disconnection_ignores_fault_from_unconfirmed_transition(
    kyiv_zone: ZoneInfo, bot_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _assert_grid_notifications(
        kyiv_zone,
        bot_app,
        monkeypatch,
        ((5000, 1), (5000, 1), (5000, 0), (5000, 1), (5000, 0), (5000, 0)),
        {5: (_GRID_AVAILABLE, _APARTMENT_DISCONNECTED_EVENT, _FIRST_OBSERVED)},
        start=datetime(2026, 12, 3, 10, 59, 30, tzinfo=UTC),
        fault_words={2: 0x4000},
    )


@pytest.mark.asyncio
async def test_deye_groups_simultaneous_transitions_during_the_repeated_hour(
    kyiv_zone: ZoneInfo, bot_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _assert_grid_notifications(
        kyiv_zone,
        bot_app,
        monkeypatch,
        ((5000, 1), (5000, 1), (0, 0), (0, 0)),
        {
            3: (
                _GRID_LOST,
                _APARTMENT_DISCONNECTED_EVENT,
                _observed_grid_period(True, "03:59", "03:00", "1 хв"),
                _FIRST_OBSERVED,
            )
        },
        start=datetime(2026, 10, 25, 0, 59, tzinfo=UTC),
    )


async def _assert_grid_notifications(
    kyiv_zone: ZoneInfo,
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    samples: tuple[tuple[int, int] | tuple[int, int, int, int] | None, ...],
    notices: dict[int, tuple[str, ...]],
    *,
    start: datetime,
    fault_words: dict[int, int | None] | None = None,
) -> None:
    from datetime import timedelta

    from pymodbus.client import AsyncModbusTcpClient
    from pymodbus.pdu import ExceptionResponse, ModbusPDU
    from pymodbus.pdu.register_message import ReadHoldingRegistersResponse

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig
    from app.inverter.deye_client import DeyeClient

    _, calls, _ = bot_app
    recipients = (123, 456)
    elapsed = 0.0
    sample_index = 0
    sleeping: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)

    def clock() -> datetime:
        return (start + timedelta(seconds=elapsed)).astimezone(kyiv_zone)

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(delay)
        await resume.acquire()

    async def read(address: int, *, count: int, device_id: int) -> ModbusPDU:
        sample = samples[sample_index]
        if sample is None:
            return ExceptionResponse(3, 6, device_id, 1)
        registers = {79: sample[0], 194: sample[1]}
        if len(sample) == 4:
            registers[169], registers[190] = sample[2], sample[3]
        if address == 103 and fault_words is not None:
            fault_word = fault_words.get(sample_index, 0)
            if fault_word is None:
                return ExceptionResponse(3, 2, device_id, 1)
            registers[105] = fault_word
        return ReadHoldingRegistersResponse(
            dev_id=device_id,
            transaction_id=1,
            registers=[
                registers.get(reg, 0) for reg in range(address, address + count)
            ],
        )

    transport = Mock(spec=AsyncModbusTcpClient, connected=True)
    transport.read_holding_registers = AsyncMock(side_effect=read)

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            client = DeyeClient(
                config.host,
                port=config.port,
                unit_id=config.unit_id,
                client=transport,
                clock=clock,
                monotonic=lambda: elapsed,
            )
            super().__init__(
                config,
                client=client,
                clock=clock,
                monotonic=lambda: elapsed,
                sleep=sleep,
                **kwargs,
            )

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            recipients,
            deye=DeyeConfig("inverter.example.invalid"),
        )
    )
    expected: list[str] = []
    async with app:
        await app.start()
        try:
            for sample_index in range(len(samples)):
                if sample_index:
                    elapsed += 30
                    resume.release()
                assert await asyncio.wait_for(sleeping.get(), 1) == 30
                if parts := notices.get(sample_index):
                    checked = clock()
                    first = (
                        checked.astimezone(UTC) - timedelta(seconds=30)
                    ).astimezone(kyiv_zone)
                    expected.append(
                        "\n".join(parts).format(
                            first=first.strftime("%d.%m.%Y о %H:%M"),
                            checked=checked.strftime("%d.%m.%Y о %H:%M"),
                        )
                    )
                for _ in range(3):
                    await _REAL_SLEEP(0)
                for recipient in recipients:
                    assert [
                        call["text"]
                        for call in calls
                        if int(call["chat_id"]) == recipient
                    ] == expected
                assert all(call["parse_mode"] == "HTML" for call in calls)

            await app.process_update(make_update(app, "/status"))
            await app.process_update(make_update(app, "/inverter"))
            last_sample = samples[-1]
            assert last_sample is not None
            grid = _GRID_AVAILABLE if last_sample[0] else _GRID_UNAVAILABLE
            apartment = (
                _APARTMENT_CONNECTED if last_sample[1] else _APARTMENT_DISCONNECTED
            )
            for call in calls[-2:]:
                lines = call["text"].splitlines()
                grid_index = lines.index(grid)
                assert lines[grid_index + 1] == apartment
        finally:
            await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    ["normal", "failed", "restart", "missed", "optional-delay", "clock-step"],
)
async def test_deye_charge_completion_through_application(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig
    from app.inverter.deye_client import DeyeClient, DeyeReadError
    from app.inverter.deye_models import Reading, decode_reading

    _, calls, _ = bot_app
    recipients = (123, 456)
    start = datetime(2026, 11, 19, 15, tzinfo=UTC)
    elapsed = 0
    read_delay = 0
    clock_offset = 0
    power: int | None = -20 if scenario == "normal" else -250
    optional_soc = 965
    sleeping: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)

    def clock() -> datetime:
        return start + timedelta(seconds=elapsed + read_delay + clock_offset)

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        nonlocal read_delay
        if power is None:
            raise DeyeReadError("Fictional read failure.")
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183), 0)
        registers.update(
            {
                79: 5000,
                184: 95,
                190: power % 65536,
                194: 1,
                10047: 956,
                10085: optional_soc,
            }
        )
        if scenario == "optional-delay" and elapsed <= 60:
            registers[169] = 4600
        if scenario == "clock-step" and elapsed == 60:
            read_delay = 1
        observed_at = clock()
        soc_delay = int(scenario == "optional-delay" and elapsed in (0, 94))
        read_delay += soc_delay
        return decode_reading(
            registers, observed_at=observed_at, post_observation_seconds=soc_delay
        )

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config,
                clock=clock,
                monotonic=lambda: elapsed + read_delay,
                sleep=sleep,
                **kwargs,
            )

    async def settled() -> None:
        assert await asyncio.wait_for(sleeping.get(), 1) == 30 - read_delay
        for _ in range(3):
            await _REAL_SLEEP(0)

    async def advance(watts: int | None, *, seconds: int = 30) -> None:
        nonlocal elapsed, power, read_delay
        elapsed += seconds
        power = watts
        read_delay = 0
        resume.release()
        await settled()

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    monkeypatch.setattr(DeyeClient, "read", AsyncMock(side_effect=read))
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            recipients,
            deye=DeyeConfig("inverter.example.invalid"),
        )
    )
    title = translate("inverter.charge_complete.title")

    def charge_calls() -> list[dict[str, Any]]:
        return [entry for entry in calls if entry["text"].startswith(title)]

    def expected_charge_notice(second_soc: str, charging: int) -> str:
        return "\n".join(
            (
                title,
                translate("inverter.charge_complete.battery").format(
                    number=1, soc="95,6%"
                ),
                translate("inverter.charge_complete.battery").format(
                    number=2, soc=second_soc
                ),
                translate("inverter.charge_complete.power").format(power=charging),
            )
        )

    async def wait_for_charge_notices(cycles: int) -> None:
        async with asyncio.timeout(1):
            while len(charge_calls()) < cycles * len(recipients):
                await _REAL_SLEEP(0)

    async with app:
        await app.start()
        try:
            await settled()
            if scenario == "normal":
                await advance(-20)
                await advance(-20)
                assert charge_calls() == []
                await advance(-250)
            await advance(-300)
            low_watts = 99 if scenario == "normal" else 20
            await advance(-low_watts)
            interrupted = scenario in ("failed", "restart", "missed")
            if interrupted:
                if scenario == "failed":
                    await advance(None)
                elif scenario == "restart":
                    await app.stop()
                    elapsed += 30
                    await app.start()
                    await settled()
                else:
                    await advance(-20, seconds=60)
                for _ in range(3):
                    await advance(-20)
                    assert calls == []
                await advance(-1740)
                await advance(-1740)
                await advance(-20)

            if scenario == "optional-delay":
                warning = translate("inverter.consumption.grid.high")
                assert sorted(
                    int(entry["chat_id"])
                    for entry in calls
                    if entry["text"].startswith(warning)
                ) == list(recipients)
            await advance(
                -low_watts, seconds=34 if scenario == "optional-delay" else 30
            )
            assert charge_calls() == []
            if scenario == "clock-step":
                clock_offset = 2
                await advance(-20)
                assert charge_calls() == []

            if interrupted:
                optional_soc = 65535
                await advance(0)
                second_soc = translate("inverter.charge_complete.soc_unavailable")
                charging = 0
            else:
                await advance(-low_watts)
                second_soc = "96,5%"
                charging = low_watts

            await wait_for_charge_notices(1)
            for _ in range(4):
                await advance(-10)

            expected = [expected_charge_notice(second_soc, charging)]
            if scenario == "normal":
                # Exactly 100 W restarts the low-power count in the second cycle.
                for watts in (-250, -300, -99, -99, -100, -99, -99):
                    await advance(watts)
                    assert len(charge_calls()) == len(recipients)
                await advance(-20)
                await wait_for_charge_notices(2)
                expected.append(expected_charge_notice(second_soc, 20))

            assert sorted(
                (int(call["chat_id"]), call["text"], call["parse_mode"])
                for call in charge_calls()
            ) == sorted(
                (recipient, message, "HTML")
                for recipient in recipients
                for message in expected
            )
        finally:
            await app.stop()


def test_polling_interrupt_stops_grid_requests_before_telegram_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta
    from functools import partial

    import httpx
    from telegram.ext import Updater

    from app.core.config import DeyeConfig, SvitloBotConfig
    from app.inverter.deye_client import DeyeClient
    from app.inverter.deye_models import Reading, decode_reading
    from app.svitlobot.client import SvitloBotClient
    from app.svitlobot.reporter import GridReporter

    elapsed = 0
    origin = datetime(2026, 12, 27, 14, tzinfo=UTC)
    sent: list[str] = []
    cleanup_started = False

    def clock() -> datetime:
        return origin + timedelta(seconds=elapsed)

    def interrupt() -> None:
        raise KeyboardInterrupt

    async def read(_: DeyeClient) -> Reading:
        asyncio.get_running_loop().call_soon(interrupt)
        registers = dict.fromkeys((70, 71, 76, 79, 84, 169, 178, 183, 184, 190, 194), 0)
        return decode_reading(registers, observed_at=clock())

    async def request(
        _: HTTPXRequest, url: str, method: str, **kwargs: Any
    ) -> tuple[int, bytes]:
        result: object = True
        if url.endswith("/getMe"):
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        elif url.endswith("/getUpdates"):
            await _REAL_SLEEP(0)
            result = []
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def send(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200)

    class ControlledReporter(GridReporter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, clock=clock, monotonic=lambda: elapsed, **kwargs)

    stop_updater = Updater.stop

    async def drain(updater: Updater) -> None:
        nonlocal elapsed, cleanup_started
        cleanup_started = True
        elapsed = 60
        reporter = app.bot_data["svitlobot_reporter"]
        reporter.observe(False, clock(), clock() + timedelta(seconds=35), 95, True)
        await _REAL_SLEEP(0)
        await stop_updater(updater)

    monkeypatch.setattr(DeyeClient, "read", read)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    monkeypatch.setattr(Updater, "stop", drain)
    monkeypatch.setattr("app.bot.application.GridReporter", ControlledReporter)
    monkeypatch.setattr(
        "app.bot.application.SvitloBotClient",
        partial(SvitloBotClient, transport=httpx.MockTransport(send)),
    )
    with asyncio.Runner():
        app = build_application(
            Config(
                "123456:FICTIONAL_TOKEN",
                (123,),
                deye=DeyeConfig("inverter.example.invalid"),
                svitlobot=SvitloBotConfig("fictional-key"),
            )
        )
        app.run_polling(stop_signals=None, close_loop=False)

    assert cleanup_started
    assert sent == []


@pytest.mark.asyncio
async def test_svitlobot_uses_confirmed_grid_and_does_not_block_deye_or_commands(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta
    from functools import partial

    import httpx

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig, SvitloBotConfig
    from app.inverter.deye_client import DeyeClient
    from app.inverter.deye_models import Reading, decode_reading
    from app.svitlobot.client import SvitloBotClient
    from app.svitlobot.reporter import GridReporter

    _, messages, _ = bot_app
    elapsed = 5.0
    wall_adjustment = 0
    origin = datetime(2026, 12, 27, 14, tzinfo=UTC)
    poll_done: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)
    request_started: asyncio.Queue[tuple[float, str]] = asyncio.Queue()
    first_response = asyncio.Event()
    request_closed = asyncio.Event()

    def clock() -> datetime:
        return origin + timedelta(seconds=elapsed + wall_adjustment)

    async def sleep(delay: float) -> None:
        poll_done.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        nonlocal wall_adjustment
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
        registers[79] = {
            95.0: 4400,
            125.0: 4400,
            215.0: 4400,
            245.0: 4400,
            335.0: 0,
            365.0: 0,
            395.0: 0,
        }.get(elapsed, 5000)
        registers[150] = 0 if elapsed >= 335 else 2396
        registers[194] = int(elapsed < 95)
        reading = decode_reading(registers, observed_at=clock())
        if elapsed == 335:
            wall_adjustment = -2
        return reading

    async def transport(request: httpx.Request) -> httpx.Response:
        request_started.put_nowait((elapsed, request.url.path))
        if elapsed == 65:
            await first_response.wait()
            return httpx.Response(200)
        try:
            await asyncio.Future()
        finally:
            request_closed.set()
        raise AssertionError("The mock transport must be cancelled.")

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config, clock=clock, monotonic=lambda: elapsed, sleep=sleep, **kwargs
            )

    class _ControlledReporter(GridReporter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(
                *args,
                clock=clock,
                monotonic=lambda: elapsed,
                **kwargs,
            )

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    monkeypatch.setattr("app.bot.application.GridReporter", _ControlledReporter)
    monkeypatch.setattr(
        "app.bot.application.SvitloBotClient",
        partial(SvitloBotClient, transport=httpx.MockTransport(transport)),
    )
    reader = AsyncMock(side_effect=read)
    monkeypatch.setattr(DeyeClient, "read", reader)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            deye=DeyeConfig("inverter.example.invalid"),
            svitlobot=SvitloBotConfig("fictional-key"),
        )
    )
    async with app:
        await app.start()
        try:
            assert await asyncio.wait_for(poll_done.get(), 1) == 30
            assert request_started.empty()
            elapsed = 35
            resume.release()
            assert await asyncio.wait_for(poll_done.get(), 1) == 30
            assert app.bot_data["svitlobot_reporter"].grid_state is True
            assert request_started.empty()
            assert messages == []
            elapsed = 65
            resume.release()
            assert await asyncio.wait_for(poll_done.get(), 1) == 30
            assert await asyncio.wait_for(request_started.get(), 1) == (
                65,
                "/channelPing",
            )
            await app.process_update(make_update(app, "/status"))
            assert len(messages) == 1
            first_response.set()

            elapsed = 95
            resume.release()
            assert await asyncio.wait_for(poll_done.get(), 1) == 30
            assert app.bot_data["svitlobot_reporter"].grid_state is None
            assert request_started.empty()
            elapsed = 125
            resume.release()
            assert await asyncio.wait_for(poll_done.get(), 1) == 30
            assert app.bot_data["svitlobot_reporter"].grid_state is None
            async with asyncio.timeout(1):
                while len(messages) < 2:
                    await _REAL_SLEEP(0.001)
            relay_message = messages[-1]["text"]
            assert _APARTMENT_DISCONNECTED_EVENT in relay_message
            assert _FIRST_OBSERVED.format(first="27.12.2026 о 16:01") in relay_message
            elapsed = 155
            resume.release()
            assert await asyncio.wait_for(poll_done.get(), 1) == 30
            assert app.bot_data["svitlobot_reporter"].grid_state is None
            elapsed = 185
            resume.release()
            assert await asyncio.wait_for(poll_done.get(), 1) == 30
            assert await asyncio.wait_for(request_started.get(), 1) == (
                185,
                "/channelPing",
            )
            for elapsed in (215, 245):
                resume.release()
                assert await asyncio.wait_for(poll_done.get(), 1) == 30
                assert app.bot_data["svitlobot_reporter"].grid_state is None
            for elapsed in (275, 305):
                resume.release()
                assert await asyncio.wait_for(poll_done.get(), 1) == 30
            assert app.bot_data["svitlobot_reporter"].grid_state is True
            # The clock adjustment invalidates the first absence observation.
            for elapsed, expected_state in (
                (335.0, None),
                (365.0, None),
                (395.0, False),
            ):
                resume.release()
                assert await asyncio.wait_for(poll_done.get(), 1) == 30
                assert app.bot_data["svitlobot_reporter"].grid_state is expected_state
            async with asyncio.timeout(1):
                while len(messages) < 3:
                    await _REAL_SLEEP(0.001)
            assert _GRID_LOST in messages[-1]["text"]
            assert request_started.empty()
        finally:
            await app.stop()

    assert reader.await_count == 14
    assert request_closed.is_set()
    assert request_started.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_frequency", "recovery_at", "recovered_frequency", "expected_off_at"),
    [
        (5000, 450, 5000, None),
        (5000, 390, 0, 420),
        (5000, 570, 0, 540),
        (5000, 540, 0, 570),
        (0, 570, 0, None),
    ],
    ids=[
        "brief-reboot",
        "measured-outage",
        "long-reboot",
        "recheck-before-off",
        "initial-absence",
    ],
)
async def test_svitlobot_holds_status_during_a_deye_read_outage(
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    initial_frequency: int,
    recovery_at: int,
    recovered_frequency: int,
    expected_off_at: int | None,
) -> None:
    from datetime import timedelta
    from functools import partial

    import httpx

    from app.bot.deye_monitor import InverterMonitor
    from app.core.config import DeyeConfig, SvitloBotConfig
    from app.inverter.deye_client import DeyeClient, DeyeReadError
    from app.inverter.deye_models import DeyeFailure, Reading, decode_reading
    from app.svitlobot.client import SvitloBotClient
    from app.svitlobot.reporter import GridReporter

    _, messages, _ = bot_app
    elapsed = 0
    origin = datetime(2026, 12, 27, 3, tzinfo=UTC)
    poll_done: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)
    commands: list[tuple[int, str]] = []

    def clock() -> datetime:
        return origin + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        poll_done.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        if 90 <= elapsed < recovery_at:
            reason = DeyeFailure.RESPONSE if elapsed == 180 else DeyeFailure.CONNECTION
            raise DeyeReadError("Fictional reboot.", reason=reason)
        frequency = initial_frequency
        if elapsed >= recovery_at:
            frequency = recovered_frequency if elapsed < 660 else 5000
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
        registers.update({79: frequency, 150: 2300 if frequency else 52})
        return decode_reading(registers, observed_at=clock())

    async def transport(request: httpx.Request) -> httpx.Response:
        commands.append((elapsed, request.url.path))
        return httpx.Response(200)

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config, clock=clock, monotonic=lambda: elapsed, sleep=sleep, **kwargs
            )

    class _ControlledReporter(GridReporter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, clock=clock, monotonic=lambda: elapsed, **kwargs)

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    monkeypatch.setattr("app.bot.application.GridReporter", _ControlledReporter)
    monkeypatch.setattr(
        "app.bot.application.SvitloBotClient",
        partial(SvitloBotClient, transport=httpx.MockTransport(transport)),
    )
    monkeypatch.setattr(DeyeClient, "read", AsyncMock(side_effect=read))
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            deye=DeyeConfig("inverter.example.invalid"),
            svitlobot=SvitloBotConfig("fictional-key"),
        )
    )
    async with app:
        await app.start()
        try:
            for elapsed in range(0, 721, 30):
                if elapsed:
                    resume.release()
                await asyncio.wait_for(poll_done.get(), 1)
                await _REAL_SLEEP(0.002)
        finally:
            await app.stop()

    if initial_frequency == 0:
        expected = [(690, "/channelPing")]
    elif expected_off_at is None:
        expected = [(at, "/channelPing") for at in range(60, 721, 60)]
    else:
        expected = [
            *((at, "/channelPing") for at in range(60, min(510, recovery_at), 60)),
            (expected_off_at, "/channelPingOff"),
            (690, "/channelPing"),
        ]
    assert commands == expected
    assert any(
        translate("inverter.notice.unavailable") in item["text"] for item in messages
    )
    assert any(
        translate("inverter.notice.recovered") in item["text"] for item in messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("starts_with_failure", [False, True])
async def test_svitlobot_accepted_ping_confirms_private_service_health(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch, starts_with_failure: bool
) -> None:
    from datetime import timedelta
    from functools import partial

    import httpx

    from app.bot.deye_monitor import InverterMonitor
    from app.bot.svitlobot_notices import SvitloBotNotices
    from app.core.config import DeyeConfig, SvitloBotConfig
    from app.inverter.deye_client import DeyeClient
    from app.inverter.deye_models import Reading, decode_reading
    from app.svitlobot.client import SvitloBotClient
    from app.svitlobot.reporter import GridReporter

    _, messages, _ = bot_app
    origin = datetime(2026, 12, 28, 14, tzinfo=UTC)
    elapsed = 0
    poll_done: asyncio.Queue[float] = asyncio.Queue()
    pings: asyncio.Queue[int] = asyncio.Queue()
    resume = asyncio.Semaphore(0)

    def clock() -> datetime:
        return origin + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        poll_done.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
        registers.update({79: 5000, 150: 2300})
        return decode_reading(registers, observed_at=clock())

    async def transport(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/channelPing"
        pings.put_nowait(elapsed)
        if starts_with_failure and elapsed <= 360:
            return httpx.Response(500)
        return httpx.Response(
            200,
            text="Accepted request from Automation",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config, clock=clock, monotonic=lambda: elapsed, sleep=sleep, **kwargs
            )

    class _ControlledReporter(GridReporter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, clock=clock, monotonic=lambda: elapsed, **kwargs)

    class _ControlledNotices(SvitloBotNotices):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, clock=clock, monotonic=lambda: elapsed, **kwargs)

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    monkeypatch.setattr("app.bot.application.GridReporter", _ControlledReporter)
    monkeypatch.setattr("app.bot.application.SvitloBotNotices", _ControlledNotices)
    monkeypatch.setattr(
        "app.bot.application.SvitloBotClient",
        partial(SvitloBotClient, transport=httpx.MockTransport(transport)),
    )
    monkeypatch.setattr(DeyeClient, "read", AsyncMock(side_effect=read))
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            deye=DeyeConfig("inverter.example.invalid"),
            svitlobot=SvitloBotConfig("fictional-key"),
        )
    )
    async with app:
        await app.start()
        try:
            for elapsed in range(0, 511, 30):
                if elapsed:
                    resume.release()
                await asyncio.wait_for(poll_done.get(), 1)
                if elapsed and elapsed % 60 == 0:
                    assert await asyncio.wait_for(pings.get(), 1) == elapsed
                if starts_with_failure and elapsed in (360, 420):
                    expected_count = 1 if elapsed == 360 else 2
                    async with asyncio.timeout(1):
                        while len(messages) < expected_count:
                            await _REAL_SLEEP(0.001)
        finally:
            await app.stop()

    assert pings.empty()
    if starts_with_failure:
        assert [message["text"] for message in messages] == [
            translate("svitlobot.notice.unavailable")
            + "\n"
            + translate("svitlobot.notice.observed").format(time="28.12.2026 о 16:06"),
            translate("svitlobot.notice.recovered")
            + "\n"
            + translate("svitlobot.notice.observed").format(time="28.12.2026 о 16:07"),
        ]
    else:
        assert messages == []
