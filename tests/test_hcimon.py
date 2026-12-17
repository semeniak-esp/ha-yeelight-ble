"""HCI monitor parser tests."""

from custom_components.yeelight_ble.hcimon import HciMonitor

from .hci_frames import ADDRESS, disconnect_complete, le_connection_complete, notification

STATE = bytes.fromhex("434501460207080000000000000000000000")


def collect(mon: HciMonitor, address: str = ADDRESS) -> list:
    got: list = []
    mon.add_listener(address, lambda a, h, v: got.append((a, h, v)))
    return got


def test_notification_after_connection_is_delivered():
    mon = HciMonitor()
    got = collect(mon)
    mon.handle_frame(le_connection_complete(0x40))
    mon.handle_frame(notification(0x40, STATE))
    assert got == [(ADDRESS, 0x22, STATE)]


def test_enhanced_connection_complete_and_lowercase_listener():
    mon = HciMonitor()
    got = collect(mon, ADDRESS.lower())
    mon.handle_frame(le_connection_complete(0x41, subevent=0x0A))
    mon.handle_frame(notification(0x41, STATE))
    assert len(got) == 1


def test_unknown_connection_other_device_and_fragments_ignored():
    mon = HciMonitor()
    got = collect(mon)
    mon.handle_frame(notification(0x40, STATE))  # connection never seen
    mon.handle_frame(le_connection_complete(0x42, "11:22:33:44:55:66"))
    mon.handle_frame(notification(0x42, STATE))  # another device
    mon.handle_frame(le_connection_complete(0x40))
    mon.handle_frame(notification(0x40, STATE, flags=0x1))  # continuation fragment
    assert got == []


def test_disconnect_forgets_handle():
    mon = HciMonitor()
    got = collect(mon)
    mon.handle_frame(le_connection_complete(0x40))
    mon.handle_frame(disconnect_complete(0x40))
    mon.handle_frame(notification(0x40, STATE))
    assert got == []


def test_garbage_does_not_raise():
    mon = HciMonitor()
    collect(mon)
    for frame in (b"", b"\x05\x00", b"\x05\x00\x00\x00\x40\x00" + b"\x40", b"\x03\x00\x00\x00\x02\x00\x3e"):
        mon.handle_frame(frame)


def test_remove_listener():
    mon = HciMonitor()
    remove = mon.add_listener(ADDRESS, lambda *a: None)
    assert mon.has_listeners
    remove()
    assert not mon.has_listeners
