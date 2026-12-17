"""Build HCI monitor frames like the kernel delivers them (for tests)."""

import struct

ADDRESS = "F8:24:41:AA:BB:CC"


def _frame(opcode: int, payload: bytes, index: int = 0) -> bytes:
    return struct.pack("<HHH", opcode, index, len(payload)) + payload


def _addr(address: str) -> bytes:
    return bytes(int(b, 16) for b in reversed(address.split(":")))


def le_connection_complete(handle: int, address: str = ADDRESS, subevent: int = 0x01) -> bytes:
    params = bytes([subevent, 0x00]) + struct.pack("<H", handle) + bytes([0x00, 0x00])
    params += _addr(address) + bytes(7)
    return _frame(0x0003, bytes([0x3E, len(params)]) + params)


def disconnect_complete(handle: int) -> bytes:
    params = bytes([0x00]) + struct.pack("<H", handle) + bytes([0x13])
    return _frame(0x0003, bytes([0x05, len(params)]) + params)


def notification(handle: int, value: bytes, attr: int = 0x0022, flags: int = 0x2) -> bytes:
    att = bytes([0x1B]) + struct.pack("<H", attr) + value
    l2cap = struct.pack("<HH", len(att), 0x0004) + att
    acl = struct.pack("<HH", handle | (flags << 12), len(l2cap)) + l2cap
    return _frame(0x0005, acl)
