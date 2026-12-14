"""The heat pump over modbus-connection: one block per band, sentinels, absence, writes.

Driven against the library's in-memory mock unit - the same code path the
tmodbus backend takes, minus the wire.
"""

import asyncio
import copy
import itertools
import json
import logging
import pathlib

from modbus_connection import (
    ClientClosedError,
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusProtocolError,
    ModbusTimeoutError,
)
from modbus_connection.mock import MockModbusConnection
import pytest

from custom_components.weishaupt_modbus.configentry import host_lock
from custom_components.weishaupt_modbus.const import (
    CONF,
    CONST,
    DEVICES,
    FORMATS,
    TYPES,
)
from custom_components.weishaupt_modbus.coordinator import WeishauptModbusCoordinator
from custom_components.weishaupt_modbus.items import ModbusItem
from custom_components.weishaupt_modbus.weishaupt_modbus_api import device, hpconst
from custom_components.weishaupt_modbus.weishaupt_modbus_api.band_reads import BandState
from custom_components.weishaupt_modbus.weishaupt_modbus_api.device import (
    BANDS,
    HOLDING_REGISTERS,
    WeishauptHeatPump,
    band_of,
)
from custom_components.weishaupt_modbus.weishaupt_modbus_api.exceptions import (
    SystemBandRefused,
    WriteError,
)
from custom_components.weishaupt_modbus.weishaupt_modbus_api.write_budget import (
    WriteBudget,
)

from .ha_common import MockConfigEntry
from .locking import WatchedLock, until
from .pump_refusals import refuse_band, serve_band, serve_registers

OUTSIDE_TEMPERATURE = 30001
CONSTANT_LOWERING = 41111  # TEMPERATURE setpoint whose 0x8000 means off
POWER_REQUEST = 33103  # PERCENTAGE
PV_SETPOINT = 40002  # NUMBER, holding
# NUMBER, holding, stored in the EEPROM: its writes count.
ROOM_SETPOINT = 41105
FLOW_SETPOINT = 31104  # read-only setpoint: 1 and 0x8000 mean no demand
BIVALENCE_TEMPERATURE = 44105  # TEMPERATURE, holding, writable
SECOND_HEAT_SOURCE_STATUS = 34101


def _all_items() -> list[ModbusItem]:
    return [copy.deepcopy(item) for group in hpconst.DEVICELISTS for item in group]


@pytest.fixture
def unit():
    return MockModbusConnection().for_unit(1)


@pytest.fixture
def pump(unit):
    return WeishauptHeatPump(
        unit, _all_items(), WriteBudget(warn_at=0, limit=0), asyncio.Lock()
    )


def _documented_registers() -> set[int]:
    """Every address the manufacturer documents or the scan found, from the checked-in list.

    Read from a file rather than derived from BANDS: a guard whose oracle
    is the thing it guards passes whatever BANDS happens to say. Changing a
    band now means changing this file too, and that means going back to the
    data-point list.
    """
    path = pathlib.Path(__file__).with_name("documented_registers.json")
    return set(json.loads(path.read_text(encoding="utf-8"))["addresses"])


def _row(pump, address):
    return next(item for item in pump.items if item.address == address)


# --- the bands ------------------------------------------------------------


def test_the_bands_do_not_overlap():
    for (_, high), (low, _) in itertools.pairwise(sorted(BANDS)):
        assert high < low


def test_every_table_register_lies_in_a_band():
    """A row outside every band would be read from a block the controller
    refuses - and take its whole band down with it."""
    for item in _all_items():
        if item.type != TYPES.SENSOR_CALC:
            band_of(item.address)


def test_the_bands_cover_exactly_the_documented_registers():
    """A band reaching past the last documented register makes the block
    read cross into addresses the controller does not serve, and the whole
    band answers a broken exception frame; a band that stops short leaves
    documented rows unreadable."""
    covered = {address for low, high in BANDS for address in range(low, high + 1)}

    assert covered == _documented_registers()


def test_no_band_mixes_input_and_holding_registers():
    """One band is one block read, and the two spaces take different
    function codes (FC4 and FC3)."""
    for low, high in BANDS:
        assert (low in HOLDING_REGISTERS) == (high in HOLDING_REGISTERS), (
            f"band {low}-{high} spans both register spaces"
        )


def test_no_band_is_three_registers_wide():
    """The controller refuses a block with code 2 x its register count, and
    code 6 is "server busy", which the Modbus library retries for 60 s: a
    refused 3-register band failed the whole poll instead of reading absent,
    and a pump without the 2nd heat source registers never finished setup."""
    assert [band for band in BANDS if band[1] - band[0] + 1 == 3] == []


def test_an_address_outside_every_band_is_refused():
    with pytest.raises(ValueError, match="no known band"):
        band_of(39901)


