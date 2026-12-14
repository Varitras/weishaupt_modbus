"""The heat pump over a modbus-connection unit, built from the register table.

The controller serves its registers in bands (see BANDS). A block read that
crosses a band end is answered with a broken exception frame, so every band
is its own component and one block read; a band the pump does not have
(a second heat source on a model without one) answers an exception and is
marked absent, and a band it serves only in part is read in the stretches
it serves (see band_reads). The unit itself - the socket, the lock, reconnects -
belongs to Home Assistant's modbus integration.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable
import logging
from typing import Any

from modbus_connection import (
    ClientClosedError,
    ModbusError,
    ModbusExceptionError,
    ModbusTimeoutError,
    ModbusUnit,
)
from modbus_connection.model import Component

from .band_reads import (
    PUMP_BAND,
    Band,
    BandReader,
    BandReading,
    BandState,
    PumpBandReader,
    field_name,
)
from .const import EEPROM_WRITE_RATING, SETPOINT_OFF_SIGNED
from .exceptions import SystemBandRefused, WriteError
from .fields import NO_SENSOR, OFF, field_for
from .hpconst import TYPES, ModbusItem
from .write_budget import WriteBudget

_LOGGER = logging.getLogger(__name__)

CIRCUITS = 5
CIRCUIT_STRIDE = 100
# How the controller sets circuit 1 up; circuit n sits CIRCUIT_STRIDE * (n - 1) above.
CIRCUIT_CONFIGURATION = 41101

# The contiguous address ranges the controller serves, from the Weishaupt
# register lists and a scan of a WBB (2026-07). Heating circuits 2-5 sit
# 100, 200, 300, 400 above circuit 1. A read must never cross a band end.
# No band is 3 registers wide: a refused block answers code 2 x its count,
# and code 6 is "busy", which the library retries until the read times out.
# The 2nd heat source registers are read one by one: models place them
# differently, and some refuse 44105/44106.
BANDS: tuple[Band, ...] = (
    (30001, 30006),
    (40001, 40002),
    *(
        (31101 + CIRCUIT_STRIDE * circuit, 31106 + CIRCUIT_STRIDE * circuit)
        for circuit in range(CIRCUITS)
    ),
    *(
        (41101 + CIRCUIT_STRIDE * circuit, 41112 + CIRCUIT_STRIDE * circuit)
        for circuit in range(CIRCUITS)
    ),
    (32101, 32102),
    (42101, 42105),
    (33101, 33111),
    (33126, 33126),
    (43101, 43110),
    (34101, 34107),
    *((address, address) for address in range(44101, 44107)),
    (35101, 35108),
    (45101, 45108),
    *((36001 + 100 * group, 36004 + 100 * group) for group in range(1, 8)),
    (36801, 36801),
)
HOLDING_REGISTERS = range(40000, 50000)
# Outside temperature to operating status: every Weishaupt serves these.
SYSTEM_BAND: Band = (30001, 30006)
# Ends a band read that hangs. The library gives up on the first block the
# link cannot serve, so a healthy read never comes near it. Timed inside the
# controller's lock: waiting for the web interface is not the link failing.
BAND_TIMEOUT_SECONDS = 60
# A register holds 16 bits; a negative value goes in as its two's complement.
WORD_MASK = 0xFFFF


def band_of(address: int) -> Band:
    """The band an address lies in.

    Raises ValueError for an address outside every band: a table row that
    would be read from a block the controller refuses.
    """
    for band in BANDS:
        if band[0] <= address <= band[1]:
            return band
    raise ValueError(f"register {address} lies in no known band")


async def read_word(unit: ModbusUnit, host_lock: asyncio.Lock, address: int) -> int:
    """One holding register, under the controller's lock like a band read."""
    try:
        async with host_lock, asyncio.timeout(BAND_TIMEOUT_SECONDS):
            words = await unit.read_holding_registers(address, 1)
    except ModbusError:
        raise
    except TimeoutError as err:
        # A Modbus error, not a bare timeout: the writes that read first
        # translate it for the user, and the setup retries on it.
        raise ModbusTimeoutError(f"register {address}: no answer") from err
    return words[0]


def _after_the_system_band(band: Band) -> bool:
    """Sort key: the system band first, the others in table order."""
    return band != SYSTEM_BAND


def _mark_absent(row: ModbusItem) -> None:
    row.state = None
    row.is_invalid = True
    row.is_off = False


def _apply(row: ModbusItem, value: Any) -> None:
    """What one decoded word means for the row: absent, off, or a value."""
    row.is_invalid = value is NO_SENSOR
    row.is_off = value is OFF
    row.state = None if row.is_invalid or row.is_off else value
    if row.state is not None:
        row.last_setting = row.state


