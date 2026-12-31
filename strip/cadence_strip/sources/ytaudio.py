"""YouTube audio for playback: which video is a song, and that video's audio stream (yt-dlp, no sign-in).

Without a sign-in YouTube gives AAC at about 128 kbps (format 140), the best that plays everywhere (the iPhone app
cannot play WebM/Opus). Finding a song searches YouTube Music's Songs list, whose entries are the label's own audio
(no intros, no video edits), and takes the one whose title, artist and length agree.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from cadence_strip.cache import TtlCache
from cadence_strip.ranking import base_title, fold, is_variant, words
from cadence_strip.sources.youtube import _HEADERS, _VIDEO_ID, YouTubeBusy, YouTubeMusic, _duration, _find, _runs, clean_title

logger = logging.getLogger(__name__)

MUSIC_SEARCH_URL = "https://music.youtube.com/youtubei/v1/search?prettyPrint=false"
NEXT_URL = "https://music.youtube.com/youtubei/v1/next?prettyPrint=false"
_RADIO_TTL = 6 * 3600.0
_SONGS_ONLY = "EgWKAQIIAWoSEAMQCRAEEAUQChAVEBAQDhAR"
_FOUND_TTL = 30 * 24 * 3600.0
_MISS_TTL = 24 * 3600.0
_AT_ONCE = 3  # yt-dlp runs in threads; a few at a time is plenty for one household.
_BOT_WORDS = ("sign in to confirm", "not a bot", "429", "too many requests")
_COOLDOWN = 120.0


class YouTubeAudioError(Exception):
    """yt-dlp could not get this video's audio (removed, private, age-restricted or blocked)."""


@dataclass
class Audio:
    url: str
    headers: dict[str, str]
    size: int
    content_type: str
    bitrate: int
    expires: float  # time.time() after which YouTube refuses the link.


def pick_song(rows: list[dict[str, Any]], *, title: str, artist: str, duration: int) -> str:
    """The video that is this song, or ""."""
    want = base_title(title)
    credited = {" ".join(words(a)) for a in re.split(r",|&| and | feat\.? | ft\.? | x ", artist) if words(a)}
    variant = is_variant({"title": title})
    best: tuple[int, int, str] | None = None
    for place, row in enumerate(rows):
        if base_title(row["title"]) != want or is_variant({"title": row["title"]}) != variant:
            continue
        names = {" ".join(words(a)) for a in re.split(r",|&| and ", row["artist"]) if words(a)}
        if credited and not (names & credited) and not any(c in fold(row["artist"]) for c in credited):
            continue
        gap = abs(row["duration"] - duration) if duration and row["duration"] else 0
        if duration and row["duration"] and gap > max(5, duration * 0.04):
            continue
        if best is None or (gap, place) < best[:2]:
            best = (gap, place, row["video"])
    return best[2] if best else ""


def _expiry(url: str) -> float:
    try:
        return float(parse_qs(urlparse(url).query)["expire"][0])
    except (KeyError, ValueError, IndexError):
        return time.time() + 3600.0


def best_audio(info: dict[str, Any]) -> dict[str, Any] | None:
    """M4A/AAC audio over plain HTTPS (seekable, plays on every Cadence app), the highest bitrate first."""
    ok = [
        f for f in info.get("formats") or []
        if isinstance(f, dict) and f.get("url") and f.get("vcodec") in (None, "none")
        and f.get("acodec") not in (None, "none") and f.get("ext") == "m4a"
        and str(f.get("protocol") or "") in ("https", "http")
    ]
    ok.sort(key=lambda f: float(f.get("abr") or f.get("tbr") or 0), reverse=True)
    return ok[0] if ok else None


