"""End-to-end Home Assistant workflow tests for Carrier integration behavior."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from inspect import isawaitable
from unittest.mock import AsyncMock, patch

from carrier_api import CarrierApiConnectionError
from carrier_api.errors import CarrierApiWebsocketError
from freezegun.api import FrozenDateTimeFactory
from homeassistant import config_entries
from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_HVAC_MODE,
    HVACMode,
)
from homeassistant.components.select import (
    ATTR_OPTION,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import REQUEST_REFRESH_DEFAULT_COOLDOWN, UpdateFailed
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.ha_carrier import async_migrate_entry
from custom_components.ha_carrier.const import (
    CONF_FULL_REFRESH_INTERVAL,
    CONF_INFINITE_HOLDS,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DOMAIN,
    HEAT_SOURCE_ODU_ONLY_LABEL,
    TRANSIENT_FAILURE_THRESHOLD,
)

from .conftest import (
    IDENTITY_ID,
    PASSWORD,
    USERNAME,
    FakeCarrierApiConnection,
    build_carrier_system,
    entity_id_for_unique_id,
)


@pytest.mark.asyncio
async def test_reauth_workflow_reloads_and_unloads_without_lingering_coordinator(
    hass: HomeAssistant,
    patch_carrier_api: FakeCarrierApiConnection,
) -> None:
    """Run setup, reauth, reload, and unload as one HA lifecycle workflow."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title=USERNAME,
        unique_id=IDENTITY_ID,
        data={CONF_USERNAME: USERNAME, CONF_PASSWORD: "old"},
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    form = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": config_entry.entry_id},
        data=config_entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        user_input={CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.data[CONF_PASSWORD] == PASSWORD
    await _async_unload_loaded_entry(hass, config_entry)


@pytest.mark.asyncio
async def test_options_workflow_reloads_and_unloads_without_lingering_coordinator(
    hass: HomeAssistant,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
) -> None:
    """Run setup, options update, reload, and unload as one HA lifecycle workflow."""
    config_entry = await setup_integration(options={CONF_INFINITE_HOLDS: True})
    first_coordinator = config_entry.runtime_data

    form = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        user_input={CONF_INFINITE_HOLDS: False},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options[CONF_INFINITE_HOLDS] is False
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data is not first_coordinator
    assert first_coordinator.websocket_task is None

    current_coordinator = config_entry.runtime_data
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert current_coordinator.websocket_task is None


@pytest.mark.asyncio
async def test_scheduled_refresh_uses_energy_path_and_unload_cancels_future_refresh(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
) -> None:
    """Advance HA time through a scheduled refresh and then unload cleanly."""
    config_entry = await setup_integration()
    carrier_api.calls.clear()

    async_fire_time_changed(
        hass,
        dt_util.utcnow() + timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES),
    )
    await hass.async_block_till_done()

    assert [call[0] for call in carrier_api.calls] == ["get_energy"]
    coordinator = config_entry.runtime_data
    await _async_unload_loaded_entry(hass, config_entry)

    carrier_api.calls.clear()
    async_fire_time_changed(
        hass,
        dt_util.utcnow() + timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES),
    )
    await hass.async_block_till_done()

    assert coordinator.websocket_task is None
    assert carrier_api.calls == []


