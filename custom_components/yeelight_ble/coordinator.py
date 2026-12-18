"""Data update coordinator for a Yeelight Bluetooth lamp."""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, MAX_FAILED_POLLS
from .device import NotPairedError, PairingFailedError, YeelightBleLamp, YeelightError
from .protocol import LampState

_LOGGER = logging.getLogger(__name__)


class YeelightBleCoordinator(DataUpdateCoordinator[LampState | None]):
    """Polls the lamp and receives pushed state."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        lamp: YeelightBleLamp,
        poll_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {lamp.address}",
            # 0 = no polling (write-only lamps cannot report state).
            update_interval=timedelta(seconds=poll_interval) if poll_interval else None,
            always_update=False,
        )
        self.lamp = lamp
        self._failed_polls = 0
        self._sw_version: str | None = None
        lamp.register_callback(self._on_lamp_state)

    @callback
    def _on_lamp_state(self) -> None:
        self._failed_polls = 0
        self._update_sw_version()
        self.async_set_updated_data(self.lamp.state)

    @callback
    def _update_sw_version(self) -> None:
        """Put the firmware version into the device registry once it is known."""
        version = self.lamp.version
        if version is None or version.firmware == self._sw_version:
            return
        registry = dr.async_get(self.hass)
        device = next(
            (
                d
                for d in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id)
                if (DOMAIN, self.lamp.address) in d.identifiers
            ),
            None,
        )
        if device is None:  # entities not added yet; retried on the next update
            return
        self._sw_version = version.firmware
        registry.async_update_device(device.id, sw_version=version.firmware)

    async def _async_update_data(self) -> LampState | None:
        try:
            state = await self.lamp.update()
        except (NotPairedError, PairingFailedError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except YeelightError as err:
            self._failed_polls += 1
            # Bluetooth is lossy; one missed poll should not flap the entity.
            if self._failed_polls < MAX_FAILED_POLLS and self.data is not None:
                _LOGGER.debug("Poll %s failed, keeping last state: %s", self._failed_polls, err)
                return self.data
            raise UpdateFailed(str(err)) from err
        self._failed_polls = 0
        self._update_sw_version()
        return state
