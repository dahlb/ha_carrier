"""Workflow tests for Carrier integration setup and unload."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any

from carrier_api import CarrierApiAuthError, CarrierApiConnectionError, CarrierApiRateLimitError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_carrier import (
    SETUP_RATE_LIMIT_MESSAGE,
    _async_websocket_task_done,
    async_migrate_entry,
    async_remove_config_entry_device,
    async_setup_entry,
)
from custom_components.ha_carrier.const import CONFIG_FLOW_VERSION, DOMAIN
from custom_components.ha_carrier.coordinator import CarrierDataUpdateCoordinator
from custom_components.ha_carrier.exceptions import CarrierUnauthorizedError

from .conftest import PASSWORD, USERNAME, FakeCarrierApiConnection, build_carrier_system


def _config_entry_not_ready_from(error: BaseException) -> ConfigEntryNotReady:
    """Build a setup retry exception that preserves the wrapped cause."""
    config_entry_error = ConfigEntryNotReady("not ready")
    config_entry_error.__cause__ = error
    return config_entry_error


@pytest.mark.asyncio
async def test_setup_entry_loads_platforms_and_unload_cancels_websocket(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Set up the config entry through HA and unload the websocket task cleanly."""
    config_entry = await setup_integration()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.systems == carrier_api.systems
    assert config_entry.runtime_data.websocket_task is not None
    assert config_entry.runtime_data.api_connection.api_websocket.callbacks
    coordinator = config_entry.runtime_data

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert coordinator.websocket_task is None


@pytest.mark.asyncio
async def test_websocket_task_recovers_from_bad_update_data(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Any],
) -> None:
    """Keep the websocket task alive when Carrier sends malformed update data."""
    monkeypatch.setattr("custom_components.ha_carrier.compute_backoff_delay", lambda *_: 0)
    carrier_api.api_websocket.listener_errors.append(KeyError("id"))

    config_entry = await setup_integration()
    websocket_task = config_entry.runtime_data.websocket_task

    for _ in range(10):
        await hass.async_block_till_done()
        if carrier_api.api_websocket.listener_calls >= 2:
            break
        await asyncio.sleep(0)

    assert carrier_api.api_websocket.listener_calls == 2
    assert websocket_task is not None
    assert not websocket_task.done()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "websocket_error",
    [
        CarrierApiAuthError("unauthorized"),
        CarrierApiConnectionError("offline"),
    ],
)
async def test_websocket_task_recovers_from_carrier_api_error(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Any],
    websocket_error: Exception,
) -> None:
    """Keep websocket listening after the Carrier API reports a recoverable failure."""
    monkeypatch.setattr("custom_components.ha_carrier.compute_backoff_delay", lambda *_: 0)
    carrier_api.api_websocket.listener_errors.append(websocket_error)

    config_entry = await setup_integration()
    websocket_task = config_entry.runtime_data.websocket_task

    for _ in range(10):
        await hass.async_block_till_done()
        if carrier_api.api_websocket.listener_calls >= 2:
            break
        await asyncio.sleep(0)

    assert carrier_api.api_websocket.listener_calls == 2
    assert websocket_task is not None
    assert not websocket_task.done()


