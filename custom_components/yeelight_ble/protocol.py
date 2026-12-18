"""Yeelight Bluetooth LE lamp protocol: packet building and parsing.

This module has no Home Assistant or bleak dependency so it can be unit tested
on its own.

Every packet, in both directions, is 18 bytes long:

    byte 0      0x43 (start marker)
    byte 1      command / response code
    bytes 2..   payload, zero padded to 18 bytes

Commands are written to the control characteristic, responses arrive as
notifications on the notify characteristic.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum

PACKET_LENGTH = 18
START = 0x43

# GATT characteristics
CONTROL_CHAR_UUID = "aa7d3f34-2d4f-41e0-807f-52fbf8cf7443"
NOTIFY_CHAR_UUID = "8f65073d-9f57-4aaa-afea-397d19d5bbeb"

MIN_KELVIN = 1700
MAX_KELVIN = 6500
MIN_BRIGHTNESS = 1
MAX_BRIGHTNESS = 100


class Cmd(IntEnum):
    """Request codes (phone -> lamp)."""

    POWER = 0x40
    COLOR = 0x41
    BRIGHTNESS = 0x42
    TEMPERATURE = 0x43
    GET_STATE = 0x44
    FLOW = 0x4A
    GET_NAME = 0x52
    GET_VERSION = 0x5C
    GET_SERIAL = 0x5E
    PAIR = 0x67
    GET_BATTERY = 0xA0  # Candela ("gingko") only


class Resp(IntEnum):
    """Response codes (lamp -> phone)."""

    STATE = 0x45
    NAME = 0x53
    VERSION = 0x5D
    SERIAL = 0x5F
    TIME = 0x62
    PAIR = 0x63
    BATTERY = 0xA1


class PairStatus(IntEnum):
    """Payload of a pairing response."""

    REQUEST = 0x01  # lamp is waiting for the user to press its button
    SUCCESS = 0x02
    FAILED = 0x03
    ALREADY_PAIRED = 0x04
    UNKNOWN = 0x06
    DISCONNECTING = 0x07


class Mode(IntEnum):
    """Light mode reported in the state packet (Bedside)."""

    COLOR = 0x01
    WHITE = 0x02
    FLOW = 0x03


POWER_ON = 0x01
POWER_OFF = 0x02


class Model(str, Enum):
    """Supported lamp models."""

    BEDSIDE = "Bedside"
    CANDELA = "Candela"


# BLE local name prefixes advertised by the lamps.
NAME_PREFIXES: dict[str, Model] = {
    "XMCTD_": Model.BEDSIDE,
    "yeelight_ms": Model.CANDELA,
    "yl_candela": Model.CANDELA,  # name BlueZ caches after reading the GAP name
}


def model_from_name(name: str | None) -> Model | None:
    """Return the lamp model for an advertised BLE name, None if unsupported."""
    if not name:
        return None
    for prefix, model in NAME_PREFIXES.items():
        if name.startswith(prefix):
            return model
    return None


def _packet(cmd: int, *payload: int) -> bytes:
    data = bytes([START, cmd, *payload])
    if len(data) > PACKET_LENGTH:
        raise ValueError("payload too long")
    return data.ljust(PACKET_LENGTH, b"\x00")


def _clamp(value: float, low: int, high: int) -> int:
    return max(low, min(high, int(round(value))))


# --- requests -----------------------------------------------------------------


def pair() -> bytes:
    """Ask the lamp to pair with us (lamp pulses until its button is pressed)."""
    return _packet(Cmd.PAIR, 0x02)


def get_state() -> bytes:
    return _packet(Cmd.GET_STATE, 0x02)


def power(on: bool) -> bytes:
    return _packet(Cmd.POWER, POWER_ON if on else POWER_OFF)


def brightness(percent: float) -> bytes:
    return _packet(Cmd.BRIGHTNESS, _clamp(percent, MIN_BRIGHTNESS, MAX_BRIGHTNESS))


def temperature(kelvin: float, percent: float) -> bytes:
    k = _clamp(kelvin, MIN_KELVIN, MAX_KELVIN)
    return _packet(
        Cmd.TEMPERATURE,
        (k >> 8) & 0xFF,
        k & 0xFF,
        _clamp(percent, MIN_BRIGHTNESS, MAX_BRIGHTNESS),
    )


def color(red: int, green: int, blue: int, percent: float) -> bytes:
    return _packet(
        Cmd.COLOR,
        _clamp(red, 0, 255),
        _clamp(green, 0, 255),
        _clamp(blue, 0, 255),
        0x01,
        _clamp(percent, MIN_BRIGHTNESS, MAX_BRIGHTNESS),
    )


def get_version() -> bytes:
    return _packet(Cmd.GET_VERSION)


def get_serial() -> bytes:
    return _packet(Cmd.GET_SERIAL)


def get_battery() -> bytes:
    return _packet(Cmd.GET_BATTERY)


# Candela built-in candle flicker. Taken from the official Yeelight app
# ("Gingko" = Candela, flow mode) and verified on a real lamp. Any brightness
# command returns the lamp to a steady light. Flow numbers 0 and 3 make the
# Candela drop the connection, so only 2 is ever sent.
CANDELA_FLICKER_FLOW = 0x02
CANDELA_MODE_FLOW = 0x03  # mode byte in the Candela state reply


def candela_flicker() -> bytes:
    """Start the Candela's own candle flicker (flow number, packet 1, start)."""
    return _packet(Cmd.FLOW, CANDELA_FLICKER_FLOW, 0x01, 0x01)


