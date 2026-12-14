"""Entity classes used in this integration."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, NoReturn

from modbus_connection import ModbusError

from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .configentry import MyConfigEntry
from .const import CONF, CONST, FORMATS, TYPES
from .coordinator import WeishauptModbusCoordinator
from .items import ModbusItem
from .migrate_helpers import create_unique_id, device_postfix
from .weishaupt_modbus_api.exceptions import WriteError
from .weishaupt_modbus_api.hpconst import reverse_device_list

# On a reported setpoint: "none" while the controller demands nothing.
DEMAND_ATTRIBUTE = "demand"
# What a reported setpoint shows while nothing is demanded: unknown left a
# gap in the history for every hour without demand.
NO_DEMAND_VALUE = 0.0
# A setpoint's switch: in its unique id and its translation key, so it
# never changes.
SWITCH_SUFFIX = "_active"


def entity_category(item: ModbusItem) -> EntityCategory | None:
    """Diagnostic for the pump's own setup and for registers nobody has named.

    What people read and set every day stays in the device's main list.
    """
    reports_a_setting = item.type == TYPES.NUMBER_RO
    undocumented = item.format == FORMATS.UNKNOWN
    if reports_a_setting or undocumented:
        return EntityCategory.DIAGNOSTIC
    return None


def name_prefix(entry_data: Mapping[str, Any], device: str) -> str:
    """What the entity names of a device start with, by the entry's naming options."""
    topic = ""
    if entry_data[CONF.NAME_TOPIC_PREFIX]:
        topic = f"{reverse_device_list.get(device, 'UK')}_"
    pump = ""
    if entry_data[CONF.NAME_DEVICE_PREFIX]:
        pump = entry_data[CONF.PREFIX] + "_"
    return topic + pump


def device_info(entry_data: Mapping[str, Any], device: str) -> DeviceInfo:
    """A device of the pump or of its web interface; a second pump's carry its postfix."""
    postfix = device_postfix(entry_data)
    return DeviceInfo(
        identifiers={(CONST.DOMAIN, device + postfix)},
        translation_key=device,
        translation_placeholders={"postfix": postfix},
        manufacturer="Weishaupt",
    )


def _refuse_over_the_limit(err: WriteError) -> NoReturn:
    """The daily limit in the user's language; the library's text is English."""
    raise HomeAssistantError(
        translation_domain=CONST.DOMAIN,
        translation_key="write_limit_reached",
        translation_placeholders={"limit": str(err.limit)},
    ) from err


def to_register_value(value: float, divider: int) -> int:
    """The register word for a user value: 1.15 at divider 100 is 115, not 114.

    int() truncates, and 1.15 * 100 is 114.99999999999999 in binary floating
    point - every allowed heating-curve value with two decimals is affected.
    """
    return round(float(value) * divider)


