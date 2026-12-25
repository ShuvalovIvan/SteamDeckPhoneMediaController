# Phone Media Controller

A [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) plugin for Steam Deck that controls media on a paired Android phone directly in Game Mode using the Steam Deck's back grip buttons and an integrated Quick Access Menu panel.

## Screenshots

![Phone Media Controller panel in Game Mode](assets/panel.jpg)

| Keybinds | Send to phone | Live Log |
| :---: | :---: | :---: |
| ![Customizable keybinds](assets/keybinds.jpg) | ![Send to phone section](assets/send-to-phone.jpg) | ![Live event log](assets/log.jpg) |

**Install:** Download the ZIP from the [latest release](https://github.com/ShuvalovIvan/SteamDeckPhoneMediaController/releases/latest), then in Decky go to **Settings → Developer → Install Plugin from ZIP**.

## Features

- **Event-driven back buttons (no polling):** Uses Steam's `SteamInputManager.StartControllerStateFlow` and `RegisterForNotifyButtonStateChanged` notifications (dynamically located from Steam's loaded JS chunks — no hardcoded chunk hash).
- **KDE Connect over the user D-Bus session:** Starts `/usr/bin/kdeconnectd --replace` with `QT_QPA_PLATFORM=offscreen` on `/run/user/<uid>/bus` only while the plugin toggle is enabled, and stops only the process it launched when turned off or unloaded.
- **Smart seeking:**
  - Rapid repeat presses add up into a single jump (e.g., three quick presses at 10s = `+30s`; opposite presses cancel out).
  - Tries relative MPRIS `Seek` first, verifies playback `Position` actually moved, and automatically switches to MPRIS `SetPosition` for players like YouTube on Android that silently ignore relative `Seek` (cached per player for instant follow-up presses).
  - Falls back to ADB keyevents `21` (back) and `22` (forward) if MPRIS seeking fails or `CanSeek` is false. Keyevents `89` and `90` are intentionally never used.
