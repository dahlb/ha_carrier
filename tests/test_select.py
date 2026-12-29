"""Workflow tests for Carrier select entities."""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any

from carrier_api.const import VentilationSpeeds
from homeassistant.components.select import (
    ATTR_OPTION,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.ha_carrier.const import (
    DOMAIN,
    HEAT_SOURCE_IDU_ONLY_LABEL,
    HEAT_SOURCE_ODU_ONLY_LABEL,
    HEAT_SOURCE_SYSTEM_LABEL,
)
from custom_components.ha_carrier.select import CarrierSelect

from .conftest import (
    FakeCarrierApiConnection,
    build_carrier_system,
    entity_for_unique_id,
    entity_id_for_unique_id,
)


@pytest.mark.asyncio
async def test_select_platform_registers_heat_source_select(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Register a heat-source select entity for heat-capable systems."""
    await setup_integration()

    entity_id = entity_id_for_unique_id(hass, SELECT_DOMAIN, "abc123_heat_source")
    state = hass.states.get(entity_id)

    assert state is not None
    assert state.state == "system in control"
    assert HEAT_SOURCE_ODU_ONLY_LABEL in state.attributes["options"]


@pytest.mark.asyncio
async def test_select_option_calls_carrier_api_and_updates_local_state(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Write a selected heat source through Home Assistant services."""
    await setup_integration()
    entity_id = entity_id_for_unique_id(hass, SELECT_DOMAIN, "abc123_heat_source")

    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: entity_id, ATTR_OPTION: HEAT_SOURCE_ODU_ONLY_LABEL},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert carrier_api.calls[-1][0] == "set_heat_source"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == HEAT_SOURCE_ODU_ONLY_LABEL


@pytest.mark.asyncio
async def test_heat_source_select_without_a_heat_pump_or_known_fuel(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Offer only indoor-unit and system options, labelled generically without a fuel."""
    system = build_carrier_system(has_heat_pump=False)
    system.profile.indoor_unit_source = None
    carrier_api.systems = [system]
    await setup_integration()

    state = hass.states.get(entity_id_for_unique_id(hass, SELECT_DOMAIN, "abc123_heat_source"))

    assert state is not None
    assert state.attributes["options"] == [HEAT_SOURCE_IDU_ONLY_LABEL, HEAT_SOURCE_SYSTEM_LABEL]


@pytest.mark.asyncio
async def test_heat_source_select_rejects_an_unknown_option(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Raise a translated validation error for an option outside the list."""
    await setup_integration()
    entity = entity_for_unique_id(hass, SELECT_DOMAIN, "abc123_heat_source")

    with pytest.raises(ServiceValidationError) as raised:
        await entity.async_select_option("solar")

    assert raised.value.translation_key == "unsupported_heat_source"


@pytest.mark.asyncio
async def test_base_select_defaults_to_unavailable(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Stay unavailable until a subclass reads data."""
    entry = await setup_integration()

    assert CarrierSelect("Test", entry.runtime_data, "ABC123").available is False


@pytest.mark.asyncio
async def test_ventilation_speed_selects_show_the_home_profile_speeds(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Register heating and cooling ventilator speed selects for a system with a ventilator."""
    await setup_integration()

    for unique_id, expected in (
        ("abc123_ventilation_heating_speed", "low"),
        ("abc123_ventilation_cooling_speed", "high"),
    ):
        state = hass.states.get(entity_id_for_unique_id(hass, SELECT_DOMAIN, unique_id))
        assert state is not None
        assert state.state == expected
        assert state.attributes["options"] == ["low", "high"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "option", "expected_call", "raw_field"),
    [
        ("heating", "high", {"heating_speed": VentilationSpeeds.HIGH}, "ventspdhtg"),
        ("cooling", "low", {"cooling_speed": VentilationSpeeds.LOW}, "ventspdclg"),
    ],
)
async def test_ventilation_speed_select_writes_one_speed_and_keeps_it(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    mode: str,
    option: str,
    expected_call: dict[str, Any],
    raw_field: str,
) -> None:
    """Write only the selected speed, and keep it through a later config message.

    Carrier sends no websocket config message for a ventilator speed change,
    and the websocket updater rebuilds ``Config`` from ``config.raw`` for every
    ``InfinityConfig`` message, so the new speed has to be in the raw payload.
    """
    entry = await setup_integration()
    coordinator = entry.runtime_data
    entity_id = entity_id_for_unique_id(hass, SELECT_DOMAIN, f"abc123_ventilation_{mode}_speed")

    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: entity_id, ATTR_OPTION: option},
        blocking=True,
    )
    await coordinator.updated_callback(
        json.dumps(
            {
                "messageType": "InfinityConfig",
                "deviceId": "ABC123",
                "zones": [{"id": "1", "hold": "on"}],
            }
        )
    )
    await hass.async_block_till_done()

    assert carrier_api.calls[-1] == (
        "set_ventilation",
        {"system_serial": "ABC123", **expected_call},
    )
    config = coordinator.systems[0].config
    assert config.raw["humidityHome"][raw_field] == option
    assert config.home_ventilation is not None
    assert getattr(config.home_ventilation, f"{mode}_speed") == option
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == option


@pytest.mark.asyncio
async def test_ventilation_speed_select_rejects_an_unknown_option(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Refuse a speed that isn't one of the options, without writing anything."""
    entry = await setup_integration()
    select = entity_for_unique_id(hass, SELECT_DOMAIN, "abc123_ventilation_heating_speed")

    with pytest.raises(ServiceValidationError):
        await select.async_select_option("medium")

    assert not [call for call in carrier_api.calls if call[0] == "set_ventilation"]
    home_ventilation = entry.runtime_data.systems[0].config.home_ventilation
    assert home_ventilation is not None
    assert home_ventilation.heating_speed == "low"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            lambda system: setattr(system.config.home_ventilation, "heating_speed", "turbo"),
            "unavailable",
        ),
        (lambda system: setattr(system.config, "home_ventilation", None), "unavailable"),
    ],
)
async def test_ventilation_speed_select_is_unavailable_without_a_known_speed(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
    change: Callable[[Any], None],
    expected: str,
) -> None:
    """Show unavailable for a speed Carrier reports that isn't an option, or no Home profile."""
    entry = await setup_integration()
    coordinator = entry.runtime_data
    entity_id = entity_id_for_unique_id(hass, SELECT_DOMAIN, "abc123_ventilation_heating_speed")

    change(coordinator.systems[0])
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == expected


@pytest.mark.asyncio
async def test_no_ventilation_speed_selects_without_a_ventilator(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Create no ventilator speed selects for a system without a ventilator."""
    for system in carrier_api.systems:
        system.config.ventilator_enabled = False
    await setup_integration()

    registry = er.async_get(hass)
    for mode in ("heating", "cooling"):
        unique_id = f"abc123_ventilation_{mode}_speed"
        assert registry.async_get_entity_id(SELECT_DOMAIN, DOMAIN, unique_id) is None
