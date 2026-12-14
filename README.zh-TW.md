# Roon Cover Display

[English](README.md) | 繁體中文

將 Roon 播放區域（Zone）目前正在播放的專輯封面、景深模糊背景與曲目資訊，即時投放至區域網路內的 Chromecast 裝置顯示。

## 功能特色

- **兩種投放模式（可在 Roon 設定中即時切換）**：
  - **Web (Smooth)** *（預設）*：透過 `DashCast`（`84912283`）投放內建 HTML5／SSE 顯示頁面。同一張專輯切換曲目時，專輯封面與模糊背景完全不會閃爍或重新載入，僅平滑淡入淡出更新曲名、演出者與暫停標示，並內建與 Roon `seek_position` 同步的即時進度條。切換不同專輯時會平滑交叉淡化封面與背景；若裝置不支援 DashCast 則自動退回 Image 模式。
  - **Image (JPEG)**：透過 Pillow 算繪高解析度（`1080p` / `4K`）JPEG 畫面，使用 Chromecast 內建的 `DefaultMediaReceiver`（`CC1AD845`）投放，並具備 LRU 基底畫布快取（同專輯換曲時 1080p 提速 `7.4×`、4K 提速 `7.9×`）。
- **原生 Roon 擴充套件設定介面與即時狀態**：直接在 Roon Remote App（**設定 → 擴充功能 → Roon Cover Display → 設定**）選擇目標 Chromecast、自動追蹤或指定播放區域、投放模式、進度條／解析度、待播清單（`Off` / `Inline`）、暫停標示、播放區域名稱與閒置逾時，儲存後不需重啟即刻生效。
- **播放停止／暫停後自動回到待機畫面**：超過設定的閒置時間後自動結束投放，並會先檢查目前作用中的是否為本服務的接收器（`DefaultMediaReceiver` 或 `DashCast`），絕不干擾電視上正在播放的 Netflix、YouTube 或 Spotify 等其他 App。
- **跨平台背景服務安裝工具**：內建 `service install` 指令，支援 **Linux（`systemd --user`）** 與 **macOS（`launchd`）**，另提供多架構 Linux Docker 映像檔。

---

## 安裝方式（macOS 與 Linux）

需安裝 **Python 3.11 以上版本**，且執行本程式的主機須與 Roon Server 及 Chromecast 位在**同一個區域網路（LAN）**。

### 推薦方式：使用 `uv` 或 `pipx`（macOS 與 Linux 皆適用）

```bash
# PyPI 上架後可直接安裝：
uv tool install roon-cover-display
# 或
pipx install roon-cover-display

# 或直接從 GitHub 安裝：
uv tool install git+https://github.com/leafy7382/roon-cover-display
```

### 從本機原始碼安裝

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

*（若 Debian／Ubuntu 未安裝 `python3-venv` 的 `ensurepip`，可改執行：`python3 -m venv --without-pip .venv && python3 -m pip --python .venv/bin/python install pip setuptools wheel && .venv/bin/pip install -e ".[dev]"`。）*

### Docker（適合 Linux 伺服器、Raspberry Pi、NAS）

```bash
docker run -d \
  --name roon-cover-display \
  --restart unless-stopped \
  --network host \
  -v roon-cover-display-config:/config \
  ghcr.io/leafy7382/roon-cover-display:latest
```

> **注意：** Linux 環境必須加上 `--network host`，Roon 的 UDP 探索（SOOD 多點傳送 `239.255.90.90:9003`）與 Chromecast mDNS 才能正常運作。**macOS** 請改用 `uv`／`pipx` 安裝（macOS 版 Docker Desktop 執行於 Linux 虛擬機內，無法直接轉發區網多點傳送封包）。

---

## 快速開始

### 方式 A：直接於 Roon Remote App 內設定（推薦）

1. 不帶任何參數直接啟動服務：
   ```bash
   roon-cover-display run
   ```