async def test_an_update_reads_each_band_in_one_block_and_never_past_its_end(
    pump, unit
):
    """Live (2026-09-02): a block that crosses a band end is answered with a
    broken exception frame; a block that stays inside may be as wide as the
    band. So one read per band, none wider."""
    await pump.async_update()

    reads = unit.read_events
    assert len(reads) == len({band_of(item.address) for item in pump.items})
    for read in reads:
        low, high = band_of(read.address)
        assert read.address >= low
        assert read.address + read.count - 1 <= high, f"{read} crosses the band end"


async def test_every_register_row_gets_its_value(pump, unit):
    unit.load_raw(
        {
            "input": {OUTSIDE_TEMPERATURE: 123, POWER_REQUEST: 42},
            "holding": {PV_SETPOINT: 7},
        }
    )

    await pump.async_update()

    assert _row(pump, OUTSIDE_TEMPERATURE).state == 123
    assert _row(pump, POWER_REQUEST).state == 42
    assert _row(pump, PV_SETPOINT).state == 7
    assert all(not item.is_invalid for item in pump.items)


# --- sentinels ------------------------------------------------------------


async def test_no_sensor_reads_as_none_and_marks_the_row_absent(pump, unit):
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: 0x8000, POWER_REQUEST: 0xFFFF}})

    await pump.async_update()

    for address in (OUTSIDE_TEMPERATURE, POWER_REQUEST):
        assert _row(pump, address).state is None
        assert _row(pump, address).is_invalid is True


@pytest.mark.parametrize("word", [0x8100, 0x7FFF, 0xFDA7])
async def test_a_temperature_word_outside_the_documented_domain_is_no_reading(
    pump, unit, word
):
    """The register list documents -50.0 to 500.0 degC. 0x8100 decoded as
    -3251.2 degC and 0x7FFF as 3276.7 degC - published as measurements, and
    recorded. 0xFDA7 is -50.1 degC, one tenth below the domain."""
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: word}})

    await pump.async_update()

    assert _row(pump, OUTSIDE_TEMPERATURE).state is None
    assert _row(pump, OUTSIDE_TEMPERATURE).is_invalid is False


ENERGY_TODAY = 36101
SECOND_HEAT_SOURCE_HOURS = 34102
SECOND_HEAT_SOURCE_CYCLES = 34103
ROOM_HUMIDITY = 31103


@pytest.mark.parametrize(
    "address", [ENERGY_TODAY, SECOND_HEAT_SOURCE_HOURS, SECOND_HEAT_SOURCE_CYCLES]
)
@pytest.mark.parametrize("word", [0x8000, 0xFFFF])
async def test_a_counter_at_a_no_value_word_is_no_reading(pump, unit, address, word):
    """A total keeps what it summed: one 0xFFFF in an energy counter put
    65 535 kWh into the energy dashboard for good, the fall back after it
    read as a meter reset."""
    unit.load_raw({"input": {address: word}})

    await pump.async_update()

    assert _row(pump, address).state is None


async def test_a_counter_past_the_sign_bit_is_still_a_reading(pump, unit):
    """Hours run past 32767 on an old pump: only the two words mean no value."""
    unit.load_raw({"input": {SECOND_HEAT_SOURCE_HOURS: 40000}})

    await pump.async_update()

    assert _row(pump, SECOND_HEAT_SOURCE_HOURS).state == 40000


@pytest.mark.parametrize("word", [101, 0x8000])
async def test_a_percentage_above_100_is_no_reading(pump, unit, word):
    """32768 % showed as the power request, and the heat output computed
    from it came to 3.3 MW."""
    unit.load_raw({"input": {POWER_REQUEST: word, ROOM_HUMIDITY: word}})

    await pump.async_update()

    assert _row(pump, POWER_REQUEST).state is None
    assert _row(pump, ROOM_HUMIDITY).state is None


async def test_a_percentage_of_100_is_a_reading(pump, unit):
    unit.load_raw({"input": {POWER_REQUEST: 100}})

    await pump.async_update()

    assert _row(pump, POWER_REQUEST).state == 100


BUFFER_TEMPERATURE = 33110


async def test_a_buffer_without_its_sensor_is_no_reading_not_0_degrees(pump, unit):
    """Live on a WBB and an Evoblock: without a buffer sensor 33110 reads 0,
    not the no-sensor word, and the buffer showed a constant 0.0 degC."""
    unit.load_raw({"input": {BUFFER_TEMPERATURE: 0, OUTSIDE_TEMPERATURE: 0}})

    await pump.async_update()

    assert _row(pump, BUFFER_TEMPERATURE).state is None
    assert _row(pump, OUTSIDE_TEMPERATURE).state == 0


async def test_a_buffer_with_its_sensor_reads_its_temperature(pump, unit):
    unit.load_raw({"input": {BUFFER_TEMPERATURE: 452}})

    await pump.async_update()

    assert _row(pump, BUFFER_TEMPERATURE).state == 452


