"""Connection logic tests with a fake Bluetooth client."""

from __future__ import annotations

import asyncio
import dataclasses

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
import pytest

from custom_components.yeelight_ble import device as dev
from custom_components.yeelight_ble import protocol as p


class FakeClient:
    """Imitates a lamp. `pair_reply` is sent as a notification after the pair write."""

    def __init__(self, pair_reply: list[int] | None = None, hang_subscribe: bool = False):
        self.is_connected = True
        self.writes: list[bytes] = []
        self.subscribed = False
        self.hang_subscribe = hang_subscribe
        self.pair_reply = pair_reply or []
        self.handler = None
        self.fail_next_write = False

    async def start_notify(self, _uuid, handler):
        if self.hang_subscribe:  # what the Candela does
            raise AssertionError("must never subscribe to a write-only lamp")
        self.subscribed = True
        self.handler = handler

    async def write_gatt_char(self, _uuid, data, *args, **kwargs):
        if self.fail_next_write:
            self.fail_next_write = False
            raise BleakError("link lost")
        self.writes.append(bytes(data))
        if data[1] == p.Cmd.PAIR and self.handler:
            for status in self.pair_reply:
                loop = asyncio.get_running_loop()
                loop.call_soon(self.handler, None, bytearray([0x43, 0x63, status] + [0] * 15))
        if data[1] == p.Cmd.GET_STATE and self.handler:
            asyncio.get_running_loop().call_soon(
                self.handler, None, bytearray.fromhex("434501020000000032078f15000000000000")
            )

    async def disconnect(self):
        self.is_connected = False


@pytest.fixture
def connect(monkeypatch):
    clients: list[FakeClient] = []

    def install(factory):
        async def fake_establish(*_args, **_kwargs):
            client = factory()
            clients.append(client)
            return client

        monkeypatch.setattr(dev, "establish_connection", fake_establish)
        monkeypatch.setattr(dev, "PAIR_RESPONSE_TIMEOUT", 0.2)
        monkeypatch.setattr(dev, "STATE_RESPONSE_TIMEOUT", 0.2)
        monkeypatch.setattr(dev, "INTER_COMMAND_DELAY", 0)
        monkeypatch.setattr(dev, "TRANSITION_QUIET_TIME", 0)
        return clients

    return install


def ble(name):
    return BLEDevice("F8:24:41:AA:BB:CC", name, None)


async def test_candela_is_write_only(connect):
    clients = connect(lambda: FakeClient(hang_subscribe=True))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    assert lamp.write_only
    await lamp.set_state(on=True, brightness=30)
    assert [w[:3].hex() for w in clients[0].writes] == ["436702", "434001", "43421e"]
    assert lamp.state.is_on and lamp.state.brightness == 30
    assert await lamp.update() is lamp.state  # never polls
    assert len(clients[0].writes) == 3


async def test_bedside_pairs_and_reads_state(connect):
    clients = connect(lambda: FakeClient(pair_reply=[p.PairStatus.ALREADY_PAIRED]))
    lamp = dev.YeelightBleLamp(ble("XMCTD_1"), p.Model.BEDSIDE)
    state = await lamp.update()
    assert clients[0].subscribed
    assert state.is_on and state.brightness == 50 and state.kelvin == 1935


async def test_bedside_needs_button(connect):
    connect(lambda: FakeClient(pair_reply=[p.PairStatus.REQUEST]))
    lamp = dev.YeelightBleLamp(ble("XMCTD_1"), p.Model.BEDSIDE)
    with pytest.raises(dev.NotPairedError):
        await lamp.update()


async def test_bedside_interactive_pairing(connect):
    connect(lambda: FakeClient(pair_reply=[p.PairStatus.REQUEST, p.PairStatus.SUCCESS]))
    lamp = dev.YeelightBleLamp(ble("XMCTD_1"), p.Model.BEDSIDE)
    await lamp.pair(timeout=1)


async def test_bedside_refused(connect):
    connect(lambda: FakeClient(pair_reply=[p.PairStatus.FAILED]))
    lamp = dev.YeelightBleLamp(ble("XMCTD_1"), p.Model.BEDSIDE)
    with pytest.raises(dev.PairingFailedError):
        await lamp.pair(timeout=1)


