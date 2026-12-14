"""The test stand-in refuses reads the way a Weishaupt controller does.

A controller refuses a block that covers a register it lacks, and answers
with the error bit set and the byte count where the exception code belongs:
2 x the register count. A refused 3-register block therefore reads as code 6,
"busy", which the Modbus library retries for 60 s.
"""

from modbus_connection import (
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusExceptionError,
)
from modbus_connection.mock import MockModbusConnection
import pytest

from .pump_refusals import refuse_registers, serve_registers

H1_OUTPUTS = 35101
MISSING_OUTPUT = 35105


@pytest.fixture
def unit():
    return MockModbusConnection().for_unit(1)


async def test_a_refused_block_answers_twice_its_count(unit):
    refuse_registers(unit, "input", [MISSING_OUTPUT])
    with pytest.raises(ModbusExceptionError) as raised:
        await unit.read_input_registers(H1_OUTPUTS, 8)
    assert raised.value.exception_code == 16


async def test_a_refused_single_register_answers_code_2(unit):
    refuse_registers(unit, "input", [MISSING_OUTPUT])
    with pytest.raises(IllegalDataAddressError):
        await unit.read_input_registers(MISSING_OUTPUT, 1)


async def test_a_refused_three_register_read_fails_the_test(unit):
    refuse_registers(unit, "input", [MISSING_OUTPUT])
    with pytest.raises(AssertionError, match="60 s"):
        await unit.read_input_registers(MISSING_OUTPUT - 1, 3)


async def test_a_served_register_answers_again(unit):
    unit.load_raw({"input": {MISSING_OUTPUT: 7}})
    refuse_registers(unit, "input", [MISSING_OUTPUT])
    serve_registers(unit, "input", [MISSING_OUTPUT])
    assert await unit.read_input_registers(MISSING_OUTPUT, 1) == [7]


async def test_a_dead_link_wins_over_a_refusal(unit):
    refuse_registers(unit, "input", [MISSING_OUTPUT])
    unit.fail_requests(ModbusConnectionError("link down"))
    with pytest.raises(ModbusConnectionError):
        await unit.read_input_registers(MISSING_OUTPUT, 1)


async def test_a_refused_band_refuses_every_address(mock_modbus):
    connection = mock_modbus(None)
    mock_modbus.fail_read_band(34101, "input")
    with pytest.raises(IllegalDataAddressError):
        await connection.for_unit(1).read_input_registers(34104, 1)
    later = mock_modbus(None).for_unit(1)
    with pytest.raises(IllegalDataAddressError):
        await later.read_input_registers(34104, 1)
    mock_modbus.serve_band_again(34101, "input")
    assert await mock_modbus(None).for_unit(1).read_input_registers(34104, 1) == [0]
