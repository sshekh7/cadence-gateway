# Cadence Master Project Architecture & Context Guide

> **Authoritative Context Document**: This document provides the complete technical architecture, operational model, subsystem mechanics, directory layouts, and execution instructions for **Cadence**. Any subsequent AI agent or engineer reading this file will have 100% of the context required to understand, debug, maintain, and extend the platform.

---

## 1. Executive Summary & Architecture Overview

**Cadence** is a self-hosted, cloud-federated music ecosystem designed to provide the frictionless experience of commercial streaming services (Apple Music, Spotify) while preserving local file ownership, lossless audio storage, and compatibility with native mobile audio players.

### High-Level Topology

```
┌────────────────────────────────────────────────────────────────────────┐
│                        NATIVE MOBILE CLIENTS                           │
│     (Amperfy / Feishin / Substreamer / play:Sub / Custom iOS App)      │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ OpenSubsonic API (Port 4533)
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                        CADENCE SMART GATEWAY                           │
│                 Python 3.11 / FastAPI (Port 4533)                      │
│                                                                        │
│  ├─ 350ms Asymmetric Search Debouncer (Keystroke Cancellation)         │
│  ├─ Multi-Catalog Blender (Navidrome + Apple Music + Deezer + YouTube) │
│  ├─ Dynamic Stream Resolver (JioSaavn 320k ➔ YTM ➔ yt-dlp)             │
│  ├─ Cache Manager & Windows Lock Guard (audio_cache / head_cache)      │
│  ├─ Secret Knock Cache Purge & Source Blacklisting (-500.0 penalty)    │
│  └─ Precache Lookahead (P0 Queue Pre-warming strictly on playback)     │
└───────────────────┬───────────────────────────────┬────────────────────┘
                    │ Port 4534                     │ Port 5030
                    ▼                               ▼
       ┌────────────────────────┐      ┌────────────────────────┐
       │   NAVIDROME BACKEND    │      │     SLSKD DAEMON       │
       │   Local Library Store  │      │     Soulseek P2P       │
       │   D:\Cadence\Library   │      │ 5-Min Delayed Watchdog │
       └────────────────────────┘      └────────────────────────┘
```

---

## 2. Ports & Service Responsibilities

| Service | Port | Host Binding | Role / Description |
| :--- | :--- | :--- | :--- |
| **Cadence Smart Gateway** | `4533` | `0.0.0.0:4533` | The primary entrypoint. Exposes standard OpenSubsonic API endpoints (`/rest/*` and `/rest/*.view`), web dashboard (`/dashboard`), cloud catalog blending, streaming orchestration, and cache management. |
| **Navidrome Backend** | `4534` | `127.0.0.1:4534` | Internal local library manager. Reads and scans lossless files stored in `D:\Cadence\Library`. The Gateway proxies local searches and local streams through here. |
| **Soulseek (`slskd`)** | `5030` | `127.0.0.1:5030` | Headless P2P Soulseek daemon. Supervised by the Gateway watchdog for automated lossless track acquisitions. |

---

## 3. Core Subsystems & Technical Mechanics

### A. Search & Catalog Blending (`cadence_gateway/catalog/`)
- **Federated Search (`/rest/search3.view`)**: Queries local Navidrome library in parallel with Apple Music (authoritative studio releases), Deezer, and YouTube Music.
- **Unified Deduping & Ranking**: Merges local files and virtual cloud tracks using normalized `(artist, title)` keys, duration gating, and album scoring.
- **Fast Autocomplete (`/rest/getSearchSuggestions.view`)**: Uses YouTube Music InnerTube suggestions API to provide instant phrase completions without consuming Deezer or Apple quotas while typing.

### B. 350ms Asymmetric Search Debouncing (`cadence_gateway/catalog/debouncer.py`)
To prevent mobile search-as-you-type keystrokes from spamming upstream APIs (triggering Apple 403/429 IP bans or YouTube bot challenges), the gateway uses an **asymmetric debouncer**:
1. **Short Query Gate ($\le 2$ characters)**:
   - Queries like `"i"` or `"in"` **never** query external cloud APIs. They return local Navidrome library matches in ~5ms.
2. **Freehand Typing Hold ($350\text{ ms}$)**:
   - Queries $\ge 3$ characters start an asynchronous hold window (`asyncio.wait_for(cancel_event.wait(), timeout=0.35)`).
   - If a new keystroke arrives before 350ms elapses, the previous request is **immediately superseded**: its external calls are aborted and it returns local results immediately.
   - When the user stops typing (e.g. at `"incredi"`), the 350ms timer completes, and the gateway executes the full cloud federated search.
3. **Suggestion Click Fast-Path ($0\text{ ms}$ delay)**:
   - The gateway records all suggestions returned via `getSearchSuggestions` in a 30-second sliding cache.
   - If incoming `search3.query` matches a recent suggestion, debounce delay is **0ms** (immediate cloud query).
