from datetime import UTC, datetime

from telegram import Chat, Message, Update, User

from app.bot.access import is_allowed


def test_private_sender_identity() -> None:
    user = User(123, "Example", False)
    message = Message(1, datetime.now(UTC), Chat(123, "private"), from_user=user)
    assert is_allowed(Update(1, message=message), (123,))
    assert not is_allowed(Update(1, message=message), (456,))
    assert not is_allowed(Update(1, edited_message=message), (123,))