@pytest.mark.asyncio
async def test_full_refresh_interval_option_drives_scheduled_full_refreshes(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Run a full refresh on every poll when the option is set to five minutes."""
    config_entry = await setup_integration(options={CONF_FULL_REFRESH_INTERVAL: 5})
    coordinator = config_entry.runtime_data
    assert coordinator.update_interval == timedelta(minutes=5)

    for _ in range(2):
        carrier_api.calls.clear()
        freezer.tick(timedelta(minutes=5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert [call[0] for call in carrier_api.calls if call[0] != "load_entry_level_data"] == [
            "load_data"
        ]

    await _async_unload_loaded_entry(hass, config_entry)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "expected"), [(0, 5), (-10, 5), (1000, 960)])
async def test_stored_full_refresh_interval_is_clamped(
    hass: HomeAssistant,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
    stored: int,
    expected: int,
) -> None:
    """Clamp a stored interval that bypassed the options flow instead of failing setup."""
    config_entry = await setup_integration(options={CONF_FULL_REFRESH_INTERVAL: stored})
    coordinator = config_entry.runtime_data

    assert config_entry.state is ConfigEntryState.LOADED
    assert coordinator.full_refresh_interval == timedelta(minutes=expected)
    await _async_unload_loaded_entry(hass, config_entry)


@pytest.mark.asyncio
async def test_failed_refresh_recovers_to_the_configured_poll_interval(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
) -> None:
    """Return to the configured poll interval, not the default, after a failed refresh."""
    config_entry = await setup_integration(options={CONF_FULL_REFRESH_INTERVAL: 10})
    coordinator = config_entry.runtime_data
    coordinator._data_flush = True
    carrier_api.load_data_error = CarrierApiConnectionError("temporary")

    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(minutes=1)

    carrier_api.load_data_error = None
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.update_interval == timedelta(minutes=10)
    await _async_unload_loaded_entry(hass, config_entry)


@pytest.mark.asyncio
async def test_refresh_failure_and_recovery_update_poll_interval_in_ha_workflow(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
) -> None:
    """Exercise HA coordinator refresh failure and recovery interval changes.

    Transient failures below the shared threshold keep entities available on
    their last known data; once the threshold escalates, the refresh fails and
    entities become unavailable until Carrier recovers.
    """
    config_entry = await setup_integration()
    coordinator = config_entry.runtime_data
    coordinator._data_flush = True
    carrier_api.load_data_error = CarrierApiConnectionError("temporary")

    with patch("custom_components.ha_carrier.resiliency.asyncio.sleep", AsyncMock()):
        await coordinator.async_refresh()

        assert coordinator.last_update_success is True
        assert coordinator.update_interval == timedelta(minutes=1)
        assert 0 < coordinator.resiliency.consecutive_transient < TRANSIENT_FAILURE_THRESHOLD

        while coordinator.resiliency.consecutive_transient < TRANSIENT_FAILURE_THRESHOLD:
            await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.update_interval == timedelta(minutes=1)

    carrier_api.load_data_error = None
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.update_interval == timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES)


@pytest.mark.asyncio
async def test_websocket_callback_updates_timestamp_and_survives_entry_unload(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
) -> None:
    """Drive registered websocket callbacks and then unload the HA entry."""
    config_entry = await setup_integration()
    coordinator = config_entry.runtime_data

    async def send(message: str) -> None:
        for callback in carrier_api.api_websocket.callbacks:
            result = callback(message)
            if isawaitable(result):
                await result
        await hass.async_block_till_done()

    await send("{}")
    assert coordinator.timestamp_websocket is None

    await send('{"messageType": "InfinityStatus", "deviceId": "ABC123", "oat": 70}')
    assert coordinator.timestamp_websocket is not None
    await _async_unload_loaded_entry(hass, config_entry)
    assert coordinator.websocket_task is None


@pytest.mark.asyncio
async def test_service_workflow_still_writes_after_config_entry_reload(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
) -> None:
    """Call HA services before and after a config-entry reload."""
    config_entry = await setup_integration()
    climate_entity_id = entity_id_for_unique_id(hass, CLIMATE_DOMAIN, "abc123_zone_1_thermostat")
    select_entity_id = entity_id_for_unique_id(hass, SELECT_DOMAIN, "abc123_heat_source")

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_HVAC_MODE,
        {ATTR_ENTITY_ID: climate_entity_id, ATTR_HVAC_MODE: HVACMode.COOL},
        blocking=True,
    )
    assert carrier_api.calls[-1][0] == "set_config_mode"

    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: select_entity_id, ATTR_OPTION: HEAT_SOURCE_ODU_ONLY_LABEL},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert carrier_api.calls[-1][0] == "set_heat_source"
    assert hass.states.get(climate_entity_id) is not None
    assert hass.states.get(select_entity_id) is not None


@pytest.mark.asyncio
async def test_registry_migration_workflow_preserves_entities_through_setup(
    hass: HomeAssistant,
    patch_carrier_api: FakeCarrierApiConnection,
) -> None:
    """Migrate legacy registry IDs, set up HA, and verify no stale IDs remain."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id=USERNAME,
        data={CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD},
    )
    config_entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    legacy_sensor = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        "ABC123_Outdoor Temperature",
        config_entry=config_entry,
    )
    legacy_climate = ent_reg.async_get_or_create(
        "climate",
        DOMAIN,
        "ABC123_Living Room",
        config_entry=config_entry,
    )

    assert await async_migrate_entry(hass, config_entry)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.version == 3
    assert config_entry.unique_id == IDENTITY_ID
    migrated_sensor = ent_reg.async_get(legacy_sensor.entity_id)
    migrated_climate = ent_reg.async_get(legacy_climate.entity_id)
    assert migrated_sensor is not None
    assert migrated_sensor.unique_id == "abc123_outdoor_temperature"
    assert migrated_climate is not None
    assert migrated_climate.unique_id == "abc123_zone_1_thermostat"
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, "ABC123_Outdoor Temperature") is None
    assert ent_reg.async_get_entity_id("climate", DOMAIN, "ABC123_Living Room") is None