4. **Re-Submit / Enter Key Fast-Path ($0\text{ ms}$ delay)**:
   - Re-submitting the same query (or pressing the virtual keyboard "Search" button) bypasses debounce with **0ms delay**.

### C. Streaming & Pre-warming Policy (`cadence_gateway/streaming/`, `routes_stream.py`)
- **Multi-Tier Resolution Pipeline**:
  $$\text{Local audio\_cache} \longrightarrow \text{JioSaavn (320 kbps AAC)} \longrightarrow \text{YouTube Music Song} \longrightarrow \text{yt-dlp M4A/HLS}$$
- **Search Pre-warming is Strictly Disabled**:
  - The gateway **never** pre-warms audio heads on search results. Typing generates zero background audio downloads.
- **Queue Lookahead (`PrecacheScheduler`)**:
  - Pre-warming **only** triggers when a track is actually played (`/rest/stream.view`).
  - When track $N$ begins playing, the scheduler looks ahead in the client's active play queue and pre-warms the first 512 KB (`head_cache`) of track $N+1$ and $N+2$ for instant, gapless track transitions.

### D. Secret Knock Cache Purge & Source Blacklisting (`routes_library.py`, `engine.py`, `cache.py`)
When a user encounters a bad audio match, wrong edition, or corrupted cache on mobile:
1. **Secret Knock Trigger**:
   - The user rapidly toggles Star $\rightarrow$ Unstar $\rightarrow$ Star (or Unstar $\rightarrow$ Star $\rightarrow$ Unstar) within **5.0 seconds** ($\ge 3$ alternating toggles).
   - **Anti-Flapping Guard**: Requires at least **120ms** separation between events and ignores duplicate states, preventing mobile cellular TCP retries from triggering false purges.
2. **Immediate Cache Purge**:
   - Audio files in `audio_cache` and prefixes in `head_cache` are deleted.
   - **Windows File Lock Handling**: If `unlink()` catches `PermissionError` (because the media player holds an active Windows file handle), it renames the file to `.stale_{timestamp}.m4a` and enqueues it in `_pending_deletes`. The track is added to `_banned_track_ids` so `find_full_track` never serves the stale file.
3. **Source Blacklisting**:
   - The previously resolved `videoId` is appended to `rejectedVideoIds` in virtual metadata.
   - Both `ytmusic.py` and `ytdlp_engine.py` candidate scoring functions penalize blacklisted IDs by **`-500.0` points**, instantly rejecting them and forcing the resolver to choose the next-best audio candidate.
4. **Web API Endpoint**:
   - `POST /api/cadence/cache/purge` accepts `{"trackId": "ext_..."}` or `{"query": "Artist - Title"}` for headless or workbench-triggered cache purging.

### E. 5-Minute Delayed Soulseek Acquisition (`watchdog.py`, `config.py`)
- **Scoping**: Only virtual cloud tracks (`ext_*`) that are starred or added to a user playlist are eligible for Soulseek P2P downloading.
- **5-Minute Holding Period (`soulseek_delay_seconds = 300`)**:
  - Newly starred tracks receive `addedAt = timestamp`.
  - `_pending_jobs()` requires `(now_ms - addedAt) >= 300,000` before dispatching a download.
  - If the user unstars the track or executes the secret knock within 5 minutes, the download job is cancelled or its timer is reset, preventing unwanted peer transfers.
  - `_worker_loop` uses `_time_until_next_eligible_job()` to automatically wake when delayed jobs mature without busy polling.

---

## 4. Key Paths & Directory Layout

### Codebase & Development Paths
```
C:\Users\Test\Desktop\cadence-gateway\
├── cadence_gateway/
│   ├── app.py                     # FastAPI application factory & lifespan
│   ├── config.py                  # GatewayConfig model (cadence.json mapping)
│   ├── catalog/                   # Cloud catalog federator & artwork
│   │   ├── debouncer.py           # 350ms asymmetric SearchDebounceCoordinator
│   │   ├── providers.py           # Apple Music, Deezer, YouTube API clients
│   │   ├── blending.py            # Result ranking, deduping, and ID conversion
│   │   └── service.py             # Catalog lifecycle manager
│   ├── streaming/                 # Audio pipeline & caching
│   │   ├── engine.py              # StreamEngine, target resolution, purge logic
│   │   ├── cache.py               # AudioCacheManager, Windows lock handling
│   │   ├── jiosaavn.py            # JioSaavn 320kbps decryptor & scorer
│   │   ├── ytmusic.py             # YouTube Music InnerTube search & scoring
│   │   └── ytdlp_engine.py        # yt-dlp fallback engine & cooldown manager
│   ├── precache/                  # Play queue lookahead & pre-warming
│   │   └── scheduler.py           # PrecacheScheduler (P0 queue, P1 browse)
│   ├── soulseek/                  # P2P automated acquisition
│   │   ├── client.py              # slskd HTTP API client & partial cleaner
│   │   ├── watchdog.py            # AcquisitionWatchdog (5m delay, peer failover)
│   │   └── ingestor.py            # File mover, tag editor, Navidrome trigger
│   ├── subsonic/                  # OpenSubsonic API routes
│   │   ├── routes_catalog.py      # /rest/search3, /rest/getSearchSuggestions
│   │   ├── routes_library.py      # /rest/star, /rest/unstar (Secret Knock)
│   │   ├── routes_stream.py       # /rest/stream, /rest/download
│   │   └── proxy.py               # Navidrome upstream proxy
│   └── web/                       # Embedded dashboard & diagnostic routes
├── tests/                         # Pytest test suite (49 passing tests)
│   ├── test_search_debouncer.py   # Tests for 350ms search debounce
│   ├── test_cache_purge_and_knock.py # Tests for knock, lock, blacklist, delay
│   └── test_step*.py              # Step verification suites
├── run.bat                        # Virtual environment runner
└── pyproject.toml                 # Dependencies & uv/pip packaging
```

