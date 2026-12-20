"""Expose Carrier thermostat zones as Home Assistant climate entities."""

from __future__ import annotations

from functools import partial
import logging
import math
from typing import Any

from carrier_api import (
    ActivityTypes,
    ConfigZoneActivity,
    FanModes,
    System,
    SystemModes,
    TemperatureUnits,
)
from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate.const import ATTR_TARGET_TEMP_HIGH, ATTR_TARGET_TEMP_LOW
from homeassistant.const import (
    ATTR_TEMPERATURE,
    PRECISION_HALVES,
    PRECISION_WHOLE,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, ServiceResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import ConfigEntryCarrier
from .climate_compat import NativeClimateCompat
from .const import (
    CONF_INFINITE_HOLDS,
    DEFAULT_INFINITE_HOLDS,
    DOMAIN,
    FAN_AUTO,
    HUMIDITY_STEP,
    MAX_HUMIDITY,
    MIN_HUMIDITY,
    PROGRAM_READBACK_DELAY_S,
    VACATION_READBACK_DELAY_S,
)
from .coordinator import CarrierDataUpdateCoordinator
from .entity import CarrierZoneEntity, async_add_entities_for_systems
from .entry_level_climate import build_entry_level_entities
from .util import indoor_burner_firing, set_raw_config_value

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Commands go to Carrier's cloud API, which rate limits; send one at a time.
PARALLEL_UPDATES = 1

# Unit operational statuses (``odu.opstat`` / ``idu.opstat``) meaning the unit
# is not running. Carrier keeps a zone's ``conditioning`` at heat or cool while
# the zone has demand the system cannot act on (e.g. a room above its inactive
# cooling set point while the system is in heat mode), so the zone alone cannot
# tell HA whether equipment is actually heating or cooling.
EQUIPMENT_IDLE_STATUSES: frozenset[str] = frozenset({"off", "idle"})

# Outdoor unit operational status (``odu.opstat``) while a heat pump defrosts
# its coil. The zones keep reporting heat demand and the blower keeps running
# (with electric heat tempering the air on systems that have it).
OUTDOOR_UNIT_DEFROST_STATUS: str = "defrost"

BASE_SUPPORT_FLAGS: ClimateEntityFeature = (
    ClimateEntityFeature.TURN_ON
    | ClimateEntityFeature.TURN_OFF
    | ClimateEntityFeature.TARGET_TEMPERATURE
    | ClimateEntityFeature.PRESET_MODE
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntryCarrier,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create and register thermostat entities for every configured zone.

    Args:
        hass: Home Assistant instance.
        config_entry: Carrier integration config entry.
        async_add_entities: Callback used to register entities.
    """
    _LOGGER.debug("setting up climate entry")
    infinite_hold = config_entry.options.get(CONF_INFINITE_HOLDS, DEFAULT_INFINITE_HOLDS)
    coordinator = config_entry.runtime_data
    async_add_entities_for_systems(
        config_entry,
        async_add_entities,
        lambda carrier_system: _system_entities(coordinator, carrier_system, infinite_hold),
        lambda system: build_entry_level_entities(coordinator, system),
    )


def _system_entities(
    coordinator: CarrierDataUpdateCoordinator,
    carrier_system: System,
    infinite_hold: bool,
) -> list[Thermostat]:
    """Build a zone thermostat for every zone of one Carrier system.

    Args:
        coordinator: Coordinator that supplies Carrier system data.
        carrier_system: Carrier system to build entities for.
        infinite_hold: Whether manual holds should be open-ended.

    Returns:
        list[Thermostat]: Entities for the system.
    """
    entities: list[Thermostat] = []
    support_flags = BASE_SUPPORT_FLAGS
    supported_hvac_capabilities = carrier_system.supported_hvac_capabilities()
    hvac_modes: list[HVACMode] = [
        HVACMode.OFF,
    ]
    if supported_hvac_capabilities["fan"]:
        support_flags |= ClimateEntityFeature.FAN_MODE
        hvac_modes.append(HVACMode.FAN_ONLY)
    if supported_hvac_capabilities["cool"]:
        hvac_modes.append(HVACMode.COOL)
    if supported_hvac_capabilities["heat"]:
        hvac_modes.append(HVACMode.HEAT)
    if supported_hvac_capabilities["cool"] and supported_hvac_capabilities["heat"]:
        support_flags |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        hvac_modes.append(HVACMode.HEAT_COOL)
    entities.extend(
        Thermostat(
            coordinator=coordinator,
            system_serial=carrier_system.profile.serial,
            infinite_hold=infinite_hold,
            zone_api_id=zone.api_id,
            support_flags=support_flags,
            hvac_modes=hvac_modes,
        )
        for zone in carrier_system.config.zones
    )
    return entities


def normalize_humidity_target(humidity: float) -> int:
    """Return the Carrier-acceptable humidity target closest to a requested value.

    Args:
        humidity: Requested target humidity percentage.

    Returns:
        int: The value clamped to ``MIN_HUMIDITY``..``MAX_HUMIDITY`` and rounded
            half up to the nearest multiple of ``HUMIDITY_STEP``.
    """
    clamped = min(max(humidity, MIN_HUMIDITY), MAX_HUMIDITY)
    return math.floor(clamped / HUMIDITY_STEP + 0.5) * HUMIDITY_STEP


class CarrierClimate(CarrierZoneEntity, NativeClimateCompat, ClimateEntity):
    """Shared Carrier base class for zone-backed climate entities."""

    def __init__(
        self,
        entity_name: str,
        coordinator: CarrierDataUpdateCoordinator,
        system_serial: str,
        zone_api_id: str,
        unique_id_suffix: str,
    ) -> None:
        """Initialize a zone-backed Carrier climate entity.

        Args:
            entity_name: Friendly suffix appended to the zone name for display.
            coordinator: Coordinator that provides Carrier data.
            system_serial: Carrier system serial for this entity.
            zone_api_id: Carrier API identifier for the represented zone.
            unique_id_suffix: Stable suffix used in the zone entity unique ID.
        """
        super().__init__(
            entity_name=entity_name,
            coordinator=coordinator,
            system_serial=system_serial,
            zone_api_id=zone_api_id,
            unique_id_suffix=unique_id_suffix,
        )
        self._cancel_readback: CALLBACK_TYPE | None = None
        self._sync_entity_attrs()

    def _current_activity(self) -> ConfigZoneActivity | None:
        """Return the current Carrier activity profile for this zone.

        Returns:
            ConfigZoneActivity | None: Activity associated with current zone state.
        """
        return self._config_zone.current_status_activity(self._status_zone)

    @property
    def _required_zone_api_id(self) -> str:
        """Return this climate entity's required Carrier zone API ID.

        Returns:
            str: Carrier zone API ID.

        Raises:
            ValueError: Raised when the zone API ID is unavailable.
        """
        if self.zone_api_id is None:
            raise ValueError("No zone api id defined")
        return self.zone_api_id

    def _preset_mode(self) -> str | None:
        """Return the Carrier-reported current activity preset.

        Returns:
            str | None: Status-derived activity type, or API-reported fallback.
        """
        current_activity = self._config_zone.current_status_activity(self._status_zone)
        if current_activity is None:
            _LOGGER.debug(
                "Zone %s: Current activity %s was not found in the zone config",
                self._config_zone.name,
                self._status_zone.current_status_activity_type,
            )
            status_type = self._status_zone.current_status_activity_type
            # None when Carrier reports an activity carrier_api doesn't know.
            return status_type.value if status_type is not None else None
        return current_activity.type.value if current_activity.type is not None else None

    def _equipment_idle(self) -> bool:
        """Return whether both the indoor and outdoor units report not running.

        An unreported status (``None``) counts as unknown rather than idle, so
        systems that do not publish unit operational statuses keep the action
        derived from the zone's conditioning.

        Some indoor units, such as modulating furnaces, report ``idu.opstat``
        as ``off`` for their whole heat cycle. Indoor airflow is therefore
        taken as proof the equipment is running, whatever the statuses say,
        and so is a firing burner.

        Returns:
            True when both unit operational statuses are known and idle, no
            indoor airflow is reported and the burner is not firing.
        """
        status = self.carrier_system.status
        if status.airflow_cfm or indoor_burner_firing(self.carrier_system):
            return False
        unit_statuses = (
            status.outdoor_unit_operational_status,
            status.indoor_unit_operational_status,
        )
        return all(
            isinstance(unit_status, str) and unit_status.lower() in EQUIPMENT_IDLE_STATUSES
            for unit_status in unit_statuses
        )

    def _outdoor_unit_defrosting(self) -> bool:
        """Return whether the outdoor unit reports that it is defrosting.

        Returns:
            True when ``odu.opstat`` is ``defrost`` (any case).
        """
        outdoor_status = self.carrier_system.status.outdoor_unit_operational_status
        return (
            isinstance(outdoor_status, str)
            and outdoor_status.lower() == OUTDOOR_UNIT_DEFROST_STATUS
        )

    def _update_entity_attrs(self) -> None:
        """Update climate attrs from coordinator data."""
        if self.carrier_system.status.temperature_unit == TemperatureUnits.FAHRENHEIT:
            temperature_unit = UnitOfTemperature.FAHRENHEIT
        else:
            temperature_unit = UnitOfTemperature.CELSIUS

        hvac_mode: HVACMode | None
        match self.carrier_system.config.mode:
            case SystemModes.COOL.value:
                hvac_mode = HVACMode.COOL
            case SystemModes.HEAT.value:
                hvac_mode = HVACMode.HEAT
            case SystemModes.OFF.value:
                hvac_mode = HVACMode.OFF
            case SystemModes.AUTO.value:
                hvac_mode = HVACMode.HEAT_COOL
            case SystemModes.FAN_ONLY.value:
                hvac_mode = HVACMode.FAN_ONLY
            case _:
                hvac_mode = None

        self._attr_current_humidity = self._status_zone.humidity
        self._attr_native_current_temperature = self._status_zone.temperature
        self._attr_native_temperature_unit = temperature_unit
        self._attr_hvac_mode = hvac_mode
        if hvac_mode == HVACMode.OFF:
            self._attr_hvac_action = HVACAction.OFF
        elif hvac_mode == HVACMode.FAN_ONLY:
            if self._status_zone.fan == FanModes.OFF:
                self._attr_hvac_action = HVACAction.IDLE
            else:
                self._attr_hvac_action = HVACAction.FAN
        elif self._status_zone.conditioning is None or self._status_zone.conditioning == "idle":
            self._attr_hvac_action = HVACAction.IDLE
        elif "heat" in self._status_zone.conditioning:
            self._attr_hvac_action = HVACAction.HEATING
        elif "cool" in self._status_zone.conditioning:
            self._attr_hvac_action = HVACAction.COOLING
        elif self._status_zone.fan == FanModes.OFF:
            self._attr_hvac_action = HVACAction.IDLE
        else:
            self._attr_hvac_action = HVACAction.FAN

        # A zone keeps demand the system mode cannot act on (cooling demand
        # while in heat mode, or the reverse); that is never real conditioning.
        if (hvac_mode == HVACMode.HEAT and self._attr_hvac_action == HVACAction.COOLING) or (
            hvac_mode == HVACMode.COOL and self._attr_hvac_action == HVACAction.HEATING
        ):
            self._attr_hvac_action = (
                HVACAction.IDLE if self._status_zone.fan == FanModes.OFF else HVACAction.FAN
            )
        elif (
            self._attr_hvac_action in (HVACAction.HEATING, HVACAction.COOLING)
            and self._equipment_idle()
        ):
            self._attr_hvac_action = HVACAction.IDLE

        # The defrost is system-wide; show it on the zones that are heating.
        # A zone that is not calling for heat stays idle.
        if self._attr_hvac_action == HVACAction.HEATING and self._outdoor_unit_defrosting():
            self._attr_hvac_action = HVACAction.DEFROSTING

        if temperature_unit == UnitOfTemperature.CELSIUS:
            self._attr_target_temperature_step = PRECISION_HALVES
        else:
            self._attr_target_temperature_step = PRECISION_WHOLE
        # Read the target set points from the resolved config activity rather
        # than the status zone. The status zone's clsp/htsp is only refreshed by
        # the periodic full poll — the realtime websocket keeps room temperature
        # current but lets the status set points go stale — so a set point change
        # (from Home Assistant, the app, or the thermostat) can be missing for up
        # to the full-refresh interval. The config activity tracks those changes,
        # so it reflects the true target promptly. Fall back to the status zone
        # when the current activity can't be resolved from config.
        setpoint_source = self._current_activity() or self._status_zone
        self._attr_native_target_temperature = None
        self._attr_native_target_temperature_high = None
        self._attr_native_target_temperature_low = None
        if hvac_mode == HVACMode.HEAT:
            self._attr_native_target_temperature = setpoint_source.heat_set_point
        elif hvac_mode == HVACMode.COOL:
            self._attr_native_target_temperature = setpoint_source.cool_set_point
        elif hvac_mode == HVACMode.HEAT_COOL:
            self._attr_native_target_temperature_high = setpoint_source.cool_set_point
            self._attr_native_target_temperature_low = setpoint_source.heat_set_point

        if self.carrier_system.config.humidifier_enabled:
            self._attr_target_humidity = self.carrier_system.config.humidifier_heat_target
        else:
            self._attr_target_humidity = None

        self._attr_preset_mode = self._preset_mode()
        current_activity = self._current_activity()
        if current_activity is None:
            _LOGGER.debug(
                "Zone %s: Current activity %s unavailable while reading fan mode",
                self._config_zone.name,
                self._status_zone.current_status_activity_type,
            )
            self._attr_fan_mode = None
        elif current_activity.fan is None:
            # A fan mode carrier_api doesn't know: show none rather than guess.
            self._attr_fan_mode = None
        elif current_activity.fan == FanModes.OFF:
            self._attr_fan_mode = FAN_AUTO
        else:
            self._attr_fan_mode = current_activity.fan.value

        hold_activity_name = (
            self._config_zone.hold_activity.value if self._config_zone.hold_activity else None
        )
        # Readings that change on their own (conditioning, blower speed, damper
        # position) are sensors so they can be graphed; these attributes describe
        # the thermostat's own schedule and hold state.
        self._attr_extra_state_attributes = {
            "status_mode": self.carrier_system.status.mode,
            "hold_activity": hold_activity_name,
            "hold_until": self._config_zone.hold_until,
            "next_activity_time": self._config_zone.next_activity_time(),
        }
        self._attr_available = True


class Thermostat(CarrierClimate):
    """Climate entity that controls a single Carrier zone thermostat."""

    _enable_turn_on_off_backwards_compatibility = False
    _attr_max_humidity = MAX_HUMIDITY
    _attr_min_humidity = MIN_HUMIDITY
    _attr_translation_key = "thermostat"

    def __init__(
        self,
        coordinator: CarrierDataUpdateCoordinator,
        system_serial: str,
        infinite_hold: bool,
        zone_api_id: str,
        support_flags: ClimateEntityFeature,
        hvac_modes: list[HVACMode],
    ) -> None:
        """Initialize thermostat state and supported controls for one zone.

        Args:
            coordinator: Coordinator that provides Carrier system and zone state.
            system_serial: Carrier system serial for this thermostat.
            infinite_hold: Whether manual holds should be open-ended.
            zone_api_id: Carrier API identifier for the represented zone.
            support_flags: Climate entity features supported by the system.
            hvac_modes: HVAC modes supported by the system.
        """
        _LOGGER.debug("infinite_hold: %s", infinite_hold)
        self.infinite_hold = infinite_hold
        super().__init__(
            entity_name="",  # Climate Entity will just be the Zone Name
            coordinator=coordinator,
            system_serial=system_serial,
            zone_api_id=zone_api_id,
            unique_id_suffix="thermostat",
        )
        self._attr_supported_features = support_flags
        self._attr_fan_modes = [
            fan_mode.value for fan_mode in [FanModes.LOW, FanModes.MED, FanModes.HIGH]
        ]
        self._attr_fan_modes.append(FAN_AUTO)
        self._attr_hvac_modes = hvac_modes
        self._attr_preset_modes = [
            activity.type.value
            for activity in self._config_zone.activities
            if activity.type is not None
        ]
        self._attr_preset_modes.append("resume")
        if self.carrier_system.config.humidifier_enabled:
            self._attr_supported_features |= ClimateEntityFeature.TARGET_HUMIDITY

    async def async_set_humidity(self, humidity: int) -> None:
        """Set and normalize a new target humidity value.

        Carrier only accepts heating humidity targets between ``MIN_HUMIDITY``
        and ``MAX_HUMIDITY`` in ``HUMIDITY_STEP`` increments, so the requested
        value is clamped to that range and rounded to the nearest step.

        Args:
            humidity: Requested target humidity percentage.
        """
        rounded_humidity = normalize_humidity_target(humidity)
        _LOGGER.debug("Setting target humidity to %s (requested %s)", rounded_humidity, humidity)
        await self.coordinator.async_perform_api_call(
            "set humidity",
            partial(
                self.coordinator.api_connection.set_config_heat_humidity,
                system_serial=self.carrier_system.profile.serial,
                humidity_target=rounded_humidity,
            ),
        )
        config = self.carrier_system.config
        config.humidifier_heat_target = rounded_humidity
        # Record what set_config_heat_humidity sent in the raw config as well, so
        # a later websocket config message doesn't bring back the old target.
        if rounded_humidity == 0:
            set_raw_config_value(config, "humidityHome.humidifier", "off")
        else:
            set_raw_config_value(config, "humidityHome.humidifier", "on")
            set_raw_config_value(config, "humidityHome.rhtg", rounded_humidity // HUMIDITY_STEP)
        self._write_local_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set the Carrier system mode from a Home Assistant HVAC mode.

        Args:
            hvac_mode: Requested Home Assistant HVAC mode.

        Raises:
            ServiceValidationError: Raised when the mode is unsupported.
        """
        _LOGGER.debug("set_hvac_mode; hvac_mode: %s", hvac_mode)
        match hvac_mode.strip().lower():
            case HVACMode.COOL:
                mode = SystemModes.COOL
            case HVACMode.HEAT:
                mode = SystemModes.HEAT
            case HVACMode.OFF:
                mode = SystemModes.OFF
            case HVACMode.HEAT_COOL:
                mode = SystemModes.AUTO
            case HVACMode.FAN_ONLY:
                mode = SystemModes.FAN_ONLY
            case _:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unsupported_hvac_mode",
                    translation_placeholders={"hvac_mode": str(hvac_mode)},
                )
        await self.coordinator.async_perform_api_call(
            "set hvac mode",
            partial(
                self.coordinator.api_connection.set_config_mode,
                system_serial=self.carrier_system.profile.serial,
                mode=mode,
            ),
        )
        self.carrier_system.config.mode = mode.value
        self._write_local_state()

    @property
    def _hold_until(self) -> str | None:
        """Return hold end time based on integration hold preference.

        Returns:
            str | None: Next schedule transition or None for an indefinite hold.
        """
        _LOGGER.debug(
            "infinite_hold: %s; holding until: %s",
            self.infinite_hold,
            self._config_zone.next_activity_time(),
        )
        if not self.infinite_hold:
            return self._config_zone.next_activity_time()
        return None

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Apply a preset activity or resume scheduled programming.

        Args:
            preset_mode: Requested preset mode or the special "resume" value.
        """
        _LOGGER.debug("set_preset_mode; preset_mode: %s", preset_mode)
        if preset_mode == "resume":
            await self.coordinator.async_perform_api_call(
                "resume schedule",
                partial(
                    self.coordinator.api_connection.resume_schedule,
                    system_serial=self.carrier_system.profile.serial,
                    zone_id=self._required_zone_api_id,
                ),
            )
            await self.coordinator.async_request_full_refresh(immediate=True)
            return

        activity_type = ActivityTypes(preset_mode.strip().lower())
        selected_activity = self._config_zone.find_activity(activity_type)
        hold_until_sent = self._hold_until
        await self.coordinator.async_perform_api_call(
            "set preset mode",
            partial(
                self.coordinator.api_connection.set_config_hold,
                system_serial=self.carrier_system.profile.serial,
                zone_id=self._required_zone_api_id,
                activity_type=activity_type,
                hold_until=hold_until_sent,
            ),
        )
        self._config_zone.hold = True
        self._config_zone.hold_activity = activity_type
        self._config_zone.hold_until = hold_until_sent or ""
        self._status_zone.current_status_activity_type = activity_type
        if selected_activity is not None:
            self._status_zone.heat_set_point = selected_activity.heat_set_point
            self._status_zone.cool_set_point = selected_activity.cool_set_point
        self._write_local_state()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set fan speed behavior for the current activity profile.

        Args:
            fan_mode: Requested fan mode label from Home Assistant.

        Raises:
            HomeAssistantError: Raised when the current activity is unavailable.
        """
        _LOGGER.debug("set_fan_mode; fan_mode: %s", fan_mode)
        selected_fan_mode = FanModes.OFF if fan_mode == FAN_AUTO else FanModes(fan_mode)
        current_activity = self._current_activity()
        if current_activity is None or current_activity.type is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="current_activity_unavailable"
            )
        await self.coordinator.async_perform_api_call(
            "set fan mode",
            partial(
                self.coordinator.api_connection.update_fan,
                system_serial=self.carrier_system.profile.serial,
                zone_id=self._required_zone_api_id,
                activity_type=current_activity.type,
                fan_mode=selected_fan_mode,
            ),
        )
        current_activity.fan = selected_fan_mode
        self._write_local_state()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Update target setpoints and apply a manual hold.

        Args:
            **kwargs: Home Assistant temperature arguments.

        Raises:
            HomeAssistantError: Raised when the manual activity profile cannot be resolved.
            ServiceValidationError: Raised when the heat and cool set points
                cannot both be resolved from the request.
        """
        _LOGGER.debug("set_temperature; kwargs: %s", kwargs)
        heat_set_point = kwargs.get(ATTR_TARGET_TEMP_LOW)
        cool_set_point = kwargs.get(ATTR_TARGET_TEMP_HIGH)
        temperature = kwargs.get(ATTR_TEMPERATURE)
        manual_activity = self._config_zone.find_activity(ActivityTypes.MANUAL)
        if manual_activity is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="manual_activity_unavailable"
            )

        hold_until_sent = self._hold_until

        if self.carrier_system.config.mode == SystemModes.COOL.value:
            heat_set_point = manual_activity.heat_set_point
            cool_set_point = temperature or cool_set_point
        elif self.carrier_system.config.mode == SystemModes.HEAT.value:
            heat_set_point = temperature or heat_set_point
            cool_set_point = manual_activity.cool_set_point

        if heat_set_point is None or cool_set_point is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="set_points_unresolved"
            )

        fan_mode = manual_activity.fan

        _LOGGER.debug(
            "set_temperature; heat_set_point: %s, cool_set_point: %s, fan_mode: %s",
            heat_set_point,
            cool_set_point,
            fan_mode,
        )

        await self.coordinator.async_perform_api_call(
            "set manual activity",
            partial(
                self.coordinator.api_connection.set_config_manual_activity,
                system_serial=self.carrier_system.profile.serial,
                zone_id=self._required_zone_api_id,
                heat_set_point=str(heat_set_point),
                cool_set_point=str(cool_set_point),
                fan_mode=fan_mode,
            ),
        )
        await self.coordinator.async_perform_api_call(
            "set manual hold",
            partial(
                self.coordinator.api_connection.set_config_hold,
                system_serial=self.carrier_system.profile.serial,
                zone_id=self._required_zone_api_id,
                activity_type=ActivityTypes.MANUAL,
                hold_until=hold_until_sent,
            ),
        )

        self._config_zone.hold = True
        self._config_zone.hold_activity = ActivityTypes.MANUAL
        self._config_zone.hold_until = hold_until_sent or ""
        self._status_zone.current_status_activity_type = ActivityTypes.MANUAL
        manual_activity.cool_set_point = cool_set_point
        manual_activity.heat_set_point = heat_set_point
        self._status_zone.cool_set_point = cool_set_point
        self._status_zone.heat_set_point = heat_set_point
        self._write_local_state()

    async def async_set_activity_setpoint(self, **kwargs: Any) -> None:
        """Edit an activity's comfort set points in place without creating a hold.

        Unlike async_set_temperature (which forces a MANUAL hold and suspends the schedule), this
        edits the set points of the activity named by ``activity``, or of whatever activity the
        zone is currently following when it is omitted, via the carrier_api zone-activity
        mutation. So a human can still place an independent hold that
        takes precedence, and if HA is offline the thermostat keeps running its own schedule at
        the last value written.

        Raises:
            HomeAssistantError: When the current activity can't be resolved.
            ServiceValidationError: When the requested activity is not
                configured or a required set point is missing.
        """
        current_activity = self._current_activity()
        requested = kwargs.get("activity")
        if requested is None:
            current = current_activity
            if current is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="current_activity_unavailable"
                )
        else:
            current = self._config_zone.find_activity(ActivityTypes(requested))
            if current is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="activity_not_configured",
                    translation_placeholders={"activity": str(requested)},
                )
        if current.type is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="current_activity_unavailable"
            )
        is_current_activity = current_activity is not None and current.type == current_activity.type

        heat_set_point = kwargs.get(ATTR_TARGET_TEMP_LOW)
        cool_set_point = kwargs.get(ATTR_TARGET_TEMP_HIGH)
        temperature = kwargs.get(ATTR_TEMPERATURE)

        mode = self.carrier_system.config.mode
        if mode == SystemModes.COOL.value:
            heat_set_point = current.heat_set_point
            cool_set_point = temperature if temperature is not None else cool_set_point
        elif mode == SystemModes.HEAT.value:
            heat_set_point = temperature if temperature is not None else heat_set_point
            cool_set_point = current.cool_set_point
        # HEAT_COOL / AUTO: use the provided target_temp_low / target_temp_high as-is.

        if heat_set_point is None or cool_set_point is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="activity_setpoint_missing_temperature"
            )

        _LOGGER.debug(
            "set_activity_setpoint; activity=%s heat=%s cool=%s",
            current.type.value,
            heat_set_point,
            cool_set_point,
        )
        await self.coordinator.async_perform_api_call(
            "set activity setpoint",
            partial(
                self.coordinator.api_connection.set_config_activity,
                system_serial=self.carrier_system.profile.serial,
                zone_id=self._required_zone_api_id,
                activity_type=current.type,
                heat_set_point=str(heat_set_point),
                cool_set_point=str(cool_set_point),
            ),
        )
        # reflect promptly; deliberately do NOT touch any hold_* / current_status_activity_type
        current.heat_set_point = heat_set_point
        current.cool_set_point = cool_set_point
        if is_current_activity:
            self._status_zone.heat_set_point = heat_set_point
            self._status_zone.cool_set_point = cool_set_point
        self._write_local_state()

    async def async_get_schedule(self) -> ServiceResponse:
        """Return the zone's program and activity set points.

        Returns:
            ServiceResponse: The zone id, the config and program etags, each
            program day keyed by its Carrier day id with its etag and periods,
            and each configured activity's set points and fan mode.
        """
        program = self._config_zone.program_json or {}
        days: dict[str, Any] = {}
        for day in program.get("day") or []:
            days[str(day.get("id"))] = {
                "etag": day.get("etag"),
                "periods": [
                    {
                        "id": period.get("id"),
                        "activity": period.get("activity"),
                        "time": period.get("time"),
                        "enabled": period.get("enabled"),
                    }
                    for period in day.get("period") or []
                ],
            }
        return {
            "zone_id": self._required_zone_api_id,
            "config_etag": self.carrier_system.config.etag,
            "program_etag": program.get("etag"),
            "program": days,
            "activities": {
                activity.type.value: {
                    "htsp": activity.heat_set_point,
                    "clsp": activity.cool_set_point,
                    "fan": activity.fan.value if activity.fan is not None else None,
                }
                for activity in self._config_zone.activities
                if activity.type is not None
            },
        }

    async def async_set_program_day(
        self, day_id: str, periods: list[dict[str, str]], etag: str | None = None
    ) -> None:
        """Replace one day of the zone's program.

        The Carrier replaces the day with the periods sent, so pass every
        period of the day as ``get_schedule`` returns them. Without ``etag`` the
        day's own etag from the last refresh is sent.

        Args:
            day_id: Carrier day id, as ``get_schedule`` returns it.
            periods: The day's periods (``id``, ``activity``, optional ``time``
                and ``enabled``).
            etag: Optional etag to send instead of the day's.

        Raises:
            ServiceValidationError: When the day is not in the zone's program.
            HomeAssistantError: When no etag is known or the Carrier refuses
                the write.
        """
        program = self._config_zone.program_json or {}
        day = next(
            (day for day in program.get("day") or [] if str(day.get("id")) == day_id),
            None,
        )
        if day is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="program_day_not_found",
                translation_placeholders={"day_id": day_id},
            )
        send_etag = (
            etag or day.get("etag") or program.get("etag") or self.carrier_system.config.etag
        )
        if not send_etag:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="program_etag_unknown"
            )
        _LOGGER.debug(
            "set_program_day; zone=%s day=%s periods=%s", self.zone_api_id, day_id, periods
        )
        await self.coordinator.async_perform_api_call(
            "set program day",
            partial(
                self.coordinator.api_connection.set_program_day,
                system_serial=self.carrier_system.profile.serial,
                zone_id=self._required_zone_api_id,
                day_id=day_id,
                periods=[dict(period) for period in periods],
                etag=send_etag,
            ),
        )
        # A plain refresh after a write is the light energy refresh; force a
        # full read now, and once more after PROGRAM_READBACK_DELAY_S, because
        # the cloud returns the old day for a while after the write.
        await self.coordinator.async_request_full_refresh(immediate=True)
        self._schedule_readback(PROGRAM_READBACK_DELAY_S)

    async def async_cancel_system_vacation(self) -> None:
        """End the Carrier system's Vacation without touching zone settings.

        Vacation is a system-wide flag, so this ends it for every zone of the
        system; ``resume`` only clears a zone's hold and can land back in
        Vacation. Vacation dates, set points, holds and schedules are left as
        they are. Nothing is sent when the latest refresh shows Vacation off.

        Raises:
            HomeAssistantError: When the Carrier refuses the write or cannot be
                reached.
        """
        if not self.carrier_system.config.vacation_enabled:
            _LOGGER.debug("cancel_system_vacation; vacation already off, nothing sent")
            return
        await self.coordinator.async_perform_api_call(
            "cancel system vacation",
            partial(
                self.coordinator.api_connection.set_system_vacation,
                system_serial=self.carrier_system.profile.serial,
                enabled=False,
            ),
        )
        self.carrier_system.config.vacation_enabled = False
        # The cloud keeps reporting Vacation on for a few minutes after the
        # write, so read now for the zones' activities and once more later.
        await self.coordinator.async_request_full_refresh(immediate=True)
        self._schedule_readback(VACATION_READBACK_DELAY_S)

    def _schedule_readback(self, delay: float) -> None:
        """Schedule one full read once the cloud shows a write.

        A pending read-back is replaced, so only the latest one runs.

        Args:
            delay: Seconds to wait before the read.
        """
        if self._cancel_readback is not None:
            self._cancel_readback()
        self._cancel_readback = async_call_later(self.hass, delay, self._async_read_again)

    async def _async_read_again(self, _now: Any) -> None:
        """Read in full once the cloud shows a write.

        Args:
            _now: Time the read-back fired, unused.
        """
        self._cancel_readback = None
        await self.coordinator.async_request_full_refresh(immediate=True)

    async def async_will_remove_from_hass(self) -> None:
        """Cancel a pending read-back with the entity."""
        if self._cancel_readback is not None:
            self._cancel_readback()
            self._cancel_readback = None
        await super().async_will_remove_from_hass()
