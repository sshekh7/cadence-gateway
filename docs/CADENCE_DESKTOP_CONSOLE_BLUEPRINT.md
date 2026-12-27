# Cadence Desktop Console & Management UI — Step-by-Step Build Blueprint

> **Purpose:** Complete, deterministic, micro-step implementation guide for building the first-party **Cadence Console** (React + TypeScript + Vite + Tailwind + **Tauri v2**), backed by `cadence-gateway` (`FastAPI` + `taste.db`). Designed so any local coding agent can execute one micro-step at a time with full architectural, schema, API, and design-system clarity.

---

## 0. Guiding Principles & Toolchain Baseline

### Verified Host Toolchain (Ready)
- **Python:** `.venv` at `C:\Users\Test\Desktop\cadence-gateway\.venv\Scripts\python.exe` (Python 3.11+, FastAPI, `pytest`)
- **Node / npm:** `v25.2.1` / `11.6.2`
- **Rust / Cargo:** `rustc 1.100.0` / `cargo 1.100.0`

### Product & Design Bar (First-Party Cadence Feel)
- **Not a generic admin panel.** This must feel like a first-party desktop companion to `cadence-ios` (comparable in polish to Spotify Desktop, Apple Music, or Linear).
- **App-shell ergonomics:**
  - Fixed 240px translucent left sidebar + fluid main workspace + sticky top context bar (`height: 52px`).
  - `user-select: none` on navigation, buttons, headers, and badges; `user-select: text` only on logs, URLs, and inputs.
  - `font-variant-numeric: tabular-nums` on every duration, bitrate, count, affinity score, timestamp, and byte counter.
  - Keyboard-first navigation (`Ctrl/Cmd+K` command palette / quick view switcher, `Escape` closes drawers/modals).
  - Native OS window chrome (`titleBarStyle: "Overlay"` on macOS; custom-styled dark/light header + system tray close-to-tray on Windows/Linux).
- **Exact Cadence Design Tokens** (sourced from `cadence-ios/cadence/cadence/Theme/CadenceTheme.swift`):

| Token | Dark Mode | Light Mode | Usage |
| :--- | :--- | :--- | :--- |
| `--bg-canvas` | `#0B0B0D` | `#F8F8F9` | Root app background |
| `--bg-surface` | `#16171B` | `#FFFFFF` | Cards, panels, table containers |
| `--bg-elevated` | `#22232A` | `#F2F2F4` | Hover states, inputs, pills, active sidebar row |
| `--border` | `#2D2E38` | `#E5E6EB` | Crisp 1px hairline borders |
| `--text-primary` | `#F7F8FA` | `#121316` | Headings, primary labels |
| `--text-muted` | `#8D909D` | `#6B6D76` | Subtitles, metadata, table headers |
| `--status-success` | `#2A8C4E` | `#135E28` | Online / completed / active indicators |
| `--status-danger` | `#FF453A` | `#D92C20` | Errors / skips / bans / purge |
| `--status-warn` | `#F59E0B` | `#D97706` | Warnings / cooldowns / delayed tasks |

- **Selectable Accent Presets** (matching `CadenceAccentPreset` in `CadenceTheme.swift` — persisted in `localStorage` alongside Dark/Light/System theme toggle):
  - `Obsidian & Gold` (Default): Dark `#FFFFFF` (gold highlight `#9A7640`), Light `#1C1D22`
  - `Warm Brass`: Dark `#D49B54`, Light `#A86E32`
  - `Studio Slate`: Dark `#7FA0BD`, Light `#435D75`
  - `Vinyl Ruby`: Dark `#DE1A35`, Light `#AC0000`
  - `Evergreen`: Dark `#48B868`, Light `#135E28`

