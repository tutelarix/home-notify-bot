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
_READ_ADDRESSES = (70, 169, 10047, 10085, 150, 157, 204, 217, 103, 10042, 10080)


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
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID,
                transaction_id=10,
                registers=[1245, 0, 0, 0, 0, 957, 991, 0, 0, 0, 0, 0, 3548, 3486, 23],
            ),
            ReadHoldingRegistersResponse(
                dev_id=_UNIT_ID,
                transaction_id=11,
                registers=[1235, 0, 0, 0, 0, 965, 977, 0, 0, 0, 0, 0, 3496, 3368, 21],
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
    assert reading.battery_1_details.soc_percent == Decimal("95.7")
    assert reading.battery_2_details.soc_percent == Decimal("96.5")
    assert reading.battery_1_details.soh_percent == Decimal("99.1")
    assert reading.battery_1_details.cycle_count == 23
    assert reading.battery_1_details.average_temperature_c == Decimal("24.5")
    assert reading.battery_1_details.cell_voltage_spread_mv == 62
    assert reading.battery_2_details.soh_percent == Decimal("97.7")
    assert reading.battery_2_details.cycle_count == 21
    assert reading.battery_2_details.average_temperature_c == Decimal("23.5")
    assert reading.battery_2_details.cell_voltage_spread_mv == 128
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
            call(10042, count=15, device_id=_UNIT_ID),
            call(10080, count=15, device_id=_UNIT_ID),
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
@pytest.mark.parametrize("failed_register", [10047, 204, 217, 103, 10042, 10080])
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
    assert reading.battery_1_details.soc_percent == Decimal(
        "95.6" if failed_register == 10042 else "95.7"
    )
    assert reading.battery_2_soc_percent == Decimal("96.5")
    assert reading.battery_capacity_ah == (None if failed_register == 204 else 200)
    assert reading.battery_shutdown_percent == (None if failed_register == 217 else 12)
    assert reading.active_fault_codes == (None if failed_register == 103 else (42, 47))
    assert reading.battery_1_details.cell_voltage_spread_mv == (
        None if failed_register == 10042 else 62
    )
    assert reading.battery_2_details.cell_voltage_spread_mv == (
        None if failed_register == 10080 else 128
    )
    assert transport.read_holding_registers.await_count == len(_READ_ADDRESSES)


@pytest.mark.asyncio
async def test_pack_block_supplies_soc_when_individual_value_is_invalid() -> None:
    transport = _transport()
    responses = list(transport.read_holding_registers.side_effect)
    responses[_READ_ADDRESSES.index(10047)].registers = [65535]
    transport.read_holding_registers.side_effect = responses
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID, client=transport)

    reading = await reader.read()

    assert reading.battery_1_soc_percent is None
    assert reading.battery_1_details.soc_percent == Decimal("95.7")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_group_soc", "expected"), [(975, "97.5"), (0, "0"), (1001, "95.6")]
)
async def test_details_prefer_current_pack_soc_with_independent_read_as_fallback(
    raw_group_soc: int, expected: str
) -> None:
    transport = _transport()
    responses = list(transport.read_holding_registers.side_effect)
    responses[_READ_ADDRESSES.index(10042)].registers[5] = raw_group_soc
    transport.read_holding_registers.side_effect = responses
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID, client=transport)

    reading = await reader.read()

    assert reading.battery_1_soc_percent == Decimal("95.6")
    assert reading.battery_1_details.soc_percent == Decimal(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("budget_spent", [False, True])
@pytest.mark.parametrize("rejection_code", [0x02, 0x03])
async def test_pack_range_refusal_recovers_other_registers_before_deadline(
    budget_spent: bool, rejection_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _transport()
    responses: dict[int, ModbusPDU] = dict(
        zip(_READ_ADDRESSES, transport.read_holding_registers.side_effect, strict=True)
    )
    values = dict(enumerate(responses[10042].registers, start=10042))
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    spent = 0.0
    monkeypatch.setattr(loop, "time", lambda: monotonic() + spent)

    async def read(address: int, *, count: int, device_id: int) -> ModbusPDU:
        nonlocal spent
        if address == 10042 and count > 1:
            return ExceptionResponse(
                3, rejection_code, device_id=_UNIT_ID, transaction=12
            )
        if address == 10055:
            return ExceptionResponse(3, 2, device_id=_UNIT_ID, transaction=12)
        if count == 1 and 10042 <= address <= 10056 and address != 10047:
            if address == 10042 and budget_spent:
                spent = 4.95
            return ReadHoldingRegistersResponse(
                dev_id=device_id, transaction_id=13, registers=[values[address]]
            )
        return responses[address]

    transport.read_holding_registers.side_effect = read
    reader = DeyeClient(_HOST, port=_PORT, unit_id=_UNIT_ID, client=transport)

    reading = await reader.read()

    assert reading.battery_1_details.average_temperature_c == Decimal("24.5")
    assert reading.battery_1_details.cycle_count == (None if budget_spent else 23)
    assert reading.battery_1_details.soh_percent == (
        None if budget_spent else Decimal("99.1")
    )
    assert reading.battery_1_details.cell_voltage_spread_mv is None
    assert reading.battery_2_details.cell_voltage_spread_mv == 128
    assert reading.battery_power_w == -2566
    calls = transport.read_holding_registers.await_args_list
    assert calls[len(_READ_ADDRESSES) - 1] == call(10080, count=15, device_id=_UNIT_ID)
    fallback = [entry.args[0] for entry in calls[len(_READ_ADDRESSES) :]]
    assert fallback == (
        [10042] if budget_spent else [10042, 10048, 10056, 10054, 10055]
    )


@pytest.mark.asyncio
async def test_both_pack_range_refusals_share_remaining_poll_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _transport()
    responses: dict[int, ModbusPDU] = dict(
        zip(_READ_ADDRESSES, transport.read_holding_registers.side_effect, strict=True)
    )
    pack_starts = (10042, 10080)
    values = {
        register: value
        for start in pack_starts
        for register, value in enumerate(responses[start].registers, start)
    }
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    spent = 0.0
    monkeypatch.setattr(loop, "time", lambda: monotonic() + spent)

    async def read(address: int, *, count: int, device_id: int) -> ModbusPDU:
        nonlocal spent
        if spent + 0.3 >= 4.9:
            spent = 4.9
            raise TimeoutError
        spent += 0.3
        if address in pack_starts and count > 1:
            return ExceptionResponse(3, 2, device_id=device_id, transaction=12)
        if address in responses and address not in pack_starts:
            return responses[address]
        return ReadHoldingRegistersResponse(
            dev_id=device_id, transaction_id=13, registers=[values[address]]
        )

    transport.read_holding_registers.side_effect = read
    reader = DeyeClient(
        _HOST, port=_PORT, unit_id=_UNIT_ID, client=transport, monotonic=lambda: spent
    )
    reading = await reader.read()

    assert reading.battery_power_w == -2566
    assert reading.battery_1_soc_percent == Decimal("95.6")
    assert reading.battery_2_soc_percent == Decimal("96.5")
    assert reading.battery_1_details.average_temperature_c == Decimal("24.5")
    assert reading.battery_2_details.average_temperature_c == Decimal("23.5")
    assert reading.battery_1_details.soh_percent == Decimal("99.1")
    assert reading.battery_2_details.soh_percent == Decimal("97.7")
    assert spent < 5
    fallback = transport.read_holding_registers.await_args_list[len(_READ_ADDRESSES) :]
    assert [entry.args[0] for entry in fallback[:5]] == [
        10042,
        10080,
        10048,
        10086,
        10056,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("available", ["both", "first", "soc_only", "neither"])
async def test_battery_timestamp_tracks_latest_usable_battery_data(
    available: str,
) -> None:
    transport = _transport()
    responses: dict[int, ModbusPDU] = dict(
        zip(_READ_ADDRESSES, transport.read_holding_registers.side_effect, strict=True)
    )
    core_time = _NOW.replace(second=59)
    clock = core_time

    async def read(address: int, *, count: int, device_id: int) -> ModbusPDU:
        nonlocal clock
        if address >= 10000:
            clock += timedelta(seconds=1)
        response = responses[address]
        if (address == 10080 and available != "both") or (
            address == 10042 and available in ("soc_only", "neither")
        ):
            # A malformed reply contributes no measurement time.
            response.registers = [65535] * (count - 1) + [-1]
            return response
        if address in (10047, 10085) and available == "neither":
            response.registers = [1001]
        return response

    transport.read_holding_registers.side_effect = read
    reader = DeyeClient(
        _HOST, port=_PORT, unit_id=_UNIT_ID, client=transport, clock=lambda: clock
    )
    reading = await reader.read()

    assert reading.observed_at == core_time
    seconds = {"both": 4, "first": 3, "soc_only": 2, "neither": None}[available]
    expected = None if seconds is None else core_time + timedelta(seconds=seconds)
    assert reading.battery_observed_at == expected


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
