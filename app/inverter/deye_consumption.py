"""
Confirm sustained consumption and track warning attempts per channel and recipient.
"""

from dataclasses import dataclass, field
from typing import Literal

from app.inverter.deye_models import Reading

Channel = Literal["grid", "battery"]
_CONSECUTIVE_SAMPLES = 3
_CONFIRM_SECONDS = 60
_WARNING_INTERVAL_SECONDS = 1800
_LIMITS: dict[Channel, tuple[int, int]] = {"grid": (4500, 4200), "battery": (1000, 900)}


def _power(reading: Reading, channel: Channel) -> int:
    return reading.grid_power_w if channel == "grid" else reading.battery_power_w


@dataclass(frozen=True, slots=True)
class ConsumptionNotice:
    """
    Identify a warning candidate or confirmed normalization for one episode.
    """

    channel: Channel
    episode: int
    normalized_for: tuple[int, ...] = ()


@dataclass
class _ChannelState:
    episode: int = 0
    active: bool = False
    zone: Literal["high", "normal"] | None = None
    started: float = 0
    samples: int = 0
    last_attempt: dict[int, float] = field(default_factory=dict)
    attempted: set[int] = field(default_factory=set)
    pending_normalization: set[int] = field(default_factory=set)
    normalization_queued: bool = False


class ConsumptionPlanner:
    """
    Track confirmed high episodes and cooldowns within one monitor run.
    """

    def __init__(self, recipient_ids: tuple[int, ...]) -> None:
        """
        Start with independent state for each consumption channel.

        :param recipient_ids: Recipients eligible for consumption notices.
        """
        self._recipient_ids = recipient_ids
        self._channels: dict[Channel, _ChannelState] = {
            "grid": _ChannelState(),
            "battery": _ChannelState(),
        }

    def gap(self) -> None:
        """
        Discard pending confirmations while preserving episode and attempt state.
        """
        for state in self._channels.values():
            state.zone = None
            state.samples = 0

    def observe(
        self, reading: Reading, *, elapsed: float
    ) -> tuple[ConsumptionNotice, ...]:
        """
        Confirm high consumption or normal values from a successful sample.

        :param reading: Current validated Deye measurement.
        :param elapsed: Monotonic time at receipt.
        :return: Warning candidates and confirmed normalization notices.
        """
        notices = []
        for channel, state in self._channels.items():
            trigger, normal = _LIMITS[channel]
            power = _power(reading, channel)
            zone: Literal["high", "normal"] | None = (
                "high" if power > trigger else "normal" if power <= normal else None
            )
            if zone != state.zone:
                state.zone, state.started, state.samples = zone, elapsed, 0
            state.samples = min(state.samples + 1, _CONSECUTIVE_SAMPLES)
            if not self._confirmed(state, elapsed):
                continue
            if zone == "high":
                if not state.active:
                    state.active = True
                    state.episode += 1
                    state.pending_normalization.clear()
                    state.normalization_queued = False
                if any(
                    self._eligible(state, recipient, elapsed)
                    for recipient in self._recipient_ids
                ):
                    notices.append(ConsumptionNotice(channel, state.episode))
                continue
            if state.active:
                state.active = False
                state.pending_normalization.update(state.attempted)
                state.attempted.clear()
            if state.pending_normalization and not state.normalization_queued:
                state.normalization_queued = True
                notices.append(
                    ConsumptionNotice(
                        channel,
                        state.episode,
                        tuple(
                            recipient
                            for recipient in self._recipient_ids
                            if recipient in state.pending_normalization
                        ),
                    )
                )
        return tuple(notices)

    def warning_is_current(self, notice: ConsumptionNotice, *, elapsed: float) -> bool:
        """
        Recheck that a queued warning still describes the active confirmed episode.

        :param notice: Warning candidate to recheck.
        :param elapsed: Current monotonic time.
        :return: Whether the episode still warrants this warning.
        """
        state = self._channels[notice.channel]
        return (
            state.active
            and state.episode == notice.episode
            and state.zone == "high"
            and self._confirmed(state, elapsed)
        )

    def normalization_is_current(
        self, notice: ConsumptionNotice, *, sample_at: float
    ) -> bool:
        """
        Check whether fresh measurements still support a queued normalization.

        :param notice: Normalization decision to recheck.
        :param sample_at: Monotonic time of the latest successful reading.
        :return: Whether the same episode still has confirmed normal readings.
        """
        state = self._channels[notice.channel]
        return (
            state.episode == notice.episode
            and not state.active
            and state.zone == "normal"
            and self._confirmed(state, sample_at)
        )

    def claim_warning(
        self, notice: ConsumptionNotice, recipient: int, *, elapsed: float
    ) -> bool:
        """
        Consume a recipient's cooldown immediately before the first send attempt.

        :param notice: Current warning candidate.
        :param recipient: Recipient whose delivery is starting.
        :param elapsed: Monotonic attempt time.
        :return: Whether the delivery may start now.
        """
        state = self._channels[notice.channel]
        if not self.warning_is_current(notice, elapsed=elapsed) or not self._eligible(
            state, recipient, elapsed
        ):
            return False
        state.last_attempt[recipient] = elapsed
        state.attempted.add(recipient)
        return True

    def claim_normalization(
        self, notice: ConsumptionNotice, recipient: int, *, sample_at: float
    ) -> bool:
        """
        Consume a pending normalization immediately before its first send attempt.

        :param notice: Normalization queued for the episode.
        :param recipient: Recipient whose delivery is starting.
        :param sample_at: Monotonic time of the latest successful reading.
        :return: Whether a new delivery cycle may start for the recipient.
        """
        state = self._channels[notice.channel]
        if (
            recipient not in state.pending_normalization
            or not self.normalization_is_current(notice, sample_at=sample_at)
        ):
            return False
        state.pending_normalization.remove(recipient)
        return True

    def normalization_finished(self, notice: ConsumptionNotice) -> None:
        """
        Release the queue slot while retaining recipients without an attempt.

        :param notice: Normalization that was processed by the delivery worker.
        """
        state = self._channels[notice.channel]
        if state.episode == notice.episode:
            state.normalization_queued = False

    @staticmethod
    def _confirmed(state: _ChannelState, elapsed: float) -> bool:
        return (
            state.zone is not None
            and state.samples >= _CONSECUTIVE_SAMPLES
            and elapsed - state.started >= _CONFIRM_SECONDS
        )

    @staticmethod
    def _eligible(state: _ChannelState, recipient: int, elapsed: float) -> bool:
        previous = state.last_attempt.get(recipient)
        return previous is None or elapsed - previous >= _WARNING_INTERVAL_SECONDS