### Target Directory Layout
```
cadence-gateway/
├── cadence_gateway/
│   ├── taste/
│   │   ├── store.py                 # Extend with history, sessions, track/artist overrides, metadata backfill
│   │   └── ...
│   └── web/
│       ├── routes.py                # Serve SPA static/ + add Management API endpoints
│       └── static/                  # Compiled Vite output (index.html + assets/)
├── web-ui/                          # React + TypeScript + Vite + Tailwind source
│   ├── src/
│   │   ├── api/                     # Typed fetch client + SSE log stream hook
│   │   ├── components/              # AppShell, Sidebar, DataTable, Drawer, CommandPalette, PairingModal
│   │   ├── pages/                   # Overview, History, Taste, ConnectMigrate, StorageSettings
│   │   ├── theme/                   # Cadence tokens + Dark/Light + AccentPreset provider
│   │   ├── App.tsx
│   │   └── main.tsx
│   ├── src-tauri/                   # Tauri v2 Rust wrapper (native window, tray, Python sidecar)
│   ├── package.json
│   └── vite.config.ts
└── tests/
```

---

## Micro-Step 1: Fix Fast-Skip Metadata Gap & Add `taste.db` Control/History Layer (Backend)

### Goal
Ensure every track entering `taste.db` has full artist/title/genre metadata (fixing the bug where fast-skipped local Navidrome tracks had blank `artist`/`title`), add a `banned` / `manual_boost` override mechanism, and expose clean read/write methods on `TasteStore`.

### Files to Modify
1. `cadence_gateway/taste/store.py`
   - **Schema migration (safe `ALTER TABLE` in `_create_schema` via `PRAGMA table_info(track_stats)`):**
     - Add `banned INTEGER NOT NULL DEFAULT 0` and `manual_boost REAL NOT NULL DEFAULT 0.0` to `track_stats`.
     - Add `banned INTEGER NOT NULL DEFAULT 0` and `manual_boost REAL NOT NULL DEFAULT 0.0` to `artist_stats`.
   - **New `TasteStore` methods:**
     - `get_history(limit: int = 100, offset: int = 0, event_type: str | None = None) -> list[dict[str, Any]]` — joins `play_events` with `track_stats` so each event returns `id`, `track_id`, `artist`, `title`, `album`, `genre`, `event_type`, `elapsed_sec`, `ts`, `starred`, `banned`.
     - `get_sessions(limit: int = 20, gap_seconds: float = 1800.0) -> list[dict[str, Any]]` — groups `play_events` (`play_start`, `play_complete`, `skip_early`, `star`) into chronological listening sessions split whenever `(prev_ts - next_ts) > gap_seconds`. Each session contains `sessionId`, `startedAt`, `endedAt`, `trackCount`, `completedCount`, `skipCount`, `events[]`.
     - `list_taste_tracks(limit: int = 100, offset: int = 0, sort: str = "affinity", search: str = "", filter_mode: str = "all") -> dict[str, Any]` — supports `sort` in `{"affinity", "recent", "skips", "plays"}` and `filter_mode` in `{"all", "starred", "skipped", "banned", "boosted"}`.
     - `list_taste_artists(limit: int = 100, search: str = "") -> list[dict[str, Any]]`
     - `set_track_override(track_id: str, *, action: Literal["forgive_skips", "ban", "unban", "boost", "reset_boost", "remove"]) -> dict[str, Any]`
       - `forgive_skips`: sets `skip_count = 0`, `last_skipped_at = 0`, recalculates positive baseline from plays/completes/stars.
       - `ban` / `unban`: toggles `banned = 1 / 0`.
       - `boost` / `reset_boost`: sets `manual_boost = +25.0` or `0.0`.
       - `remove`: deletes row from `track_stats`, `play_events`, and `co_play_edges` for `track_id`.
     - `set_artist_override(artist_norm: str, *, action: Literal["ban", "unban", "forgive_skips", "boost", "reset_boost"]) -> dict[str, Any]`
     - `list_similarity_cache(limit: int = 50) -> list[dict[str, Any]]` and `invalidate_similarity_cache(seed_key: str | None = None) -> int`
2. `cadence_gateway/taste/ranker.py`
   - Filter out any candidate where `t_stat.get("banned") == 1` or `a_stat.get("banned") == 1` **before** scoring (so banned tracks/artists never appear in `getSimilarSongs2`, `getRandomSongs`, or smart mixes).
   - Add `float(t_stat.get("manual_boost") or 0.0) + float(a_stat.get("manual_boost") or 0.0)` directly to `score`.
