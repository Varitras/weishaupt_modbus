"""Build every platform's entities from the register table."""

from .configentry import MyConfigEntry
from .const import TYPES
from .coordinator import WeishauptModbusCoordinator
from .entities import (
    MyCalcSensorEntity,
    MyNumberEntity,
    MySelectEntity,
    MySensorEntity,
    MySetpointSwitchEntity,
)

EntityType = (
    MySensorEntity
    | MyCalcSensorEntity
    | MySelectEntity
    | MyNumberEntity
    | MySetpointSwitchEntity
)


def build_entity_list(
    config_entry: MyConfigEntry,
    item_types: str | tuple[str, ...],
    coordinator: WeishauptModbusCoordinator,
    as_off_switch: bool = False,
) -> list[EntityType]:
    """Build the entities of the given item types.

    Args:
        config_entry: HASS config entry
        item_types: type or types of modbus item to build
        coordinator: the update coordinator
        as_off_switch: build the on/off switch of a setpoint with an off
            word instead of its number (the switch platform)

    Returns:
        The entities, for async_add_entities

    """
    entries: list[EntityType] = []
    if isinstance(item_types, str):
        item_types = (item_types,)

    for item in coordinator.modbus_items:
        if item.type not in item_types:
            continue
        # Decided once, from the first refresh: such a row whose own register
        # the firmware does not serve gets no entity, while the other rows of
        # a refused module band stay unavailable, as the module may come back.
        if item.params.get("only_if_served") and not coordinator.device.serves(item):
            continue

        match item.type:
            case TYPES.SENSOR | TYPES.NUMBER_RO:
                entries.append(MySensorEntity(config_entry, item, coordinator))
            case TYPES.SENSOR_CALC:
                entries.append(MyCalcSensorEntity(config_entry, item, coordinator))
            case TYPES.SELECT:
                entries.append(MySelectEntity(config_entry, item, coordinator))
            case TYPES.NUMBER if as_off_switch:
                if item.params.get("off_is_a_setting"):
                    entries.append(
                        MySetpointSwitchEntity(config_entry, item, coordinator)
                    )
            case TYPES.NUMBER:
                entries.append(MyNumberEntity(config_entry, item, coordinator))

    return entries
