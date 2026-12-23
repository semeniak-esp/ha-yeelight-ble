<p align="center">
  <img src="https://raw.githubusercontent.com/semeniak-esp/ha-yeelight-ble/main/custom_components/yeelight_ble/brand/icon@2x.png" alt="Yeelight Bluetooth Lamp icon" width="160">
</p>

<h1 align="center">Yeelight Bluetooth Lamp for Home Assistant</h1>

<p align="center">
  Local, cloud-free control of the Bluetooth-only Yeelight lamps:<br>
  the <b>Candela</b> and the <b>Bedside lamp</b>.
</p>

<p align="center">
  <a href="https://github.com/semeniak-esp/ha-yeelight-ble/releases"><img src="https://img.shields.io/github/v/release/semeniak-esp/ha-yeelight-ble?style=flat-square" alt="Release"></a>
  <a href="https://hacs.xyz"><img src="https://img.shields.io/badge/HACS-Custom-41BDF5?style=flat-square" alt="HACS Custom"></a>
  <img src="https://img.shields.io/badge/Home%20Assistant-2025.3%2B-41BDF5?style=flat-square&logo=homeassistant&logoColor=white" alt="Home Assistant 2025.3+">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/semeniak-esp/ha-yeelight-ble?style=flat-square" alt="License"></a>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=semeniak-esp&repository=ha-yeelight-ble&category=integration"><img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open in HACS"></a>
</p>

## Features

- 💡 **Light control**: on/off and brightness; colour temperature and RGB on the Bedside lamp.
- 🔄 **Real state, live**: changes made on the lamp itself (rotate, tap) show up in HA within a fraction of a second (Candela: with a local Bluetooth adapter).
- 🔋 **Battery and charging** sensors for the Candela, with a level worked out from the battery voltage, because the lamp's own percentage stays at 100 almost until it runs flat.
- 🔗 **Stable connection**: works around the Candela firmware quirk that makes other integrations stall and reconnect all the time.
- 🔍 **Auto-discovery** and guided pairing, with a re-pair prompt when needed.
- 📡 Works with a local Bluetooth adapter or an **ESPHome Bluetooth proxy**.
- 🏠 **Fully local**: no cloud, no Yeelight account.

## Supported lamps

| Lamp | BLE name | Control | State shown in HA |
|---|---|---|---|
| **Candela** (YLFW01YL) | `yeelight_ms` | on/off, brightness; battery level and charging | read from the lamp, live, via the Bluetooth monitor; otherwise the last state set from HA (see below) |
| **Bedside lamp** (MJCTD01YL) | `XMCTD_*` | on/off, brightness, white 1700–6500 K, RGB | read from the lamp, polled |

Written from scratch. The protocol facts come from public sources and from tests on a real Candela.

## How the Candela is handled

The Candela firmware never confirms the Bluetooth write that subscribes to its replies. Both BlueZ (Linux / HA OS) and ESPHome Bluetooth proxies wait for that confirmation. Meanwhile they queue every following command, then drop the link after the 30 s ATT timeout. This explains the "connected but not controllable" and constant reconnect problems seen with other integrations.

So this integration **never subscribes** on the Candela; it only writes commands. The link stays stable and commands work right away.

The lamp sends its replies anyway, without a subscription; the official Yeelight app relies on exactly this. BlueZ throws such replies away, so the integration reads them from the **Linux Bluetooth monitor channel** instead: the read-only copy of all Bluetooth traffic that `btmon` uses. Nothing is ever sent on it. With it:

- HA shows the lamp's **real state**, including changes made on the lamp itself (rotate, tap). They are reported within a fraction of a second while connected.
- The connection is kept open and the state is polled every 60 s as a fallback (both changeable in the options).
- Setup can confirm the Candela's pairing.
- A **Battery** sensor (read every 5 minutes) and the firmware version in the device info. The lamp's own percentage stays at 100 until shortly before it runs flat, so the level is worked out from a voltage-like value in the battery reply, measured over a full discharge. It is accurate in the lower half (the part that matters for "charge me soon"); over the first half of a charge it moves little, and the brightness shifts it a bit.
  While the lamp is on its charger the level shows as unknown: the value then reads the charging voltage, not the charge. The raw values are kept as attributes of the Battery sensor.
- A **Charging** sensor, on while the lamp sits on its charger.

Requirements: a Bluetooth adapter on the Home Assistant machine (ESPHome proxies are remote, so the monitor cannot see their traffic) and the `NET_RAW` capability. HA OS has it. For Docker, run the container with `network_mode: host` and `cap_add: [NET_ADMIN, NET_RAW]`.

