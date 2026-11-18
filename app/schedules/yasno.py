"""
Acquire explicit address-resolved YASNO group evidence with bounded requests.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import httpx

from app.schedules.yasno_models import DaySchedule, decode_day

_BASE_URL = "https://app.yasno.ua/api/blackout-service/public/shutdowns"
_REQUEST_TIMEOUT_SECONDS = 10
_CYCLE_TIMEOUT_SECONDS = 30


class SourceError(Exception):
    """
    Carry only a safe failure category and optional retry delay.
    """

    def __init__(
        self,
        category: str,
        *,
        retry_after: float | None = None,
        status_code: int | None = None,
        resolved_group: str | None = None,
    ) -> None:
        """
        Initialize a source failure without retaining response content.

        :param category: Fixed diagnostic category.
        :param retry_after: Minimum delay requested by the source, in seconds.
        :param status_code: HTTP status when a response was received.
        :param resolved_group: Confirmed group if later acquisition failed.
        """
        super().__init__(category)
        self._resolved_group = resolved_group
        self._category = category
        self._status_code = status_code
        self._retry_after = retry_after

    @property
    def resolved_group(self) -> str | None:
        """
        Return address evidence established before a schedule failure.

        :return: Confirmed group key, or None if lookup did not complete.
        """
        return self._resolved_group

    @property
    def category(self) -> str:
        """
        Return the safe failure category.

        :return: Failure category.
        """
        return self._category

    @property
    def status_code(self) -> int | None:
        """
        Return the HTTP status when a response was received.

        :return: HTTP status code, or None if unavailable.
        """
        return self._status_code

    @property
    def retry_after(self) -> float | None:
        """
        Return the minimum retry delay requested by the source.

        :return: Delay in seconds, or None if unspecified.
        """
        return self._retry_after


@dataclass(frozen=True)
class Address:
    """
    Configure one Kyiv city household without permanent upstream IDs.
    """

    street: str
    house: str


@dataclass(frozen=True)
class Snapshot:
    """
    Separate retrieval time, source publication time and per-day validity.
    """

    group: str
    retrieved_at: datetime
    updated_at: datetime
    today: DaySchedule | None
    tomorrow: DaySchedule | None
    issues: tuple[str, ...]


def _unique(rows: object, name: str) -> dict[str, object]:
    if not isinstance(rows, list):
        raise TypeError("Invalid address response.")
    matches = [
        row for row in rows if isinstance(row, dict) and row.get("value") == name
    ]
    if len(matches) != 1:
        raise SourceError("address_missing" if not matches else "address_ambiguous")
    return matches[0]


def _decode_schedule_days(
    raw: dict[str, object], today: date, source_zone: ZoneInfo
) -> tuple[DaySchedule | None, DaySchedule | None, tuple[str, ...]]:
    days: list[DaySchedule | None] = []
    issues = []
    for name, expected in (
        ("today", today),
        ("tomorrow", today + timedelta(days=1)),
    ):
        try:
            days.append(decode_day(raw.get(name), expected, source_zone=source_zone))
        except ValueError:
            days.append(None)
            issues.append(name)
    return days[0], days[1], tuple(issues)


class YasnoClient:
    """
    Use an externally owned async HTTP client, including mocked transports.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        """
        Initialize the source adapter.

        :param client: HTTP client whose lifecycle belongs to the caller.
        """
        self._client = client

    async def _get(self, path: str, params: dict[str, object] | None = None) -> object:
        response = await self._client.get(
            _BASE_URL + path,
            params={key: str(value) for key, value in (params or {}).items()},
            timeout=_REQUEST_TIMEOUT_SECONDS,
            follow_redirects=False,
        )
        if response.status_code == 429:
            delay = None
            raw = response.headers.get("Retry-After", "")
            try:
                delay = max(0.0, float(raw))
            except ValueError:
                try:
                    delay = max(
                        0.0,
                        (
                            parsedate_to_datetime(raw) - datetime.now(UTC)
                        ).total_seconds(),
                    )
                except ValueError, TypeError, OverflowError:
                    pass
            raise SourceError("rate_limit", retry_after=delay, status_code=429)
        if response.status_code != 200:
            raise SourceError("http", status_code=response.status_code)
        return response.json()

    async def _resolve(self, address: Address) -> tuple[dict[str, object], str]:
        regions = await self._get("/addresses/v2/regions")
        try:
            region = _unique(regions, "Київ")
        except SourceError:
            raise SourceError("invalid_data") from None
        if region.get("hasCities") is not False:
            raise ValueError("Unexpected Kyiv geography.")
        dsos = region["dsos"]
        if not isinstance(dsos, list) or len(dsos) != 1:
            raise ValueError("Ambiguous Kyiv operator.")
        params = {"regionId": region["id"], "dsoId": dsos[0]["id"]}
        street = _unique(
            await self._get(
                "/addresses/v2/streets", dict(params, query=address.street)
            ),
            address.street,
        )
        params["streetId"] = street["id"]
        house = _unique(
            await self._get("/addresses/v2/houses", dict(params, query=address.house)),
            address.house,
        )
        params["houseId"] = house["id"]
        group_data = await self._get("/addresses/v2/group", params)
        if not isinstance(group_data, dict):
            raise TypeError("Invalid group.")
        group, subgroup = group_data["group"], group_data["subgroup"]
        if (
            type(group) is not int
            or type(subgroup) is not int
            or group <= 0
            or subgroup < 0
        ):
            raise ValueError("Invalid group identity.")
        return params, f"{group}.{subgroup}"

    async def resolve(self, address: Address) -> str:
        """
        Verify an exact Kyiv address and resolve its group without schedules.

        :param address: Exact street name and house number.
        :return: Current group key.
        :raises SourceError: If the address is missing, ambiguous or inaccessible.
        """
        try:
            async with asyncio.timeout(_CYCLE_TIMEOUT_SECONDS):
                _, group = await self._resolve(address)
                return group
        except SourceError:
            raise
        except httpx.HTTPError, TimeoutError:
            raise SourceError("network") from None
        except ValueError, KeyError, TypeError, IndexError, OverflowError:
            raise SourceError("invalid_data") from None

    async def fetch(
        self, address: Address, *, now: datetime, source_zone: ZoneInfo
    ) -> Snapshot:
        """
        Resolve the household and fetch evidence for its explicit group.

        :param address: Kyiv street and house as named by the source.
        :param now: Aware acquisition-start time used to identify a date rollover.
        :param source_zone: Zone of the upstream calendar and slot boundaries.
        :return: Group snapshot, retaining independent day validation issues.
        :raises SourceError: If resolution, transport or shared schema fails.
        """
        if now.tzinfo is None:
            raise SourceError("clock")
        key: str | None = None
        try:
            async with asyncio.timeout(_CYCLE_TIMEOUT_SECONDS):
                params, key = await self._resolve(address)
                payload = await self._get(
                    f"/regions/{params['regionId']}/dsos/{params['dsoId']}/planned-outages"
                )
                received = datetime.now(UTC).astimezone(source_zone).date()
                if not isinstance(payload, dict) or not isinstance(
                    payload.get(key), dict
                ):
                    raise TypeError("Selected group missing.")
                raw = payload[key]
                updated = datetime.fromisoformat(raw["updatedOn"])
                if updated.tzinfo is None:
                    raise ValueError("Invalid publication time.")
                updated = updated.astimezone(UTC)
                today = now.astimezone(source_zone).date()
                current, tomorrow, issues = _decode_schedule_days(
                    raw, today, source_zone
                )
                if received == today + timedelta(days=1):
                    # Keep both slots on one calendar, preferring an explicit current day.
                    new_current, new_tomorrow, new_issues = _decode_schedule_days(
                        raw, received, source_zone
                    )
                    if new_current is not None or (
                        current is None and new_tomorrow is not None
                    ):
                        current, tomorrow, issues = (
                            new_current,
                            new_tomorrow,
                            new_issues,
                        )
                return Snapshot(key, now, updated, current, tomorrow, issues)
        except SourceError as error:
            raise SourceError(
                error.category,
                retry_after=error.retry_after,
                status_code=error.status_code,
                resolved_group=key,
            ) from None
        except httpx.HTTPError, TimeoutError:
            raise SourceError("network", resolved_group=key) from None
        except ValueError, KeyError, TypeError, IndexError, OverflowError:
            raise SourceError("invalid_data", resolved_group=key) from None
