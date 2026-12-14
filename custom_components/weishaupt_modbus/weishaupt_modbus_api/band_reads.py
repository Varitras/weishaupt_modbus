"""Reading a band the controller serves only in part.

The controller refuses a whole block when one register in it is missing: a
WSB 8 lacks 35105/35106 and 45105/45106 of bands a WBB serves whole. After
such a refusal the band's registers are asked one at a time once, and the
stretches that answered are read as blocks from then on, until one of them
is refused or the band answers whole again. Nothing is stored: a load
learns it again in one poll.

The pump block is the exception: a WSB 8 and a WGB 8 serve it one register
shorter, and read register by register its rows would show their
neighbours' values. It is read whole or in that shorter form, never singly.
"""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from modbus_connection import IllegalDataAddressError, ModbusExceptionError, ModbusUnit
from modbus_connection.model import Component

from .fields import field_for
from .hpconst import ModbusItem

Band = tuple[int, int]
# A refused block answers with 2 x its register count where the exception
# code belongs; for three registers that is 6, "busy", which the library
# retries for a minute before it gives up. No stretch is read three wide.
BUSY_WIDTH = 3
# A WSB 8 and a WGB 8 refuse 43110 and keep their pump settings one register
# lower than a WBB: a WSB 8's display matched its powers there (2026-11), and
# a WGB 8 holds the WBB's three flow setpoints at 43107-43109. Neither has
# the start mode, so that row shows nothing rather than a neighbour's value.
PUMP_BAND: Band = (43101, 43110)
SHORTER_PUMP_BAND: Band = (43101, 43109)
ROW_THE_SHORTER_BAND_LACKS = 43103


class BandState(Enum):
    """How the controller served a band at the last poll."""

    WHOLE = "whole"
    PARTIAL = "partial"
    ABSENT = "absent"
    # Only the pump band: served as the shorter block.
    SHORT = "short"


@dataclass(frozen=True)
class BandReading:
    """One poll's reading of a band: its state and the value of each served row.

    A row address missing from `values` was not served. `registers` names the
    register a served row was read from where that is not its own address
    (the shorter pump block). `refusal` names the error a whole-band read was
    refused with, for the log.
    """

    state: BandState
    runs: tuple[Band, ...] = ()
    values: Mapping[int, Any] = field(default_factory=dict)
    refusal: str = ""
    registers: Mapping[int, int] = field(default_factory=dict)

    def register_of(self, address: int) -> int | None:
        """The register the row at `address` was read from; None if not served."""
        if address not in self.values:
            return None
        return self.registers.get(address, address)

    @classmethod
    def initial(cls) -> BandReading:
        """Before the first poll a band counts as whole, as it is on a WBB."""
        return cls(BandState.WHOLE)


def field_name(address: int) -> str:
    """The component field of a register."""
    return f"register_{address}"


def runs_of(addresses: Iterable[int]) -> tuple[Band, ...]:
    """The stretches of consecutive addresses; one of three becomes 2 + 1."""
    runs: list[Band] = []
    for address in sorted(addresses):
        if runs and runs[-1][1] == address - 1:
            runs[-1] = (runs[-1][0], address)
        else:
            runs.append((address, address))
    return tuple(piece for run in runs for piece in _readable(run))


async def read_block(
    component: Component, host_lock: asyncio.Lock, timeout_seconds: float
) -> None:
    """One request, under the controller's lock and the band time limit."""
    async with host_lock, asyncio.timeout(timeout_seconds):
        await component.async_update()


def values_of(component: Component, addresses: Iterable[int]) -> dict[int, Any]:
    """The decoded value of each register the component read."""
    return {address: getattr(component, field_name(address)) for address in addresses}


def _readable(run: Band) -> tuple[Band, ...]:
    first, last = run
    if last - first + 1 != BUSY_WIDTH:
        return (run,)
    return ((first, first + 1), (last, last))


