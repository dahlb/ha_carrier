"""Workflow tests for Carrier sensor platform registration."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from carrier_api import TemperatureUnits
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM
import pytest

from custom_components.ha_carrier.const import DOMAIN
from custom_components.ha_carrier.sensor import (
    CarrierSensor,
    start_of_last_month,
    start_of_yesterday,
)

from .conftest import FakeCarrierApiConnection, build_carrier_system, entity_id_for_unique_id

# Home Assistant converts the 1200 CFM fixture airflow to m³/min under the metric unit system.
AIRFLOW_METRIC_STATE = "33.9802159104"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unique_id", "expected_state"),
    [
        ("abc123_outdoor_temperature", "4.44444444444444"),
        ("abc123_filter_remaining", "80"),
        ("abc123_airflow", AIRFLOW_METRIC_STATE),
        ("abc123_static_pressure", "0.2"),
        ("abc123_zone_1_temperature", "21.1111111111111"),
        ("abc123_zone_1_humidity", "45"),
        ("abc123_cooling_energy_year_to_date", "100"),
        ("abc123_cooling_energy_yesterday", "1"),
        ("abc123_cooling_energy_last_month", "10"),
    ],
)
async def test_sensor_platform_registers_representative_state_sensors(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
    unique_id: str,
    expected_state: str,
) -> None:
    """Register representative system, zone, timestamp, and energy sensors."""
    await setup_integration()

    entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
    state = hass.states.get(entity_id)

    assert state is not None
    assert state.state == expected_state


@pytest.mark.asyncio
async def test_energy_sensors_use_carrier_api_energy_helpers(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Register energy sensors from mapped Carrier API energy helpers."""
    carrier_api.systems = [build_carrier_system()]

    await setup_integration()

    expected_states = {
        "abc123_cooling_energy_year_to_date": "100",
        "abc123_cooling_energy_yesterday": "1",
        "abc123_cooling_energy_last_month": "10",
    }
    for unique_id, expected_state in expected_states.items():
        entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
        state = hass.states.get(entity_id)

        assert state is not None
        assert state.state == expected_state
    assert er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, "abc123_gas_energy_year_to_date"
    )