class MyEntity(CoordinatorEntity[WeishauptModbusCoordinator]):
    """What every entity of a register row shares: naming, unit, limits, writes."""

    _divider: int = 1
    _attr_has_entity_name = True
    # The table's own bounds; a dynamic bound can only narrow them.
    _fixed_min: float = -999999
    _fixed_max: float = 999999
    _has_dynamic_min = False
    _has_dynamic_max = False

    def __init__(
        self,
        coordinator: WeishauptModbusCoordinator,
        config_entry: MyConfigEntry,
        api_item: ModbusItem,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._api_item: ModbusItem = api_item

        self._attr_device_info = device_info(config_entry.data, api_item.device)
        self._attr_translation_key = self._api_item.translation_key
        self._attr_translation_placeholders = {
            "prefix": name_prefix(config_entry.data, api_item.device)
        }

        self._attr_unique_id = create_unique_id(self._config_entry, self._api_item)
        self._attr_entity_category = entity_category(self._api_item)
        self._attr_entity_registry_enabled_default = self._api_item.params.get(
            "enabled_by_default", True
        )

        if self._api_item.format == FORMATS.STATUS:
            self._divider = 1
        else:
            self._attr_native_unit_of_measurement = self._api_item.params.get("unit")
            self._attr_native_step = self._api_item.params.get("step", 1)
            self._divider = self._api_item.params.get("divider", 1)
            self._attr_device_class = self._api_item.params.get("deviceclass", None)
            # A row without params is a whole number (a counter, a code):
            # two decimals showed hours as 12.00 h.
            self._attr_suggested_display_precision = self._api_item.params.get(
                "precision", 0
            )
            self._fixed_min = self._api_item.params.get("min", -999999)
            self._fixed_max = self._api_item.params.get("max", 999999)
            self._attr_native_min_value = self._fixed_min
            self._attr_native_max_value = self._fixed_max
            if self._api_item.params.get("dynamic_min", None) is not None:
                self._has_dynamic_min = True
            if self._api_item.params.get("dynamic_max", None) is not None:
                self._has_dynamic_max = True
            self.set_min_max()

    @property
    def available(self) -> bool:
        """The register answered with a value; an absent sensor or band is unavailable.

        A sensor that is present but faulty keeps the entity: its state is
        unknown, not unavailable (see fields.py).
        """
        return super().available and not self._api_item.is_invalid

    def set_min_max(self, onlydynamic: bool = False) -> None:
        """The effective bounds: the table's, narrowed by a related setpoint.

        Narrowed, never replaced: the DHW lowering setpoint may sit at 10 degC,
        and that used to become the minimum of DHW normal, whose own floor
        is 20 degC.
        """
        if onlydynamic is True:
            if (self._has_dynamic_min is False) & (self._has_dynamic_max is False):
                return

        if self._has_dynamic_min:
            min_key = self._api_item.params.get("dynamic_min") or ""
            dynamic_min = self.coordinator.get_value_from_item(min_key)
            self._attr_native_min_value = self._fixed_min
            if dynamic_min is not None:
                self._attr_native_min_value = max(
                    self._fixed_min, dynamic_min / self._divider
                )

        if self._has_dynamic_max:
            max_key = self._api_item.params.get("dynamic_max") or ""
            dynamic_max = self.coordinator.get_value_from_item(max_key)
            self._attr_native_max_value = self._fixed_max
            if dynamic_max is not None:
                self._attr_native_max_value = min(
                    self._fixed_max, dynamic_max / self._divider
                )

    def translate_val(self, val: Any) -> float | str | None:
        """Translate modbus value into senseful format."""
        if self._api_item.format == FORMATS.STATUS:
            return self._api_item.get_translation_key_from_number(val)

        if val is None:
            return None
        self.set_min_max(True)
        return float(val) / self._divider

    def _refuse_outside_current_bounds(self, wanted: float) -> None:
        """Raise unless the value still fits the bounds as they are right now.

        The bounds Home Assistant validated against may be a poll old: a
        related setpoint moves them. Read inside the device's write lock, so
        a setpoint waiting for that lock cannot pass on bounds its neighbour
        is in the middle of invalidating.
        """
        self._refuse_without_its_bounds(wanted)
        self.set_min_max(True)
        low, high = self._attr_native_min_value, self._attr_native_max_value
        if not low <= wanted <= high:
            raise ServiceValidationError(
                translation_domain=CONST.DOMAIN,
                translation_key="value_out_of_range",
                translation_placeholders={
                    "value": str(wanted),
                    "low": str(low),
                    "high": str(high),
                    "address": str(self._api_item.address),
                },
            )

    def _refuse_without_its_bounds(self, wanted: float) -> None:
        """Raise while a setpoint that bounds this one has no value.

        A band served in part can lose the neighbour and keep this setpoint;
        its range then fell back to the table's, and a DHW lowering of 50 degC
        passed beside a normal of 40 the controller still held.
        """
        neighbour = self._unknown_bounding_setpoint()
        if neighbour is None:
            return
        raise ServiceValidationError(
            translation_domain=CONST.DOMAIN,
            translation_key="bound_unknown",
            translation_placeholders={
                "value": str(wanted),
                "address": str(self._api_item.address),
                "bound": str(neighbour.address),
            },
        )

    def _unknown_bounding_setpoint(self) -> ModbusItem | None:
        for bound in ("dynamic_min", "dynamic_max"):
            key = self._api_item.params.get(bound)
            neighbour = self.coordinator.item_by_key(key) if key else None
            if neighbour is not None and neighbour.state is None:
                return neighbour
        return None

    def _on_step(self, wanted: float) -> int:
        """The nearest word on the row's step, the grid the controller's menu offers.

        Home Assistant checks only the range. A row without a step of its own
        is not rounded further: Home Assistant's default of 1 would round
        21.5 at divider 10 to 22. A related setpoint may hold a bound beside
        the step, written before this rounding; a value next to it goes to
        the bound, which the controller holds already.
        """
        params = self._api_item.params
        step = to_register_value(params.get("step", 1 / self._divider), self._divider)
        word = round(to_register_value(wanted, self._divider) / step) * step
        low = to_register_value(self._attr_native_min_value, self._divider)
        high = to_register_value(self._attr_native_max_value, self._divider)
        return max(low, min(word, high))

    async def set_translate_val(self, value: str | float) -> int | None:
        """Translate a value and write it to the heat pump over Modbus."""
        check: Callable[[], None] | None = None
        val: int | Callable[[], int] | None
        if self._api_item.format == FORMATS.STATUS:
            val = self._api_item.get_number_from_translation_key(str(value))
        else:
            wanted = float(value)
            # Checked as entered, before the rounding: Home Assistant's range
            # check lets NaN through, which has no word.
            check = partial(self._refuse_outside_current_bounds, wanted)
            val = partial(self._on_step, wanted)

        if val is None:
            return None

        # Raised, not logged: a refused or failed write has to reach the user
        # who moved the slider and the automation that called the service.
        try:
            await self.coordinator.device.write(self._api_item, val, check=check)
        except WriteError as err:
            _refuse_over_the_limit(err)
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=CONST.DOMAIN,
                translation_key="write_failed",
                translation_placeholders={
                    "address": str(self._api_item.address),
                    "error": str(err),
                },
            ) from err
        return int(self._api_item.state)