async def test_a_setpoint_at_its_off_word_is_off_not_absent(pump, unit):
    """Live: 41111 and 42105 read 0x8000, and the controller's menu shows
    "Aus" for them. Treated as a missing sensor, the entity went unavailable
    and the setting could not be turned back on from Home Assistant."""
    unit.load_raw({"holding": {CONSTANT_LOWERING: 0x8000}})

    await pump.async_update()

    row = _row(pump, CONSTANT_LOWERING)
    assert row.is_off is True
    assert row.is_invalid is False
    assert row.state is None


async def test_a_sensor_at_the_same_word_is_still_absent(pump, unit):
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: 0x8000}})

    await pump.async_update()

    assert _row(pump, OUTSIDE_TEMPERATURE).is_invalid is True
    assert _row(pump, OUTSIDE_TEMPERATURE).is_off is False


async def test_switching_a_setpoint_off_writes_the_off_word(pump, unit):
    writes = []
    unit.on_write(writes.append)
    unit.load_raw({"holding": {CONSTANT_LOWERING: 185}})
    await pump.async_update()
    row = _row(pump, CONSTANT_LOWERING)

    assert await pump.write_off(row) is True

    assert writes[0].values == [0x8000]
    assert row.is_off is True
    assert row.state is None
    assert row.last_setting == 185, "the value to come back to"
    assert await pump.write_off(row) is False, "already off: no EEPROM write"


async def test_writing_a_value_switches_the_setpoint_back_on(pump, unit):
    unit.load_raw({"holding": {CONSTANT_LOWERING: 0x8000}})
    await pump.async_update()
    row = _row(pump, CONSTANT_LOWERING)

    await pump.write(row, 185)

    assert row.is_off is False
    assert row.state == 185


async def test_the_coldest_documented_temperature_is_still_a_reading(pump, unit):
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: 0xFE0C}})  # -500 = -50.0 degC

    await pump.async_update()

    assert _row(pump, OUTSIDE_TEMPERATURE).state == -500


@pytest.mark.parametrize("word", [0x8001, 0x8002, 0x800A, 0x80FF])
async def test_a_faulty_sensor_or_status_word_is_no_reading_but_present(
    pump, unit, word
):
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: word}})

    await pump.async_update()

    assert _row(pump, OUTSIDE_TEMPERATURE).state is None
    assert _row(pump, OUTSIDE_TEMPERATURE).is_invalid is False


async def test_a_negative_temperature_is_signed(pump, unit):
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: 65436}})

    await pump.async_update()

    assert _row(pump, OUTSIDE_TEMPERATURE).state == -100


async def test_a_status_number_is_passed_through(pump, unit):
    unit.load_raw({"input": {30006: 25}})

    await pump.async_update()

    assert _row(pump, 30006).state == 25


# --- absence ----------------------------------------------------------------


async def test_a_refused_band_is_absent_and_the_others_still_read(pump, unit):
    """A pump without a second heat source refuses 34101-34107; the WBB the
    table was built on serves them. Absent, not broken - and only that band."""
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: 123}})
    refuse_band(unit, SECOND_HEAT_SOURCE_STATUS)

    await pump.async_update()

    assert pump.states[band_of(SECOND_HEAT_SOURCE_STATUS)].state is BandState.ABSENT
    assert _row(pump, SECOND_HEAT_SOURCE_STATUS).state is None
    assert _row(pump, SECOND_HEAT_SOURCE_STATUS).is_invalid is True
    assert _row(pump, OUTSIDE_TEMPERATURE).state == 123


async def test_any_exception_code_means_absent(pump, unit):
    """The controller answers a refused block with a code that is not a
    real exception code (2 x count) - the class of the error is what counts."""
    refuse_band(unit, SECOND_HEAT_SOURCE_STATUS)  # 7 registers: code 0x0E

    await pump.async_update()

    assert pump.states[band_of(SECOND_HEAT_SOURCE_STATUS)].state is BandState.ABSENT


async def test_a_poll_that_fails_halfway_leaves_every_row_as_it_was(pump, unit):
    """Rows were written band by band; a link error in a later band left
    the earlier ones fresh and the rest stale, and the coordinator's grace
    then published that mix as the last good values."""
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: 123}})
    await pump.async_update()
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: 234}})
    unit.fail_read(33101, ModbusConnectionError("timed out"), register_type="input")

    with pytest.raises(ModbusConnectionError):
        await pump.async_update()

    assert _row(pump, OUTSIDE_TEMPERATURE).state == 123


