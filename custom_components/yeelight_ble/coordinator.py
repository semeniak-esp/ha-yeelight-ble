"""Data update coordinator for a Yeelight Bluetooth lamp."""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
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
        lamp.register_callback(self._on_lamp_state)

    @callback
    def _on_lamp_state(self) -> None:
        self._failed_polls = 0
        self.async_set_updated_data(self.lamp.state)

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
        return state