@pytest.mark.asyncio
async def test_websocket_task_stops_after_coordinator_escalates_to_reauth(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stop reconnecting, and so retrying the password, once reauth is required."""
    monkeypatch.setattr("custom_components.ha_carrier.compute_backoff_delay", lambda *_: 0)
    monkeypatch.setattr("custom_components.ha_carrier.WEBSOCKET_AUTH_RECOVERY_POLL_SECONDS", 0)
    carrier_api.api_websocket.listener_errors.append(CarrierApiAuthError("bad password"))

    async def _refresh_escalates(self: CarrierDataUpdateCoordinator) -> None:
        """Simulate a coordinator refresh that crossed the reauth threshold."""
        self.last_update_success = False
        self.last_exception = ConfigEntryAuthFailed("reauth required")

    monkeypatch.setattr(CarrierDataUpdateCoordinator, "async_request_refresh", _refresh_escalates)

    with caplog.at_level(logging.ERROR, logger="custom_components.ha_carrier"):
        config_entry = await setup_integration()
        coordinator = config_entry.runtime_data

        for _ in range(10):
            await hass.async_block_till_done()
            if coordinator.websocket_task is None:
                break
            await asyncio.sleep(0)

    # The task ended on its own (it clears its reference when done) without an
    # unexpected failure.
    assert coordinator.websocket_task is None
    assert "stopped unexpectedly" not in caplog.text
    assert carrier_api.api_websocket.listener_calls == 1


@pytest.mark.asyncio
async def test_websocket_task_waits_for_coordinator_recovery_after_auth_error(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Any],
) -> None:
    """Reconnect only after the coordinator refreshes successfully again."""
    monkeypatch.setattr("custom_components.ha_carrier.compute_backoff_delay", lambda *_: 0)
    monkeypatch.setattr("custom_components.ha_carrier.WEBSOCKET_AUTH_RECOVERY_POLL_SECONDS", 0)
    carrier_api.api_websocket.listener_errors.append(CarrierApiAuthError("rejected"))

    async def _refresh_fails(self: CarrierDataUpdateCoordinator) -> None:
        """Simulate a coordinator refresh that failed below the reauth threshold."""
        self.last_update_success = False
        self.last_exception = None

    monkeypatch.setattr(CarrierDataUpdateCoordinator, "async_request_refresh", _refresh_fails)

    config_entry = await setup_integration()
    coordinator = config_entry.runtime_data
    websocket_task = coordinator.websocket_task
    assert websocket_task is not None

    for _ in range(10):
        await hass.async_block_till_done()
        await asyncio.sleep(0)

    assert carrier_api.api_websocket.listener_calls == 1
    assert not websocket_task.done()

    coordinator.last_update_success = True
    for _ in range(10):
        await hass.async_block_till_done()
        if carrier_api.api_websocket.listener_calls >= 2:
            break
        await asyncio.sleep(0)

    assert carrier_api.api_websocket.listener_calls == 2
    assert not websocket_task.done()


@pytest.mark.asyncio
async def test_websocket_task_wakes_on_coordinator_recovery_without_polling(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Any],
) -> None:
    """Reconnect as soon as the coordinator publishes a successful refresh."""
    monkeypatch.setattr("custom_components.ha_carrier.compute_backoff_delay", lambda *_: 0)
    # A poll this long would never fire during the test, so only the coordinator
    # listener can wake the wait.
    monkeypatch.setattr("custom_components.ha_carrier.WEBSOCKET_AUTH_RECOVERY_POLL_SECONDS", 3600)
    carrier_api.api_websocket.listener_errors.append(CarrierApiAuthError("rejected"))

    async def _refresh_fails(self: CarrierDataUpdateCoordinator) -> None:
        """Simulate a coordinator refresh that failed below the reauth threshold."""
        self.last_update_success = False
        self.last_exception = None

    monkeypatch.setattr(CarrierDataUpdateCoordinator, "async_request_refresh", _refresh_fails)

    config_entry = await setup_integration()
    coordinator = config_entry.runtime_data
    for _ in range(10):
        await hass.async_block_till_done()
        await asyncio.sleep(0)
    assert carrier_api.api_websocket.listener_calls == 1

    coordinator.last_update_success = True
    coordinator.async_update_listeners()
    for _ in range(10):
        await hass.async_block_till_done()
        if carrier_api.api_websocket.listener_calls >= 2:
            break
        await asyncio.sleep(0)

    assert carrier_api.api_websocket.listener_calls == 2


@pytest.mark.asyncio
async def test_websocket_task_failure_is_logged_and_forgotten(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log an unexpected websocket task failure once and clear the task reference."""
    config_entry = await setup_integration()
    coordinator = config_entry.runtime_data

    async def fail_websocket_task() -> None:
        """Raise an error the websocket loop does not handle."""
        raise RuntimeError("websocket missing")

    failed_task: asyncio.Task[None] = hass.async_create_task(
        fail_websocket_task(), name="failed_carrier_websocket"
    )
    await hass.async_block_till_done()
    coordinator.websocket_task = failed_task

    with caplog.at_level(logging.ERROR, logger="custom_components.ha_carrier"):
        _async_websocket_task_done(coordinator, failed_task)

    assert coordinator.websocket_task is None
    assert "Carrier websocket task stopped unexpectedly: RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_websocket_task_done_ignores_cancellation_and_other_tasks(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cancelled task logs nothing and never clears a newer task reference."""
    config_entry = await setup_integration()
    coordinator = config_entry.runtime_data
    current_task = coordinator.websocket_task

    async def wait_forever() -> None:
        """Wait until cancelled."""
        await asyncio.Event().wait()

    old_task: asyncio.Task[None] = hass.async_create_task(wait_forever(), name="old_websocket")
    await asyncio.sleep(0)
    old_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old_task

    with caplog.at_level(logging.DEBUG, logger="custom_components.ha_carrier"):
        _async_websocket_task_done(coordinator, old_task)

    assert coordinator.websocket_task is current_task
    assert "stopped unexpectedly" not in caplog.text


@pytest.mark.asyncio
async def test_setup_entry_maps_carrier_connection_error_to_not_ready(
    hass: HomeAssistant,
    patch_carrier_api: FakeCarrierApiConnection,
) -> None:
    """Convert Carrier API connection setup failures to Home Assistant retry."""
    patch_carrier_api.load_data_error = CarrierApiConnectionError("offline")
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"username": USERNAME, "password": PASSWORD},
    )
    config_entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refresh_error", "expected_error"),
    [
        (ConfigEntryAuthFailed("reauth"), ConfigEntryAuthFailed),
        (CarrierUnauthorizedError("unauthorized"), ConfigEntryAuthFailed),
        (CarrierApiConnectionError("offline"), ConfigEntryNotReady),
        (_config_entry_not_ready_from(CarrierApiAuthError("unauthorized")), ConfigEntryAuthFailed),
        (ConfigEntryNotReady("offline"), ConfigEntryNotReady),
    ],
)
async def test_setup_entry_maps_first_refresh_errors(
    hass: HomeAssistant,
    patch_carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    refresh_error: Exception,
    expected_error: type[Exception],
) -> None:
    """Map first-refresh exceptions to the Home Assistant setup lifecycle."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"username": USERNAME, "password": PASSWORD},
    )
    config_entry.add_to_hass(hass)

    async def async_first_refresh(self: CarrierDataUpdateCoordinator) -> None:
        """Raise the configured first-refresh failure."""
        raise refresh_error

    monkeypatch.setattr(
        CarrierDataUpdateCoordinator,
        "async_config_entry_first_refresh",
        async_first_refresh,
    )

    with pytest.raises(expected_error):
        await async_setup_entry(hass, config_entry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refresh_error",
    [
        pytest.param(
            _config_entry_not_ready_from(
                CarrierApiRateLimitError("Carrier token refresh was rate limited")
            ),
            id="wrapped-by-first-refresh",
        ),
        pytest.param(
            CarrierApiRateLimitError("Carrier token refresh was rate limited"),
            id="raised-directly",
        ),
    ],
)
async def test_setup_entry_maps_rate_limit_to_not_ready(
    hass: HomeAssistant,
    patch_carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    refresh_error: Exception,
) -> None:
    """Retry setup later, without reauthentication, when Carrier rate limits it.

    The rate limit is chained under an auth error to prove it wins over the
    unauthorized mapping that would otherwise start reauthentication.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"username": USERNAME, "password": PASSWORD},
    )
    config_entry.add_to_hass(hass)
    rate_limit_error = (
        refresh_error.__cause__ if isinstance(refresh_error, ConfigEntryNotReady) else refresh_error
    )
    if rate_limit_error is not None:
        rate_limit_error.__cause__ = CarrierApiAuthError("Login Failed.")

    async def async_first_refresh(self: CarrierDataUpdateCoordinator) -> None:
        """Raise the configured first-refresh failure."""
        raise refresh_error

    monkeypatch.setattr(
        CarrierDataUpdateCoordinator,
        "async_config_entry_first_refresh",
        async_first_refresh,
    )

    with pytest.raises(ConfigEntryNotReady, match=SETUP_RATE_LIMIT_MESSAGE) as raised:
        await async_setup_entry(hass, config_entry)

    assert raised.value.__cause__ is refresh_error