async def test_write_retries_after_link_loss(connect):
    first = FakeClient()
    clients = connect(lambda: first if not clients else FakeClient())
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    await lamp.set_state(on=True)
    first.fail_next_write = True
    await lamp.set_state(on=False)
    assert len(clients) == 2
    assert clients[1].writes[-1][:3].hex() == "434002"


async def test_stale_state_after_command_is_ignored(connect):
    connect(lambda: FakeClient(pair_reply=[p.PairStatus.SUCCESS]))
    lamp = dev.YeelightBleLamp(ble("XMCTD_1"), p.Model.BEDSIDE)
    await lamp.set_state(on=False)
    lamp._on_notify(None, bytearray.fromhex("434501020000000032078f15000000000000"))
    assert lamp.state.is_on is False


async def test_candela_flicker_start_and_stop(connect):
    clients = connect(lambda: FakeClient(hang_subscribe=True))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    await lamp.set_state(on=True, flicker=True)
    assert [w[:5].hex() for w in clients[0].writes][-2:] == ["4340010000", "434a020101"]
    assert lamp.state.flicker
    # Stopping = a brightness write at the current level.
    await lamp.set_state(on=True, flicker=False)
    assert clients[0].writes[-1][:3].hex() == "434264"
    assert not lamp.state.flicker
    # Brightness change while flickering ends the effect (lamp behaviour).
    await lamp.set_state(on=True, flicker=True)
    await lamp.set_state(on=True, brightness=20)
    assert not lamp.state.flicker
    # Brightness + effect together: brightness first, then flicker.
    await lamp.set_state(on=True, brightness=40, flicker=True)
    assert [w[:3].hex() for w in clients[0].writes[-2:]] == ["434228", "434a02"]
    assert lamp.state.flicker and lamp.state.brightness == 40
    await lamp.set_state(on=False)
    assert not lamp.state.flicker


class SniffedCandela(FakeClient):
    """A Candela whose replies reach the lamp object via feed_notification."""

    def __init__(self, lamp_ref: list, pair_replies: list[int]):
        super().__init__(hang_subscribe=True)
        self.lamp_ref = lamp_ref
        self.pair_replies = pair_replies

    async def write_gatt_char(self, _uuid, data, *args, **kwargs):
        self.writes.append(bytes(data))
        loop = asyncio.get_running_loop()
        lamp = self.lamp_ref[0]
        if data[1] == p.Cmd.PAIR:
            for i, status in enumerate(self.pair_replies):
                loop.call_later(0.01 * (i + 1), lamp.feed_notification,
                                bytes([0x43, 0x63, status]) + bytes(15))
        if data[1] == p.Cmd.GET_STATE:
            loop.call_soon(lamp.feed_notification, bytes.fromhex("434501140207080000000000000000000000"))


async def test_candela_with_sniffed_replies(connect):
    ref: list = []
    clients = connect(lambda: SniffedCandela(ref, [p.PairStatus.REQUEST, p.PairStatus.SUCCESS]))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    assert lamp.has_feedback and not lamp.feedback_seen
    await lamp.pair(timeout=2)  # returns on SUCCESS, well before the timeout
    assert lamp.feedback_seen
    state = await lamp.update()
    assert state.is_on and state.brightness == 20 and not state.flicker
    assert not clients[0].subscribed

    # Flicker set from HA survives a report with the same brightness...
    lamp.state = dataclasses.replace(lamp.state, flicker=True)
    lamp.feed_notification(bytes.fromhex("434501140207080000000000000000000000"))
    assert lamp.state.flicker
    # ...and ends when the lamp reports a brightness change (rotated by hand).
    lamp.feed_notification(bytes.fromhex("434501320207080000000000000000000000"))
    assert not lamp.state.flicker and lamp.state.brightness == 50


async def test_candela_sniffed_pairing_refused(connect):
    ref: list = []
    connect(lambda: SniffedCandela(ref, [p.PairStatus.REQUEST, p.PairStatus.FAILED]))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    with pytest.raises(dev.PairingFailedError):
        await lamp.pair(timeout=2)