3. `cadence_gateway/subsonic/routes_system.py` (`/rest/scrobble`)
   - Fix blank metadata on fast-skipped local Navidrome tracks: when `tid` is local (does not start with `ext_`) and `rt.taste.get_track_stat(tid)` has empty `title` (or doesn't exist yet), resolve metadata via `resolve_seed_metadata(rt, tid)` **inline with a short timeout (`0.4s`) or before `on_scrobble`** (and cache local metadata in an in-memory dict so repeated plays don't re-query Navidrome).

### Verification (Step 1)
- Add unit tests in `tests/test_taste_phase1.py` (or `tests/test_taste_controls.py`) verifying:
  - `forgive_skips`, `ban`/`unban` (banned track excluded by `rank_candidates`), `boost`, `remove`.
  - `get_history` and `get_sessions` grouping across a 31-minute gap.
  - Local track `scrobble` populates `artist` and `title` in `track_stats`.
- Run: `.\.venv\Scripts\pytest.exe tests -q` (all tests must pass).

---

## Micro-Step 2: Add Management Console REST APIs + Pairing Metadata (Backend)

### Goal
Expose clean JSON endpoints in `cadence_gateway/web/routes.py` for History, Sessions, Taste Controls, Cache/Storage stats, YTM Connection status, and Local/Tailscale iOS Pairing info.

### Endpoints to Add in `cadence_gateway/web/routes.py`
1. `GET /api/cadence/pairing`
   - Returns LAN IP(s), local port (`rt.config.listen_port`), Tailscale hostname if `tailscale status --json` succeeds (cached/short 1s timeout), and ready-to-scan Subsonic URLs (`http://<lan_ip>:4533`, `https://<ts_dns>`).
2. `GET /api/cadence/history?limit=100&offset=0&eventType=`
   - Calls `rt.taste.get_history(...)`.
3. `GET /api/cadence/sessions?limit=20`
   - Calls `rt.taste.get_sessions(...)`.
4. `GET /api/cadence/taste/overview`
   - Returns `rt.taste.stats_summary()`, top 15 tracks, top 15 artists, top 10 genres, and `similarity_cache` count.
5. `GET /api/cadence/taste/tracks?limit=100&offset=0&sort=affinity&q=&filter=all`
   - Calls `rt.taste.list_taste_tracks(...)`.
6. `POST /api/cadence/taste/tracks/{track_id}/action`
   - Body: `{"action": "forgive_skips" | "ban" | "unban" | "boost" | "reset_boost" | "remove"}`.
7. `GET /api/cadence/taste/artists?limit=100&q=`
   - Calls `rt.taste.list_taste_artists(...)`.
8. `POST /api/cadence/taste/artists/{artist_norm}/action`
   - Body: `{"action": "ban" | "unban" | "forgive_skips" | "boost" | "reset_boost"}`.
9. `GET /api/cadence/taste/similar-cache` & `DELETE /api/cadence/taste/similar-cache?seedKey=`
   - Inspect or clear `similarity_cache`.
10. `GET /api/cadence/cache/stats`
    - Scans `audio_cache_dir`, `head_cache_dir`, `image_cache_dir` asynchronously (`asyncio.to_thread`) returning file counts, byte totals, `maxBytes`, and top cached tracks (joined with `rt.metadata.tracks` for human titles).
11. `POST /api/cadence/taste/ytm-sync` (Placeholder/Hook for Step 6)
    - Validates `cookies.txt` presence and tests InnerTube connectivity (`get_ytmusic_home_albums` / `ytmusicapi` history sync in Step 6).

### Verification (Step 2)
- Add FastAPI `TestClient` tests in `tests/test_management_api.py` covering every new `/api/cadence/*` route above (`200` and invalid `400` cases).
- Run: `.\.venv\Scripts\pytest.exe tests -q`.

---

## Micro-Step 3: Scaffold Vite + React + TypeScript + Tailwind SPA (`web-ui/`)

