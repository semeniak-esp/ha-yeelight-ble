"""Yeelight Bluetooth lamps (Bedside lamp, Candela)."""

from __future__ import annotations

import logging

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady

from .const import (
    CONF_KEEP_CONNECTED,
    CONF_MODEL,
    CONF_POLL_INTERVAL,
    DEFAULT_KEEP_CONNECTED,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
)
from .coordinator import YeelightBleCoordinator
from .device import YeelightBleLamp
from .protocol import Model

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.LIGHT]

type YeelightBleConfigEntry = ConfigEntry[YeelightBleCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: YeelightBleConfigEntry) -> bool:
    """Set up a lamp from a config entry."""
    address: str = entry.data[CONF_ADDRESS]
    model = Model(entry.data[CONF_MODEL])

    ble_device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="not_found",
            translation_placeholders={"address": address},
        )

    lamp = YeelightBleLamp(
        ble_device,
        model,
        keep_connected=entry.options.get(CONF_KEEP_CONNECTED, DEFAULT_KEEP_CONNECTED[model]),
    )
    coordinator = YeelightBleCoordinator(
        hass,
        entry,
        lamp,
        entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL[model]),
    )

    @callback
    def _async_update_ble(
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        # Follow the lamp when it is heard by a different adapter or proxy.
        lamp.set_ble_device(service_info.device)

    entry.async_on_unload(
        bluetooth.async_register_callback(
            hass,
            _async_update_ble,
            bluetooth.BluetoothCallbackMatcher(address=address, connectable=True),
            bluetooth.BluetoothScanningMode.PASSIVE,
        )
    )

    # Unreachable -> ConfigEntryNotReady (HA retries with backoff).
    # Needs pairing -> ConfigEntryAuthFailed (HA starts the re-pair flow).
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator

    async def _async_stop(event: Event) -> None:
        await lamp.disconnect()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: YeelightBleConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: YeelightBleConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.lamp.disconnect()
    return unload_ok