@pytest.mark.asyncio
async def test_setup_entry_rate_limit_leaves_entry_in_setup_retry(
    hass: HomeAssistant,
    patch_carrier_api: FakeCarrierApiConnection,
) -> None:
    """Leave a rate-limited entry retrying setup with no reauthentication flow."""
    patch_carrier_api.load_data_error = CarrierApiRateLimitError(
        "Carrier token refresh was rate limited"
    )
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"username": USERNAME, "password": PASSWORD},
    )
    config_entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.reason == SETUP_RATE_LIMIT_MESSAGE
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def _wait_for_listener_calls(
    hass: HomeAssistant, carrier_api: FakeCarrierApiConnection, calls: int
) -> None:
    """Let the websocket loop run until the listener has been entered ``calls`` times.

    Args:
        hass: Home Assistant instance.
        carrier_api: Fake Carrier API whose websocket is being watched.
        calls: Listener call count to wait for.
    """
    for _ in range(20):
        await hass.async_block_till_done()
        if carrier_api.api_websocket.listener_calls >= calls:
            return
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_websocket_task_reconnects_after_the_listener_ends(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Any],
) -> None:
    """Refresh and listen again when Carrier closes the websocket normally."""
    monkeypatch.setattr("custom_components.ha_carrier.compute_backoff_delay", lambda *_: 0)
    carrier_api.api_websocket.listener_returns = 1

    config_entry = await setup_integration()
    await _wait_for_listener_calls(hass, carrier_api, 2)

    assert carrier_api.api_websocket.listener_calls == 2
    assert not config_entry.runtime_data.websocket_task.done()