class MySensorEntity(MyEntity, SensorEntity):
    """A read-only register as a sensor."""

    def __init__(
        self,
        config_entry: MyConfigEntry,
        modbus_item: ModbusItem,
        coordinator: WeishauptModbusCoordinator,
    ) -> None:
        """Initialize of MySensorEntity."""
        super().__init__(coordinator, config_entry, modbus_item)

        if modbus_item.format in [
            FORMATS.TEMPERATURE,
            FORMATS.PERCENTAGE,
            FORMATS.NUMBER,
            FORMATS.UNKNOWN,
        ]:
            self._attr_state_class = modbus_item.params.get(
                "stateclass", SensorStateClass.MEASUREMENT
            )
        # The first refresh ran before the platforms; the listener only fires
        # on the next one, so without this every sensor reads unknown for a
        # whole scan interval after setup.
        self._attr_native_value = self.translate_val(modbus_item.state)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_native_value = self.translate_val(self._api_item.state)
        self.async_write_ha_state()

    def translate_val(self, val: Any) -> float | str | None:
        """As for any register, but a reported setpoint's no demand reads 0."""
        if self._api_item.is_off and self._api_item.params.get("setpoint"):
            return NO_DEMAND_VALUE
        return super().translate_val(val)

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """For a reported setpoint: whether the controller demands anything.

        The 0 shown for no demand is no temperature; the controller says
        so with its no-demand word, and automations can tell by this.
        """
        if not self._api_item.params.get("setpoint"):
            return None
        if self._api_item.is_off:
            return {DEMAND_ATTRIBUTE: "none"}
        if self._api_item.state is not None:
            return {DEMAND_ATTRIBUTE: "active"}
        return None


class MyCalcSensorEntity(MySensorEntity):
    """A sensor computed from other registers by a function in calculations.py."""

    def translate_val(self, val: Any) -> float | None:
        """The formula over the own register and its operands; None when any is absent."""
        params = self._api_item.params
        formula = params.get("calculation")
        if formula is None:
            return None
        own = self.coordinator.device.value_of(self._api_item.address)
        siblings = [
            self.coordinator.get_value_from_item(key)
            for key in params.get("operands", ())
        ]
        # No operand, no value: 0.0 in its place made a missing supply
        # temperature read as a spread of -30 °C.
        if own is None or any(sibling is None for sibling in siblings):
            return None
        arguments: list[Any] = [own / self._divider, *siblings]
        if params.get("uses_power_map"):
            arguments.append(self._config_entry.runtime_data.powermap)
        result = formula(*arguments)
        if result is None:
            return None
        return float(round(result, self._attr_suggested_display_precision))


class MyNumberEntity(MyEntity, NumberEntity):
    """A writable register as a number."""

    def __init__(
        self,
        config_entry: MyConfigEntry,
        modbus_item: ModbusItem,
        coordinator: WeishauptModbusCoordinator,
    ) -> None:
        """Initialize MyNumberEntity."""
        super().__init__(coordinator, config_entry, modbus_item)
        self._attr_native_value = self.translate_val_number(modbus_item.state)

    def translate_val_number(self, val: Any) -> float | None:
        """Translate modbus value for number entity."""
        if val is None:
            return None
        self.set_min_max(True)
        return float(val) / self._divider

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_native_value = self.translate_val_number(self._api_item.state)
        self.async_write_ha_state()

    async def async_set_native_value(self, value: float) -> None:
        """Write the value; every entity on the register learns of it at once."""
        if await self.set_translate_val(value) is not None:
            self.coordinator.async_update_listeners()


# Where a setpoint switch keeps the register value across restarts.
LAST_SETTING = "last_setting"


@dataclass
class _KeptSetting(ExtraStoredData):
    last_setting: int | None

    def as_dict(self) -> dict[str, Any]:
        return {LAST_SETTING: self.last_setting}