class YouTubeAudio:
    def __init__(self, music: YouTubeMusic, cache: TtlCache) -> None:
        self.music = music
        self.cache = cache
        self._links: dict[str, Audio] = {}
        self._slots = asyncio.Semaphore(_AT_ONCE)
        self._cooldown_until = 0.0

    @property
    def busy(self) -> bool:
        return time.monotonic() < self._cooldown_until

    # -- which video ------------------------------------------------------------------------------------------------

    async def find_song(self, *, title: str, artist: str, duration: int) -> str:
        lead = re.split(r",|&| feat\.? | ft\.? ", artist)[0].strip()
        key = f"ytsong:{fold(lead)}:{fold(title)}:{duration // 5}"
        found = await self.cache.get_or_fetch(
            key, lambda: self._find_song(f"{lead} {title}", title, artist, duration), _FOUND_TTL, empty_ttl=_MISS_TTL
        )
        return found or ""

    async def _find_song(self, query: str, title: str, artist: str, duration: int) -> str:
        music = self.music
        if music.busy:
            raise YouTubeBusy("YouTube Music is busy.")
        body = {"context": {"client": music._client_context()}, "query": query, "params": _SONGS_ONLY}
        res = await music.client.post(MUSIC_SEARCH_URL, json=body, headers=_HEADERS, timeout=5.0)
        if res.status_code == 429:
            raise YouTubeBusy("YouTube Music is busy.")
        res.raise_for_status()
        data = res.json()
        music._learn_visitor(data)
        rows: list[dict[str, Any]] = []
        for shelf in _shelves(data):
            rows.extend(search_rows(shelf))
        return pick_song(rows, title=title, artist=artist, duration=duration)

    async def song_of_video(self, video: str, *, title: str, channel: str) -> str:
        """A video from YouTube's results as a song ("The Weeknd - Blinding Lights (Official Video)" is Blinding
        Lights), so its radio is music like it; "" for a video that is not a song (a review, a podcast)."""
        return await self.cache.get_or_fetch(
            f"ytsv:{video}", lambda: self._song_of_video(title, channel), _FOUND_TTL, empty_ttl=_FOUND_TTL
        ) or ""

    async def _song_of_video(self, title: str, channel: str) -> str:
        music = self.music
        if music.busy:
            raise YouTubeBusy("YouTube Music is busy.")
        body = {"context": {"client": music._client_context()}, "query": title, "params": _SONGS_ONLY}
        res = await music.client.post(MUSIC_SEARCH_URL, json=body, headers=_HEADERS, timeout=5.0)
        if res.status_code == 429:
            raise YouTubeBusy("YouTube Music is busy.")
        res.raise_for_status()
        rows = [r for shelf in _shelves(res.json()) for r in search_rows(shelf)][:3]
        said = set(words(f"{title} {channel}"))
        for row in rows:
            name, by = words(base_title(row["title"])), words(re.split(r",|&", row["artist"])[0])
            if name and by and set(name) <= said and set(by) <= said:
                return row["video"]
        return ""

    # -- songs like it ----------------------------------------------------------------------------------------------

    async def radio(self, video: str) -> list[dict[str, Any]]:
        """YouTube Music's radio for this song: about 50 songs like it, the song itself first."""
        if not _VIDEO_ID.match(video):
            return []
        return await self.cache.get_or_fetch(f"ytradio:{video}", lambda: self._radio(video), _RADIO_TTL, empty_ttl=60.0)

    async def _radio(self, video: str) -> list[dict[str, Any]]:
        music = self.music
        if music.busy:
            raise YouTubeBusy("YouTube Music is busy.")
        body = {"context": {"client": music._client_context()}, "videoId": video, "playlistId": f"RDAMVM{video}",
                "isAudioOnly": True}
        res = await music.client.post(NEXT_URL, json=body, headers=_HEADERS, timeout=5.0)
        if res.status_code == 429:
            raise YouTubeBusy("YouTube Music is busy.")
        res.raise_for_status()
        data = res.json()
        music._learn_visitor(data)
        return radio_rows(data)

    # -- its audio --------------------------------------------------------------------------------------------------

    async def audio(self, video: str, *, fresh: bool = False) -> Audio:
        known = self._links.get(video)
        if known and not fresh and known.expires - 300 > time.time():
            return known
        if self.busy:
            raise YouTubeBusy("YouTube is asking us to slow down.")
        async with self._slots:
            try:
                info = await asyncio.to_thread(_extract, video)
            except YouTubeAudioError as exc:
                if any(w in str(exc).lower() for w in _BOT_WORDS):
                    self._cooldown_until = time.monotonic() + _COOLDOWN
                    raise YouTubeBusy("YouTube is asking us to slow down.") from exc
                raise
        fmt = best_audio(info)
        if fmt is None:
            raise YouTubeAudioError(f"No playable audio for {video}.")
        url = str(fmt["url"])
        found = Audio(
            url=url,
            headers={k: v for k, v in (fmt.get("http_headers") or {}).items() if k.lower() in ("user-agent", "accept", "accept-language", "origin", "referer")},
            size=int(fmt.get("filesize") or 0),
            content_type="audio/mp4",
            bitrate=round(float(fmt.get("abr") or fmt.get("tbr") or 0)),
            expires=_expiry(url),
        )
        self._links[video] = found
        while len(self._links) > 500:
            self._links.pop(next(iter(self._links)))
        return found

    def forget(self, video: str) -> None:
        self._links.pop(video, None)


