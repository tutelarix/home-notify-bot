"""
Read two local Deye holding-register blocks with bounded, serialized I/O.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from struct import iter_unpack

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException
from pymodbus.pdu import ModbusPDU
from pymodbus.pdu.register_message import ReadHoldingRegistersResponse

from app.inverter.deye_models import Reading, decode_reading

_READ_TIMEOUT_SECONDS = 5
_HOLDING_REGISTER_FUNCTION = 3
_REGISTER_BYTES = 2
_REGISTER_MAX = 65535
_READ_BLOCKS = ((70, 15), (169, 26))


class DeyeReadError(Exception):
    """
    Report acquisition failure without exposing endpoint or transport details.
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
    ) -> None:
        """
        Configure a reader without initiating any connection.

        :param host: Validated hostname or IP address of the logger.
        :param port: Validated Modbus TCP port.
        :param unit_id: Validated Modbus unit ID.
        :param client: Optional injected Modbus transport for offline tests.
        :param clock: Observation clock, defaulting to aware UTC time.
        """
        self._host = host
        self._port = port
        self._unit_id = unit_id
        self._client = client
        if client is not None:
            client.register(_ValidatedHoldingRegistersResponse)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = asyncio.Lock()

    async def read(self) -> Reading:
        """
        Read and decode one complete observation without automatic retries.

        :return: Evidence stamped after both register blocks arrive.
        :raises DeyeReadError: If acquisition or decoding fails.
        :raises asyncio.CancelledError: If acquisition is cancelled.
        """
        async with self._lock:
            try:
                async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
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
                        raise DeyeReadError("Deye connection failed.")
                    registers: dict[int, int] = {}
                    for address, count in _READ_BLOCKS:
                        response = await client.read_holding_registers(
                            address,
                            count=count,
                            device_id=self._unit_id,
                        )
                        # PyModbus matches nonzero transaction IDs. TCP never sends zero.
                        if (
                            not isinstance(response, ModbusPDU)
                            or response.isError()
                            or response.transaction_id == 0
                            or response.function_code != _HOLDING_REGISTER_FUNCTION
                            or response.dev_id != self._unit_id
                            or len(response.registers) != count
                            or any(
                                type(value) is not int
                                or not 0 <= value <= _REGISTER_MAX
                                for value in response.registers
                            )
                        ):
                            raise DeyeReadError("Invalid Deye Modbus response.")
                        registers.update(enumerate(response.registers, start=address))
                    return decode_reading(registers, observed_at=self._clock())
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
                raise DeyeReadError("Deye measurement acquisition failed.") from None

    async def close(self) -> None:
        """
        Close the transport after any serialized read has finished.
        """
        async with self._lock:
            if self._client is not None:
                self._client.close()
