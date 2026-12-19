"""Receive lamp notifications through the Linux Bluetooth monitor channel.

Why: the Candela sends its replies as GATT notifications without anyone
subscribing (the official app never writes the CCCD for it). BlueZ drops
such unsolicited notifications, and subscribing through BlueZ makes it write
the CCCD, which the Candela never acknowledges -> link dropped after 30 s.

The kernel's HCI monitor channel (what `btmon` uses) shows a read-only copy
of every HCI packet. We read it, track which ACL connection handle belongs to
which lamp, and pick out ATT Handle Value Notifications. Nothing is ever sent
on this socket. Needs CAP_NET_RAW; without it `HciMonitor.start()` returns
False and callers stay write-only.

No Home Assistant or bleak dependency.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import ctypes
import ctypes.util
import logging
import socket
import struct

_LOGGER = logging.getLogger(__name__)

AF_BLUETOOTH = 31
BTPROTO_HCI = 1
HCI_DEV_NONE = 0xFFFF
HCI_CHANNEL_MONITOR = 2

# Monitor packet opcodes
MON_EVENT = 0x0003
MON_ACL_RX = 0x0005

EVT_DISCONN_COMPLETE = 0x05
EVT_LE_META = 0x3E
# LE Connection Complete, Enhanced Connection Complete v1 and v2
LE_CONN_SUBEVENTS = (0x01, 0x0A, 0x29)

L2CAP_CID_ATT = 0x0004
ATT_HANDLE_VALUE_NTF = 0x1B

# (address "AA:BB:..", attribute handle, value)
NotificationCallback = Callable[[str, int, bytes], None]


class _SockaddrHci(ctypes.Structure):
    _fields_ = [
        ("hci_family", ctypes.c_ushort),
        ("hci_dev", ctypes.c_ushort),
        ("hci_channel", ctypes.c_ushort),
    ]


def _open_monitor_socket() -> socket.socket:
    sock = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI)
    # Python's bind() for BTPROTO_HCI cannot select the channel: use libc.
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    addr = _SockaddrHci(AF_BLUETOOTH, HCI_DEV_NONE, HCI_CHANNEL_MONITOR)
    if libc.bind(sock.fileno(), ctypes.byref(addr), ctypes.sizeof(addr)) != 0:
        err = ctypes.get_errno()
        sock.close()
        raise OSError(err, "bind to HCI monitor channel failed")
    sock.setblocking(False)
    return sock


def _format_address(raw: bytes) -> str:
    return ":".join(f"{b:02X}" for b in reversed(raw))


class HciMonitor:
    """Read-only sniffer for GATT notifications of selected devices."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # (controller index, ACL handle) -> address
        self._connections: dict[tuple[int, int], str] = {}
        self._listeners: dict[str, list[NotificationCallback]] = {}

    @property
    def running(self) -> bool:
        return self._sock is not None

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> bool:
        """Open the monitor socket. False if not permitted or unsupported."""
        if self._sock is not None:
            return True
        try:
            self._sock = _open_monitor_socket()
        except (OSError, AttributeError) as err:
            _LOGGER.debug("HCI monitor not available: %s", err)
            return False
        self._loop = loop or asyncio.get_running_loop()
        self._loop.add_reader(self._sock.fileno(), self._on_readable)
        return True

    def stop(self) -> None:
        if self._sock is None:
            return
        if self._loop is not None:
            with contextlib.suppress(Exception):
                self._loop.remove_reader(self._sock.fileno())
        self._sock.close()
        self._sock = None
        self._connections.clear()

    def add_listener(self, address: str, callback: NotificationCallback) -> Callable[[], None]:
        address = address.upper()
        self._listeners.setdefault(address, []).append(callback)

        def _remove() -> None:
            callbacks = self._listeners.get(address, [])
            with contextlib.suppress(ValueError):
                callbacks.remove(callback)
            if not callbacks:
                self._listeners.pop(address, None)

        return _remove

    def sees(self, address: str) -> bool:
        """True if a Bluetooth link to `address` exists on a local adapter."""
        return address.upper() in self._connections.values()

    @property
    def has_listeners(self) -> bool:
        return bool(self._listeners)

    # ----------------------------------------------------------------- parsing

    def _on_readable(self) -> None:
        assert self._sock is not None
        for _ in range(64):  # drain, but never hog the loop
            try:
                frame = self._sock.recv(4096)
            except BlockingIOError:
                return
            except OSError as err:
                _LOGGER.debug("HCI monitor read failed: %s", err)
                self.stop()
                return
            try:
                self.handle_frame(frame)
            except Exception:  # noqa: BLE001 - a bad frame must not kill the reader
                _LOGGER.debug("Unparsable monitor frame %s", frame.hex(), exc_info=True)

    def handle_frame(self, frame: bytes) -> None:
        """Parse one monitor frame (public for tests)."""
        if len(frame) < 6:
            return
        opcode, index, length = struct.unpack_from("<HHH", frame)
        data = frame[6 : 6 + length]
        if opcode == MON_EVENT:
            self._handle_event(index, data)
        elif opcode == MON_ACL_RX and self._listeners:
            self._handle_acl(index, data)

    def _handle_event(self, index: int, data: bytes) -> None:
        if len(data) < 2:
            return
        code = data[0]
        params = data[2 : 2 + data[1]]
        if code == EVT_LE_META and params and params[0] in LE_CONN_SUBEVENTS:
            # subevent, status, handle(2), role, peer addr type, peer addr(6)
            if len(params) >= 12 and params[1] == 0:
                handle = struct.unpack_from("<H", params, 2)[0] & 0x0FFF
                self._connections[(index, handle)] = _format_address(params[6:12])
        elif code == EVT_DISCONN_COMPLETE and len(params) >= 3:
            handle = struct.unpack_from("<H", params, 1)[0] & 0x0FFF
            self._connections.pop((index, handle), None)

    def _handle_acl(self, index: int, data: bytes) -> None:
        if len(data) < 4 + 4 + 3:
            return
        handle_flags, _acl_len = struct.unpack_from("<HH", data)
        if (handle_flags >> 12) & 0x3 == 0x1:  # continuation fragment: ignore
            return
        address = self._connections.get((index, handle_flags & 0x0FFF))
        if address is None or address not in self._listeners:
            return
        l2cap_len, cid = struct.unpack_from("<HH", data, 4)
        if cid != L2CAP_CID_ATT:
            return
        att = data[8 : 8 + l2cap_len]
        if len(att) < 3 or att[0] != ATT_HANDLE_VALUE_NTF:
            return
        attr_handle = struct.unpack_from("<H", att, 1)[0]
        value = bytes(att[3:])
        for callback in list(self._listeners.get(address, [])):
            callback(address, attr_handle, value)