def radio_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Songs of a radio queue: title, "Artist & Artist • Album • 2019", length."""
    panels = _find(data, "playlistPanelRenderer")
    out: list[dict[str, Any]] = []
    for item in (panels[0].get("contents") or []) if panels else []:
        v = item.get("playlistPanelVideoRenderer") or {}
        video = v.get("videoId") or ""
        if not _VIDEO_ID.match(video):
            continue
        parts: list[list[str]] = [[]]
        for run in (v.get("longBylineText") or {}).get("runs") or []:
            text = run.get("text", "")
            if text.strip() == "•":
                parts.append([])
            else:
                parts[-1].append(text)
        artist = "".join(parts[0]).strip()
        album = "".join(parts[1]).strip() if len(parts) > 2 else ""  # Artist • Album • Year; videos have no album.
        out.append({
            "video": video,
            "title": clean_title(_runs(v.get("title")), artist),
            "artist": artist,
            "album": album,
            "duration": _duration(_runs(v.get("lengthText"))),
            "cover": str((((v.get("thumbnail") or {}).get("thumbnails") or [{}])[-1]).get("url") or ""),
        })
    return out


def _page_type(run: dict[str, Any]) -> str:
    browse = (run.get("navigationEndpoint") or {}).get("browseEndpoint") or {}
    config = (browse.get("browseEndpointContextSupportedConfigs") or {}).get("browseEndpointContextMusicConfig") or {}
    return str(config.get("pageType") or "")


def search_rows(shelf: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows of YouTube Music's Songs search: title, then "Artist • Album • 3:22"."""
    out: list[dict[str, Any]] = []
    for row in shelf:
        mr = row.get("musicResponsiveListItemRenderer") or {}
        video = (mr.get("playlistItemData") or {}).get("videoId") or ""
        cols = [((c.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}) for c in mr.get("flexColumns") or []]
        if not _VIDEO_ID.match(video) or len(cols) < 2:
            continue
        runs = cols[1].get("runs") or []
        artists = [r.get("text", "") for r in runs if _page_type(r) == "MUSIC_PAGE_TYPE_ARTIST"]
        if not artists and runs:
            artists = [runs[0].get("text", "")]  # Artists YouTube has no page for come without a link.
        length = next((r.get("text", "") for r in reversed(runs) if re.fullmatch(r"\d+(?::\d\d)+", r.get("text", "").strip())), "")
        out.append({"video": video, "title": _runs(cols[0]), "artist": ", ".join(artists), "duration": _duration(length)})
    return out


def _shelves(data: dict[str, Any]) -> list[list[dict[str, Any]]]:
    tabs = ((data.get("contents") or {}).get("tabbedSearchResultsRenderer") or {}).get("tabs") or []
    sections = ((((tabs[0] if tabs else {}).get("tabRenderer") or {}).get("content") or {}).get("sectionListRenderer") or {}).get("contents") or []
    return [(s.get("musicShelfRenderer") or {}).get("contents") or [] for s in sections if s.get("musicShelfRenderer")]


def _extract(video: str) -> dict[str, Any]:
    import yt_dlp  # Imported here: loading it takes a moment, and only playback needs it.

    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True, "socket_timeout": 10,
            "format": "bestaudio[ext=m4a]/bestaudio", "logger": _Quiet()}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video}", download=False)
    except Exception as exc:
        raise YouTubeAudioError(str(exc)) from exc
    if not isinstance(info, dict):
        raise YouTubeAudioError(f"Nothing found for {video}.")
    return info


class _Quiet:
    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        logger.debug("[yt-dlp] %s", msg)

    def error(self, msg: str) -> None:
        logger.info("[yt-dlp] %s", msg)
