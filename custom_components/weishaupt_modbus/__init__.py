"""Home Assistant integration initialization."""

from collections.abc import Mapping
import copy
import logging
import re
from typing import Any, cast

import aiohttp
from modbus_connection import ModbusError, ModbusTcpParams

from homeassistant.components.modbus import async_get_unit
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util, slugify

from .config_flow import ConfigFlow
from .configentry import (
    MyConfigEntry,
    MyData,
    WebifConfigEntry,
    WebifData,
    host_lock,
    host_pacing,
    is_web_interface,
    web_interface_title,
)
from .const import CONF, CONST
from .coordinator import (
    WeishauptModbusCoordinator,
    check_configured,
    clear_circuit_notices,
    remove_circuits_left_off,
    remove_rows_of_other_layout,
    report_circuits,
    write_budget,
)
from .items import ModbusItem
from .kennfeld import PowerMap
from .migrate_helpers import device_postfix, entry_unique_id, unique_id_from_parts
from .webif.client import Client
from .webif_coordinator import WebifCoordinator
from .webif_polled import polled_pages
from .webif_sensor import (
    OPTIONAL_TITLES,
    POWER_LIMIT,
    REQUIRED_TITLES,
    TITLES_SHOWN_OTHERWISE,
    entry_model,
)
from .webif_shared import clear_shared_notice, leave_out_stored
from .weishaupt_modbus_api.const import DEFAULT_PORT, MODBUS_UNIT_ID
from .weishaupt_modbus_api.device import WeishauptHeatPump
from .weishaupt_modbus_api.hpconst import DEVICELISTS, MODBUS_W2_ITEMS
from .weishaupt_modbus_api.layout import W2Layout, detect_w2_layout, w2_items
from .weishaupt_modbus_api.write_budget import WriteBudget
from .write_counts import async_keep_write_counts, async_remove_write_counts

_LOGGER = logging.getLogger(__name__)

# What the web-interface versions (5 to 8) stored in an entry, and the
# unique-id prefix of the entities they registered. Kept only so an old entry
# can be cleaned up; nothing else may refer to these.
LEGACY_WEBIF_KEYS = (
    "enable-webif",
    "username",
    "password",
    "Web-IF-Token",
    "Use-Mockup-Data",
    "Poll Heizkreis 1",
    "Poll Heizkreis 2",
    "Poll Heizkreis 3",
    "Poll Heizkreis 4",
    "Poll Heizkreis 5",
    "Poll Wärmepumpe",
    "Poll 2. Wärmeerzeuger",
    "Poll Statistik",
    # The upstream 2.0 line stored the pump's MAC address, beside the login
    # above, and called that version 9 as well.
    "mac",
)
# The devices 1.x registered the web-interface entities under.
LEGACY_WEBIF_DEVICES = (
    "Webif Info Heizkreis",
    "Webif Info Wärmepumpe",
    "Webif 2. Wärmeerzeuger",
    "Webif Statistik",
)
LEGACY_WEBIF_UNIQUE_ID_PREFIX = "webif_"
# 1.0.18 and 1.0.19 named them prefix, "_", name, postfix and this. A pump's
# own id has no "_" between prefix and name, so a postfix "webif" stays.
LEGACY_WEBIF_UNIQUE_ID_SUFFIX = "_webif"

