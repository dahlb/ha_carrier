"""Let the climate entities run on Home Assistant releases before 2026.11.

Home Assistant 2026.11 renamed the climate temperature properties to
``native_*`` (``native_temperature_unit``, ``native_current_temperature``,
``native_target_temperature`` and its ``_high``/``_low`` variants). The
integration's climate entities only use the new names. Older releases read
the old names instead, so this module provides a mixin that maps the old
names onto the new ones there.

On 2026.11 and later the mixin is empty and changes nothing. When the
minimum supported Home Assistant version is raised to 2026.11 again, delete
this module and remove ``NativeClimateCompat`` from the climate entity bases.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.climate import ClimateEntity

# Checked on the class Home Assistant ships rather than on a version number,
# so betas and development builds are detected correctly.
HAS_NATIVE_CLIMATE_API: bool = hasattr(ClimateEntity, "native_temperature_unit")


class LegacyNativeClimateCompat:
    """Map the pre-2026.11 climate property names onto the ``native_*`` names.

    Provides the ``native_*`` properties, read from their ``_attr_native_*``
    values as Home Assistant 2026.11 does, and the old property names that
    older Home Assistant reads, each returning its ``native_*`` value. It must
    come before ``ClimateEntity`` in the bases so these properties take
    precedence over Home Assistant's own.
    """

    _attr_native_temperature_unit: str | None = None
    _attr_native_current_temperature: float | None = None
    _attr_native_target_temperature: float | None = None
    _attr_native_target_temperature_high: float | None = None
    _attr_native_target_temperature_low: float | None = None

    @property
    def native_temperature_unit(self) -> str | None:
        """Return the unit the entity's temperatures are reported in."""
        return self._attr_native_temperature_unit

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current temperature in the native unit."""
        return self._attr_native_current_temperature

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target temperature in the native unit."""
        return self._attr_native_target_temperature

    @property
    def native_target_temperature_high(self) -> float | None:
        """Return the upper target temperature in the native unit."""
        return self._attr_native_target_temperature_high

    @property
    def native_target_temperature_low(self) -> float | None:
        """Return the lower target temperature in the native unit."""
        return self._attr_native_target_temperature_low

    @property
    def temperature_unit(self) -> str | None:
        """Return the temperature unit under its pre-2026.11 name."""
        return self.native_temperature_unit

    @property
    def current_temperature(self) -> float | None:
        """Return the current temperature under its pre-2026.11 name."""
        return self.native_current_temperature

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature under its pre-2026.11 name."""
        return self.native_target_temperature

    @property
    def target_temperature_high(self) -> float | None:
        """Return the upper target temperature under its pre-2026.11 name."""
        return self.native_target_temperature_high

    @property
    def target_temperature_low(self) -> float | None:
        """Return the lower target temperature under its pre-2026.11 name."""
        return self.native_target_temperature_low


if TYPE_CHECKING or HAS_NATIVE_CLIMATE_API:

    class NativeClimateCompat:
        """Add nothing: this Home Assistant has the ``native_*`` climate API."""

else:

    class NativeClimateCompat(LegacyNativeClimateCompat):
        """Map the old climate property names for Home Assistant before 2026.11."""
