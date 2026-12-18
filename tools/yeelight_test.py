#!/usr/bin/env python3
"""Standalone test utility for Yeelight Bluetooth lamps (Bedside / Candela).

Talks to the lamp directly with bleak, without Home Assistant, using the same
protocol module as the integration. Every packet sent and received is printed.

Examples:
    yeelight_test.py scan
    yeelight_test.py info  F8:24:41:AA:BB:CC
    yeelight_test.py pair  F8:24:41:AA:BB:CC
    yeelight_test.py state F8:24:41:AA:BB:CC
    yeelight_test.py on    F8:24:41:AA:BB:CC
    yeelight_test.py brightness F8:24:41:AA:BB:CC 30
    yeelight_test.py temp  F8:24:41:AA:BB:CC 2700 --brightness 60
    yeelight_test.py color F8:24:41:AA:BB:CC 255 80 0
    yeelight_test.py raw   F8:24:41:AA:BB:CC 434402
    yeelight_test.py monitor F8:24:41:AA:BB:CC --seconds 120
    yeelight_test.py demo  F8:24:41:AA:BB:CC

Close the Yeelight phone app and stop Home Assistant's integration for the
lamp first: the lamp accepts only one connection at a time.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
from pathlib import Path
import sys
import time

try:
    from bleak import BleakClient, BleakScanner
    from bleak.exc import BleakError
except ImportError:
    sys.exit("bleak is not installed: pip install bleak")

# Load the integration's protocol.py by path (it has no Home Assistant imports).
_PROTO = Path(__file__).resolve().parent.parent / "custom_components/yeelight_ble/protocol.py"
_spec = importlib.util.spec_from_file_location("yeelight_protocol", _PROTO)
p = importlib.util.module_from_spec(_spec)
sys.modules["yeelight_protocol"] = p
_spec.loader.exec_module(p)
_spec = importlib.util.spec_from_file_location("yeelight_hcimon", _PROTO.with_name("hcimon.py"))
hcimon = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hcimon)

T0 = time.monotonic()


def log(msg: str) -> None:
    print(f"[{time.monotonic() - T0:7.2f}s] {msg}", flush=True)


def describe(data: bytes, model: p.Model) -> str:
    code = p.response_code(data)
    if code == p.Resp.PAIR:
        status = p.parse_pair(data)
        try:
            return f"PAIR {p.PairStatus(status).name}"
        except ValueError:
            return f"PAIR unknown status {status:#x}"
    if code == p.Resp.STATE:
        return f"STATE {p.parse_state(data, model)}"
    if code == p.Resp.VERSION:
        return f"VERSION {p.parse_version(data, model)}"
    if code == p.Resp.BATTERY:
        return f"BATTERY {p.parse_battery(data)}"
    if code == p.Resp.SERIAL:
        return f"SERIAL {data[2:].hex()}"
    if code == p.Resp.NAME:
        return f"NAME {bytes(data[5:5 + data[4]]).decode(errors='replace')}"
    return "unknown"


def adapters() -> list[str | None]:
    names = sorted(p_.name for p_ in Path("/sys/class/bluetooth").glob("hci*") if ":" not in p_.name)
    return names or [None]


async def find_on_all_adapters(address: str, timeout: float):
    """Scan on every adapter at once; the first one that sees the lamp wins.

    Its BLEDevice then also makes the connection go through that adapter.
    (A machine can have an adapter that is up but hears nothing.)
    """
    tasks = [
        asyncio.create_task(BleakScanner.find_device_by_address(address, timeout=timeout, adapter=a))
        for a in adapters()
    ]
    found = None
    try:
        for next_done in asyncio.as_completed(tasks):
            with contextlib.suppress(BleakError):
                if (found := await next_done) is not None:
                    break
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if found is not None and isinstance(found.details, dict):
        log(f"seen via {found.details.get('path', '/?/?/?').split('/')[3]}")
    return found


class Session:
    """One connection to a lamp, with logging of all traffic.

    notify mode     - subscribe to the notify characteristic (Bedside).
    write-only mode - never subscribe (Candela: its firmware never acknowledges
                      the subscription request; BlueZ and ESPHome proxies then
                      block every further write and drop the link after 30 s).
    """

    def __init__(self, address: str, model: p.Model | None, pair_timeout: float,
                 use_notify: bool | None = None) -> None:
        self.address = address
        self.use_notify = use_notify
        self.model = model
        self.pair_timeout = pair_timeout
        self.client: BleakClient | None = None
        self.notify = False
        self.sniff = False
        self.monitor = None
        self.pair_status: int | None = None
        self.pair_event = asyncio.Event()
        self.state_event = asyncio.Event()

    def on_notify(self, _sender, data: bytearray) -> None:
        log(f"<- {data.hex()}  {describe(bytes(data), self.model or p.Model.BEDSIDE)}")
        code = p.response_code(data)
        if code == p.Resp.PAIR:
            self.pair_status = p.parse_pair(data)
            self.pair_event.set()
        elif code == p.Resp.STATE:
            self.state_event.set()

    async def write(self, packet: bytes) -> None:
        log(f"-> {packet.hex()}")
        await self.client.write_gatt_char(p.CONTROL_CHAR_UUID, packet)

    async def start_notify(self) -> None:
        try:
            await self.client.start_notify(p.NOTIFY_CHAR_UUID, self.on_notify)
            self.notify = True
            log("notifications enabled")
        except BleakError as err:
            log(f"notification subscribe failed: {err}")

    async def wait_pair(self, timeout: float, skip: int | None = None) -> int | None:
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            try:
                await asyncio.wait_for(self.pair_event.wait(), left)
            except TimeoutError:
                break
            self.pair_event.clear()
            if self.pair_status != skip:
                break
        return self.pair_status

    async def __aenter__(self) -> Session:
        log(f"scanning for {self.address} ...")
        device = await find_on_all_adapters(self.address, timeout=30)
        if device is None:
            # BlueZ keeps a cache; connecting to a cached entry often still works.
            cached = await BleakScanner.discover(timeout=3, return_adv=True)
            device = next((d for d, _a in cached.values() if d.address.upper() == self.address), None)
            if device is None:
                log(f"lamp not found; the scan saw {len(cached)} other device(s)")
                sys.exit("lamp not found (is it powered, in range, and not connected to the app?)")
            log("lamp not advertising right now, trying BlueZ cached entry")
        self.model = self.model or p.model_from_name(device.name) or p.Model.BEDSIDE
        if self.use_notify is None:
            self.use_notify = self.model is not p.Model.CANDELA
        log(f"found {device.name!r}, model {self.model.value}, "
            f"{'notify' if self.use_notify else 'write-only'} mode; connecting ...")
        if self.sniff:
            # Read replies from the kernel's HCI monitor channel (like btmon)
            # instead of subscribing through BlueZ. Must start before connecting
            # so the connection handle is seen.
            self.monitor = hcimon.HciMonitor()
            if not self.monitor.start():
                sys.exit("--sniff needs root (CAP_NET_RAW): run with sudo")
            self.monitor.add_listener(
                self.address,
                lambda _a, _h, v: self.on_notify(None, bytearray(v)) if p.response_code(v) else None,
            )
            log("sniffing replies via the HCI monitor channel")
        self.client = BleakClient(device, disconnected_callback=lambda _c: log("DISCONNECTED"))
        await self.client.connect(timeout=20)
        log("connected")
        return self

    async def handshake(self, interactive: bool = False) -> None:
        if not self.use_notify and self.sniff:
            self.pair_status = None
            await self.write(p.pair())
            status = await self.wait_pair(3)
            if interactive and status != p.PairStatus.SUCCESS:
                log(">>> If the lamp is pulsing, press its button now "
                    f"(waiting up to {self.pair_timeout:.0f}s)")
                status = await self.wait_pair(self.pair_timeout, skip=status)
            log(f"pairing answer: {status if status is None else hex(status)}")
            return
        if not self.use_notify:
            # Write-only mode: the lamp cannot answer, so there is no pairing
            # feedback. Pairing is remembered by the lamp once confirmed.
            await self.write(p.pair())
            if interactive:
                log(f">>> If the lamp is pulsing, press its button now "
                    f"(waiting {self.pair_timeout:.0f}s; no confirmation is possible)")
                await asyncio.sleep(self.pair_timeout)
            else:
                await asyncio.sleep(0.5)
            return
        await self.start_notify()
        self.pair_status = None
        await self.write(p.pair())
        status = await self.wait_pair(4)
        if status == p.PairStatus.REQUEST:
            log(f">>> Lamp is pulsing: press its button now (waiting up to {self.pair_timeout:.0f}s)")
            status = await self.wait_pair(self.pair_timeout, skip=p.PairStatus.REQUEST)
        if status in (p.PairStatus.SUCCESS, p.PairStatus.ALREADY_PAIRED):
            log("paired OK")
        elif status is None:
            log("no pairing answer - continuing anyway")
        else:
            log(f"pairing NOT ok (status {status:#x}) - commands will probably be ignored")

    async def get_state(self) -> None:
        if not self.use_notify and not self.sniff:
            log("write-only mode: the lamp cannot report its state (use --sniff with sudo)")
            return
        self.state_event.clear()
        await self.write(p.get_state())
        if self.state_event.is_set():
            return
        try:
            await asyncio.wait_for(self.state_event.wait(), 3)
        except TimeoutError:
            log("no state reply")

    async def __aexit__(self, *exc) -> None:
        if self.client and self.client.is_connected:
            await self.client.disconnect()
            log("disconnected")
        if self.monitor:
            self.monitor.stop()


async def cmd_scan(args) -> None:
    log(f"scanning {args.seconds}s ...")
    found = await BleakScanner.discover(timeout=args.seconds, return_adv=True)
    for device, adv in sorted(found.values(), key=lambda x: -x[1].rssi):
        name = adv.local_name or device.name
        model = p.model_from_name(name)
        if model or args.all:
            print(f"{device.address}  rssi={adv.rssi:4}  {name!s:24} {model.value if model else ''}")


async def cmd_info(s: Session, args) -> None:
    for service in s.client.services:
        print(f"[service] {service.uuid}  {service.description}")
        for char in service.characteristics:
            value = ""
            if "read" in char.properties:
                try:
                    value = bytes(await s.client.read_gatt_char(char)).hex()
                except BleakError as err:
                    value = f"<{err}>"
            print(f"   [char] {char.uuid} h={char.handle} {','.join(char.properties)} {value}")


async def run_session(args, action) -> None:
    model = p.Model(args.model) if args.model else None
    session = Session(args.address.upper(), model, args.pair_timeout, args.use_notify)
    session.sniff = args.sniff
    async with session as s:
        if args.command != "info" or args.pair:
            await s.handshake(interactive=args.command == "pair")
        await action(s)
        await asyncio.sleep(args.wait)


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    sc = sub.add_parser("scan", help="list nearby lamps")
    sc.add_argument("--seconds", type=float, default=10)
    sc.add_argument("--all", action="store_true", help="show every BLE device")

    def lamp_cmd(name: str, help_: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("address")
        sp.add_argument("--model", choices=[m.value for m in p.Model], help="override detection")
        sp.add_argument("--pair-timeout", type=float, default=60)
        mode = sp.add_mutually_exclusive_group()
        mode.add_argument("--notify", dest="use_notify", action="store_true", default=None,
                          help="subscribe to replies (default for Bedside)")
        mode.add_argument("--write-only", dest="use_notify", action="store_false",
                          help="write-only, never subscribe (default for Candela, whose firmware "
                               "never acknowledges the subscription and then stalls the link)")
        sp.add_argument("--wait", type=float, default=1.5, help="seconds to listen afterwards")
        sp.add_argument("--sniff", action="store_true",
                        help="read replies from the HCI monitor channel (needs sudo; Candela)")
        return sp

    lamp_cmd("info", "dump GATT services").add_argument("--pair", action="store_true")
    lamp_cmd("pair", "connect and pair")
    lamp_cmd("state", "read state")
    lamp_cmd("on", "turn on")
    lamp_cmd("off", "turn off")
    lamp_cmd("brightness", "set brightness 1-100").add_argument("value", type=int)
    t = lamp_cmd("temp", "set white temperature (Bedside)")
    t.add_argument("kelvin", type=int)
    t.add_argument("--brightness", type=int, default=100)
    c = lamp_cmd("color", "set RGB colour (Bedside)")
    c.add_argument("rgb", type=int, nargs=3)
    c.add_argument("--brightness", type=int, default=100)
    lamp_cmd("raw", "send raw hex packet (padded to 18 bytes)").add_argument("hex")
    sq = lamp_cmd("sequence", "send several packets on one connection, with a pause after each")
    sq.add_argument("steps", nargs="+", help="hex packets, optionally LABEL=hex")
    sq.add_argument("--pause", type=float, default=6)
    lamp_cmd("monitor", "stay connected and print notifications").add_argument(
        "--seconds", type=float, default=60)
    lamp_cmd("demo", "run through all commands")

    args = ap.parse_args()
    if args.command == "scan":
        return await cmd_scan(args)

    async def demo(s: Session) -> None:
        steps = [p.get_version(), p.get_serial(), p.get_state(), p.power(True)]
        for packet in steps:
            await s.write(packet)
            await asyncio.sleep(1.5)
        for level in (10, 100, 50):
            await s.write(p.brightness(level))
            await asyncio.sleep(2)
        if s.model is p.Model.BEDSIDE:
            await s.write(p.temperature(2700, 80)); await asyncio.sleep(2)
            await s.write(p.temperature(6500, 80)); await asyncio.sleep(2)
            await s.write(p.color(255, 0, 0, 80)); await asyncio.sleep(2)
            await s.write(p.color(0, 0, 255, 80)); await asyncio.sleep(2)
        await s.write(p.power(False)); await asyncio.sleep(1.5)
        await s.get_state()

    async def monitor(s: Session, seconds: float) -> None:
        if not s.use_notify and not s.sniff:
            log("monitor needs --sniff (sudo) on the Candela")
        log("listening ... (rotate / tap the lamp)")
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            await asyncio.sleep(1)

    async def sequence(s: Session) -> None:
        for step in args.steps:
            label, _, hexdata = step.rpartition("=")
            log(f">>> {label or 'step'}: sending {hexdata}")
            await s.write(bytes.fromhex(hexdata).ljust(p.PACKET_LENGTH, b"\0"))
            await asyncio.sleep(args.pause)

    actions = {
        "info": lambda s: cmd_info(s, args),
        "pair": lambda s: s.get_state(),
        "state": lambda s: s.get_state(),
        "on": lambda s: s.write(p.power(True)),
        "off": lambda s: s.write(p.power(False)),
        "brightness": lambda s: s.write(p.brightness(getattr(args, "value", 0))),
        "temp": lambda s: s.write(p.temperature(args.kelvin, args.brightness)),
        "color": lambda s: s.write(p.color(*args.rgb, args.brightness)),
        "raw": lambda s: s.write(bytes.fromhex(args.hex).ljust(p.PACKET_LENGTH, b"\0")),
        "sequence": sequence,
        "monitor": lambda s: monitor(s, args.seconds),
        "demo": demo,
    }
    await run_session(args, actions[args.command])


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except BleakError as err:
        sys.exit(f"Bluetooth error: {err}")
