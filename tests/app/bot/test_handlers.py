from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from telegram import Update
from telegram.error import TimedOut

from app.bot.yasno_status import StatusSnapshot
from app.core.config import Config, DeyeConfig
from app.i18n.messages import translate


def make_update(
    app: Any,
    command: str,
    user_id: int = 123,
    chat_type: str = "private",
    chat_id: int | None = None,
) -> Update:
    data = {
        "update_id": 1,
        "message": {
            "message_id": 1,
            "date": 1,
            "chat": {"id": user_id if chat_id is None else chat_id, "type": chat_type},
            "from": {"id": user_id, "is_bot": False, "first_name": "Example"},
            "text": command,
            "entities": [
                {"type": "bot_command", "offset": 0, "length": len(command.split()[0])}
            ]
            if command.startswith("/")
            else [],
        },
    }
    return Update.de_json(data, app.bot)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bot_app", "user_id", "recipients"),
    [
        ((123,), 123, (123,)),
        ((123, 456), 123, (123, 456)),
        ((123, 456), 456, (123, 456)),
    ],
    indirect=["bot_app"],
)
@pytest.mark.parametrize("command", ["start", "status", "test"])
async def test_commands(
    bot_app: Any, user_id: int, recipients: tuple[int, ...], command: str
) -> None:
    app, calls, _outcomes = bot_app
    await app.process_update(make_update(app, "/" + command, user_id))
    assert Counter(int(call["chat_id"]) for call in calls) == Counter(
        [*recipients, user_id] if command == "test" else [user_id]
    )
    if command != "test":
        expected = (
            translate("status.not_configured")
            if command == "status"
            else translate("commands." + command)
        )
        assert calls[0]["text"] == expected


@pytest.mark.asyncio
async def test_broadcast_failure_and_summary(bot_app: Any) -> None:
    app, calls, outcomes = bot_app
    notification = translate("commands.test.notification")
    summary = translate("commands.test.summary").format(confirmed=1, unconfirmed=1)
    outcomes[123, notification] = [TimedOut("fictional")] * 3
    outcomes[123, summary] = [TimedOut("summary")] * 3
    await app.process_update(make_update(app, "/test 789"))
    assert Counter((int(item["chat_id"]), item["text"]) for item in calls) == Counter(
        {(123, notification): 3, (456, notification): 1, (123, summary): 3}
    )


@pytest.mark.asyncio
async def test_successful_retry_counts_recipient_once(bot_app: Any) -> None:
    app, calls, outcomes = bot_app
    notification = translate("commands.test.notification")
    outcomes[123, notification] = [TimedOut("fictional"), None]
    await app.process_update(make_update(app, "/test"))
    assert calls[-1]["text"] == translate("commands.test.summary").format(
        confirmed=2, unconfirmed=0
    )
    assert sum(item["text"] == notification for item in calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["start", "status"])
async def test_reply_retries_through_registered_dispatch(
    bot_app: Any, command: str
) -> None:
    app, calls, outcomes = bot_app
    text = (
        translate("status.not_configured")
        if command == "status"
        else translate("commands." + command)
    )
    outcomes[123, text] = [TimedOut("fictional"), None]
    await app.process_update(make_update(app, "/" + command))
    assert [(int(item["chat_id"]), item["text"]) for item in calls] == [(123, text)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [tuple(range(123, 133))], indirect=True)
