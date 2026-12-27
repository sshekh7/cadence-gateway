"""Universal Playlist Importer for Cadence.

Extracts, reconciles, and imports playlists from Spotify, Apple Music,
Deezer, Tidal, YouTube Music, and M3U/CSV text inputs into Cadence's
OpenSubsonic library and metadata store.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from cadence_gateway.catalog.blending import clean_search_text, register_virtual_track
from cadence_gateway.store.metadata import MetadataStore

logger = logging.getLogger(__name__)

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
_TIDAL_CLIENT_TOKEN = "CzET4vdadNUFQ5JU"

_CLUTTER_RE = re.compile(
    r"\s*(?:[\(\[]\s*(?:official\s+)?(?:music\s+)?(?:video|audio|lyric\s+video|lyrics|visualizer|clip|hd|4k|stream|full\s+album)[^)\]]*[\)\]]|\s*-\s*(?:official\s+)?(?:music\s+)?(?:video|audio|lyric\s+video|visualizer).*$)",
    re.IGNORECASE,
)


def clean_video_clutter(text: str | None) -> str:
    """Strip 'Official Video', 'HD', 'Lyrics', etc. from titles and artist strings."""
    if not text:
        return ""
    cleaned = _CLUTTER_RE.sub("", text).strip()
    return cleaned or text.strip()


@dataclass
class RawImportedTrack:
    title: str
    artist: str
    album: str | None = None
    duration_seconds: int | None = None
    isrc: str | None = None
    cover_art_url: str | None = None
    source_uri: str | None = None
    deezer_id: str | None = None


@dataclass
class RawImportedPlaylist:
    title: str
    description: str
    cover_art_url: str | None
    source: str
    source_url: str
    tracks: list[RawImportedTrack] = field(default_factory=list)


@dataclass
class HydratedTrack:
    trackId: str
    title: str
    artist: str
    album: str
    durationSeconds: int
    coverArtUrl: str | None
    isrc: str | None
    inLibrary: bool
    selected: bool = True
    previewUrl: str | None = None


@dataclass
class PlaylistPreview:
    previewId: str
    source: str
    sourceUrl: str
    name: str
    description: str
    coverArtUrl: str | None
    totalTracks: int
    inLibraryCount: int
    missingCount: int
    expiresAt: float
    tracks: list[HydratedTrack] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "previewId": self.previewId,
            "source": self.source,
            "sourceUrl": self.sourceUrl,
            "name": self.name,
            "description": self.description,
            "coverArtUrl": self.coverArtUrl,
            "totalTracks": self.totalTracks,
            "inLibraryCount": self.inLibraryCount,
            "missingCount": self.missingCount,
            "expiresAt": self.expiresAt,
            "tracks": [
                {
                    "trackId": t.trackId,
                    "title": t.title,
                    "artist": t.artist,
                    "album": t.album,
                    "durationSeconds": t.durationSeconds,
                    "coverArtUrl": t.coverArtUrl,
                    "isrc": t.isrc,
                    "inLibrary": t.inLibrary,
                    "selected": t.selected,
                    "previewUrl": t.previewUrl,
                }
                for t in self.tracks
            ],
        }


class PlaylistImporter:
    """Universal playlist extraction, metadata reconciliation, and Subsonic playlist creation."""

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self.http = http_client or httpx.AsyncClient(timeout=10.0, follow_redirects=True)
        self.previews: dict[str, PlaylistPreview] = {}
        self._apple_web_token: str | None = None
        self._apple_token_expires_at: float = 0.0

    def parse_input(self, input_str: str) -> dict[str, Any]:
        """Detect playlist provider and identifiers from URL or raw text."""
        raw = input_str.strip()

        # 1. Spotify (URL or URI)
        spotify_uri = re.match(r"^spotify:(playlist|album):([a-zA-Z0-9]+)", raw, re.I)
        if spotify_uri:
            return {"provider": "spotify", "type": spotify_uri.group(1).lower(), "id": spotify_uri.group(2)}

        spotify_url = re.match(r"https?://open\.spotify\.com/(?:intl-[a-z]+/)?(playlist|album)/([a-zA-Z0-9]+)", raw, re.I)
        if spotify_url:
            return {"provider": "spotify", "type": spotify_url.group(1).lower(), "id": spotify_url.group(2)}

        # 2. Apple Music
        apple_url = re.match(r"https?://music\.apple\.com/([a-z]{2})/(playlist|album)/([^/]+)/([a-zA-Z0-9.]+)", raw, re.I)
        if apple_url:
            return {
                "provider": "apple_music",
                "region": apple_url.group(1).lower(),
                "type": apple_url.group(2).lower(),
                "slug": apple_url.group(3),
                "id": apple_url.group(4),
                "url": raw.split("?")[0],
            }

        # 3. Deezer
        deezer_url = re.match(r"https?://(?:www\.)?deezer\.com/(?:[a-z]{2}/)?(playlist|album)/(\d+)", raw, re.I)
        if deezer_url:
            return {"provider": "deezer", "type": deezer_url.group(1).lower(), "id": deezer_url.group(2)}

        # 4. Tidal
        tidal_pl = re.match(r"https?://(?:listen\.|browse\.)?tidal\.com/(?:browse/)?playlist/([0-9a-fA-F-]{36})", raw, re.I)
        if tidal_pl:
            return {"provider": "tidal", "type": "playlist", "id": tidal_pl.group(1)}

        tidal_al = re.match(r"https?://(?:listen\.|browse\.)?tidal\.com/(?:browse/)?album/(\d+)", raw, re.I)
        if tidal_al:
            return {"provider": "tidal", "type": "album", "id": tidal_al.group(1)}

        # 5. YouTube / YouTube Music
        yt_pl = re.match(r"https?://(?:music\.)?youtube\.com/playlist\?list=([a-zA-Z0-9_-]+)", raw, re.I)
        if yt_pl:
            return {"provider": "youtube", "type": "playlist", "id": yt_pl.group(1), "url": raw}

        # 6. Text / M3U / CSV
        if (
            raw.startswith("#EXTM3U")
            or raw.startswith("#EXTINF")
            or "\n" in raw
            or raw.endswith((".m3u", ".m3u8", ".csv", ".txt"))
        ):
            return {"provider": "text_m3u", "type": "playlist", "content": raw}

        raise ValueError("Unsupported playlist URL or unrecognized text format.")

    # ------------------------------------------------------------------
    # Provider Extractors
    # ------------------------------------------------------------------

    async def extract_deezer(self, item_type: str, item_id: str) -> RawImportedPlaylist:
        """Extract tracks from Deezer's public REST API."""
        url = f"https://api.deezer.com/{item_type}/{item_id}"
        res = await self.http.get(url, headers={"User-Agent": _UA})
        if res.status_code != 200:
            raise RuntimeError(f"Deezer returned HTTP {res.status_code}")
        data = res.json()
        if not data or data.get("error"):
            err_msg = (data.get("error") or {}).get("message") or "Deezer item not found"
            raise RuntimeError(f"Deezer error: {err_msg}")

        title = data.get("title") or "Imported Deezer Playlist"
        desc = data.get("description") or (f"Album by {data.get('artist', {}).get('name')}" if data.get("artist") else "Imported from Deezer")
        cover_art = data.get("picture_xl") or data.get("picture_big") or data.get("cover_xl") or data.get("cover_big")

        raw_tracks = list((data.get("tracks") or {}).get("data") or [])
        total_expected = int(data.get("nb_tracks") or len(raw_tracks))

        # Paginate if needed (up to 2,000 tracks)
        if item_type == "playlist" and total_expected > len(raw_tracks):
            offset = len(raw_tracks)
            while len(raw_tracks) < total_expected and len(raw_tracks) < 2000:
                p_url = f"https://api.deezer.com/playlist/{item_id}/tracks?limit=100&index={offset}"
                p_res = await self.http.get(p_url, headers={"User-Agent": _UA})
                if p_res.status_code != 200:
                    break
                p_items = (p_res.json() or {}).get("data") or []
                if not p_items:
                    break
                raw_tracks.extend(p_items)
                offset += len(p_items)
                if len(p_items) < 100:
                    break

        tracks: list[RawImportedTrack] = []
        for t in raw_tracks:
            t_title = t.get("title") or t.get("title_short") or "Unknown Title"
            t_artist = (t.get("artist") or {}).get("name") or "Unknown Artist"
            t_album = (t.get("album") or {}).get("title") or title
            t_cover = (t.get("album") or {}).get("cover_xl") or cover_art
            tracks.append(
                RawImportedTrack(
                    title=t_title,
                    artist=t_artist,
                    album=t_album,
                    duration_seconds=t.get("duration"),
                    isrc=t.get("isrc"),
                    cover_art_url=t_cover,
                    deezer_id=str(t.get("id")) if t.get("id") else None,
                )
            )

        return RawImportedPlaylist(
            title=title,
            description=desc,
            cover_art_url=cover_art,
            source="deezer",
            source_url=f"https://www.deezer.com/{item_type}/{item_id}",
            tracks=tracks,
        )

    async def extract_spotify(self, item_type: str, item_id: str) -> RawImportedPlaylist:
        """Extract tracks from Spotify embed page JSON payload."""
        embed_url = f"https://open.spotify.com/embed/{item_type}/{item_id}"
        res = await self.http.get(embed_url, headers={"User-Agent": _UA})
        if res.status_code != 200:
            raise RuntimeError(f"Spotify embed returned HTTP {res.status_code}")

        match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', res.text, re.DOTALL)
        if not match:
            raise RuntimeError("Missing __NEXT_DATA__ payload in Spotify embed page.")

        payload = json.loads(match.group(1))
        entity = (
            payload.get("props", {})
            .get("pageProps", {})
            .get("state", {})
            .get("data", {})
            .get("entity", {})
        )
        if not entity:
            raise RuntimeError("Spotify playlist or album entity not found.")

        title = str(entity.get("name") or "Imported Spotify Playlist").strip()
        desc = str(entity.get("subtitle") or f"Imported from Spotify ({item_type})").strip()
        cover_art = None
        images = entity.get("visualIdentity", {}).get("image", [])
        if images and isinstance(images, list) and images[0].get("url"):
            cover_art = images[0]["url"]

        raw_tracks = list(entity.get("trackList") or [])
        tracks: list[RawImportedTrack] = []
        for t in raw_tracks:
            t_title = str(t.get("title") or "").strip()
            if not t_title:
                continue
            t_artist = str(t.get("subtitle") or desc or "Unknown Artist").strip()
            dur_ms = t.get("duration")
            dur_sec = round(dur_ms / 1000) if dur_ms else None
            tracks.append(
                RawImportedTrack(
                    title=t_title,
                    artist=t_artist,
                    album=title if item_type == "album" else None,
                    duration_seconds=dur_sec,
                    cover_art_url=cover_art,
                    source_uri=t.get("uri"),
                )
            )

        return RawImportedPlaylist(
            title=title,
            description=desc,
            cover_art_url=cover_art,
            source="spotify",
            source_url=f"https://open.spotify.com/{item_type}/{item_id}",
            tracks=tracks,
        )

    async def _get_apple_music_token(self) -> str | None:
        """Extract public web token from Apple Music web player bundle if needed."""
        now = time.monotonic()
        if self._apple_web_token and now < self._apple_token_expires_at:
            return self._apple_web_token
        try:
            res = await self.http.get("https://music.apple.com/us/browse", headers={"User-Agent": _UA})
            if res.status_code == 200:
                script_m = re.search(r"/assets/index~[a-zA-Z0-9]+\.js", res.text)
                if script_m:
                    js_res = await self.http.get(f"https://music.apple.com{script_m.group(0)}", headers={"User-Agent": _UA})
                    if js_res.status_code == 200:
                        tok_m = re.search(r'\bqa\s*=\s*["\'](eyJ[A-Za-z0-9_\-\.]+)["\']', js_res.text)
                        if tok_m:
                            self._apple_web_token = tok_m.group(1)
                            self._apple_token_expires_at = now + 86400
                            return self._apple_web_token
        except Exception as exc:
            logger.debug("Failed to harvest Apple Music web token: %s", exc)
        return None

    async def extract_apple_music(self, url: str) -> RawImportedPlaylist:
        """Extract tracks from Apple Music public web page JSON structure."""
        res = await self.http.get(url, headers={"User-Agent": _UA})
        if res.status_code != 200:
            raise RuntimeError(f"Apple Music page returned HTTP {res.status_code}")

        matches = re.findall(r'<script[^>]*type=["\'][^"\']*json["\'][^>]*>(.*?)</script>', res.text, re.DOTALL)
        parsed_data: dict[str, Any] | None = None
        for m in matches:
            try:
                cand = json.loads(m)
                if isinstance(cand, dict) and cand.get("data") and isinstance(cand["data"], list):
                    sec = cand["data"][0].get("data", {}).get("sections")
                    if sec:
                        parsed_data = cand["data"][0]["data"]
                        break
            except Exception:
                continue

        if not parsed_data:
            raise RuntimeError("Unable to locate Apple Music playlist JSON sections.")

        sections = parsed_data.get("sections") or []
        header = next((s for s in sections if "HeaderLockup" in str(s.get("itemKind") or s.get("itemType"))), None)
        track_sec = next((s for s in sections if "trackLockup" in str(s.get("itemKind") or s.get("itemType"))), None)

        header_items = (header or {}).get("items") or []
        title = header_items[0].get("title") if header_items else "Imported Apple Music Playlist"
        cover_art = None
        raw_art = (header_items[0].get("artwork", {}).get("dictionary") or {}).get("url") if header_items else None
        if raw_art:
            cover_art = raw_art.replace("{w}x{h}bb.{f}", "600x600bb.jpg")

        raw_items = (track_sec or {}).get("items") or []
        tracks: list[RawImportedTrack] = []
        for item in raw_items:
            t_title = str(item.get("title") or "").strip()
            if not t_title:
                continue
            t_artist = str(item.get("artistName") or "Unknown Artist").strip()
            t_album = (item.get("tertiaryLinks") or [{}])[0].get("title")
            dur_ms = item.get("duration")
            dur_sec = round(dur_ms / 1000) if dur_ms else None
            t_art = None
            if item.get("artwork", {}).get("dictionary", {}).get("url"):
                t_art = item["artwork"]["dictionary"]["url"].replace("{w}x{h}bb.{f}", "600x600bb.jpg")
            tracks.append(
                RawImportedTrack(
                    title=t_title,
                    artist=t_artist,
                    album=t_album,
                    duration_seconds=dur_sec,
                    cover_art_url=t_art or cover_art,
                )
            )

        return RawImportedPlaylist(
            title=title,
            description="Imported from Apple Music",
            cover_art_url=cover_art,
            source="apple_music",
            source_url=url,
            tracks=tracks,
        )

    async def extract_tidal(self, item_type: str, item_id: str) -> RawImportedPlaylist:
        """Extract tracks from Tidal's public API using client token."""
        endpoint = f"https://api.tidal.com/v1/{item_type}s/{item_id}?countryCode=US"
        headers = {"x-tidal-token": _TIDAL_CLIENT_TOKEN, "User-Agent": _UA}
        res = await self.http.get(endpoint, headers=headers)
        if res.status_code != 200:
            raise RuntimeError(f"Tidal API returned HTTP {res.status_code}")
        info = res.json()
        title = info.get("title") or f"Imported Tidal {item_type.capitalize()}"
        desc = info.get("description") or "Imported from Tidal"
        cover_art = None
        img_uuid = info.get("squareImage") or info.get("image") or info.get("cover")
        if img_uuid and isinstance(img_uuid, str):
            cover_art = f"https://resources.tidal.com/images/{img_uuid.replace('-', '/')}/640x640.jpg"

        tracks: list[RawImportedTrack] = []
        offset = 0
        limit = 100
        while len(tracks) < 2000:
            t_url = f"https://api.tidal.com/v1/{item_type}s/{item_id}/tracks?countryCode=US&offset={offset}&limit={limit}"
            t_res = await self.http.get(t_url, headers=headers)
            if t_res.status_code != 200:
                break
            items = (t_res.json() or {}).get("items") or []
            if not items:
                break
            for it in items:
                t_obj = it.get("item") if isinstance(it, dict) and "item" in it else it
                if not isinstance(t_obj, dict):
                    continue
                t_title = t_obj.get("title") or "Unknown Title"
                artists = [a.get("name") for a in t_obj.get("artists") or [] if isinstance(a, dict) and a.get("name")]
                t_artist = ", ".join(artists) if artists else (t_obj.get("artist") or {}).get("name") or "Unknown Artist"
                t_album = (t_obj.get("album") or {}).get("title")
                dur_sec = round(t_obj.get("duration")) if t_obj.get("duration") else None
                isrc = t_obj.get("isrc")
                t_cover = cover_art
                alb_cov = (t_obj.get("album") or {}).get("cover")
                if alb_cov and isinstance(alb_cov, str):
                    t_cover = f"https://resources.tidal.com/images/{alb_cov.replace('-', '/')}/640x640.jpg"
                tracks.append(
                    RawImportedTrack(
                        title=t_title,
                        artist=t_artist,
                        album=t_album,
                        duration_seconds=dur_sec,
                        isrc=isrc,
                        cover_art_url=t_cover,
                    )
                )
            offset += len(items)
            if len(items) < limit:
                break

        return RawImportedPlaylist(
            title=title,
            description=desc,
            cover_art_url=cover_art,
            source="tidal",
            source_url=f"https://tidal.com/{item_type}/{item_id}",
            tracks=tracks,
        )

    async def extract_youtube(self, url: str) -> RawImportedPlaylist:
        """Extract tracks from YouTube / YouTube Music playlist via yt-dlp."""
        clean_url = url.strip()
        cmd = ["yt-dlp", "--flat-playlist", "-J", "--no-update", clean_url]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                err_text = stderr.decode(errors="ignore").strip()[:180]
                raise RuntimeError(f"yt-dlp error: {err_text}")
            data = json.loads(stdout.decode(errors="ignore"))
        except Exception as exc:
            raise RuntimeError(f"Failed to extract YouTube playlist: {exc}")

        title = data.get("title") or "Imported YouTube Playlist"
        desc = data.get("description") or "Imported from YouTube"
        cover_art = (data.get("thumbnails") or [{}])[0].get("url")

        raw_entries = data.get("entries") or []
        tracks: list[RawImportedTrack] = []
        for entry in raw_entries:
            raw_title = str(entry.get("title") or "").strip()
            if not raw_title:
                continue
            artist = str(entry.get("artist") or entry.get("uploader") or entry.get("channel") or "Unknown Artist").strip()
            song_title = raw_title
            if " - " in raw_title:
                parts = raw_title.split(" - ", 1)
                cand_artist = parts[0].strip()
                cand_title = parts[1].strip()
                if cand_artist and cand_title:
                    artist = clean_video_clutter(cand_artist)
                    song_title = clean_video_clutter(cand_title)
            else:
                song_title = clean_video_clutter(raw_title)

            dur = round(entry.get("duration")) if entry.get("duration") else None
            t_art = (entry.get("thumbnails") or [{}])[0].get("url") or cover_art
            tracks.append(
                RawImportedTrack(
                    title=song_title,
                    artist=artist,
                    duration_seconds=dur,
                    cover_art_url=t_art,
                    source_uri=entry.get("url") or (f"https://www.youtube.com/watch?v={entry.get('id')}" if entry.get("id") else None),
                )
            )

        return RawImportedPlaylist(
            title=title,
            description=desc,
            cover_art_url=cover_art,
            source="youtube",
            source_url=clean_url,
            tracks=tracks,
        )

    def extract_text_or_m3u(self, content: str, default_name: str = "Imported Playlist") -> RawImportedPlaylist:
        """Parse M3U, CSV, or plain text track lists."""
        lines = [line.strip() for line in content.splitlines() if line.strip()]
        is_m3u = any(line.startswith(("#EXTM3U", "#EXTINF:")) for line in lines)
        tracks: list[RawImportedTrack] = []

        if is_m3u:
            pending_dur: int | None = None
            for line in lines:
                if line.startswith("#EXTINF:"):
                    info = line[8:]
                    comma_idx = info.find(",")
                    if comma_idx != -1:
                        sec_str = info[:comma_idx].strip()
                        if sec_str.isdigit():
                            pending_dur = int(sec_str)
                        cand = info[comma_idx + 1:].strip()
                        if " - " in cand:
                            p_artist, p_title = cand.split(" - ", 1)
                            tracks.append(
                                RawImportedTrack(
                                    title=clean_video_clutter(p_title),
                                    artist=clean_video_clutter(p_artist),
                                    duration_seconds=pending_dur,
                                )
                            )
                        else:
                            tracks.append(
                                RawImportedTrack(
                                    title=clean_video_clutter(cand),
                                    artist="Unknown Artist",
                                    duration_seconds=pending_dur,
                                )
                            )
                        pending_dur = None
        elif any("," in line for line in lines[:3]):
            # Attempt CSV parsing (Title, Artist, Album)
            reader = csv.reader(io.StringIO(content))
            for row in reader:
                if not row:
                    continue
                if row[0].lower().strip() in ("title", "track", "song"):
                    continue
                title_col = row[0].strip()
                artist_col = row[1].strip() if len(row) > 1 else "Unknown Artist"
                album_col = row[2].strip() if len(row) > 2 else None
                if title_col:
                    tracks.append(
                        RawImportedTrack(
                            title=clean_video_clutter(title_col),
                            artist=clean_video_clutter(artist_col),
                            album=album_col,
                        )
                    )
        else:
            # Plain lines: "Artist - Title" or "Title"
            for line in lines:
                if " - " in line:
                    p_art, p_tit = line.split(" - ", 1)
                    tracks.append(
                        RawImportedTrack(
                            title=clean_video_clutter(p_tit),
                            artist=clean_video_clutter(p_art),
                        )
                    )
                else:
                    tracks.append(
                        RawImportedTrack(
                            title=clean_video_clutter(line),
                            artist="Unknown Artist",
                        )
                    )

        return RawImportedPlaylist(
            title=default_name,
            description="Imported from plain text / M3U",
            cover_art_url=None,
            source="m3u",
            source_url="text_input",
            tracks=tracks,
        )

    # ------------------------------------------------------------------
    # Dispatcher
    # ------------------------------------------------------------------

    async def extract_from_input(self, raw_input: str) -> RawImportedPlaylist:
        """Parse input string and fetch the raw playlist payload."""
        parsed = self.parse_input(raw_input)
        provider = parsed["provider"]

        if provider == "deezer":
            return await self.extract_deezer(parsed["type"], parsed["id"])
        if provider == "spotify":
            return await self.extract_spotify(parsed["type"], parsed["id"])
        if provider == "apple_music":
            return await self.extract_apple_music(parsed["url"])
        if provider == "tidal":
            return await self.extract_tidal(parsed["type"], parsed["id"])
        if provider == "youtube":
            return await self.extract_youtube(parsed["url"])
        if provider == "text_m3u":
            return self.extract_text_or_m3u(parsed["content"])

        raise ValueError(f"Unknown provider '{provider}'")

    # ------------------------------------------------------------------
    # Reconciliation Engine
    # ------------------------------------------------------------------

    async def reconcile_playlist(self, runtime: Any, raw: RawImportedPlaylist) -> PlaylistPreview:
        """Cross-reference raw tracks against local Navidrome library and cloud catalog."""
        hydrated: list[HydratedTrack] = []
        in_lib_count = 0
        missing_count = 0
        sem = asyncio.Semaphore(15)

        async def resolve_one(t: RawImportedTrack) -> HydratedTrack:
            nonlocal in_lib_count, missing_count
            norm_art = clean_search_text(t.artist)
            norm_tit = clean_search_text(t.title)

            # 1. Check local Navidrome library first with short timeout
            async with sem:
                try:
                    local_res = await asyncio.wait_for(
                        runtime.proxy.query_json(
                            "/rest/search3.view",
                            params=[("query", f"{t.artist} {t.title}"), ("songCount", "5"), ("f", "json")],
                        ),
                        timeout=1.2,
                    )
                    local_songs = (
                        (local_res or {})
                        .get("subsonic-response", {})
                        .get("searchResult3", {})
                        .get("song")
                        or []
                    )
                    for ls in local_songs:
                        l_art = clean_search_text(ls.get("artist"))
                        l_tit = clean_search_text(ls.get("title"))
                        l_dur = int(ls.get("duration") or 0)
                        if norm_tit in l_tit or l_tit in norm_tit:
                            if not norm_art or norm_art in l_art or l_art in norm_art:
                                if t.duration_seconds is None or abs(l_dur - t.duration_seconds) <= 8:
                                    in_lib_count += 1
                                    return HydratedTrack(
                                        trackId=str(ls["id"]),
                                        title=ls.get("title") or t.title,
                                        artist=ls.get("artist") or t.artist,
                                        album=ls.get("album") or t.album or "Library",
                                        durationSeconds=l_dur or t.duration_seconds or 180,
                                        coverArtUrl=t.cover_art_url,
                                        isrc=t.isrc,
                                        inLibrary=True,
                                        selected=True,
                                    )
                except Exception as exc:
                    logger.debug("Local search error for %s - %s: %s", t.artist, t.title, exc)

            # 2. Fast-path: If Deezer ID is already known (e.g. from Deezer extraction), register instantly
            if t.deezer_id:
                missing_count += 1
                v_id = f"ext_dz_{t.deezer_id}"
                entry = {
                    "id": v_id,
                    "title": t.title,
                    "artist": t.artist,
                    "album": t.album or "Singles",
                    "albumId": f"ext_dz_al_{t.deezer_id}",
                    "duration": t.duration_seconds or 180,
                    "coverArt": f"ext_cov_dz_{t.deezer_id}",
                    "coverUrl": t.cover_art_url,
                    "suffix": "m4a",
                    "contentType": "audio/mp4",
                    "isrc": t.isrc,
                }
                register_virtual_track(runtime.metadata, entry)
                return HydratedTrack(
                    trackId=v_id,
                    title=t.title,
                    artist=t.artist,
                    album=t.album or "Singles",
                    durationSeconds=t.duration_seconds or 180,
                    coverArtUrl=t.cover_art_url,
                    isrc=t.isrc,
                    inLibrary=False,
                    selected=True,
                )

            # 3. Virtual Track: Deezer ISRC lookup if available
            dz_match: dict[str, Any] | None = None
            if t.isrc:
                async with sem:
                    try:
                        res = await asyncio.wait_for(
                            self.http.get(f"https://api.deezer.com/track/isrc:{t.isrc}"),
                            timeout=2.0,
                        )
                        if res.status_code == 200:
                            cand = res.json()
                            if cand and cand.get("title"):
                                dz_match = cand
                    except Exception:
                        pass

            # 4. Virtual Track: Deezer search by artist + title
            if not dz_match:
                async with sem:
                    try:
                        q = f"{t.artist} {t.title}".strip()
                        res = await asyncio.wait_for(
                            self.http.get("https://api.deezer.com/search", params={"q": q, "limit": 3}),
                            timeout=2.0,
                        )
                        if res.status_code == 200:
                            items = (res.json() or {}).get("data") or []
                            for it in items:
                                it_dur = int(it.get("duration") or 0)
                                if t.duration_seconds is None or abs(it_dur - t.duration_seconds) <= 10:
                                    dz_match = it
                                    break
                    except Exception:
                        pass

            missing_count += 1
            if dz_match:
                dz_id = str(dz_match["id"])
                v_id = f"ext_dz_{dz_id}"
                dz_alb = dz_match.get("album") or {}
                cover = dz_alb.get("cover_xl") or dz_alb.get("cover_big") or t.cover_art_url
                entry = {
                    "id": v_id,
                    "title": dz_match.get("title") or t.title,
                    "artist": (dz_match.get("artist") or {}).get("name") or t.artist,
                    "album": dz_alb.get("title") or t.album or "Singles",
                    "albumId": f"ext_dz_al_{dz_alb.get('id') or dz_id}",
                    "duration": int(dz_match.get("duration") or t.duration_seconds or 180),
                    "coverArt": f"ext_cov_dz_{dz_alb.get('id') or dz_id}",
                    "coverUrl": cover,
                    "suffix": "m4a",
                    "contentType": "audio/mp4",
                    "isrc": dz_match.get("isrc") or t.isrc,
                }
                register_virtual_track(runtime.metadata, entry)
                return HydratedTrack(
                    trackId=v_id,
                    title=entry["title"],
                    artist=entry["artist"],
                    album=entry["album"],
                    durationSeconds=entry["duration"],
                    coverArtUrl=cover,
                    isrc=entry.get("isrc"),
                    inLibrary=False,
                    selected=True,
                    previewUrl=dz_match.get("preview"),
                )

            # 4. Fallback: Generic virtual track registered with YTM / JioSaavn resolution
            gen_id = f"ext_imp_{uuid.uuid4().hex[:10]}"
            entry = {
                "id": gen_id,
                "title": t.title,
                "artist": t.artist,
                "album": t.album or "Imported",
                "albumId": f"ext_imp_al_{gen_id}",
                "duration": t.duration_seconds or 180,
                "coverArt": f"ext_cov_{gen_id}",
                "coverUrl": t.cover_art_url,
                "suffix": "m4a",
                "contentType": "audio/mp4",
                "isrc": t.isrc,
            }
            register_virtual_track(runtime.metadata, entry)
            return HydratedTrack(
                trackId=gen_id,
                title=t.title,
                artist=t.artist,
                album=t.album or "Imported",
                durationSeconds=t.duration_seconds or 180,
                coverArtUrl=t.cover_art_url,
                isrc=t.isrc,
                inLibrary=False,
                selected=True,
            )

        tasks = [resolve_one(t) for t in raw.tracks]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for res in results:
            if isinstance(res, HydratedTrack):
                hydrated.append(res)
            elif isinstance(res, Exception):
                logger.warning("Track reconciliation failed: %s", res)

        preview_id = f"prev_{uuid.uuid4().hex[:12]}"
        preview = PlaylistPreview(
            previewId=preview_id,
            source=raw.source,
            sourceUrl=raw.source_url,
            name=raw.title,
            description=raw.description,
            coverArtUrl=raw.cover_art_url,
            totalTracks=len(hydrated),
            inLibraryCount=in_lib_count,
            missingCount=missing_count,
            expiresAt=time.time() + 3600.0,
            tracks=hydrated,
        )
        self.previews[preview_id] = preview
        return preview

    # ------------------------------------------------------------------
    # Confirmation & Playlist Materialization
    # ------------------------------------------------------------------

    async def confirm_import(
        self,
        runtime: Any,
        preview_id: str,
        *,
        custom_name: str | None = None,
        custom_description: str | None = None,
        selected_track_ids: list[str] | None = None,
        auto_download: bool = False,
    ) -> dict[str, Any]:
        """Materialize preview tracks into OpenSubsonic user playlists and optional Soulseek downloads."""
        preview = self.previews.get(preview_id)
        if not preview:
            raise KeyError(f"Inspection preview '{preview_id}' expired or not found.")

        # Determine tracks to include
        selected_set = set(selected_track_ids) if selected_track_ids is not None else None
        tracks_to_import = [
            t for t in preview.tracks
            if selected_set is None or t.trackId in selected_set
        ]
        if not tracks_to_import:
            raise ValueError("No tracks selected for import.")

        pid = f"ext_pl_{uuid.uuid4().hex[:12]}"
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        pl_name = (custom_name or preview.name or "Imported Playlist").strip()
        pl_desc = (custom_description or preview.description or f"Imported from {preview.source}").strip()

        track_ids = [t.trackId for t in tracks_to_import]
        entries = [runtime.metadata.tracks[tid] for tid in track_ids if tid in runtime.metadata.tracks]

        # Register in MetadataStore
        runtime.metadata.user_playlist_tracks[pid] = track_ids
        runtime.metadata.playlists[pid] = {
            "id": pid,
            "name": pl_name,
            "comment": pl_desc,
            "owner": "admin",
            "public": True,
            "songCount": len(track_ids),
            "duration": sum(t.durationSeconds for t in tracks_to_import),
            "created": now_iso,
            "changed": now_iso,
            "coverArt": tracks_to_import[0].coverArtUrl or preview.coverArtUrl or "",
        }
        runtime.metadata.mark_dirty()
        await runtime.metadata.flush()

        # Enqueue Soulseek watchdog acquisition if auto_download is enabled
        enqueued_downloads = 0
        if auto_download:
            for t in tracks_to_import:
                if not t.inLibrary and t.trackId.startswith("ext_"):
                    await runtime.watchdog.enqueue_star(t.trackId)
                    enqueued_downloads += 1
            await runtime.watchdog.sync_playlist(pid, track_ids)

        # Cleanup preview cache
        self.previews.pop(preview_id, None)

        return {
            "success": True,
            "playlistId": pid,
            "name": pl_name,
            "description": pl_desc,
            "trackCount": len(tracks_to_import),
            "inLibraryCount": sum(1 for t in tracks_to_import if t.inLibrary),
            "missingCount": sum(1 for t in tracks_to_import if not t.inLibrary),
            "autoDownloadEnqueued": enqueued_downloads,
        }
