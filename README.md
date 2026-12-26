# Phone Media Controller

A [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) plugin for Steam Deck that controls media on a paired Android phone directly in Game Mode using the Steam Deck's back grip buttons and an integrated Quick Access Menu panel.

## Screenshots

![Phone Media Controller panel in Game Mode](assets/panel.jpg)

| Keybinds | Send to phone | Live Log |
| :---: | :---: | :---: |
| ![Customizable keybinds](assets/keybinds.jpg) | ![Send to phone section](assets/send-to-phone.jpg) | ![Live event log](assets/log.jpg) |

**Install:** Download the ZIP from the [latest release](https://github.com/ShuvalovIvan/SteamDeckPhoneMediaController/releases/latest), then in Decky go to **Settings → Developer → Install Plugin from ZIP**.

## Features

- **Master `Enabled` switch + three method switches (v0.3.0):**
  - Keep a master **Enabled** toggle to turn the whole plugin on/off while remembering which methods you prefer.
  - Toggle **Use Bluetooth** (off by default), **Use KDE Connect**, and **Use ADB** separately. These control which methods this plugin uses (not SteamOS's own radios). Disabled methods are never contacted, started, or used as fallbacks.
  - Media actions use the first enabled method that works: **KDE Connect → Bluetooth → ADB**. Volume and mute use **Bluetooth → KDE Connect → ADB**.
  - The panel shows each method's status, which method is currently **In use**, and disables unsupported controls with a short reason.
  - Upgrading from earlier versions migrates your previous `enabled` state to KDE Connect and ADB while keeping Bluetooth off.
- **Bluetooth control (`bluetooth_transport.py`, BlueZ D-Bus signals):**
  - Uses `org.bluez.MediaPlayer1` for play/pause, title, artist, duration, and an approximate seek slider (no polling for media state; driven by `gdbus monitor --system --dest org.bluez`).
  - **Paused-burst seeking:** AVRCP has no absolute seek, so the slider sends skip presses. Rapid presses during playback can hang VLC for Android's audio output (its media session keeps claiming "playing"), so the plugin pauses, sends all presses at `80ms` spacing, plays again, then re-reads the real position and corrects it if needed. The step size is measured with one press the first time and shown as `~Xs/step`. A new drag, skip, or Play/Pause press cancels it. Rapid back-button skips are grouped the same way: audio pauses briefly and resumes about `0.7s` after the last press.
  - Warns in the panel if no audio comes back after seeking. Bluetooth can't restart a hung player without losing the video, so close and reopen it on the phone.
  - Uses AVRCP `Press` byte `73` (forward) and `72` (back) for skips (~10s each). Never uses `FastForward`, `Rewind`, `Next`, or `Previous` for skips.
  - Cross-checks BlueZ's `Status` with whether audio is actually streaming, because Android may never report a pause over Bluetooth. This keeps `Play` / `Pause` from getting stuck.
  - Controls volume through `org.bluez.MediaTransport1.Volume` (`uint16`, `0–127`).
  - Includes an always-visible **Phone audio** toggle (`Device1.Connect` / `Device1.Disconnect`) so you can route phone audio to/from the Deck independently of whether **Use Bluetooth** is handling media controls (for example, controlling with **KDE Connect** while listening through the Deck). Turning **Enabled** or **Use Bluetooth** off never drops your audio. Re-discovers changing object paths via `GetManagedObjects` (ignoring `/NowPlaying` and `/Filesystem`, and controlling only phones).
  - Hides Bluetooth MAC addresses from the panel and log.
  - > **Audio note:** Bluetooth media controls only exist while Bluetooth audio is connected, so phone audio will play through the Steam Deck.
- **Event-driven back buttons (no polling):** Uses Steam's `SteamInputManager.StartControllerStateFlow` and `RegisterForNotifyButtonStateChanged` notifications (dynamically located from Steam's loaded JS chunks — no hardcoded chunk hash).
- **Shared KDE Connect daemon (`kdeconnect_session.py`, `kdeconnect_transport.py`):** Finds and shares an existing user `kdeconnectd` session (preferring Nested Desktop's when several run), starts its own only if none responds, switches automatically when another appears, and only ever stops the process it started (never runs `pkill`). Strictly controls paired phones only — never a computer's media.
- **Sequential smart skipping:**
  - Skip presses that arrive while another is running are added up; KDE Connect gets them as one jump.
  - After a Bluetooth skip, compares playback `Position` with normal playback and only falls back to the next enabled method if it clearly didn't move (slow/missing updates never double-skip).
  - Over KDE Connect, jumps with `SetPosition`, because VLC and YouTube on Android silently ignore the relative `Seek`. Pings the phone first, since KDE Connect accepts commands for a phone that has just dropped off Wi-Fi.
  - Play/Pause over KDE Connect is confirmed by the phone. If it isn't, the next method asks for the same state instead of toggling. Other commands that time out are not repeated, so they can't run twice.
  - Some apps, such as YouTube, ignore Bluetooth skips. After two ignored skips, Bluetooth is not tried again on that track.
  - Falls back to ADB keyevents `21` (back) and `22` (forward) if enabled (`85` for play/pause, or `126`/`127` after another method tried). Doesn't skip while a home screen or file list is open. Keyevents `89` and `90` are intentionally never used.
  - If no enabled method can skip, tells you which method(s) didn't work (e.g., **"This app doesn't support skipping over Bluetooth. Try turning on Use KDE Connect or Use ADB."**).
- **Phone volume & mute:** Uses the first enabled method supporting volume (Bluetooth `MediaTransport1.Volume` → KDE Connect MPRIS `Volume` → ADB `cmd media_session volume --stream 3`). Default step is `4%`. Mute/Unmute restores the previous volume.
- **In-panel media controls:** Now-playing title/artist, Previous / Skip back / Play-Pause / Skip forward / Next buttons, discrete volume `-` / `Mute` / `+` buttons, volume step (`4%`–`20%`), and a collapsible live log. Exact draggable seeking (`SetPosition`) and **Skip length** (`5s`–`60s`) appear when KDE Connect is handling them; on Bluetooth alone, the seek slider is approximate (lands within about one skip step). Non-seekable players show a compact read-only progress bar.
- **Send to phone (`send_to_phone.py`):** Lists video files recursively from a configurable folder (default `~/Videos`, newest first). Checks phone free space before pushing via `adb push` to `/sdcard/Movies/` with live progress and cancel (deleting partial files on failure or cancel), supports optional **Play after sending** with the right MIME type (`.mp4`, `.mkv`, `.webm`, etc.), falls back to KDE Connect sharing without auto-play when ADB isn't connected or the copy fails, and includes **Open copied link on phone** (`http`/`https` only). Media buttons keep working during transfers.
- **Play from phone (`phone_library.py`):** Lists the videos already on the phone, grouped by folder with the newest first, and plays the one you pick. Opens in VLC if it's installed, otherwise in the phone's own choice of player. Needs ADB. If the phone is locked, it asks you to unlock it.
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

### 1. Optional: Use Bluetooth (default off)
1. Pair your Android phone with your Steam Deck in SteamOS Bluetooth settings.
2. Turn on **Use Bluetooth** in the plugin panel (this only lets the plugin use Bluetooth; your Deck pairing stays intact when turned off).
3. Use the **Phone audio** toggle to connect or disconnect your paired phone's audio. Controls work only while Bluetooth audio is connected, which plays phone audio through the Steam Deck.

### 2. KDE Connect
1. Install **KDE Connect** on your Android phone and on Steam Deck (already included in SteamOS).
2. Pair your phone with your Steam Deck in Desktop Mode (and grant notification/media permissions on Android).
3. The plugin automatically shares an existing `kdeconnectd` session (including Nested Desktop's) instead of starting a conflicting duplicate.

### 3. Optional: Enable ADB (Wireless Debugging)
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
├── adb_transport.py
├── bluetooth_transport.py
├── dist/
│   ├── index.js
│   └── index.js.map
├── kdeconnect_session.py
├── kdeconnect_transport.py
├── LICENSE
├── main.py
├── package.json
├── phone_library.py
├── plugin.json
├── README.md
├── send_to_phone.py
└── transport_base.py
```

Install via Decky's **Settings → Developer → Install Plugin from ZIP**, or copy into `~/homebrew/plugins/` and restart `plugin_loader`:

```bash
sudo rm -rf ~/homebrew/plugins/phone-media-controller
sudo cp -r phone-media-controller ~/homebrew/plugins/
sudo systemctl restart plugin_loader
```

## License

Built from [SteamDeckHomebrew/decky-plugin-template](https://github.com/SteamDeckHomebrew/decky-plugin-template). See [LICENSE](LICENSE) (BSD-3-Clause).
