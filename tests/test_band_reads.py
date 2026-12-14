"""Bands the controller serves only in part.

A WSB 8 lacks H1.4/H1.5 (35105/35106) and their configurations
(45105/45106); every other register of those bands answers. Read as one
block, the whole band was refused and every row in it went missing.
"""

import asyncio
import copy
import logging

from modbus_connection import (
    ModbusConnectionError,
    ModbusExceptionError,
    ModbusTimeoutError,
)
from modbus_connection.mock import MockModbusConnection
import pytest

from custom_components.weishaupt_modbus.weishaupt_modbus_api import device, hpconst
from custom_components.weishaupt_modbus.weishaupt_modbus_api.band_reads import (
    BandState,
    runs_of,
)
from custom_components.weishaupt_modbus.weishaupt_modbus_api.device import (
    WeishauptHeatPump,
    band_of,
)
from custom_components.weishaupt_modbus.weishaupt_modbus_api.exceptions import (
    SystemBandRefused,
)
from custom_components.weishaupt_modbus.weishaupt_modbus_api.write_budget import (
    WriteBudget,
)

from .pump_refusals import refuse_band, refuse_registers, serve_registers

OUTPUTS = band_of(35101)
TERMINALS = band_of(45101)
SECOND_HEAT_SOURCE = band_of(34101)
MISSING_OUTPUTS = (35105, 35106)
MISSING_TERMINALS = (45105, 45106)
# A full table's poll on a pump that serves every band, recorded on the
# release before this fallback: one block per band, in table-row order.
WBB_POLL = [
    ("input", 30001, 6), ("holding", 40001, 2), ("input", 33101, 11),
    ("input", 33126, 1), ("holding", 43101, 10), ("input", 32101, 2),
    ("holding", 42101, 5), ("input", 31101, 6), ("holding", 41101, 12),
    ("input", 31201, 6), ("holding", 41201, 12), ("input", 31301, 6),
    ("holding", 41301, 12), ("input", 31401, 6), ("holding", 41401, 12),
    ("input", 31501, 6), ("holding", 41501, 12), ("input", 34101, 7),
    ("holding", 44101, 1), ("holding", 44102, 1), ("holding", 44103, 1),
    ("holding", 44104, 1), ("holding", 44105, 1), ("holding", 44106, 1),
    ("input", 36101, 4), ("input", 36201, 4), ("input", 36301, 4),
    ("input", 36401, 4), ("input", 36501, 4), ("input", 36601, 4),
    ("input", 36701, 4), ("input", 36801, 1), ("input", 35101, 8),
    ("holding", 45101, 8),
]  # fmt: skip


@pytest.fixture
def unit():
    return MockModbusConnection().for_unit(1)


@pytest.fixture
def pump(unit):
    items = [copy.deepcopy(item) for group in hpconst.DEVICELISTS for item in group]
    return WeishauptHeatPump(
        unit, items, WriteBudget(warn_at=0, limit=0), asyncio.Lock()
    )


# Made-up words a WSB 8 could show: digital words on the outputs, function
# codes on the terminals.
IO_WORDS = {
    "input": dict.fromkeys(range(35101, 35109), 32778),
    "holding": dict.fromkeys(range(45101, 45109), 3),
}


@pytest.fixture
def wsb8(unit):
    """The I/O bands with the WSB 8's four missing registers refused."""
    unit.load_raw(IO_WORDS)
    refuse_registers(unit, "input", MISSING_OUTPUTS)
    refuse_registers(unit, "holding", MISSING_TERMINALS)
    return unit


def _row(pump, address):
    return next(item for item in pump.items if item.address == address)


def _events(unit, band, since=0):
    first, last = band
    return [
        (event.address, event.count)
        for event in unit.read_events[since:]
        if first <= event.address <= last
    ]


def test_runs_split_a_stretch_of_three():
    assert runs_of([1, 2, 3, 5, 6, 7, 8, 10]) == (
        (1, 2),
        (3, 3),
        (5, 8),
        (10, 10),
    )


