"""Cadence taste importers — Blueprint Micro-Step 6.

Three migration workflows, all seeding ``taste.db`` through
``TasteStore.import_play_event`` / ``import_co_play_edge`` so imported history
participates in decay, ranking, and console views exactly like live scrobbles:

1. ``import_ytm_taste``      — YouTube Music Liked Music + History (cookies.txt
   authenticated InnerTube) mapped to ``ext_ytv_*`` virtual tracks.
2. ``import_spotify_csv``    — Soundiiz / TuneMyMusic / Exportify CSV/JSON day-1
   export, reconciled through the universal PlaylistImporter, then auto-starred.
3. ``import_spotify_history``— Spotify Extended Streaming History
   (``Streaming_History_Audio_*.json`` inside a .zip or bare .json) with
   original timestamps preserved, skip inference, and co-play edges.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import time
import zipfile
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Spotify CSV / JSON day-1 export
# ---------------------------------------------------------------------------

_ARTIST_HEADERS = ("artist", "artists", "artist name", "creator", "performer", "album artist")
_TITLE_HEADERS = ("track name", "track title", "track", "title", "name", "song", "song name")
_ALBUM_HEADERS = ("album", "album name", "release", "album_title")


def parse_spotify_csv(content: str) -> list[dict[str, str]]:
    """Parse a Soundiiz / TuneMyMusic / Exportify style CSV export.

    Header row is auto-detected by fuzzy column names; files without a
    recognizable header fall back to ``artist,title,album`` column order.
    """
    rows: list[dict[str, str]] = []
    reader = csv.reader(io.StringIO(content))
    resolved = False
    ai: int | None = None
    ti: int | None = None
    albi: int | None = None

    for row in reader:
        if not row or all(not str(c).strip() for c in row):
            continue
        cells = [str(c).strip() for c in row]
        low = [c.lower() for c in cells]

        if not resolved:
            a = next((i for i, c in enumerate(low) if c in _ARTIST_HEADERS), None)
            t = next((i for i, c in enumerate(low) if c in _TITLE_HEADERS), None)
            alb = next((i for i, c in enumerate(low) if c in _ALBUM_HEADERS), None)
            if a is not None and t is not None and a != t:
                ai, ti, albi = a, t, alb
                resolved = True
                continue
            # No header row — assume Artist,Title[,Album] positional order.
            if len(cells) >= 2:
                ai, ti = 0, 1
                albi = 2 if len(cells) > 2 else None
                resolved = True
            else:
                continue

        artist = cells[ai] if ai is not None and ai < len(cells) else ""
        title = cells[ti] if ti is not None and ti < len(cells) else ""
        album = cells[albi] if albi is not None and albi < len(cells) else ""
        if title and artist:
            rows.append({"artist": artist, "title": title, "album": album})

    return rows


def parse_spotify_json(content: str) -> list[dict[str, str]]:
    """Parse a JSON array export (list of objects with artist/title-ish keys)."""
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, ValueError):
        return []
    if isinstance(data, dict):
        for key in ("tracks", "items", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list):
        return []

    rows: list[dict[str, str]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        artist = str(
            entry.get("artist")
            or entry.get("artists")
            or (entry.get("artist") if isinstance(entry.get("artist"), list) else "")
            or ""
        )
        if isinstance(entry.get("artists"), list):
            artist = ", ".join(str(a) for a in entry["artists"] if a)
        title = str(entry.get("title") or entry.get("track") or entry.get("name") or "")
        album = str(entry.get("album") or "")
        if title and artist:
            rows.append({"artist": artist, "title": title, "album": album})
    return rows


async def import_spotify_csv(
    runtime: Any,
    content: str,
    *,
    playlist_name: str | None = None,
    auto_download: bool = False,
) -> dict[str, Any]:
    """Reconcile a Spotify CSV/JSON export and create a starred playlist."""
    from cadence_gateway.catalog.importer import RawImportedPlaylist, RawImportedTrack

    rows = parse_spotify_csv(content)
    if not rows:
        rows = parse_spotify_json(content)
    if not rows:
        raise ValueError(
            "No recognizable tracks found. Expected a Soundiiz/TuneMyMusic/Exportify CSV "
            "or a JSON array with artist/title fields."
        )

    raw = RawImportedPlaylist(
        title=playlist_name or "Spotify Import",
        description="Imported from a Spotify export (CSV/JSON)",
        cover_art_url=None,
        source="spotify_csv",
        source_url="upload",
        tracks=[
            RawImportedTrack(title=r["title"], artist=r["artist"], album=r["album"] or None)
            for r in rows
        ],
    )

    preview = await runtime.importer.reconcile_playlist(runtime, raw)
    result = await runtime.importer.confirm_import(
        runtime,
        preview.previewId,
        custom_name=playlist_name or None,
        auto_download=auto_download,
    )

    # Auto-star every in-library track and seed taste.db with the signal.
    starred = 0
    for t in preview.tracks:
        if not t.inLibrary:
            continue
        meta = runtime.metadata.tracks.get(t.trackId) or {}
        runtime.taste.import_play_event(
            t.trackId,
            event_type="star",
            artist=str(t.artist or meta.get("artist") or ""),
            title=str(t.title or meta.get("title") or ""),
            album=str(t.album or meta.get("album") or ""),
            genre=str(meta.get("genre") or ""),
        )
        starred += 1

    result["ok"] = True
    result["totalTracks"] = preview.totalTracks
    result["starredSeeded"] = starred
    return result


# ---------------------------------------------------------------------------
# Spotify Extended Streaming History (zip / json)
# ---------------------------------------------------------------------------


def _parse_spotify_ts(raw: str) -> float | None:
    """Parse Spotify export timestamps (ISO-8601 or 'YYYY-MM-DD HH:MM:SS [UTC]')."""
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        else:
            dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S%z", "%Y/%m/%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def _spotify_track_id(artist: str, title: str) -> str:
    digest = hashlib.sha1(f"{artist}|{title}".encode("utf-8")).hexdigest()[:16]
    return f"ext_sp_{digest}"


def classify_spotify_history_entry(entry: dict[str, Any]) -> str:
    """Map one Streaming_History entry to a taste event type.

    Per blueprint: ``skipped == true`` or (``ms_played < 30000`` with
    ``reason_end == "fwdbtn"``) -> ``skip_early``; ``ms_played >= 30000`` or
    ``reason_end == "trackdone"`` -> ``play_complete``; otherwise ``play_start``.
    """
    skipped = bool(entry.get("skipped"))
    ms = int(entry.get("ms_played") or 0)
    reason = str(entry.get("reason_end") or entry.get("reason") or "").lower()
    if skipped or (reason == "fwdbtn" and ms < 30_000):
        return "skip_early"
    if ms >= 30_000 or reason == "trackdone":
        return "play_complete"
    return "play_start"


def parse_spotify_history(payload: bytes | str) -> list[dict[str, Any]]:
    """Extract entries from a Streaming_History_Audio ZIP (or bare JSON)."""
    if isinstance(payload, bytes):
        try:
            zf = zipfile.ZipFile(io.BytesIO(payload))
        except zipfile.BadZipFile:
            payload = payload.decode("utf-8", errors="replace")
        else:
            with zf:
                names = sorted(n for n in zf.namelist() if n.lower().endswith(".json"))
                if not names:
                    raise ValueError("No JSON files found inside the uploaded ZIP.")
                merged: list[Any] = []
                for name in names:
                    parsed = json.loads(zf.read(name).decode("utf-8", errors="replace"))
                    if isinstance(parsed, list):
                        merged.extend(parsed)
                    elif isinstance(parsed, dict):
                        for value in parsed.values():
                            if isinstance(value, list):
                                merged.extend(value)
                payload = json.dumps(merged)

    data = json.loads(payload) if isinstance(payload, str) else payload
    if isinstance(data, dict):
        for key in ("master", "history", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list):
        raise ValueError("Unrecognized Spotify history payload.")

    entries: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("master_metadata_track_name") or entry.get("track_name") or "").strip()
        if not title:
            continue
        artist = str(
            entry.get("master_metadata_album_artist_name") or entry.get("artist_name") or ""
        ).strip()
        album = str(entry.get("master_metadata_album_name") or "").strip()
        entries.append(
            {
                "title": title,
                "artist": artist,
                "album": album,
                "ts": _parse_spotify_ts(str(entry.get("ts") or entry.get("timestamp") or "")),
                "ms_played": int(entry.get("ms_played") or 0),
                "skipped": bool(entry.get("skipped")),
                "reason_end": str(entry.get("reason_end") or ""),
            }
        )
    return entries


async def import_spotify_history(
    runtime: Any,
    payload: bytes | str,
    *,
    co_play_window_sec: float = 1800.0,
) -> dict[str, Any]:
    """Replay a Spotify extended streaming history into taste.db.

    Original timestamps are preserved so the 14-day half-life decay applies
    naturally; consecutive completions within the co-play window seed graph
    edges exactly like live session transitions.
    """
    entries = parse_spotify_history(payload)
    if not entries:
        raise ValueError("No streaming history entries found in the uploaded file.")

    completed = skipped = starts = edges = 0
    last_complete: tuple[str, float] | None = None
    artists_seen: set[str] = set()

    for entry in sorted(entries, key=lambda e: e["ts"] or 0):
        event_type = classify_spotify_history_entry(entry)
        track_id = _spotify_track_id(entry["artist"], entry["title"])
        ts = entry["ts"] if entry["ts"] is not None else time.time()

        runtime.taste.import_play_event(
            track_id,
            event_type=event_type,
            artist=entry["artist"],
            title=entry["title"],
            album=entry["album"],
            elapsed_sec=(entry["ms_played"] / 1000.0) if event_type != "play_start" else None,
            ts=ts,
        )
        if entry["artist"]:
            artists_seen.add(entry["artist"])

        if event_type == "play_complete":
            completed += 1
            if (
                last_complete is not None
                and ts >= last_complete[1]
                and (ts - last_complete[1]) <= co_play_window_sec
            ):
                runtime.taste.import_co_play_edge(last_complete[0], track_id, ts=ts)
                edges += 1
            last_complete = (track_id, ts)
        elif event_type == "skip_early":
            skipped += 1
        else:
            starts += 1

    return {
        "ok": True,
        "events": len(entries),
        "completed": completed,
        "skipped": skipped,
        "starts": starts,
        "coPlayEdges": edges,
        "artists": len(artists_seen),
    }


# ---------------------------------------------------------------------------
# YouTube Music taste sync (Liked Music + History via cookies.txt InnerTube)
# ---------------------------------------------------------------------------

_YTM_CLIENT = {"clientName": "WEB_REMIX", "clientVersion": "1.20240101.01.00", "hl": "en", "gl": "US"}
_YTM_PLAYLIST_URL = "https://music.youtube.com/youtubei/v1/playlist?prettyPrint=false"
_YTM_BROWSE_URL = "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false"
_LIKED_PLAYLIST_ID = "LM"  # YouTube Music "Liked Music" playlist
_HISTORY_BROWSE_ID = "FEmusic_history"

YtmFetcher = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def parse_ytm_items(data: dict[str, Any]) -> list[dict[str, str]]:
    """Walk an InnerTube response and extract {videoId,title,artist} items."""
    items: list[dict[str, str]] = []
    seen: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            renderer = node.get("musicResponsiveListItemRenderer")
            if isinstance(renderer, dict):
                vid = (renderer.get("playlistItemData") or {}).get("videoId")
                if not vid:
                    nav = renderer.get("navigationEndpoint") or {}
                    pke = (nav.get("playlistItemEndpoint") or {}).get("playlistItemEndpoint") or {}
                    vid = (pke.get("playlistItemData") or {}).get("videoId") or nav.get("videoId")
                if not vid:
                    vid = (renderer.get("navigationEndpoint") or {}).get("watchEndpoint", {}).get("videoId")
                if vid and vid not in seen:
                    seen.add(vid)
                    columns = renderer.get("flexColumns") or []
                    title = artist = ""
                    if columns:
                        runs = (
                            (columns[0].get("musicResponsiveListItemFlexColumnRenderer") or {})
                            .get("text", {})
                            .get("runs", [])
                        )
                        title = "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict))
                    if len(columns) > 1:
                        runs = (
                            (columns[1].get("musicResponsiveListItemFlexColumnRenderer") or {})
                            .get("text", {})
                            .get("runs", [])
                        )
                        artist = "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict))
                    items.append({"videoId": vid, "title": title, "artist": artist})
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return items


async def import_ytm_taste(
    runtime: Any,
    *,
    fetch: YtmFetcher | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Sync YouTube Music Liked Music + listening history into taste.db.

    Uses the cookies.txt-authenticated InnerTube client already wired into
    ``runtime.catalog.providers``. ``fetch`` may be injected for testing.
    """
    cookies_file = runtime.paths.cookies_file
    cookies_present = bool(cookies_file.is_file() and cookies_file.stat().st_size > 0)

    async def default_fetch(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        providers = runtime.catalog.providers
        return await providers._post_json(url, payload, timeout=6.0)

    fetcher: YtmFetcher = fetch or default_fetch

    liked_data = await fetcher(
        _YTM_PLAYLIST_URL,
        {"context": {"client": _YTM_CLIENT}, "playlistId": _LIKED_PLAYLIST_ID},
    )
    history_data = await fetcher(
        _YTM_BROWSE_URL,
        {"context": {"client": _YTM_CLIENT}, "browseId": _HISTORY_BROWSE_ID},
    )

    liked_items = parse_ytm_items(liked_data)[:limit]
    history_items = parse_ytm_items(history_data)[:limit]

    liked_imported = 0
    for item in liked_items:
        runtime.taste.import_play_event(
            f"ext_ytv_{item['videoId']}",
            event_type="star",
            artist=item["artist"] or "YouTube Music",
            title=item["title"] or item["videoId"],
        )
        liked_imported += 1

    now = time.time()
    history_imported = 0
    for item in history_items:
        runtime.taste.import_play_event(
            f"ext_ytv_{item['videoId']}",
            event_type="play_complete",
            artist=item["artist"] or "YouTube Music",
            title=item["title"] or item["videoId"],
            ts=now,
        )
        history_imported += 1

    message = (
        f"Imported {liked_imported} liked tracks and {history_imported} history plays."
        if (liked_imported or history_imported)
        else "No YTM items returned — check cookies.txt validity or login state."
    )
    return {
        "ok": True,
        "cookiesPresent": cookies_present,
        "likedImported": liked_imported,
        "historyImported": history_imported,
        "total": liked_imported + history_imported,
        "message": message,
    }