async def test_ten_recipients_have_independent_results(bot_app: Any) -> None:
    app, calls, outcomes = bot_app
    notification = translate("commands.test.notification")
    outcomes[123, notification] = [TimedOut("fictional")] * 3
    await app.process_update(make_update(app, "/test"))
    notifications = Counter(
        int(item["chat_id"]) for item in calls if item["text"] == notification
    )
    assert notifications == Counter({123: 3, **dict.fromkeys(range(124, 133), 1)})
    assert calls[-1]["text"] == translate("commands.test.summary").format(
        confirmed=9, unconfirmed=1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "normal",
        "emergency",
        "no_outages",
        "waiting",
        "failed",
        "startup",
        "empty",
        "tomorrow",
        "midnight",
    ],
)
async def test_power_schedule_reads_monitor_snapshot_without_fetching(
    kyiv_zone: ZoneInfo, bot_app: Any, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from dataclasses import replace
    from datetime import date, timedelta
    from unittest.mock import Mock, PropertyMock

    from app.bot.yasno_monitor import Monitor
    from app.schedules.yasno import YasnoClient
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    app, calls, _ = bot_app
    now = datetime(2026, 11, 16, 12, 40, tzinfo=kyiv_zone)
    today = DaySchedule(
        date(2026, 11, 16),
        ScheduleStatus.APPLIES,
        (
            Interval(now.replace(hour=8, minute=0), now.replace(hour=13, minute=0)),
            Interval(now.replace(hour=15, minute=0), now.replace(hour=20, minute=0)),
        ),
    )
    tomorrow = DaySchedule(date(2026, 11, 17), ScheduleStatus.WAITING, ())
    view = StatusSnapshot("2.1", (today, tomorrow), now, now)
    if mode in ("emergency", "no_outages", "waiting", "empty"):
        status = {
            "emergency": ScheduleStatus.EMERGENCY,
            "no_outages": ScheduleStatus.NO_OUTAGES,
            "waiting": ScheduleStatus.WAITING,
            "empty": ScheduleStatus.APPLIES,
        }[mode]
        today = DaySchedule(today.day, status, ())
        view = replace(
            view,
            days=(today, tomorrow),
            emergency=mode == "emergency",
            confirmed_today=today.day,
        )
    if mode == "failed":
        view = replace(view, failed=True)
    if mode == "startup":
        view = StatusSnapshot()
    if mode == "tomorrow":
        now = now.replace(hour=21)
        tomorrow = DaySchedule(
            tomorrow.day,
            ScheduleStatus.APPLIES,
            (
                Interval(
                    (now + timedelta(days=1)).replace(hour=8, minute=0),
                    (now + timedelta(days=1)).replace(hour=10, minute=0),
                ),
            ),
        )
        view = replace(view, days=(today, tomorrow))
    if mode == "midnight":
        now += timedelta(days=1)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr("app.bot.yasno_handlers.datetime", clock)
    fetch = Mock(side_effect=AssertionError("Schedule command must not fetch"))
    monkeypatch.setattr(YasnoClient, "fetch", fetch)
    monitor = Mock(spec=Monitor)
    type(monitor).status = PropertyMock(return_value=view)
    app.bot_data["schedule_monitor"] = monitor
    for _ in range(2):
        await app.process_update(make_update(app, "/power_schedule"))
    fetch.assert_not_called()
    monitor.start.assert_not_called()
    assert len(calls) == 2
    assert all(int(item["chat_id"]) == 123 for item in calls)
    text = calls[0]["text"]
    assert text == calls[1]["text"]
    assert all(item["parse_mode"] == "HTML" for item in calls)
    if mode in ("normal", "failed"):
        assert "    ▪️ 08:00–13:00" in text and "    💡 13:00–15:00" in text
        assert "    ▪️ 15:00–20:00" in text
        assert (
            translate("status.tomorrow").format(
                date="17.11.2026", weekday=translate("schedule.weekday.1")
            )
            not in text
        )
        next_event = translate("status.next.restoration").format(time="13:00")
        assert (next_event in text) is (mode == "normal")
        assert "16.11.2026 о 12:40" in text
    if mode == "failed":
        assert translate("status.check_failed") in text
        assert translate("status.prior_schedule") in text
    if mode == "emergency":
        assert translate("status.emergency") in text
        assert "08:00" not in text and "⏭" not in text
    if mode == "no_outages":
        assert translate("status.no_outages") in text
    if mode == "waiting":
        assert translate("status.waiting") in text
    if mode == "startup":
        assert translate("status.fresh_waiting") in text
        assert translate("status.group_unknown") in text
    if mode == "empty":
        assert translate("status.empty") in text
    if mode == "tomorrow":
        assert (
            translate("status.next_date.outage").format(time="17.11.2026 о 08:00")
            in text
        )
        assert (
            translate("status.tomorrow").format(
                date="17.11.2026", weekday=translate("schedule.weekday.1")
            )
            in text
        )
        assert "08:00–10:00" in text
    if mode == "midnight":
        assert (
            translate("status.today").format(
                date="17.11.2026", weekday=translate("schedule.weekday.1")
            )
            in text
        )
        assert "08:00–13:00" not in text and "⏭" not in text


@pytest.mark.asyncio
async def test_inverter_uses_cached_snapshot_and_replies_only_to_caller(
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, Mock, PropertyMock

    from app.bot.deye_monitor import InverterMonitor
    from app.inverter.deye_client import DeyeClient
    from app.inverter.deye_models import InverterSnapshot

    app, calls, _ = bot_app
    monitor = Mock(spec=InverterMonitor)
    type(monitor).status = PropertyMock(return_value=InverterSnapshot())
    read = AsyncMock(side_effect=AssertionError("Commands must not read hardware"))
    monkeypatch.setattr(DeyeClient, "read", read)
    app.bot_data["inverter_monitor"] = monitor
    for _ in range(2):
        await app.process_update(make_update(app, "/inverter"))
    assert len(calls) == 2
    assert all(
        int(item["chat_id"]) == 123 and item["parse_mode"] == "HTML" for item in calls
    )
    assert all(translate("inverter.waiting") in item["text"] for item in calls)
    monitor.start.assert_not_called()
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["foreign", "group", "mismatch", "business"])
async def test_inverter_preserves_authorization(bot_app: Any, kind: str) -> None:
    app, calls, _ = bot_app
    update = make_update(
        app,
        "/inverter",
        789 if kind == "foreign" else 123,
        chat_type="group" if kind == "group" else "private",
        chat_id=456 if kind == "mismatch" else None,
    )
    if kind == "business":
        data = update.to_dict()
        data["business_message"] = data.pop("message")
        update = Update.de_json(data, app.bot)
    await app.process_update(update)
    assert all("Deye" not in item["text"] for item in calls)
    assert all(int(item["chat_id"]) in (123, 456) for item in calls)


@pytest.mark.asyncio
async def test_inverter_disabled_reports_configuration(bot_app: Any) -> None:
    app, calls, _ = bot_app
    await app.process_update(make_update(app, "/inverter"))
    assert calls[0]["text"] == translate("inverter.not_configured")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("yasno_state", "deye_state"),
    [
        ("current", "current"),
        ("current", "failed"),
        ("failed", "current"),
        ("finished", "disabled"),
        ("disabled", "stale"),
        ("disabled", "waiting"),
    ],
)
async def test_status_combines_only_relevant_cached_overview_lines(
    kyiv_zone: ZoneInfo,
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    yasno_state: str,
    deye_state: str,
) -> None:
    from datetime import timedelta
    from unittest.mock import AsyncMock, Mock, PropertyMock

    from app.bot.deye_monitor import InverterMonitor
    from app.bot.yasno_monitor import Monitor
    from app.inverter.deye_client import DeyeClient
    from app.inverter.deye_models import InverterSnapshot, decode_reading
    from app.schedules.yasno import YasnoClient
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    app, calls, _ = bot_app
    now = datetime(2026, 11, 16, 12, 40, tzinfo=kyiv_zone)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr("app.bot.handlers.datetime", clock)
    fetch = AsyncMock(side_effect=AssertionError("Overview must not fetch"))
    read = AsyncMock(side_effect=AssertionError("Overview must not read hardware"))
    monkeypatch.setattr(YasnoClient, "fetch", fetch)
    monkeypatch.setattr(DeyeClient, "read", read)
    expected = []
    if deye_state != "disabled":
        reading = None
        if deye_state != "waiting":
            registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
            registers.update({79: 5000, 184: 85, 194: 1})
            observed_at = now if deye_state == "current" else now - timedelta(hours=2)
            reading = decode_reading(registers, observed_at=observed_at)
        monitor = Mock(spec=InverterMonitor)
        type(monitor).status = PropertyMock(
            return_value=InverterSnapshot(
                reading,
                now,
                failed=deye_state == "failed",
                stale=deye_state != "current",
            )
        )
        app.bot_data["inverter_monitor"] = monitor
        lines = [translate("inverter.grid_unknown")]
        if deye_state == "current":
            lines = [
                f"⚡ {translate('inverter.grid_available')}",
                f"🏠 {translate('inverter.apartment.connected')}",
            ]
        if deye_state == "waiting":
            lines.extend(
                (translate("overview.soc_unknown"), translate("inverter.waiting"))
            )
        else:
            key = "inverter.soc" if deye_state == "current" else "overview.soc_stale"
            lines.append(translate(key).format(soc=85))
        if deye_state == "failed":
            lines.append(translate("inverter.failed"))
        if deye_state in ("failed", "stale"):
            lines.append(
                translate("inverter.last_measurement").format(time="16.11.2026 о 10:40")
            )
        expected.append("\n".join(lines))
    if yasno_state != "disabled":
        start = now - timedelta(hours=1)
        end = now.replace(hour=13, minute=0) if yasno_state != "finished" else now
        day = DaySchedule(now.date(), ScheduleStatus.APPLIES, (Interval(start, end),))
        days: tuple[DaySchedule, ...] = (day,)
        if yasno_state == "current":
            midnight = (now + timedelta(days=1)).replace(hour=0, minute=0)
            tomorrow = DaySchedule(
                midnight.date(),
                ScheduleStatus.APPLIES,
                (Interval(midnight, midnight + timedelta(hours=2)),),
            )
            days = (day, tomorrow)
        schedule = Mock(spec=Monitor)
        type(schedule).status = PropertyMock(
            return_value=StatusSnapshot(
                "2.1", days, now, now, failed=yasno_state == "failed"
            )
        )
        app.bot_data["schedule_monitor"] = schedule
        if yasno_state == "current":
            period = translate("schedule.period")
            outage_duration = " ".join(
                (
                    translate("schedule.hours").format(count=1),
                    translate("schedule.minutes").format(count=20),
                )
            )
            expected.append(
                "\n".join(
                    (
                        translate("overview.current.outage"),
                        period.format(
                            indent="",
                            icon="▪️",
                            start="11:40",
                            end="13:00",
                            duration=outage_duration,
                        ),
                        translate("overview.following.restoration"),
                        period.format(
                            indent="",
                            icon="💡",
                            start="13:00",
                            end="00:00",
                            duration=translate("schedule.hours").format(count=11),
                        ),
                    )
                )
            )
        elif yasno_state == "failed":
            expected.append(translate("status.check_failed"))
        else:
            expected.append(translate("overview.no_planned_event"))
    await app.process_update(make_update(app, "/status"))
    assert len(calls) == 1
    assert int(calls[0]["chat_id"]) == 123 and calls[0]["parse_mode"] == "HTML"
    assert calls[0]["text"] == "\n\n".join(expected)
    fetch.assert_not_awaited()
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("day_count", "minutes"), [(2, 15), (1, 5)])
async def test_power_schedule_sends_long_days_as_valid_ordered_html(
    kyiv_zone: ZoneInfo,
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    day_count: int,
    minutes: int,
) -> None:
    from datetime import timedelta
    from unittest.mock import Mock
    from xml.etree.ElementTree import fromstring

    from app.bot.yasno_formatting import format_intervals
    from app.bot.yasno_monitor import Monitor
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    app, calls, _ = bot_app
    now = datetime(2026, 11, 16, tzinfo=kyiv_zone)
    days = []
    for index in range(day_count):
        midnight = now + timedelta(days=index)
        spans = tuple(
            Interval(
                midnight + timedelta(minutes=offset),
                midnight + timedelta(minutes=offset + minutes),
            )
            for offset in range(0, 24 * 60, 2 * minutes)
        )
        days.append(DaySchedule(midnight.date(), ScheduleStatus.APPLIES, spans))
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr("app.bot.yasno_handlers.datetime", clock)
    monitor = Mock(spec=Monitor)
    monitor.status = StatusSnapshot("2<&1", tuple(days), now, now)
    app.bot_data["schedule_monitor"] = monitor

    await app.process_update(make_update(app, "/power_schedule"))

    assert len(calls) == 2
    intervals: list[str] = []
    for index, call in enumerate(calls):
        assert int(call["chat_id"]) == 123 and call["parse_mode"] == "HTML"
        root = fromstring(f"<message>{call['text']}</message>")
        rendered = "".join(root.itertext())
        assert 0 < len(rendered) <= 4096
        day = days[index] if day_count == 2 else days[0]
        assert day.day.strftime("%d.%m.%Y") in rendered
        intervals.extend(
            line for line in rendered.splitlines() if line.startswith("    ")
        )
    assert intervals == [
        row
        for day in days
        for row in format_intervals(day, source_zone=kyiv_zone).splitlines()
    ]


