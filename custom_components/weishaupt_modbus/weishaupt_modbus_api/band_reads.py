"""Reading a band the controller serves only in part.

The controller refuses a whole block when one register in it is missing: a
WSB 8 lacks 35105/35106 and 45105/45106 of bands a WBB serves whole. After
such a refusal the band's registers are asked one at a time once, and the
stretches that answered are read as blocks from then on, until one of them
is refused or the band answers whole again. Nothing is stored: a load
learns it again in one poll.
"""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from modbus_connection import ModbusExceptionError, ModbusUnit
from modbus_connection.model import Component

from .hpconst import ModbusItem

Band = tuple[int, int]
# A refused block answers with 2 x its register count where the exception
# code belongs; for three registers that is 6, "busy", which the library
# retries for a minute before it gives up. No stretch is read three wide.
BUSY_WIDTH = 3


class BandState(Enum):
    """How the controller served a band at the last poll."""

    WHOLE = "whole"
    PARTIAL = "partial"
    ABSENT = "absent"


@dataclass(frozen=True)
class BandReading:
    """One poll's reading of a band: its state and the value of each served row.

    A row address missing from `values` was not served. `refusal` names the
    error a whole-band read was refused with, for the log.
    """

    state: BandState
    runs: tuple[Band, ...] = ()
    values: Mapping[int, Any] = field(default_factory=dict)
    refusal: str = ""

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
            await self._read_block(self.component, host_lock, timeout_seconds)
        except ModbusExceptionError as refusal:
            return await self._fall_back(
                host_lock, timeout_seconds, previous, type(refusal).__name__
            )
        return BandReading(
            BandState.WHOLE, values=self._values(self.component, self._addresses)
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
                await self._read_block(stretch, host_lock, timeout_seconds)
            except ModbusExceptionError:
                return None
            values.update(self._values(stretch, self._in(run)))
        return values

    async def _read_singly(
        self, host_lock: asyncio.Lock, timeout_seconds: float
    ) -> dict[int, Any]:
        values: dict[int, Any] = {}
        for address in self._addresses:
            single = self._stretch((address, address))
            try:
                await self._read_block(single, host_lock, timeout_seconds)
            except ModbusExceptionError:
                continue
            values.update(self._values(single, (address,)))
        return values

    @staticmethod
    async def _read_block(
        component: Component, host_lock: asyncio.Lock, timeout_seconds: float
    ) -> None:
        async with host_lock, asyncio.timeout(timeout_seconds):
            await component.async_update()

    def _stretch(self, run: Band) -> Component:
        """A copy of the band's block that reads only the rows of `run`."""
        if run not in self._stretches:
            stretch = type(self.component)(self._unit)
            stretch.restrict_fields(field_name(address) for address in self._in(run))
            self._stretches[run] = stretch
        return self._stretches[run]

    def _in(self, run: Band) -> tuple[int, ...]:
        first, last = run
        return tuple(a for a in self._addresses if first <= a <= last)

    @staticmethod
    def _values(component: Component, addresses: Iterable[int]) -> dict[int, Any]:
        return {
            address: getattr(component, field_name(address)) for address in addresses
        }
