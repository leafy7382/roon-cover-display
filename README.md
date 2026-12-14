# Roon Cover Display

English | [繁體中文](README.zh-TW.md)

Display the now-playing album art, blurred backdrop, and track metadata from a Roon zone on a Chromecast device on your local network.

## Features

- **Two Cast modes (switchable live in Roon Settings)**:
  - **Web (Smooth)** *(default)*: Casts a self-contained HTML5/SSE display page via `DashCast` (`84912283`). Album cover art and blurred backdrop stay completely stationary across tracks on the same album while only the track title, artist, and paused pill crossfade smoothly in place—plus a live progress bar synced to Roon's `seek_position`. Crossfades artwork and backdrop smoothly when changing albums, and automatically falls back to Image mode if DashCast is unavailable.
  - **Image (JPEG)**: Pillow-rendered high-res (`1080p` / `4K`) JPEG frames via `DefaultMediaReceiver` (`CC1AD845`) with LRU base-canvas caching (`7.4×` faster at 1080p, `7.9×` faster at 4K on same-album track changes).
- **Native Roon Extension Settings UI & Status**: Configure target Chromecast, Auto/pinned Roon zone, Cast Mode, Progress Bar / Resolution, Up Next Queue (`Off` / `Inline`), Paused Badge, Zone Name, and Idle Timeout directly inside Roon Remote (**Settings → Extensions → Roon Cover Display → Settings**) with live hot-reload.
- **Automatic idle return to ambient mode**: Quits casting after a configurable pause/stop timeout, while checking that our receiver (`DefaultMediaReceiver` or `DashCast`) is still the active Chromecast app so other apps (Netflix, YouTube, Spotify, etc.) are never interrupted.
- **Cross-platform background service installer**: Built-in `service install` command for both **Linux (`systemd --user`)** and **macOS (`launchd`)**, plus a multi-arch Linux Docker image.

---

## Installation (macOS & Linux)

Requires **Python 3.11+** on a machine connected to the **same LAN** as your Roon Server and Chromecast.

### Recommended: `uv` or `pipx` (macOS & Linux)

```bash
# From PyPI (once published):
uv tool install roon-cover-display
# or
pipx install roon-cover-display

# Or directly from GitHub:
uv tool install git+https://github.com/leafy7382/roon-cover-display
```

### From a Local Clone

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

*(On Debian/Ubuntu without `python3-venv` ensurepip: `python3 -m venv --without-pip .venv && python3 -m pip --python .venv/bin/python install pip setuptools wheel && .venv/bin/pip install -e ".[dev]"`.)*

### Docker (Linux Servers, Raspberry Pi, NAS)

```bash
docker run -d \
  --name roon-cover-display \
  --restart unless-stopped \
  --network host \
  -v roon-cover-display-config:/config \
  ghcr.io/leafy7382/roon-cover-display:latest
```

> **Note:** `--network host` is required on Linux so Roon UDP discovery (SOOD multicast `239.255.90.90:9003`) and Chromecast mDNS reach your LAN. On **macOS**, use `uv`/`pipx` instead of Docker Desktop (macOS Docker runs inside a Linux VM that blocks LAN multicast).

---

## Quick Start

### Option A: Configure Directly in Roon Remote (Recommended)

1. Start the daemon (no arguments required):
   ```bash
   roon-cover-display run
   ```
2. Open the **Roon** app and go to **Settings → Extensions**:
   - Click **Enable** next to **Roon Cover Display** (first run only).
   - Click **Settings** next to **Roon Cover Display** to pick your discovered Chromecast device (or enter a custom IP), choose **Auto (Active)** or a specific Roon zone, switch between **Web (Smooth)** and **Image (JPEG)**, toggle the progress bar / paused badge / zone name, adjust the idle timeout, or pause casting.
   - Clicking **Save** persists settings to `~/.config/roon-cover-display/settings.json` and applies changes **live** without restarting.

### Option B: CLI Flags or TOML Config

```bash
# Discover LAN Chromecasts, Roon Cores, and Roon zones
roon-cover-display discover --zones

# Run directly with flags
roon-cover-display run --chromecast "SONY XRM-65X90L"
roon-cover-display run --chromecast 192.168.1.209 --zone "Living Room"

# Or copy and edit a config file
cp config.example.toml config.toml
roon-cover-display run --config config.toml
```

While running, you can also open the live Web display in any browser at `http://<host-ip>:8765/` (or preview an offline JPEG locally via `roon-cover-display preview`).

---

## Running in the Background (macOS & Linux)

Install and start as a user background service with a single command:

```bash
# Linux: installs & starts ~/.config/systemd/user/roon-cover-display.service
# macOS: installs & starts ~/Library/LaunchAgents/com.local.roon-cover-display.plist
roon-cover-display service install

# Optional: preview the generated unit/plist first
roon-cover-display service install --dry-run

# Inspect status or remove later
roon-cover-display service status
roon-cover-display service uninstall
```

- **Linux tip (headless servers):** Run `loginctl enable-linger $USER` so the user service starts at boot even when logged out. If you use a firewall (`ufw`/`nftables`), allow inbound LAN traffic on TCP port `8765`.
- **macOS tip (Sequoia / Firewall):** Click **Allow** when macOS prompts for **Local Network access** or **incoming network connections** for Python/Terminal so your Chromecast can fetch cover art from port `8765` and mDNS/SOOD discovery works.

---

## Environment Variable Overrides

Precedence: defaults < `config.toml` < `ROON_DISPLAY_*` env vars < CLI flags (with live overrides persisted from Roon Extension Settings):

- `ROON_DISPLAY_ZONE_NAME`
- `ROON_DISPLAY_ROON_HOST`, `ROON_DISPLAY_ROON_PORT`, `ROON_DISPLAY_STATE_FILE`, `ROON_DISPLAY_SETTINGS_FILE`
- `ROON_DISPLAY_CHROMECAST_NAME`, `ROON_DISPLAY_CHROMECAST_HOST`, `ROON_DISPLAY_CHROMECAST_PORT`
- `ROON_DISPLAY_CAST_MODE`, `ROON_DISPLAY_WIDTH`, `ROON_DISPLAY_HEIGHT`, `ROON_DISPLAY_JPEG_QUALITY`
- `ROON_DISPLAY_SHOW_PAUSED_BADGE`, `ROON_DISPLAY_SHOW_ZONE_NAME`, `ROON_DISPLAY_SHOW_PROGRESS_BAR`, `ROON_DISPLAY_SHOW_QUEUE`
- `ROON_DISPLAY_BIND_HOST`, `ROON_DISPLAY_PORT`, `ROON_DISPLAY_ADVERTISE_HOST`
- `ROON_DISPLAY_IDLE_TIMEOUT`, `ROON_DISPLAY_DEBOUNCE`

---

## Development & Testing

```bash
.venv/bin/pytest -v
```

## License

[MIT](LICENSE)
