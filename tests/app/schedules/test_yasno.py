from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.schedules.yasno import Address, Snapshot, SourceError, YasnoClient
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus
from app.schedules.yasno_planner import Planner

_NOW = datetime(2026, 11, 16, 10, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(ScheduleStatus))
async def test_fetch_explicit_group(
    kyiv_zone: ZoneInfo, status: ScheduleStatus
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        path = request.url.path
        data: object
        if path.endswith("/regions"):
            data = [
                {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
            ]
        elif path.endswith("/streets"):
            data = [{"value": "Fictional Street", "id": 5}]
        elif path.endswith("/houses"):
            data = [{"value": "7", "id": 8}]
        elif path.endswith("/group"):
            data = {"group": 2, "subgroup": 1}
        else:
            data = {
                "2.1": {
                    "updatedOn": "2026-11-16T00:00:00+00:00",
                    "today": {
                        "date": "2026-11-16T00:00:00+02:00",
                        "status": status.value,
                        "slots": [{"start": 0, "end": 1440, "type": "NotPlanned"}]
                        if status is ScheduleStatus.APPLIES
                        else [],
                    },
                    "tomorrow": {
                        "date": "2026-11-17T00:00:00+02:00",
                        "status": "WaitingForSchedule",
                        "slots": [],
                    },
                }
            }
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        snapshot = await YasnoClient(client).fetch(
            Address("Fictional Street", "7"), now=_NOW, source_zone=kyiv_zone
        )
    assert snapshot.group == "2.1"
    assert snapshot.today is not None and snapshot.today.status is status
    assert snapshot.issues == ()
    assert len(calls) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("layout", "crossed"),
    [("previous_day", True), ("new_day", True), ("new_day", False)],
)
async def test_rollover_response_keeps_the_known_midnight_notification(
    kyiv_zone: ZoneInfo, monkeypatch: pytest.MonkeyPatch, layout: str, crossed: bool
) -> None:
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    initial = midnight - timedelta(minutes=40)
    requested = midnight - timedelta(seconds=1)
    received = midnight + timedelta(seconds=1) if crossed else requested
    end = midnight + timedelta(hours=1)
    following = midnight + timedelta(days=1)
    previous = DaySchedule(initial.date(), ScheduleStatus.NO_OUTAGES, ())
    current = DaySchedule(
        midnight.date(), ScheduleStatus.APPLIES, (Interval(midnight, end),)
    )
    previous_data: dict[str, object] = {
        "date": (midnight - timedelta(days=1)).isoformat(),
        "status": previous.status.value,
        "slots": [],
    }
    current_data = {
        "date": midnight.isoformat(),
        "status": current.status.value,
        "slots": [
            {"start": 0, "end": 60, "type": "Definite"},
            {"start": 60, "end": 1440, "type": "NotPlanned"},
        ],
    }
    following_data: dict[str, object] = {
        "date": following.isoformat(),
        "status": ScheduleStatus.WAITING.value,
        "slots": [],
    }
    responses = {
        "regions": [
            {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
        ],
        "streets": [{"value": "Fictional Street", "id": 5}],
        "houses": [{"value": "7", "id": 8}],
        "group": {"group": 2, "subgroup": 1},
        "planned-outages": {
            "2.1": {
                "updatedOn": received.isoformat(),
                "today": previous_data if layout == "previous_day" else current_data,
                "tomorrow": current_data
                if layout == "previous_day"
                else following_data,
            },
        },
    }
    clock = Mock(wraps=datetime)
    clock.now.return_value = received
    monkeypatch.setattr("app.schedules.yasno.datetime", clock)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=responses[request.url.path.rsplit("/", 1)[-1]])

    planner = Planner("fictional", source_zone=kyiv_zone)
    planner.update(
        Snapshot("2.1", initial, initial, previous, current, ()), now=initial
    )
    (before,) = planner.due(now=midnight - timedelta(minutes=30))
    assert before.key == "schedule.before"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        reply = await YasnoClient(client).fetch(
            Address("Fictional Street", "7"), now=requested, source_zone=kyiv_zone
        )
    assert reply.retrieved_at == requested
    if crossed:
        planner.reconcile(reply, now=received, elapsed=60)
        (notice,) = planner.due(now=received)
        assert (
            notice.key,
            notice.values["kind"],
            datetime.fromisoformat(notice.values["event"]),
        ) == (
            "schedule.at",
            "outage",
            midnight,
        )
        assert planner.due(now=received) == ()
        assert reply.today == (previous if layout == "previous_day" else current)
    else:
        assert reply.today is None and reply.tomorrow is None
        assert reply.issues == ("today", "tomorrow")


@pytest.mark.asyncio
async def test_updated_on_outside_utc_range_is_a_recoverable_source_error(
    kyiv_zone: ZoneInfo,
) -> None:
    versions = iter(("0001-01-01T00:00:00+02:00", "2026-11-16T10:00:00+02:00"))
    lookups = {
        "/regions": [
            {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
        ],
        "/streets": [{"value": "Fictional Street", "id": 5}],
        "/houses": [{"value": "7", "id": 8}],
        "/group": {"group": 2, "subgroup": 1},
    }

    def _respond(request: httpx.Request) -> httpx.Response:
        for suffix, payload in lookups.items():
            if request.url.path.endswith(suffix):
                return httpx.Response(200, json=payload)
        assert request.url.path.endswith("/planned-outages")
        return httpx.Response(
            200,
            json={
                "2.1": {
                    "updatedOn": next(versions),
                    "today": {
                        "date": "2026-11-16T00:00:00+02:00",
                        "status": ScheduleStatus.NO_OUTAGES.value,
                        "slots": [],
                    },
                    "tomorrow": {
                        "date": "2026-11-17T00:00:00+02:00",
                        "status": ScheduleStatus.WAITING.value,
                        "slots": [],
                    },
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_respond)) as client:
        source = YasnoClient(client)
        address = Address("Fictional Street", "7")
        with pytest.raises(SourceError) as caught:
            await source.fetch(address, now=_NOW, source_zone=kyiv_zone)
        snapshot = await source.fetch(address, now=_NOW, source_zone=kyiv_zone)

    assert caught.value.category == "invalid_data"
    assert caught.value.resolved_group == "2.1"
    assert snapshot.updated_at == datetime(2026, 11, 16, 8, tzinfo=UTC)
    assert snapshot.issues == ()


@pytest.mark.asyncio
async def test_rate_limit_is_not_retried(kyiv_zone: ZoneInfo) -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "900"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(SourceError) as caught:
            await YasnoClient(client).fetch(
                Address("Fictional Street", "7"), now=_NOW, source_zone=kyiv_zone
            )
    assert caught.value.retry_after == 900
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["oblast", "ambiguous", "invalid_json", "timeout", "http"]
)
async def test_invalid_source_does_not_produce_schedule(
    kyiv_zone: ZoneInfo, mode: str
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if mode == "timeout":
            raise httpx.ReadTimeout("FICTIONAL_SECRET", request=request)
        if mode == "http":
            return httpx.Response(503)
        if mode == "invalid_json":
            return httpx.Response(200, content=b"invalid")
        region = {
            "value": "Київська область" if mode == "oblast" else "Київ",
            "id": 99,
            "hasCities": False,
            "dsos": [{"id": 77}],
        }
        return httpx.Response(
            200, json=[region, region] if mode == "ambiguous" else [region]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(SourceError) as caught:
            await YasnoClient(client).fetch(
                Address("Fictional Street", "7"), now=_NOW, source_zone=kyiv_zone
            )
    assert "FICTIONAL_SECRET" not in str(caught.value)


@pytest.mark.asyncio
async def test_refresh_resolves_new_group_and_retains_partial_day_evidence(
    kyiv_zone: ZoneInfo,
) -> None:
    groups = iter((2, 3))
    selected = 0
    lookups = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal selected, lookups
        path = request.url.path
        data: object
        if path.endswith("/regions"):
            data = [
                {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
            ]
        elif path.endswith("/streets"):
            assert request.url.params["query"] == "Fictional Street"
            data = [{"value": "Fictional Street", "id": 5}]
        elif path.endswith("/houses"):
            assert request.url.params["streetId"] == "5"
            data = [{"value": "7", "id": 8}]
        elif path.endswith("/group"):
            lookups += 1
            selected = next(groups)
            data = {"group": selected, "subgroup": 1}
        else:
            data = {
                f"{selected}.1": {
                    "updatedOn": "2026-11-16T00:00:00+00:00",
                    "today": {
                        "date": "2026-11-16T00:00:00+02:00",
                        "status": "NoOutages",
                        "slots": [],
                    },
                    "tomorrow": {
                        "date": "2026-11-17T00:00:00+02:00",
                        "status": "Unknown",
                        "slots": [],
                    },
                },
                "1.1": {},
            }
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        source = YasnoClient(client)
        first = await source.fetch(
            Address("Fictional Street", "7"), now=_NOW, source_zone=kyiv_zone
        )
        second = await source.fetch(
            Address("Fictional Street", "7"), now=_NOW, source_zone=kyiv_zone
        )
    assert (first.group, second.group) == ("2.1", "3.1")
    assert lookups == 2
    assert second.today is not None
    assert second.today.status is ScheduleStatus.NO_OUTAGES
    assert second.tomorrow is None
    assert second.issues == ("tomorrow",)


@pytest.mark.asyncio
async def test_schedule_failure_preserves_confirmed_new_group(
    kyiv_zone: ZoneInfo,
) -> None:
    def _respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        data: object
        if path.endswith("/regions"):
            data = [
                {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
            ]
        elif path.endswith("/streets"):
            data = [{"value": "Fictional Street", "id": 5}]
        elif path.endswith("/houses"):
            data = [{"value": "7", "id": 8}]
        elif path.endswith("/group"):
            data = {"group": 3, "subgroup": 1}
        else:
            return httpx.Response(503)
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_respond)) as client:
        with pytest.raises(SourceError) as caught:
            await YasnoClient(client).fetch(
                Address("Fictional Street", "7"), now=_NOW, source_zone=kyiv_zone
            )
    assert caught.value.resolved_group == "3.1"
    assert caught.value.status_code == 503
