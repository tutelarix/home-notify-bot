import json
from collections.abc import AsyncIterator
from typing import Any

import pytest_asyncio
from telegram.ext import Application
from telegram.request import HTTPXRequest

from app.bot.application import build_application
from app.core.config import Config


@pytest_asyncio.fixture(name="bot_app")
async def bot_app(
    monkeypatch: Any,
) -> AsyncIterator[tuple[Any, list[dict[str, Any]], list[Exception | None]]]:
    """
    Provide an initialized application with mocked Telegram transport.

    :param monkeypatch: Pytest fixture used to replace HTTP transport.
    :yields: Application, captured send parameters, and queued send outcomes.
    """
    calls: list[dict[str, Any]] = []
    outcomes: list[Exception | None] = []

    async def _request(
        self: Any, url: str, method: str, request_data: Any = None, **kwargs: Any
    ) -> tuple[int, bytes]:
        if url.endswith("/getMe"):
            result = {
                "id": 999,
                "is_bot": True,
                "first_name": "Test",
                "username": "example_bot",
            }
        elif url.endswith("/sendMessage"):
            params = request_data.parameters
            calls.append(params)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome:
                raise outcome
            result = {
                "message_id": len(calls),
                "date": 1,
                "chat": {"id": int(params["chat_id"]), "type": "private"},
                "text": params["text"],
            }
        else:
            raise AssertionError("Unexpected transport request")
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", _request)
    app: Application[Any, Any, Any, Any, Any, Any] = build_application(
        Config("123456:FICTIONAL_TOKEN", (123, 456))
    )
    async with app:
        yield app, calls, outcomes