# --- responses ----------------------------------------------------------------


@dataclass(slots=True)
class LampState:
    """State reported by the lamp."""

    is_on: bool
    brightness: int  # 0..100
    mode: int | None = None
    rgb: tuple[int, int, int] | None = None
    kelvin: int | None = None
    flicker: bool = False  # Candela candle effect running



@dataclass(slots=True)
class VersionInfo:
    running: int
    hardware: int
    app1: int
    app2: int
    beacon: int

    @property
    def firmware(self) -> str:
        app = self.app2 if self.running == 0x02 else self.app1
        return f"{app} (hw {self.hardware})"


def response_code(data: bytes | bytearray) -> int | None:
    """Return the response code of a packet, None if it is not a lamp packet."""
    if len(data) < 2 or data[0] != START:
        return None
    return data[1]


def parse_state(data: bytes | bytearray, model: Model) -> LampState | None:
    """Parse a 0x45 state packet."""
    if response_code(data) != Resp.STATE or len(data) < 11:
        return None
    is_on = data[2] == POWER_ON
    if model is Model.CANDELA:
        # 43 45 <power> <brightness> <mode>: 2 = steady ("sunshine"),
        # 3 = flow (candle flicker), per the official app's state parser.
        return LampState(
            is_on=is_on, brightness=data[3], mode=data[4], flicker=data[4] == CANDELA_MODE_FLOW
        )
    # 43 45 <power> <mode> <r> <g> <b> <w> <brightness> <kelvin hi> <kelvin lo>
    mode = data[3]
    kelvin = (data[9] << 8) | data[10]
    return LampState(
        is_on=is_on,
        brightness=data[8],
        mode=mode,
        rgb=(data[4], data[5], data[6]),
        kelvin=kelvin if MIN_KELVIN <= kelvin <= MAX_KELVIN else None,
    )


def parse_pair(data: bytes | bytearray) -> int | None:
    if response_code(data) != Resp.PAIR or len(data) < 3:
        return None
    return data[2]


@dataclass
class TextVersion:
    """Candela: the version reply carries the firmware as ASCII text."""

    firmware: str


def parse_version(
    data: bytes | bytearray, model: Model = Model.BEDSIDE
) -> VersionInfo | TextVersion | None:
    if response_code(data) != Resp.VERSION:
        return None
    if model is Model.CANDELA:
        raw = bytes(data[2:]).split(b"\0", 1)[0]
        # Format taken from the app, not yet seen on a lamp: accept only
        # printable text, never show binary junk.
        if not raw or not all(0x20 <= b < 0x7F for b in raw):
            return None
        return TextVersion(raw.decode("ascii").strip())
    if len(data) < 11:
        return None
    return VersionInfo(
        running=data[2],
        hardware=int.from_bytes(data[3:5], "big"),
        app1=int.from_bytes(data[5:7], "big"),
        app2=int.from_bytes(data[7:9], "big"),
        beacon=int.from_bytes(data[9:11], "big"),
    )


BATTERY_CHARGING = 0x02
BATTERY_DISCHARGING = 0x03


@dataclass
class BatteryInfo:
    """Candela battery reply: 43 a1 <status> <percent> <value a> <value b>.

    The lamp's own percentage (byte 3) is useless: on a full discharge it
    read 100 until ~25 minutes before the lamp went off. The two 16-bit
    values after it fall with the charge (voltage-like); value b is the
    steadier one and is turned into a level by candela_battery_level().
    Status: 02 on the charger, 03 on battery. While charging, value b reads
    the charging voltage, not the charge, so no level can be given then.
    """

    status: int
    percent: int
    raw: bytes

    @property
    def raw_hex(self) -> str:
        return self.raw.hex()

    @property
    def charging(self) -> bool | None:
        return {BATTERY_CHARGING: True, BATTERY_DISCHARGING: False}.get(self.status)

    @property
    def value_a(self) -> int:
        return int.from_bytes(self.raw[2:4], "big")

    @property
    def value_b(self) -> int:
        return int.from_bytes(self.raw[4:6], "big")


# value b -> charge left (%), measured on a full discharge at one brightness
# (charge left = share of the remaining run time). The top is flat: value b
# barely moves over the first half of the charge.
CANDELA_BATTERY_CURVE: tuple[tuple[int, int], ...] = (
    (1850, 0),
    (1900, 6),
    (1934, 10),
    (1965, 16),
    (1991, 21),
    (2013, 27),
    (2035, 45),
    (2045, 55),
    (2055, 70),
    (2070, 100),
)


def candela_battery_level(value_b: int) -> int:
    """Charge level in % from the Candela's battery value b."""
    curve = CANDELA_BATTERY_CURVE
    if value_b <= curve[0][0]:
        return curve[0][1]
    for (x0, y0), (x1, y1) in zip(curve, curve[1:], strict=False):
        if value_b <= x1:
            return round(y0 + (y1 - y0) * (value_b - x0) / (x1 - x0))
    return curve[-1][1]


def parse_battery(data: bytes | bytearray) -> BatteryInfo | None:
    if response_code(data) != Resp.BATTERY or len(data) < 8:
        return None
    percent = data[3]
    if percent > 100:
        return None
    return BatteryInfo(status=data[2], percent=percent, raw=bytes(data[2:8]))