async def test_a_refused_system_band_leaves_every_row_as_it_was(pump, unit):
    unit.load_raw({"input": {OUTSIDE_TEMPERATURE: 123}})
    await pump.async_update()
    refuse_band(unit, OUTSIDE_TEMPERATURE)

    with pytest.raises(SystemBandRefused):
        await pump.async_update()

    assert _row(pump, OUTSIDE_TEMPERATURE).state == 123
    assert _row(pump, OUTSIDE_TEMPERATURE).is_invalid is False


async def test_a_refused_system_band_is_a_failed_poll_not_an_empty_pump(pump, unit):
    """A wrong device under the address refused every block; all 30 bands
    read as absent modules and the poll counted as healthy with no values.
    Every Weishaupt serves 30001-30006."""
    refuse_band(unit, OUTSIDE_TEMPERATURE)

    with pytest.raises(SystemBandRefused, match="30001-30006"):
        await pump.async_update()


async def test_a_band_that_answers_again_is_present_again(pump, unit):
    refuse_band(unit, SECOND_HEAT_SOURCE_STATUS)
    await pump.async_update()
    serve_band(unit, SECOND_HEAT_SOURCE_STATUS)
    unit.load_raw({"input": {SECOND_HEAT_SOURCE_STATUS: 3}})

    await pump.async_update()

    assert pump.states[band_of(SECOND_HEAT_SOURCE_STATUS)].state is BandState.WHOLE
    assert _row(pump, SECOND_HEAT_SOURCE_STATUS).state == 3


async def test_a_band_going_and_coming_back_is_logged_once_each(pump, unit, caplog):
    """The refusal was at debug only, the way back not even there."""
    caplog.set_level(logging.INFO, logger=device.__name__)
    refuse_band(unit, SECOND_HEAT_SOURCE_STATUS)
    await pump.async_update()
    await pump.async_update()
    serve_band(unit, SECOND_HEAT_SOURCE_STATUS)
    await pump.async_update()
    await pump.async_update()

    first, last = band_of(SECOND_HEAT_SOURCE_STATUS)
    told = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and record.name == device.__name__
    ]
    assert told == [
        f"Registers {first}-{last} not served: ModbusExceptionError",
        f"Registers {first}-{last} served again",
    ]


async def test_a_dead_link_is_raised_not_swallowed(pump, unit):
    unit.fail_requests(ModbusConnectionError("link down"))

    with pytest.raises(ModbusConnectionError):
        await pump.async_update()


async def test_every_circuit_s_setup_is_read_and_a_refused_one_is_untold(pump, unit):
    unit.load_raw({"holding": {41201: 2, 41401: 1}})
    unit.fail_read(41501, IllegalDataAddressError(), register_type="holding")

    assert await pump.circuit_configurations() == {2: 2, 3: 0, 4: 1, 5: None}


@pytest.mark.parametrize(
    "error",
    [ModbusConnectionError("link down"), ModbusTimeoutError("no answer")],
    ids=["link-down", "timed-out"],
)
async def test_a_dead_link_under_the_circuit_read_is_raised_not_called_refused(
    pump, unit, error
):
    """Called refused, a time-out let the read go on to the next circuit and
    a setup wait out one time limit per circuit."""
    unit.fail_read(41301, error, register_type="holding")

    with pytest.raises(type(error)):
        await pump.circuit_configurations()
    assert [read.address for read in unit.read_events] == [41201, 41301]


# --- the controller, shared with the web interface ----------------------------


def _recorded(read, calls, lock):
    """`read`, noting whether `lock` is held each time a request goes out."""

    async def recording(*args, **kwargs):
        calls.append(lock.locked())
        return await read(*args, **kwargs)

    return recording


async def test_a_poll_waits_while_the_web_interface_holds_the_controller(
    unit, monkeypatch
):
    """Waiting for the lock is not holding it: a band read made under it and
    sent after it was let go passed."""
    host_lock = WatchedLock()
    pump = WeishauptHeatPump(
        unit, _all_items(), WriteBudget(warn_at=0, limit=0), host_lock
    )
    reads = []
    for name in ("read_input_registers", "read_holding_registers"):
        monkeypatch.setattr(
            unit, name, _recorded(getattr(unit, name), reads, host_lock)
        )

    async with host_lock:
        polling = asyncio.create_task(pump.async_update())
        await until(lambda: host_lock.waited or reads)
        assert reads == []
    await polling

    assert reads
    assert all(reads), "a band read went out without the lock"


async def test_a_write_waits_while_the_web_interface_holds_the_controller(
    unit, monkeypatch
):
    host_lock = WatchedLock()
    pump = WeishauptHeatPump(
        unit, _all_items(), WriteBudget(warn_at=0, limit=0), host_lock
    )
    writes = []
    monkeypatch.setattr(
        unit, "write_register", _recorded(unit.write_register, writes, host_lock)
    )

    async with host_lock:
        writing = asyncio.create_task(pump.write(_row(pump, PV_SETPOINT), 1))
        await until(lambda: host_lock.waited or writes)
        assert writes == []

    assert await writing is True
    assert writes == [True], "the write went out without the lock"


