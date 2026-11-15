import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from telegram.ext import Application
from telegram.request import HTTPXRequest

from app.bot.application import build_application
from app.core.config import Config


@pytest_asyncio.fixture(name="bot_app")
async def bot_app(
    monkeypatch: Any,
    request: pytest.FixtureRequest,
) -> AsyncIterator[
    tuple[Any, list[dict[str, Any]], dict[tuple[int, str], list[Exception | None]]]
]:
    """
    Provide an initialized application with mocked Telegram transport.

    :param monkeypatch: Pytest fixture used to replace HTTP transport.
    :param request: Optional configured recipient IDs supplied by the test.
    :yields: Application, captured parameters, and outcomes by recipient and text.
    """
    calls: list[dict[str, Any]] = []
    outcomes: dict[tuple[int, str], list[Exception | None]] = {}
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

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
            queue = outcomes.get((int(params["chat_id"]), params["text"]), [])
            outcome = queue.pop(0) if queue else None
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
        Config("123456:FICTIONAL_TOKEN", getattr(request, "param", (123, 456)))
    )
    async with app:
        yield app, calls, outcomes
