from typing import Any
from unittest.mock import Mock

import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from telegram import Update
from telegram.error import TimedOut
from test_handlers import make_update

from app.bot.application import run_bot
from app.core.config import Config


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
    update = make_update(app, "/test")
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
    outcomes.append(TimedOut("failed alert"))
    await app.process_update(make_update(app, "/unknown", 789))
    assert len(calls) == 2
    await app.process_update(make_update(app, "/test", 888))
    assert len(calls) == 2
    clock.return_value = 1300.0
    await app.process_update(make_update(app, "/test", 888))
    assert len(calls) == 4
    assert all(int(call["chat_id"]) in (123, 456) for call in calls)


def test_polling_options(monkeypatch: Any) -> None:
    application = Mock()
    monkeypatch.setattr(
        "app.bot.application.build_application", Mock(return_value=application)
    )
    run_bot(Config("123456:FAKE", (123,)))
    application.run_polling.assert_called_once_with(
        drop_pending_updates=True, allowed_updates=["message"], bootstrap_retries=0
    )


@pytest.mark.asyncio
async def test_alert_transport_failure_continues_remaining_recipients(
    bot_app: Any,
) -> None:
    app, calls, outcomes = bot_app
    outcomes.append(ValueError("FICTIONAL_SECRET"))
    await app.process_update(make_update(app, "/test", 789))
    assert len(calls) == 2
    assert all(int(call["chat_id"]) in (123, 456) for call in calls)


@pytest.mark.asyncio
async def test_access_check_unexpected_failure_cannot_run_command(
    bot_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, calls, _ = bot_app
    update = make_update(app, "/test")
    access_check = Mock(side_effect=ValueError("FICTIONAL_ACCESS_CHECK_FAILURE"))
    monkeypatch.setattr("app.bot.application.is_allowed", access_check)

    await app.process_update(update)

    access_check.assert_called_once_with(update, (123, 456))
    assert calls == []