SHORT_LIMIT_SECONDS = 0.5


async def test_waiting_for_the_web_interface_does_not_time_the_poll_out(
    hass, unit, monkeypatch
):
    """The poll's time limit counted the wait for the web interface too: a
    few slow web answers could time a healthy poll out."""
    monkeypatch.setattr(device, "BAND_TIMEOUT_SECONDS", SHORT_LIMIT_SECONDS)
    host_lock = WatchedLock()
    items = _all_items()
    pump = WeishauptHeatPump(unit, items, WriteBudget(warn_at=0, limit=0), host_lock)
    entry = MockConfigEntry(domain=CONST.DOMAIN, data={CONF.HOST: "127.0.0.1"})
    entry.add_to_hass(hass)
    coordinator = WeishauptModbusCoordinator(
        hass=hass, device=pump, api_items=items, config_entry=entry
    )

    async with host_lock:
        polling = asyncio.create_task(coordinator._async_update_data())
        await until(lambda: host_lock.waited)
        await asyncio.sleep(2 * SHORT_LIMIT_SECONDS)

    assert await polling


async def test_a_band_read_that_never_answers_is_cut_off(unit, monkeypatch):
    """The time limit moved inside the lock; it still has to end a read the
    link never answers, or the poll would hang for good."""
    monkeypatch.setattr(device, "BAND_TIMEOUT_SECONDS", SHORT_LIMIT_SECONDS)
    never = asyncio.Event()

    async def silent(*_args, **_kwargs):
        await never.wait()

    monkeypatch.setattr(unit, "read_input_registers", silent)
    pump = WeishauptHeatPump(
        unit, _all_items(), WriteBudget(warn_at=0, limit=0), asyncio.Lock()
    )

    reading = asyncio.create_task(pump.async_update())
    _, pending = await asyncio.wait({reading}, timeout=10 * SHORT_LIMIT_SECONDS)
    for task in pending:
        task.cancel()

    assert not pending, "the read was never cut off"
    assert isinstance(reading.exception(), TimeoutError)


async def test_a_fresh_read_before_a_dropped_write_fails_as_a_modbus_timeout(
    pump, unit, monkeypatch
):
    """The entities translate Modbus errors for the user; the read's own time
    limit raised a bare TimeoutError, and the service ended in an unknown
    error with a traceback."""
    monkeypatch.setattr(device, "BAND_TIMEOUT_SECONDS", SHORT_LIMIT_SECONDS)
    row = _row(pump, PV_SETPOINT)
    await pump.write(row, 5)
    never = asyncio.Event()

    async def silent(*_args, **_kwargs):
        await never.wait()

    monkeypatch.setattr(unit, "read_holding_registers", silent)

    with pytest.raises(ModbusTimeoutError):
        await pump.write(row, 5)


async def test_a_circuit_configuration_read_that_never_answers_is_cut_off(
    unit, monkeypatch
):
    """Like a band read, it holds the controller's lock; nothing tested that
    its own limit ends it."""
    monkeypatch.setattr(device, "BAND_TIMEOUT_SECONDS", SHORT_LIMIT_SECONDS)
    never = asyncio.Event()

    async def silent(*_args, **_kwargs):
        await never.wait()

    monkeypatch.setattr(unit, "read_holding_registers", silent)
    pump = WeishauptHeatPump(
        unit, _all_items(), WriteBudget(warn_at=0, limit=0), asyncio.Lock()
    )

    reading = asyncio.create_task(pump.circuit_configurations())
    _, pending = await asyncio.wait({reading}, timeout=10 * SHORT_LIMIT_SECONDS)
    for task in pending:
        task.cancel()

    assert not pending, "the circuit read was never cut off"
    assert isinstance(reading.exception(), ModbusTimeoutError)


async def test_the_entries_of_one_pump_share_its_lock(hass):
    """The web interface entry is a second entry for the same controller."""
    assert host_lock(hass, "pump") is host_lock(hass, "pump")
    assert host_lock(hass, "pump") is not host_lock(hass, "another pump")


# --- writes -------------------------------------------------------------------


async def test_a_changed_value_is_written_and_remembered(pump, unit):
    writes = []
    unit.on_write(writes.append)
    row = _row(pump, ROOM_SETPOINT)

    assert await pump.write(row, 42) is True

    assert [(event.address, event.values) for event in writes] == [
        (ROOM_SETPOINT, [42])
    ]
    assert row.state == 42
    assert pump.write_budget.total == 1


async def test_an_unchanged_value_is_not_written_again(pump, unit):
    writes = []
    unit.on_write(writes.append)
    unit.load_raw({"holding": {ROOM_SETPOINT: 42}})
    row = _row(pump, ROOM_SETPOINT)
    row.state = 42

    assert await pump.write(row, 42) is False

    assert writes == []
    assert pump.write_budget.total == 0