### Runtime & Persistent Data Paths
```
%APPDATA%\cadence-gateway\ (C:\Users\Test\AppData\Roaming\cadence-gateway\)
├── cadence.json                   # Main gateway settings
├── virtual_metadata.json          # Cached tracks, albums, artists, rejectedVideoIds
├── acquisition_queue.json         # Soulseek download queue states
├── cookies.txt                    # YouTube cookies for bot bypass
├── audio_cache/                   # Full verified cached audio files (.m4a/.mp3)
└── head_cache/                    # 512KB pre-warmed audio prefix files (.head)

C:\Users\Test\navidrome\
├── navidrome.exe                  # Navidrome Windows binary (Port 4534)
├── navidrome.toml                 # Navidrome config (MusicFolder = D:\Cadence\Library)
└── data/                          # Navidrome SQLite database & cache

D:\Cadence\
└── Library\                       # Permanent local lossless audio library
    └── <Artist>\<Album>\<Track> - <Title>.<ext>
```

---

## 5. Operations & Execution Playbook

### 1-Click Launch (Recommended)
Double-click the shortcut on the Desktop:
**`C:\Users\Test\Desktop\combined cadence backend.bat`**

This script:
1. Clears any lingering processes on ports `4534` and `4533`.
2. Starts Navidrome (`navidrome.exe`) on `http://127.0.0.1:4534` minimized.
3. Starts Cadence Gateway on `http://0.0.0.0:4533` in the foreground with live console logs.
4. Automatically shuts down Navidrome when the console window is closed.

### Manual Terminal Commands

#### Start Navidrome (Port 4534):
```powershell
cd "C:\Users\Test\navidrome"
.\navidrome.exe --configfile navidrome.toml
```

#### Start Cadence Smart Gateway (Port 4533):
```powershell
cd "C:\Users\Test\Desktop\cadence-gateway"
.\.venv\Scripts\python.exe -m cadence_gateway
```

#### Run All Automated Tests:
```powershell
cd "C:\Users\Test\Desktop\cadence-gateway"
.\.venv\Scripts\pytest.exe
```
*(All 49 tests should pass).*

#### Stop / Terminate Running Instances:
```powershell
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 4533,4534 -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"
```

---

## 6. Subsonic Client Connection Settings

To connect **Amperfy**, **Feishin**, **Substreamer**, or **play:Sub**:

- **Server URL**: `http://<LAN_IP>:4533` (e.g. `http://192.168.1.90:4533`)
- **Username**: `admin`
- **Password**: configured Navidrome admin password
- **Server Type**: Subsonic / OpenSubsonic compatible

---

## 7. Configuration Reference (`cadence.json`)

Stored at `%APPDATA%\cadence-gateway\cadence.json`:

```json
{
  "listenHost": "0.0.0.0",
  "listenPort": 4533,
  "navidromeUrl": "http://127.0.0.1:4534",
  "cacheMaxGb": 25.0,
  "primaryTiers": ["jiosaavn_320k", "ytdlp_m4a"],
  "searchDebounceMs": 350,
  "soulseekDelaySeconds": 300,
  "metadataTtlDays": 30,
  "mdnsEnabled": true,
  "precache": {
    "headBytes": 524288,
    "maxAlbumTracks": 15,
    "ytWorkers": 2,
    "queueLookahead": 2,
    "longTrackMaxSeconds": 1500,
    "longTrackMaxMb": 100
  },
  "feed": {
    "blendCloudAlbums": true
  },
  "slskd": {
    "enabled": true,
    "url": "http://127.0.0.1:5030",
    "downloadsDir": "D:\\Cadence",
    "libraryDir": "D:\\Cadence\\Library"
  }
}
```