# Version 10 relabelled three 2nd-heat-source registers (see hpconst.py).
# The unique id carries the item name, so every recorded entity has to move
# to the new id. Each row: old item name, new item name, and the old and
# new display name per language - an entity id that still carries the old
# auto-generated slug is renamed along. A user-chosen one is left alone
# unless it ends in the old label too: the registry does not say who chose.
# The ORDER is load-bearing: 34103 gives up "Betriebsstunden E1" before
# 34106 claims it.
RENAMED_ITEMS = (
    (
        "Betriebsstunden E1",
        "Schaltspiele 2. WEZ",
        (
            ("Operation hours E1", "Switching cycles 2nd heat source"),
            ("Betriebsstunden E1", "Schaltspiele 2. WEZ"),
            ("Bedrijfsuren E1", "Schakelcycli 2e warmtebron"),
        ),
    ),
    (
        "Schaltspiele E-Heizung 1",
        "Betriebsstunden 2. WEZ",
        (
            ("Switching cycles E-heating 1", "Operation hours 2nd heat source"),
            ("Schaltspiele E-Heizung 1", "Betriebsstunden 2. WEZ"),
            ("Schakelcycli E-verwarming 1", "Bedrijfsuren 2e warmtebron"),
        ),
    ),
    (
        "Schaltspiele E-Heizung 2",
        "Betriebsstunden E1",
        (
            ("Switching cycles E-heating 2", "Operation hours E1"),
            ("Schaltspiele E-Heizung 2", "Betriebsstunden E1"),
            ("Schakelcycli E-verwarming 2", "Bedrijfsuren E1"),
        ),
    ),
)

PLATFORMS: list[str] = [
    "number",
    "select",
    "sensor",
    "switch",
]
# The web interface's values are sensors; the settings it writes are numbers
# and, for the modulation, a choice.
WEBIF_PLATFORMS: list[str] = ["number", "select", "sensor"]


