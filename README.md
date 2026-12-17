# Yeelight Bluetooth Lamp for Home Assistant

Custom integration for the Bluetooth-only Yeelight lamps:

| Lamp | BLE name | Control | State shown in HA |
|---|---|---|---|
| **Candela** (YLFW01YL) | `yeelight_ms` | on/off, brightness, **Candle** flicker effect | last state set from HA (the lamp cannot report it, see below) |
| **Bedside lamp** (MJCTD01YL) | `XMCTD_*` | on/off, brightness, white 1700–6500 K, RGB | read from the lamp, polled |

Written from scratch. The protocol facts come from public sources and from tests on a real Candela.

## Why the Candela behaves differently

The Candela firmware never confirms the Bluetooth write that turns on notifications (the lamp's replies). Both BlueZ (Linux / HA OS) and ESPHome Bluetooth proxies wait for that confirmation. Meanwhile they queue every following command, then drop the link after the 30 s ATT timeout. This explains the "connected but not controllable" and constant reconnect problems seen with other integrations.

This integration never subscribes on the Candela. It only writes commands. The link stays stable and commands work right away. The cost is that the lamp cannot tell HA its state:

- HA shows the last state it set, and keeps it across restarts.
- The light is marked as *assumed state*, so the HA UI shows separate on/off buttons.
- A change made on the lamp itself (rotating or tapping it) is not seen by HA.
- The light is unavailable when HA no longer hears the lamp advertising.

## Candle effect (Candela)

Choose the **Candle** effect on the light to start the Candela's own built-in flicker. Choosing no effect, or changing the brightness, returns it to a steady light (that is how the lamp itself behaves).

## Installation

**With HACS (recommended)**

1. In HACS open the ⋮ menu → *Custom repositories*.
2. Repository: `https://github.com/semeniak-esp/ha-yeelight-ble`, type: *Integration* → *Add*.
3. Search for **Yeelight Bluetooth Lamp** in HACS, download it, and restart Home Assistant.

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=semeniak-esp&repository=ha-yeelight-ble&category=integration)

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

- **Keep the Bluetooth connection open**: faster response, but it permanently uses one connection slot of an ESPHome proxy (they have about 3). When off, the connection closes 20 s after the last command. Default: on for Bedside, off for Candela.
- **State poll interval** (Bedside only): how often to ask the lamp for its state. Default 60 s.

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
| Candela candle flicker | `43 4a 02 01 01` (any brightness command stops it; flow numbers 0 and 3 make the lamp drop the connection) |
