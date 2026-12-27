# Cadence Management UI, Taste Control & Migration Roadmap

> **Running Design Doc** for future Management Web UI (`/dashboard`), Taste Engine controls, External Account Imports, and Client Handoff notes.
> **Implementation Spec:** See [CADENCE_DESKTOP_CONSOLE_BLUEPRINT.md](./CADENCE_DESKTOP_CONSOLE_BLUEPRINT.md) for the exact micro-step execution plan (Backend APIs + React/Vite/Tailwind + Tauri v2).

---

## 1. Taste Engine Monitor & Control UI (`taste.db`)

### Core Capabilities
- **Live Taste Inspector:** View `track_stats`, `artist_stats`, `genre_stats`, `co_play_edges`, `similarity_cache`, and recent `play_events` (`play_start`, `play_complete`, `skip_early`, `star`, `unstar`).
- **Music Listening History & Session Timeline:**
  - Chronological track-by-track feed from `play_events` grouped into listening sessions (using 30-min session gaps), showing start time, completion vs. early-skip (`elapsed_sec`), stars, and `co_play_edges` transitions ($A \to B \to C$).
  - Backed by Management API routes (`GET /api/cadence/history`, `GET /api/cadence/sessions`), plus an optional `cadence_mix_recently_played` virtual playlist via standard `getPlaylists` / `getPlaylist` so `cadence-ios` can also browse recently played tracks natively without custom endpoints.
- **User Control / Overrides:**
  - **Reset / Forgive Skips:** Clear `skip_count` / `last_skipped_at` on specific tracks or artists.
  - **Remove / Ban:** Hard-ban or remove tracks/artists from recommendation pools and `similarity_cache`.
  - **Pin / Boost:** Manually star or boost affinity for seed tracks/artists.
  - **Similarity Cache Controls:** Inspect or invalidate cached neighborhoods per seed (`similarity_cache`).
- **Known Bug to Fix in Next Pass:**
  - Fast-skipped local Navidrome tracks (`< 3.5s`) can land in `track_stats` with blank `artist`/`title` if skipped before background `resolve_seed_metadata` finishes; ensure synchronous or queued metadata backfill populates `track_stats` reliably.

---

## 2. YouTube Music Connection (Over Google OAuth)

### Why NOT Standard Google OAuth (`youtube.readonly`)
- Google's official YouTube Data API v3 only exposes YouTube **playlists** and **liked videos** (`videos?myRating=like`).
- It does **not** expose YouTube Music listening history, YTM Recap/taste vectors, or personalized YTM recommendations.
- Publishing `youtube.readonly` triggers Google OAuth App Verification (otherwise capped at 100 test users).

### Recommended Flow: Connect YouTube Music (Cookies / InnerTube Auth)
- Leverage `cadence-gateway`'s existing `%APPDATA%\cadence-gateway\cookies.txt` (or `ytmusicapi` browser/TV-device auth) directly in the Management UI:
  1. **Validate & Store Session:** Save user-supplied YTM cookies into `cookies.txt` (simultaneously hardening `yt-dlp` against bot/429 challenges).
  2. **Ingest YTM Taste into `taste.db`:**
     - Pull YTM **Liked Music**, **Library Songs/Artists**, **Playlists**, and **Play History (`get_history()`)**.
     - Seed `track_stats`, `artist_stats`, and `co_play_edges` in `taste.db` with decayed historical weights.

---

## 3. Spotify Migration Funnel (Two-Stage, Zero API Quota Bottlenecks)

Because Spotify locked `/v1/audio-features`, `/v1/recommendations`, `/v1/artists/{id}/related-artists`, and editorial/algorithmic playlists (`403 Forbidden` for new/dev-mode apps) and caps Development Mode at **5 allowlisted users**:

### Stage 1 — Instant Day-1 Onboarding (< 30 Seconds)
- **Transfer Service / File Bridge:** Accept **Soundiiz / TuneMyMusic / Exportify** exports (`.csv`, `.json`, `.m3u`) in the Management UI → match against local Navidrome + Deezer/Apple/YTM virtual catalog → auto-star Liked Songs, recreate playlists, and seed `taste.db` artist/track affinity.
- **Public / Relay URL Import:** Leverage existing `PlaylistImporter` for public Spotify links or `Spotify → Free Deezer/YTM` relay playlists.

### Stage 2 — Deep Behavioral Backfill (Optional Async Upgrade)
- **Spotify Extended Streaming History ZIP Importer (`POST /api/import/spotify-export`):**
  - Users request their GDPR export from `spotify.com/account/privacy` (Account Data: ~1–5 days; Extended Streaming History: ~5–30 days).
  - Ingest `Streaming_History_Audio_*.json` using `ts`, `ms_played`, `skipped`, `reason_start` (`clickrow` vs `trackdone`), and `reason_end` (`fwdbtn` vs `trackdone`) to backfill multi-year completions, early skips, and session co-play edges into `taste.db`.

---

## 4. Client (`cadence-ios`) FE Handoff & Stremio-Style Architecture

### Immediate Client Fixes for Genre-Switch Parity (e.g. Bollywood)
1. **`AudioPlayerService.swift`:** When the user explicitly starts a new song/context, prune unplayed `autoplaySongIds` after `currentIndex` and immediately call `triggerAutoplayPrefetchIfNeeded(session:)` seeded on the new song.
2. **`CadenceNowPlayingDiscoverySection.swift` (`CadencePlayerDiscoveryStore.loadIfNeeded`):** Request `count: 20` from `fetchSimilarSongs`, and only fall back to `fetchTopSongs` (capped to 2) / `fetchRandomSongs` when `directSimilar.count < 6` so general library tracks don't dilute a genre shift.

### Long-Term App Store Compliance (Stremio + Navidrome Model)
- Keep `cadence-ios` strictly an OpenSubsonic / Navidrome client on the App Store (no hardcoded external/piracy endpoints or copy).
- Future client extensions use a generic user-configured add-on/proxy URL, keeping federation, stream resolution, and acquisition exclusively inside self-hosted `cadence-gateway`.
