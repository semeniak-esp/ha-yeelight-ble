"""Charging sensor for the Candela (needs state feedback, see hcimon.py)."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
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
    if lamp.model is Model.CANDELA and lamp.has_feedback:
        async_add_entities([CandelaChargingSensor(coordinator)])


class CandelaChargingSensor(CoordinatorEntity[YeelightBleCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: YeelightBleCoordinator) -> None:
        super().__init__(coordinator)
        lamp = coordinator.lamp
        self._lamp = lamp
        self._attr_unique_id = f"{lamp.address}_charging"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, lamp.address)},
            connections={(CONNECTION_BLUETOOTH, lamp.address)},
        )

    @property
    def available(self) -> bool:
        return super().available and self._lamp.battery is not None

    @property
    def is_on(self) -> bool | None:
        battery = self._lamp.battery
        return battery.charging if battery else None
