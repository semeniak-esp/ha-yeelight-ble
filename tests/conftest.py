"""Fixtures."""

from unittest.mock import patch

import pytest

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def no_hci_monitor():
    """Tests must not open the real Bluetooth monitor socket (default: unavailable)."""
    with patch("custom_components.yeelight_ble.hcimon.HciMonitor.start", return_value=False) as start:
        yield start


@pytest.fixture(autouse=True)
def track_unavailable():
    """No Bluetooth manager in the tests; call_args[0][1] is our callback."""
    with patch(
        "homeassistant.components.bluetooth.async_track_unavailable", return_value=lambda: None
    ) as track:
        yield track