async def async_setup_entry(hass: HomeAssistant, entry: MyConfigEntry) -> bool:
    """Set up entry."""
    if is_web_interface(entry):
        return await _async_setup_web_interface(hass, cast(WebifConfigEntry, entry))
    # The socket belongs to Home Assistant's modbus integration: one
    # connection per endpoint, shared with anything else that talks to the
    # controller, released when this entry unloads.
    params = ModbusTcpParams(
        host=entry.data[CONF.HOST], port=int(entry.data.get(CONF.PORT, DEFAULT_PORT))
    )
    unit = async_get_unit(hass, entry, params, MODBUS_UNIT_ID)
    try:
        layout = await detect_w2_layout(unit, host_lock(hass, entry.data[CONF.HOST]))
    except ModbusError as err:
        raise ConfigEntryNotReady(
            translation_domain=CONST.DOMAIN,
            translation_key="communication_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    _LOGGER.debug("2nd heat source register layout: %s", layout.value)
    if layout is W2Layout.ABSENT:
        _LOGGER.info(
            "2nd heat source temperatures not read: 44102-44106 refused; "
            "the next load checks again"
        )
    # Independent copies per config entry: the rows carry runtime state. A
    # circuit the entry does not enable is neither polled nor an entity.
    itemlist: list[ModbusItem] = [
        copy.deepcopy(item)
        for device in DEVICELISTS
        for item in (w2_items(layout) if device is MODBUS_W2_ITEMS else device)
        if check_configured(item, entry)
    ]
    budget = write_budget(entry)
    await async_keep_write_counts(hass, entry, budget)
    pump = WeishauptHeatPump(
        unit, itemlist, budget, host_lock(hass, entry.data[CONF.HOST])
    )

    modbus_coordinator = WeishauptModbusCoordinator(
        hass=hass, device=pump, api_items=itemlist, config_entry=entry
    )
    await modbus_coordinator.async_config_entry_first_refresh()
    entry.runtime_data = MyData(coordinator=modbus_coordinator, powermap=None)
    try:
        configurations = await pump.circuit_configurations()
    except ModbusError as err:
        # Only a hint: a link that drops now is the next poll's to report.
        _LOGGER.debug("Heating circuit configuration not read: %s", err)
        configurations = {}
    except Exception:
        # A fault of this code or of a library, not of the link: it failed
        # the setup, without a retry, for what is only a hint.
        _LOGGER.exception("Heating circuit configuration not read")
        configurations = {}
    report_circuits(hass, entry, configurations)
    remove_circuits_left_off(hass, entry)
    remove_rows_of_other_layout(hass, entry, layout)
    # On every setup, not in the migration: releases before 2.1.2 migrated
    # the entry and left them behind.
    _remove_legacy_web_interface_devices(hass, entry)

    powermap = PowerMap(entry, hass)
    await powermap.initialize()
    entry.runtime_data.powermap = powermap

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _LOGGER.debug("Init done")

    return True


async def _async_setup_web_interface(
    hass: HomeAssistant, entry: WebifConfigEntry
) -> bool:
    """Poll a pump's web interface, in a session of its own, under the pump's lock.

    Its options reload it by themselves; it has no update listener.
    """
    pump = hass.config_entries.async_get_entry(entry.data[CONF.PUMP_ENTRY])
    if pump is None:
        raise ConfigEntryError(
            translation_domain=CONST.DOMAIN, translation_key="webif_pump_removed"
        )
    leave_out_stored(hass, entry)
    host = pump.data[CONF.HOST]
    # Created in the entry's setup, so Home Assistant detaches it on unload.
    session = async_create_clientsession(hass, cookie_jar=aiohttp.DummyCookieJar())
    client = Client(
        session,
        host,
        entry.data[CONF.USERNAME],
        entry.data[CONF.PASSWORD],
        host_lock=host_lock(hass, host),
        pacing=host_pacing(hass, host),
    )

    async def log_out(_: Event) -> None:
        await client.close()

    # Home Assistant stops without unloading its entries; without a logout
    # the session stays open on the controller until it expires. Not a
    # one-time listener: that one removes itself, and the unload again.
    entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, log_out))

    started_with = pump.data
    titled_at_setup = pump.title
    reloading = False
    # Renamed while this entry was off or reloading, the pump told no one.
    _retitle_after_pump(hass, entry, pump.title, titled_at_setup)

    @callback
    def follow_pump(change: ConfigEntryChange, changed: ConfigEntry) -> None:
        # The address, its lock and the sensor names come from the pump entry
        # as it was at this setup. A state change alone, such as disabling
        # the pump, changes none of them.
        nonlocal reloading
        if reloading or changed.entry_id != pump.entry_id:
            return
        removed = change is ConfigEntryChange.REMOVED
        if not removed:
            _retitle_after_pump(hass, entry, changed.title, titled_at_setup)
        if removed or changed.data != started_with:
            # Once: a running pump's own reload follows with a burst of
            # state changes, each of which would reload this entry again.
            reloading = True
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, follow_pump)
    )
    # Until 2.1.0b2 the power limit was a sensor, with the unique id the number
    # has now. Left alone it would show unavailable for good.
    registry = er.async_get(hass)
    if old_sensor := registry.async_get_entity_id(
        "sensor",
        CONST.DOMAIN,
        unique_id_from_parts(started_with, f"webif_{POWER_LIMIT.key}"),
    ):
        registry.async_remove(old_sensor)
    model = entry_model(entry.data)
    polled = polled_pages(
        entry.data[CONF.PAGES],
        entry.options,
        REQUIRED_TITLES[model],
        TITLES_SHOWN_OTHERWISE[model],
        OPTIONAL_TITLES[model],
    )
    # No warning: the daily limit is the guard for settings written here.
    budget = WriteBudget(
        warn_at=0,
        limit=entry.options.get(
            CONST.OPTION_WEBIF_WRITE_LIMIT_PER_DAY, CONST.WEBIF_WRITE_LIMIT_PER_DAY
        ),
        today=lambda: dt_util.now().date(),
    )
    await async_keep_write_counts(hass, entry, budget)
    coordinator = WebifCoordinator(hass, entry, client, polled, budget=budget)
    entry.runtime_data = WebifData(
        coordinator=coordinator, client=client, pump_data=started_with
    )
    await hass.config_entries.async_forward_entry_setups(entry, WEBIF_PLATFORMS)
    # Live, the first round took 25 to 45 s, and Home Assistant's start waited
    # for all of it; the sensors show unavailable until it is done.
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), "weishaupt-webif first round"
    )
    return True