def _shown(pump, address):
    row = _row(pump, address)
    return row.state, row.is_invalid, row.is_off


async def test_a_band_missing_two_registers_shows_the_rest(pump, wsb8):
    whole_unit = MockModbusConnection().for_unit(1)
    whole_unit.load_raw(IO_WORDS)
    whole = WeishauptHeatPump(
        whole_unit,
        [copy.deepcopy(item) for item in pump.items],
        WriteBudget(warn_at=0, limit=0),
        asyncio.Lock(),
    )
    await whole.async_update()

    await pump.async_update()

    served = (*range(35101, 35105), 35107, 35108, *range(45101, 45105), 45107, 45108)
    for address in served:
        assert _shown(pump, address) == _shown(whole, address), address
        assert _row(pump, address).state is not None, address
    for address in (*MISSING_OUTPUTS, *MISSING_TERMINALS):
        assert _row(pump, address).state is None, address
        assert _row(pump, address).is_invalid is True, address
    assert pump.states[OUTPUTS].state is BandState.PARTIAL


async def test_the_next_poll_reads_the_learned_runs(pump, wsb8):
    await pump.async_update()
    since = len(wsb8.read_events)

    await pump.async_update()

    assert _events(wsb8, OUTPUTS, since) == [(35101, 8), (35101, 4), (35107, 2)]


async def test_a_refused_run_is_learned_again(pump, wsb8):
    await pump.async_update()
    refuse_registers(wsb8, "input", [35102])

    await pump.async_update()

    assert pump.states[OUTPUTS].runs == ((35101, 35101), (35103, 35104), (35107, 35108))
    assert _row(pump, 35102).is_invalid is True


async def test_a_band_whole_again_drops_its_runs(pump, wsb8):
    await pump.async_update()
    serve_registers(wsb8, "input", MISSING_OUTPUTS)
    since = len(wsb8.read_events)

    await pump.async_update()

    assert _events(wsb8, OUTPUTS, since) == [(35101, 8)]
    assert pump.states[OUTPUTS].state is BandState.WHOLE
    assert pump.states[OUTPUTS].runs == ()


async def test_a_band_without_any_register_stays_absent_at_one_request(pump, unit):
    """A WBB without a second heat source: today's cost, one request a poll."""
    refuse_band(unit, 34101)
    await pump.async_update()

    for _ in range(3):
        since = len(unit.read_events)
        await pump.async_update()
        assert _events(unit, SECOND_HEAT_SOURCE, since) == [(34101, 7)]
    assert pump.states[SECOND_HEAT_SOURCE].state is BandState.ABSENT


async def test_a_three_register_run_is_read_as_two_and_one(pump, unit):
    refuse_registers(unit, "input", [35104, 35108])

    await pump.async_update()
    await pump.async_update()

    assert pump.states[OUTPUTS].runs == (
        (35101, 35102),
        (35103, 35103),
        (35105, 35106),
        (35107, 35107),
    )
    assert all(count != 3 for _, count in _events(unit, OUTPUTS))


async def test_single_and_run_reads_decode_like_the_band(pump, unit):
    """H1.2/H1.3 carry digital words: 0x800A off, 0x800B on, 0x8000 no reading.

    The value changes before the run read, so a stale one does not pass."""
    unit.load_raw({"input": {35103: 0x800A, 35104: 0x8000}})
    await pump.async_update()
    whole = [_shown(pump, address) for address in (35103, 35104)]
    refuse_registers(unit, "input", MISSING_OUTPUTS)

    await pump.async_update()
    single = [_shown(pump, address) for address in (35103, 35104)]
    unit.load_raw({"input": {35103: 0x800B}})
    await pump.async_update()

    assert whole[0] == (0, False, False)
    assert whole[1][0] is None
    assert single == whole
    assert _row(pump, 35103).state == 1
    assert _shown(pump, 35104) == whole[1]
    assert pump.states[OUTPUTS].runs  # the last read went by learned runs


