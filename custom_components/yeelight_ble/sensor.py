"""Battery sensors for the Candela (needs state feedback, see hcimon.py)."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import YeelightBleConfigEntry
from .const import DOMAIN
from .coordinator import YeelightBleCoordinator
from .protocol import Model


async def async_setup_entry(
    hass: HomeAssistant,
    entry: YeelightBleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    lamp = coordinator.lamp
    # "Battery raw" (v0.4.x) was only there to decode the reply; drop it.
    registry = er.async_get(hass)
    if entity_id := registry.async_get_entity_id("sensor", DOMAIN, f"{lamp.address}_battery_raw"):
        registry.async_remove(entity_id)
    # Only the Candela has a battery, and its reply can only be read with
    # state feedback.
    if lamp.model is Model.CANDELA and lamp.has_feedback:
        async_add_entities([CandelaBatterySensor(coordinator, entry)])


class _CandelaSensor(CoordinatorEntity[YeelightBleCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: YeelightBleCoordinator, entry: YeelightBleConfigEntry) -> None:
        super().__init__(coordinator)
        lamp = coordinator.lamp
        self._lamp = lamp
        self._attr_unique_id = f"{lamp.address}_{self._key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, lamp.address)},
            connections={(CONNECTION_BLUETOOTH, lamp.address)},
        )

    @property
    def available(self) -> bool:
        return super().available and self._lamp.battery is not None


class CandelaBatterySensor(_CandelaSensor):
    _key = "battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> int | None:
        return self._lamp.battery_level

    @property
    def extra_state_attributes(self) -> dict[str, int] | None:
        battery = self._lamp.battery
        if battery is None:
            return None
        # The raw reply, in case the level curve needs adjusting.
        return {
            "status": battery.status,
            "value_a": battery.value_a,
            "value_b": battery.value_b,
        }
