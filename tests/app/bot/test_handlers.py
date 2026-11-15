from collections import Counter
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
        assert calls[0]["text"] == translate("commands." + command)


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
    text = translate("commands." + command)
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
