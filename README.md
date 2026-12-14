# Roon Cover Display

Display the now-playing album art, blurred backdrop, and track metadata from a Roon zone on a Chromecast device on your local network.

## Features

- **Two Cast modes (switchable live in Roon Settings)**:
  - **Web (Smooth)** *(default)*: Casts a self-contained HTML5/SSE display page via `DashCast` (`84912283`). Album cover art and blurred backdrop stay completely stationary across tracks on the same album while only the track title/artist/paused badge crossfade smoothly in place—plus a live progress bar synced to Roon's `seek_position`. Crossfades artwork and backdrop smoothly when changing albums, and automatically falls back to Image mode if DashCast is unavailable.
  - **Image (JPEG)**: Pillow-rendered high-res (`1080p` / `4K`) JPEG frames via `DefaultMediaReceiver` (`CC1AD845`) with LRU base-canvas caching (`7.4×` faster at 1080p, `7.9×` faster at 4K on same-album track changes).
- **Native Roon Extension Settings UI & Status**: Configure target Chromecast, Auto/pinned Roon zone, Cast Mode, Progress Bar / Resolution, Paused Badge, Zone Name, and Idle Timeout directly inside Roon Remote (**Settings → Extensions → Roon Cover Display → Settings**) with live hot-reload.
- **Automatic idle return to ambient mode**: Quits casting after a configurable pause/stop timeout, while checking that our receiver (`DefaultMediaReceiver` or `DashCast`) is still the active Chromecast app so other apps (Netflix, YouTube, Spotify, etc.) are never interrupted.
- **LAN discovery & preview CLI**: Discover Chromecasts, Roon Cores, and Roon zones from the terminal, inspect the live display in any browser at `http://<host-ip>:8765/`, or render offline previews with `preview`.

## Installation

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

*(On Debian/Ubuntu without `python3-venv` ensurepip, bootstrap with `python3 -m venv --without-pip .venv && python3 -m pip --python .venv/bin/python install pip setuptools wheel && .venv/bin/pip install -e ".[dev]"`.)*

## Quick Start

### Option A: Configure Directly in Roon Remote (Recommended)

1. Start the daemon with no arguments needed:
   ```bash
   .venv/bin/roon-cover-display run
   ```
2. Open the **Roon** app and go to **Settings → Extensions**:
   - Click **Enable** next to **Roon Cover Display** (first run only).
   - Click **Settings** next to **Roon Cover Display** to pick your discovered Chromecast device (or enter a custom IP), choose **Auto** or a specific Roon zone, set resolution (`1080p`, `4K`, Nest Hub), toggle the paused badge / zone footer, adjust the idle timeout, or pause/resume casting.
   - Clicking **Save** applies changes **live** without restarting the daemon and persists them to `~/.config/roon-cover-display/settings.json`.

### Option B: CLI Flags or TOML Config

1. **Discover your Chromecast and Roon zones**:
   ```bash
   .venv/bin/roon-cover-display discover --zones
   ```

2. **Create a configuration file** (optional):
   ```bash
   cp config.example.toml config.toml
   ```
   Set `chromecast.friendly_name` (or `chromecast.host`), and optionally set `roon.zone_name` (omit it to automatically follow whichever Roon zone is currently playing).

3. **Run the display daemon**:
   ```bash
   .venv/bin/roon-cover-display run --config config.toml
   ```
   Or pass flags directly:
   ```bash
   .venv/bin/roon-cover-display run --chromecast 192.168.1.209
   .venv/bin/roon-cover-display run --zone "Living Room" --chromecast "SONY XRM-65X90L"
   ```

4. **Preview the rendered layout locally**:
   ```bash
   .venv/bin/roon-cover-display preview --image /path/to/cover.jpg --title "So What" --artist "Miles Davis" --album "Kind of Blue" --output preview.jpg
   ```
   While `run` is active, you can also view the latest rendered frame in any browser at `http://<host-ip>:8765/preview.jpg`.

## Environment Variable Overrides

All major settings can also be set via `ROON_DISPLAY_*` environment variables (precedence: defaults < `config.toml` < env vars < CLI flags):

- `ROON_DISPLAY_ZONE_NAME`
- `ROON_DISPLAY_ROON_HOST`, `ROON_DISPLAY_ROON_PORT`, `ROON_DISPLAY_STATE_FILE`
- `ROON_DISPLAY_CHROMECAST_NAME`, `ROON_DISPLAY_CHROMECAST_HOST`, `ROON_DISPLAY_CHROMECAST_PORT`
- `ROON_DISPLAY_CAST_MODE`, `ROON_DISPLAY_WIDTH`, `ROON_DISPLAY_HEIGHT`, `ROON_DISPLAY_JPEG_QUALITY`
- `ROON_DISPLAY_SHOW_PAUSED_BADGE`, `ROON_DISPLAY_SHOW_ZONE_NAME`, `ROON_DISPLAY_SHOW_PROGRESS_BAR`
- `ROON_DISPLAY_BIND_HOST`, `ROON_DISPLAY_PORT`, `ROON_DISPLAY_ADVERTISE_HOST`
- `ROON_DISPLAY_IDLE_TIMEOUT`, `ROON_DISPLAY_DEBOUNCE`

## Running as a systemd User Service

Create `~/.config/systemd/user/roon-cover-display.service`:

```ini
[Unit]
Description=Roon Cover Display for Chromecast
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/leafy/Projects/roon_cover_display
ExecStart=/home/leafy/Projects/roon_cover_display/.venv/bin/roon-cover-display run --config /home/leafy/Projects/roon_cover_display/config.toml
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

Then enable and start it:

```bash
systemctl --user daemon-reload
systemctl --user enable --now roon-cover-display.service
```

## Development & Testing

```bash
.venv/bin/pytest -v
```