def _switched_on(item: ModbusItem) -> bool | None:
    """On with a setting, off with the off word, unknown with neither.

    A word that is neither read as on: an automation took the setpoint for
    active.
    """
    if item.is_off:
        return False
    if item.state is None:
        return None
    return True


class MySetpointSwitchEntity(MyEntity, SwitchEntity, RestoreEntity):
    """On/off for a setpoint whose off state is a register word.

    The controller's menu offers "Aus" beside the temperature for these
    registers; the number entity cannot express that, so this switch does.
    Turning on restores the value the register held before, kept across
    reloads and restarts, or the range's minimum when none was ever seen.
    """

    def __init__(
        self,
        config_entry: MyConfigEntry,
        modbus_item: ModbusItem,
        coordinator: WeishauptModbusCoordinator,
    ) -> None:
        """Share the number's row; own id and translation key."""
        super().__init__(coordinator, config_entry, modbus_item)
        self._attr_unique_id = f"{self._attr_unique_id}{SWITCH_SUFFIX}"
        self._attr_translation_key = f"{modbus_item.translation_key}{SWITCH_SUFFIX}"
        self._attr_device_class = SwitchDeviceClass.SWITCH
        self._attr_is_on = _switched_on(modbus_item)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_is_on = _switched_on(self._api_item)
        self.async_write_ha_state()

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """The value to turn back on to after a restart."""
        return _KeptSetting(self._api_item.last_setting)

    async def async_added_to_hass(self) -> None:
        """Take the kept value when the setup's first poll read the off word.

        It lived in memory only: after a reload or a restart, turning on
        wrote the range's minimum. A value read since is newer and stays.
        """
        await super().async_added_to_hass()
        if self._api_item.last_setting is not None:
            return
        kept = await self.async_get_last_extra_data()
        if kept is None:
            return
        value = kept.as_dict().get(LAST_SETTING)
        # bool is an int to Python, never a register word.
        if isinstance(value, int) and not isinstance(value, bool):
            self._api_item.last_setting = value

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Renamed in place: the kept value lives with the register."""

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Write the off word."""
        try:
            await self.coordinator.device.write_off(self._api_item)
        except WriteError as err:
            _refuse_over_the_limit(err)
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=CONST.DOMAIN,
                translation_key="switch_off_failed",
                translation_placeholders={
                    "address": str(self._api_item.address),
                    "error": str(err),
                },
            ) from err
        # The number beside this switch shows the same register.
        self.coordinator.async_update_listeners()

    def _value_to_restore(self) -> int:
        """The value this setpoint last held, or the range's minimum.

        Read inside the device's write lock, not before it: a number write
        holding the lock moves both the setpoint and what it last held, and
        the pre-lock reading put the superseded value back on the wire. The
        bounds move with a related setpoint too, so the restored value is
        held to the ones in force now.
        """
        self.set_min_max(True)
        low = to_register_value(self._attr_native_min_value, self._divider)
        high = to_register_value(self._attr_native_max_value, self._divider)
        remembered = self._api_item.last_setting
        if remembered is None:
            return low
        return max(low, min(remembered, high))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Restore the last value, or the range's minimum."""
        try:
            await self.coordinator.device.write(self._api_item, self._value_to_restore)
        except WriteError as err:
            _refuse_over_the_limit(err)
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=CONST.DOMAIN,
                translation_key="switch_on_failed",
                translation_placeholders={
                    "address": str(self._api_item.address),
                    "error": str(err),
                },
            ) from err
        self.coordinator.async_update_listeners()


class MySelectEntity(MyEntity, SelectEntity):
    """A writable status register as a select."""

    def __init__(
        self,
        config_entry: MyConfigEntry,
        modbus_item: ModbusItem,
        coordinator: WeishauptModbusCoordinator,
    ) -> None:
        """Initialize MySelectEntity."""
        super().__init__(coordinator, config_entry, modbus_item)
        self._attr_options: list[str] = []
        for item in self._api_item.resultlist or []:
            self._attr_options.append(item.translation_key)
        self._attr_current_option = self.translate_val_select(modbus_item.state)

    def translate_val_select(self, val: Any) -> str | None:
        """Translate modbus value for select entity."""
        result = self._api_item.get_translation_key_from_number(val)
        return str(result) if result is not None else None

    async def async_select_option(self, option: str) -> None:
        """Write the selected option; every entity on the register learns of it."""
        if await self.set_translate_val(option) is not None:
            self.coordinator.async_update_listeners()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_current_option = self.translate_val_select(self._api_item.state)
        self.async_write_ha_state()
