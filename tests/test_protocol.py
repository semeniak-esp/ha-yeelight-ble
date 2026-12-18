"""Protocol tests. Byte vectors come from real lamp traffic."""

from custom_components.yeelight_ble import protocol as p


def test_requests_are_18_bytes_and_match_captures():
    assert p.pair().hex() == "436702" + "00" * 15
    assert p.get_state().hex() == "434402" + "00" * 15
    assert p.power(True).hex() == "434001" + "00" * 15
    assert p.power(False).hex() == "434002" + "00" * 15
    assert p.brightness(10).hex() == "43420a" + "00" * 15
    assert p.temperature(2700, 60).hex() == "43430a8c3c" + "00" * 13
    assert p.color(255, 80, 0, 100).hex() == "4341ff50000164" + "00" * 11


def test_values_are_clamped():
    assert p.brightness(0)[2] == 1
    assert p.brightness(500)[2] == 100
    assert p.temperature(100, 50)[2:4] == (1700).to_bytes(2, "big")
    assert p.temperature(99999, 50)[2:4] == (6500).to_bytes(2, "big")


def test_parse_candela_state():
    state = p.parse_state(bytes.fromhex("4345015f0207080000000000000000000000"), p.Model.CANDELA)
    assert state.is_on and state.brightness == 95


def test_parse_bedside_state():
    state = p.parse_state(bytes.fromhex("434501020000000064078f15000000000000"), p.Model.BEDSIDE)
    assert state.is_on
    assert state.mode == p.Mode.WHITE
    assert state.brightness == 100
    assert state.kelvin == 1935
    off = p.parse_state(bytes.fromhex("43450201d671000064000015000000000000"), p.Model.BEDSIDE)
    assert not off.is_on and off.rgb == (0xD6, 0x71, 0x00) and off.kelvin is None


def test_parse_pair_and_garbage():
    assert p.parse_pair(bytes.fromhex("436302" + "00" * 15)) == p.PairStatus.SUCCESS
    assert p.parse_pair(bytes.fromhex("436303" + "00" * 15)) == p.PairStatus.FAILED
    assert p.response_code(b"\x00") is None
    assert p.parse_state(b"\x43\x45", p.Model.BEDSIDE) is None


def test_model_from_name():
    assert p.model_from_name("XMCTD_1234") is p.Model.BEDSIDE
    assert p.model_from_name("yeelight_ms") is p.Model.CANDELA
    assert p.model_from_name("yl_candela") is p.Model.CANDELA
    assert p.model_from_name(None) is None
    assert p.model_from_name("") is None
    assert p.model_from_name("LYWSD02") is None


def test_candela_flicker_packet():
    # Verified on a real Candela: starts its built-in candle flicker.
    assert p.candela_flicker().hex() == "434a020101" + "00" * 13


def test_candela_state_mode_byte():
    steady = p.parse_state(bytes.fromhex("434501460207080000000000000000000000"), p.Model.CANDELA)
    flow = p.parse_state(bytes.fromhex("434501460307080000000000000000000000"), p.Model.CANDELA)
    assert steady.brightness == 70 and not steady.flicker
    assert flow.flicker


def test_candela_battery_and_version():
    battery = p.parse_battery(bytes.fromhex("43a103640889081700000000000000000000"))
    assert battery.percent == 100 and battery.status == 3
    assert battery.raw_hex == "036408890817"
    assert (battery.value_a, battery.value_b) == (0x0889, 0x0817)
    assert battery.charging is False
    assert p.parse_battery(bytes.fromhex("43a10264049e08d8000000000000000000")).charging is True
    assert p.candela_battery_level(0x0817) == 100  # just off the charger
    assert p.candela_battery_level(2013) == 27
    assert p.candela_battery_level(2002) == 24  # between 1991 (21) and 2013 (27)
    assert p.candela_battery_level(1858) == 1
    assert p.candela_battery_level(1700) == 0
    assert p.parse_battery(bytes.fromhex("43a103ff0889081700000000000000000000")) is None
    assert p.get_battery()[:2].hex() == "43a0"
    version = p.parse_version(b"\x43\x5d" + b"1.2.3" + bytes(11), p.Model.CANDELA)
    assert version.firmware == "1.2.3"
    binary = bytes.fromhex("435d02000100020003000400") + bytes(6)
    assert p.parse_version(binary, p.Model.CANDELA) is None