### Goal
Create the modern frontend project inside `cadence-gateway/web-ui/`, build the Cadence Design System CSS tokens, and wire `vite.config.ts` to proxy `/api` and `/rest` to `127.0.0.1:4533` during dev and build into `../cadence_gateway/web/static`.

### Commands & Files
1. Initialize in `C:\Users\Test\Desktop\cadence-gateway\web-ui\`:
   - Dependencies: `react`, `react-dom`, `lucide-react`, `qrcode.react` (for iOS pairing QR code).
   - DevDependencies: `vite`, `@vitejs/plugin-react`, `typescript`, `tailwindcss`, `@tailwindcss/vite`, `@types/react`, `@types/react-dom`.
2. `web-ui/vite.config.ts`:
   - `server.port = 5173`
   - `server.proxy = { "/api": "http://127.0.0.1:4533", "/rest": "http://127.0.0.1:4533" }`
   - `build.outDir = "../cadence_gateway/web/static"`, `build.emptyOutDir = true`
3. **Important Compatibility Check (`tests/test_step7_webui.py`):**
   - Look at `tests/test_step7_webui.py` lines 24–30: it checks `GET /`, `/dashboard`, `/cadence` for `"Cadence Gateway"`, `"/api/cadence/addons/soulseek"`, and `"/api/cadence/test-stream"`.
   - When updating `cadence_gateway/web/routes.py` to mount `/assets` (`StaticFiles`) and serve the Vite `index.html`, either:
     - Keep `legacy_index.html` or update `tests/test_step7_webui.py` intentionally so it tests the SPA HTML + asset loading properly (do not leave broken tests).
4. `web-ui/src/theme/ThemeProvider.tsx` & `web-ui/src/index.css`:
   - Define exact CSS variables from Section 0 (`--bg-canvas`, `--bg-surface`, `--bg-elevated`, `--border`, `--text-primary`, `--text-muted`, `--brand-primary`, `--on-brand-primary`, `--status-success`, `--status-danger`, `--status-warn`).
   - Support **Dark / Light / System** mode + all 5 **Cadence Accent Presets** (`Obsidian & Gold`, `Warm Brass`, `Studio Slate`, `Vinyl Ruby`, `Evergreen`).
5. `web-ui/src/api/client.ts`:
   - Typed wrapper around `/api/cadence/*` that supports **both** relative URLs (when served by FastAPI or Vite proxy) and an explicit `http://127.0.0.1:4533` base URL when running inside Tauri (`window.__TAURI_INTERNALS__`).

### Verification (Step 3)
- `cd web-ui && npm run build` exits `0` and emits `cadence_gateway/web/static/index.html` + `assets/`.
- `pytest tests -q` passes with FastAPI serving the new SPA.

---

## Micro-Step 4: Build First-Party App Shell & Overview / Live Pulse Page

### Goal
Build the signature Cadence Desktop Console shell and Overview dashboard.

### Components to Build
1. `AppShell.tsx` + `Sidebar.tsx`:
   - 240px left sidebar with subtle glass/surface separation, Cadence wordmark + live green/red gateway pulse dot, and 5 clean navigation sections:
     - **Overview** (`Activity`)
     - **History & Sessions** (`Clock`)
     - **Taste & Discovery** (`Sparkles`)
     - **Connect & Migrate** (`ArrowLeftRight`)
     - **Storage & Engine** (`SlidersHorizontal`)
   - Bottom sidebar footer: Dark/Light + Accent Preset quick selector, plus **Pair iOS Device** QR trigger.
   - `Cmd/Ctrl + K` Command Palette modal to jump to any tab, search tracks in `taste.db`, or trigger quick actions (`Purge Track`, `Clear Precache`, `Restart Navidrome`).
2. `OverviewPage.tsx`:
   - **4 Top KPI Cards** (crisp 1px border, `tabular-nums`, spark/status pills):
     - Gateway & Navidrome Health (`4533` / `4534` latency)
     - Audio Cache Footprint (`used GB / cacheMaxGb` progress bar + cached track count)
     - Precache Hit Efficiency (`P0` / `P1` completed vs skipped)
     - Taste Graph Scale (`events`, `tracks`, `coPlayEdges`, `similarCached`)
   - **Mobile Pairing Card:** LAN URL, Tailscale HTTPS URL, copy buttons, and crisp SVG QR code.
   - **Interactive Stream Diagnostic & Live SSE Console Drawer:** Test any query/URL (`/api/cadence/test-stream`) with step-by-step latency breakdown (`resolveMs`, `firstByteMs`, `source`, `cacheState`), plus collapsible live `/api/cadence/logs/stream` terminal.

### Verification (Step 4)
- `npm run build` passes with zero TypeScript errors.
- Manual check against running `cadence-gateway`: Overview KPIs, Pairing card, and live SSE logs render cleanly in both Dark & Light modes across all 5 accent presets.

---

## Micro-Step 5: Build Listening History, Sessions & Taste Control UI

### Goal
Give the user complete visibility and surgical control over what `cadence-gateway` knows and recommends.

### Views to Build
1. `HistoryPage.tsx`:
   - Segmented toggle: **Timeline** vs. **Sessions**
   - **Sessions View:** Expandable session cards (`Today 11:07 AM • 14 tracks • 11 completed • 3 early skips`) showing the exact playback chain ($A \to B \to C$) with badges:
     - Green pill: `Completed`
     - Red pill: `Skipped (6.6s)`
     - Gold/Accent pill: `Starred`
     - Muted pill: `Started`
   - **Timeline View:** Filterable (`All`, `Completed`, `Early Skips`, `Stars`) chronological log with instant search and row actions.
2. `TastePage.tsx`:
   - Segmented toggle: **Tracks**, **Artists**, **Similarity Cache**
   - **Tracks Table:** Searchable + filterable (`All`, `Starred`, `Skipped`, `Boosted`, `Banned`), sortable by Affinity, Plays, Skips, Recency.
   - **Per-Row Instant Controls (optimistic UI + toast feedback):**
     - **Forgive Skips** (clears skip penalty)
     - **Boost (+25)** / **Unboost**
     - **Ban** / **Unban** (immediately excludes from `rank_candidates`)
     - **Purge Audio Cache & Re-resolve** (`/api/cadence/cache/purge`)
     - **Remove from Taste DB**
   - **Similarity Cache Inspector:** Shows cached seed tracks, candidate counts, cache age, and **Refresh / Invalidate** button.

### Verification (Step 5)
- Clicking **Forgive Skips**, **Boost**, or **Ban** persists in `taste.db`, survives page reload, and immediately updates `rank_candidates` behavior.
- `npm run build` + `pytest tests -q` pass.

---

## Micro-Step 6: Connect & Migrate (YouTube Music + Spotify Importers) + Storage/Settings

### Goal
Build the external taste & migration workflows and clean engine configuration screens.

### Backend (`cadence_gateway/taste/importers.py` + `web/routes.py`)
1. **YouTube Music Connection (`cookies.txt` + Taste Sync):**
   - Upload/paste Netscape cookies (`POST /api/cadence/cookies`) + test YTM session (`POST /api/cadence/ytm/import-taste`).
   - Using authenticated InnerTube headers from `cookies.txt` (or `ytmusicapi` optional dependency), fetch YTM Liked Music, Playlists, and History, map to `ext_ytv_*`, and upsert into `taste.db` (`play_events` / `track_stats` / `artist_stats`).
2. **Spotify Day-1 File Importer (`POST /api/cadence/import/spotify-csv`):**
   - Accept **Soundiiz / TuneMyMusic / Exportify CSV or JSON** uploads, reconcile tracks against local Navidrome + Deezer/Apple/YTM via `PlaylistImporter`, create playlist / auto-star, and seed `taste.db`.
3. **Spotify Extended Streaming History ZIP Importer (`POST /api/cadence/import/spotify-history`):**
   - Parse `Streaming_History_Audio_*.json` inside uploaded `.zip` or `.json` files:
     - Map `skipped == true` or `ms_played < 30000` (when `reason_end == "fwdbtn"`) → `skip_early`
     - Map `ms_played >= 30000` / `reason_end == "trackdone"` → `play_complete` + `co_play_edges` across consecutive tracks within 30 minutes
     - Preserve original `ts` timestamp so 14-day half-life decay applies naturally!

### Frontend (`ConnectPage.tsx` + `SettingsPage.tsx`)
- `ConnectPage.tsx`:
  - **YouTube Music Card:** Connection status badge, drag-and-drop `cookies.txt` zone, **Sync YTM Taste & History** button with matched count summary.
  - **Spotify Migration Card:** Step 1 (Instant CSV/JSON/URL dropzone) + Step 2 (Extended History ZIP dropzone with progress/import summary).
  - **Playlist URL Importer:** Sleek UI wrapping existing `/api/cadence/playlists/inspect` + `/confirm`.
- `SettingsPage.tsx`:
  - Clean grouped preference panels (Apple System Settings / Linear style):
    - **Streaming & Tiers** (`primaryTiers` drag/reorder: `jiosaavn_320k`, `ytdlp_m4a`, `cacheMaxGb`, `metadataTtlDays`)
    - **Precache & Search** (`searchDebounceMs`, `queueLookahead`, `maxAlbumTracks`, `ytWorkers`)
    - **Add-Ons** (`Soulseek / slskd` enable/install/start/stop/delay + `Navidrome` status/start/stop)
    - **Cache Explorer** (`audio_cache`, `head_cache`, `image_cache` sizes + selective purge)

### Verification (Step 6)
- Unit tests in `tests/test_importers.py` for CSV import + sample `Streaming_History_Audio_*.json` replay into `taste.db` (verifying skip detection, co-play edges, and timestamp preservation).
- `npm run build` + `pytest tests -q` pass.

---

## Micro-Step 7: Tauri v2 Native Desktop Wrapper & Sidecar Packaging (Win / macOS / Linux)

### Goal
Wrap `web-ui/` in **Tauri v2** so users double-click a true native `.exe` / `.dmg` / `.AppImage` with system tray + auto-managed `cadence-gateway` sidecar.

### Files & Setup
1. Initialize Tauri v2 inside `cadence-gateway/web-ui/src-tauri/`:
   - Configure `tauri.conf.json`:
     - Product name: `Cadence`, identifier: `app.cadence.console`
     - Window: `width: 1240, height: 820, minWidth: 960, minHeight: 640`, `titleBarStyle: "Overlay"` (macOS), native theme sync.
     - `frontendDist: "../dist"` (or adjust `vite.config.ts` to output both to `dist/` and copy to `cadence_gateway/web/static/`, or build once and copy so both FastAPI web and Tauri bundle stay in sync).
   - **System Tray (`tray-icon`):**
     - Left-click / "Open Cadence Console" shows/focuses main window.
     - Window close (`CloseRequested`) hides to tray instead of killing the streaming server unless user clicks **Quit Cadence** in tray menu.
     - Tray status indicator: `Cadence Gateway: Running (:4533)`.
2. **Python Sidecar (`PyInstaller`):**
   - Bundle `cadence_gateway/__main__.py` via PyInstaller (`--onedir` or `--onefile`) named with Tauri target triples:
     - `src-tauri/binaries/cadence-gateway-x86_64-pc-windows-msvc.exe`
     - `src-tauri/binaries/cadence-gateway-aarch64-apple-darwin`
     - `src-tauri/binaries/cadence-gateway-x86_64-unknown-linux-gnu`
   - On Tauri startup (`setup` hook): check if `:4533` is already healthy (`/health`); if not, spawn the bundled sidecar (`tauri-plugin-shell`) and terminate it cleanly on tray Quit.
   - In dev mode (`cargo tauri dev`), skip spawning the sidecar if `http://127.0.0.1:4533/health` responds (so developers can keep running `.venv\Scripts\python.exe -m cadence_gateway` directly).

### Verification (Step 7)
- `cd web-ui && cargo check --manifest-path src-tauri/Cargo.toml` passes.
- `npx tauri dev` launches the native window showing live gateway data, and closing the window keeps `:4533` streaming in the tray.
- `npx tauri build` produces `.msi`/`.exe` on Windows (and `.dmg`/`.AppImage` via GitHub Actions matrix for macOS/Linux).