@pytest.mark.asyncio
async def test_websocket_data_errors_log_once_per_failure_streak(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log the first websocket data failure as an error and repeats only at debug."""
    monkeypatch.setattr("custom_components.ha_carrier.compute_backoff_delay", lambda *_: 0)
    carrier_api.api_websocket.listener_errors.extend([KeyError("id"), KeyError("id")])
    caplog.set_level(logging.DEBUG, logger="custom_components.ha_carrier")

    await setup_integration()
    await _wait_for_listener_calls(hass, carrier_api, 3)

    failures = [
        record for record in caplog.records if "websocket data update failed" in record.message
    ]
    assert [record.levelno for record in failures] == [logging.ERROR, logging.DEBUG]


@pytest.mark.asyncio
async def test_refresh_outage_logs_once_and_recovery_logs_once(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
    setup_integration: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log Carrier becoming unavailable once, not on every failed refresh."""
    monkeypatch.setattr(
        "custom_components.ha_carrier.resiliency.compute_backoff_delay", lambda *_: 0
    )
    config_entry = await setup_integration()
    coordinator = config_entry.runtime_data
    carrier_api.load_data_error = CarrierApiConnectionError("offline")
    caplog.clear()

    for _ in range(3):
        coordinator._data_flush = True
        await coordinator.async_refresh()
    carrier_api.load_data_error = None
    coordinator._data_flush = True
    await coordinator.async_refresh()

    errors = [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR and record.name.startswith("custom_components")
    ]
    assert len([record for record in errors if "Error fetching" in record.message]) == 1
    assert not [record for record in errors if record.exc_info]
    assert len([r for r in caplog.records if "data recovered" in r.message]) == 1


@pytest.mark.asyncio
async def test_setup_entry_propagates_cancellation(
    hass: HomeAssistant,
    patch_carrier_api: FakeCarrierApiConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never turn a cancelled setup into a retry."""

    async def cancelled_refresh(self: CarrierDataUpdateCoordinator) -> None:
        """Cancel the first refresh."""
        raise asyncio.CancelledError

    monkeypatch.setattr(
        CarrierDataUpdateCoordinator, "async_config_entry_first_refresh", cancelled_refresh
    )
    config_entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
    )
    config_entry.add_to_hass(hass)

    with pytest.raises(asyncio.CancelledError):
        await async_setup_entry(hass, config_entry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "migrate_1_result", "expected", "expected_version"),
    [
        (CONFIG_FLOW_VERSION, True, True, CONFIG_FLOW_VERSION),
        (99, True, False, 99),
        (1, False, False, 1),
    ],
)
async def test_migrate_entry_handles_current_unknown_and_failed_versions(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    migrate_1_result: bool,
    expected: bool,
    expected_version: int,
) -> None:
    """Accept current entries, refuse unknown versions, and stop on a failed step."""

    async def fake_migrate_1_to_2(**_kwargs: Any) -> bool:
        """Return the parametrized v1 migration result."""
        return migrate_1_result

    monkeypatch.setattr("custom_components.ha_carrier.migrate_1_to_2", fake_migrate_1_to_2)
    config_entry = MockConfigEntry(
        domain=DOMAIN, version=version, data={CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
    )
    config_entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, config_entry) is expected
    assert config_entry.version == expected_version


@pytest.mark.asyncio
async def test_unload_without_a_websocket_task(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Unload cleanly even if the websocket task was already cleared."""
    config_entry = await setup_integration()
    task = config_entry.runtime_data.websocket_task
    task.cancel()
    config_entry.runtime_data.websocket_task = None

    assert await hass.config_entries.async_unload(config_entry.entry_id)


async def _full_refresh(config_entry: Any) -> None:
    """Run a full coordinator refresh, as the periodic reconcile would.

    Args:
        config_entry: Loaded Carrier config entry.
    """
    coordinator = config_entry.runtime_data
    coordinator._data_flush = True
    await coordinator.async_refresh()


@pytest.mark.asyncio
async def test_systems_removed_from_the_account_lose_their_device(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Remove a system's device and entities once Carrier stops returning it."""
    carrier_api.systems.append(build_carrier_system(serial="DEF456", name="Cabin"))
    config_entry = await setup_integration()
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    assert device_registry.async_get_device_by_identifier((DOMAIN, "ABC123"), config_entry.entry_id)

    carrier_api.systems.pop(0)
    await _full_refresh(config_entry)
    await hass.async_block_till_done()

    assert (
        device_registry.async_get_device_by_identifier((DOMAIN, "ABC123"), config_entry.entry_id)
        is None
    )
    assert (
        entity_registry.async_get_entity_id("sensor", DOMAIN, "abc123_outdoor_temperature") is None
    )
    assert device_registry.async_get_device_by_identifier((DOMAIN, "DEF456"), config_entry.entry_id)
    assert entity_registry.async_get_entity_id("sensor", DOMAIN, "def456_outdoor_temperature")


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["entry_level_load_failed", "account_empty"])
async def test_stale_device_cleanup_skips_untrustworthy_refreshes(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
    cause: str,
) -> None:
    """Keep devices when the entry-level load failed or the account looks empty."""
    config_entry = await setup_integration()
    device_registry = dr.async_get(hass)

    if cause == "entry_level_load_failed":
        carrier_api.systems.clear()
        carrier_api.systems.append(build_carrier_system(serial="DEF456"))

        async def failing_load() -> list[Any]:
            """Fail the entry-level load."""
            raise CarrierApiConnectionError("offline")

        carrier_api.load_entry_level_data = failing_load
    else:
        carrier_api.systems.clear()
    await _full_refresh(config_entry)
    await hass.async_block_till_done()

    assert device_registry.async_get_device_by_identifier((DOMAIN, "ABC123"), config_entry.entry_id)


@pytest.mark.asyncio
async def test_user_can_delete_only_devices_carrier_no_longer_reports(
    hass: HomeAssistant,
    setup_integration: Callable[..., Any],
) -> None:
    """Allow deleting a device only once its system has left the account."""
    config_entry = await setup_integration()
    device_registry = dr.async_get(hass)
    current = device_registry.async_get_device_by_identifier(
        (DOMAIN, "ABC123"), config_entry.entry_id
    )
    gone = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, "GONE999")}
    )

    assert await async_remove_config_entry_device(hass, config_entry, current) is False
    assert await async_remove_config_entry_device(hass, config_entry, gone) is True


@pytest.mark.asyncio
async def test_setup_uses_home_assistants_shared_session(
    hass: HomeAssistant,
    carrier_api: FakeCarrierApiConnection,
    setup_integration: Callable[..., Any],
) -> None:
    """Inject HA's shared aiohttp session instead of opening (and leaking) a private one."""
    config_entry = await setup_integration()

    assert carrier_api.client_session is async_get_clientsession(hass)

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert carrier_api.cleanup_calls == 0
