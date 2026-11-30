"""What a web interface value becomes as a sensor: reading, place and name."""

from types import SimpleNamespace

import pytest

from custom_components.weishaupt_modbus.const import CONF, CONST, DEVICES
from custom_components.weishaupt_modbus.webif.discovery import (
    CIRCUITS,
    HEAT_PUMP_PAGE,
    HEATING_PAGE,
    MODULATION_PAGE,
    STATISTICS_PAGE,
)
from custom_components.weishaupt_modbus.webif_sensor import (
    EVOBLOCK,
    MODELS,
    REQUIRED_TITLES,
    VALUES,
    WBB,
    WEBIF_SENSORS,
    WebifSensor,
    reading,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolumeFlowRate,
)

from .ha_common import identifiers_of
from .test_webif_evoblock import ROWS

PUMP_DATA = {
    CONF.PREFIX: CONST.DEF_PREFIX,
    CONF.DEVICE_POSTFIX: "",
    CONF.NAME_DEVICE_PREFIX: False,
    CONF.NAME_TOPIC_PREFIX: False,
}


def _description(key):
    return next(sensor for sensor in WEBIF_SENSORS if sensor.key == key)


def _sensor(key, data):
    coordinator = SimpleNamespace(data=data, last_update_success=True)
    return WebifSensor(coordinator, PUMP_DATA, _description(key))


@pytest.mark.parametrize(
    ("key", "shown", "expected"),
    [
        ("hochdruck", "24.4 BAR", 24.4),
        ("hochdruck", "24.4 °C", None),
        ("hochdruck", None, None),
        ("ist_leistung", "4.9 KW", 4.9),
        ("druckgastemperatur", "--", None),
        ("schaltspiele_verdichter", "13994", 13994.0),
        ("jaz_jahr", "4.16", 4.16),
        ("stellung_umschaltventil", "Warmwasser", "Warmwasser"),
        ("stellung_umschaltventil", "--", None),
    ],
)
def test_a_shown_value_is_a_reading_only_in_its_unit(key, shown, expected):
    """A value in another unit is another value: a page of another section,
    or a display the catalogue does not know."""
    assert reading(_description(key), shown) == expected


# What the controller shows for an idle power or speed, and for a setpoint
# while nothing is demanded.
IDLE_SHOWN_AS_AUS = {
    "soll_leistung",
    "ist_leistung",
    "leistungsabgabe",
    "drehzahl_pumpe_m1",
    "verdichter_drehzahl",
    # A raise set to none, 2026-11-17.
    *(f"hk{circuit}_sg_ready_anhebung" for circuit in CIRCUITS),
}
NO_DEMAND_SHOWN_AS_DASHES = {"solltemperatur"}
READ_OVER_MODBUS_OR_CONDITIONAL = {
    "Betrieb",
    "Störmeldung",
    "Leistungsanforderung",
    "Vorlauftemperatur",
    "Rücklauftemperatur",
    "Schaltdifferenz dynamisch",
    "Weichentemperatur",
    "Warmwassertemperatur",
    "Luftansaugtemperatur",
    "Verdichtersauggastemp.",
    "Verdampfungstemperatur",
    # Info > Heizkreis 2 of a WEB 13/20, 2026-11-17.
    "Außentemperatur",
    "Raumsolltemperatur",
    "Pumpe",
    "Vorlaufsolltemperatur",
    "Version WWP-EM-HK",
    # Info > 2. WEZ of a WEB 13/20, 2026-11-17.
    "Status E-Heizung 1",
    "Status E-Heizung 2",
    "Betriebsstunden E1",
    "Betriebsstunden E2",
    # Heizkreis n > Einstellungen of a WEB 13/20, 2026-11-17.
    "Funktion",
    "Anforderung",
    "Estrich",
    "Außenfühlerzuordnung",
    "Frostschutz",
    "Frostbetrieb",
    "Absenkmodus",
    "Gebäude",
    "Schwimmbad",
    "Name",
}
# Titles read on one page and shown, unread, on another.
NOT_READ_ON = {
    # Warmwasser > Einstellungen of a WEB 13/20, 2026-11-17: Modbus carries
    # its raise; the rest nobody asked for.
    "hot_water_settings": {
        "SG Ready Anhebung",
        "Schaltdifferenz",
        "Maximaltemperatur",
        "Vorlaufüberhöhung",
        "Ladezeit max",
    },
}
UNITS_OF_RUNNING_TOTALS = {"KWh", "h"}
COUNTS = {
    "schaltspiele_verdichter",
    "schaltspiele_abtauen",
    "schaltspiele_e1",
    "schaltspiele_e2",
}
WHAT_A_UNIT_IS = {
    "°C": (UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE),
    "K": (UnitOfTemperature.KELVIN, SensorDeviceClass.TEMPERATURE_DELTA),
    "BAR": (UnitOfPressure.BAR, SensorDeviceClass.PRESSURE),
    "KW": (UnitOfPower.KILO_WATT, SensorDeviceClass.POWER),
    "KWh": (UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY),
    "Hz": (UnitOfFrequency.HERTZ, SensorDeviceClass.FREQUENCY),
    "m3/h": (
        UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR,
        SensorDeviceClass.VOLUME_FLOW_RATE,
    ),
    "h": (UnitOfTime.HOURS, SensorDeviceClass.DURATION),
    "%": (PERCENTAGE, None),
    "rpm": (REVOLUTIONS_PER_MINUTE, None),
    "": (None, None),
    None: (None, None),
}


