import logging

import httpx
import pytest

from app.schedules.check_address import check_address
from app.schedules.yasno import Address


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected",
    [
        ("valid", 0),
        ("missing", 2),
        ("house_missing", 2),
        ("ambiguous", 2),
        ("network", 3),
        ("rate_limit", 4),
        ("invalid", 3),
    ],
)
async def test_address_check_uses_lookup_only(
    mode: str, expected: int, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if mode == "network":
            raise httpx.ConnectError("FICTIONAL_SECRET", request=request)
        if mode == "rate_limit":
            return httpx.Response(429, headers={"Retry-After": "600"})
        if mode == "invalid":
            return httpx.Response(200, content=b"invalid")
        data: object
        if path.endswith("/regions"):
            data = [
                {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
            ]
        elif path.endswith("/streets"):
            street = {"value": "Fictional Street", "id": 5}
            data = (
                []
                if mode == "missing"
                else [street, street]
                if mode == "ambiguous"
                else [street]
            )
        elif path.endswith("/houses"):
            data = [] if mode == "house_missing" else [{"value": "7", "id": 8}]
        elif path.endswith("/group"):
            data = {"group": 2, "subgroup": 1}
        else:
            raise AssertionError("Address check must not fetch schedules")
        return httpx.Response(200, json=data)

    caplog.set_level(logging.INFO, logger="home_notify_bot.address_check")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await check_address(Address("Fictional Street", "7"), client) == expected
    assert "FICTIONAL_SECRET" not in caplog.text
    if mode == "valid":
        assert len(calls) == 4
        assert "address verified" in caplog.text
