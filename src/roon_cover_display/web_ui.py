"""Self-contained HTML/CSS/JS display page for smooth partial-update casting via DashCast + SSE."""

from __future__ import annotations

WEB_DISPLAY_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Roon Cover Display</title>
<style>
  :root {
    --text-primary: rgba(255, 255, 255, 0.98);
    --text-secondary: rgba(232, 238, 248, 0.90);
    --text-muted: rgba(188, 198, 216, 0.78);
    --accent: #7cc6ff;
    --amber-bg: rgba(245, 178, 66, 0.22);
    --amber-border: rgba(255, 200, 102, 0.72);
    --amber-text: #ffe0a0;
  }

  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
  }

  html, body {
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: linear-gradient(135deg, #1b2133 0%, #0b0d15 100%);
    color: var(--text-primary);
    font-family: -apple-system, BlinkMacSystemFont, "Roboto", "Segoe UI",
                 "Noto Sans", "Noto Sans CJK SC", "Noto Sans CJK TC",
                 "Noto Sans CJK JP", "DejaVu Sans", sans-serif;
    -webkit-font-smoothing: antialiased;
  }

  /* Dual-layer blurred backdrop for seamless album-only crossfades */
  .backdrop {
    position: fixed;
    inset: 0;
    overflow: hidden;
    z-index: 0;
  }

  .bg-layer {
    position: absolute;
    inset: -8%;
    background-size: cover;
    background-position: center;
    filter: blur(68px) saturate(1.22) brightness(0.46);
    transform: scale(1.08);
    opacity: 0;
    transition: opacity 0.9s cubic-bezier(0.22, 1, 0.36, 1);
    will-change: opacity;
  }

  .bg-layer.active {
    opacity: 1;
  }

  .scrim {
    position: fixed;
    inset: 0;
    z-index: 1;
    background:
      linear-gradient(90deg, rgba(8, 10, 16, 0.30) 0%, rgba(8, 10, 16, 0.66) 100%),
      radial-gradient(ellipse at center, rgba(8, 10, 16, 0.0) 45%, rgba(6, 8, 14, 0.45) 100%);
  }

  .stage {
    position: relative;
    z-index: 2;
    width: 100%;
    height: 100%;
    display: flex;
    align-items: center;
    padding: 0 7.4vw;
    gap: 5.6vw;
  }

  /* Dual-layer rounded album art card */
  .cover-frame {
    position: relative;
    flex: 0 0 auto;
    width: min(68vh, 38vw);
    height: min(68vh, 38vw);
    border-radius: 2.2vmin;
    overflow: hidden;
    background: #1c202e;
    box-shadow:
      0 2.4vmin 7vmin rgba(0, 0, 0, 0.62),
      0 0.6vmin 2vmin rgba(0, 0, 0, 0.38);
  }

  .cover-frame::after {
    content: "";
    position: absolute;
    inset: 0;
    border-radius: inherit;
    border: 1.5px solid rgba(255, 255, 255, 0.16);
    pointer-events: none;
    z-index: 4;
  }

  .cover-layer {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    opacity: 0;
    transition: opacity 0.75s cubic-bezier(0.22, 1, 0.36, 1);
    will-change: opacity;
    z-index: 2;
  }

  .cover-layer.active {
    opacity: 1;
  }

  .cover-placeholder {
    position: absolute;
    inset: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1;
    background: radial-gradient(circle at 35% 30%, #262c40 0%, #161926 100%);
  }

  .cover-placeholder svg {
    width: 72%;
    height: 72%;
  }

  /* Metadata column */
  .info {
    flex: 1 1 auto;
    min-width: 0;
    display: flex;
    flex-direction: column;
    justify-content: center;
  }

  .status-row {
    display: flex;
    align-items: center;
    gap: 1.4vmin;
    margin-bottom: 2.6vmin;
    min-height: 4.2vmin;
    transition: opacity 0.25s ease;
  }

  .dot {
    width: 1.15vmin;
    height: 1.15vmin;
    border-radius: 50%;
    background: var(--accent);
    box-shadow: 0 0 1.4vmin rgba(124, 198, 255, 0.75);
    flex: 0 0 auto;
  }

  .status-prefix {
    font-size: clamp(14px, 2.55vmin, 32px);
    font-weight: 700;
    letter-spacing: 0.06em;
    color: rgba(190, 214, 240, 0.85);
    white-space: nowrap;
  }

  .status-zone {
    font-size: clamp(14px, 2.55vmin, 32px);
    font-weight: 700;
    color: rgba(246, 249, 255, 0.97);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .paused-pill {
    display: inline-flex;
    align-items: center;
    gap: 1.1vmin;
    padding: 0.75vmin 1.85vmin;
    border-radius: 999px;
    background: var(--amber-bg);
    border: 0.18vmin solid var(--amber-border);
    color: var(--amber-text);
    font-size: clamp(13px, 2.2vmin, 27px);
    font-weight: 700;
    letter-spacing: 0.08em;
    flex: 0 0 auto;
  }

  .pause-bars {
    display: inline-flex;
    gap: 0.38vmin;
    height: 1.85vmin;
    align-items: center;
  }

  .pause-bars span {
    display: block;
    width: 0.36vmin;
    height: 100%;
    border-radius: 0.18vmin;
    background: #ffd480;
  }

  .paused-on {
    font-size: clamp(14px, 2.55vmin, 32px);
    font-weight: 400;
    color: rgba(212, 222, 236, 0.78);
    margin-left: 0.4vmin;
    white-space: nowrap;
  }

  .hidden {
    display: none !important;
  }

  /* Smooth in-place track text crossfade */
  .meta-block {
    transition: opacity 0.26s ease, transform 0.26s cubic-bezier(0.22, 1, 0.36, 1);
    will-change: opacity, transform;
  }

  .meta-block.swapping {
    opacity: 0;
    transform: translateY(0.8vmin);
  }

  .title {
    font-size: clamp(26px, 5.7vmin, 72px);
    font-weight: 700;
    line-height: 1.18;
    color: var(--text-primary);
    text-shadow: 0 0.25vmin 0.9vmin rgba(0, 0, 0, 0.45);
    display: -webkit-box;
    -webkit-line-clamp: 3;
    -webkit-box-orient: vertical;
    overflow: hidden;
    word-break: break-word;
  }

  .title.compact {
    font-size: clamp(22px, 4.7vmin, 60px);
  }

  .artist {
    margin-top: 2.3vmin;
    font-size: clamp(18px, 3.55vmin, 45px);
    font-weight: 400;
    line-height: 1.28;
    color: var(--text-secondary);
    text-shadow: 0 0.2vmin 0.7vmin rgba(0, 0, 0, 0.38);
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }

  .album {
    margin-top: 1.2vmin;
    font-size: clamp(15px, 2.75vmin, 35px);
    font-weight: 400;
    line-height: 1.3;
    color: var(--text-muted);
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }

  /* Subtle live progress bar */
  .progress-wrap {
    margin-top: 3.4vmin;
    max-width: 92%;
    transition: opacity 0.3s ease;
  }

  .progress-track {
    width: 100%;
    height: 0.52vmin;
    min-height: 4px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.16);
    overflow: hidden;
  }

  .progress-fill {
    height: 100%;
    width: 0%;
    border-radius: 999px;
    background: linear-gradient(90deg, #7cc6ff 0%, #cde8ff 100%);
    transition: width 0.45s linear;
  }

  .progress-times {
    display: flex;
    justify-content: space-between;
    margin-top: 1.0vmin;
    font-size: clamp(12px, 1.95vmin, 24px);
    font-variant-numeric: tabular-nums;
    color: rgba(198, 210, 228, 0.72);
  }

  /* Tighter spacing when Minimal Inline Up Next queue is visible */
  .info.has-queue .status-row {
    margin-bottom: 1.9vmin;
  }
  .info.has-queue .title {
    font-size: clamp(24px, 4.9vmin, 60px);
  }
  .info.has-queue .title.compact {
    font-size: clamp(20px, 4.25vmin, 52px);
  }
  .info.has-queue .artist {
    margin-top: 1.6vmin;
    font-size: clamp(16px, 3.15vmin, 38px);
  }
  .info.has-queue .album {
    margin-top: 0.85vmin;
    font-size: clamp(14px, 2.45vmin, 30px);
  }
  .info.has-queue .progress-wrap {
    margin-top: 2.4vmin;
  }

  /* Minimal Inline Up Next Queue (Mockup 3) */
  .queue-section {
    margin-top: 2.1vmin;
    padding-top: 1.9vmin;
    max-width: 92%;
    border-top: 1px solid rgba(255, 255, 255, 0.14);
    transition: opacity 0.28s ease;
  }

  .queue-header {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    margin-bottom: 1.45vmin;
  }

  .queue-label {
    font-size: clamp(12px, 1.85vmin, 22px);
    font-weight: 700;
    letter-spacing: 0.08em;
    color: rgba(150, 202, 250, 0.88);
  }

  .queue-more {
    font-size: clamp(12px, 1.75vmin, 20px);
    color: rgba(176, 188, 208, 0.65);
  }

  .queue-list {
    display: flex;
    flex-direction: column;
    gap: 1.45vmin;
    transition: opacity 0.22s ease;
  }

  .queue-list.swapping {
    opacity: 0.15;
  }

  .queue-item {
    display: flex;
    align-items: center;
    gap: 1.75vmin;
    min-width: 0;
  }

  .queue-item.secondary {
    opacity: 0.62;
  }

  .queue-thumb-wrap {
    position: relative;
    flex: 0 0 auto;
    width: 6.2vmin;
    height: 6.2vmin;
    border-radius: 0.9vmin;
    overflow: hidden;
    background: #1d2232;
    box-shadow: 0 0.6vmin 1.8vmin rgba(0, 0, 0, 0.42);
    border: 1px solid rgba(255, 255, 255, 0.14);
  }

  .queue-item.secondary .queue-thumb-wrap {
    width: 5.3vmin;
    height: 5.3vmin;
  }

  .queue-thumb {
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }

  .queue-thumb-fallback {
    width: 100%;
    height: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
    background: radial-gradient(circle at 35% 30%, #2a3147 0%, #171b29 100%);
  }

  .queue-thumb-fallback svg {
    width: 68%;
    height: 68%;
  }

  .queue-meta {
    flex: 1 1 auto;
    min-width: 0;
  }

  .queue-title {
    font-size: clamp(14px, 2.2vmin, 26px);
    font-weight: 700;
    line-height: 1.24;
    color: rgba(246, 249, 255, 0.95);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .queue-item.secondary .queue-title {
    font-size: clamp(13px, 2.0vmin, 24px);
  }

  .queue-artist {
    margin-top: 0.25vmin;
    font-size: clamp(12px, 1.82vmin, 21px);
    line-height: 1.24;
    color: rgba(186, 198, 216, 0.78);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .queue-dur {
    flex: 0 0 auto;
    font-size: clamp(12px, 1.75vmin, 20px);
    font-variant-numeric: tabular-nums;
    color: rgba(176, 188, 208, 0.72);
    padding-left: 1.2vmin;
  }

  @media (max-aspect-ratio: 5/4) {
    .stage {
      flex-direction: column;
      justify-content: center;
      text-align: center;
      padding: 6vh 7vw;
      gap: 4vh;
    }
    .cover-frame {
      width: min(54vw, 44vh);
      height: min(54vw, 44vh);
    }
    .status-row {
      justify-content: center;
    }
    .progress-wrap,
    .queue-section {
      margin-left: auto;
      margin-right: auto;
      width: 100%;
    }
    .queue-meta {
      text-align: left;
    }
  }
</style>
</head>
<body>
  <div class="backdrop">
    <div id="bg-a" class="bg-layer"></div>
    <div id="bg-b" class="bg-layer"></div>
  </div>
  <div class="scrim"></div>

  <main class="stage">
    <div class="cover-frame">
      <div class="cover-placeholder" aria-hidden="true">
        <svg viewBox="0 0 200 200" fill="none">
          <circle cx="100" cy="100" r="76" fill="#12141d" stroke="#444c62" stroke-width="2.5"/>
          <circle cx="100" cy="100" r="64" stroke="#2d3244" stroke-width="1.2"/>
          <circle cx="100" cy="100" r="52" stroke="#2d3244" stroke-width="1.2"/>
          <circle cx="100" cy="100" r="40" stroke="#2d3244" stroke-width="1.2"/>
          <circle cx="100" cy="100" r="26" fill="#546ca8"/>
          <circle cx="100" cy="100" r="5" fill="#12141d"/>
        </svg>
      </div>
      <img id="cover-a" class="cover-layer" alt="">
      <img id="cover-b" class="cover-layer" alt="">
    </div>

    <section class="info">
      <div id="status-row" class="status-row">
        <span id="playing-dot" class="dot"></span>
        <span id="playing-prefix" class="status-prefix">NOW PLAYING</span>
        <span id="paused-pill" class="paused-pill hidden">
          <span class="pause-bars"><span></span><span></span></span>PAUSED
        </span>
        <span id="paused-on" class="paused-on hidden">on</span>
        <span id="status-zone" class="status-zone hidden"></span>
      </div>

      <div id="meta-block" class="meta-block">
        <h1 id="title" class="title">Waiting for Roon…</h1>
        <div id="artist" class="artist"></div>
        <div id="album" class="album"></div>
      </div>

      <div id="progress-wrap" class="progress-wrap hidden">
        <div class="progress-track">
          <div id="progress-fill" class="progress-fill"></div>
        </div>
        <div class="progress-times">
          <span id="time-elapsed">0:00</span>
          <span id="time-total">0:00</span>
        </div>
      </div>

      <div id="queue-section" class="queue-section hidden">
        <div class="queue-header">
          <span class="queue-label">UP NEXT</span>
          <span id="queue-more" class="queue-more hidden"></span>
        </div>
        <div id="queue-list" class="queue-list"></div>
      </div>
    </section>
  </main>

<script>
(() => {
  const bgLayers = [document.getElementById("bg-a"), document.getElementById("bg-b")];
  const coverLayers = [document.getElementById("cover-a"), document.getElementById("cover-b")];
  const playingDot = document.getElementById("playing-dot");
  const playingPrefix = document.getElementById("playing-prefix");
  const pausedPill = document.getElementById("paused-pill");
  const pausedOn = document.getElementById("paused-on");
  const statusZone = document.getElementById("status-zone");
  const metaBlock = document.getElementById("meta-block");
  const titleEl = document.getElementById("title");
  const artistEl = document.getElementById("artist");
  const albumEl = document.getElementById("album");
  const progressWrap = document.getElementById("progress-wrap");
  const progressFill = document.getElementById("progress-fill");
  const timeElapsedEl = document.getElementById("time-elapsed");
  const timeTotalEl = document.getElementById("time-total");
  const infoSection = document.querySelector(".info");
  const queueSection = document.getElementById("queue-section");
  const queueMoreEl = document.getElementById("queue-more");
  const queueListEl = document.getElementById("queue-list");

  const MINI_VINYL_SVG =
    '<div class="queue-thumb-fallback"><svg viewBox="0 0 100 100" fill="none">' +
    '<circle cx="50" cy="50" r="38" fill="#12141d" stroke="#444c62" stroke-width="2.5"/>' +
    '<circle cx="50" cy="50" r="14" fill="#546ca8"/>' +
    '<circle cx="50" cy="50" r="3.5" fill="#12141d"/></svg></div>';

  let activeArtIdx = 0;
  let currentImageKey = "__unset__";
  let currentTextSig = "";
  let currentQueueSig = "";
  let swapTimer = null;
  let queueSwapTimer = null;

  let playbackState = "stopped";
  let seekSeconds = 0;
  let lengthSeconds = 0;
  let showProgressBar = true;
  let lastSeekSyncMs = performance.now();

  function formatTime(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (n) => (n < 10 ? "0" + n : "" + n);
    return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${m}:${pad(r)}`;
  }

  function renderProgress() {
    if (!showProgressBar || !lengthSeconds || lengthSeconds <= 0) {
      progressWrap.classList.add("hidden");
      return;
    }
    progressWrap.classList.remove("hidden");
    let effective = seekSeconds;
    if (playbackState === "playing") {
      const dt = (performance.now() - lastSeekSyncMs) / 1000;
      effective = Math.min(lengthSeconds, seekSeconds + Math.max(0, dt));
    }
    const pct = Math.max(0, Math.min(100, (effective / lengthSeconds) * 100));
    progressFill.style.width = pct.toFixed(2) + "%";
    timeElapsedEl.textContent = formatTime(effective);
    timeTotalEl.textContent = formatTime(lengthSeconds);
  }

  function updateArtworkIfAlbumChanged(imageKey, coverUrl) {
    const normalizedKey = imageKey || "";
    // Partial update guarantee: never reload or flicker cover art when staying on the same album!
    if (normalizedKey === currentImageKey) {
      return;
    }
    currentImageKey = normalizedKey;

    if (!normalizedKey || !coverUrl) {
      coverLayers.forEach((el) => el.classList.remove("active"));
      bgLayers.forEach((el) => el.classList.remove("active"));
      return;
    }

    const nextIdx = 1 - activeArtIdx;
    const preloader = new Image();
    preloader.onload = () => {
      if (currentImageKey !== normalizedKey) return;
      const nextCover = coverLayers[nextIdx];
      const prevCover = coverLayers[activeArtIdx];
      const nextBg = bgLayers[nextIdx];
      const prevBg = bgLayers[activeArtIdx];

      nextCover.src = coverUrl;
      nextBg.style.backgroundImage = `url("${coverUrl}")`;

      requestAnimationFrame(() => {
        nextCover.classList.add("active");
        prevCover.classList.remove("active");
        nextBg.classList.add("active");
        prevBg.classList.remove("active");
        activeArtIdx = nextIdx;
      });
    };
    preloader.src = coverUrl;
  }

  function updateHeader(state) {
    const isPaused = state.state === "paused" && state.show_paused_badge !== false;
    const zone = state.show_zone_name !== false ? (state.zone_name || "").trim() : "";

    if (isPaused) {
      playingDot.classList.add("hidden");
      playingPrefix.classList.add("hidden");
      pausedPill.classList.remove("hidden");
      pausedOn.classList.toggle("hidden", !zone);
      statusZone.textContent = zone;
      statusZone.classList.toggle("hidden", !zone);
    } else {
      pausedPill.classList.add("hidden");
      pausedOn.classList.add("hidden");
      playingDot.classList.remove("hidden");
      playingPrefix.classList.remove("hidden");
      playingPrefix.textContent = zone ? "NOW PLAYING ON" : "NOW PLAYING";
      statusZone.textContent = zone;
      statusZone.classList.toggle("hidden", !zone);
    }
  }

  function applyTextNodes(title, artist, album) {
    titleEl.textContent = title || "Nothing Playing";
    titleEl.classList.toggle("compact", (title || "").length > 36);
    artistEl.textContent = artist || "";
    artistEl.classList.toggle("hidden", !artist);
    albumEl.textContent = album || "";
    albumEl.classList.toggle("hidden", !album);
  }

  function updateTextSmooth(title, artist, album) {
    const sig = `${title}\u0000${artist}\u0000${album}`;
    if (sig === currentTextSig) return;
    const isInitial = currentTextSig === "";
    currentTextSig = sig;

    if (swapTimer) {
      clearTimeout(swapTimer);
      swapTimer = null;
    }

    if (isInitial) {
      applyTextNodes(title, artist, album);
      return;
    }

    metaBlock.classList.add("swapping");
    swapTimer = setTimeout(() => {
      applyTextNodes(title, artist, album);
      metaBlock.classList.remove("swapping");
      swapTimer = null;
    }, 200);
  }

  function buildQueueDom(items) {
    queueListEl.textContent = "";
    items.slice(0, 2).forEach((item, idx) => {
      const row = document.createElement("div");
      row.className = idx === 0 ? "queue-item" : "queue-item secondary";

      const thumbWrap = document.createElement("div");
      thumbWrap.className = "queue-thumb-wrap";
      if (item.cover_url) {
        const img = document.createElement("img");
        img.className = "queue-thumb";
        img.src = item.cover_url;
        img.alt = "";
        thumbWrap.appendChild(img);
      } else {
        thumbWrap.innerHTML = MINI_VINYL_SVG;
      }

      const meta = document.createElement("div");
      meta.className = "queue-meta";
      const qTitle = document.createElement("div");
      qTitle.className = "queue-title";
      qTitle.textContent = item.title || "Unknown Track";
      meta.appendChild(qTitle);

      if (item.artist) {
        const qArtist = document.createElement("div");
        qArtist.className = "queue-artist";
        qArtist.textContent = item.artist;
        meta.appendChild(qArtist);
      }

      row.appendChild(thumbWrap);
      row.appendChild(meta);

      if (typeof item.length_seconds === "number" && item.length_seconds > 0) {
        const dur = document.createElement("div");
        dur.className = "queue-dur";
        dur.textContent = formatTime(item.length_seconds);
        row.appendChild(dur);
      }

      queueListEl.appendChild(row);
    });
  }

  function updateQueue(state) {
    const enabled = state.show_queue === true;
    const items = Array.isArray(state.queue_items) ? state.queue_items.slice(0, 2) : [];
    const more = typeof state.queue_more_count === "number" ? state.queue_more_count : 0;

    if (!enabled || items.length === 0) {
      queueSection.classList.add("hidden");
      infoSection.classList.remove("has-queue");
      currentQueueSig = "";
      return;
    }

    infoSection.classList.add("has-queue");
    queueSection.classList.remove("hidden");
    if (more > 0) {
      queueMoreEl.textContent = `+${more} more`;
      queueMoreEl.classList.remove("hidden");
    } else {
      queueMoreEl.classList.add("hidden");
    }

    const sig = JSON.stringify(items);
    if (sig === currentQueueSig) return;
    const isInitial = currentQueueSig === "";
    currentQueueSig = sig;

    if (queueSwapTimer) {
      clearTimeout(queueSwapTimer);
      queueSwapTimer = null;
    }

    if (isInitial) {
      buildQueueDom(items);
      return;
    }

    queueListEl.classList.add("swapping");
    queueSwapTimer = setTimeout(() => {
      buildQueueDom(items);
      queueListEl.classList.remove("swapping");
      queueSwapTimer = null;
    }, 180);
  }

  function applyFullState(state) {
    if (!state || typeof state !== "object") return;
    playbackState = state.state || "stopped";
    showProgressBar = state.show_progress_bar !== false;
    if (typeof state.seek_position === "number") {
      seekSeconds = state.seek_position;
      lastSeekSyncMs = performance.now();
    } else {
      seekSeconds = 0;
      lastSeekSyncMs = performance.now();
    }
    lengthSeconds = typeof state.length_seconds === "number" ? state.length_seconds : 0;

    updateHeader(state);
    updateArtworkIfAlbumChanged(state.image_key, state.cover_url);
    updateTextSmooth(state.title || "", state.artist || "", state.album || "");
    renderProgress();
    updateQueue(state);
  }

  function applySeek(data) {
    if (typeof data.seek_position === "number") {
      seekSeconds = data.seek_position;
      lastSeekSyncMs = performance.now();
    }
    if (typeof data.length_seconds === "number") {
      lengthSeconds = data.length_seconds;
    }
    renderProgress();
  }

  async function fetchInitialState() {
    try {
      const resp = await fetch("/api/state", { cache: "no-store" });
      if (resp.ok) {
        applyFullState(await resp.json());
      }
    } catch (_err) {}
  }

  function connectEvents() {
    const es = new EventSource("/events");
    es.addEventListener("state", (ev) => {
      try {
        applyFullState(JSON.parse(ev.data));
      } catch (_err) {}
    });
    es.addEventListener("seek", (ev) => {
      try {
        applySeek(JSON.parse(ev.data));
      } catch (_err) {}
    });
    es.onopen = () => {
      fetchInitialState();
    };
  }

  fetchInitialState();
  connectEvents();
  setInterval(renderProgress, 500);
})();
</script>
</body>
</html>
"""
