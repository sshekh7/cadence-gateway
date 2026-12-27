# yt_turbo plugin

Universal fast streaming for the Cadence Smart Gateway. Same job the gateway's
dynamic resolver does for virtual tracks, opened up to **anything**: a search,
a YouTube video id, or a direct URL from any of the 1800+ sites yt-dlp knows.

```
GET  /api/turbo/resolve?url=... | q=... | artist=&title=   -> JSON stream target
GET  /api/turbo/stream?url=...  (Range supported)          -> audio bytes
POST /api/turbo/warm?url=...                              -> full download into audio_cache
GET  /api/turbo/status                                   -> health + metrics
```

## Why this beats plain yt-dlp on quality

Stock yt-dlp's anonymous ceiling on YouTube is ~160 kbps Opus / 128 kbps AAC.
This plugin talks to the YouTube Music **InnerTube** player endpoint directly
and applies a quality ladder:

| Rank | Quality | What it is |
| --- | --- | --- |
| 1 | `hires_flac` | YouTube Music Premium HiRes FLAC (16-bit/44.1 kHz) |
| 2 | `opus_high` | ~256 kbps Opus (Premium) |
| 3 | `opus` | ~130-160 kbps Opus (anonymous ceiling) |
| 4 | `aac_high` / `aac` | 128-192 kbps AAC |
| 5 | `native` | whatever the source site provides (SoundCloud, Bandcamp, ...) |

Put a logged-in Premium `cookies.txt` in the gateway data dir
(`%APPDATA%\cadence-gateway\cookies.txt`) and the ladder climbs on its own.
Without Premium, the plugin still prefers Opus over the AAC-biased default the
main engine uses for AVPlayer compatibility.

## Speed

- Resolutions are cached until the upstream URL expires; repeat plays cost ~0 ms.
- Full streams tee into the gateway `audio_cache` on first playback, so the
  second play is a disk hit served with the same Range machinery as local files.
- `/api/turbo/warm` pre-downloads a track completely for offline-safe playback.
- Extraction runs in-process (no yt-dlp.exe spawn), with the gateway's existing
  429 cooldown and bot-challenge handling.
- Plain GETs to googlevideo are throttled to ~32 KB/s; the plugin always asks
  upstream for `Range: bytes=0-` and maps the 206 back to a clean 200, so cold
  plays run at full line speed (measured: 4.9 MB in 0.9 s).
- If an upstream URL dies (403/404) the cached resolution is invalidated and
  re-resolved once; a stubborn source falls back to yt-dlp's own downloader,
  then to the segment-based HLS path, so playback never dead-ends.
- Every resolve is bounded by a 60 s ceiling; a hanging extractor returns 502
  instead of pinning the request forever.

## Installing another plugin

Drop a package folder into `plugins/<name>/` (repo checkout) or
`<data dir>/plugins/<name>/` (survives upgrades) with a `plugin.py` exposing:

```python
def register(ctx):  # ctx.app, ctx.paths, ctx.config, ctx.on_runtime_ready(cb)
    ...
```

See `cadence_gateway/plugins/__init__.py` for the full contract.

## Notes

- The plugin never mutates official modules; it attaches its own FastAPI router.
- `X-Cadence-Turbo-Source` and `X-Cadence-Turbo-Quality` response headers tell
  you what served the audio.
- Range requests pass straight through to upstream; full GETs are cacheable.