2. 開啟 **Roon** App，前往 **設定 → 擴充功能（Settings → Extensions）**：
   - 首次執行請點選 **Roon Cover Display** 旁的 **啟用（Enable）**。
   - 點選 **Roon Cover Display** 旁的 **設定（Settings）**，即可挑選區網內自動搜尋到的 Chromecast 裝置（或輸入自訂 IP）、選擇 **Auto (Active)** 自動追蹤目前播放區或鎖定特定房間、切換 **Web (Smooth)** / **Image (JPEG)**、開關進度條／暫停標示／區域名稱、調整閒置逾時秒數，或暫時停用投放。
   - 點選 **儲存（Save）** 後，設定會自動保存至 `~/.config/roon-cover-display/settings.json`，並**即時熱套用**不需重新啟動。

### 方式 B：使用指令列參數或 TOML 設定檔

```bash
# 掃描區網內的 Chromecast、Roon Core 與所有 Roon 播放區域
roon-cover-display discover --zones

# 直接以指令列參數執行
roon-cover-display run --chromecast "SONY XRM-65X90L"
roon-cover-display run --chromecast 192.168.1.209 --zone "Living Room"

# 或複製並編輯範例設定檔
cp config.example.toml config.toml
roon-cover-display run --config config.toml
```

服務執行期間，也可以直接用任何瀏覽器開啟 `http://<主機-IP>:8765/` 檢視即時 Web 畫面（或使用 `roon-cover-display preview` 在離線環境產出預覽 JPEG）。

---

## 設定為開機自動執行的背景服務（macOS 與 Linux）

透過單一指令即可安裝並啟動使用者層級背景服務：

```bash
# Linux：建立並啟用 ~/.config/systemd/user/roon-cover-display.service
# macOS：建立並載入 ~/Library/LaunchAgents/com.local.roon-cover-display.plist
roon-cover-display service install

# 選用：先預覽產生的設定內容而不實際安裝
roon-cover-display service install --dry-run

# 查看狀態或移除背景服務
roon-cover-display service status
roon-cover-display service uninstall
```

- **Linux 提醒（無螢幕伺服器）：** 可執行 `loginctl enable-linger $USER`，讓系統開機未登入時也能自動啟動服務；若主機有啟用防火牆（`ufw` / `nftables`），請放行區網連入 TCP 連接埠 `8765`。
- **macOS 提醒（Sequoia／防火牆）：** 首次啟動若 macOS 跳出「允許取用區域網路」或「允許傳入網路連線」提示，請點選 **允許（Allow）**，讓 Chromecast 能讀取 `8765` 埠的封面並正常執行 mDNS／SOOD 裝置探索。

---

## 環境變數覆寫

設定優先順序：預設值 < `config.toml` < `ROON_DISPLAY_*` 環境變數 < 指令列參數（透過 Roon 擴充套件設定介面儲存的值會持久化並於下次啟動時套用）：

- `ROON_DISPLAY_ZONE_NAME`
- `ROON_DISPLAY_ROON_HOST`、`ROON_DISPLAY_ROON_PORT`、`ROON_DISPLAY_STATE_FILE`、`ROON_DISPLAY_SETTINGS_FILE`
- `ROON_DISPLAY_CHROMECAST_NAME`、`ROON_DISPLAY_CHROMECAST_HOST`、`ROON_DISPLAY_CHROMECAST_PORT`
- `ROON_DISPLAY_CAST_MODE`、`ROON_DISPLAY_WIDTH`、`ROON_DISPLAY_HEIGHT`、`ROON_DISPLAY_JPEG_QUALITY`
- `ROON_DISPLAY_SHOW_PAUSED_BADGE`、`ROON_DISPLAY_SHOW_ZONE_NAME`、`ROON_DISPLAY_SHOW_PROGRESS_BAR`、`ROON_DISPLAY_SHOW_QUEUE`
- `ROON_DISPLAY_BIND_HOST`、`ROON_DISPLAY_PORT`、`ROON_DISPLAY_ADVERTISE_HOST`
- `ROON_DISPLAY_IDLE_TIMEOUT`、`ROON_DISPLAY_DEBOUNCE`

---

## 開發與測試

```bash
.venv/bin/pytest -v
```

## 授權條款

[MIT](LICENSE)
