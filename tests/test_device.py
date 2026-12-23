"""Connection logic tests with a fake Bluetooth client."""

from __future__ import annotations

import asyncio
import time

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
        await asyncio.sleep(0)  # a real write lets other tasks run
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


async def test_plain_turn_on_always_sends_power(connect):
    # The lamp may have been switched off by hand without HA seeing it.
    clients = connect(lambda: FakeClient(hang_subscribe=True))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    await lamp.set_state(on=True)
    count = len(clients[0].writes)
    await lamp.set_state(on=True)
    assert [w[:3].hex() for w in clients[0].writes[count:]] == ["434001"]
    # Write-only: state not trusted, so a brightness change also sends power.
    count = len(clients[0].writes)
    await lamp.set_state(on=True, brightness=40)
    assert [w[:3].hex() for w in clients[0].writes[count:]] == ["434001", "434228"]


async def test_brightness_on_live_lamp_skips_power(connect):
    clients = connect(lambda: FakeClient(pair_reply=[p.PairStatus.SUCCESS]))
    lamp = dev.YeelightBleLamp(ble("XMCTD_1"), p.Model.BEDSIDE)
    await lamp.set_state(on=True)
    count = len(clients[0].writes)
    await lamp.set_state(on=True, brightness=40)
    assert [w[:3].hex() for w in clients[0].writes[count:]] == ["434228"]


async def test_quick_commands_build_on_each_other(connect):
    clients = connect(lambda: FakeClient(pair_reply=[p.PairStatus.SUCCESS]))
    lamp = dev.YeelightBleLamp(ble("XMCTD_1"), p.Model.BEDSIDE)
    await lamp.set_state(on=True, brightness=80)
    await asyncio.gather(
        lamp.set_state(on=True, brightness=30),
        lamp.set_state(on=True, rgb=(255, 0, 0)),
    )
    colour = clients[0].writes[-1]
    assert colour[1] == p.Cmd.COLOR and colour[6] == 30  # keeps the new brightness
    assert lamp.state.brightness == 30 and lamp.state.rgb == (255, 0, 0)


async def test_disconnect_between_packets_reconnects(connect):
    ref: list = []

    class DropsAfterFirstWrite(FakeClient):
        async def write_gatt_char(self, uuid, data, *args, **kwargs):
            await super().write_gatt_char(uuid, data, *args, **kwargs)
            if len(clients) == 1 and data[1] == p.Cmd.POWER:
                self.is_connected = False
                ref[0]._on_disconnect(self)  # clears the lamp's client mid-send

    clients = connect(lambda: DropsAfterFirstWrite(hang_subscribe=True))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    await lamp.set_state(on=True, brightness=30)
    assert len(clients) == 2
    assert [w[:3].hex() for w in clients[1].writes] == ["436702", "434001", "43421e"]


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

    # The lamp reports the flicker itself (mode 3) and its end (mode 2).
    lamp.feed_notification(bytes.fromhex("434501140307080000000000000000000000"))
    assert lamp.state.flicker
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


class SilentCandela(SniffedCandela):
    """Answers pairing (if asked to) but never the state request."""

    async def write_gatt_char(self, _uuid, data, *args, **kwargs):
        if data[1] == p.Cmd.GET_STATE:
            self.writes.append(bytes(data))
            return
        await super().write_gatt_char(_uuid, data, *args, **kwargs)


async def test_unanswered_state_request_is_an_error(connect):
    ref: list = []
    connect(lambda: SilentCandela(ref, [p.PairStatus.REQUEST]))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    lamp.link_check = lambda: True
    # The coordinator counts these and marks the lamp unavailable after a few.
    with pytest.raises(dev.NoResponseError):
        await lamp.update()


async def test_connection_through_proxy_is_write_only(connect):
    # Monitor running, but the link goes through a remote proxy it cannot see.
    ref: list = []
    clients = connect(lambda: SilentCandela(ref, []))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    lamp.link_check = lambda: False
    lamp.keep_connected = True
    assert await lamp.update() is None  # no error, no waiting for replies
    assert not lamp.live_feedback
    # Staying connected would only hold a proxy slot: closed when idle.
    assert lamp._idle_timer is not None
    lamp._cancel_idle_timer()
    writes = len(clients[0].writes)
    await lamp.update()  # no more polling through the proxy
    assert len(clients[0].writes) == writes
    await lamp.set_state(on=True, brightness=30)
    assert [w[:3].hex() for w in clients[0].writes][-2:] == ["434001", "43421e"]
    lamp._cancel_idle_timer()  # no proxy slot kept: idle timer pending