- **Phone volume & mute:** Adjusts phone media volume via MPRIS `Volume` (with ADB `cmd media_session volume --stream 3` fallback). Default step is `4%` (matches 1 discrete step on Pixel's 0–25 scale). Mute/Unmute restores the exact previous volume.
- **In-panel media controls:** Now-playing title/artist, debounced seek bar (`SetPosition`, disabled when `CanSeek` is false), Previous / Skip back / Play-Pause / Skip forward / Next buttons, discrete volume `-` / `Mute` / `+` buttons, skip length (`5s`–`60s`), volume step (`4%`–`20%`), and a live log.
- **Send to phone (`send_to_phone.py`):** Lists video files recursively from a configurable folder (default `~/Videos`, newest first). Checks phone free space before pushing via `adb push` to `/sdcard/Movies/` with live progress and cancel (deleting partial files on failure or cancel), supports optional **Play after sending** with the right MIME type (`.mp4`, `.mkv`, `.webm`, etc.), falls back to KDE Connect sharing without auto-play when ADB isn't connected, and includes **Open copied link on phone** (`http`/`https` only). Media buttons keep working during transfers.
- **Minimal background work:** No polling loop when disabled or when the Quick Access Menu is closed. Progress interpolation (`1s`) and sync (`3s`) run only while the panel is open.
- **Customizable back-button gestures:** Supports single presses, cross-hand chords (hold a modifier and tap another grip repeatedly), long presses (`≥ 450 ms`), and double taps (`≤ 280 ms`) across all 8 actions, with automatic swap on conflict and a `Reset defaults` button.

## Default Controls

| Physical Back Grip | Action | Behavior |
|---|---|---|
| **L5** | Seek back | 0 ms instant; rapid presses add up |
| **R5** | Seek forward | 0 ms instant; rapid presses add up |
| **R4** | Play / Pause | 0 ms instant |
| **L4** (tap alone) | Mute / Unmute | Fires on release if no chord ran |
| **L4 + R4** (upper right) | Volume up | Hold `L4`, tap `R4` repeatedly |
| **L4 + R5** (lower right) | Volume down | Hold `L4`, tap `R5` repeatedly |
| *Unbound* | Next / Previous track | Available in **Customize keybinds** |

> **Note:** On Steam Deck, Steam's protobuf button fields (`l4`/`l5`/`r4`/`r5`) are inverted relative to the molded physical grip labels. This plugin maps them to match the physical labels (`l5 → L4`, `l4 → L5`, `r5 → R4`, `r4 → R5`).

## Known Tradeoffs & Requirements

- **Pass-through inputs:** Steam's button state notification observes raw grip presses and does not consume them from running games. Leave grips unbound in a game's Steam Input layout if you don't want both the game and your phone to react.
- **Single-phone / single-player selection:** Automatically targets the first reachable paired `phone` device with an active MPRIS player.
- **KDE Connect plugin conflicts:** Avoid running another Decky plugin that manages `kdeconnectd` at the same time (both would compete for port `1716`).
- **SteamOS updates:** Because Valve removed `SteamClient.Input.RegisterForControllerStateChanges`, this plugin relies on Steam's internal `SteamInputManager` module, which may change in future SteamOS updates.

## Setup

### 1. Pair your phone with KDE Connect
1. Install **KDE Connect** on your Android phone and on Steam Deck (already included in SteamOS).
2. Pair your phone with your Steam Deck in Desktop Mode (and grant notification/media permissions on Android).
3. Close any nested-desktop `kdeconnect-app` window when using Game Mode so it doesn't bind port `1716` on a separate D-Bus session.

### 2. Optional: Enable ADB fallback (Wireless Debugging)
You only need ADB if you want the keyevent `21`/`22` fallback when MPRIS seeking fails:
1. Install Google's Android `platform-tools` in user space (survives SteamOS updates):
   ```bash
   mkdir -p ~/.local/opt ~/.local/bin
   curl -fsSL -o /tmp/platform-tools.zip https://dl.google.com/android/repository/platform-tools-latest-linux.zip
   unzip -q /tmp/platform-tools.zip -d ~/.local/opt
   rm -f /tmp/platform-tools.zip
   ln -sf ~/.local/opt/platform-tools/adb ~/.local/bin/adb
   ```
   The plugin checks `PATH`, `~/.local/bin/adb`, and `~/.local/opt/platform-tools/adb`.
2. Enable **Wireless debugging** on Android, tap **Pair device with pairing code**, and run:
   ```bash
   ~/.local/bin/adb pair PHONE_LAN_IP:PAIR_PORT 6_DIGIT_CODE
   ```
   Once paired, `adb`'s built-in mDNS discovery automatically reconnects whenever both devices are on the same Wi-Fi. When multiple transports appear (IP + mDNS), the plugin passes `-s <serial>` automatically.

## Development & Building

```bash
pnpm install
npx tsc --noEmit --skipLibCheck
pnpm run build
```

> Note: Submission to the official Decky Plugin Store expects `pnpm` v9 in CI.

### Packaging for Decky Loader

Create a zip with a single top-level folder containing `plugin.json`, `package.json`, `main.py`, `LICENSE`, and `dist/`:

```text
phone-media-controller/
├── dist/
│   ├── index.js
│   └── index.js.map
├── kdeconnect_session.py
├── LICENSE
├── main.py
├── package.json
├── plugin.json
└── send_to_phone.py
```

Install via Decky's **Settings → Developer → Install Plugin from ZIP**, or copy into `~/homebrew/plugins/` and restart `plugin_loader`:

```bash
sudo rm -rf ~/homebrew/plugins/phone-media-controller
sudo cp -r phone-media-controller ~/homebrew/plugins/
sudo systemctl restart plugin_loader
```

## License

Built from [SteamDeckHomebrew/decky-plugin-template](https://github.com/SteamDeckHomebrew/decky-plugin-template). See [LICENSE](LICENSE) (BSD-3-Clause).