@pytest.mark.parametrize("off", ["Aus", "off"], ids=["German", "English"])
@pytest.mark.parametrize("sensor", WEBIF_SENSORS, ids=lambda sensor: sensor.key)
def test_aus_reads_0_only_for_an_idle_power_or_speed(sensor, off):
    """Elsewhere "Aus" read as 0 too: on a rising total that is a meter reset
    to Home Assistant's statistics, which then count the next reading in full
    again; on the power limit it more likely means no limit. A text keeps
    the word. Set to English, the controller writes "off"."""
    if sensor.shown_unit is None:
        assert reading(sensor, off) == off
    elif sensor.key in IDLE_SHOWN_AS_AUS:
        assert reading(sensor, off) == 0.0
    else:
        assert reading(sensor, off) is None


@pytest.mark.parametrize("sensor", WEBIF_SENSORS, ids=lambda sensor: sensor.key)
def test_no_value_reads_0_only_for_the_setpoint_temperature(sensor):
    """The page shows the setpoint as "--" while nothing is demanded; read as
    unknown it left a gap in the history, as the Modbus setpoints did.
    Elsewhere "--" is no value, not a 0."""
    expected = 0.0 if sensor.key in NO_DEMAND_SHOWN_AS_DASHES else None
    assert reading(sensor, "--") == expected


def test_an_energy_shows_the_three_decimals_the_controller_gives():
    """One decimal rounded a day's 0.013 kWh to 0.0 kWh: the finer resolution
    these sensors were taken in for."""
    energies = [
        sensor
        for sensor in WEBIF_SENSORS
        if sensor.device_class is SensorDeviceClass.ENERGY
    ]

    assert len(energies) == 12
    assert {sensor.suggested_display_precision for sensor in energies} == {3}


def test_every_page_requires_the_titles_of_its_sensors():
    """The value list: the 31 values only the web interface has on the heat
    pump page but the conditional one, all 14 statistics, the two heating
    settings, and the modulation on its own form."""
    assert {page: len(titles) for page, titles in REQUIRED_TITLES[WBB].items()} == {
        HEAT_PUMP_PAGE: 30,
        STATISTICS_PAGE: 14,
        HEATING_PAGE: 2,
        MODULATION_PAGE: 1,
    }


def test_an_evoblock_must_show_every_row_it_reads_but_the_conditional_one():
    """Of the rows a WEB 13/20 showed: one tagged for a WBB alone would drop a
    sensor and a row of the whole-page check, without a word."""
    assert REQUIRED_TITLES[EVOBLOCK] == {
        page: {title for title, _ in shown}
        - READ_OVER_MODBUS_OR_CONDITIONAL
        - NOT_READ_ON.get(page, set())
        for page, shown in ROWS.items()
    }