@callback
def _retitle_after_pump(
    hass: HomeAssistant, entry: WebifConfigEntry, pump_title: str, named_after: str
) -> None:
    """Follow the pump's title while the entry has the one made from its last.

    A title the user gave it stays. The pump title the entry's own was made
    from is kept in the entry; one made before that was kept falls back to
    `named_after`.
    """
    made_from = entry.data.get(CONF.PUMP_TITLE, named_after)
    if made_from == pump_title or entry.title != web_interface_title(made_from):
        return
    hass.config_entries.async_update_entry(
        entry,
        title=web_interface_title(pump_title),
        data={**entry.data, CONF.PUMP_TITLE: pump_title},
    )


def _is_legacy_web_interface(unique_id: str, entry_data: Mapping[str, Any]) -> bool:
    """An entity the web interface of 1.x registered, never one of the pump's."""
    if unique_id.startswith(LEGACY_WEBIF_UNIQUE_ID_PREFIX):
        return True
    return unique_id.startswith(f"{entry_data[CONF.PREFIX]}_") and unique_id.endswith(
        LEGACY_WEBIF_UNIQUE_ID_SUFFIX
    )


@callback
def _remove_legacy_web_interface_devices(
    hass: HomeAssistant, config_entry: MyConfigEntry
) -> None:
    """Left behind, they stayed empty, and the UI offers no delete for them."""
    registry = dr.async_get(hass)
    postfix = device_postfix(config_entry.data)
    for name in LEGACY_WEBIF_DEVICES:
        found = registry.async_get_device_by_identifier(
            (CONST.DOMAIN, name + postfix), config_entry.entry_id
        )
        if found is not None:
            registry.async_remove_device(found.id)


async def async_migrate_entry(hass: HomeAssistant, config_entry: MyConfigEntry) -> bool:
    """Migrate old entry."""
    if is_web_interface(config_entry):
        # It came with version 11 and has nothing to carry over; the pump
        # steps below would ask it for a host it does not have.
        hass.config_entries.async_update_entry(
            config_entry,
            version=ConfigFlow.VERSION,
            minor_version=ConfigFlow.MINOR_VERSION,
        )
        return True

    new_data = {**config_entry.data}
    _LOGGER.debug(
        "Starting config migration process. Current version: %s", config_entry.version
    )

    # Versions 1 to 3 came without later keys; the upstream 2.0 prereleases
    # wrote version 9 without the naming keys, and one of them the port as
    # 502.0. Every key a missing default: the steps below build ids from them.
    for key, default in (
        (CONF.PORT, DEFAULT_PORT),
        (CONF.PREFIX, CONST.DEF_PREFIX),
        (CONF.DEVICE_POSTFIX, ""),
        (CONF.KENNFELD_FILE, CONST.DEF_KENNFELDFILE),
        (CONF.HK2, False),
        (CONF.HK3, False),
        (CONF.HK4, False),
        (CONF.HK5, False),
        (CONF.NAME_DEVICE_PREFIX, False),
        (CONF.NAME_TOPIC_PREFIX, False),
    ):
        new_data.setdefault(key, default)
    new_data[CONF.PORT] = int(new_data[CONF.PORT])

    # Whatever version wrote them: the upstream 2.0 line's version 9 holds
    # the login too.
    for key in LEGACY_WEBIF_KEYS:
        new_data.pop(key, None)
    if config_entry.version < 9:
        _LOGGER.debug("Version <9 detected")
        # Versions 5 to 8 added the web interface; it is gone, and so are the
        # entities it registered. Their devices go at setup.
        registry = er.async_get(hass)
        for registry_entry in er.async_entries_for_config_entry(
            registry, config_entry.entry_id
        ):
            if _is_legacy_web_interface(registry_entry.unique_id, new_data):
                registry.async_remove(registry_entry.entity_id)

    if config_entry.version < 10:
        _LOGGER.debug("Version <10 detected")
        _move_relabelled_entities(hass, new_data)

    # Version 11: the entry gets its identity (host:port), so a pump cannot
    # be set up twice. Two legacy entries on one endpoint: the first keeps
    # the identity, the second stays without one and says so - Home
    # Assistant would otherwise log a duplicate and carry on with both.
    candidate = entry_unique_id(new_data)
    unique_id: str | None = candidate
    holder = hass.config_entries.async_entry_for_domain_unique_id(
        CONST.DOMAIN, candidate
    )
    if holder is not None and holder.entry_id != config_entry.entry_id:
        _LOGGER.warning(
            "Entry %s uses the same host and port as entry %s; both poll and "
            "write the same pump. Remove one of them",
            config_entry.entry_id,
            holder.entry_id,
        )
        unique_id = None
    hass.config_entries.async_update_entry(
        config_entry,
        data=new_data,
        minor_version=1,
        version=11,
        unique_id=unique_id,
    )
    _LOGGER.debug("Config entries updated to version 11")
    return True


