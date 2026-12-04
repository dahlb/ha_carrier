"""Tests for the pre-2026.11 Home Assistant climate compatibility mixin."""

from __future__ import annotations

from homeassistant.components.climate import ClimateEntity
from homeassistant.const import UnitOfTemperature
import pytest

from custom_components.ha_carrier.climate import CarrierClimate
from custom_components.ha_carrier.climate_compat import (
    HAS_NATIVE_CLIMATE_API,
    LegacyNativeClimateCompat,
    NativeClimateCompat,
)
from custom_components.ha_carrier.entry_level_climate import EntryLevelThermostat


class _AttrEntity(LegacyNativeClimateCompat):
    """Entity that sets its temperatures through ``_attr_native_*`` values."""


class _PropertyEntity(LegacyNativeClimateCompat):
    """Entity that overrides the ``native_*`` properties, as the entry-level one does."""

    _attr_native_temperature_unit = UnitOfTemperature.FAHRENHEIT

    @property
    def native_current_temperature(self) -> float | None:
        """Return a fixed current temperature."""
        return 71.0

    @property
    def native_target_temperature(self) -> float | None:
        """Return a fixed target temperature."""
        return 68.0

    @property
    def native_target_temperature_high(self) -> float | None:
        """Return a fixed upper target temperature."""
        return 76.0

    @property
    def native_target_temperature_low(self) -> float | None:
        """Return a fixed lower target temperature."""
        return 66.0


def test_detects_native_climate_api() -> None:
    """Detect the ``native_*`` climate API on the Home Assistant under test."""
    assert HAS_NATIVE_CLIMATE_API is hasattr(ClimateEntity, "native_temperature_unit")


@pytest.mark.skipif(not HAS_NATIVE_CLIMATE_API, reason="needs Home Assistant 2026.11+")
def test_mixin_is_empty_with_native_api() -> None:
    """Add nothing to the entities when Home Assistant has the ``native_*`` API."""
    assert NativeClimateCompat.__bases__ == (object,)
    assert not issubclass(NativeClimateCompat, LegacyNativeClimateCompat)
    assert {name for name in vars(NativeClimateCompat) if not name.startswith("__")} == set()


@pytest.mark.parametrize("entity_class", [CarrierClimate, EntryLevelThermostat])
def test_mixin_precedes_climate_entity(entity_class: type[ClimateEntity]) -> None:
    """Place the mixin before ``ClimateEntity`` so its properties take precedence."""
    mro = entity_class.__mro__
    assert mro.index(NativeClimateCompat) < mro.index(ClimateEntity)


def test_legacy_defaults_are_none() -> None:
    """Return ``None`` for every temperature property when nothing is set."""
    entity = _AttrEntity()

    assert entity.native_temperature_unit is None
    assert entity.native_current_temperature is None
    assert entity.native_target_temperature is None
    assert entity.native_target_temperature_high is None
    assert entity.native_target_temperature_low is None
    assert entity.temperature_unit is None
    assert entity.current_temperature is None
    assert entity.target_temperature is None
    assert entity.target_temperature_high is None
    assert entity.target_temperature_low is None


def test_legacy_names_follow_attr_values() -> None:
    """Return the ``_attr_native_*`` values under both the new and old names."""
    entity = _AttrEntity()
    entity._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    entity._attr_native_current_temperature = 21.5
    entity._attr_native_target_temperature = 20.0
    entity._attr_native_target_temperature_high = 24.0
    entity._attr_native_target_temperature_low = 19.0

    assert entity.native_temperature_unit == UnitOfTemperature.CELSIUS
    assert entity.temperature_unit == UnitOfTemperature.CELSIUS
    assert entity.native_current_temperature == 21.5
    assert entity.current_temperature == 21.5
    assert entity.native_target_temperature == 20.0
    assert entity.target_temperature == 20.0
    assert entity.native_target_temperature_high == 24.0
    assert entity.target_temperature_high == 24.0
    assert entity.native_target_temperature_low == 19.0
    assert entity.target_temperature_low == 19.0

    entity._attr_native_current_temperature = 22.0
    assert entity.current_temperature == 22.0


def test_legacy_names_follow_overridden_properties() -> None:
    """Return a subclass's own ``native_*`` properties under the old names."""
    entity = _PropertyEntity()

    assert entity.temperature_unit == UnitOfTemperature.FAHRENHEIT
    assert entity.current_temperature == 71.0
    assert entity.target_temperature == 68.0
    assert entity.target_temperature_high == 76.0
    assert entity.target_temperature_low == 66.0