async def _async_unload_loaded_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> None:
    """Unload a loaded Carrier entry and let HA settle pending tasks.

    Args:
        hass: Home Assistant test instance.
        config_entry: Config entry to unload when still loaded.
    """
    await hass.async_block_till_done()
    if config_entry.state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


async def _start_burner(hass: HomeAssistant, carrier_api: FakeCarrierApiConnection) -> str:
    """Report the burner firing over the websocket, and queue a fresh system to load.

    Every load parses a new payload with only what Carrier's systems query
    returns, which excludes the gas valve and inducer speed.

    Args:
        hass: Home Assistant instance with the integration set up.
        carrier_api: Fake Carrier API connection.

    Returns:
        str: Entity ID of the burner sensor, which is on.
    """
    burner = entity_id_for_unique_id(hass, "binary_sensor", "abc123_burner")
    await carrier_api.api_websocket.callbacks[0](
        '{"deviceId": "ABC123", "messageType": "diagnostic-device-info",'
        ' "value": {"idu": {"gasvalve": true, "inducerrpm": 2460}}}'
    )
    await hass.async_block_till_done()
    state = hass.states.get(burner)
    assert state is not None
    assert state.state == "on"
    carrier_api.systems = [build_carrier_system(name="Refreshed")]
    carrier_api.calls.clear()
    return burner


@pytest.mark.asyncio
async def test_burner_stays_available_across_a_scheduled_full_refresh(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Keep the burner state when a full refresh lacks the websocket-only readings.

    Regression test for dahlb/ha_carrier#551: each full refresh made the burner
    sensor unavailable until the next diagnostic-device-info message.
    """
    await setup_integration(options={CONF_FULL_REFRESH_INTERVAL: 5})
    burner = await _start_burner(hass, carrier_api)

    freezer.tick(timedelta(minutes=5, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert ("load_data", {}) in carrier_api.calls
    state = hass.states.get(burner)
    assert state is not None
    assert state.state == "on"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connection_end", "expected"),
    [
        pytest.param(CarrierApiWebsocketError("lost"), "unavailable", id="connection-failed"),
        pytest.param(KeyError("id"), "unavailable", id="data-error"),
        # Carrier closing the websocket is routine, and it reconnects right away.
        pytest.param(None, "on", id="closed-normally"),
    ],
)
async def test_burner_clears_only_when_the_websocket_fails(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Awaitable[ConfigEntry]],
    freezer: FrozenDateTimeFactory,
    connection_end: BaseException | None,
    expected: str,
) -> None:
    """Drop the burner state after a websocket failure, which can hide its shutdown."""
    monkeypatch.setattr("custom_components.ha_carrier.compute_backoff_delay", lambda *_: 0)
    await setup_integration()
    burner = await _start_burner(hass, carrier_api)

    carrier_api.api_websocket.connection_ends.put_nowait(connection_end)
    for _ in range(20):
        await asyncio.sleep(0)
    assert carrier_api.api_websocket.listener_calls == 2
    # The refresh the websocket loop requests is debounced.
    freezer.tick(timedelta(seconds=REQUEST_REFRESH_DEFAULT_COOLDOWN + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert ("load_data", {}) in carrier_api.calls
    state = hass.states.get(burner)
    assert state is not None
    assert state.state == expected