@pytest.mark.asyncio
async def test_gas_energy_sensors_convert_kbtu_to_kwh(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Report Carrier's kBTU gas energy totals in kWh."""
    carrier_api.systems = [build_carrier_system()]

    await setup_integration()

    # The fixture reports 300, 4 and 40 kBTU of gas for the year, day and month.
    expected_kbtu = {
        "abc123_gas_energy_year_to_date": 300,
        "abc123_gas_energy_yesterday": 4,
        "abc123_gas_energy_last_month": 40,
    }
    for unique_id, kbtu in expected_kbtu.items():
        state = hass.states.get(entity_id_for_unique_id(hass, "sensor", unique_id))

        assert state is not None
        assert state.attributes["unit_of_measurement"] == "kWh"
        assert float(state.state) == pytest.approx(kbtu * 0.29307107)


@pytest.mark.asyncio
async def test_energy_sensor_names_use_carrier_api_metric_labels_with_stable_unique_ids(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Use Carrier API metric labels without changing entity unique IDs."""
    await setup_integration()

    expected_names = {
        "abc123_hp_heat_energy_year_to_date": "Home Heat Pump Heat Energy Year to Date",
        "abc123_hp_heat_energy_yesterday": "Home Heat Pump Heat Energy Yesterday",
        "abc123_hp_heat_energy_last_month": "Home Heat Pump Heat Energy Last Month",
    }
    for unique_id, expected_name in expected_names.items():
        entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
        state = hass.states.get(entity_id)

        assert state is not None
        assert state.attributes["friendly_name"] == expected_name


@pytest.mark.asyncio
async def test_sensor_platform_registers_propane_and_lifecycle_sensors(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Register optional propane, humidifier, UV, ventilator, and variable-capacity sensors."""
    carrier_api.systems = [build_carrier_system()]
    system = carrier_api.systems[0]
    system.config.fuel_type = "propane"
    system.config.gas_unit = "gallon"

    await setup_integration()

    expected_states = {
        "abc123_propane_consumption_year_to_date": "12.3854677194896",
        "abc123_propane_usage_year_to_date": "3.33141984548898",
        "abc123_humidifier_remaining": "70",
        "abc123_uv_lamp_remaining": "90",
        "abc123_ventilator_remaining": "60",
        "abc123_odu_var": "unavailable",
        "abc123_idu_status": "idle",
    }
    for unique_id, expected_state in expected_states.items():
        entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
        state = hass.states.get(entity_id)

        assert state is not None
        assert state.state == expected_state


@pytest.mark.asyncio
async def test_unit_status_sensors_report_state_and_split_readings_into_sensors(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Report unit status as state only; unit readings are their own sensors."""
    carrier_api.systems = [build_carrier_system()]

    await setup_integration()

    for unique_id in ("abc123_odu_status", "abc123_idu_status"):
        state = hass.states.get(entity_id_for_unique_id(hass, "sensor", unique_id))

        assert state is not None
        assert state.state == "idle"
        assert not {
            "airflow_cfm",
            "blower_rpm",
            "operational_status",
            "static_pressure",
            "line_voltage",
        } & set(state.attributes)
    blower = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_blower_speed"))
    assert blower is not None
    assert blower.state == "500"
    assert blower.attributes["unit_of_measurement"] == "rpm"

    expected_states = {
        "abc123_airflow": AIRFLOW_METRIC_STATE,
        "abc123_static_pressure": "0.2",
    }
    for unique_id, expected_state in expected_states.items():
        entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
        state = hass.states.get(entity_id)

        assert state is not None
        assert state.state == expected_state


@pytest.mark.asyncio
async def test_unit_status_sensors_do_not_expose_raw_attributes_when_mapped_units_are_missing(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Avoid exposing raw status attributes when mapped unit helpers are missing."""
    carrier_api.systems = [build_carrier_system()]
    status = carrier_api.systems[0].status
    status.outdoor_unit = None
    status.indoor_unit = None

    await setup_integration()

    expected_states = {
        "abc123_airflow": AIRFLOW_METRIC_STATE,
        "abc123_static_pressure": "0.2",
    }
    for unique_id, expected_state in expected_states.items():
        entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
        state = hass.states.get(entity_id)

        assert state is not None
        assert state.state == expected_state

    for unique_id in ("abc123_odu_status", "abc123_idu_status"):
        entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
        state = hass.states.get(entity_id)

        assert state is not None
        assert not (
            {
                "airflow_cfm",
                "blwrpm",
                "blower_rpm",
                "cfm",
                "operational_status",
                "opstat",
                "static_pressure",
                "statpress",
                "type",
            }
            & set(state.attributes)
        )


@pytest.mark.asyncio
async def test_airflow_and_static_pressure_fall_back_when_mapped_fields_are_missing(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Use top-level status values when mapped indoor unit fields are partial."""
    carrier_api.systems = [build_carrier_system()]
    status = carrier_api.systems[0].status
    indoor_unit = status.indoor_unit
    assert indoor_unit is not None
    status.indoor_unit = type(indoor_unit)({"opstat": "idle", "blwrpm": 500})

    await setup_integration()

    expected_states = {
        "abc123_airflow": AIRFLOW_METRIC_STATE,
        "abc123_static_pressure": "0.2",
    }
    for unique_id, expected_state in expected_states.items():
        entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
        state = hass.states.get(entity_id)

        assert state is not None
        assert state.state == expected_state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outdoor_status", "expected_state"),
    [
        ("42", "on"),
        ("off", "off"),
        ("standby", "standby"),
    ],
)
async def test_sensor_platform_maps_outdoor_operational_status_variants(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    outdoor_status: str,
    expected_state: str,
) -> None:
    """Map numeric and text outdoor-unit statuses to stable sensor states."""
    carrier_api.systems = [build_carrier_system()]
    carrier_api.systems[0].status.outdoor_unit_operational_status = outdoor_status

    await setup_integration()

    entity_id = entity_id_for_unique_id(hass, "sensor", "abc123_odu_status")
    state = hass.states.get(entity_id)

    assert state is not None
    assert state.state == expected_state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operational_status", "expected_state"),
    [
        ("off", "0"),
        ("low", "1"),
        ("med", "2"),
        ("Medium", "2"),
        ("high", "3"),
        # Not a stage: unavailable rather than a guess.
        ("on", "unavailable"),
        (None, "unavailable"),
        # A placeholder object or blank text instead of status text.
        ({}, "unavailable"),
        ("", "unavailable"),
    ],
)
async def test_electric_fan_coil_reports_its_heat_stage(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    operational_status: Any,
    expected_state: str,
) -> None:
    """Turn an electric fan coil's operational status text into a 0-3 heat stage."""
    carrier_api.systems = [build_carrier_system()]
    system = carrier_api.systems[0]
    assert system.status.indoor_unit is not None
    system.status.indoor_unit.type = "fancoilelectric"
    system.status.indoor_unit_operational_status = operational_status

    await setup_integration()

    state = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_electric_heat_stage"))

    assert state is not None
    assert state.state == expected_state


@pytest.mark.asyncio
async def test_other_indoor_units_get_no_electric_heat_stage_sensor(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Create the heat stage sensor only for fan coils with electric heat."""
    carrier_api.systems = [build_carrier_system()]
    assert carrier_api.systems[0].status.indoor_unit is not None
    carrier_api.systems[0].status.indoor_unit.type = "furnacemodulating"

    await setup_integration()

    assert (
        er.async_get(hass).async_get_entity_id("sensor", DOMAIN, "abc123_electric_heat_stage")
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operational_status", "expected_state"),
    [("67", "67.0"), ("off", "0.0"), ("idle", "unavailable")],
)
async def test_modulating_furnace_registers_idu_var_sensor(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    operational_status: str,
    expected_state: str,
) -> None:
    """Report a modulating furnace's operational status as a percentage."""
    carrier_api.systems = [build_carrier_system()]
    system = carrier_api.systems[0]
    assert system.status.indoor_unit is not None
    system.status.indoor_unit.type = "furnacemodulating"
    system.status.indoor_unit_operational_status = operational_status

    await setup_integration()

    state = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_idu_var"))

    assert state is not None
    assert state.state == expected_state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operational_status", "gas_valve_open", "inducer_rpm", "expected_status", "expected_var"),
    [
        # Issue #524: a modulating furnace reports opstat off while it fires.
        ("off", True, 2460, "on", "unknown"),
        ("off", None, 2720, "on", "unknown"),
        # Inducer running for the pre-purge, gas valve still closed.
        ("off", False, 2305, "off", "0.0"),
        ("off", None, 0, "off", "0.0"),
        ("off", None, None, "off", "0.0"),
        ("65", True, 2360, "65", "65.0"),
    ],
)
async def test_idu_sensors_fall_back_to_the_burner_while_opstat_is_off(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    operational_status: str,
    gas_valve_open: bool | None,
    inducer_rpm: int | None,
    expected_status: str,
    expected_var: str,
) -> None:
    """Report a firing furnace as on, with an unknown rate, while Carrier says off."""
    carrier_api.systems = [build_carrier_system()]
    system = carrier_api.systems[0]
    indoor_unit = system.status.indoor_unit
    assert indoor_unit is not None
    indoor_unit.type = "furnacemodulating"
    indoor_unit.gas_valve_open = gas_valve_open
    indoor_unit.inducer_rpm = inducer_rpm
    system.status.indoor_unit_operational_status = operational_status

    await setup_integration()

    status_state = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_idu_status"))
    var_state = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_idu_var"))

    assert status_state is not None
    assert status_state.state == expected_status
    assert var_state is not None
    assert var_state.state == expected_var


def _refresh_entities(hass: HomeAssistant, entry: Any) -> None:
    """Push the coordinator's current (mutated) data to every entity.

    Args:
        hass: Home Assistant instance.
        entry: Loaded Carrier config entry.
    """
    entry.runtime_data.async_update_listeners()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unique_id", "mutate"),
    [
        ("abc123_filter_remaining", lambda system: setattr(system.status, "filter_used", None)),
        (
            "abc123_humidifier_remaining",
            lambda system: setattr(system.status, "humidity_level", None),
        ),
        ("abc123_uv_lamp_remaining", lambda system: setattr(system.status, "uv_lamp_level", None)),
        (
            "abc123_ventilator_remaining",
            lambda system: setattr(system.status, "ventilator_level", None),
        ),
        (
            "abc123_airflow",
            lambda system: (
                setattr(system.status.indoor_unit, "airflow_cfm", None),
                setattr(system.status, "airflow_cfm", None),
            ),
        ),
        (
            "abc123_odu_status",
            lambda system: setattr(system.status, "outdoor_unit_operational_status", None),
        ),
        (
            "abc123_gas_usage_year_to_date",
            lambda system: setattr(
                system.energy, "value_for_period_metric", lambda period, metric: None
            ),
        ),
    ],
)
async def test_sensors_go_unavailable_when_carrier_omits_their_value(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    unique_id: str,
    mutate: Callable[[Any], Any],
) -> None:
    """Mark a sensor unavailable instead of reporting a stale or bogus value."""
    entry = await setup_integration()
    entity_id = entity_id_for_unique_id(hass, "sensor", unique_id)
    assert hass.states.get(entity_id).state != STATE_UNAVAILABLE

    mutate(carrier_api.systems[0])
    _refresh_entities(hass, entry)
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE


@pytest.mark.asyncio
async def test_propane_sensor_goes_unavailable_without_gas_usage(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Mark the propane sensor unavailable when Carrier omits year-to-date gas usage."""
    system = carrier_api.systems[0]
    system.config.fuel_type = "propane"
    entry = await setup_integration()
    entity_id = entity_id_for_unique_id(hass, "sensor", "abc123_propane_consumption_year_to_date")
    assert hass.states.get(entity_id).state != STATE_UNAVAILABLE

    system.energy.value_for_period_metric = lambda period, metric: None
    _refresh_entities(hass, entry)
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gas_unit", "expected_state"),
    [
        # Carrier reports 300 kBTU whatever gas unit the thermostat displays.
        ("therm", str(300 / 100 * 2.8328611898017)),
        ("gjoule", str(300 / 947.8171203 * 25.5)),
        ("unknown", STATE_UNAVAILABLE),
    ],
)
async def test_gas_usage_sensor_converts_or_rejects_each_gas_unit(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    gas_unit: str,
    expected_state: str,
) -> None:
    """Convert Carrier's kBTU gas total to cubic meters and refuse an unknown gas unit."""
    carrier_api.systems[0].config.gas_unit = gas_unit
    await setup_integration()

    state = hass.states.get(
        entity_id_for_unique_id(hass, "sensor", "abc123_gas_usage_year_to_date")
    )

    assert state is not None
    if expected_state == STATE_UNAVAILABLE:
        assert state.state == STATE_UNAVAILABLE
    else:
        assert float(state.state) == pytest.approx(float(expected_state))


@pytest.mark.asyncio
async def test_sensor_platform_skips_sensors_for_missing_equipment(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Skip sensors for missing equipment and read zone temperatures in Celsius."""
    system = build_carrier_system(has_heat_pump=False)
    system.config.uv_enabled = False
    system.config.humidifier_enabled = False
    system.config.ventilator_enabled = False
    system.config.fuel_type = None
    system.status.temperature_unit = TemperatureUnits.CELSIUS
    carrier_api.systems = [system]
    await setup_integration()

    registry = er.async_get(hass)
    for unique_id in (
        "abc123_odu_var",
        "abc123_uv_lamp_remaining",
        "abc123_humidifier_remaining",
        "abc123_ventilator_remaining",
        "abc123_gas_usage_year_to_date",
    ):
        assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None
    zone_temperature = hass.states.get(
        entity_id_for_unique_id(hass, "sensor", "abc123_zone_1_temperature")
    )
    # A Celsius thermostat reports its 70 degree reading as Celsius, not converted.
    assert zone_temperature is not None
    assert zone_temperature.state == "70.0"


@pytest.mark.asyncio
async def test_base_sensor_requires_a_serial_and_defaults_to_unavailable(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Reject a missing serial and stay unavailable until a subclass reads data."""
    entry = await setup_integration()
    coordinator = entry.runtime_data

    with pytest.raises(ValueError, match="serial is required"):
        CarrierSensor("Test", coordinator, None)

    assert CarrierSensor("Test", coordinator, "ABC123").available is False


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamp_type", ["all_data", "websocket", "energy"])
async def test_last_updated_sensors_are_disabled_by_default(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
    timestamp_type: str,
) -> None:
    """Register the diagnostic last-updated sensors disabled until a user enables them."""
    await setup_integration()

    entry = er.async_get(hass).async_get(
        entity_id_for_unique_id(hass, "sensor", f"abc123_{timestamp_type}_last_updated")
    )

    assert entry is not None
    assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entry.entity_category is EntityCategory.DIAGNOSTIC
    assert hass.states.get(entry.entity_id) is None


# Readings from carrier_api's diagnostic-device-info fixtures (a heat pump
# heating at ~37 °F outdoors for the inverter and discharge readings).
# The outdoor unit reports ``blwrpm``, ``comprpm`` and ``outdoorfanrpm``: the
# compressor and outdoor fan speed sensors must each follow their own reading,
# not repeat the blower speed.
OUTDOOR_DIAGNOSTICS: dict[str, Any] = {
    "blower_rpm": 940,
    "compressor_rpm": 2580,
    "outdoor_fan_rpm": 310,
    "outdoor_coil_temperature": 76.0,
    "discharge_temperature": 140.0,
    "suction_temperature": 78.0,
    "suction_pressure": 193.0,
    "suction_superheat": 4.65234375,
    "line_voltage": 246,
    "line_current": 4.3,
    "discharge_pressure": 265.0,
    "discharge_superheat": 13.32,
    "expansion_valve_position": 23,
    "dc_bus_voltage": 324.2,
    "inverter_temperature": 76.3,
    "operating_mode": "heating",
    "lockout_active": False,
}
OUTDOOR_SENSOR_IDS = (
    "abc123_compressor_speed",
    "abc123_outdoor_fan_speed",
    "abc123_outdoor_coil_temperature",
    "abc123_discharge_temperature",
    "abc123_suction_temperature",
    "abc123_suction_pressure",
    "abc123_suction_superheat",
    "abc123_line_voltage",
    "abc123_line_current",
    "abc123_discharge_pressure",
    "abc123_discharge_superheat",
    "abc123_expansion_valve_position",
    "abc123_dc_bus_voltage",
    "abc123_inverter_temperature",
    "abc123_outdoor_unit_mode",
)


async def _enable_and_reload(
    hass: HomeAssistant, entry: Any, entities: list[tuple[str, str]]
) -> None:
    """Enable disabled-by-default entities and reload so they are added.

    Args:
        hass: Home Assistant instance.
        entry: Loaded Carrier config entry.
        entities: ``(domain, unique_id)`` pairs to enable.
    """
    registry = er.async_get(hass)
    for domain, unique_id in entities:
        registry.async_update_entity(
            entity_id_for_unique_id(hass, domain, unique_id), disabled_by=None
        )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("system_unit", "ha_units", "temperature_unit", "pressure"),
    [
        (TemperatureUnits.FAHRENHEIT, US_CUSTOMARY_SYSTEM, "°F", (193.0, "psi")),
        # Suction pressure is always psi from Carrier; a metric HA shows it in kPa.
        (TemperatureUnits.CELSIUS, METRIC_SYSTEM, "°C", (193.0 * 6.894757, "kPa")),
    ],
)
async def test_outdoor_unit_diagnostic_sensors_are_disabled_until_enabled(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    system_unit: TemperatureUnits,
    ha_units: Any,
    temperature_unit: str,
    pressure: tuple[float, str],
) -> None:
    """Register outdoor readings disabled, then report them once enabled.

    Temperatures are reported in the thermostat's configured unit.
    """
    hass.config.units = ha_units
    carrier_api.systems[0].status.temperature_unit = system_unit
    outdoor_unit = carrier_api.systems[0].status.outdoor_unit
    for field, value in OUTDOOR_DIAGNOSTICS.items():
        setattr(outdoor_unit, field, value)
    entry = await setup_integration()
    registry = er.async_get(hass)
    for unique_id in OUTDOOR_SENSOR_IDS:
        registry_entry = registry.async_get(entity_id_for_unique_id(hass, "sensor", unique_id))
        assert registry_entry is not None
        assert registry_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert registry_entry.entity_category is EntityCategory.DIAGNOSTIC

    await _enable_and_reload(
        hass, entry, [("sensor", unique_id) for unique_id in OUTDOOR_SENSOR_IDS]
    )

    expected = {
        "abc123_compressor_speed": ("2580", "rpm"),
        "abc123_outdoor_fan_speed": ("310", "rpm"),
        "abc123_outdoor_coil_temperature": ("76.0", temperature_unit),
        "abc123_discharge_temperature": ("140.0", temperature_unit),
        "abc123_suction_temperature": ("78.0", temperature_unit),
        "abc123_suction_superheat": ("4.65234375", temperature_unit),
        "abc123_line_voltage": ("246", "V"),
        "abc123_line_current": ("4.3", "A"),
        "abc123_discharge_superheat": ("13.32", temperature_unit),
        "abc123_expansion_valve_position": ("23", None),
        "abc123_dc_bus_voltage": ("324.2", "V"),
    }
    for unique_id, (value, unit) in expected.items():
        state = hass.states.get(entity_id_for_unique_id(hass, "sensor", unique_id))
        assert state is not None, unique_id
        assert (state.state, state.attributes.get("unit_of_measurement")) == (value, unit), (
            unique_id
        )
    suction_pressure = hass.states.get(
        entity_id_for_unique_id(hass, "sensor", "abc123_suction_pressure")
    )
    assert suction_pressure is not None
    assert float(suction_pressure.state) == pytest.approx(pressure[0], rel=1e-4)
    assert suction_pressure.attributes["unit_of_measurement"] == pressure[1]
    discharge_pressure = hass.states.get(
        entity_id_for_unique_id(hass, "sensor", "abc123_discharge_pressure")
    )
    assert discharge_pressure is not None
    assert float(discharge_pressure.state) == pytest.approx(265.0 * pressure[0] / 193.0, rel=1e-4)
    assert discharge_pressure.attributes["unit_of_measurement"] == pressure[1]
    mode = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_outdoor_unit_mode"))
    assert mode is not None
    assert mode.state == "heating"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operating_mode", "expected_state"),
    [
        ("heating", "heating"),
        ({}, STATE_UNAVAILABLE),
        ("", STATE_UNAVAILABLE),
        (None, STATE_UNAVAILABLE),
    ],
)
async def test_outdoor_unit_mode_shows_only_text(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    operating_mode: Any,
    expected_state: str,
) -> None:
    """Show Carrier's mode text, and unavailable for a placeholder or nothing."""
    outdoor_unit = carrier_api.systems[0].status.outdoor_unit
    assert outdoor_unit is not None
    outdoor_unit.operating_mode = operating_mode
    entry = await setup_integration()
    await _enable_and_reload(hass, entry, [("sensor", "abc123_outdoor_unit_mode")])

    state = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_outdoor_unit_mode"))

    assert state is not None
    assert state.state == expected_state


@pytest.mark.asyncio
async def test_superheat_converts_as_a_difference_and_inverter_temperature_as_a_temperature(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Convert °F readings to °C by their kind.

    Superheat is a temperature difference: shown in °C, it converts ×5/9 with
    no offset. The inverter temperature, which Carrier tags as °F whatever the
    thermostat's unit, is a temperature and follows a metric Home Assistant.
    """
    hass.config.units = METRIC_SYSTEM
    carrier_api.systems[0].status.temperature_unit = TemperatureUnits.FAHRENHEIT
    outdoor_unit = carrier_api.systems[0].status.outdoor_unit
    outdoor_unit.suction_superheat = 9.0
    outdoor_unit.discharge_superheat = 18.0
    outdoor_unit.inverter_temperature = 77.0
    entry = await setup_integration()
    superheat_ids = ("abc123_suction_superheat", "abc123_discharge_superheat")
    await _enable_and_reload(
        hass,
        entry,
        [("sensor", unique_id) for unique_id in (*superheat_ids, "abc123_inverter_temperature")],
    )
    registry = er.async_get(hass)
    for unique_id in superheat_ids:
        registry.async_update_entity_options(
            entity_id_for_unique_id(hass, "sensor", unique_id),
            "sensor",
            {"unit_of_measurement": "°C"},
        )
    await hass.async_block_till_done()

    expected = {
        "abc123_suction_superheat": 5.0,
        "abc123_discharge_superheat": 10.0,
        "abc123_inverter_temperature": 25.0,
    }
    for unique_id, value in expected.items():
        state = hass.states.get(entity_id_for_unique_id(hass, "sensor", unique_id))
        assert state is not None, unique_id
        assert float(state.state) == pytest.approx(value, abs=0.05), unique_id
        assert state.attributes["unit_of_measurement"] == "°C", unique_id


@pytest.mark.asyncio
async def test_unit_readings_stay_unavailable_until_carrier_reports_them(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Show an enabled outdoor reading as unavailable before any diagnostic message."""
    entry = await setup_integration()
    await _enable_and_reload(hass, entry, [("sensor", "abc123_line_voltage")])

    state = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_line_voltage"))

    assert state is not None
    assert state.state == STATE_UNAVAILABLE


@pytest.mark.asyncio
async def test_systems_without_an_outdoor_unit_get_no_outdoor_entities(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Skip outdoor readings and the lockout sensor for furnace-only systems."""
    carrier_api.systems[0].profile.outdoor_unit_type = "none"
    await setup_integration()
    registry = er.async_get(hass)

    for unique_id in OUTDOOR_SENSOR_IDS:
        assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None
    assert (
        registry.async_get_entity_id("binary_sensor", DOMAIN, "abc123_outdoor_unit_lockout") is None
    )
    assert registry.async_get_entity_id("sensor", DOMAIN, "abc123_blower_speed")


@pytest.mark.asyncio
async def test_blower_speed_falls_back_to_the_system_status_field(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Read blower speed from the top-level status when the indoor unit lacks it."""
    carrier_api.systems[0].status.indoor_unit = None
    await setup_integration()

    state = hass.states.get(entity_id_for_unique_id(hass, "sensor", "abc123_blower_speed"))

    assert state is not None
    assert state.state == "500"


@pytest.mark.asyncio
async def test_zone_damper_and_conditioning_sensors(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Register damper position and conditioning disabled, and report them once enabled."""
    entry = await setup_integration()
    damper_id = entity_id_for_unique_id(hass, "sensor", "abc123_zone_1_damper_position")
    conditioning_id = entity_id_for_unique_id(hass, "sensor", "abc123_zone_1_conditioning")
    registry = er.async_get(hass)
    for entity_id in (damper_id, conditioning_id):
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert registry_entry.entity_category is EntityCategory.DIAGNOSTIC
        assert hass.states.get(entity_id) is None

    await _enable_and_reload(
        hass,
        entry,
        [("sensor", "abc123_zone_1_damper_position"), ("sensor", "abc123_zone_1_conditioning")],
    )

    damper = hass.states.get(damper_id)
    assert damper is not None
    assert damper.state == "100"
    assert damper.attributes["friendly_name"] == "Home Living Room Damper Position"
    conditioning = hass.states.get(conditioning_id)
    assert conditioning is not None
    assert conditioning.state == "idle"


@pytest.mark.parametrize(
    ("now", "expected_yesterday", "expected_last_month"),
    [
        ((2026, 3, 15, 12, 0), date(2026, 3, 14), date(2026, 2, 1)),
        ((2026, 3, 1, 0, 30), date(2026, 2, 28), date(2026, 2, 1)),
        ((2026, 1, 1, 8, 0), date(2025, 12, 31), date(2025, 12, 1)),
    ],
)
def test_energy_period_starts_follow_local_calendar(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    now: tuple[int, int, int, int, int],
    expected_yesterday: date,
    expected_last_month: date,
) -> None:
    """Start yesterday and last month at local midnight, across month and year ends."""
    freezer.move_to(datetime(*now, tzinfo=dt_util.get_default_time_zone()))

    assert start_of_yesterday() == dt_util.start_of_local_day(expected_yesterday)
    assert start_of_last_month() == dt_util.start_of_local_day(expected_last_month)


@pytest.mark.asyncio
async def test_period_energy_sensors_report_last_reset(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Give the yesterday and last-month totals a last_reset at their period start."""
    freezer.move_to(datetime(2026, 3, 15, 12, 0, tzinfo=dt_util.get_default_time_zone()))
    carrier_api.systems = [build_carrier_system()]

    await setup_integration()

    expected_last_resets = {
        "abc123_cooling_energy_yesterday": date(2026, 3, 14),
        "abc123_cooling_energy_last_month": date(2026, 2, 1),
    }
    for unique_id, period_start in expected_last_resets.items():
        state = hass.states.get(entity_id_for_unique_id(hass, "sensor", unique_id))

        assert state is not None
        assert state.attributes["state_class"] == "total"
        assert state.attributes["last_reset"] == (
            dt_util.start_of_local_day(period_start).isoformat()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("ventilator_level", "expected"), [(0, "100"), (40, "60"), (100, "0")])
async def test_ventilator_remaining_sensor(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    ventilator_level: int,
    expected: str,
) -> None:
    """Report the ventilator maintenance level as a remaining percentage, enabled by default."""
    carrier_api.systems[0].status.ventilator_level = ventilator_level

    await setup_integration()

    entity_id = entity_id_for_unique_id(hass, "sensor", "abc123_ventilator_remaining")
    registry_entry = er.async_get(hass).async_get(entity_id)
    assert registry_entry is not None
    assert registry_entry.translation_key == "ventilator_remaining"
    assert registry_entry.disabled_by is None
    assert registry_entry.entity_category is None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == expected
    assert state.attributes["unit_of_measurement"] == "%"
    assert state.attributes["state_class"] == "measurement"
    assert state.attributes["friendly_name"] == "Home Ventilator Remaining"


@pytest.mark.asyncio
async def test_ventilator_remaining_sensor_follows_coordinator_updates(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Update the remaining percentage when a refresh reports a new ventilator level."""
    entry = await setup_integration()
    entity_id = entity_id_for_unique_id(hass, "sensor", "abc123_ventilator_remaining")
    assert hass.states.get(entity_id).state == "60"

    entry.runtime_data.systems[0].status.ventilator_level = 41
    entry.runtime_data.async_update_listeners()
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == "59"


@pytest.mark.parametrize(
    ("step", "expected"),
    [(0, "0"), (7, "47"), (8, "53"), (15, "100"), (None, STATE_UNAVAILABLE)],
)
async def test_zone_damper_position_converts_carrier_steps_to_percent(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    step: int | None,
    expected: str,
) -> None:
    """Report Carrier's 0-15 damper step as 0-100 %, and unavailable without a value."""
    carrier_api.systems[0].status.zones[0].damper_position = step
    entry = await setup_integration()
    await _enable_and_reload(hass, entry, [("sensor", "abc123_zone_1_damper_position")])

    state = hass.states.get(
        entity_id_for_unique_id(hass, "sensor", "abc123_zone_1_damper_position")
    )

    assert state is not None
    assert state.state == expected
    if step is not None:
        assert state.attributes["unit_of_measurement"] == "%"


@pytest.mark.asyncio
@pytest.mark.parametrize(("step", "expected"), [(-1, "0"), (16, "100")])
async def test_zone_damper_position_clamps_out_of_range_steps(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    step: int,
    expected: str,
) -> None:
    """Keep the percentage within 0-100 if Carrier ever reports a step outside 0-15."""
    carrier_api.systems[0].status.zones[0].damper_position = step
    entry = await setup_integration()
    await _enable_and_reload(hass, entry, [("sensor", "abc123_zone_1_damper_position")])

    state = hass.states.get(
        entity_id_for_unique_id(hass, "sensor", "abc123_zone_1_damper_position")
    )

    assert state is not None
    assert state.state == expected