def _move_relabelled_entities(hass: HomeAssistant, entry_data: dict) -> None:
    registry = er.async_get(hass)
    for old_name, new_name, labels in RENAMED_ITEMS:
        old_unique_id = unique_id_from_parts(entry_data, old_name)
        entity_id = registry.async_get_entity_id("sensor", CONST.DOMAIN, old_unique_id)
        if entity_id is None:
            continue
        new_entity_id = _entity_id_with_new_label(entity_id, labels)
        if new_entity_id and registry.async_get(new_entity_id) is not None:
            # Somebody else's entity already has that id; the rename is
            # cosmetic, the unique id is not. Keep the old id rather than
            # fail the whole migration.
            _LOGGER.warning(
                "%s is taken, %s keeps its entity id", new_entity_id, entity_id
            )
            new_entity_id = None
        new_unique_id = unique_id_from_parts(entry_data, new_name)
        # Two calls rather than a sentinel for "keep the id": Home Assistant
        # 2026.12 renamed it and reports the old name, which 2026.9 still needs.
        if new_entity_id:
            registry.async_update_entity(
                entity_id, new_unique_id=new_unique_id, new_entity_id=new_entity_id
            )
        else:
            registry.async_update_entity(entity_id, new_unique_id=new_unique_id)
        _LOGGER.warning(
            "Register relabelled: %s is now %s (entity %s -> %s)",
            old_name,
            new_name,
            entity_id,
            new_entity_id or f"{entity_id} (kept, it was renamed by hand)",
        )


def _entity_id_with_new_label(entity_id: str, labels: tuple) -> str | None:
    """The entity id with the old auto-generated slug swapped for the new one.

    None when the id no longer carries that slug in any language.
    """
    domain, object_id = entity_id.split(".", 1)
    for old_label, new_label in labels:
        # The generated id ENDS with the label's slug (plus Home Assistant's
        # _2 for a collision). The same words in the middle of a hand-made
        # id are the user's, and stay.
        generated = re.compile(rf"(^|_){re.escape(slugify(old_label))}(_\d+)?$")
        if generated.search(object_id):
            renamed = generated.sub(rf"\g<1>{slugify(new_label)}\g<2>", object_id)
            return f"{domain}.{renamed}"
    return None


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Take the entry's notices and write counts along."""
    clear_circuit_notices(hass, entry)
    clear_shared_notice(hass, entry.entry_id)
    await async_remove_write_counts(hass, entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the platforms; the unit is released with the entry's unload hooks.

    A web interface then stops polling and logs out.
    """
    if is_web_interface(entry):
        web: WebifData = entry.runtime_data
        unloaded = await hass.config_entries.async_unload_platforms(
            entry, WEBIF_PLATFORMS
        )
        await web.coordinator.async_shutdown()
        await web.client.close()
        return unloaded
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
