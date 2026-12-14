"""Refuse reads the way a Weishaupt controller does.

A read covering a refused register is answered with the byte count where the
exception code belongs, 2 x the register count: code 2 for one register,
16 for eight. The library mock raises one fixed error per address, so this
wraps its read check. The link check stays first: a dead link answers
nothing, refused or not.
"""

from collections.abc import Iterable

from modbus_connection import ModbusExceptionError
from modbus_connection.mock import MockModbusUnit

from custom_components.weishaupt_modbus.weishaupt_modbus_api.band_reads import (
    BUSY_WIDTH,
)
from custom_components.weishaupt_modbus.weishaupt_modbus_api.device import (
    HOLDING_REGISTERS,
    band_of,
)


def _refused(unit: MockModbusUnit) -> dict[str, set[int]]:
    """The unit's refused addresses per space, installing the check once."""
    store: dict[str, set[int]] | None = getattr(unit, "refused_registers", None)
    if store is not None:
        return store
    store = {"input": set(), "holding": set()}
    unit.refused_registers = store
    check_failures = unit._raise_if_read_fails

    def check(register_type: str, address: int, count: int) -> None:
        if unit._request_failure is not None:
            raise unit._request_failure
        span = range(address, address + count)
        if any(register in store.get(register_type, ()) for register in span):
            if count == BUSY_WIDTH:
                raise AssertionError(
                    f"refused 3-register read at {address}: "
                    "the library would retry it for 60 s"
                )
            raise ModbusExceptionError.from_code(2 * count)
        check_failures(register_type, address, count)

    unit._raise_if_read_fails = check
    return store


def refuse_registers(
    unit: MockModbusUnit, space: str, addresses: Iterable[int]
) -> None:
    """The controller lacks these registers."""
    _refused(unit)[space].update(addresses)


def serve_registers(unit: MockModbusUnit, space: str, addresses: Iterable[int]) -> None:
    """The controller serves these registers again."""
    _refused(unit)[space].difference_update(addresses)


def band_addresses(address: int) -> tuple[str, range]:
    """The register space and every address of the band holding ``address``."""
    first, last = band_of(address)
    space = "holding" if first in HOLDING_REGISTERS else "input"
    return space, range(first, last + 1)


def refuse_band(unit: MockModbusUnit, address: int) -> None:
    """The controller refuses every register of the band holding ``address``."""
    space, addresses = band_addresses(address)
    refuse_registers(unit, space, addresses)


def serve_band(unit: MockModbusUnit, address: int) -> None:
    """The controller serves the band holding ``address`` again."""
    space, addresses = band_addresses(address)
    serve_registers(unit, space, addresses)