@pytest.mark.asyncio
async def test_power_schedule_without_yasno_reports_configuration(bot_app: Any) -> None:
    app, calls, _ = bot_app
    await app.process_update(make_update(app, "/power_schedule"))
    assert len(calls) == 1
    assert calls[0]["text"] == translate("schedule.not_configured")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bot_app",
    [
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            "Fictional Street",
            "7",
            Path("history.sqlite"),
            deye=DeyeConfig("inverter.example.invalid"),
        )
    ],
    indirect=True,
)
async def test_start_lists_both_configured_source_commands(bot_app: Any) -> None:
    app, calls, _ = bot_app
    await app.process_update(make_update(app, "/start"))
    assert len(calls) == 1
    assert translate("commands.start.power_schedule") in calls[0]["text"]
    assert translate("commands.start.inverter") in calls[0]["text"]


def _button_callback(
    app: Any,
    *,
    selection: str,
    case: str = "valid",
    message_id: int = 7,
) -> Update:
    query: dict[str, Any] = {
        "id": "fictional-selection",
        "from": {"id": 123, "is_bot": False, "first_name": "Owner"},
        "chat_instance": "fictional-chat",
        "data": selection,
        "message": {
            "message_id": message_id,
            "date": 1,
            "chat": {"id": 123, "type": "private"},
            "from": {"id": 999, "is_bot": True, "first_name": "Test"},
            "text": "Cached bot reply",
        },
    }
    if case == "foreign":
        query["from"]["id"] = 456  # Allowed user, wrong private chat.
    elif case == "unauthorized":
        query["from"]["id"] = 789
        query["message"]["chat"]["id"] = 789
    elif case == "group":
        query["message"]["chat"]["type"] = "group"
    elif case == "missing":
        del query["message"]
    elif case == "inaccessible":
        query["message"]["date"] = 0
    elif case == "business":
        query["message"]["business_connection_id"] = "fictional-business"
    elif case == "inline":
        query["inline_message_id"] = "fictional-inline"
    elif case == "wrong_bot":
        query["message"]["from"]["id"] = 998
    elif case == "unknown":
        query["data"] += ":extra"
    return Update.de_json({"update_id": 2, "callback_query": query}, app.bot)


