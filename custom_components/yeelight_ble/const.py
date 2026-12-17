"""Constants for the Yeelight Bluetooth integration."""

from __future__ import annotations

from .protocol import Model

DOMAIN = "yeelight_ble"

CONF_MODEL = "model"
CONF_POLL_INTERVAL = "poll_interval"
CONF_KEEP_CONNECTED = "keep_connected"

PAIR_TIMEOUT = 60.0
# The Candela cannot confirm pairing: time given to press its button.
CANDELA_PAIR_WAIT = 20.0

# The Candela cannot report state, so it is never polled.
DEFAULT_POLL_INTERVAL: dict[Model, int] = {Model.BEDSIDE: 60, Model.CANDELA: 0}
DEFAULT_KEEP_CONNECTED: dict[Model, bool] = {Model.BEDSIDE: True, Model.CANDELA: False}

# Consecutive failed polls before the light is shown as unavailable.
MAX_FAILED_POLLS = 3