class BandReader:
    """Reads one band: whole, in learned stretches, or register by register."""

    def __init__(
        self,
        unit: ModbusUnit,
        component: Component,
        rows: Sequence[ModbusItem],
        *,
        may_fall_back: bool,
    ) -> None:
        """Read `component` as the band's block.

        `may_fall_back` is False for a band that must be served whole (the
        system band).
        """
        self._unit = unit
        self.component = component
        self._addresses = tuple(sorted({row.address for row in rows}))
        self._may_fall_back = may_fall_back and len(self._addresses) > 1
        self._stretches: dict[Band, Component] = {}

    async def read(
        self,
        host_lock: asyncio.Lock,
        timeout_seconds: float,
        previous: BandReading,
    ) -> BandReading:
        """The band as served at this poll. Link and protocol errors propagate."""
        try:
            await read_block(self.component, host_lock, timeout_seconds)
        except ModbusExceptionError as refusal:
            return await self._fall_back(
                host_lock, timeout_seconds, previous, type(refusal).__name__
            )
        return BandReading(
            BandState.WHOLE, values=values_of(self.component, self._addresses)
        )

    async def _fall_back(
        self,
        host_lock: asyncio.Lock,
        timeout_seconds: float,
        previous: BandReading,
        refusal: str,
    ) -> BandReading:
        absent = BandReading(BandState.ABSENT, refusal=refusal)
        # A band that served nothing stays absent for the load: probing it
        # register by register every poll would cost a pump without a second
        # heat source seven requests where one did.
        if not self._may_fall_back or previous.state is BandState.ABSENT:
            return absent
        if previous.state is BandState.PARTIAL:
            values = await self._read_runs(host_lock, timeout_seconds, previous.runs)
            if values is not None:
                return BandReading(BandState.PARTIAL, previous.runs, values, refusal)
        values = await self._read_singly(host_lock, timeout_seconds)
        if not values:
            return absent
        return BandReading(BandState.PARTIAL, runs_of(values), values, refusal)

    async def _read_runs(
        self,
        host_lock: asyncio.Lock,
        timeout_seconds: float,
        runs: tuple[Band, ...],
    ) -> dict[int, Any] | None:
        """The values of every run, or None when one of them is refused."""
        values: dict[int, Any] = {}
        for run in runs:
            stretch = self._stretch(run)
            try:
                await read_block(stretch, host_lock, timeout_seconds)
            except ModbusExceptionError:
                return None
            values.update(values_of(stretch, self._addresses_in(run)))
        return values

    async def _read_singly(
        self, host_lock: asyncio.Lock, timeout_seconds: float
    ) -> dict[int, Any]:
        values: dict[int, Any] = {}
        for address in self._addresses:
            single = self._stretch((address, address))
            try:
                await read_block(single, host_lock, timeout_seconds)
            except ModbusExceptionError:
                continue
            values.update(values_of(single, (address,)))
        return values

    def _stretch(self, run: Band) -> Component:
        """A copy of the band's block that reads only the rows of `run`."""
        if run not in self._stretches:
            stretch = type(self.component)(self._unit)
            stretch.restrict_fields(
                field_name(address) for address in self._addresses_in(run)
            )
            self._stretches[run] = stretch
        return self._stretches[run]

    def _addresses_in(self, run: Band) -> tuple[int, ...]:
        first, last = run
        return tuple(address for address in self._addresses if first <= address <= last)


def _register_in_shorter_pump_band(address: int) -> int:
    """Where the shorter pump block keeps a row: one lower after the gap."""
    if address < ROW_THE_SHORTER_BAND_LACKS:
        return address
    return address - 1


def _field_in_shorter_pump_band(row: ModbusItem) -> Any:
    """The row's field as the shorter pump block serves it."""
    moved = copy.copy(row)
    moved.address = _register_in_shorter_pump_band(row.address)
    return field_for(moved)


class PumpBandReader:
    """Reads the pump band whole, or as the shorter block a WSB or WGB serves.

    The shorter form counts only when 43110 alone is refused with code 2, as
    a pump without it answers: a WBB refusing its block once for another
    reason must not show its settings one row off.
    """

    def __init__(
        self, unit: ModbusUnit, component: Component, rows: Sequence[ModbusItem]
    ) -> None:
        """Read `component` as the band's block."""
        self.component = component
        self._addresses = tuple(sorted({row.address for row in rows}))
        served = [row for row in rows if row.address != ROW_THE_SHORTER_BAND_LACKS]
        shorter_class = type(
            f"Band{SHORTER_PUMP_BAND[0]}Shorter",
            (Component,),
            {
                "register_space": component.register_space,
                **{
                    field_name(row.address): _field_in_shorter_pump_band(row)
                    for row in served
                },
            },
        )
        self._shorter = shorter_class(unit)
        self._shorter_addresses = tuple(sorted({row.address for row in served}))
        self._end = type(component)(unit)
        self._end.restrict_fields([field_name(PUMP_BAND[1])])

    async def read(
        self,
        host_lock: asyncio.Lock,
        timeout_seconds: float,
        previous: BandReading,
    ) -> BandReading:
        """The band as served at this poll. Link and protocol errors propagate."""
        try:
            await read_block(self.component, host_lock, timeout_seconds)
        except ModbusExceptionError as refusal:
            return await self._read_shorter(
                host_lock, timeout_seconds, type(refusal).__name__
            )
        values = values_of(self.component, self._addresses)
        return BandReading(BandState.WHOLE, values=values)

    async def _read_shorter(
        self, host_lock: asyncio.Lock, timeout_seconds: float, refusal: str
    ) -> BandReading:
        absent = BandReading(BandState.ABSENT, refusal=refusal)
        if not await self._lacks_its_end(host_lock, timeout_seconds):
            return absent
        try:
            await read_block(self._shorter, host_lock, timeout_seconds)
        except ModbusExceptionError:
            return absent
        values = values_of(self._shorter, self._shorter_addresses)
        registers = {
            address: _register_in_shorter_pump_band(address)
            for address in self._shorter_addresses
        }
        return BandReading(BandState.SHORT, values=values, registers=registers)

    async def _lacks_its_end(
        self, host_lock: asyncio.Lock, timeout_seconds: float
    ) -> bool:
        try:
            await read_block(self._end, host_lock, timeout_seconds)
        except IllegalDataAddressError:
            return True
        except ModbusExceptionError:
            return False
        return False
