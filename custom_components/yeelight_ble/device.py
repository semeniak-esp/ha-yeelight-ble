"""Bluetooth connection handling for a single Yeelight lamp.

Design notes (the reasons this exists rather than a thin wrapper):

* Every GATT operation goes through one asyncio.Lock, so a poll can never
  interleave with a command and two commands never race on a reconnect.
* The Candela is driven write-only. Its firmware never acknowledges the
  write that enables notifications; BlueZ and ESPHome proxies then queue every
  further write behind it and drop the link after the 30 s ATT timeout
  (verified on a real lamp). Without the subscription the link is stable and
  commands work, but the lamp cannot report state, so it is tracked
  optimistically.
* The Bedside subscribes first, then pairs, and reads the pairing result.
* A failed write reconnects and retries once.
* State pushed by the lamp right after a command that contradicts the command
  (a stale answer to an earlier poll) is ignored for a short grace period.
* No state poll is sent while the lamp is still fading to a new value: the
  lamp aborts its transition when it receives any packet.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import contextlib
import logging
import time

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

from . import protocol as p

_LOGGER = logging.getLogger(__name__)

COMMAND_TIMEOUT = 10.0
PAIR_RESPONSE_TIMEOUT = 4.0
STATE_RESPONSE_TIMEOUT = 3.0
INTER_COMMAND_DELAY = 0.15
STALE_STATE_GRACE = 2.0
TRANSITION_QUIET_TIME = 3.0
# Candela battery: read with a state poll at most this often (seconds).
BATTERY_INTERVAL = 300
IDLE_DISCONNECT_DELAY = 20.0
# Candela whose replies could not be read (remote proxy): how often a poll
# connects again to check whether it is now reached through a local adapter.
LINK_RECHECK_INTERVAL = 900.0


class YeelightError(Exception):
    """Base error."""


class NotPairedError(YeelightError):
    """The lamp wants the user to confirm pairing on the device."""


class PairingFailedError(YeelightError):
    """The lamp refused pairing."""


class CannotConnectError(YeelightError):
    """Bluetooth connection could not be established or was lost."""


class NoResponseError(YeelightError):
    """The lamp took the command but its reply never arrived."""


class YeelightBleLamp:
    """A Yeelight Bluetooth lamp (Bedside or Candela)."""

    def __init__(
        self,
        ble_device: BLEDevice,
        model: p.Model,
        *,
        keep_connected: bool = True,
        write_only: bool | None = None,
    ) -> None:
        self._ble_device = ble_device
        self.model = model
        self.keep_connected = keep_connected
        # Candela: no notifications (see module docstring).
        self.write_only = model is p.Model.CANDELA if write_only is None else write_only
        # Replies delivered from outside (HCI monitor sniffing, see hcimon.py)
        # instead of a GATT subscription. Set by the integration.
        self.external_notify = False
        # True once a reply actually arrived (e.g. not via a remote proxy,
        # which the local monitor cannot see).
        self.feedback_seen = False
        # Set with external_notify: True if the monitor sees a Bluetooth link
        # to this lamp, i.e. the current connection runs through a local
        # adapter. A connection through an ESPHome proxy is invisible to it.
        self.link_check: Callable[[], bool] | None = None
        # Whether replies can reach us on the current connection, and
        # whether any actually arrived on it.
        self._link_local = True
        self._replied_on_link = False
        self._link_lost_at = 0.0

        self.state: p.LampState | None = None
        self.version: p.VersionInfo | p.TextVersion | None = None
        self.battery: p.BatteryInfo | None = None
        # -inf = never. Not 0: monotonic() starts near 0 when the machine boots.
        self._battery_read_at = float("-inf")
        # Last few battery values b: single readings sometimes dip.
        self._battery_values: deque[int] = deque(maxlen=3)

        self._client: BleakClientWithServiceCache | None = None
        self._lock = asyncio.Lock()
        self._notify_active = False
        self._expected_disconnect = False
        self._callbacks: list[Callable[[], None]] = []

        self._pair_status: int | None = None
        self._pair_event = asyncio.Event()
        self._state_event = asyncio.Event()

        self._last_command = float("-inf")
        self._expected_power: bool | None = None
        self._idle_timer: asyncio.TimerHandle | None = None

    # ------------------------------------------------------------------ basics

    @property
    def address(self) -> str:
        return self._ble_device.address

    @property
    def name(self) -> str:
        return self._ble_device.name or self.address

    @property
    def has_feedback(self) -> bool:
        """True when the lamp's replies (state, pairing) reach us."""
        return not self.write_only or self.external_notify

    @property
    def battery_level(self) -> int | None:
        """Candela charge level in %, from the median of the last readings.

        None while charging: value b then reads the charging voltage.
        """
        if not self._battery_values or self.battery is None or self.battery.charging is not False:
            return None
        values = sorted(self._battery_values)
        return p.candela_battery_level(values[len(values) // 2])

    @property
    def live_feedback(self) -> bool:
        """True when the lamp's state is read back on its current connection.

        Unlike has_feedback (what the setup allows), this is False for a
        Candela whose last connection went through a remote proxy, or whose
        replies never arrived.
        """
        return not self.write_only or (self.external_notify and self._link_local)

    def _mark_link_unreadable(self) -> None:
        was_local, self._link_local = self._link_local, False
        self._link_lost_at = time.monotonic()
        if was_local:
            # Availability and assumed state depend on this, and the lamp
            # state itself may be unchanged: tell the listeners.
            self._fire_callbacks()

    @property
    def _replies_expected(self) -> bool:
        """True when replies can arrive on the current connection."""
        return self._notify_active or (self.external_notify and self._link_local)

    def feed_notification(self, data: bytes) -> None:
        """Handle a reply received outside the GATT client (HCI monitor)."""
        self.feedback_seen = True
        self._link_local = True
        self._on_notify(None, bytearray(data))

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    def set_ble_device(self, ble_device: BLEDevice) -> None:
        """Use the most recent BLEDevice (it can move between adapters/proxies)."""
        self._ble_device = ble_device

    def register_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Call `callback` whenever the state changes. Returns an unsubscribe."""
        self._callbacks.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._callbacks.remove(callback)

        return _remove

    def _fire_callbacks(self) -> None:
        for callback in list(self._callbacks):
            try:
                callback()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error in state callback")

    # -------------------------------------------------------------- connection

    def _on_disconnect(self, client: BleakClientWithServiceCache) -> None:
        if client is not self._client:
            return
        if self._expected_disconnect:
            _LOGGER.debug("%s: disconnected", self.name)
        else:
            # The Candela drops idle connections on its own, this is normal.
            _LOGGER.debug("%s: lamp closed the connection", self.name)
        self._client = None
        self._notify_active = False
        if not self.live_feedback:
            self._fire_callbacks()  # availability also depends on the connection

    async def _connect(self, *, interactive_pair_timeout: float = 0.0) -> None:
        """Connect and pair. Caller must hold the lock."""
        if self.is_connected:
            return
        self._cancel_idle_timer()
        _LOGGER.debug("%s: connecting", self.name)
        self._expected_disconnect = False
        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                self._ble_device,
                self.name,
                disconnected_callback=self._on_disconnect,
                ble_device_callback=lambda: self._ble_device,
                max_attempts=3,
            )
        except (TimeoutError, BleakError) as err:
            raise CannotConnectError(f"Could not connect to {self.name}: {err}") from err

        self._client = client
        self._notify_active = False
        self._replied_on_link = False
        if self.external_notify:
            if self.link_check is not None and not self.link_check():
                self._mark_link_unreadable()
            else:
                self._link_local = True
            if not self._link_local:
                _LOGGER.debug(
                    "%s: connected through a remote adapter or proxy; its replies "
                    "cannot be read, write-only on this connection",
                    self.name,
                )
        try:
            await self._handshake(interactive_pair_timeout)
        except YeelightError:
            await self._disconnect()
            raise
        except (TimeoutError, BleakError) as err:
            await self._disconnect()
            raise CannotConnectError(f"Handshake with {self.name} failed: {err}") from err

    async def _start_notify(self) -> None:
        if self._client is None:
            raise BleakError("Not connected")
        if self._notify_active:
            return
        try:
            await self._client.start_notify(p.NOTIFY_CHAR_UUID, self._on_notify)
        except BleakError as err:
            _LOGGER.debug("%s: notification subscribe failed: %s", self.name, err)
            return
        self._notify_active = True

    async def _handshake(self, interactive_pair_timeout: float) -> None:
        if self.write_only:
            await self._handshake_write_only(interactive_pair_timeout)
            return

        # Subscribe first so we can read the pairing answer.
        await self._start_notify()
        if not self._notify_active:
            raise CannotConnectError(f"{self.name} did not accept the notification subscription")

        self._pair_status = None
        self._pair_event.clear()
        await self._write(p.pair())

        status = await self._wait_pair(PAIR_RESPONSE_TIMEOUT)

        if status == p.PairStatus.REQUEST:
            if interactive_pair_timeout <= 0:
                raise NotPairedError(
                    f"{self.name} asks to be paired: press the button on the lamp "
                    "while it is pulsing (re-configure the integration to retry)"
                )
            _LOGGER.info("%s: waiting for the pairing button to be pressed", self.name)
            status = await self._wait_pair(interactive_pair_timeout, skip=p.PairStatus.REQUEST)
            if status is None or status == p.PairStatus.REQUEST:
                raise NotPairedError(f"Pairing button of {self.name} was not pressed in time")

        if status in (p.PairStatus.SUCCESS, p.PairStatus.ALREADY_PAIRED):
            _LOGGER.debug("%s: paired (status %#x)", self.name, status)
        elif status is None:
            _LOGGER.debug("%s: no pairing answer, assuming paired", self.name)
        else:
            raise PairingFailedError(
                f"{self.name} refused pairing (status {status:#x}). Reset the lamp "
                "and add it again"
            )

        if self.version is None:
            await self._write(p.get_version())

    async def _handshake_write_only(self, interactive_pair_timeout: float) -> None:
        """Candela: never subscribe. Replies, if any, arrive via external_notify.

        Seen on a real Candela: it answers the pair request with 01 (request)
        even when already paired and accepts commands anyway; 02 (success)
        follows once its button is pressed or it is touched.
        """
        self._pair_status = None
        self._pair_event.clear()
        await self._write(p.pair())
        if interactive_pair_timeout <= 0:
            await asyncio.sleep(0.3)
            return
        if not self._replies_expected:
            # No way to know: give the user time to press the button.
            await asyncio.sleep(interactive_pair_timeout)
            return
        status = await self._wait_pair(interactive_pair_timeout, skip=p.PairStatus.REQUEST)
        if status in (p.PairStatus.FAILED, p.PairStatus.UNKNOWN, p.PairStatus.DISCONNECTING):
            raise PairingFailedError(f"{self.name} refused pairing (status {status:#x})")
        if status is None:
            # Not even the "press the button" answer: replies do not reach us
            # on this connection. Commands still work.
            _LOGGER.warning(
                "%s: no answer to the pairing request; its replies cannot be read "
                "on this connection, so it is treated as write-only",
                self.name,
            )
            self._mark_link_unreadable()
            return
        # 01 (request) alone is fine: the Candela also sends it when already
        # paired, and then accepts commands.
        _LOGGER.debug("%s: pairing answer %s", self.name, status)

    async def _wait_pair(self, timeout: float, skip: int | None = None) -> int | None:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._pair_status
            try:
                async with asyncio.timeout(remaining):
                    await self._pair_event.wait()
            except TimeoutError:
                return self._pair_status
            self._pair_event.clear()
            if skip is None or self._pair_status != skip:
                return self._pair_status

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        self._notify_active = False
        if client is None:
            return
        self._expected_disconnect = True
        with contextlib.suppress(BleakError, asyncio.TimeoutError):
            await client.disconnect()

    async def disconnect(self) -> None:
        """Close the connection."""
        self._cancel_idle_timer()
        async with self._lock:
            await self._disconnect()

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _schedule_idle_disconnect(self) -> None:
        # A connection whose replies cannot be read (remote proxy) gains
        # nothing from staying open, and would hold one of the proxy's slots.
        if self.keep_connected and not (self.external_notify and not self._link_local):
            return
        self._cancel_idle_timer()
        loop = asyncio.get_running_loop()
        self._idle_timer = loop.call_later(
            IDLE_DISCONNECT_DELAY,
            lambda: loop.create_task(self.disconnect()),
        )

    # ------------------------------------------------------------ low level io

    async def _write(self, packet: bytes) -> None:
        client = self._client
        if client is None:
            # The lamp dropped the link (e.g. between two packets); _send
            # reconnects and retries on BleakError.
            raise BleakError("Not connected")
        _LOGGER.debug("%s: -> %s", self.name, packet.hex())
        async with asyncio.timeout(COMMAND_TIMEOUT):
            await client.write_gatt_char(p.CONTROL_CHAR_UUID, packet)

    async def _send(self, packets: list[bytes]) -> None:
        """Connect if needed and write packets, retrying once after reconnect."""
        for attempt in (1, 2):
            await self._connect()
            try:
                for index, packet in enumerate(packets):
                    if index:
                        await asyncio.sleep(INTER_COMMAND_DELAY)
                    await self._write(packet)
                return
            except (BleakError, TimeoutError) as err:
                _LOGGER.debug("%s: write failed (attempt %s): %s", self.name, attempt, err)
                await self._disconnect()
                if attempt == 2:
                    raise CannotConnectError(f"Writing to {self.name} failed: {err}") from err

    # ------------------------------------------------------------- notify path

    def _on_notify(self, _sender: object, data: bytearray) -> None:
        _LOGGER.debug("%s: <- %s", self.name, data.hex())
        self._replied_on_link = True
        code = p.response_code(data)
        if code == p.Resp.PAIR:
            self._pair_status = p.parse_pair(data)
            self._pair_event.set()
        elif code == p.Resp.STATE:
            if (state := p.parse_state(data, self.model)) is not None:
                self._apply_reported_state(state)
        elif code == p.Resp.VERSION:
            self.version = p.parse_version(data, self.model)
            _LOGGER.debug("%s: version %s", self.name, self.version)
            self._fire_callbacks()
        elif code == p.Resp.BATTERY:
            if (battery := p.parse_battery(data)) is not None:
                self._battery_read_at = time.monotonic()
                if self.battery is not None and self.battery.status != battery.status:
                    self._battery_values.clear()  # charger plugged in or out
                self.battery = battery
                self._battery_values.append(battery.value_b)
                _LOGGER.debug("%s: battery %s", self.name, battery)
                self._fire_callbacks()

    def _apply_reported_state(self, state: p.LampState) -> None:
        self._state_event.set()
        if (
            self._expected_power is not None
            and state.is_on != self._expected_power
            and time.monotonic() - self._last_command < STALE_STATE_GRACE
        ):
            _LOGGER.debug("%s: ignoring stale state %s", self.name, state)
            return
        self.state = state
        self._fire_callbacks()

    # --------------------------------------------------------------- public api

    async def pair(self, timeout: float = 60.0) -> None:
        """Connect and pair.

        Bedside: waits up to `timeout` for the button press and confirms it.
        Candela: sends the request; with feedback waits for the confirmation,
        without it simply waits `timeout` seconds for the button press.
        """
        async with self._lock:
            await self._disconnect()
            await self._connect(interactive_pair_timeout=timeout)
            if self._replies_expected:
                with contextlib.suppress(BleakError, TimeoutError):
                    await self._write(p.get_state())
                    await asyncio.sleep(0.5)
            self._schedule_idle_disconnect()

    async def update(self) -> p.LampState | None:
        """Ask the lamp for its state. Returns the latest known state."""
        if not self.live_feedback:
            # Nothing to read back (no monitor, or the last connection went
            # through a remote proxy). Every command's connection checks the
            # link again; without commands, a poll does so now and then.
            recheck = (
                self.external_notify
                and not self.is_connected
                and time.monotonic() - self._link_lost_at > LINK_RECHECK_INTERVAL
            )
            if not recheck:
                return self.state
            _LOGGER.debug("%s: checking whether its replies can be read again", self.name)
            # _connect() decides whether the link is readable. If connecting
            # fails, try again after the interval, not with every poll.
            self._link_lost_at = time.monotonic()
        if time.monotonic() - self._last_command < TRANSITION_QUIET_TIME:
            return self.state
        async with self._lock:
            self._state_event.clear()
            packets = [p.get_state()]
            if self.model is p.Model.CANDELA:
                if self.version is None:
                    packets.append(p.get_version())
                # The time is set when the answer arrives, so a lost request
                # is repeated with the next poll.
                if time.monotonic() - self._battery_read_at > BATTERY_INTERVAL:
                    packets.append(p.get_battery())
            await self._send(packets)
            self._schedule_idle_disconnect()
            if self._replies_expected:
                try:
                    async with asyncio.timeout(STATE_RESPONSE_TIMEOUT):
                        await self._state_event.wait()
                except TimeoutError as err:
                    if self.external_notify and not self._notify_active and not self._replied_on_link:
                        # Not a single reply on this connection: the monitor
                        # cannot read this lamp. Write-only instead of failing.
                        _LOGGER.warning(
                            "%s: no reply on this connection; its state cannot be read, "
                            "so it is treated as write-only",
                            self.name,
                        )
                        self._mark_link_unreadable()
                        self._schedule_idle_disconnect()
                        return self.state
                    # Do not keep a connection the lamp no longer answers on:
                    # the next poll or command starts with a fresh one.
                    self._cancel_idle_timer()
                    await self._disconnect()
                    # Counted by the coordinator: unavailable after a few in a row.
                    raise NoResponseError(f"{self.name} did not answer the state request") from err
        return self.state

    async def set_state(
        self,
        *,
        on: bool,
        brightness: int | None = None,
        kelvin: int | None = None,
        rgb: tuple[int, int, int] | None = None,
    ) -> None:
        """Change power, brightness (1-100), white temperature or colour."""
        # State is read, sent and updated under one lock, so quick successive
        # commands build on each other instead of on the same old state.
        async with self._lock:
            current = self.state
            packets: list[bytes] = []
            if not on:
                packets.append(p.power(False))
            else:
                # Skip the power packet only for a pure brightness/colour change
                # on a lamp whose state is known to be live; otherwise the lamp
                # may have been switched off without us seeing it.
                trusted = self._replies_expected and self.is_connected
                plain_on = brightness is None and kelvin is None and rgb is None
                if current is None or not current.is_on or plain_on or not trusted:
                    packets.append(p.power(True))
                level = brightness or (current.brightness if current else None) or 100
                if self.model is p.Model.BEDSIDE and kelvin is not None:
                    packets.append(p.temperature(kelvin, level))
                elif self.model is p.Model.BEDSIDE and rgb is not None:
                    packets.append(p.color(*rgb, level))
                elif brightness is not None:
                    packets.append(p.brightness(level))

            self._expected_power = on
            self._last_command = time.monotonic()
            await self._send(packets)
            self._last_command = time.monotonic()
            self._schedule_idle_disconnect()

            # Optimistic update: the lamp does not confirm brightness/colour writes.
            new = p.LampState(
                is_on=on,
                brightness=current.brightness if current else 100,
                mode=current.mode if current else None,
                rgb=current.rgb if current else None,
                kelvin=current.kelvin if current else None,
                flicker=bool(current and current.flicker and on and brightness is None),
            )
            if on:
                if brightness is not None:
                    new.brightness = brightness
                if kelvin is not None:
                    new.kelvin, new.mode = kelvin, p.Mode.WHITE
                elif rgb is not None:
                    new.rgb, new.mode = rgb, p.Mode.COLOR
            self.state = new
            self._fire_callbacks()