class WeishauptHeatPump:
    """Reads the table's registers band by band; writes one at a time.

    A band the pump serves only in part is read in the parts it serves.
    """

    def __init__(
        self,
        unit: ModbusUnit,
        items: list[ModbusItem],
        write_budget: WriteBudget,
        host_lock: asyncio.Lock,
    ) -> None:
        """Group the register rows by band and build a component per band."""
        self.items = [item for item in items if item.type != TYPES.SENSOR_CALC]
        self._unit = unit
        self.write_budget = write_budget
        # The controller also serves the web interface, and the two never ask
        # it at once. Held per block and per write, not per poll, so a write
        # still lands between the blocks of a poll.
        self._host_lock = host_lock
        # The budget decision and the write it guards are one operation: two
        # automations firing together both saw one allowance left and both
        # wrote. The backend's own lock serialises the wire, not this.
        self._write_lock = asyncio.Lock()
        # A poll reads its bands one after another and publishes them all at
        # the end. A write landing in between is newer than the read it would
        # be overwritten by, so the poll skips those registers.
        self._written_while_polling: set[int] = set()
        self.states: dict[Band, BandReading] = {}
        self._components: dict[Band, Component] = {}
        self._readers: dict[Band, BandReader | PumpBandReader] = {}
        self._rows: dict[Band, list[ModbusItem]] = defaultdict(list)
        for item in self.items:
            self._rows[band_of(item.address)].append(item)
        for band, rows in self._rows.items():
            space = "holding" if band[0] in HOLDING_REGISTERS else "input"
            component_class = type(
                f"Band{band[0]}",
                (Component,),
                {
                    "register_space": space,
                    **{field_name(row.address): field_for(row) for row in rows},
                },
            )
            self._components[band] = component_class(unit)
            self._readers[band] = self._reader(band, rows)
            self.states[band] = BandReading.initial()

    def _reader(
        self, band: Band, rows: list[ModbusItem]
    ) -> BandReader | PumpBandReader:
        if band == PUMP_BAND:
            return PumpBandReader(self._unit, self._components[band], rows)
        return BandReader(
            self._unit,
            self._components[band],
            rows,
            may_fall_back=band != SYSTEM_BAND,
        )

    async def async_update(self) -> None:
        """Read every band; what the pump refuses is absent, not an error.

        A link problem (ModbusConnectionError, ModbusTimeoutError) propagates:
        that is the coordinator's failed refresh, not an absent module. So
        does a refused system band: a wrong device under the address answered
        every block with an exception and counted as a healthy poll.
        """
        # Read everything first, apply afterwards: the rows are what the
        # entities show, and a poll that fails halfway used to leave them
        # half new, half old - published as if the poll had succeeded.
        served: dict[Band, BandReading] = {}
        self._written_while_polling.clear()
        for band in sorted(self._readers, key=_after_the_system_band):
            reading = await self._readers[band].read(
                self._host_lock, BAND_TIMEOUT_SECONDS, self.states[band]
            )
            # Before any other band: a wrong device refuses them all, and each
            # asked register by register cost some 200 requests a poll.
            if band == SYSTEM_BAND and reading.state is not BandState.WHOLE:
                raise SystemBandRefused(
                    f"registers {SYSTEM_BAND[0]}-{SYSTEM_BAND[1]} refused; "
                    "is this a Weishaupt controller?"
                )
            served[band] = reading
        for band, reading in served.items():
            self._publish(band, reading)

    def _publish(self, band: Band, reading: BandReading) -> None:
        """Hand one band's reading to its rows; a row it did not serve is absent."""
        self._log_change(band, self.states[band], reading)
        self.states[band] = reading
        for row in self._rows[band]:
            if self._superseded(row):
                continue
            if row.address in reading.values:
                _apply(row, reading.values[row.address])
            else:
                _mark_absent(row)

    def _log_change(
        self, band: Band, previous: BandReading, reading: BandReading
    ) -> None:
        """One line when the band's state changes, none on a poll like the last."""
        unchanged = reading.state is previous.state and reading.runs == previous.runs
        if unchanged:
            return
        if reading.state is BandState.PARTIAL:
            registers = len({row.address for row in self._rows[band]})
            _LOGGER.info(
                "Registers %d-%d partly served: %d of %d",
                *band,
                len(reading.values),
                registers,
            )
        if reading.state is BandState.ABSENT:
            _LOGGER.info("Registers %d-%d not served: %s", *band, reading.refusal)
        if reading.state is BandState.SHORT:
            _LOGGER.info("Registers %d-%d served as the shorter pump block", *band)
        if reading.state is BandState.WHOLE:
            _LOGGER.info("Registers %d-%d served again", *band)

    def _superseded(self, row: ModbusItem) -> bool:
        """Whether a write landed on this register while the poll was reading.

        The poll publishes every band at the end, so its reading of a written
        register is older than the write and must not replace it.
        """
        return row.address in self._written_while_polling

    async def write(
        self,
        item: ModbusItem,
        value: int | Callable[[], int],
        check: Callable[[], None] | None = None,
    ) -> bool:
        """Write a raw register word; False when it was already active.

        The EEPROM is rated for EEPROM_WRITE_RATING writes, so an unchanged
        value is not written again and the daily limit is honoured.

        `check` runs inside the lock and may raise to refuse the write, and a
        callable `value` is resolved there too. Whatever a caller decides
        before calling was decided against a register another write may be
        holding the lock to change: the switch restored a setpoint a newer
        number write had already replaced.
        """
        async with self._write_lock:
            if check is not None:
                check()
            if callable(value):
                value = value()
            unchanged = item.state is not None and item.state == value
            if unchanged and await self._holds(item.address, value):
                _LOGGER.debug(
                    "Register %d already holds %d, not written", item.address, value
                )
                return False
            await self._write_word(item, value)
            item.state = value
            item.is_off = False
            item.last_setting = value
            self._written_while_polling.add(item.address)
            return True

    async def write_off(self, item: ModbusItem) -> bool:
        """Switch a setpoint off (its off word); False when it already was."""
        async with self._write_lock:
            if item.is_off and await self._holds(item.address, SETPOINT_OFF_SIGNED):
                return False
            await self._write_word(item, SETPOINT_OFF_SIGNED)
            item.state = None
            item.is_off = True
            self._written_while_polling.add(item.address)
            return True

    async def _write_word(self, item: ModbusItem, word: int) -> None:
        # The allowance guards the EEPROM; a register held in RAM uses none.
        counted = not item.params.get("in_ram", False)
        if counted and not self.write_budget.allows_write():
            raise WriteError(self.write_budget.limit, item.address)
        component = self._components[band_of(item.address)]
        # A caller cancelled while waiting for the lock sent nothing.
        async with self._host_lock:
            try:
                await component.write(field_name(item.address), word)
            except ModbusExceptionError, ClientClosedError:
                raise
            except ModbusError, asyncio.CancelledError:
                # The request went out and only its answer is missing, or the
                # caller stopped waiting for it: it may have reached the
                # EEPROM. A connect that failed before sending raises the same
                # types, so that one counts too.
                if counted:
                    self._count_write()
                raise
        if counted:
            self._count_write()

    def _count_write(self) -> None:
        if self.write_budget.record_write():
            _LOGGER.warning(
                "%d register writes today. The EEPROM is rated for %d writes "
                "in total; check the automations that set values",
                self.write_budget.writes_today,
                EEPROM_WRITE_RATING,
            )

    async def circuit_configurations(self) -> dict[int, int | None]:
        """How the controller sets up circuits 2-5 (41x01); None where refused.

        Read for every circuit, not only the ones the entry polls: comparing
        the two is the point. A refused band (circuit 5 on a WBB) has no
        configuration to compare.
        """
        configurations: dict[int, int | None] = {}
        for circuit in range(2, CIRCUITS + 1):
            address = CIRCUIT_CONFIGURATION + CIRCUIT_STRIDE * (circuit - 1)
            try:
                configurations[circuit] = await self._read_word(address)
            except ModbusExceptionError:
                configurations[circuit] = None
        return configurations

    async def _holds(self, address: int, value: int) -> bool:
        """Whether the controller holds the value now, not as last polled.

        Asked only before a write is dropped as unchanged: a change made at
        the controller's panel since the last poll is not in the cache.
        """
        return await self._read_word(address) == value & WORD_MASK

    async def _read_word(self, address: int) -> int:
        return await read_word(self._unit, self._host_lock, address)

    def serves(self, item: ModbusItem) -> bool:
        """Whether the pump answered this row's own register on the last poll."""
        return item.address in self.states[band_of(item.address)].values

    def register_read_for(self, item: ModbusItem) -> int | None:
        """The register the row was read from at the last poll; None if not served."""
        return self.states[band_of(item.address)].register_of(item.address)

    def value_of(self, address: int) -> Any:
        """The last value read for a register, None when absent or unread."""
        return next((row.state for row in self.items if row.address == address), None)