@pytest.mark.asyncio
async def test_inverter_battery_button_uses_latest_poll(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from datetime import UTC, timedelta
    from unittest.mock import AsyncMock

    from app.bot.application import build_application
    from app.bot.deye_monitor import InverterMonitor
    from app.inverter.deye_client import DeyeClient, DeyeReadError
    from app.inverter.deye_models import DeyeFailure, Reading, decode_reading

    _, calls, _ = bot_app
    start = datetime(2026, 12, 5, 23, 42, 58, tzinfo=UTC)
    time_zone = ZoneInfo("Asia/Kolkata")
    elapsed = 0.0
    sleeping: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)

    def clock() -> datetime:
        return start + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        nonlocal elapsed
        if 60 <= elapsed < 90:
            raise DeyeReadError("Fictional timeout.", reason=DeyeFailure.TIMEOUT)
        observed = clock()
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190), 0)
        if elapsed >= 90:
            return decode_reading(registers, observed_at=observed)
        registers[10047] = 956
        pack_registers = {10042: 1245, 10047: 975, 10048: 1000, 10054: 3548, 10056: 0}
        if elapsed == 0:
            registers[10085] = 990
            pack_registers.update(
                {
                    10055: 3486,
                    10080: 1235,
                    10085: 990,
                    10086: 988,
                    10092: 3496,
                    10093: 3368,
                    10094: 21,
                }
            )
        else:
            pack_registers[10047] = 0
        elapsed += 3
        return decode_reading(
            registers,
            observed_at=observed,
            post_observation_seconds=3,
            battery_registers=pack_registers,
            battery_received_at=dict.fromkeys(pack_registers, clock()),
            soc_received_at=dict.fromkeys(registers, observed),
        )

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
            time_zone=time_zone,
            deye=DeyeConfig("inverter.example.invalid"),
        )
    )

    def measurement(value: str, unit: str = "cycles") -> str:
        return translate(f"inverter.batteries.{unit}").format(value=value)

    def pack(
        number: int, soc: str, soh: str, cycles: str, temp: str, spread: str
    ) -> str:
        return "\n".join(
            [
                translate("inverter.batteries.title").format(number=number),
                translate("inverter.batteries.percentages").format(soc=soc, soh=soh),
                translate("inverter.batteries.health").format(cycles=cycles, temp=temp),
                translate("inverter.batteries.spread").format(spread=spread),
            ]
        )

    async with app:
        await app.process_update(make_update(app, "/inverter"))
        [button] = calls[0]["reply_markup"]["inline_keyboard"][0]
        assert button["text"] == translate("inverter.batteries.button")
        assert calls[0]["text"].splitlines() == [
            translate("inverter.title"),
            translate("inverter.waiting"),
            translate("inverter.checked").format(
                time=translate("inverter.measurement.unavailable")
            ),
        ]

        async def tap() -> str:
            before, reads = len(calls), reader.await_count
            await app.process_update(
                _button_callback(app, selection=button["callback_data"], message_id=1)
            )
            ack, message = calls[before:]
            assert ack["callback_query_id"] == "fictional-selection"
            assert int(message["chat_id"]) == 123
            assert "message_id" not in message  # A separate send, not an edit.
            assert message["parse_mode"] == "HTML"
            assert reader.await_count == reads
            return str(message["text"])

        assert await tap() == translate("inverter.waiting")
        await app.start()
        try:
            assert await asyncio.wait_for(sleeping.get(), 1) == 27
            elapsed = 20  # The callback time differs from the observation time.
            first_stamp = translate("inverter.batteries.observed").format(
                time="06.12.2026 о 05:13"
            )
            percent, temp, mv = "percent", "celsius", "millivolts"
            assert await tap() == "\n\n".join(
                [
                    pack(
                        1,
                        measurement("97,5", percent),
                        measurement("100", percent),
                        measurement("0"),
                        measurement("24,5", temp),
                        measurement("62", mv),
                    ),
                    pack(
                        2,
                        measurement("99", percent),
                        measurement("98,8", percent),
                        measurement("21"),
                        measurement("23,5", temp),
                        measurement("128", mv),
                    ),
                    first_stamp,
                ]
            )

            elapsed = 30
            resume.release()
            assert await asyncio.wait_for(sleeping.get(), 1) == 27
            unavailable = translate("inverter.measurement.unavailable")
            elapsed = 45
            stamp = translate("inverter.batteries.observed").format(
                time="06.12.2026 о 05:13"
            )
            assert await tap() == "\n\n".join(
                [
                    pack(
                        1,
                        measurement("0", percent),
                        measurement("100", percent),
                        measurement("0"),
                        measurement("24,5", temp),
                        unavailable,
                    ),
                    pack(
                        2,
                        unavailable,
                        unavailable,
                        unavailable,
                        unavailable,
                        unavailable,
                    ),
                    stamp,
                ]
            )

            elapsed = 65
            assert await tap() == "\n".join([translate("inverter.stale"), stamp])
            resume.release()
            await asyncio.wait_for(sleeping.get(), 1)
            assert await tap() == "\n".join(
                [translate("inverter.failure.timeout"), stamp]
            )
            elapsed = 95
            resume.release()
            await asyncio.wait_for(sleeping.get(), 1)
            assert await tap() == "\n\n".join(
                pack(
                    number,
                    unavailable,
                    unavailable,
                    unavailable,
                    unavailable,
                    unavailable,
                )
                for number in (1, 2)
            )
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_inverter_battery_lookup_reports_unconfigured_deye(bot_app: Any) -> None:
    app, calls, _ = bot_app
    await app.process_update(make_update(app, "/inverter"))
    assert calls[0]["text"] == translate("inverter.not_configured")
    assert "reply_markup" not in calls[0]
    await app.process_update(_button_callback(app, selection="inverter:batteries"))
    assert calls[1]["callback_query_id"] == "fictional-selection"
    assert calls[2]["text"] == translate("inverter.not_configured")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bot_app", "time_zone"),
    [
        (config, config.time_zone)
        for config in (
            Config("123456:FICTIONAL_TOKEN", (123,)),
            Config(
                "123456:FICTIONAL_TOKEN", (123,), time_zone=ZoneInfo("America/Toronto")
            ),
        )
    ],
    indirect=["bot_app"],
)
async def test_power_stats_owner_can_switch_local_dates_using_cached_data(
    bot_app: Any,
    time_zone: ZoneInfo,
) -> None:
    from datetime import UTC, timedelta
    from unittest.mock import Mock

    from app.bot.deye_monitor import InverterMonitor
    from app.inverter.deye_history import DailyHistory, DailyStatistics, GridPeriod
    from app.inverter.deye_models import decode_reading

    app, calls, _ = bot_app
    monitor = Mock(spec=InverterMonitor)
    stamp = datetime(2026, 11, 17, 23, 57, 15, tzinfo=time_zone)
    checked = stamp.astimezone(UTC)
    counters = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    counters.update({84: 112, 76: 101, 70: 44, 71: 55})
    reading = decode_reading(counters, observed_at=checked)
    period = GridPeriod(checked - timedelta(minutes=30), checked, None)
    history = DailyHistory(time_zone=time_zone)
    assert history.record(reading, started_at=checked, final=False)
    today = stamp.replace(hour=0, minute=0, second=0) + timedelta(days=1)

    def statistics(*, yesterday: bool = False) -> DailyStatistics:
        return history.statistics(today, yesterday=yesterday, periods=(period,))

    monitor.statistics.side_effect = statistics
    app.bot_data["inverter_monitor"] = monitor

    await app.process_update(make_update(app, "/power_stats"))
    assert int(calls[0]["chat_id"]) == 123
    assert "18.11.2026" in calls[0]["text"]
    assert translate("inverter.stats.unavailable") in calls[0]["text"]
    assert {
        button["callback_data"]
        for button in calls[0]["reply_markup"]["inline_keyboard"][0]
    } == {
        "power_stats:today",
        "power_stats:yesterday",
    }
    await app.process_update(_button_callback(app, selection="power_stats:yesterday"))
    assert calls[1]["callback_query_id"] == "fictional-selection"
    assert int(calls[2]["chat_id"]) == 123 and calls[2]["message_id"] == 7
    assert translate("inverter.stats.partial") in calls[2]["text"]
    assert (
        translate("inverter.stats.checked").format(
            heading=translate("inverter.stats.title").format(date="17.11.2026"),
            time="23:57:15",
        )
        in calls[2]["text"]
    )
    assert translate("inverter.stats.load").format(energy="11,2") in calls[2]["text"]
    assert translate("inverter.stats.charge").format(energy="4,4") in calls[2]["text"]
    assert translate("inverter.stats.coverage") not in calls[2]["text"]

    await app.process_update(_button_callback(app, selection="power_stats:today"))
    assert calls[3]["callback_query_id"] == "fictional-selection"
    assert "18.11.2026" in calls[4]["text"]
    monitor.statistics.assert_any_call(yesterday=True)
    monitor.statistics.assert_called_with(yesterday=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "closing_succeeds", [True, False], ids=["closing-read", "fallback"]
)
async def test_power_stats_from_default_deye_through_application(
    bot_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    kyiv_zone: ZoneInfo,
    closing_succeeds: bool,
) -> None:
    import asyncio
    from datetime import time, timedelta
    from unittest.mock import AsyncMock

    from app.bot.application import build_application
    from app.bot.deye_monitor import InverterMonitor
    from app.inverter.deye_client import DeyeClient, DeyeReadError
    from app.inverter.deye_models import Reading, decode_reading

    _, calls, _ = bot_app
    day = datetime(2026, 12, 2, tzinfo=kyiv_zone)
    tomorrow = day + timedelta(days=1)
    start = day.replace(hour=7) if closing_succeeds else day.replace(hour=20, minute=15)
    elapsed = 0.0
    delay = 0.0
    sleeping: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)
    read_count = 0

    def clock() -> datetime:
        return start + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(delay)
        await resume.acquire()

    async def read() -> Reading:
        nonlocal elapsed, read_count
        read_count += 1
        current = clock()
        registers = dict.fromkeys((70, 71, 76, 79, 84, 169, 178, 183, 184, 190, 194), 0)
        if (
            not closing_succeeds
            and day.replace(hour=21, minute=15) < current < tomorrow
        ):
            raise DeyeReadError("Fictional closing read failure.")
        if current < tomorrow:
            local_time = current.time()
            present = not (
                time(13, 1) <= local_time < time(15, 20) or local_time >= time(23)
            )
            registers[79] = 5000 if present else 0
            registers.update({84: 58, 76: 61, 70: 15, 71: 14})
            if time(16) <= local_time < time(16, 1):
                registers[79] = 65535
            if local_time == time(23, 59):
                elapsed += 3
            elif local_time > time(23, 59):
                registers[84] = 62
            if not closing_succeeds:
                registers.update({84: 98, 76: 84, 70: 39, 71: 24})
        else:
            registers[79] = 5000 if current.time() >= time(2) else 0
        return decode_reading(registers, observed_at=clock())

    class _ControlledMonitor(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config, clock=clock, monotonic=lambda: elapsed, sleep=sleep, **kwargs
            )

    monkeypatch.setattr("app.bot.application.InverterMonitor", _ControlledMonitor)
    monkeypatch.setattr(DeyeClient, "read", AsyncMock(side_effect=read))
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            time_zone=kyiv_zone,
            deye=DeyeConfig("inverter.example.invalid"),
        )
    )

    async def advance_to(target: datetime) -> None:
        nonlocal elapsed, delay
        while clock() < target:
            elapsed += delay
            resume.release()
            delay = await asyncio.wait_for(sleeping.get(), 1)

    async def select_day(selection: str) -> Any:
        checked = read_count
        await app.process_update(
            _button_callback(app, selection=f"power_stats:{selection}")
        )
        assert read_count == checked
        assert calls[-1]["message_id"] == 7
        return calls[-1]

    async with app:
        await app.start()
        try:
            delay = await asyncio.wait_for(sleeping.get(), 1)
            if closing_succeeds:
                await advance_to(day.replace(hour=15, minute=40))
                await app.process_update(make_update(app, "/power_stats"))
                assert calls[-1]["text"].splitlines() == [
                    "📊 <b>Статистика за 02.12.2026</b>, станом на 15:40:00",
                    "🏠 Квартира — використання 5,8 кВт·год",
                    "⚡ Електромережа — витрата 6,1 кВт·год",
                    "🔋 Використання на заряджання: 1,5 кВт·год",
                    "🔋 Батареї — витрата 1,4 кВт·год",
                    "",
                    "<b>Наявність електромережі:</b>",
                    "💡 — 6 год 21 хв, ▪️ — 2 год 19 хв",
                    "<b>По годинам:</b>",
                    "💡 07:00–13:01 (6 год 1 хв)",
                    "▪️ 13:01–15:20 (2 год 19 хв)",
                    "💡 15:20–15:40 (20 хв)",
                ]
                await advance_to(tomorrow.replace(hour=2, second=30))
                yesterday = await select_day("yesterday")
                assert yesterday["text"].splitlines()[0].endswith("23:59:03")
                assert "🏠 Квартира — використання 5,8 кВт·год" in yesterday["text"]
                assert "Неповний підсумок" not in yesterday["text"]
                assert "💡 — 13 год 39 хв, ▪️ — 3 год 19 хв" in yesterday["text"]
                assert "❔ 15:59–16:01 (1 хв) · Стан невідомий" in yesterday["text"]
                assert "▪️ 23:00–00:00 (1 год)" in yesterday["text"]
                today = await select_day("today")
                assert "💡 — 0 хв, ▪️ — 2 год" in today["text"]
                assert "▪️ 00:00–02:00 (2 год)" in today["text"]
            else:
                await advance_to(day.replace(hour=21, minute=15))
                elapsed = (day.replace(hour=23, minute=59) - start).total_seconds()
                resume.release()
                delay = await asyncio.wait_for(sleeping.get(), 1)
                await advance_to(tomorrow)
                yesterday = await select_day("yesterday")
                assert yesterday["text"].splitlines() == [
                    "📊 <b>Статистика за 02.12.2026</b>, станом на 21:15:00",
                    "⚠️ <b>Неповний підсумок</b>",
                    "🏠 Квартира — використання 9,8 кВт·год",
                    "⚡ Електромережа — витрата 8,4 кВт·год",
                    "🔋 Використання на заряджання: 3,9 кВт·год",
                    "🔋 Батареї — витрата 2,4 кВт·год",
                    "",
                    "<b>Наявність електромережі:</b>",
                    "💡 — 1 год, ▪️ — 0 хв",
                    "<b>По годинам:</b>",
                    "💡 20:15–21:15 (1 год)",
                ]
            buttons = yesterday["reply_markup"]["inline_keyboard"][0]
            assert [
                (button["text"], button["callback_data"]) for button in buttons
            ] == [
                (translate("inverter.stats.today"), "power_stats:today"),
                (translate("inverter.stats.yesterday"), "power_stats:yesterday"),
            ]
        finally:
            await app.stop()

        await app.start()
        try:
            await asyncio.wait_for(sleeping.get(), 1)
            yesterday = await select_day("yesterday")
            assert yesterday["text"].splitlines() == [
                "📊 <b>Статистика за 02.12.2026</b>",
                "За цей день немає вимірювань",
            ]
        finally:
            await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "foreign",
        "unauthorized",
        "group",
        "missing",
        "inaccessible",
        "business",
        "inline",
        "wrong_bot",
        "unknown",
    ],
)
@pytest.mark.parametrize("selection", ["power_stats:yesterday", "inverter:batteries"])
async def test_deye_rejects_callbacks_without_disclosure(
    bot_app: Any, case: str, selection: str
) -> None:
    from unittest.mock import Mock

    from app.bot.deye_monitor import InverterMonitor

    app, calls, _ = bot_app
    monitor = Mock(spec=InverterMonitor)
    app.bot_data["inverter_monitor"] = monitor
    await app.process_update(_button_callback(app, selection=selection, case=case))
    assert calls == []
    monitor.statistics.assert_not_called()
