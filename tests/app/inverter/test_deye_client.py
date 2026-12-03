import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from struct import pack, unpack
from unittest.mock import AsyncMock, Mock, call

import pytest
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException
from pymodbus.pdu import ExceptionResponse, ModbusPDU
from pymodbus.pdu.register_message import ReadHoldingRegistersResponse

from app.inverter.deye_client import DeyeClient, DeyeReadError
from app.inverter.deye_models import DeyeFailure

_NOW = datetime(2026, 11, 17, 10, tzinfo=UTC)
_HOST = "inverter.example.invalid"
_PORT = 1502
_UNIT_ID = 7
_READ_ADDRESSES = (70, 169, 10047, 10085, 150, 157, 204, 217, 103)


def _transport() -> Mock:
    transport = Mock(spec=AsyncModbusTcpClient)
    transport.connected = True
    transport.connect = AsyncMock(return_value=True)
    energy = [0] * 15
    energy[0], energy[1], energy[6], energy[9], energy[14] = 20, 17, 124, 5000, 115
    power = [0] * 26
    power[0], power[9], power[14], power[15], power[21], power[25] = (
        2987,
        283,
        5408,
        85,
        62970,
        1,
    )
    power[22] = 62936
    transport.read_holding_registers = AsyncMock(
        side_effect=[
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=1, registers=energy
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=2, registers=power
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=3, registers=[956]
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=4, registers=[965]
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=5, registers=[2280]
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=6, registers=[2326]
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=7, registers=[200]
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=8, registers=[12]
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID, transaction_id=9, registers=[0, 0, 0x4200, 0]
            ),
        ]
    )
    return transport


@pytest.mark.asyncio
async def test_read_uses_holding_registers_for_core_and_optional_values() -> None:
    transport = _transport()
    reader = DeyeClient(
        _HOST, port=_PORT, unit_id=_UNIT_ID, client=transport, clock=lambda: _NOW
    )
    reading = await reader.read()
    assert reading.observed_at == _NOW
    assert reading.battery_power_w == -2566
    assert reading.battery_current_a == Decimal("-26.00")
    assert reading.battery_capacity_ah == 200
    assert reading.battery_shutdown_percent == 12
    assert reading.active_fault_codes == (42, 47)
    assert reading.grid_frequency_visible is True
    assert reading.grid_relay_connected is True
    assert reading.battery_1_soc_percent == Decimal("95.6")
    assert reading.battery_2_soc_percent == Decimal("96.5")
    assert reading.grid_voltage_v == Decimal("228.0")
    assert reading.load_voltage_v == Decimal("232.6")
    transport.read_holding_registers.assert_has_awaits(
        [
            call(70, count=15, device_id=_UNIT_ID),
            call(169, count=26, device_id=_UNIT_ID),
            call(10047, count=1, device_id=_UNIT_ID),
            call(10085, count=1, device_id=_UNIT_ID),
            call(150, count=1, device_id=_UNIT_ID),
            call(157, count=1, device_id=_UNIT_ID),
            call(204, count=1, device_id=_UNIT_ID),
            call(217, count=1, device_id=_UNIT_ID),
            call(103, count=4, device_id=_UNIT_ID),
        ]
    )
    await reader.close()
    await reader.close()
    assert all(
        entry[0] in ("register", "connect", "read_holding_registers", "close")
        for entry in transport.method_calls
    )
    transport.close.assert_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "timeout"])