async def test_a_value_changed_at_the_panel_since_the_last_poll_is_written_back(
    pump, unit
):
    """The write compared with the last poll: 200 set at the panel to 220
    and set back to 200 from Home Assistant reported success and wrote
    nothing."""
    unit.load_raw({"holding": {CONSTANT_LOWERING: 200}})
    await pump.async_update()
    unit.load_raw({"holding": {CONSTANT_LOWERING: 220}})

    assert await pump.write(_row(pump, CONSTANT_LOWERING), 200) is True

    assert await unit.read_holding_registers(CONSTANT_LOWERING, 1) == [200]


async def test_a_setpoint_switched_off_at_the_panel_is_switched_back_on(pump, unit):
    unit.load_raw({"holding": {CONSTANT_LOWERING: 200}})
    await pump.async_update()
    unit.load_raw({"holding": {CONSTANT_LOWERING: 0x8000}})

    assert await pump.write(_row(pump, CONSTANT_LOWERING), 200) is True

    assert await unit.read_holding_registers(CONSTANT_LOWERING, 1) == [200]


async def test_a_setpoint_switched_on_at_the_panel_is_switched_off_again(pump, unit):
    unit.load_raw({"holding": {CONSTANT_LOWERING: 0x8000}})
    await pump.async_update()
    unit.load_raw({"holding": {CONSTANT_LOWERING: 215}})

    assert await pump.write_off(_row(pump, CONSTANT_LOWERING)) is True

    assert await unit.read_holding_registers(CONSTANT_LOWERING, 1) == [0x8000]


async def test_a_negative_temperature_is_written_as_twos_complement(pump, unit):
    writes = []
    unit.on_write(writes.append)

    await pump.write(_row(pump, BIVALENCE_TEMPERATURE), -50)

    assert writes[0].values == [65486]


async def test_concurrent_writes_share_one_daily_allowance(pump, unit, monkeypatch):
    """Two automations firing together, one write left for the day: both
    saw the allowance before either had used it, and both reached the wire.
    The backend serialises the wire, not the budget decision."""
    pump.write_budget.limit = 1
    rows = [_row(pump, 41104), _row(pump, 41105)]
    writes = []
    unit.on_write(writes.append)
    wire = asyncio.Lock()
    real_write = unit.write_register

    async def serialised_but_slow(address, value):
        async with wire:
            await asyncio.sleep(0)
            await real_write(address, value)

    monkeypatch.setattr(unit, "write_register", serialised_but_slow)
    outcomes = await asyncio.gather(
        *(pump.write(row, 1) for row in rows), return_exceptions=True
    )

    assert len(writes) == 1, outcomes
    assert sum(1 for outcome in outcomes if isinstance(outcome, WriteError)) == 1


async def test_the_daily_limit_refuses_the_write(pump, unit):
    pump.write_budget.limit = 1
    row = _row(pump, 41105)
    await pump.write(row, 210)

    with pytest.raises(WriteError, match="limit"):
        await pump.write(row, 220)

    assert row.state == 210


async def test_the_pv_setpoint_uses_none_of_the_eeprom_allowance(pump, unit):
    """Held in RAM (data-point list 83807301): with a daily limit, a PV
    automation used it up, and then neither a room setpoint nor the PV
    switch-off to 0 W went out."""
    pump.write_budget.limit = 1
    pv = _row(pump, PV_SETPOINT)
    for watts in (1200, 1800):
        await pump.write(pv, watts)
    await pump.write(_row(pump, ROOM_SETPOINT), 210)

    for watts in (2500, 0):
        await pump.write(pv, watts)

    assert pv.state == 0
    assert pump.write_budget.writes_today == 1


def _answering(error):
    def answer(_event):
        raise error

    return answer


@pytest.mark.parametrize(
    "lost",
    [
        ModbusTimeoutError("no answer"),
        ModbusConnectionError("Connection lost before response was received."),
        ModbusProtocolError("garbled answer"),
    ],
    ids=["timeout", "connection lost", "garbled answer"],
)
async def test_a_write_whose_answer_is_lost_is_counted(pump, unit, lost):
    """The request was sent and may have reached the EEPROM; only the answer
    is missing. Uncounted, a retry before the next poll wrote it twice."""
    unit.on_write(_answering(lost))

    with pytest.raises(type(lost)):
        await pump.write(_row(pump, ROOM_SETPOINT), 5)

    assert (pump.write_budget.total, pump.write_budget.writes_today) == (1, 1)


