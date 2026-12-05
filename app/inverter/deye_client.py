"""
Read local Deye holding registers with bounded, serialized I/O.
"""

import asyncio
import time
from collections import deque
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from struct import iter_unpack

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException
from pymodbus.pdu import ExceptionResponse, ModbusPDU
from pymodbus.pdu.register_message import ReadHoldingRegistersResponse

from app.inverter.deye_models import (
    AC_VOLTAGE_REGISTERS,
    BATTERY_DETAIL_BLOCKS,
    BATTERY_DETAIL_FALLBACK_REGISTERS,
    BATTERY_ESTIMATE_REGISTERS,
    BATTERY_SOC_REGISTERS,
    FAULT_WORD_REGISTERS,
    DeyeFailure,
    DeyeMeasurementError,
    Reading,
    decode_reading,
)

_READ_TIMEOUT_SECONDS = 5
_OPTIONAL_READ_TIMEOUT_SECONDS = 0.5
_READ_DEADLINE_RESERVE_SECONDS = 0.1
_HOLDING_REGISTER_FUNCTION = 3
_EXCEPTION_FUNCTION_FLAG = 0x80
_ILLEGAL_DATA_ADDRESS = 0x02
_ILLEGAL_DATA_VALUE = 0x03
_REGISTER_BYTES = 2
_REGISTER_MAX = 65535
_READ_BLOCKS = ((70, 15), (169, 26))
_OPTIONAL_READ_BLOCKS = (
    *(
        (address, 1)
        for address in (
            BATTERY_SOC_REGISTERS + AC_VOLTAGE_REGISTERS + BATTERY_ESTIMATE_REGISTERS
        )
    ),
    (FAULT_WORD_REGISTERS[0], len(FAULT_WORD_REGISTERS)),
    *BATTERY_DETAIL_BLOCKS,
)


class DeyeReadError(Exception):
    """
    Report acquisition failure without exposing endpoint or transport details.
    """

    def __init__(self, message: str, *, reason: DeyeFailure | None = None) -> None:
        """
        Attach a safe category when the acquisition failure is identifiable.

        :param message: Fixed internal description of the failure.
        :param reason: Optional category for user-facing diagnostics.
        """
        super().__init__(message)
        self._reason = reason

    @property
    def reason(self) -> DeyeFailure | None:
        """
        Expose the category independently of the internal message.

        :return: The known category, or None when the cause is uncertain.
        """
        return self._reason


class _UnsupportedRegisterRange(DeyeReadError):
    """
    Identify a range refusal for which single-register reads may still work.
    """


class _ValidatedHoldingRegistersResponse(ReadHoldingRegistersResponse):
    """
    Validate the byte count in a complete function 3 response.
    """

    def x_decode(self, data: bytes) -> None:
        """
        Decode complete 16-bit register values after checking the byte count.

        :param data: Declared byte count followed by the actual register payload.
        """
        payload = data[1:]
        if not data or data[0] != len(payload) or len(payload) % _REGISTER_BYTES:
            # An empty register list makes the read fail its expected block size.
            self.registers = []
            return
        self.registers = [value for (value,) in iter_unpack(">H", payload)]

    # Earlier PyModbus 3.x decoders call decode for the same response bytes.
    decode = x_decode