async def test_a_link_drop_during_single_reads_commits_nothing(pump, wsb8):
    await pump.async_update()
    before = pump.states[OUTPUTS]
    values = {a: _row(pump, a).state for a in range(35101, 35109)}
    refuse_registers(wsb8, "input", [35102])
    refuse_band(wsb8, 34101)  # read before the outputs, in the same poll
    wsb8.fail_read(35107, ModbusConnectionError("link down"), register_type="input")

    with pytest.raises(ModbusConnectionError):
        await pump.async_update()

    assert pump.states[OUTPUTS] == before
    assert pump.states[SECOND_HEAT_SOURCE].state is BandState.WHOLE
    assert {a: _row(pump, a).state for a in range(35101, 35109)} == values


async def test_each_band_state_change_is_logged_once(pump, unit, caplog):
    caplog.set_level(logging.INFO, logger=device.__name__)
    first, last = OUTPUTS
    refuse_registers(unit, "input", MISSING_OUTPUTS)
    await pump.async_update()  # whole -> 6 of 8
    await pump.async_update()  # unchanged
    refuse_registers(unit, "input", [35102])
    await pump.async_update()  # 5 of 8
    refuse_registers(unit, "input", range(first, last + 1))
    await pump.async_update()  # a run refused: nothing answers
    serve_registers(unit, "input", range(first, last + 1))
    await pump.async_update()  # whole again

    told = [
        record.getMessage()
        for record in caplog.records
        if record.name == device.__name__ and f"{first}-{last}" in record.getMessage()
    ]
    assert told == [
        f"Registers {first}-{last} partly served: 6 of 8",
        f"Registers {first}-{last} partly served: 5 of 8",
        f"Registers {first}-{last} not served: ModbusExceptionError",
        f"Registers {first}-{last} served again",
    ]


async def test_a_refused_system_band_asks_no_other_band(pump, unit):
    """A wrong device under the address refuses everything: every other band
    asked register by register first cost some 200 requests a poll."""
    for space, addresses in (
        ("input", range(30001, 40000)),
        ("holding", range(40001, 50000)),
    ):
        refuse_registers(unit, space, addresses)

    with pytest.raises(SystemBandRefused):
        await pump.async_update()

    assert [(event.address, event.count) for event in unit.read_events] == [(30001, 6)]


async def test_a_wbb_reads_the_same_requests_as_before(pump, unit):
    """Guard: a pump serving every band asks exactly what it asked before."""
    await pump.async_update()

    assert [
        (event.register_type, event.address, event.count) for event in unit.read_events
    ] == WBB_POLL


async def test_a_partly_served_system_band_is_still_a_failed_poll(pump, unit):
    """Guard: every Weishaupt serves 30001-30006 whole."""
    unit.load_raw({"input": {30001: 123}})
    await pump.async_update()
    refuse_registers(unit, "input", [30003])
    since = len(unit.read_events)

    with pytest.raises(SystemBandRefused):
        await pump.async_update()

    assert _row(pump, 30001).state == 123
    assert _events(unit, (30001, 30006), since) == [(30001, 6)], "asked singly"


# The pump block of a WSB 8 and a WGB 8 ends at 43109: they lack the start
# mode (a WBB's 43103) and keep everything after it one register lower.
PUMP_BAND = band_of(43104)
PUMP_START_MODE = 43103
PUMP_BLOCK_END = 43110
SHORTER_PUMP_BLOCK = {
    43101: 2,
    43102: 0,
    43103: 40,
    43104: 60,
    43105: 50,
    43106: 100,
    43107: 253,
    43108: 254,
    43109: 255,
}  # made-up words


@pytest.fixture
def short_pump(unit):
    unit.load_raw({"holding": SHORTER_PUMP_BLOCK})
    refuse_registers(unit, "holding", [PUMP_BLOCK_END])
    return unit