@pytest.mark.parametrize("failed_register", [10047, 204, 217, 103])
async def test_optional_read_failure_keeps_valid_core_and_other_values(
    failure: str,
    failed_register: int,
) -> None:
    transport = _transport()
    responses: dict[int, ModbusPDU] = dict(
        zip(
            _READ_ADDRESSES,
            transport.read_holding_registers.side_effect,
            strict=True,
        )
    )
    observed = _NOW

    async def read(address: int, *, count: int, device_id: int) -> ModbusPDU:
        nonlocal observed
        if address == failed_register:
            observed += timedelta(seconds=1)
            if failure == "timeout":
                await asyncio.Event().wait()
            return ExceptionResponse(3, 2)
        return responses[address]

    transport.read_holding_registers.side_effect = read
    reader = DeyeClient(
        _HOST,
        port=_PORT,
        unit_id=_UNIT_ID,
        client=transport,
        clock=lambda: observed,
        monotonic=lambda: (observed - _NOW).total_seconds(),
    )
    async with asyncio.timeout(1.5):
        reading = await reader.read()
    assert reading.observed_at == _NOW
    assert reading.post_observation_seconds == 1
    assert reading.battery_power_w == -2566
    assert reading.battery_current_a == Decimal("-26.00")
    assert reading.battery_1_soc_percent == (
        None if failed_register == 10047 else Decimal("95.6")
    )
    assert reading.battery_2_soc_percent == Decimal("96.5")
    assert reading.battery_capacity_ah == (None if failed_register == 204 else 200)
    assert reading.battery_shutdown_percent == (None if failed_register == 217 else 12)
    assert reading.active_fault_codes == (None if failed_register == 103 else (42, 47))
    assert transport.read_holding_registers.await_count == len(_READ_ADDRESSES)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "short",
        "transaction",
        "unit",
        "function",
        "exception",
        "exception_unit",
        "exception_function",
        "exception_transaction",
        "protocol",
        "connect",
    ],
)
async def test_invalid_acquisition_fails_without_retry(kind: str) -> None:
    transport = _transport()
    response: ModbusPDU = ReadHoldingRegistersResponse(
        dev_id=_UNIT_ID, transaction_id=1, registers=[0] * 15
    )
    if kind == "missing":
        transport.read_holding_registers.side_effect = [None]
    elif kind == "protocol":
        transport.read_holding_registers.side_effect = ModbusException(
            "FICTIONAL_SECRET"
        )
    elif kind == "connect":
        transport.connected = False
        transport.connect.return_value = False
    else:
        if kind == "short":
            response.registers = [0]
        elif kind == "transaction":
            response.transaction_id = 0
        elif kind == "unit":
            response.dev_id = _UNIT_ID + 1
        elif kind == "function":
            response.function_code = 4
        elif kind.startswith("exception"):
            response = ExceptionResponse(
                4 if kind == "exception_function" else 3,
                6,
                _UNIT_ID + 1 if kind == "exception_unit" else _UNIT_ID,
                0 if kind == "exception_transaction" else 1,
            )
        power = ReadHoldingRegistersResponse(
            dev_id=_UNIT_ID, transaction_id=2, registers=[0] * 26
        )
        transport.read_holding_registers.side_effect = [response, power]
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID, client=transport)
    with pytest.raises(DeyeReadError) as error:
        await reader.read()
    expected = {
        "protocol": None,
        "exception": None,
        "connect": DeyeFailure.CONNECTION,
    }.get(kind, DeyeFailure.RESPONSE)
    assert error.value.reason is expected
    assert "FICTIONAL_SECRET" not in str(error.value)
    assert transport.read_holding_registers.await_count <= 1
    transport.close.assert_called_once()


@pytest.mark.asyncio
async def test_invalid_observation_clock_is_not_a_response_error() -> None:
    reader = DeyeClient(
        _HOST,
        port=_PORT,
        unit_id=_UNIT_ID,
        client=_transport(),
        clock=lambda: _NOW.replace(tzinfo=None),
    )
    with pytest.raises(DeyeReadError) as error:
        await reader.read()
    assert error.value.reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_and_cancellation_close_transport(cancel: bool) -> None:
    transport = _transport()
    entered = asyncio.Event()

    async def wait(*args: object, **kwargs: object) -> object:
        entered.set()
        await asyncio.Event().wait()
        return object()

    transport.read_holding_registers.side_effect = wait
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID, client=transport)
    task = asyncio.create_task(reader.read())
    await entered.wait()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(DeyeReadError) as error:
            await asyncio.wait_for(task, timeout=6)
        assert error.value.reason is DeyeFailure.TIMEOUT
    transport.close.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_reads_are_serialized() -> None:
    transport = _transport()
    responses = list(transport.read_holding_registers.side_effect)
    entered = asyncio.Event()
    release = asyncio.Event()
    addresses: list[int] = []

    async def read(
        address: int, *, count: int, device_id: int
    ) -> ReadHoldingRegistersResponse:
        addresses.append(address)
        if len(addresses) == 1:
            entered.set()
            await release.wait()
        response = responses[_READ_ADDRESSES.index(address)]
        assert isinstance(response, ReadHoldingRegistersResponse)
        return response

    transport.read_holding_registers.side_effect = read
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID, client=transport)
    first = asyncio.create_task(reader.read())
    await entered.wait()
    second = asyncio.create_task(reader.read())
    release.set()
    try:
        await asyncio.gather(first, second)
        assert addresses == list(_READ_ADDRESSES) * 2
    finally:
        await reader.close()


