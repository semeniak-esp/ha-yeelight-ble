"""Yeelight Bluetooth lamps (Bedside lamp, Candela)."""

from __future__ import annotations

from collections.abc import Callable
import logging

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady

from .const import (
    CANDELA_FEEDBACK_KEEP_CONNECTED,
    CANDELA_FEEDBACK_POLL_INTERVAL,
    CONF_KEEP_CONNECTED,
    CONF_SNIFF,
    CONF_MODEL,
    CONF_POLL_INTERVAL,
    DEFAULT_KEEP_CONNECTED,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
)
from .coordinator import YeelightBleCoordinator
from .device import YeelightBleLamp
from .hcimon import HciMonitor
from .protocol import Model, response_code

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.LIGHT, Platform.SENSOR]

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

    lamp = YeelightBleLamp(ble_device, model)
    keep_default = DEFAULT_KEEP_CONNECTED[model]
    poll_default = DEFAULT_POLL_INTERVAL[model]
    if lamp.write_only and entry.options.get(CONF_SNIFF, True):
        # Must be attached before the first connection so the monitor sees
        # the connection being created.
        if (detach := async_monitor_attach(hass, lamp)) is not None:
            entry.async_on_unload(detach)
            keep_default = CANDELA_FEEDBACK_KEEP_CONNECTED
            poll_default = CANDELA_FEEDBACK_POLL_INTERVAL
    lamp.keep_connected = entry.options.get(CONF_KEEP_CONNECTED, keep_default)
    coordinator = YeelightBleCoordinator(
        hass, entry, lamp, entry.options.get(CONF_POLL_INTERVAL, poll_default)
    )

    out_of_range = False

    @callback
    def _async_update_ble(
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        # Follow the lamp when it is heard by a different adapter or proxy.
        lamp.set_ble_device(service_info.device)
        nonlocal out_of_range
        if out_of_range:
            out_of_range = False
            coordinator.async_update_listeners()

    @callback
    def _async_unavailable(service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        # Without state feedback this is the only sign that the lamp is gone.
        nonlocal out_of_range
        out_of_range = True
        coordinator.async_update_listeners()

    entry.async_on_unload(
        bluetooth.async_register_callback(
            hass,
            _async_update_ble,
            bluetooth.BluetoothCallbackMatcher(address=address, connectable=True),
            bluetooth.BluetoothScanningMode.PASSIVE,
        )
    )

    entry.async_on_unload(
        bluetooth.async_track_unavailable(hass, _async_unavailable, address, connectable=True)
    )

    # Unreachable -> ConfigEntryNotReady (HA retries with backoff).
    # Needs pairing -> ConfigEntryAuthFailed (HA starts the re-pair flow).
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        # The next attempt uses a new lamp object. A connection left open here
        # would block it: the lamp accepts only one.
        await lamp.disconnect()
        raise

    entry.runtime_data = coordinator

    async def _async_stop(event: Event) -> None:
        await lamp.disconnect()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


MONITOR_KEY = "hci_monitor"


@callback
def async_monitor_attach(hass: HomeAssistant, lamp: YeelightBleLamp) -> Callable[[], None] | None:
    """Feed the lamp's replies from the shared HCI monitor (see hcimon.py).

    Returns a detach callback, or None if the monitor cannot be opened.
    """
    data = hass.data.setdefault(DOMAIN, {})
    monitor: HciMonitor | None = data.get(MONITOR_KEY)
    if monitor is None:
        monitor = HciMonitor()
    # An existing monitor may have stopped after a read error: start it again.
    if not monitor.running and not monitor.start(hass.loop):
        _LOGGER.warning(
            "Cannot open the Bluetooth monitor socket (needs the NET_RAW "
            "capability); %s stays write-only without state feedback",
            lamp.name,
        )
        return None
    data[MONITOR_KEY] = monitor

    @callback
    def _on_notification(_address: str, _handle: int, value: bytes) -> None:
        if response_code(value) is not None:
            lamp.feed_notification(value)

    remove = monitor.add_listener(lamp.address, _on_notification)
    lamp.external_notify = True

    def _link_check() -> bool:
        if not monitor.running:
            # Stopped after a read error. It missed this connection being
            # made, but will see the next one.
            monitor.start(hass.loop)
        return monitor.sees(lamp.address)

    lamp.link_check = _link_check

    @callback
    def _detach() -> None:
        remove()
        lamp.external_notify = False
        lamp.link_check = None
        if not monitor.has_listeners:
            monitor.stop()
            data.pop(MONITOR_KEY, None)

    return _detach


async def _async_update_listener(hass: HomeAssistant, entry: YeelightBleConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: YeelightBleConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.lamp.disconnect()
    return unload_ok