@pytest.mark.parametrize("sensor", WEBIF_SENSORS, ids=lambda sensor: sensor.key)
def test_a_shown_unit_reaches_home_assistant_as_what_it_is(sensor):
    """A power stored as W from a page that shows KW is off by a thousand, and
    nothing else looks at it."""
    assert (
        sensor.native_unit_of_measurement,
        sensor.device_class,
    ) == WHAT_A_UNIT_IS[sensor.shown_unit]


@pytest.mark.parametrize(
    "sensor",
    [sensor for sensor in WEBIF_SENSORS if sensor.shown_unit is not None],
    ids=lambda sensor: sensor.key,
)
def test_a_running_total_is_kept_as_one(sensor):
    """Kept as a measurement, Home Assistant's long-term statistics average
    what they should add up."""
    total = sensor.shown_unit in UNITS_OF_RUNNING_TOTALS or sensor.key in COUNTS
    expected = (
        SensorStateClass.TOTAL_INCREASING if total else SensorStateClass.MEASUREMENT
    )

    assert sensor.state_class is expected


def test_the_power_output_sits_with_the_heat_pump():
    assert _description("leistungsabgabe").topic == DEVICES.WP


@pytest.mark.parametrize("model", MODELS)
def test_no_two_values_of_a_family_share_a_key_or_a_title(model):
    """Two sensors with one key would be one entity; the catalogue holds a
    key twice only for a value the families show under different titles."""
    values = VALUES[model]

    assert len({value.key for value in values}) == len(values)
    assert len({(value.page, value.title) for value in values}) == len(values)


@pytest.mark.parametrize("page", list(REQUIRED_TITLES[WBB]))
def test_every_value_has_an_english_title_no_other_value_has(page):
    """Set to English, the controller shows each value under a title of its
    own; one equal to another value's title would be read as that value."""
    values = [value for value in VALUES[WBB] if value.page == page]
    titles = [value.title for value in values]

    assert len({value.english_title for value in values}) == len(values)
    for index, value in enumerate(values):
        assert value.english_title not in titles[:index] + titles[index + 1 :]


def test_a_sensor_shows_its_title_on_its_page():
    sensor = _sensor("hochdruck", {HEAT_PUMP_PAGE: {"Hochdruck": "24.4 BAR"}})

    assert sensor.available
    assert sensor.native_value == 24.4


def test_a_sensor_of_a_page_gone_is_unavailable():
    """The page failed twice in a row; its values are no longer shown."""
    sensor = _sensor("hochdruck", {HEAT_PUMP_PAGE: None})

    assert not sensor.available


@pytest.mark.parametrize("key", ["hochdruck", "jaz_jahr", "schaltdifferenz_heizen"])
def test_a_sensor_sits_on_the_web_interface_device_with_an_id_of_its_own(key):
    """A device belongs to one config entry: the pump entry's devices are
    not the web interface entry's to add to."""
    sensor = _sensor(key, {})

    assert sensor.unique_id == f"{CONST.DEF_PREFIX}webif_{key}"
    assert identifiers_of(sensor.device_info) == {(CONST.DOMAIN, DEVICES.WEBIF)}


@pytest.mark.parametrize(("key", "topic"), [("hochdruck", "WP_"), ("jaz_jahr", "ST_")])
def test_the_topic_option_names_a_sensor_like_its_modbus_siblings(key, topic):
    coordinator = SimpleNamespace(data={}, last_update_success=True)
    pump_data = {**PUMP_DATA, CONF.NAME_TOPIC_PREFIX: True}

    sensor = WebifSensor(coordinator, pump_data, _description(key))

    assert sensor.translation_placeholders == {"prefix": topic}


def test_the_device_prefix_option_names_a_sensor_too():
    """The option is the pump entry's; the web interface's values follow it
    like their Modbus siblings, while the README and the dialog spoke of
    register entities only."""
    coordinator = SimpleNamespace(data={}, last_update_success=True)
    pump_data = {**PUMP_DATA, CONF.NAME_DEVICE_PREFIX: True}

    sensor = WebifSensor(coordinator, pump_data, _description("hochdruck"))

    assert sensor.translation_placeholders == {"prefix": f"{CONST.DEF_PREFIX}_"}
