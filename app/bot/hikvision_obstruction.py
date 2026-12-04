"""
Track camera obstruction alerts using the recorder alarm journal.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

from app.hikvision.hikvision_client import HikvisionClient, HikvisionError
from app.hikvision.hikvision_models import (
    CameraEvent,
    ObstructionBoundary,
    ObstructionJournal,
    ObstructionMatch,
    ObstructionRecord,
    ObstructionRecovery,
)
from app.utils.logging import LOGGER_NAME

_RETRY_DELAYS_SECONDS = (2, 5, 15, 30)
_FOLLOW_UP_SECONDS = 5
_NEW_WARNING_GAP = timedelta(seconds=5)
_INITIAL_LOOKBACK = timedelta(minutes=2)
_MAX_LOOKBACK = timedelta(days=1)
_LAST_MICROSECOND_OF_SECOND = 999_999
_KYIV_RECORDER_ZONE = ZoneInfo("Europe/Kyiv")
_LOGGER = logging.getLogger(LOGGER_NAME)

_RecoverAlert = Callable[[ObstructionRecovery | None], None]


@dataclass
class _Alert:
    event: CameraEvent
    recover: _RecoverAlert
    recovery: ObstructionRecovery | None = None
    reported_until: datetime | None = None
    recovery_limit: datetime | None = None
    excluded_through: datetime | None = None

    def set_recovery(self, recovery: ObstructionRecovery | None) -> None:
        self.recovery = recovery
        if recovery is not None and (
            self.reported_until is None or self.reported_until < recovery.stopped_at
        ):
            self.reported_until = recovery.stopped_at
        self.recover(recovery)


@dataclass
class _Camera:
    latest: CameraEvent
    clock_at: datetime
    received_at: float
    received_wall_at: datetime
    triggered_at: datetime | None
    discovery_from: datetime
    next_read_at: float
    follow_up_at: float | None
    initial: _Alert | None
    search_started_at: float = 0.0
    continuation: ObstructionJournal | None = None
    alerts: dict[datetime, _Alert] = field(default_factory=dict)
    retry_step: int = 0
    lookback: timedelta = _INITIAL_LOOKBACK
    failed: bool = False
    initial_start: datetime | None = None
    awaiting_start: datetime | None = None
    excluded_through: datetime | None = None
    last_pruned_stop: datetime | None = None

    def pending(self) -> bool:
        return self.follow_up_at is not None or self.unresolved()

    def unresolved(self) -> bool:
        return (
            self.initial is not None
            or self.awaiting_start is not None
            or any(alert.recovery is None for alert in self.alerts.values())
        )

    def recorder_now(self, now: float, wall: datetime) -> datetime:
        elapsed = max(
            timedelta(seconds=now - self.received_at), wall - self.received_wall_at
        )
        return self.clock_at + elapsed

    def search_from(self) -> datetime:
        lookback_start = self.discovery_from - self.lookback
        return min(
            (
                stamp
                for stamp, alert in self.alerts.items()
                if stamp < lookback_start
                and (
                    alert.recovery is None
                    or (
                        alert.reported_until is not None
                        and alert.reported_until >= lookback_start
                    )
                )
            ),
            default=lookback_start,
        )

    def latest_confirmed_stop(
        self, *, before: datetime | None = None
    ) -> datetime | None:
        latest = self.last_pruned_stop
        if before is not None and latest is not None and latest >= before:
            latest = None
        for alert in self.alerts.values():
            if alert.recovery is not None:
                stop = alert.recovery.stopped_at
                if before is None or stop < before:
                    latest = max(latest or stop, stop)
        return latest

    def prune_alerts(self) -> None:
        search_from = self.search_from()
        expired = []
        for stamp, alert in self.alerts.items():
            if (
                alert.recovery is not None
                and alert.reported_until is not None
                and alert.reported_until < search_from
            ):
                expired.append(stamp)
                stop = alert.recovery.stopped_at
                self.last_pruned_stop = max(self.last_pruned_stop or stop, stop)
        for stamp in expired:
            del self.alerts[stamp]


def _recorder_zone(event: CameraEvent) -> tzinfo:
    # Use the known recorder zone when its offset agrees with the stream.
    if (
        event.occurred_at.utcoffset()
        == event.occurred_at.astimezone(_KYIV_RECORDER_ZONE).utcoffset()
    ):
        return _KYIV_RECORDER_ZONE
    return event.occurred_at.tzinfo or UTC


class HikvisionObstructions:
    """
    Open the first alert on the stream and reconcile episodes from journal records.
    """

    def __init__(
        self,
        client: HikvisionClient,
        open_alert: Callable[[CameraEvent], _RecoverAlert],
    ) -> None:
        self._client = client
        self._open_alert = open_alert
        self._cameras: dict[int, _Camera] = {}
        self._changed = asyncio.Event()

    def observe(self, event: CameraEvent) -> None:
        """
        Open a warning when eligible and wake the camera's shared journal check.

        :param event: Active obstruction received from the recorder stream.
        """
        now = asyncio.get_running_loop().time()
        wall = datetime.now(UTC)
        stamp = event.occurred_at.astimezone(UTC)
        camera = self._cameras.get(event.channel_id)
        if camera is None:
            self._cameras[event.channel_id] = _Camera(
                latest=event,
                clock_at=stamp,
                received_at=now,
                received_wall_at=wall,
                triggered_at=None,
                discovery_from=stamp,
                next_read_at=now,
                follow_up_at=now + _FOLLOW_UP_SECONDS,
                initial=_Alert(event, self._open_alert(event)),
            )
            self._changed.set()
            return

        start_after: datetime | None = None
        if stamp >= camera.latest.occurred_at:
            camera.latest = event
            if not camera.unresolved():
                last_stop = camera.latest_confirmed_stop()
                if last_stop is not None and stamp - last_stop > _NEW_WARNING_GAP:
                    start_after = last_stop
        if stamp >= camera.recorder_now(now, wall):
            camera.clock_at = stamp
            camera.received_at = now
            camera.received_wall_at = wall
        if not camera.pending():
            trigger = camera.latest.occurred_at.astimezone(UTC)
            camera.triggered_at = None if start_after is not None else trigger
            camera.discovery_from = max(camera.discovery_from, trigger)
            camera.lookback = _INITIAL_LOOKBACK
            camera.prune_alerts()
            camera.next_read_at = now
            camera.retry_step = 0
        if start_after is not None:
            camera.initial = _Alert(
                event, self._open_alert(event), excluded_through=start_after
            )
            camera.next_read_at = now
        camera.follow_up_at = now + _FOLLOW_UP_SECONDS
        camera.next_read_at = min(camera.next_read_at, camera.follow_up_at)
        self._changed.set()

    async def run(self) -> None:
        """
        Service due cameras until cancelled, with one search per camera.
        """
        loop = asyncio.get_running_loop()
        while True:
            self._changed.clear()
            camera = min(
                (camera for camera in self._cameras.values() if camera.pending()),
                key=lambda camera: camera.next_read_at,
                default=None,
            )
            if camera is None:
                await self._changed.wait()
                continue
            delay = camera.next_read_at - loop.time()
            if delay > 0:
                try:
                    async with asyncio.timeout(delay):
                        await self._changed.wait()
                except TimeoutError:
                    pass
                continue
            await self._read(camera)
            await asyncio.sleep(0)

    async def _read(self, camera: _Camera) -> None:
        loop = asyncio.get_running_loop()
        previous = camera.continuation
        cursor = previous.next_cursor if previous is not None else None
        try:
            if cursor is not None:
                start, end, zone = cursor.start, cursor.end, cursor.zone
                journal = await self._client.obstruction_journal(
                    start, end, zone=zone, previous=previous
                )
            else:
                camera.search_started_at = loop.time()
                start = camera.search_from()
                end = camera.recorder_now(
                    camera.search_started_at, datetime.now(UTC)
                ).replace(microsecond=_LAST_MICROSECOND_OF_SECOND)
                zone = _recorder_zone(camera.latest)
                journal = await self._client.obstruction_journal(start, end, zone=zone)
        except HikvisionError, OverflowError, ValueError:
            camera.continuation = None
            if not camera.failed:
                _LOGGER.warning("Hikvision obstruction journal unavailable.")
            camera.failed = True
        else:
            camera.failed = False
            camera.continuation = journal if journal.next_cursor is not None else None
            if camera.continuation is not None:
                camera.next_read_at = loop.time()
                return
            usable = self._reconcile(camera, journal, start, end, zone)
            if camera.latest.occurred_at > end:
                camera.next_read_at = loop.time()
                return
            if usable and camera.follow_up_at is not None and not camera.unresolved():
                camera.next_read_at = camera.follow_up_at
                return

        camera.next_read_at = loop.time() + _RETRY_DELAYS_SECONDS[camera.retry_step]
        if (
            camera.follow_up_at is not None
            and camera.search_started_at < camera.follow_up_at
        ):
            camera.next_read_at = min(camera.next_read_at, camera.follow_up_at)
        camera.retry_step = min(camera.retry_step + 1, len(_RETRY_DELAYS_SECONDS) - 1)

    def _reconcile(
        self,
        camera: _Camera,
        journal: ObstructionJournal,
        start: datetime,
        end: datetime,
        zone: tzinfo,
    ) -> bool:
        channel = camera.latest.channel_id
        rows = tuple(
            record
            for record in journal.records
            if record.channel_id == channel
            and (record.occurred_at is None or start <= record.occurred_at <= end)
        )
        if any(
            record.occurred_at is None and not record.possible_times for record in rows
        ):
            return False
        visible_starts = {
            record.occurred_at
            for record in rows
            if record.boundary is ObstructionBoundary.START
            and record.occurred_at is not None
        }
        # An omitted start can still separate two episodes. Require a visible
        # start to report recovery, but do not pair its stop with an older start.
        known_starts = camera.alerts.keys() | {
            stamp
            for stamp in (camera.initial_start, camera.awaiting_start)
            if stamp is not None
        }
        missing_starts = tuple(
            ObstructionRecord(channel, stamp, ObstructionBoundary.START)
            for stamp in known_starts - visible_starts
            if start <= stamp <= end
        )
        journal = ObstructionJournal(rows + missing_starts)
        starts = sorted(visible_starts)
        reserved = self._match_initial(camera, journal, start, end, visible_starts)
        trigger_match = self._match_trigger(camera, journal, start, end)
        if trigger_match is not None and trigger_match.started_at not in visible_starts:
            trigger_match = None
        # A lone start before a new trigger can belong to an older episode
        # whose stop has not appeared in the journal yet.
        trigger_start = (
            trigger_match.started_at
            if trigger_match is not None
            and trigger_match.recovery is not None
            and (
                camera.initial is None
                or trigger_match.recovery.stopped_at < camera.initial.event.occurred_at
            )
            else None
        )
        if reserved is None and camera.initial is not None:
            raw = camera.initial.event.occurred_at
            if not any(stamp <= raw for stamp in starts) and any(
                record.boundary is ObstructionBoundary.STOP
                and record.occurred_at is not None
                and record.occurred_at >= raw
                for record in rows
            ):
                # A stop without its preceding start can be just outside the window.
                camera.lookback = min(camera.lookback * 2, _MAX_LOOKBACK)

        self._correct_initial_binding(camera, journal, start, end, visible_starts)
        corrected_starts: set[datetime] = set()
        for stamp, alert in camera.alerts.items():
            if start <= stamp <= end:
                # The journal can reveal a later start after an earlier read
                # has already withdrawn the recovery that overlapped it.
                reported_until = alert.reported_until
                if reported_until is not None and reported_until <= end:
                    corrected_starts.update(
                        newer for newer in starts if stamp < newer <= reported_until
                    )
                self._update_alert(
                    alert,
                    journal,
                    stamp,
                    starts,
                    end,
                    opening_visible=stamp in visible_starts,
                )

        initial_through = camera.initial.event.occurred_at if camera.initial else None
        if initial_through is not None and not initial_through.microsecond:
            known = camera.initial_start
            initial_through = (
                known
                if known is not None and known.replace(microsecond=0) == initial_through
                else initial_through.replace(microsecond=_LAST_MICROSECOND_OF_SECOND)
            )
        for stamp in starts:
            if (
                (
                    stamp < camera.discovery_from
                    and stamp != trigger_start
                    and stamp not in corrected_starts
                )
                or stamp == reserved
                or stamp in camera.alerts
                or (
                    initial_through is not None
                    and stamp <= initial_through
                    and stamp != trigger_start
                )
            ):
                continue
            event = replace(camera.latest, occurred_at=stamp.astimezone(zone))
            match = journal.match(
                event, allow_unclosed_predecessor=True, exact_start=True
            )
            if match is None or match.started_at != stamp:
                continue
            alert = _Alert(event, self._open_alert(event))
            camera.alerts[stamp] = alert
            if match.recovery is not None:
                alert.set_recovery(match.recovery)

        if trigger_match is not None:
            stamp = trigger_match.started_at
            camera.awaiting_start = (
                stamp
                if trigger_match.recovery is None
                and stamp < camera.discovery_from
                and stamp not in camera.alerts
                else None
            )
        elif camera.awaiting_start in camera.alerts:
            camera.awaiting_start = None
        if (
            camera.follow_up_at is not None
            and camera.search_started_at >= camera.follow_up_at
        ):
            camera.follow_up_at = None
        return True

    @staticmethod
    def _latest_earlier_stop(
        journal: ObstructionJournal, before: datetime, known: datetime | None
    ) -> datetime | None:
        # Keep observed stops before a stream signal even if a later read omits them.
        return max(
            (
                record.occurred_at
                for record in journal.records
                if record.boundary is ObstructionBoundary.STOP
                and record.occurred_at is not None
                and record.occurred_at < before
                and (known is None or known < record.occurred_at)
            ),
            default=known,
        )

    def _match_trigger(
        self,
        camera: _Camera,
        journal: ObstructionJournal,
        start: datetime,
        end: datetime,
    ) -> ObstructionMatch | None:
        trigger = camera.triggered_at
        if trigger is None or not start <= trigger <= end:
            return None
        camera.excluded_through = self._latest_earlier_stop(
            journal, trigger, camera.excluded_through
        )
        waiting = camera.awaiting_start
        cutoff = camera.excluded_through
        if cutoff is not None and waiting is not None and waiting <= cutoff:
            camera.awaiting_start = waiting = None
        match = self._match_observed_start(
            journal, replace(camera.latest, occurred_at=trigger), waiting
        )
        if cutoff is not None and match is not None and match.started_at <= cutoff:
            return None
        # A snapshot that omits a start cannot replace it with an older one.
        return (
            match
            if waiting is None or (match and match.started_at >= waiting)
            else None
        )

    def _match_initial(
        self,
        camera: _Camera,
        journal: ObstructionJournal,
        start: datetime,
        end: datetime,
        visible_starts: set[datetime],
    ) -> datetime | None:
        initial = camera.initial
        if initial is None or not start <= initial.event.occurred_at <= end:
            return None
        opened_at = initial.event.occurred_at
        # The earlier search can confirm a stop after this warning was sent.
        known_stop = max(
            (
                stop
                for stop in (
                    initial.excluded_through,
                    camera.excluded_through,
                    camera.latest_confirmed_stop(before=opened_at),
                )
                if stop is not None and stop < opened_at
            ),
            default=None,
        )
        cutoff = self._latest_earlier_stop(journal, opened_at, known_stop)
        initial.excluded_through = cutoff
        known = camera.initial_start
        if known is not None and cutoff is not None and known <= cutoff:
            camera.initial_start = known = None
        match = self._match_observed_start(journal, initial.event, known)
        if (
            match is None
            or match.started_at not in visible_starts
            or match.started_at in camera.alerts
            or (cutoff is not None and match.started_at <= cutoff)
            or (known is not None and match.started_at < known)
        ):
            return known
        if match.recovery is not None:
            camera.initial = None
            camera.initial_start = None
            camera.alerts[match.started_at] = initial
        else:
            camera.initial_start = match.started_at
        return match.started_at

    @staticmethod
    def _match_observed_start(
        journal: ObstructionJournal, event: CameraEvent, known: datetime | None
    ) -> ObstructionMatch | None:
        match = journal.match(
            event, allow_later_active=True, allow_unclosed_predecessor=True
        )
        if (
            known is None
            or event.occurred_at.microsecond
            or (match is not None and match.started_at <= event.occurred_at)
        ):
            return match
        # A rounded signal can overlap a later start in the same second.
        earlier = journal.match(
            replace(event, occurred_at=known),
            allow_unclosed_predecessor=True,
            exact_start=True,
        )
        if earlier is not None and (
            earlier.recovery is None or earlier.recovery.stopped_at >= event.occurred_at
        ):
            return earlier
        return match

    @staticmethod
    def _correct_initial_binding(
        camera: _Camera,
        journal: ObstructionJournal,
        start: datetime,
        end: datetime,
        visible_starts: set[datetime],
    ) -> None:
        for stamp, alert in camera.alerts.items():
            # Only a stream-created warning can belong to an earlier journal start.
            if not start <= stamp < alert.event.occurred_at <= end:
                continue
            match = journal.match(
                alert.event, allow_later_active=True, allow_unclosed_predecessor=True
            )
            if (
                match is not None
                and stamp < match.started_at
                and match.started_at in visible_starts
                and match.started_at not in camera.alerts
            ):
                del camera.alerts[stamp]
                alert.recovery_limit = None
                camera.alerts[match.started_at] = alert
                return

    @staticmethod
    def _update_alert(
        alert: _Alert,
        journal: ObstructionJournal,
        stamp: datetime,
        starts: list[datetime],
        end: datetime,
        *,
        opening_visible: bool,
    ) -> None:
        match = journal.match(
            replace(alert.event, occurred_at=stamp),
            allow_unclosed_predecessor=True,
            exact_start=True,
        )
        recovery = (
            match.recovery if match is not None and match.started_at == stamp else None
        )
        previous = alert.recovery
        if previous is not None and previous.started_at == stamp:
            if previous.stopped_at > end or (
                not journal.conflicts_with_recovery(alert.event.channel_id, previous)
                and not any(stamp < newer <= previous.stopped_at for newer in starts)
            ):
                return
            # A missing competing stop cannot make a disputed later stop valid again.
            alert.recovery_limit = min(
                (
                    row.occurred_at
                    for row in journal.records
                    if row.boundary is ObstructionBoundary.STOP
                    and row.occurred_at is not None
                    and stamp <= row.occurred_at < previous.stopped_at
                    and (
                        alert.recovery_limit is None
                        or row.occurred_at < alert.recovery_limit
                    )
                ),
                default=alert.recovery_limit,
            )
        if recovery is not None and (
            not opening_visible
            or recovery.stopped_at < alert.event.occurred_at
            or (
                alert.recovery_limit is not None
                and recovery.stopped_at > alert.recovery_limit
            )
        ):
            recovery = None
        if recovery != previous:
            alert.set_recovery(recovery)
