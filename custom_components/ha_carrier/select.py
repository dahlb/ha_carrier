"""Expose Carrier heat source and ventilator speed selection as Home Assistant select entities."""

from __future__ import annotations

from functools import partial
import logging
from typing import Literal

from carrier_api import System
from carrier_api.const import HeatSourceTypes, VentilationSpeeds
from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ConfigEntryCarrier
from .const import (
    DOMAIN,
    HEAT_SOURCE_IDU_ONLY_LABEL,
    HEAT_SOURCE_ODU_ONLY_LABEL,
    HEAT_SOURCE_SYSTEM_LABEL,
)
from .coordinator import CarrierDataUpdateCoordinator
from .entity import CarrierEntity, async_add_entities_for_systems
from .util import set_raw_config_value

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Commands go to Carrier's cloud API, which rate limits; send one at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntryCarrier,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create and register heat source and ventilator speed select entities for each system.

    Args:
        hass: Home Assistant instance.
        config_entry: Carrier integration config entry.
        async_add_entities: Callback used to register entity instances.
    """
    coordinator = config_entry.runtime_data

    def build(system: System) -> list[CarrierSelect]:
        """Return the select entities one system supports.

        Args:
            system: Carrier system to build entities for.

        Returns:
            list[CarrierSelect]: Heat source for heat-capable systems, and the
            ventilator speeds for systems with a ventilator.
        """
        serial = system.profile.serial
        entities: list[CarrierSelect] = []
        if system.supports_heat():
            entities.append(HeatSourceSelect(coordinator=coordinator, system_serial=serial))
        if system.config.ventilator_enabled:
            entities.extend(
                VentilationSpeedSelect(coordinator=coordinator, system_serial=serial, mode=mode)
                for mode in ("heating", "cooling")
            )
        return entities

    async_add_entities_for_systems(config_entry, async_add_entities, build)


class CarrierSelect(CarrierEntity, SelectEntity):
    """Shared Carrier base class for select entities."""

    def __init__(
        self,
        entity_name: str,
        coordinator: CarrierDataUpdateCoordinator,
        system_serial: str,
        unique_id_suffix: str | None = None,
    ) -> None:
        """Initialize a Carrier select entity.

        Args:
            entity_name: Friendly suffix used in entity name and unique ID.
            coordinator: Coordinator that provides Carrier data.
            system_serial: Carrier system serial for this entity.
            unique_id_suffix: Optional stable suffix used for the entity unique ID.
        """
        super().__init__(
            entity_name=entity_name,
            coordinator=coordinator,
            system_serial=system_serial,
            unique_id_suffix=unique_id_suffix,
        )
        self._sync_entity_attrs()

    def _update_entity_attrs(self) -> None:
        """Default to unavailable so concrete selects must opt in to data.

        Each concrete select subclass overrides this to set
        ``_attr_current_option`` from the latest Carrier configuration and to
        flip ``_attr_available`` to True once that mapping resolved.
        """
        self._attr_available = False


class HeatSourceSelect(CarrierSelect):
    """Select entity that controls which unit provides primary heating."""

    _attr_translation_key = "heat_source"
    _attr_options: list[str]

    def __init__(self, coordinator: CarrierDataUpdateCoordinator, system_serial: str) -> None:
        """Initialize selectable heat source options for one system.

        Args:
            coordinator: Coordinator that provides Carrier system state.
            system_serial: Unique Carrier system serial number.
        """
        super().__init__("Heat Source", coordinator, system_serial)
        if self.carrier_system.profile.outdoor_unit_type in [
            "hp1stg",
            "hp2stg",
            "varcaphp",
            "multistghp",
            "GeoHP",
        ]:
            self._attr_options = [
                self._idu_only_label(self.carrier_system.profile.indoor_unit_source),
                HEAT_SOURCE_ODU_ONLY_LABEL,
                HEAT_SOURCE_SYSTEM_LABEL,
            ]
        else:
            self._attr_options = [
                self._idu_only_label(self.carrier_system.profile.indoor_unit_source),
                HEAT_SOURCE_SYSTEM_LABEL,
            ]

    @staticmethod
    def _idu_only_label(indoor_unit_source: str | None) -> str:
        """Return the label for indoor-unit-only heat source mode.

        Args:
            indoor_unit_source: Fuel source reported by the indoor unit.

        Returns:
            str: Human-readable option label.
        """
        if indoor_unit_source is None:
            return HEAT_SOURCE_IDU_ONLY_LABEL
        return HEAT_SOURCE_IDU_ONLY_LABEL.replace("gas", indoor_unit_source)

    def _update_entity_attrs(self) -> None:
        """Update heat source attrs from coordinator data."""
        self._attr_current_option = {
            HeatSourceTypes.IDU_ONLY.value: self._idu_only_label(
                self.carrier_system.profile.indoor_unit_source
            ),
            HeatSourceTypes.ODU_ONLY.value: HEAT_SOURCE_ODU_ONLY_LABEL,
            HeatSourceTypes.SYSTEM.value: HEAT_SOURCE_SYSTEM_LABEL,
        }.get(self.carrier_system.config.heat_source or "")
        self._attr_available = self._attr_current_option is not None

    async def async_select_option(self, option: str) -> None:
        """Apply a new heat source option to the Carrier system.

        Args:
            option: Selected Home Assistant option label.

        Raises:
            ServiceValidationError: Raised when the selected option is not a known
                heat source label.
        """
        heat_source_map: dict[str, HeatSourceTypes] = {
            self._idu_only_label(
                self.carrier_system.profile.indoor_unit_source
            ): HeatSourceTypes.IDU_ONLY,
            HEAT_SOURCE_ODU_ONLY_LABEL: HeatSourceTypes.ODU_ONLY,
            HEAT_SOURCE_SYSTEM_LABEL: HeatSourceTypes.SYSTEM,
        }
        if option not in heat_source_map:
            _LOGGER.error("Unsupported heat source option selected: %s", option)
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_heat_source",
                translation_placeholders={"option": option},
            )

        new_heat_source = heat_source_map[option]
        _LOGGER.debug("Selected heat source: %s", new_heat_source)
        await self.coordinator.async_perform_api_call(
            "set heat source",
            partial(
                self.coordinator.api_connection.set_heat_source,
                system_serial=self.carrier_system.profile.serial,
                heat_source=new_heat_source,
            ),
        )
        self.carrier_system.config.heat_source = new_heat_source.value
        self._write_local_state()


class VentilationSpeedSelect(CarrierSelect):
    """Select entity for the Home profile's ventilator (ERV/HRV) speed while heating or cooling."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_options: list[str]

    def __init__(
        self,
        coordinator: CarrierDataUpdateCoordinator,
        system_serial: str,
        mode: Literal["heating", "cooling"],
    ) -> None:
        """Initialize a ventilator speed select for heating or cooling.

        Args:
            coordinator: Coordinator that provides Carrier system state.
            system_serial: Unique Carrier system serial number.
            mode: Whether this select sets the speed used while heating or while
                cooling.
        """
        self._mode = mode
        self._attr_translation_key = f"ventilation_{mode}_speed"
        self._attr_options = [speed.value for speed in VentilationSpeeds]
        super().__init__(f"Ventilation {mode.title()} Speed", coordinator, system_serial)

    def _update_entity_attrs(self) -> None:
        """Update the current speed from the Home ventilation settings."""
        ventilation = self.carrier_system.config.home_ventilation
        speed = None
        if ventilation is not None:
            speed = (
                ventilation.heating_speed if self._mode == "heating" else ventilation.cooling_speed
            )
        self._attr_current_option = speed if speed in self._attr_options else None
        self._attr_available = self._attr_current_option is not None

    async def async_select_option(self, option: str) -> None:
        """Write a new ventilator speed to the Carrier system.

        Args:
            option: Selected speed option.

        Raises:
            ServiceValidationError: Raised when the option is not a known speed.
        """
        if option not in self._attr_options:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_ventilation_speed",
                translation_placeholders={"option": option},
            )
        speed = VentilationSpeeds(option)
        await self.coordinator.async_perform_api_call(
            f"set ventilation {self._mode} speed",
            partial(
                self.coordinator.api_connection.set_ventilation,
                system_serial=self.carrier_system.profile.serial,
                **{f"{self._mode}_speed": speed},
            ),
        )
        config = self.carrier_system.config
        if config.home_ventilation is not None:
            if self._mode == "heating":
                config.home_ventilation.heating_speed = speed.value
            else:
                config.home_ventilation.cooling_speed = speed.value
        # Carrier sends no websocket config message for a ventilator speed
        # change, while every other config message rebuilds Config from the raw
        # payload: keep the new speed there too, or that message reverts it.
        field = "ventspdhtg" if self._mode == "heating" else "ventspdclg"
        set_raw_config_value(config, f"humidityHome.{field}", speed.value)
        self._write_local_state()
