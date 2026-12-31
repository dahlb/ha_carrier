"""Coordinate polling, websocket updates, and writes for Carrier systems."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import functools
from json import JSONDecodeError, loads
import logging
import math
from typing import Any, NoReturn

from carrier_api import (
    ActivityTypes,
    ApiConnectionGraphql,
    CarrierApiError,
    ConfigZone,
    Energy,
    EntryLevelSystem,
    Status,
    StatusZone,
    System,
)
from carrier_api.api_websocket_data_updater import WebsocketDataUpdater, unwrap_envelope
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import (
    REQUEST_REFRESH_DEFAULT_COOLDOWN,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import (
    DEFAULT_FULL_REFRESH_INTERVAL_MINUTES,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DOMAIN,
    FAILED_REFRESH_RETRY_INTERVAL_MINUTES,
    MAX_REFRESH_ATTEMPTS,
    MAX_WRITE_ATTEMPTS,
    POST_WRITE_INTERCEPT_WINDOW_MINUTES,
    RATE_LIMIT_RETRY_INTERVAL_MINUTES,
    REFRESH_RETRY_BASE_DELAY_SECONDS,
    REFRESH_RETRY_MAX_DELAY_SECONDS,
    RETRY_JITTER_FRACTION,
    TO_REDACT_MAPPED,
    TRANSIENT_FAILURE_THRESHOLD,
    UNAUTHORIZED_RETRY_INTERVALS_MINUTES,
    UNAUTHORIZED_RETRY_THRESHOLD,
    WEBSOCKET_READING_MAX_AGE_MINUTES,
    WRITE_RETRY_BASE_DELAY_SECONDS,
    WRITE_RETRY_MAX_DELAY_SECONDS,
)
from .exceptions import CarrierUnauthorizedError
from .resiliency import ResiliencyState, RetryPolicy, async_call_with_retry
from .util import (
    RECOVERABLE_REFRESH_EXCEPTIONS,
    RECOVERABLE_WRITE_COMMUNICATION_EXCEPTIONS,
    async_redact_data,
    is_rate_limit_error,
    is_retryable_error,
    is_unauthorized_error,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

DEFAULT_FULL_REFRESH_INTERVAL = timedelta(minutes=DEFAULT_FULL_REFRESH_INTERVAL_MINUTES)
DEFAULT_POLL_INTERVAL = timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES)
POST_WRITE_INTERCEPT_WINDOW = timedelta(minutes=POST_WRITE_INTERCEPT_WINDOW_MINUTES)
WEBSOCKET_READING_MAX_AGE = timedelta(minutes=WEBSOCKET_READING_MAX_AGE_MINUTES)

# Raw status objects that hold the indoor and outdoor unit readings.
UNIT_KEYS: tuple[str, ...] = ("idu", "odu")
# Receive time of a unit reading that no websocket message has carried.
NEVER_RECEIVED = datetime.min.replace(tzinfo=UTC)

REFRESH_RETRY_POLICY = RetryPolicy(
    name="carrier-refresh",
    max_attempts=MAX_REFRESH_ATTEMPTS,
    base_delay=REFRESH_RETRY_BASE_DELAY_SECONDS,
    max_delay=REFRESH_RETRY_MAX_DELAY_SECONDS,
    jitter_fraction=RETRY_JITTER_FRACTION,
    retry_on_unauthorized=False,
)

WRITE_RETRY_POLICY = RetryPolicy(
    name="carrier-write",
    max_attempts=MAX_WRITE_ATTEMPTS,
    base_delay=WRITE_RETRY_BASE_DELAY_SECONDS,
    max_delay=WRITE_RETRY_MAX_DELAY_SECONDS,
    jitter_fraction=RETRY_JITTER_FRACTION,
    retry_on_unauthorized=True,
)

ENERGY_REFRESH_EXCEPTIONS: tuple[type[BaseException], ...] = (
    *RECOVERABLE_REFRESH_EXCEPTIONS,
    CarrierUnauthorizedError,
)


def poll_interval_for(full_refresh_interval: timedelta) -> timedelta:
    """Return the poll interval that fits a full refresh interval evenly.

    The poll interval is the longest interval, no longer than the default poll,
    that divides the full refresh interval into whole polls. A full refresh
    then lands on a poll instead of waiting for the next one, while the polls
    in between stay lightweight energy-only refreshes.

    Args:
        full_refresh_interval: How often a full refresh should run.

    Returns:
        timedelta: How often the coordinator should poll.
    """
    polls_per_full_refresh = math.ceil(full_refresh_interval / DEFAULT_POLL_INTERVAL)
    return full_refresh_interval / polls_per_full_refresh


@dataclass(frozen=True, slots=True)
class ModeGuard:
    """Post-write guard for a system's mode.

    Attributes:
        expires_at: When the guard stops re-asserting the mode.
        mode: Carrier system mode the write left the system in.
    """

    expires_at: datetime
    mode: str | None


@dataclass(frozen=True, slots=True)
class ZoneGuard:
    """Post-write guard for one zone's activity and set points.

    Attributes:
        expires_at: When the guard stops re-asserting the zone.
        zone_api_id: Zone the guard protects.
        activity_type: Activity the write left the zone in.
        heat_set_point: Heat set point the write left the zone at.
        cool_set_point: Cool set point the write left the zone at.
    """

    expires_at: datetime
    zone_api_id: str
    activity_type: ActivityTypes | None
    heat_set_point: float
    cool_set_point: float


def parse_device_message(message: str) -> tuple[str, dict[str, Any]] | None:
    """Parse a websocket message that is addressed to a Carrier device.

    Carrier answers each keepalive with an empty ``{}`` that carries no device
    id and no data. Only messages that name a device can update a system.

    Args:
        message: Raw websocket payload string.

    Returns:
        tuple[str, dict[str, Any]] | None: The message's ``deviceId`` or
            ``serial`` and its body, unwrapped from any envelope, or None when
            the message names no device.
    """
    try:
        message_json = loads(message)
    except JSONDecodeError:
        return None
    if not isinstance(message_json, dict):
        return None
    body = unwrap_envelope(message_json)
    serial = body.get("deviceId")
    if serial is None:
        serial = body.get("serial")
    return None if serial is None else (serial, body)


def unit_reading_keys(body: dict[str, Any]) -> set[tuple[str, str]]:
    """Return which unit readings a websocket message body carries.

    ``diagnostic-device-info`` messages hold their ``idu`` and ``odu`` readings
    under ``value``; ``InfinityStatus`` messages hold them at the top level.

    Args:
        body: Message body from ``parse_device_message``.

    Returns:
        set[tuple[str, str]]: A ``(unit key, field name)`` pair for each reading.
    """
    value = body.get("value")
    sections = value if isinstance(value, dict) else body
    return {
        (unit_key, field)
        for unit_key in UNIT_KEYS
        if isinstance(sections.get(unit_key), dict)
        for field in sections[unit_key]
    }


type SystemSnapshots = list[dict[str, Any]]
"""Serialized copies of every tracked system (``System.as_dict()``), in order."""


class CarrierDataUpdateCoordinator(DataUpdateCoordinator[SystemSnapshots]):
    """Maintain Carrier data and shared API resiliency state for one account.

    Entities read live state from ``systems`` and ``entry_level_systems``,
    which refreshes and websocket messages update in place. ``data`` holds
    serialized snapshots of ``systems`` that nothing reads field by field.
    It serves two purposes: with ``always_update=False``, Home Assistant
    compares each refresh's snapshots with the previous ones and notifies
    listeners only when they differ; and ``data is None`` means no refresh
    has succeeded yet, so there is no last known state to fall back on.
    Websocket messages notify listeners directly and leave ``data`` alone.
    """

    full_refresh_interval: timedelta = DEFAULT_FULL_REFRESH_INTERVAL
    poll_interval: timedelta = poll_interval_for(DEFAULT_FULL_REFRESH_INTERVAL)

    def __init__(
        self,
        hass: HomeAssistant,
        api_connection: ApiConnectionGraphql,
        full_refresh_interval: timedelta = DEFAULT_FULL_REFRESH_INTERVAL,
    ) -> None:
        """Initialize coordinator state and refresh scheduling.

        Args:
            hass: Home Assistant instance used for task scheduling and callbacks.
            api_connection: Authenticated Carrier API connection wrapper.
            full_refresh_interval: How often to run a full refresh even while
                the websocket stays connected.
        """
        self.hass: HomeAssistant = hass
        self.full_refresh_interval = full_refresh_interval
        self.poll_interval = poll_interval_for(full_refresh_interval)
        self.api_connection: ApiConnectionGraphql = api_connection
        self.resiliency = ResiliencyState(
            unauthorized_threshold=UNAUTHORIZED_RETRY_THRESHOLD,
            transient_threshold=TRANSIENT_FAILURE_THRESHOLD,
        )
        self.systems: list[System] = []
        self.entry_level_systems: list[EntryLevelSystem] = []
        # Whether the latest entry-level load succeeded. Stale-device cleanup
        # only trusts entry_level_systems as the full list when this is True.
        self.entry_level_systems_loaded = False
        self.websocket_data_updater: WebsocketDataUpdater | None = None
        self.websocket_task: asyncio.Task[None] | None = None
        self._websocket_initialized = False
        self._data_flush = True
        self.timestamp_all_data: datetime | None = None
        self.timestamp_websocket: datetime | None = None
        self.timestamp_energy: datetime | None = None
        # Keyed by (system serial, zone id); a None zone id holds the system's
        # ModeGuard and a zone id holds that zone's ZoneGuard.
        self._intercept_guards: dict[tuple[str, str | None], ModeGuard | ZoneGuard] = {}
        # When a websocket message last carried each unit reading, keyed by
        # (system serial, unit key, field name). See _keep_websocket_readings.
        self._unit_readings_received: dict[tuple[str, str, str], datetime] = {}

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}-{self.api_connection.username}",
            update_interval=self.poll_interval,
            always_update=False,
            request_refresh_debouncer=Debouncer(
                hass,
                _LOGGER,
                cooldown=REQUEST_REFRESH_DEFAULT_COOLDOWN,
                immediate=False,
                function=self.async_refresh,
            ),
        )

    def _full_reconcile_due(self) -> bool:
        """Return True when websocket-maintained data is overdue for a full fetch.

        In steady state the poll cycle only refreshes energy and relies on
        websocket deltas for status. A delta that is dropped or rebroadcast stale
        leaves a status field frozen with no self-correction while the socket
        stays connected. A periodic full refresh reconciles that state against an
        authoritative pull.

        A refresh counts as due once it is closer to the next full refresh than
        to the last one, i.e. half a poll interval early. Scheduled polls land
        on the same full refreshes as an exact comparison would, but a poll that
        HA fires slightly early (it truncates the loop clock when scheduling),
        a wall-clock step, or an off-cycle refresh that HA then re-anchors the
        schedule to can no longer push the full refresh back by a whole poll.

        Returns:
            bool: True when the last full refresh is at least
                ``full_refresh_interval`` less half a ``poll_interval`` old, or
                has never completed.
        """
        if self.timestamp_all_data is None:
            return True
        elapsed = datetime.now(UTC) - self.timestamp_all_data
        return elapsed >= self.full_refresh_interval - self.poll_interval / 2

    def begin_post_write_intercept(
        self, system_serial: str, zone_api_id: str | None = None
    ) -> None:
        """Open (or refresh) a post-write guard for the system (and zone) just written.

        Carrier's cloud can replay the pre-write snapshot over the websocket
        (a fast bounce within seconds, or a slow revert ~2 min later), so for a
        window after each successful write the coordinator re-asserts any control
        field (mode / set point) the cloud reverts *on the written target* back to
        the intended value, while still publishing every other field, zone, and
        system. See ``updated_callback``.

        Guards are tracked independently, keyed by ``(system_serial, zone_api_id)``
        with a system-level mode guard keyed by ``(system_serial, None)``. Each
        guard carries its own expiry, so concurrent writes to different systems or
        zones — a second thermostat, or this integration's own ``climate.turn_off``
        auto-shutoff writing a different system — each keep their own protection for
        their own five minutes, and a later write to one target never extends
        another target's guard. A repeat write to the same target upserts it.

        The system mode guard is re-stamped to the current mode on every write to
        the system, so it never holds a stale mode; each zone guard freezes that
        zone's intended set point and expires on its own clock.

        Called by the writing entity from ``_write_local_state`` *after* it has
        applied its optimistic local mutation, so the snapshot captures the intended
        post-write control state rather than the pre-write state.

        Args:
            system_serial: Serial of the system the entity wrote.
            zone_api_id: Zone written, or None for a system-level write (mode).
        """
        system = self.system(system_serial)
        if system is None:
            return
        expires_at = datetime.now(UTC) + POST_WRITE_INTERCEPT_WINDOW
        self._intercept_guards[(system_serial, None)] = ModeGuard(
            expires_at=expires_at, mode=system.config.mode
        )
        if zone_api_id is not None:
            zone_guard = self._capture_zone_guard(system, zone_api_id, expires_at)
            if zone_guard is not None:
                self._intercept_guards[(system_serial, zone_api_id)] = zone_guard

    def _capture_zone_guard(
        self, system: System, zone_api_id: str, expires_at: datetime
    ) -> ZoneGuard | None:
        """Return a guard holding one zone's intended activity type and set points.

        Resolves the set point the same way the climate entity reads it back
        (``config_zone.current_status_activity(status_zone) or status_zone``) so a
        later re-assert compares like with like. Volatile status (temperature,
        humidity, conditioning, blower) is deliberately excluded so a normal reading
        update is never mistaken for a reverted write.

        Args:
            system: System the zone belongs to.
            zone_api_id: Zone to capture.
            expires_at: When the guard expires.

        Returns:
            ZoneGuard | None: The guard, or None when the zone is unknown.
        """
        zones = self._zone_pair(system, zone_api_id)
        if zones is None:
            return None
        status_zone, config_zone = zones
        source = config_zone.current_status_activity(status_zone) or status_zone
        return ZoneGuard(
            expires_at=expires_at,
            zone_api_id=zone_api_id,
            activity_type=status_zone.current_status_activity_type,
            heat_set_point=source.heat_set_point,
            cool_set_point=source.cool_set_point,
        )

    def _prune_intercept_guards(self) -> None:
        """Drop post-write guards whose own protection period has elapsed."""
        now = datetime.now(UTC)
        expired = [key for key, guard in self._intercept_guards.items() if now >= guard.expires_at]
        for key in expired:
            del self._intercept_guards[key]

    def _in_post_write_intercept(self) -> bool:
        """Return True while any written target still has a live post-write guard."""
        self._prune_intercept_guards()
        return bool(self._intercept_guards)

    def _zone_pair(self, system: System, zone_api_id: str) -> tuple[StatusZone, ConfigZone] | None:
        """Return the status and config zones for a zone id.

        Args:
            system: System the zone belongs to.
            zone_api_id: Zone to look up.

        Returns:
            tuple[StatusZone, ConfigZone] | None: Both zones, or None when either
                is missing.
        """
        status_zone = next(
            (zone for zone in system.status.zones if zone.api_id == zone_api_id), None
        )
        config_zone = next(
            (zone for zone in system.config.zones if zone.api_id == zone_api_id), None
        )
        if status_zone is None or config_zone is None:
            return None
        return status_zone, config_zone

    def _reassert_control(self) -> None:
        """Restore reverted control fields on every written target with a live guard.

        Runs after ``message_handler`` has applied a websocket message. Only each
        guarded target — a written system's mode, or a written zone's set point — is
        considered; every other system, zone, and non-control field is left exactly
        as delivered, so a revert on a guarded target never drops — or reverts —
        another target's update. Does not read the API. When Carrier finally accepts
        a write its value matches the snapshot and nothing is rewritten; when a
        guard expires that target is trusted again.
        """
        self._prune_intercept_guards()
        for (system_serial, _zone_api_id), guard in self._intercept_guards.items():
            system = self.system(system_serial)
            if system is None:
                continue
            if isinstance(guard, ModeGuard):
                if system.config.mode != guard.mode:
                    system.config.mode = guard.mode
            else:
                self._reassert_zone(system, guard)

    def _reassert_zone(self, system: System, guard: ZoneGuard) -> None:
        """Restore one written zone's reverted activity type and set points.

        Args:
            system: System the zone belongs to.
            guard: The zone and its intended post-write activity type and set points.
        """
        zones = self._zone_pair(system, guard.zone_api_id)
        if zones is None:
            return
        status_zone, config_zone = zones
        source = config_zone.current_status_activity(status_zone) or status_zone
        if (
            source.heat_set_point == guard.heat_set_point
            and source.cool_set_point == guard.cool_set_point
            and status_zone.current_status_activity_type == guard.activity_type
        ):
            return
        # An activity type carrier_api couldn't read (None) has nothing to
        # re-assert; the set points are still restored.
        if guard.activity_type is not None:
            status_zone.current_status_activity_type = guard.activity_type
        status_zone.heat_set_point = guard.heat_set_point
        status_zone.cool_set_point = guard.cool_set_point
        reasserted = (
            config_zone.find_activity(guard.activity_type)
            if guard.activity_type is not None
            else None
        )
        if reasserted is not None:
            reasserted.heat_set_point = guard.heat_set_point
            reasserted.cool_set_point = guard.cool_set_point

    async def _async_update_data(self) -> SystemSnapshots:
        """Fetch Carrier data and translate escalated failures for Home Assistant.

        Performs either a full system refresh or a lighter energy-only refresh,
        depending on whether the coordinator has been marked dirty. The shared
        `ResiliencyState` tracks 401 and transient failures across API calls.
        Unauthorized failures only become `ConfigEntryAuthFailed` after a fresh
        refresh attempt fails and crosses the shared threshold, so a later
        successful refresh can still clear an old outage window. Unauthorized
        and retryable failures that have not yet crossed their shared thresholds
        return the last known data (once an initial refresh has succeeded), so
        entities stay available through short Carrier blips while the coordinator
        retries on a one-minute cadence, a five-minute cadence when Carrier
        rate limits the account, or a growing cadence after unauthorized
        failures (see ``_unauthorized_retry_interval``). Escalated or untracked failures raise
        `UpdateFailed`, which marks entities unavailable and lets Home Assistant
        retry later.

        Returns:
            SystemSnapshots: Serialized snapshots of the tracked systems.

        Raises:
            ConfigEntryAuthFailed: Raised when 401 responses cross the
                unauthorized threshold; HA prompts reauth.
            UpdateFailed: Raised when transient failures escalate or refresh
                cannot complete successfully for other reasons.
        """
        if not self._data_flush and self._full_reconcile_due():
            if self._in_post_write_intercept():
                # A full read ends every post-write guard, which would leave a
                # later stale websocket replay of the pre-write values free to
                # land. Wait for the guards to expire; a forced flush (a failed
                # write, an auth retry) still reads immediately.
                _LOGGER.debug("deferring scheduled full refresh: post-write window is open")
            else:
                _LOGGER.debug(
                    "forcing full refresh: last full refresh was >= %s ago",
                    self.full_refresh_interval,
                )
                self._data_flush = True

        if self._data_flush:
            refresh_context = "full data refresh"
            refresh_operation = self._async_full_refresh
        else:
            refresh_context = "energy refresh"
            refresh_operation = self._async_energy_refresh

        try:
            await refresh_operation()
            return self._system_snapshots()
        except CarrierUnauthorizedError as error:
            self._data_flush = True
            self.update_interval = timedelta(minutes=FAILED_REFRESH_RETRY_INTERVAL_MINUTES)
            raise ConfigEntryAuthFailed(
                "Carrier API rejected credentials; reauthentication required."
            ) from error
        except RECOVERABLE_REFRESH_EXCEPTIONS as error:
            self._data_flush = True
            if is_rate_limit_error(error):
                # Retrying every minute keeps Carrier's rate limit in place.
                _LOGGER.debug(
                    "Carrier %s was rate limited; retrying in %s minutes",
                    refresh_context,
                    RATE_LIMIT_RETRY_INTERVAL_MINUTES,
                )
                self.update_interval = timedelta(minutes=RATE_LIMIT_RETRY_INTERVAL_MINUTES)
            elif is_unauthorized_error(error):
                self.update_interval = self._unauthorized_retry_interval()
            else:
                self.update_interval = timedelta(minutes=FAILED_REFRESH_RETRY_INTERVAL_MINUTES)
            if self.data is not None and self._failure_within_threshold(error):
                # Keep entities available on the last known data until the
                # shared resiliency thresholds escalate the failure to an outage.
                _LOGGER.debug(
                    "Carrier %s failed below the outage threshold; keeping last known data",
                    refresh_context,
                    exc_info=error,
                )
                return self._system_snapshots()
            # DataUpdateCoordinator logs the first UpdateFailed as an error and
            # logs again once a refresh succeeds, so only debug-log each failure
            # here to avoid repeating the error every retry while Carrier is down.
            if is_unauthorized_error(error):
                _LOGGER.debug(
                    "Carrier %s returned unauthorized without crossing the reauth threshold.",
                    refresh_context,
                )
                raise UpdateFailed(
                    f"Carrier temporarily rejected {refresh_context}; will retry."
                ) from error
            _LOGGER.debug("Carrier %s failed", refresh_context, exc_info=error)
            raise UpdateFailed(
                f"Unexpected error during Carrier {refresh_context}: {error}"
            ) from error

    def _unauthorized_retry_interval(self) -> timedelta:
        """Return how long to wait before retrying after an unauthorized refresh.

        A refused login is often Carrier's identity provider failing briefly,
        not a changed password, so each consecutive failure waits longer
        (``UNAUTHORIZED_RETRY_INTERVALS_MINUTES``). That spreads the attempts
        before reauthentication over about half an hour instead of minutes.

        Returns:
            timedelta: Poll interval for the next refresh attempt.
        """
        failures = max(self.resiliency.consecutive_unauthorized, 1)
        index = min(failures, len(UNAUTHORIZED_RETRY_INTERVALS_MINUTES)) - 1
        return timedelta(minutes=UNAUTHORIZED_RETRY_INTERVALS_MINUTES[index])

    def _failure_within_threshold(self, error: BaseException) -> bool:
        """Return True when a refresh failure has not yet escalated to an outage.

        Unauthorized responses and retryable transport/API failures are counted
        in the shared `ResiliencyState`. Until those counters reach their
        thresholds the failure is treated as a transient blip, so entities keep
        their last known state instead of becoming unavailable. Any other
        failure is not tracked by the resiliency counters and is never treated
        as within threshold.

        Args:
            error: Exception raised by the refresh operation.

        Returns:
            bool: True when the failure is a tracked, non-escalated blip.
        """
        if is_unauthorized_error(error):
            return self.resiliency.consecutive_unauthorized < self.resiliency.unauthorized_threshold
        if is_retryable_error(error):
            return self.resiliency.consecutive_transient < self.resiliency.transient_threshold
        return False

    async def _async_full_refresh(self) -> None:
        """Load all Carrier systems through the normal retry path.

        A successful full refresh represents a healthy API round trip, so the
        retry helper uses its default behavior and resets shared resiliency
        counters. System objects are then updated in place so websocket callbacks
        and entity references keep pointing at the live coordinator list.

        Raises:
            CarrierUnauthorizedError: When 401s escalate beyond the threshold.
            BaseException: Any transient error that escalates beyond the threshold.
        """
        _LOGGER.debug("fetching fresh all data")
        fresh_systems: list[System] = await async_call_with_retry(
            self.api_connection.load_data,
            policy=REFRESH_RETRY_POLICY,
            state=self.resiliency,
            operation_name="full data refresh",
            logger=_LOGGER,
        )
        if not self.systems:
            self.systems.clear()
            self.systems.extend(fresh_systems)
        else:
            existing_by_serial = {s.profile.serial: s for s in self.systems}
            fresh_serials = {s.profile.serial for s in fresh_systems}

            for fresh_system in fresh_systems:
                existing = existing_by_serial.get(fresh_system.profile.serial)
                if existing is None:
                    _LOGGER.info(
                        "new system discovered, adding serial %s",
                        fresh_system.profile.serial,
                    )
                    self.systems.append(fresh_system)
                else:
                    existing.profile = fresh_system.profile
                    existing.status = self._keep_websocket_readings(existing, fresh_system.status)
                    existing.config = fresh_system.config
                    existing.energy = fresh_system.energy

            stale = [s for s in self.systems if s.profile.serial not in fresh_serials]
            for stale_system in stale:
                _LOGGER.info(
                    "system no longer present in Carrier account, removing serial %s",
                    stale_system.profile.serial,
                )
                self.systems.remove(stale_system)
        await self._refresh_entry_level_systems()
        if not self._websocket_initialized:
            self.websocket_data_updater = WebsocketDataUpdater(systems=self.systems)
            api_websocket = self.api_connection.api_websocket
            if api_websocket is None:
                raise RuntimeError("Carrier API websocket client is not initialized")
            api_websocket.callback_add(self.updated_callback)
            self._websocket_initialized = True
        self._log_system_snapshots()
        self.timestamp_all_data = datetime.now(UTC)
        self.timestamp_energy = self.timestamp_all_data
        self._data_flush = False
        self.update_interval = self.poll_interval
        # A full read is authoritative; end every post-write guard so re-assert
        # cannot fight freshly-read truth.
        self._intercept_guards = {}

    def _keep_websocket_readings(self, existing: System, fresh: Status) -> Status:
        """Return a freshly loaded status with recent websocket-only readings kept.

        Carrier's systems query doesn't return every unit reading. The gas valve,
        inducer speed and several outdoor unit readings arrive only in websocket
        messages, so replacing the status outright would lose them until the next
        such message. A field the fresh payload has, even as null, always wins.

        Readings that no message carried within ``WEBSOCKET_READING_MAX_AGE`` are
        dropped, as are all of them while the thermostat is offline or after the
        websocket failed (see ``async_recover_from_websocket_failure``), so a
        silent websocket cannot leave a burner showing as firing indefinitely.

        Args:
            existing: Tracked system that holds the current status.
            fresh: Status loaded by the full refresh.

        Returns:
            Status: The fresh status, rebuilt when there are readings to keep.
        """
        if fresh.is_disconnected:
            return fresh
        oldest = datetime.now(UTC) - WEBSOCKET_READING_MAX_AGE
        serial = existing.profile.serial
        raw = dict(fresh.raw)
        for unit_key in UNIT_KEYS:
            current_unit = existing.status.raw.get(unit_key)
            fresh_unit = fresh.raw.get(unit_key)
            if not isinstance(current_unit, dict) or not isinstance(fresh_unit, dict):
                continue
            kept = {
                field: current_unit[field]
                for field in current_unit.keys() - fresh_unit.keys()
                if self._unit_readings_received.get((serial, unit_key, field), NEVER_RECEIVED)
                >= oldest
            }
            raw[unit_key] = {**fresh_unit, **kept}
        return fresh if raw == fresh.raw else Status(raw)

    async def _async_energy_refresh(self) -> None:
        """Refresh energy data while accounting for failures once per cycle.

        Energy refresh calls the API once per system, but all systems together
        are one logical coordinator refresh. A 401 from any system preserves the
        previous energy payloads, records one unauthorized failure for the whole
        cycle, and ends the cycle: every system shares one account token, so the
        remaining systems would only repeat the same failed token refresh or
        password login. Per-system helper successes use
        `reset_state_on_success=False` so a later successful system cannot erase
        failure evidence from an earlier system in the same cycle.

        The helper still owns per-system transient retry and backoff. A fully
        successful energy cycle clears unauthorized tracking and restores the
        normal polling interval.

        Raises:
            CarrierUnauthorizedError: When 401s escalate beyond the threshold.
        """
        _LOGGER.debug("fetching energy data")
        found_unauthorized = False
        for system in self.systems:
            try:
                energy_response = await async_call_with_retry(
                    functools.partial(self.api_connection.get_energy, system.profile.serial),
                    policy=REFRESH_RETRY_POLICY,
                    state=self.resiliency,
                    operation_name="energy refresh",
                    logger=_LOGGER,
                    manage_unauthorized_state=False,
                    reset_state_on_success=False,
                )
            except ENERGY_REFRESH_EXCEPTIONS as error:
                if not is_unauthorized_error(error):
                    raise
                found_unauthorized = True
                if self.resiliency.record_unauthorized(_LOGGER, "energy refresh cycle"):
                    raise CarrierUnauthorizedError(
                        "Carrier API repeatedly rejected energy refresh requests."
                    ) from error
                self.update_interval = self._unauthorized_retry_interval()
                break
            energy = Energy(raw=energy_response["infinityEnergy"])
            system.energy = energy
        if not found_unauthorized:
            self.resiliency.reset_unauthorized()
            self.resiliency.reset_transient()
            self.timestamp_energy = datetime.now(UTC)
            self.update_interval = self.poll_interval

    async def _async_handle_failed_write(
        self,
        operation_name: str,
        error: CarrierUnauthorizedError,
    ) -> NoReturn:
        """Recover from an exhausted unauthorized write and raise a HA error.

        Forces a refresh so entity state is reconciled with the Carrier backend
        before surfacing the failure to the user. If reconciliation succeeds,
        that successful refresh clears the shared counters. If credentials are
        still rejected, the reconciliation refresh or a later scheduled refresh
        will record a fresh unauthorized failure and trigger reauthentication.

        Args:
            operation_name: Friendly name for the write operation that failed.
            error: Unauthorized error raised after retry handling.

        Raises:
            HomeAssistantError: Raised with a retry-later message.
        """
        await self._async_reconcile_failed_write(operation_name, error)

        # The write crossed the auth threshold, but reconciliation may have
        # already cleared stale counters. Reauth is left to a fresh failed
        # refresh so one recovered write outage does not force credentials
        # invalid.
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="write_rejected_repeatedly"
        ) from error

    async def _async_reconcile_failed_write(
        self, operation_name: str, error: BaseException | None = None
    ) -> None:
        """Refresh coordinator state after a write may have partially applied.

        Carrier can accept a write server-side and still fail the client request
        because of a timeout or transport interruption. Reconciliation forces a
        normal coordinator refresh before the user-facing error is raised. That
        refresh owns its own retry accounting: success clears stale counters,
        while continued failures record fresh evidence.

        Args:
            operation_name: Friendly name for the write operation that failed.
            error: Exception raised by the failed write, if available.
        """
        if error is not None and (
            is_unauthorized_error(error)
            or isinstance(error, RECOVERABLE_WRITE_COMMUNICATION_EXCEPTIONS)
        ):
            self._data_flush = True

        try:
            # Refresh may repair local state after a server-side partial write.
            # It also provides the fresh success/failure signal used for counters.
            await self.async_refresh()
        except (
            CarrierUnauthorizedError,
            ConfigEntryAuthFailed,
            HomeAssistantError,
            UpdateFailed,
        ) as refresh_error:
            # pragma: no cover - defensive logging only
            _LOGGER.debug(
                "refresh after failed %s write failed: %s",
                operation_name,
                refresh_error,
            )

    async def async_perform_api_call(
        self,
        operation_name: str,
        request: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Execute a Carrier write call via the centralized retry helper.

        Args:
            operation_name: Friendly name for the write operation, used in logs
                and user-facing error messages.
            request: Awaitable callback that performs the Carrier API write.

        Returns:
            Any: The result returned by the Carrier API request callback.

        Raises:
            HomeAssistantError: Raised after retry and refresh recovery are
                exhausted for retryable failures or for non-retryable failures.
        """
        try:
            return await async_call_with_retry(
                request,
                policy=WRITE_RETRY_POLICY,
                state=self.resiliency,
                operation_name=operation_name,
                logger=_LOGGER,
            )
        except CarrierUnauthorizedError as error:
            await self._async_handle_failed_write(operation_name, error)
            raise AssertionError("unreachable after failed write handling") from error
        except RECOVERABLE_WRITE_COMMUNICATION_EXCEPTIONS as error:
            await self._async_reconcile_failed_write(operation_name, error)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="communication_error"
            ) from error
        except CarrierApiError as error:
            await self._async_reconcile_failed_write(operation_name, error)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="request_rejected"
            ) from error

    async def async_request_full_refresh(self, *, immediate: bool = False) -> None:
        """Mark the cached data dirty and refresh it with a full read.

        A plain coordinator refresh is the light energy-only refresh, so callers
        that need fresh system status (a resumed schedule, a program write, a
        websocket failure) use this instead of setting ``_data_flush`` themselves.

        Args:
            immediate: True to refresh now and wait for it; False to go through
                the request-refresh debouncer, which coalesces bursts of requests.
        """
        self._data_flush = True
        if immediate:
            await self.async_refresh()
        else:
            await self.async_request_refresh()

    async def async_recover_from_websocket_failure(self) -> None:
        """Request a full refresh that drops every websocket-only unit reading.

        The failed websocket may have missed the message saying a burner shut
        off, so those readings can't be trusted until a new message carries
        them. A normal close is not a failure: the websocket reconnects right
        away, so the readings are kept and their entities stay available.
        """
        self._unit_readings_received.clear()
        await self.async_request_full_refresh()

    def system(self, system_serial: str) -> System | None:
        """Return the tracked system matching a Carrier serial.

        Args:
            system_serial: Carrier system serial to locate.

        Returns:
            System | None: Matching system object, or None when not found.
        """
        for system in self.systems:
            if system.profile.serial == system_serial:
                return system
        return None

    async def _refresh_entry_level_systems(self) -> None:
        """Refresh entry-level (Smart Thermostat) systems as a best-effort step.

        Entry-level data is independent of the Infinity systems and websocket
        path, so a failure here is logged and swallowed rather than failing the
        whole refresh. ``entry_level_systems_loaded`` records whether the list
        is current, so stale-device cleanup never acts on a failed load.
        """
        try:
            self.entry_level_systems = await self.api_connection.load_entry_level_data()
        except RECOVERABLE_REFRESH_EXCEPTIONS as error:
            # Includes CarrierApiError, so any Carrier-side failure is non-fatal.
            self.entry_level_systems_loaded = False
            _LOGGER.debug("Carrier entry-level refresh failed (non-fatal): %s", error)
        else:
            self.entry_level_systems_loaded = True

    def entry_level_system(self, serial: str) -> EntryLevelSystem | None:
        """Return the tracked entry-level system matching a serial.

        Args:
            serial: Entry-level system serial to locate.

        Returns:
            EntryLevelSystem | None: Matching system, or None when not found.
        """
        for system in self.entry_level_systems:
            if system.serial == serial:
                return system
        return None

    def _system_snapshots(self) -> SystemSnapshots:
        """Serialize every tracked system for the coordinator's ``data``.

        Returns:
            SystemSnapshots: One mapping per system, in ``systems`` order.
        """
        return [self.mapped_system_data(system) for system in self.systems]

    def _log_system_snapshots(self) -> None:
        """Log redacted snapshots without interrupting updates on malformed data."""
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return

        for system in self.systems:
            try:
                snapshot = async_redact_data(self.mapped_system_data(system), TO_REDACT_MAPPED)
            except (AttributeError, KeyError, TypeError, ValueError) as error:
                _LOGGER.debug(
                    "Unable to serialize Carrier debug snapshot: %s", type(error).__name__
                )
            else:
                _LOGGER.debug("%s", snapshot)

    @staticmethod
    def mapped_system_data(system: System) -> dict[str, Any]:
        """Return a stable mapped representation used for logging payloads.

        Args:
            system: Carrier system object to map.

        Returns:
            dict[str, Any]: System mapping emitted by the Carrier model serializer.

        Raises:
            TypeError: Raised when the Carrier model returns a non-mapping
                payload unexpectedly.
        """
        mapped_data = system.as_dict()
        if not isinstance(mapped_data, Mapping):
            raise TypeError("carrier_api System serializer returned a non-mapping payload")
        return dict(mapped_data)

    async def updated_callback(self, message: str) -> None:
        """Handle websocket updates and notify Home Assistant listeners.

        ``timestamp_websocket`` only moves for messages addressed to a device,
        so the keepalive replies Carrier sends every minute do not make a
        silent feed look live.

        A unit reading counts as received only when its message was applied. When
        applying it failed, the stored value is known to be out of date, so its
        receive time is forgotten and the next full refresh drops it.

        Args:
            message: Raw websocket payload string.

        Returns:
            None: Listener state is refreshed in-place.
        """
        message_applied = self.websocket_data_updater is not None
        if self.websocket_data_updater is not None:
            try:
                await self.websocket_data_updater.message_handler(message)
            except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                message_applied = False
                # assuming partial message and flushing data
                _LOGGER.debug(
                    "Failed to decode websocket message: %s",
                    error,
                )
                await self.async_request_full_refresh()
        else:
            _LOGGER.debug("websocket update received before websocket_data_updater was initialized")

        device_message = parse_device_message(message)
        if device_message is not None:
            serial, body = device_message
            self.timestamp_websocket = datetime.now(UTC)
            for unit_key, field in unit_reading_keys(body):
                reading = (serial, unit_key, field)
                if message_applied:
                    self._unit_readings_received[reading] = self.timestamp_websocket
                else:
                    self._unit_readings_received.pop(reading, None)
        _LOGGER.debug("websocket updated system")
        self._log_system_snapshots()
        if self._in_post_write_intercept():
            # Re-assert any control field (mode / set point) the cloud reverted
            # back to the intended post-write value. The message is still
            # published normally below, so every other field and zone in the
            # same websocket message reaches Home Assistant.
            self._reassert_control()
        self.async_update_listeners()