class DeyeClient:
    """
    Expose only holding-register reads and resource cleanup.
    """

    def __init__(
        self,
        host: str,
        *,
        port: int,
        unit_id: int,
        client: AsyncModbusTcpClient | None = None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        Configure a reader without initiating any connection.

        :param host: Validated hostname or IP address of the logger.
        :param port: Validated Modbus TCP port.
        :param unit_id: Validated Modbus unit ID.
        :param client: Optional injected Modbus transport for offline tests.
        :param clock: Observation clock, defaulting to aware UTC time.
        :param monotonic: Clock for measuring elapsed time after the required reads.
        """
        self._host = host
        self._port = port
        self._unit_id = unit_id
        self._client = client
        if client is not None:
            client.register(_ValidatedHoldingRegistersResponse)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic
        self._lock = asyncio.Lock()

    async def read(self) -> Reading:
        """
        Read and decode one observation within a single acquisition budget.

        :return: Evidence stamped when the required blocks arrive.
        :raises DeyeReadError: If required evidence cannot be acquired or decoded.
        :raises asyncio.CancelledError: If acquisition is cancelled.
        """
        async with self._lock:
            try:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _READ_TIMEOUT_SECONDS
                async with asyncio.timeout_at(deadline):
                    if self._client is None:
                        self._client = AsyncModbusTcpClient(
                            self._host,
                            port=self._port,
                            timeout=_READ_TIMEOUT_SECONDS,
                            retries=0,
                            reconnect_delay=0,
                        )
                        self._client.register(_ValidatedHoldingRegistersResponse)
                    client = self._client
                    if not client.connected and not await client.connect():
                        raise DeyeReadError(
                            "Deye connection failed.", reason=DeyeFailure.CONNECTION
                        )
                    registers: dict[int, int] = {}
                    for address, count in _READ_BLOCKS:
                        block = await self._read_block(client, address, count)
                        registers.update(enumerate(block, start=address))
                    observed_at = self._clock()
                    core_received_at = self._monotonic()
                    battery_registers: dict[int, int] = {}
                    battery_received_at: dict[int, datetime] = {}
                    soc_received_at: dict[int, datetime] = {}
                    pending = deque(
                        (address, count, (address, count) in BATTERY_DETAIL_BLOCKS)
                        for address, count in _OPTIONAL_READ_BLOCKS
                    )
                    fallback_by_pack: list[tuple[int, ...]] = []
                    while pending or fallback_by_pack:
                        if not pending:
                            # Give each pack a turn at each field while time remains.
                            pending.extend(
                                (register, 1, True)
                                for same_field in zip(*fallback_by_pack, strict=True)
                                for register in same_field
                            )
                            fallback_by_pack.clear()
                        address, count, is_pack_read = pending.popleft()
                        now = loop.time()
                        optional_deadline = min(
                            now + _OPTIONAL_READ_TIMEOUT_SECONDS,
                            deadline - _READ_DEADLINE_RESERVE_SECONDS,
                        )
                        if not client.connected or optional_deadline <= now:
                            break
                        try:
                            async with asyncio.timeout_at(optional_deadline):
                                block = await self._read_block(client, address, count)
                        except _UnsupportedRegisterRange:
                            # Try the other pack's usual read before filling gaps.
                            fallback = BATTERY_DETAIL_FALLBACK_REGISTERS.get(
                                (address, count)
                            )
                            if fallback is not None:
                                fallback_by_pack.append(fallback)
                            continue
                        except DeyeReadError, ModbusException, OSError, ValueError:
                            # Keep the core sample if any optional block fails.
                            continue
                        if is_pack_read:
                            received_at = self._clock()
                            battery_registers.update(enumerate(block, start=address))
                            battery_received_at.update(
                                dict.fromkeys(
                                    range(address, address + count), received_at
                                )
                            )
                        else:
                            if address in BATTERY_SOC_REGISTERS:
                                soc_received_at[address] = self._clock()
                            registers.update(enumerate(block, start=address))
                    post_observation_seconds = self._monotonic() - core_received_at
                    try:
                        return decode_reading(
                            registers,
                            observed_at=observed_at,
                            post_observation_seconds=post_observation_seconds,
                            battery_registers=battery_registers,
                            battery_received_at=battery_received_at,
                            soc_received_at=soc_received_at,
                        )
                    except DeyeMeasurementError:
                        raise DeyeReadError(
                            "Invalid Deye register measurements.",
                            reason=DeyeFailure.RESPONSE,
                        ) from None
            except asyncio.CancelledError:
                if self._client is not None:
                    self._client.close()
                raise
            except (
                DeyeReadError,
                ModbusException,
                OSError,
                TimeoutError,
                ValueError,
            ) as error:
                if self._client is not None:
                    self._client.close()
                if isinstance(error, DeyeReadError):
                    raise
                reason = (
                    DeyeFailure.TIMEOUT if isinstance(error, TimeoutError) else None
                )
                raise DeyeReadError(
                    "Deye measurement acquisition failed.", reason=reason
                ) from None

    async def _read_block(
        self, client: AsyncModbusTcpClient, address: int, count: int
    ) -> Sequence[int]:
        response = await client.read_holding_registers(
            address, count=count, device_id=self._unit_id
        )
        # PyModbus matches nonzero transaction IDs. TCP never sends zero.
        if (
            not isinstance(response, ModbusPDU)
            or response.transaction_id == 0
            or response.dev_id != self._unit_id
        ):
            raise DeyeReadError(
                "Invalid Deye Modbus response.", reason=DeyeFailure.RESPONSE
            )
        if isinstance(response, ExceptionResponse) and response.function_code == (
            _HOLDING_REGISTER_FUNCTION | _EXCEPTION_FUNCTION_FLAG
        ):
            if response.exception_code in (
                _ILLEGAL_DATA_ADDRESS,
                _ILLEGAL_DATA_VALUE,
            ):
                raise _UnsupportedRegisterRange(
                    "Deye refused the Modbus register read."
                )
            raise DeyeReadError("Deye refused the Modbus register read.")
        if (
            response.isError()
            or response.function_code != _HOLDING_REGISTER_FUNCTION
            or len(response.registers) != count
            or any(
                type(value) is not int or not 0 <= value <= _REGISTER_MAX
                for value in response.registers
            )
        ):
            raise DeyeReadError(
                "Invalid Deye Modbus response.", reason=DeyeFailure.RESPONSE
            )
        return response.registers

    async def close(self) -> None:
        """
        Close the transport after any serialized read has finished.
        """
        async with self._lock:
            if self._client is not None:
                self._client.close()