async def test_a_write_cancelled_on_its_way_is_counted_but_not_one_still_waiting(
    unit, monkeypatch
):
    """A script stopped while its write was on the wire skipped the count; a
    script stopped while the web interface held the controller sent nothing."""
    host_lock = WatchedLock()
    pump = WeishauptHeatPump(
        unit, _all_items(), WriteBudget(warn_at=0, limit=0), host_lock
    )
    sent = asyncio.Event()

    async def no_answer(_address, _value):
        sent.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(unit, "write_register", no_answer)

    async with host_lock:
        waiting = asyncio.create_task(pump.write(_row(pump, ROOM_SETPOINT), 5))
        await until(lambda: host_lock.waited)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert pump.write_budget.total == 0

    on_its_way = asyncio.create_task(pump.write(_row(pump, ROOM_SETPOINT), 5))
    await sent.wait()
    on_its_way.cancel()
    with pytest.raises(asyncio.CancelledError):
        await on_its_way
    assert (pump.write_budget.total, pump.write_budget.writes_today) == (1, 1)


@pytest.mark.parametrize(
    "refusal",
    [IllegalDataAddressError(), ClientClosedError("connection is closed")],
    ids=["exception answer", "closed client"],
)
async def test_a_write_that_reached_no_eeprom_is_not_counted(pump, unit, refusal):
    """An exception answer says the controller stored nothing; a closed
    client sends nothing at all."""
    unit.on_write(_answering(refusal))

    with pytest.raises(type(refusal)):
        await pump.write(_row(pump, ROOM_SETPOINT), 5)

    assert pump.write_budget.total == 0


async def test_a_read_only_register_cannot_be_written(pump, unit):
    with pytest.raises(AttributeError):
        await pump.write(_row(pump, OUTSIDE_TEMPERATURE), 1)


async def test_reaching_the_warning_threshold_is_logged_once(pump, unit, caplog):
    pump.write_budget.warn_at = 2
    row = _row(pump, ROOM_SETPOINT)

    for value in (1, 2, 3):
        await pump.write(row, value)

    assert caplog.text.count("register writes today") == 1


def test_a_calculated_sensor_is_not_a_register(unit):
    calc = ModbusItem(
        33103, "calc", FORMATS.NUMBER, TYPES.SENSOR_CALC, DEVICES.WP, "calc"
    )
    pump = WeishauptHeatPump(
        unit, [calc], WriteBudget(warn_at=0, limit=0), asyncio.Lock()
    )

    assert pump.items == []


H1_2_INPUT = 35103  # a switch input: digital off/on words


@pytest.mark.parametrize(("word", "state"), [(0x800A, 0), (0x800B, 1)])
async def test_a_switch_input_reads_as_off_or_on(pump, unit, word, state):
    """Live: 35103 answers 0x800A (digital OFF) on a pump that uses H1.2 as a
    switch input; read as a temperature that was -3275.8 degC (issue #43)."""
    unit.load_raw({"input": {H1_2_INPUT: word}})

    await pump.async_update()

    assert _row(pump, H1_2_INPUT).state == state
    assert _row(pump, H1_2_INPUT).is_invalid is False


@pytest.mark.parametrize("word", [0, 1, 0x8000, 0x8001, 0x80FF, 215])
async def test_a_switch_input_reads_no_other_word_as_a_state(pump, unit, word):
    """A WBB reads 0 in 35105, a mirror with no input behind it: within the
    0..1 range, it read as off for good."""
    unit.load_raw({"input": {H1_2_INPUT: word}})

    await pump.async_update()

    assert _row(pump, H1_2_INPUT).state is None


async def _hold_a_poll_after_the_setpoint(pump):
    """Start a poll and hold it in the band after the setpoint's, read already."""
    entered, release = asyncio.Event(), asyncio.Event()
    bands = list(pump._components)
    later_band = bands[bands.index(band_of(CONSTANT_LOWERING)) + 1]
    read_later_band = pump._components[later_band].async_update

    async def held_read():
        entered.set()
        await release.wait()
        await read_later_band()

    pump._components[later_band].async_update = held_read
    polling = asyncio.create_task(pump.async_update())
    await asyncio.wait_for(entered.wait(), timeout=5)
    return polling, release


async def test_a_confirmed_write_outlives_a_poll_that_read_before_it(pump, unit):
    """A poll reads its bands one by one and publishes them together. A write
    landing in between was published over: the switch came back on, and the
    next turn-on was skipped as a no-op because the revived state matched."""
    row = _row(pump, CONSTANT_LOWERING)
    unit.load_raw({"holding": {CONSTANT_LOWERING: 185}})
    await pump.async_update()
    polling, release = await _hold_a_poll_after_the_setpoint(pump)

    # The block in flight holds the controller: the write queues behind it
    # and goes before the poll's next block.
    switching_off = asyncio.create_task(pump.write_off(row))
    await asyncio.sleep(0)
    assert not switching_off.done()
    release.set()
    await polling

    assert await switching_off is True
    assert (row.state, row.is_off) == (None, True), "the poll revived a stale value"
    assert await unit.read_holding_registers(CONSTANT_LOWERING, 1) == [0x8000]