async def test_no_pairing_answer_falls_back_to_write_only(connect):
    ref: list = []
    connect(lambda: SilentCandela(ref, []))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    lamp.link_check = lambda: True
    await lamp.pair(timeout=0.3)  # no answer at all: not an error
    assert await lamp.update() is None  # and no state request errors either
    lamp._cancel_idle_timer()  # no proxy slot kept: idle timer pending


async def test_local_link_without_any_reply_does_not_fail_setup(connect):
    # The monitor sees the link, but no reply ever arrives (e.g. the setup
    # lamp object is new, so the pairing fallback is not remembered).
    ref: list = []
    connect(lambda: SilentCandela(ref, []))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    lamp.link_check = lambda: True
    assert await lamp.update() is None  # write-only instead of NoResponseError
    assert not lamp.live_feedback
    lamp._cancel_idle_timer()  # no proxy slot kept: idle timer pending


async def test_unanswered_battery_request_is_repeated(connect):
    ref: list = []
    clients = connect(lambda: SniffedCandela(ref, [p.PairStatus.REQUEST]))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    lamp.link_check = lambda: True
    await lamp.update()
    await lamp.update()  # the lamp never answered: asked again
    assert [w[:2].hex() for w in clients[0].writes].count("43a0") == 2
    lamp.feed_notification(bytes.fromhex("43a103640870080200000000000000000000"))
    await lamp.update()  # answered: not asked for the next 5 minutes
    assert [w[:2].hex() for w in clients[0].writes].count("43a0") == 2


async def test_link_is_rechecked_after_a_while(connect):
    ref: list = []
    local = False
    # Through a proxy the monitor reads nothing: a silent lamp.
    clients = connect(
        lambda: SniffedCandela(ref, [p.PairStatus.REQUEST]) if local else SilentCandela(ref, [])
    )
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    lamp.link_check = lambda: local
    await lamp.update()  # through a proxy: write-only
    assert not lamp.live_feedback
    await lamp.disconnect()
    await lamp.update()  # too soon: no new connection
    assert len(clients) == 1
    local = True  # the lamp is now reached through the local adapter
    lamp._link_lost_at -= dev.LINK_RECHECK_INTERVAL + 1
    state = await lamp.update()
    assert len(clients) == 2 and lamp.live_feedback
    assert state.is_on and state.brightness == 20
    lamp._cancel_idle_timer()


async def test_silent_connection_is_replaced(connect):
    # Connected but not answering: the next poll must not reuse that link.
    ref: list = []
    clients = connect(lambda: SilentCandela(ref, [p.PairStatus.REQUEST]))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    lamp.link_check = lambda: True
    for count in (1, 2):
        with pytest.raises(dev.NoResponseError):
            await lamp.update()
        assert len(clients) == count and not clients[-1].is_connected


async def test_battery_is_read_right_after_boot(connect, monkeypatch):
    ref: list = []
    clients = connect(lambda: SniffedCandela(ref, [p.PairStatus.REQUEST]))
    real, start = time.monotonic, time.monotonic()
    monkeypatch.setattr(dev.time, "monotonic", lambda: real() - start + 60)  # up for 1 min
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    await lamp.update()
    assert any(w[1] == p.Cmd.GET_BATTERY for w in clients[0].writes)


async def test_failed_link_recheck_waits_for_the_next_interval(connect, monkeypatch):
    ref: list = []
    connect(lambda: SilentCandela(ref, []))
    lamp = dev.YeelightBleLamp(ble("yeelight_ms"), p.Model.CANDELA)
    ref.append(lamp)
    lamp.external_notify = True
    lamp.link_check = lambda: False
    await lamp.update()
    await lamp.disconnect()
    attempts = []

    async def unreachable(*_a, **_k):
        attempts.append(1)
        raise BleakError("out of range")

    monkeypatch.setattr(dev, "establish_connection", unreachable)
    lamp._link_lost_at -= dev.LINK_RECHECK_INTERVAL + 1
    with pytest.raises(dev.CannotConnectError):
        await lamp.update()
    await lamp.update()
    assert len(attempts) == 1 and not lamp.live_feedback
