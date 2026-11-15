from typing import Any

import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from telegram import Update
from telegram.error import TimedOut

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
@pytest.mark.parametrize("user_id", [123, 456])
@pytest.mark.parametrize("command", ["start", "status", "test"])
async def test_commands(bot_app: Any, user_id: int, command: str) -> None:
    app, calls, _outcomes = bot_app
    await app.process_update(make_update(app, "/" + command, user_id))
    assert [int(call["chat_id"]) for call in calls] == (
        [123, 456, user_id] if command == "test" else [user_id]
    )
    if command != "test":
        assert calls[0]["text"] == translate("commands." + command)


@pytest.mark.asyncio
async def test_broadcast_failure_and_summary(bot_app: Any) -> None:
    app, calls, outcomes = bot_app
    outcomes.extend([TimedOut("fictional"), None, TimedOut("summary")])
    await app.process_update(make_update(app, "/test 789"))
    assert [int(call["chat_id"]) for call in calls] == [123, 456, 123]
    assert calls[-1]["text"] == translate("commands.test.summary").format(
        confirmed=1, unconfirmed=1
    )