async def test_a_value_written_during_a_poll_outlives_that_poll(pump, unit):
    """The value's sibling of the switch-off above: the poll read 200 before
    the write of 215, and nothing tested that it does not publish 200."""
    row = _row(pump, CONSTANT_LOWERING)
    unit.load_raw({"holding": {CONSTANT_LOWERING: 200}})
    await pump.async_update()
    polling, release = await _hold_a_poll_after_the_setpoint(pump)

    writing = asyncio.create_task(pump.write(row, 215))
    await asyncio.sleep(0)
    release.set()
    await polling

    assert await writing is True
    assert row.state == 215, "the poll published its older reading over the write"


async def test_a_write_during_a_poll_survives_its_band_being_refused(pump, unit):
    row = _row(pump, CONSTANT_LOWERING)
    unit.load_raw({"holding": {CONSTANT_LOWERING: 200}})
    await pump.async_update()
    refuse_band(unit, CONSTANT_LOWERING)
    polling, release = await _hold_a_poll_after_the_setpoint(pump)
    # The poll has its reading of the band, without the setpoint; the
    # controller takes the write all the same.
    serve_registers(unit, "holding", [CONSTANT_LOWERING])

    writing = asyncio.create_task(pump.write(row, 215))
    await asyncio.sleep(0)
    release.set()
    await polling

    assert await writing is True
    assert pump.states[band_of(CONSTANT_LOWERING)].state is BandState.ABSENT
    assert row.state == 215, "the refused band's poll wiped the write it did not read"
    assert row.is_invalid is False


async def test_a_write_shields_only_the_poll_it_landed_in(pump, unit):
    """The next poll after a write takes the controller's value again."""
    row = _row(pump, CONSTANT_LOWERING)
    unit.load_raw({"holding": {CONSTANT_LOWERING: 200}})
    await pump.async_update()
    await pump.write(row, 215)
    unit.load_raw({"holding": {CONSTANT_LOWERING: 220}})

    await pump.async_update()

    assert row.state == 220, "a write long done still hid the controller's value"


async def test_a_queued_turn_on_does_not_restore_a_superseded_setpoint(pump, unit):
    """The switch read last_setting before queueing for the write lock, so a
    number write that finished first was undone by the older snapshot - and
    the register took a second EEPROM write to get there."""
    row = _row(pump, CONSTANT_LOWERING)
    row.state = row.last_setting = 50
    writes = []
    unit.on_write(writes.append)
    holding, release = asyncio.Event(), asyncio.Event()
    write_word = pump._write_word

    async def held_write(item, word):
        holding.set()
        await release.wait()
        await write_word(item, word)

    pump._write_word = held_write
    first = asyncio.create_task(pump.write(row, 80))
    await asyncio.wait_for(holding.wait(), timeout=5)
    queued = asyncio.create_task(pump.write(row, lambda: row.last_setting or 0))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, queued)

    assert row.state == 80, "the older remembered value came back"
    assert [event.values for event in writes] == [[80]], "one write, not two"


@pytest.mark.parametrize("word", [1, 0x8000])
async def test_a_setpoint_with_no_demand_is_off_not_a_tenth_of_a_degree(
    pump, unit, word
):
    """The data-point list reads 1 and -32768 on a setpoint register as "no
    setpoint demand active". Decoded as a temperature, the heating circuit
    showed a flow setpoint of 0.1 degC for a whole summer day."""
    unit.load_raw({"input": {FLOW_SETPOINT: word}})

    await pump.async_update()

    row = _row(pump, FLOW_SETPOINT)
    assert row.state is None
    assert row.is_off is True, "no demand is a state of the setpoint, not a fault"
    assert row.is_invalid is False


@pytest.mark.parametrize(("word", "state"), [(49, None), (50, 50), (5000, 5000)])
async def test_a_setpoint_is_a_reading_only_from_five_degrees_up(
    pump, unit, word, state
):
    """The list gives 50...5000 as the setpoint domain, not the sensor's."""
    unit.load_raw({"input": {FLOW_SETPOINT: word}})

    await pump.async_update()

    row = _row(pump, FLOW_SETPOINT)
    assert row.state == state
    assert row.is_off is False


def test_no_writable_row_lies_in_the_pump_band():
    """Guard: a pump with the shorter block keeps its settings one register
    lower, and a write goes to the WBB's address - its neighbour there."""
    first, last = band_of(43101)
    writable = [
        item.address
        for item in _all_items()
        if first <= item.address <= last
        and item.type not in (hpconst.TYPES.NUMBER_RO, hpconst.TYPES.SENSOR)
    ]
    assert writable == []