@pytest.mark.asyncio
async def test_default_transport_disables_background_reconnect_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _transport()
    factory = Mock(return_value=transport)
    monkeypatch.setattr("app.inverter.deye_client.AsyncModbusTcpClient", factory)
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID)
    factory.assert_not_called()
    await reader.read()
    factory.assert_called_once_with(
        _HOST,
        port=_PORT,
        timeout=5,
        retries=0,
        reconnect_delay=0,
    )
    await reader.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared_delta", "payload_delta"),
    [
        pytest.param(0, 0, id="valid"),
        pytest.param(0, 1, id="trailing-byte"),
        pytest.param(-1, 0, id="odd-declared-count"),
        pytest.param(0, -1, id="truncated"),
        pytest.param(-2, -2, id="short-block"),
    ],
)
async def test_read_checks_the_raw_register_byte_count(
    monkeypatch: pytest.MonkeyPatch, declared_delta: int, payload_delta: int
) -> None:
    transport = Mock(spec=asyncio.Transport)

    async def connect(
        factory: Callable[[], asyncio.Protocol], *_args: object, **_kwargs: object
    ) -> tuple[asyncio.Transport, asyncio.Protocol]:
        protocol = factory()

        def reply(request: bytes) -> None:
            transaction, _, _, unit, function, address, count = unpack(
                ">HHHBBHH", request
            )
            size = 2 * count
            declared = size + (declared_delta if address == 169 else 0)
            actual = size + (payload_delta if address == 169 else 0)
            pdu = bytes((function, declared)) + bytes(actual)
            header = pack(">HHHB", transaction, 0, len(pdu) + 1, unit)
            protocol.data_received(header + pdu)

        transport.write.side_effect = reply
        protocol.connection_made(transport)
        return transport, protocol

    monkeypatch.setattr(asyncio.get_running_loop(), "create_connection", connect)
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID, clock=lambda: _NOW)
    try:
        if declared_delta or payload_delta:
            with pytest.raises(DeyeReadError):
                await reader.read()
            transport.close.assert_called_once()
        else:
            assert (await reader.read()).observed_at == _NOW
        assert transport.write.call_count == (
            2 if declared_delta or payload_delta else len(_READ_ADDRESSES)
        )
    finally:
        await reader.close()


@pytest.mark.asyncio
async def test_refused_connection_does_not_log_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.utils.logging import configure_logging

    endpoint = f"{_HOST}:{_PORT}"
    connect = AsyncMock(
        side_effect=ConnectionRefusedError(f"Connection refused: {endpoint}")
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "create_connection", connect)
    library_logger = logging.getLogger("pymodbus")
    monkeypatch.setattr(library_logger, "handlers", [])
    monkeypatch.setattr(library_logger, "propagate", True)
    logger = configure_logging(tmp_path)
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID)
    try:
        with pytest.raises(DeyeReadError) as error:
            await reader.read()
        connect.assert_awaited_once()
        logger.warning("Deye connection failed.")
        captured = capsys.readouterr()
        diagnostics = captured.out + captured.err + caplog.text + str(error.value)
        file_text = (tmp_path / "home-notify-bot.jsonl").read_text()
        for text in (diagnostics, file_text):
            assert _HOST not in text
            assert endpoint not in text
        assert "Deye connection failed." in captured.err
        assert "Deye connection failed." in file_text
    finally:
        await reader.close()
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()
