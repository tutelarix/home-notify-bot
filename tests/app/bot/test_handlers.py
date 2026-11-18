from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from telegram import Update
from telegram.error import TimedOut

from app.bot.yasno_status import StatusSnapshot
from app.core.config import Config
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
    bot_app: Any, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from dataclasses import replace
    from datetime import date, timedelta
    from unittest.mock import Mock, PropertyMock
    from zoneinfo import ZoneInfo

    from app.bot.yasno_monitor import Monitor
    from app.schedules.yasno import YasnoClient
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    app, calls, _ = bot_app
    kyiv = ZoneInfo("Europe/Kyiv")
    now = datetime(2026, 11, 16, 12, 40, tzinfo=kyiv)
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
        view = replace(view, days=(today, tomorrow), emergency=mode == "emergency")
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
        assert translate("schedule.stale") in text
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
@pytest.mark.parametrize(("day_count", "minutes"), [(2, 15), (1, 5)])
async def test_power_schedule_sends_long_days_as_valid_ordered_html(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch, day_count: int, minutes: int
) -> None:
    from datetime import timedelta
    from unittest.mock import Mock
    from xml.etree.ElementTree import fromstring
    from zoneinfo import ZoneInfo

    from app.bot.yasno_formatting import format_intervals
    from app.bot.yasno_monitor import Monitor
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    app, calls, _ = bot_app
    now = datetime(2026, 11, 16, tzinfo=ZoneInfo("Europe/Kyiv"))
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
        row for day in days for row in format_intervals(day).splitlines()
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
        )
    ],
    indirect=True,
)
async def test_start_lists_schedule_for_configured_address(bot_app: Any) -> None:
    app, calls, _ = bot_app
    await app.process_update(make_update(app, "/start"))
    assert len(calls) == 1
    assert translate("commands.start.power_schedule") in calls[0]["text"]
    assert translate("commands.start.inverter") not in calls[0]["text"]
