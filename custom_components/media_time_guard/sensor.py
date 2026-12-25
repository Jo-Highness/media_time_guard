"""Sensor platform for Media Time Guard."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import Platform, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import MediaTimeGuardConfigEntry
from .const import (
    ATTR_BUDGET_MINUTES,
    ATTR_EFFECTIVE_BUDGET_MINUTES,
    ATTR_EXTRA_MINUTES_TODAY,
    ATTR_IS_BLOCKED,
    ATTR_IS_LOCKED,
    ATTR_IS_PLAYING,
    ATTR_IS_SUSPENDED,
    ATTR_LAST_RESET,
    ATTR_PLAYERS,
    ATTR_REMAINING_MINUTES,
    ATTR_STATUS,
    ATTR_USED_MINUTES,
    ATTR_WARNED_TODAY,
    ATTR_WEEKDAY,
    STATUS_OPTIONS,
)
from .coordinator import PersonGuard
from .entity import MediaTimeGuardEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MediaTimeGuardConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors of one person."""
    guard = entry.runtime_data
    async_add_entities([RemainingSensor(guard), UsedSensor(guard), StatusSensor(guard)])


class RemainingSensor(MediaTimeGuardEntity, SensorEntity):
    """Remaining media minutes for today (main variable)."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "remaining"

    def __init__(self, coordinator: PersonGuard) -> None:
        super().__init__(coordinator, "remaining", Platform.SENSOR, "remaining")

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(ATTR_REMAINING_MINUTES)

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        return {
            ATTR_BUDGET_MINUTES: data.get(ATTR_BUDGET_MINUTES),
            ATTR_USED_MINUTES: data.get(ATTR_USED_MINUTES),
            ATTR_REMAINING_MINUTES: data.get(ATTR_REMAINING_MINUTES),
            ATTR_EFFECTIVE_BUDGET_MINUTES: data.get(ATTR_EFFECTIVE_BUDGET_MINUTES),
            ATTR_WEEKDAY: data.get(ATTR_WEEKDAY),
            ATTR_IS_PLAYING: data.get(ATTR_IS_PLAYING),
            ATTR_IS_LOCKED: data.get(ATTR_IS_LOCKED),
            ATTR_IS_SUSPENDED: data.get(ATTR_IS_SUSPENDED),
            ATTR_IS_BLOCKED: data.get(ATTR_IS_BLOCKED),
            ATTR_EXTRA_MINUTES_TODAY: data.get(ATTR_EXTRA_MINUTES_TODAY),
            ATTR_WARNED_TODAY: data.get(ATTR_WARNED_TODAY),
            ATTR_LAST_RESET: data.get(ATTR_LAST_RESET),
            ATTR_PLAYERS: data.get(ATTR_PLAYERS),
        }


class UsedSensor(MediaTimeGuardEntity, SensorEntity):
    """Minutes used today; its long-term statistics give usage per day or week."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_translation_key = "used"

    def __init__(self, coordinator: PersonGuard) -> None:
        super().__init__(coordinator, "used", Platform.SENSOR, "used")

    @property
    def native_value(self) -> float | None:
        return (self.coordinator.data or {}).get(ATTR_USED_MINUTES)


class StatusSensor(MediaTimeGuardEntity, SensorEntity):
    """Why playback is possible or not, in one word."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATUS_OPTIONS
    _attr_translation_key = "status"

    def __init__(self, coordinator: PersonGuard) -> None:
        super().__init__(coordinator, "status", Platform.SENSOR, "status")

    @property
    def native_value(self) -> str | None:
        return (self.coordinator.data or {}).get(ATTR_STATUS)
