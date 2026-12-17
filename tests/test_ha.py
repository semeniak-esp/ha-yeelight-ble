"""Home Assistant level tests: config flow, setup, light service calls."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from bleak.backends.device import BLEDevice
from homeassistant import config_entries
from homeassistant.const import ATTR_ENTITY_ID, CONF_ADDRESS, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.yeelight_ble import device as dev
from custom_components.yeelight_ble.const import CONF_MODEL, DOMAIN

from .test_device import FakeClient

ADDRESS = "F8:24:41:AA:BB:CC"
BLE = BLEDevice(ADDRESS, "yeelight_ms", None)


def service_info(name="yeelight_ms"):
    info = MagicMock()
    info.name = name
    info.address = ADDRESS
    info.device = BLE
    return info


def bt_patches():
    base = "homeassistant.components.bluetooth"
    return (
        patch(f"{base}.async_discovered_service_info", return_value=[service_info()]),
        patch(f"{base}.async_ble_device_from_address", return_value=BLE),
        patch(f"{base}.async_register_callback", return_value=lambda: None),
        patch(f"{base}.async_address_present", return_value=True),
    )


async def test_user_flow_candela(hass: HomeAssistant, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.yeelight_ble.config_flow.CANDELA_PAIR_WAIT", 0.01)
    p1, p2, p3, p4 = bt_patches()
    pair = AsyncMock()
    with p1, p2, p3, p4, patch.object(dev.YeelightBleLamp, "pair", pair), patch(
        "custom_components.yeelight_ble.async_setup_entry", return_value=True
    ), patch("custom_components.yeelight_ble.async_unload_entry", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ADDRESS: ADDRESS}
        )
        # A pairing task that finishes at once skips the progress screen.
        if result["type"] is FlowResultType.SHOW_PROGRESS:
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(result["flow_id"])
        assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_ADDRESS: ADDRESS, CONF_MODEL: "Candela"}
    pair.assert_awaited_once()


async def test_pair_failure_offers_retry(hass: HomeAssistant) -> None:
    p1, p2, p3, p4 = bt_patches()
    pair = AsyncMock(side_effect=dev.CannotConnectError("x"))
    with p1, p2, p3, p4, patch.object(dev.YeelightBleLamp, "pair", pair):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ADDRESS: ADDRESS}
        )
        if result["type"] is FlowResultType.SHOW_PROGRESS:
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(result["flow_id"])
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "pair_failed"
        assert result["errors"] == {"base": "cannot_connect"}
        assert pair.await_count == 1

        # Submitting the error form pairs again.
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        if result["type"] is FlowResultType.SHOW_PROGRESS:
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(result["flow_id"])
        assert result["step_id"] == "pair_failed"
        assert pair.await_count == 2


async def test_bluetooth_discovery_ignores_unknown(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=service_info("Other")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


async def test_candela_light(hass: HomeAssistant, monkeypatch) -> None:
    clients: list[FakeClient] = []

    async def fake_establish(*_a, **_k):
        clients.append(FakeClient(hang_subscribe=True))
        return clients[-1]

    monkeypatch.setattr(dev, "establish_connection", fake_establish)
    monkeypatch.setattr(dev, "INTER_COMMAND_DELAY", 0)
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=ADDRESS, title="Candela",
        data={CONF_ADDRESS: ADDRESS, CONF_MODEL: "Candela"},
    )
    entry.add_to_hass(hass)
    p1, p2, p3, p4 = bt_patches()
    with p1, p2, p3, p4:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert clients == []  # no connection until a command is sent

        entity_id = "light.candela"
        state = hass.states.get(entity_id)
        assert state is not None and state.attributes["supported_color_modes"] == ["brightness"]

        await hass.services.async_call(
            "light", "turn_on", {ATTR_ENTITY_ID: entity_id, "brightness": 128}, blocking=True
        )
        state = hass.states.get(entity_id)
        assert state.state == STATE_ON
        assert state.attributes["brightness"] == 128
        assert state.attributes.get("assumed_state") is True
        assert [w[:3].hex() for w in clients[0].writes] == ["436702", "434001", "434232"]

        assert state.attributes["effect_list"] == ["Candle"]
        assert state.attributes["effect"] == "off"
        await hass.services.async_call(
            "light", "turn_on", {ATTR_ENTITY_ID: entity_id, "effect": "Candle"}, blocking=True
        )
        assert hass.states.get(entity_id).attributes["effect"] == "Candle"
        assert clients[0].writes[-1][:5].hex() == "434a020101"
        await hass.services.async_call(
            "light", "turn_on", {ATTR_ENTITY_ID: entity_id, "effect": "off"}, blocking=True
        )
        assert hass.states.get(entity_id).attributes["effect"] == "off"
        assert clients[0].writes[-1][:2].hex() == "4342"

        await hass.services.async_call(
            "light", "turn_off", {ATTR_ENTITY_ID: entity_id}, blocking=True
        )
        assert hass.states.get(entity_id).state == "off"
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_candela_with_monitor_feedback(hass: HomeAssistant, monkeypatch, no_hci_monitor) -> None:
    """Monitor available: real state, manual changes on the lamp show up in HA."""
    from custom_components.yeelight_ble.const import DOMAIN as D

    from .hci_frames import le_connection_complete, notification

    no_hci_monitor.return_value = True
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=ADDRESS, title="Candela",
        data={CONF_ADDRESS: ADDRESS, CONF_MODEL: "Candela"},
    )
    entry.add_to_hass(hass)

    def monitor():
        return hass.data[D]["hci_monitor"]

    class Lamp(FakeClient):
        def __init__(self):
            super().__init__(hang_subscribe=True)
            monitor().handle_frame(le_connection_complete(0x40, ADDRESS))

        async def write_gatt_char(self, _uuid, data, *args, **kwargs):
            self.writes.append(bytes(data))
            if data[1] == 0x44:  # get state -> lamp replies on, 70 %, steady
                monitor().handle_frame(
                    notification(0x40, bytes.fromhex("434501460207080000000000000000000000"))
                )

    clients: list = []

    async def fake_establish(*_a, **_k):
        clients.append(Lamp())
        return clients[-1]

    monkeypatch.setattr(dev, "establish_connection", fake_establish)
    monkeypatch.setattr(dev, "INTER_COMMAND_DELAY", 0)
    p1, p2, p3, p4 = bt_patches()
    with p1, p2, p3, p4:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        state = hass.states.get("light.candela")
        assert state.state == STATE_ON
        assert state.attributes["brightness"] == round(70 * 255 / 100)
        assert state.attributes.get("assumed_state") is None
        assert not clients[0].subscribed

        # Someone turns the lamp off by hand: the lamp pushes its new state.
        monitor().handle_frame(
            notification(0x40, bytes.fromhex("434502460207080000000000000000000000"))
        )
        await hass.async_block_till_done()
        assert hass.states.get("light.candela").state == "off"

        assert await hass.config_entries.async_unload(entry.entry_id)
        assert "hci_monitor" not in hass.data.get(D, {})  # stopped with the last lamp
