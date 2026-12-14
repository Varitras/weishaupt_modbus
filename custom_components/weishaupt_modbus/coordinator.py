"""The Update Coordinator for the ModbusItems."""

from collections.abc import Mapping
from datetime import timedelta
import logging
from typing import Any

from modbus_connection import ModbusConnectionError, ModbusError, ModbusTimeoutError

from custom_components.weishaupt_modbus.weishaupt_modbus_api.const import (
    CIRCUIT_OFF,
    DEFAULT_WRITE_LIMIT_PER_DAY,
    DEFAULT_WRITE_WARNING_PER_DAY,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .configentry import MyConfigEntry
from .const import CONF, CONST, DeviceConstants
from .items import ModbusItem
from .migrate_helpers import device_postfix, unique_id_from_parts
from .outage import ExpectedOutage, log_expected_outages_at_info
from .weishaupt_modbus_api.device import WeishauptHeatPump
from .weishaupt_modbus_api.hpconst import HZ_KONFIGURATION
from .weishaupt_modbus_api.layout import EP_ROW_NAMES, LIMIT_ROW_NAME, W2Layout
from .weishaupt_modbus_api.write_budget import WriteBudget

_LOGGER = logging.getLogger(__name__)

# Heating circuit -> the entry's switch for it; circuit 1 is always polled.
CIRCUIT_SWITCHES = {2: CONF.HK2, 3: CONF.HK3, 4: CONF.HK4, 5: CONF.HK5}
CIRCUIT_DEVICE_SWITCHES = {
    DeviceConstants.HZ2: CONF.HK2,
    DeviceConstants.HZ3: CONF.HK3,
    DeviceConstants.HZ4: CONF.HK4,
    DeviceConstants.HZ5: CONF.HK5,
}
NOT_ENABLED_ISSUE = "circuit_not_enabled"
OFF_AT_CONTROLLER_ISSUE = "circuit_off_at_controller"
DOCUMENTED_SETUPS = frozenset(status.number for status in HZ_KONFIGURATION)

# A short outage keeps the last values; only a longer one takes every entity
# to unavailable. Counted from the first failed poll after a good one, so
# entities go unavailable on the fourth failed poll in a row - and never
# before the first refresh has produced values to keep.
FAILED_POLLS_TOLERATED = 3
# No answer at all: the pump switched off, or the link down. A band read that
# hangs ends in a bare TimeoutError, which is not that.
UNREACHABLE = (ModbusTimeoutError, ModbusConnectionError)


def check_configured(modbus_item: ModbusItem, config_entry: MyConfigEntry) -> bool:
    """Whether the entry enables the circuit this item belongs to."""
    switch = CIRCUIT_DEVICE_SWITCHES.get(modbus_item.device)
    return True if switch is None else bool(config_entry.data[switch])


@callback
def remove_circuits_left_off(hass: HomeAssistant, entry: MyConfigEntry) -> None:
    """Take the device of each circuit the entry does not read away.

    It stayed with every entity unavailable and could not be deleted. Home
    Assistant keeps the history, and gives the device, its name and its
    entities' ids back when the circuit is enabled again.
    """
    registry = dr.async_get(hass)
    postfix = device_postfix(entry.data)
    for device, switch in CIRCUIT_DEVICE_SWITCHES.items():
        if entry.data[switch]:
            continue
        identifier = (CONST.DOMAIN, device + postfix)
        found = registry.async_get_device_by_identifier(identifier, entry.entry_id)
        if found is not None:
            registry.async_remove_device(found.id)


@callback
def remove_rows_of_other_layout(
    hass: HomeAssistant, entry: MyConfigEntry, layout: W2Layout
) -> None:
    """Take the EP1/EP2 entities away on a pump of the short layout.

    It has no such registers; left in the registry they stayed unavailable.
    A later long layout gets them back with their settings. A change of
    layout between two loads is logged, so a flip shows.
    """
    registry = er.async_get(hass)
    found = {
        registered.unique_id: registered.entity_id
        for registered in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    ep_ids = [unique_id_from_parts(entry.data, name) for name in EP_ROW_NAMES]
    if layout is W2Layout.ABSENT:
        # Kept: whichever layout the next load confirms gets its own back.
        return
    if layout is W2Layout.LONG:
        limit = unique_id_from_parts(entry.data, LIMIT_ROW_NAME)
        if limit in found and ep_ids[0] not in found:
            _LOGGER.info("2nd heat source register layout changed to long")
        return
    removed = [found[unique_id] for unique_id in ep_ids if unique_id in found]
    for entity_id in removed:
        registry.async_remove(entity_id)
    if removed:
        _LOGGER.info("2nd heat source register layout changed to short")


def report_circuits(
    hass: HomeAssistant,
    entry: MyConfigEntry,
    configurations: Mapping[int, int | None],
) -> None:
    """Name each circuit the entry and the controller disagree on.

    Only a hint: the entry polls what it was set up to. One notice per
    circuit, so ignoring one says "not this circuit" and nothing more. A
    circuit the controller leaves untold - refused, unread, or a setup it
    does not document - raises nothing and keeps its notice, unless the
    entry itself now contradicts it.
    """
    for circuit, switch in CIRCUIT_SWITCHES.items():
        setup = configurations.get(circuit)
        enabled = bool(entry.data[switch])
        if setup not in DOCUMENTED_SETUPS:
            # Deleting the notice took the user's ignore with it, and the
            # next good read raised it again. The entry's half needs no read.
            contradicted = NOT_ENABLED_ISSUE if enabled else OFF_AT_CONTROLLER_ISSUE
            _notice(hass, entry, contradicted, circuit, False)
            continue
        set_up = setup != CIRCUIT_OFF
        not_enabled = set_up and not enabled
        off_at_controller = enabled and not set_up
        _notice(hass, entry, NOT_ENABLED_ISSUE, circuit, not_enabled)
        _notice(hass, entry, OFF_AT_CONTROLLER_ISSUE, circuit, off_at_controller)


def clear_circuit_notices(hass: HomeAssistant, entry: MyConfigEntry) -> None:
    """Drop the entry's circuit notices; they name a pump that is gone."""
    for circuit in CIRCUIT_SWITCHES:
        for kind in (NOT_ENABLED_ISSUE, OFF_AT_CONTROLLER_ISSUE):
            ir.async_delete_issue(hass, CONST.DOMAIN, _issue_id(kind, entry, circuit))


def _notice(
    hass: HomeAssistant, entry: MyConfigEntry, kind: str, circuit: int, raised: bool
) -> None:
    issue_id = _issue_id(kind, entry, circuit)
    if not raised:
        ir.async_delete_issue(hass, CONST.DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        CONST.DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=kind,
        translation_placeholders={"circuit": str(circuit)},
    )


def _issue_id(kind: str, entry: MyConfigEntry, circuit: int) -> str:
    return f"{kind}_{entry.entry_id}_{circuit}"


def scan_interval(config_entry: MyConfigEntry) -> timedelta:
    """The poll interval from the entry's options, or the default."""
    seconds = config_entry.options.get(
        CONST.OPTION_SCAN_INTERVAL, CONST.SCAN_INTERVAL.total_seconds()
    )
    return timedelta(seconds=seconds)


def write_budget(config_entry: MyConfigEntry) -> WriteBudget:
    """The write counters with the thresholds from the entry's options.

    The day rolls over at local midnight, not UTC: that is when a user reads
    "writes today".
    """
    return WriteBudget(
        warn_at=config_entry.options.get(
            CONST.OPTION_WRITE_WARNING_PER_DAY, DEFAULT_WRITE_WARNING_PER_DAY
        ),
        limit=config_entry.options.get(
            CONST.OPTION_WRITE_LIMIT_PER_DAY, DEFAULT_WRITE_LIMIT_PER_DAY
        ),
        today=lambda: dt_util.now().date(),
    )


class WeishauptModbusCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the pump on the entry's interval and hands the rows to the entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        device: WeishauptHeatPump,
        api_items: list[ModbusItem],
        config_entry: MyConfigEntry,
    ) -> None:
        """Poll the entry's pump at the interval its options give."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="weishaupt-modbus-coordinator",
            update_interval=scan_interval(config_entry),
            always_update=True,
        )
        self.device = device
        self.modbus_items = api_items
        self._failed_polls = 0
        self._traceback_logged = False
        log_expected_outages_at_info(_LOGGER)

    @property
    def failed_polls(self) -> int:
        """Failed polls in a row since the last good one."""
        return self._failed_polls

    def get_value_from_item(self, translation_key: str) -> Any:
        """Read a value from another modbus item by its translation key."""
        item = self.item_by_key(translation_key)
        return None if item is None else item.state

    def item_by_key(self, translation_key: str) -> ModbusItem | None:
        """The polled row with this translation key, if the entry reads it."""
        for item in self.modbus_items:
            if item.translation_key == translation_key:
                return item
        return None

    async def _async_update_data(self) -> dict[str, Any]:
        """Read every band; a link problem is a failed refresh."""
        try:
            await self.device.async_update()
        except (TimeoutError, ModbusError) as err:
            # Its kind only: the library's text names the host it could not reach.
            return self._failed_poll(err)
        except Exception as err:
            # A fault of this code or of a library, not of the link. Counted
            # all the same: uncounted, it passed the grace polls, and Home
            # Assistant logged its traceback every poll. Its kind only, as
            # its text may hold the pump's address.
            if not self._traceback_logged:
                self._traceback_logged = True
                _LOGGER.exception("A poll failed on an unexpected error")
            return self._failed_poll(err)
        self._failed_polls = 0
        return self._results()

    def _failed_poll(self, err: Exception) -> dict[str, Any]:
        """The last values while the grace polls last; UpdateFailed after."""
        reason = type(err).__name__
        self._failed_polls += 1
        if self.data is not None and self._failed_polls <= FAILED_POLLS_TOLERATED:
            # Debug only: the outage itself is logged once, by the base
            # class, when UpdateFailed takes the entities unavailable.
            _LOGGER.debug(
                "Poll failed (%d of %d tolerated), keeping the last values: %s",
                self._failed_polls,
                FAILED_POLLS_TOLERATED,
                reason,
            )
            return self.data
        if isinstance(err, UNREACHABLE):
            raise ExpectedOutage(
                translation_domain=CONST.DOMAIN,
                translation_key="communication_failed",
                translation_placeholders={"error": reason},
            ) from err
        raise UpdateFailed(
            translation_domain=CONST.DOMAIN,
            translation_key="communication_failed",
            translation_placeholders={"error": reason},
        ) from err

    def _results(self) -> dict[str, Any]:
        """The rows by translation key; a calculated sensor never gets a register value."""
        return {item.translation_key: item.state for item in self.modbus_items}