async def test_a_short_pump_block_is_read_one_lower(pump, short_pump, caplog):
    caplog.set_level(logging.INFO, logger=device.__name__)

    await pump.async_update()
    await pump.async_update()

    assert {address: _row(pump, address).state for address in range(43104, 43111)} == {
        43104: 40,
        43105: 60,
        43106: 50,
        43107: 100,
        43108: 253,
        43109: 254,
        43110: 255,
    }
    assert _row(pump, 43101).state == 2
    assert _row(pump, 43102).state == 0
    assert _row(pump, PUMP_START_MODE).state is None
    assert _row(pump, PUMP_START_MODE).is_invalid is True
    assert pump.states[PUMP_BAND].state is BandState.SHORT
    assert caplog.text.count("served as the shorter pump block") == 1
    assert "not served" not in caplog.text


async def test_a_long_pump_refusing_its_block_once_is_not_read_shifted(pump, unit):
    """43110 answers: a WBB refusing its block for a poll stays where it is."""
    unit.load_raw({"holding": {43104: 77, PUMP_START_MODE: 3}})
    refuse_registers(unit, "holding", [43105])

    await pump.async_update()

    assert (43101, 9) not in _events(unit, PUMP_BAND)
    assert pump.states[PUMP_BAND].state is BandState.ABSENT
    assert _row(pump, 43104).state is None
    serve_registers(unit, "holding", [43105])

    await pump.async_update()

    assert pump.states[PUMP_BAND].state is BandState.WHOLE
    assert _row(pump, 43104).state == 77
    assert _row(pump, PUMP_START_MODE).state == 3


async def test_a_43110_refused_with_another_code_means_absent(pump, unit):
    refuse_registers(unit, "holding", [43105])
    unit.fail_read(
        PUMP_BLOCK_END, ModbusExceptionError.from_code(4), register_type="holding"
    )

    await pump.async_update()

    assert (43101, 9) not in _events(unit, PUMP_BAND)
    assert pump.states[PUMP_BAND].state is BandState.ABSENT


async def test_the_pump_band_is_never_read_register_by_register(pump, short_pump):
    for _ in range(3):
        since = len(short_pump.read_events)
        await pump.async_update()
        singles = [
            a for a, count in _events(short_pump, PUMP_BAND, since) if count == 1
        ]
        assert singles == [PUMP_BLOCK_END]


async def test_a_short_pump_whose_shorter_block_is_refused_is_absent(pump, short_pump):
    refuse_registers(short_pump, "holding", [43105])

    await pump.async_update()
    assert pump.states[PUMP_BAND].state is BandState.ABSENT
    since = len(short_pump.read_events)
    await pump.async_update()

    assert _events(short_pump, PUMP_BAND, since)[0] == (43101, 10)


@pytest.mark.parametrize(
    "failure",
    [ModbusTimeoutError("no answer"), ModbusConnectionError("link down")],
    ids=["timeout", "connection"],
)
async def test_a_dead_link_under_the_shorter_pump_read_is_raised(pump, unit, failure):
    """Taken for a refusal, a link failure would read as a healthy poll."""
    unit.load_raw({"holding": {43104: 77}})
    await pump.async_update()
    refuse_registers(unit, "holding", [43105])
    unit.fail_read(PUMP_BLOCK_END, failure, register_type="holding")

    with pytest.raises(type(failure)):
        await pump.async_update()

    assert pump.states[PUMP_BAND].state is BandState.WHOLE
    assert _row(pump, 43104).state == 77


async def test_a_one_register_band_refused_is_asked_once(pump, unit):
    """Asking 33126 again on its own would send the same request twice."""
    refuse_band(unit, 33126)

    await pump.async_update()

    assert _events(unit, (33126, 33126)) == [(33126, 1)]
    assert pump.states[(33126, 33126)].state is BandState.ABSENT
