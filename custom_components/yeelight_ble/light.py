"""Light entity for Yeelight Bluetooth lamps."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    EFFECT_OFF,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import YeelightBleConfigEntry
from .const import DOMAIN
from .coordinator import YeelightBleCoordinator
from .device import NotPairedError, PairingFailedError, YeelightError
from .protocol import MAX_KELVIN, MIN_KELVIN, LampState, Mode, Model

_LOGGER = logging.getLogger(__name__)

EFFECT_CANDLE = "Candle"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: YeelightBleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the light."""
    async_add_entities([YeelightBleLight(entry.runtime_data, entry)])


def _to_ha_brightness(percent: int) -> int:
    return max(1, min(255, round(percent * 255 / 100)))


def _to_lamp_brightness(value: int) -> int:
    return max(1, min(100, round(value * 100 / 255)))


class YeelightBleLight(CoordinatorEntity[YeelightBleCoordinator], RestoreEntity, LightEntity):
    """A Yeelight Bedside lamp or Candela."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, coordinator: YeelightBleCoordinator, entry: YeelightBleConfigEntry) -> None:
        super().__init__(coordinator)
        lamp = coordinator.lamp
        self._lamp = lamp
        self._attr_unique_id = lamp.address
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, lamp.address)},
            connections={(CONNECTION_BLUETOOTH, lamp.address)},
            manufacturer="Yeelight",
            model=lamp.model.value,
            name=entry.title,
        )
        if lamp.model is Model.BEDSIDE:
            self._attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.RGB}
            self._attr_min_color_temp_kelvin = MIN_KELVIN
            self._attr_max_color_temp_kelvin = MAX_KELVIN
        else:
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
            self._attr_color_mode = ColorMode.BRIGHTNESS
            self._attr_supported_features = LightEntityFeature.EFFECT
            self._attr_effect_list = [EFFECT_CANDLE]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._lamp.state is not None:
            return
        # The Candela often does not report its state; start from what HA last knew.
        last = await self.async_get_last_state()
        if last is None:
            return
        brightness = last.attributes.get(ATTR_BRIGHTNESS)
        self._lamp.state = LampState(
            is_on=last.state == STATE_ON,
            brightness=_to_lamp_brightness(brightness) if brightness else 100,
            kelvin=last.attributes.get(ATTR_COLOR_TEMP_KELVIN),
            rgb=last.attributes.get(ATTR_RGB_COLOR),
            mode=Mode.COLOR if last.attributes.get("color_mode") == ColorMode.RGB else Mode.WHITE,
            flicker=last.state == STATE_ON and last.attributes.get(ATTR_EFFECT) == EFFECT_CANDLE,
        )

    @property
    def _state(self) -> LampState | None:
        return self._lamp.state

    @property
    def available(self) -> bool:
        if not self._lamp.has_feedback:
            # Nothing to poll: available while HA still hears the lamp advertise.
            return bluetooth.async_address_present(self.hass, self._lamp.address, connectable=True)
        return self.coordinator.last_update_success

    @property
    def assumed_state(self) -> bool:
        # Without replies HA cannot know the state; it then shows separate
        # on/off buttons instead of a toggle.
        return self._lamp.write_only and not self._lamp.feedback_seen

    @property
    def is_on(self) -> bool | None:
        return self._state.is_on if self._state else None

    @property
    def brightness(self) -> int | None:
        if self._state is None or not self._state.brightness:
            return None
        return _to_ha_brightness(self._state.brightness)

    @property
    def color_mode(self) -> ColorMode:
        if self._lamp.model is Model.CANDELA:
            return ColorMode.BRIGHTNESS
        if self._state is not None and self._state.mode in (Mode.COLOR, Mode.FLOW):
            return ColorMode.RGB
        return ColorMode.COLOR_TEMP

    @property
    def color_temp_kelvin(self) -> int | None:
        if self._lamp.model is Model.CANDELA or self._state is None:
            return None
        return self._state.kelvin

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        if self._lamp.model is Model.CANDELA or self._state is None:
            return None
        return tuple(self._state.rgb) if self._state.rgb else None


    @property
    def effect(self) -> str | None:
        if self._lamp.model is not Model.CANDELA or self._state is None:
            return None
        return EFFECT_CANDLE if self._state.flicker else EFFECT_OFF

    async def async_turn_on(self, **kwargs: Any) -> None:
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        effect = kwargs.get(ATTR_EFFECT)
        await self._run(
            on=True,
            brightness=_to_lamp_brightness(brightness) if brightness is not None else None,
            kelvin=kwargs.get(ATTR_COLOR_TEMP_KELVIN),
            rgb=kwargs.get(ATTR_RGB_COLOR),
            flicker=None if effect is None else effect == EFFECT_CANDLE,
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._run(on=False)

    async def _run(self, **kwargs: Any) -> None:
        try:
            await self._lamp.set_state(**kwargs)
        except (NotPairedError, PairingFailedError) as err:
            self.coordinator.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(str(err)) from err
        except YeelightError as err:
            raise HomeAssistantError(str(err)) from err