**Without the monitor** (no permission, a proxy, or the *Read the Candela's state* option turned off), the Candela stays write-only:

- HA shows the last state it set, and keeps it across restarts.
- The light is marked as *assumed state*, so the HA UI shows separate on/off buttons.
- A change made on the lamp itself is not seen by HA.
- The light is unavailable when HA no longer hears the lamp advertising.

## Installation

**With HACS (recommended)**

1. In HACS open the ⋮ menu → *Custom repositories*.
2. Repository: `https://github.com/semeniak-esp/ha-yeelight-ble`, type: *Integration* → *Add*.
3. Search for **Yeelight Bluetooth Lamp** in HACS, download it, and restart Home Assistant.

Or use the *Open in HACS* button at the top of this page.

**Manually**

1. Copy `custom_components/yeelight_ble` into your Home Assistant `config/custom_components/` folder.
2. Restart Home Assistant.

**Then, in both cases:**

1. If you used `hass-yeelightbt` (`yeelight_bt`), remove it. Two integrations fighting over the same lamp will not work.
2. Close the Yeelight phone app. A lamp accepts only one connection at a time.

You need the **Bluetooth** integration with a local adapter, or an **ESPHome Bluetooth proxy** within range of the lamp.

## Adding a lamp

HA discovers the lamp and shows a notification. You can also go to *Settings → Devices & services → Add integration → Yeelight Bluetooth Lamp*.

During setup the lamp is asked to pair:

- **Bedside**: the lamp pulses. Press the small button on top. Setup confirms the pairing.
- **Candela**: if it pulses, press its button. The Candela cannot confirm pairing, so setup simply waits 20 s and continues.

The lamp remembers which Bluetooth adapter it is paired with. If you later reach it through a different adapter or proxy, or reset it, the Bedside asks to pair again. HA then shows a *Reconfigure / re-pair* notification. Stand next to the lamp and follow it.

## Options

*Settings → Devices & services → Yeelight Bluetooth Lamp → Configure*

- **Read the Candela's state (Bluetooth monitor)** (Candela only): see [How the Candela is handled](#how-the-candela-is-handled). Default: on; falls back to write-only by itself if the monitor cannot be opened.
- **Keep the Bluetooth connection open**: faster response, and on the Candela needed to see changes made on the lamp itself. It permanently uses one connection slot of an ESPHome proxy (they have about 3). When off, the connection closes 20 s after the last command. Default: on, except a Candela without state feedback. A Candela whose connection goes through a proxy (its replies cannot be read there) is not kept connected or polled, whatever this option says; the next command, or a check every 15 minutes, notices when it is reached through the local adapter again.
- **State poll interval**: how often to ask the lamp for its state, 0 = never. Default 60 s (Candela without state feedback: 0).

## Test utility

`tools/yeelight_test.py` talks to a lamp directly from a Linux PC, without Home Assistant, and prints every packet. Useful to check a lamp before adding it, or to investigate a problem.

```bash
python3 -m venv .venv && .venv/bin/pip install bleak
.venv/bin/python tools/yeelight_test.py scan
.venv/bin/python tools/yeelight_test.py pair  F8:24:41:AA:BB:CC
.venv/bin/python tools/yeelight_test.py demo  F8:24:41:AA:BB:CC
.venv/bin/python tools/yeelight_test.py brightness F8:24:41:AA:BB:CC 30
.venv/bin/python tools/yeelight_test.py --help
```

The Candela defaults to write-only mode. `--notify` forces the subscription, which reproduces the 30 s stall.

## Debug logging

```yaml
logger:
  logs:
    custom_components.yeelight_ble: debug
    bleak_retry_connector: debug
```

Every packet is logged as `->` (sent) or `<-` (received).

## Development

```bash
pip install pytest-homeassistant-custom-component
pytest
```

The tests cover packet encoding (checked against real lamp traffic), the connection logic with a fake lamp, the config flow, and the light entity. They need Python 3.14 for current Home Assistant.

## Protocol summary

All packets are 18 bytes: `0x43`, a command code, then the payload, zero padded. Commands are written to `aa7d3f34-2d4f-41e0-807f-52fbf8cf7443`; replies are notified on `8f65073d-9f57-4aaa-afea-397d19d5bbeb`.

| Command | Bytes |
|---|---|
| pair | `43 67 02` → reply `43 63 <status>`: 01 press button, 02 ok, 03 failed, 04 already paired |
| on / off | `43 40 01` / `43 40 02` |
| brightness 1–100 | `43 42 <pct>` |
| white | `43 43 <kelvin hi> <kelvin lo> <pct>` |
| colour | `43 41 <r> <g> <b> 01 <pct>` |
| get state | `43 44 02` → Bedside `43 45 <on> <mode> <r> <g> <b> <w> <pct> <k hi> <k lo>`; Candela `43 45 <on> <pct> <mode>` |
| version | `43 5c` → `43 5d ...` |
| Candela battery | `43 a0` → `43 a1 <status> <percent> <value a: 2 bytes> <value b: 2 bytes>`; the percent reads 100 almost to the end; status 02 = on the charger, 03 = on battery; value b falls from ~2070 (full) to ~1850 (lamp switches off), and reads ~2090–2280 while charging |
| Candela set mode | `43 4a <mode> 01 01`; state reply mode byte: 2 = steady, 3 = flow (candle flicker). Mode 2 started the flicker once in early tests but is ignored since; 0 and 3 make the lamp drop the connection |
