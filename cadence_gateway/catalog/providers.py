"""Zero-auth async HTTP catalog providers for Apple/iTunes, Deezer, and YouTube Music."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

from cadence_gateway.catalog.blending import (
    clean_youtube_title_parts,
    parse_duration_to_seconds,
    register_virtual_album,
    register_virtual_track,
    upgrade_itunes_artwork,
)
from cadence_gateway.store.metadata import MetadataStore, resolve_genre_name

logger = logging.getLogger(__name__)

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Cadence/1.0"
_YTM_CLIENT = {"clientName": "WEB_REMIX", "clientVersion": "1.20240401.01.00", "hl": "en", "gl": "US"}
_YT_WEB_CLIENT = {"clientName": "WEB", "clientVersion": "2.20240401.01.00", "hl": "en", "gl": "US"}

_SUGGEST_NOISE_RE = re.compile(r"\s*(?:lyrics|audio|official video|music video|full album)$", re.I)
_YTV_SHORT_RE = re.compile(r"(?:https?://)?(?:www\.)?youtu\.be/([a-zA-Z0-9_-]{11})", re.I)
_YTV_WATCH_RE = re.compile(
    r"(?:https?://)?(?:[a-zA-Z0-9-]+\.)?youtube\.com/watch\?(?:[^&]+&)*v=([a-zA-Z0-9_-]{11})", re.I
)
_YTV_SHORTS_RE = re.compile(
    r"(?:https?://)?(?:[a-zA-Z0-9-]+\.)?youtube\.com/shorts/([a-zA-Z0-9_-]{11})", re.I
)
_YTV_EMBED_RE = re.compile(
    r"(?:https?://)?(?:[a-zA-Z0-9-]+\.)?youtube\.com/(?:embed|v)/([a-zA-Z0-9_-]{11})", re.I
)
_YTV_PARAM_RE = re.compile(r"(?:^|[?&])v=([a-zA-Z0-9_-]{11})(?:[&?]|$)", re.I)


def extract_youtube_video_id(text: str | None) -> str | None:
    """Extract an 11-char YouTube video ID from watch/youtu.be/shorts/embed URLs."""
    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    if "%" in raw:
        try:
            raw = unquote(raw)
        except Exception:
            pass
    for pattern in (_YTV_SHORT_RE, _YTV_WATCH_RE, _YTV_SHORTS_RE, _YTV_EMBED_RE, _YTV_PARAM_RE):
        match = pattern.search(raw)
        if match:
            return match.group(1)
    return None


def _parse_netscape_cookies(cookies_file: Path | None) -> str | None:
    if not cookies_file or not cookies_file.is_file():
        return None
    try:
        pairs: list[str] = []
        for line in cookies_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                pairs.append(f"{parts[5]}={parts[6]}")
        return "; ".join(pairs) if pairs else None
    except OSError:
        return None


class CatalogProviders:
    """Pooled async provider queries against Apple iTunes, Deezer, and YouTube Music."""

    def __init__(self, http_client: httpx.AsyncClient, cookies_file: Path | None = None) -> None:
        self.http = http_client
        self.cookies_file = cookies_file
        self._suggest_cache: dict[str, tuple[float, list[str]]] = {}
        self._home_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._playlists_cache: tuple[float, list[dict[str, Any]]] | None = None

    def _yt_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "User-Agent": _UA}
        cookie = _parse_netscape_cookies(self.cookies_file)
        if cookie:
            headers["Cookie"] = cookie
        return headers

    async def _get_json(self, url: str, *, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
        try:
            res = await self.http.get(url, params=params, headers={"User-Agent": _UA}, timeout=timeout)
            if res.status_code == 200:
                data = res.json()
                return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    async def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 4.5,
    ) -> dict[str, Any]:
        try:
            res = await self.http.post(url, json=payload, headers=headers or self._yt_headers(), timeout=timeout)
            if res.status_code == 200:
                data = res.json()
                return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    # ------------------------------------------------------------------
    # YouTube Music Suggestions & Direct Video Resolution
    # ------------------------------------------------------------------

    async def get_ytmusic_suggestions(self, query: str) -> list[str]:
        q = query.strip().lower()
        if not q:
            return []
        now = time.monotonic()
        cached = self._suggest_cache.get(q)
        if cached and now < cached[0]:
            return cached[1]

        data = await self._post_json(
            "https://music.youtube.com/youtubei/v1/music/get_search_suggestions?prettyPrint=false",
            {"input": q, "context": {"client": _YTM_CLIENT}},
            timeout=3.5,
        )
        contents = (
            (data.get("contents") or [{}])[0]
            .get("searchSuggestionsSectionRenderer", {})
            .get("contents", [])
        )
        seen: list[str] = []
        for entry in contents:
            text = ""
            if "searchSuggestionRenderer" in entry:
                runs = entry["searchSuggestionRenderer"].get("suggestion", {}).get("runs") or []
                text = "".join(r.get("text", "") for r in runs)
            elif "musicResponsiveListItemRenderer" in entry:
                cols = entry["musicResponsiveListItemRenderer"].get("flexColumns") or []
                if cols:
                    runs = cols[0].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []
                    text = "".join(r.get("text", "") for r in runs)
            cleaned = _SUGGEST_NOISE_RE.sub("", text).strip()
            if cleaned and cleaned not in seen:
                seen.append(cleaned)

        # Only cache non-empty results so transient YTM gaps/timeouts don't poison a prefix for 30m.
        if seen:
            self._suggest_cache[q] = (now + 1800.0, seen)
        elif " " in q:
            # Prefix fallback from recently cached suggestions (e.g. "i wish" -> "i wish i...")
            words = q.split()
            for k in range(len(words) - 1, 0, -1):
                prefix = " ".join(words[:k])
                prev = self._suggest_cache.get(prefix)
                if prev and now < prev[0]:
                    filtered = [s for s in prev[1] if q in s.lower()]
                    if filtered:
                        return filtered
        return seen

    async def resolve_direct_youtube_track(
        self,
        video_id: str,
        metadata: MetadataStore,
    ) -> dict[str, Any] | None:
        song_id = f"ext_ytv_{video_id}"
        existing = metadata.tracks.get(song_id)
        if isinstance(existing, dict):
            return existing

        raw_title: str | None = None
        raw_author: str | None = None
        dur_sec = 240
        thumb = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        channel_id = "hub"

        player = await self._post_json(
            "https://www.youtube.com/youtubei/v1/player",
            {"context": {"client": _YT_WEB_CLIENT}, "videoId": video_id},
            timeout=2.5,
        )
        vd = player.get("videoDetails") or {}
        if vd.get("title"):
            raw_title = vd["title"]
            raw_author = vd.get("author")
            channel_id = vd.get("channelId") or "hub"
            dur_sec = int(vd.get("lengthSeconds") or 240)
            thumbs = (vd.get("thumbnail") or {}).get("thumbnails") or []
            if thumbs:
                thumb = thumbs[-1].get("url") or thumb

        if not raw_title:
            oembed = await self._get_json(
                "https://www.youtube.com/oembed",
                params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
                timeout=3.0,
            )
            if oembed.get("title"):
                raw_title = oembed["title"]
                raw_author = oembed.get("author_name")
                thumb = oembed.get("thumbnail_url") or thumb

        if not raw_title:
            return None

        artist, title = clean_youtube_title_parts(raw_title, raw_author or "YouTube")
        track_meta = {
            "id": song_id,
            "parent": "ext_yt_al_hub",
            "isDir": False,
            "title": title,
            "album": "YouTube",
            "albumId": "ext_yt_al_hub",
            "artist": artist,
            "artistId": f"ext_yt_ar_{channel_id}",
            "track": 1,
            "discNumber": 1,
            "year": datetime.now(timezone.utc).year,
            "genre": "YouTube",
            "coverArt": f"ext_cov_ytv_{video_id}",
            "coverUrl": thumb,
            "size": round(dur_sec * 16000),
            "contentType": "audio/mp4",
            "suffix": "m4a",
            "duration": dur_sec,
            "bitRate": 160,
            "type": "music",
            "videoId": video_id,
            "source": "youtube_video",
        }
        return register_virtual_track(metadata, track_meta)

    # ------------------------------------------------------------------
    # Apple / iTunes + Deezer Search & Pagination
    # ------------------------------------------------------------------

    async def query_apple_music(
        self,
        term: str,
        *,
        song_limit: int = 30,
        album_limit: int = 15,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        songs_data, albums_data = await asyncio.gather(
            self._get_json(
                "https://itunes.apple.com/search",
                params={"term": term, "entity": "song", "limit": song_limit, "country": "US"},
            ),
            self._get_json(
                "https://itunes.apple.com/search",
                params={"term": term, "entity": "album", "limit": album_limit, "country": "US"},
            ),
        )
        return list(songs_data.get("results") or []), list(albums_data.get("results") or [])

    async def lookup_apple_collection(self, collection_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        data = await self._get_json(
            "https://itunes.apple.com/lookup",
            params={"id": collection_id, "entity": "song", "country": "US"},
        )
        results = data.get("results") or []
        coll = next((r for r in results if r.get("wrapperType") == "collection"), results[0] if results else {})
        songs = [r for r in results if r.get("wrapperType") == "track"]
        return coll, songs

    async def lookup_apple_artist_albums(self, raw_artist_id: str) -> list[dict[str, Any]]:
        if not raw_artist_id.isdigit():
            return []
        data = await self._get_json(
            "https://itunes.apple.com/lookup",
            params={"id": raw_artist_id, "entity": "album", "country": "US"},
        )
        return [r for r in (data.get("results") or []) if r.get("wrapperType") == "collection"]

    async def lookup_itunes_artwork(self, raw_id: str) -> str | None:
        if not raw_id.isdigit():
            return None
        data = await self._get_json("https://itunes.apple.com/lookup", params={"id": raw_id}, timeout=4.0)
        items = data.get("results") or []
        if items and items[0].get("artworkUrl100"):
            return upgrade_itunes_artwork(items[0]["artworkUrl100"])
        return None

    async def lookup_apple_artist_name(self, raw_artist_id: str) -> str | None:
        if not str(raw_artist_id).isdigit():
            return None
        data = await self._get_json(
            "https://itunes.apple.com/lookup",
            params={"id": str(raw_artist_id), "entity": "allArtist"},
            timeout=4.0,
        )
        items = data.get("results") or []
        if items and items[0].get("artistName"):
            return items[0]["artistName"]
        return None

    async def search_deezer_all(
        self,
        term: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        tracks_res, albums_res, artists_res = await asyncio.gather(
            self._get_json("https://api.deezer.com/search", params={"q": term, "limit": 30}),
            self._get_json("https://api.deezer.com/search/album", params={"q": term, "limit": 15}),
            self._get_json("https://api.deezer.com/search/artist", params={"q": term, "limit": 10}),
        )
        return (
            list(tracks_res.get("data") or []),
            list(albums_res.get("data") or []),
            list(artists_res.get("data") or []),
        )

    async def get_deezer_album(self, raw_album_id: str) -> dict[str, Any]:
        return await self._get_json(f"https://api.deezer.com/album/{raw_album_id}")

    async def get_full_album_tracks(self, raw_album_id: str) -> list[dict[str, Any]]:
        first = await self._get_json(f"https://api.deezer.com/album/{raw_album_id}/tracks", params={"limit": 100})
        tracks = list(first.get("data") or [])
        total = int(first.get("total") or len(tracks))
        if total > 100:
            pages = [
                self._get_json(
                    f"https://api.deezer.com/album/{raw_album_id}/tracks",
                    params={"limit": 100, "index": i * 100},
                )
                for i in range(1, 5)
                if i * 100 < total
            ]
            for page in await asyncio.gather(*pages):
                tracks.extend(page.get("data") or [])
        return tracks

    async def get_deezer_artist(self, raw_artist_id: str) -> dict[str, Any]:
        return await self._get_json(f"https://api.deezer.com/artist/{raw_artist_id}")

    async def search_deezer_artist(self, name: str) -> dict[str, Any] | None:
        res = await self._get_json("https://api.deezer.com/search/artist", params={"q": name, "limit": 1})
        items = res.get("data") or []
        return items[0] if items else None

    async def get_full_artist_albums(self, raw_artist_id: str) -> list[dict[str, Any]]:
        first = await self._get_json(f"https://api.deezer.com/artist/{raw_artist_id}/albums", params={"limit": 100})
        releases = list(first.get("data") or [])
        total = int(first.get("total") or len(releases))
        if total > 100:
            pages = [
                self._get_json(
                    f"https://api.deezer.com/artist/{raw_artist_id}/albums",
                    params={"limit": 100, "index": i * 100},
                )
                for i in range(1, 5)
                if i * 100 < total
            ]
            for page in await asyncio.gather(*pages):
                releases.extend(page.get("data") or [])

        type_rank = {"album": 1, "ep": 2, "compile": 3, "single": 4}
        releases.sort(
            key=lambda a: (
                type_rank.get(str(a.get("record_type") or ""), 5),
                -(_date_sort_int(a.get("release_date"))),
            )
        )
        return releases

    async def get_deezer_artist_related(self, raw_artist_id: str, limit: int = 15) -> list[dict[str, Any]]:
        res = await self._get_json(f"https://api.deezer.com/artist/{raw_artist_id}/related", params={"limit": limit})
        return list(res.get("data") or [])

    async def get_deezer_artist_radio(self, raw_artist_id: str) -> list[dict[str, Any]]:
        res = await self._get_json(f"https://api.deezer.com/artist/{raw_artist_id}/radio")
        return list(res.get("data") or [])

    async def get_deezer_artist_top(self, raw_artist_id: str, limit: int = 50) -> list[dict[str, Any]]:
        res = await self._get_json(f"https://api.deezer.com/artist/{raw_artist_id}/top", params={"limit": limit})
        return list(res.get("data") or [])

    async def search_deezer_tracks_by_artist(self, artist_name: str, limit: int = 30) -> list[dict[str, Any]]:
        res = await self._get_json(
            "https://api.deezer.com/search/track",
            params={"q": f'artist:"{artist_name}"', "limit": limit},
        )
        return list(res.get("data") or [])

    async def search_deezer_tracks(self, query: str, limit: int = 30) -> list[dict[str, Any]]:
        res = await self._get_json("https://api.deezer.com/search/track", params={"q": query, "limit": limit})
        return list(res.get("data") or [])

    async def search_deezer_genre_tracks(self, genre_name: str, limit: int = 30) -> list[dict[str, Any]]:
        if not genre_name:
            return []
        clean_genre = genre_name.strip()
        tracks = await self.search_deezer_tracks(f'genre:"{clean_genre}"', limit=limit)
        if not tracks:
            tracks = await self.search_deezer_tracks(clean_genre, limit=limit)
        return tracks

    # ------------------------------------------------------------------
    # YouTube Search, Home Feeds, Browse & Automix Radio
    # ------------------------------------------------------------------

    async def query_youtube_videos(self, search_query: str, limit: int = 20) -> list[dict[str, Any]]:
        if not search_query or len(search_query.strip()) < 3:
            return []
        data = await self._post_json(
            "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
            {"context": {"client": _YT_WEB_CLIENT}, "query": search_query.strip()},
            timeout=2.5,
        )
        contents = (
            data.get("contents", {})
            .get("twoColumnSearchResultsRenderer", {})
            .get("primaryContents", {})
            .get("sectionListRenderer", {})
            .get("contents", [{}])[0]
            .get("itemSectionRenderer", {})
            .get("contents", [])
        )
        videos: list[dict[str, Any]] = []
        for entry in contents:
            vr = entry.get("videoRenderer")
            if not vr:
                continue
            badges = vr.get("badges") or []
            is_live = any(
                b.get("metadataBadgeRenderer", {}).get("style") == "BADGE_STYLE_TYPE_LIVE_NOW"
                for b in badges
            ) or not vr.get("lengthText")
            if is_live:
                continue
            dur_sec = parse_duration_to_seconds((vr.get("lengthText") or {}).get("simpleText"))
            if dur_sec < 45:
                continue
            vid = vr.get("videoId")
            if not vid:
                continue
            title = "".join(r.get("text", "") for r in (vr.get("title") or {}).get("runs") or [])
            owner_runs = (vr.get("ownerText") or {}).get("runs") or (vr.get("shortBylineText") or {}).get("runs") or []
            channel = owner_runs[0].get("text", "YouTube") if owner_runs else "YouTube"
            channel_id = (
                owner_runs[0].get("navigationEndpoint", {}).get("browseEndpoint", {}).get("browseId", "hub")
                if owner_runs
                else "hub"
            )
            thumbs = (vr.get("thumbnail") or {}).get("thumbnails") or []
            thumb = thumbs[-1].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            videos.append(
                {
                    "videoId": vid,
                    "title": title,
                    "channel": channel,
                    "channelId": channel_id,
                    "durSec": dur_sec,
                    "thumb": thumb,
                }
            )
            if len(videos) >= limit:
                break
        return videos

    async def get_ytmusic_home_albums(self, list_type: str, metadata: MetadataStore) -> list[dict[str, Any]]:
        norm_type = list_type.lower()
        key = "frequent" if norm_type in ("frequent", "recent") else ("random" if norm_type == "random" else "newest")
        now = time.monotonic()
        cached = self._home_cache.get(key)
        if cached and now < cached[0]:
            return cached[1]

        browse_id = (
            "FEmusic_explore" if key == "newest" else ("FEmusic_home" if key == "frequent" else "FEmusic_charts")
        )
        data = await self._post_json(
            "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false",
            {"context": {"client": _YTM_CLIENT}, "browseId": browse_id},
            timeout=4.0,
        )
        sections = (
            data.get("contents", {})
            .get("singleColumnBrowseResultsRenderer", {})
            .get("tabs", [{}])[0]
            .get("tabRenderer", {})
            .get("content", {})
            .get("sectionListRenderer", {})
            .get("contents", [])
        )
        items: list[dict[str, Any]] = []
        now_year = datetime.now(timezone.utc).year

        if key == "newest":
            section = next(
                (
                    s
                    for s in sections
                    if any(
                        re.search(r"new albums|new releases", r.get("text", ""), re.I)
                        for r in s.get("musicCarouselShelfRenderer", {})
                        .get("header", {})
                        .get("musicCarouselShelfBasicHeaderRenderer", {})
                        .get("title", {})
                        .get("runs", [])
                    )
                ),
                None,
            )
            for it in (section or {}).get("musicCarouselShelfRenderer", {}).get("contents", []):
                tr = it.get("musicTwoRowItemRenderer")
                if not tr:
                    continue
                title = ((tr.get("title") or {}).get("runs") or [{}])[0].get("text")
                subtitle = "".join(r.get("text", "") for r in (tr.get("subtitle") or {}).get("runs") or [])
                b_id = tr.get("navigationEndpoint", {}).get("browseEndpoint", {}).get("browseId")
                thumbs = tr.get("thumbnailRenderer", {}).get("musicThumbnailRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
                thumb = thumbs[-1].get("url") if thumbs else None
                if not title or not b_id:
                    continue
                album_id = f"ext_yt_al_{b_id}"
                cover_id = f"ext_cov_yt_al_{b_id}"
                artist = re.sub(r"^(?:Album|Single|EP)\s*•\s*", "", subtitle, flags=re.I).strip() or "Various Artists"
                items.append(
                    register_virtual_album(
                        metadata,
                        {
                            "id": album_id,
                            "name": title,
                            "title": title,
                            "artist": artist,
                            "artistId": "ext_yt_ar_hub",
                            "coverArt": cover_id,
                            "songCount": 10,
                            "duration": 2100,
                            "year": now_year,
                            "genre": "New Release",
                            "coverUrl": thumb,
                            "source": "youtube_browse_album",
                            "browseId": b_id,
                        },
                    )
                )
        elif key == "frequent":
            section = next(
                (
                    s
                    for s in sections
                    if any(
                        re.search(r"quick picks|trending|mixed", r.get("text", ""), re.I)
                        for r in s.get("musicCarouselShelfRenderer", {})
                        .get("header", {})
                        .get("musicCarouselShelfBasicHeaderRenderer", {})
                        .get("title", {})
                        .get("runs", [])
                    )
                ),
                None,
            )
            for it in (section or {}).get("musicCarouselShelfRenderer", {}).get("contents", []):
                mr = it.get("musicResponsiveListItemRenderer")
                if not mr:
                    continue
                cols = mr.get("flexColumns") or []
                r0 = (cols[0].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []) if cols else []
                r1 = (cols[1].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []) if len(cols) > 1 else []
                title = r0[0].get("text") if r0 else None
                artist = r1[0].get("text") if r1 else "YouTube Music"
                vid = (mr.get("playlistItemData") or {}).get("videoId") or (
                    r0[0].get("navigationEndpoint", {}).get("watchEndpoint", {}).get("videoId") if r0 else None
                )
                thumbs = mr.get("thumbnail", {}).get("musicThumbnailRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
                thumb = thumbs[-1].get("url") if thumbs else None
                if not title or not vid:
                    continue
                album_id = f"ext_yt_al_{vid}"
                cover_id = f"ext_cov_ytv_{vid}"
                song_id = f"ext_ytv_{vid}"
                register_virtual_track(
                    metadata,
                    {
                        "id": song_id,
                        "parent": album_id,
                        "isDir": False,
                        "title": title,
                        "album": "Quick Picks",
                        "albumId": album_id,
                        "artist": artist,
                        "artistId": "ext_yt_ar_hub",
                        "track": 1,
                        "discNumber": 1,
                        "year": now_year,
                        "genre": "Quick Picks",
                        "coverArt": cover_id,
                        "coverUrl": thumb,
                        "size": 4_000_000,
                        "contentType": "audio/mp4",
                        "suffix": "m4a",
                        "duration": 210,
                        "bitRate": 160,
                        "type": "music",
                        "videoId": vid,
                        "source": "youtube_video",
                    },
                )
                items.append(
                    register_virtual_album(
                        metadata,
                        {
                            "id": album_id,
                            "name": title,
                            "title": title,
                            "artist": artist,
                            "artistId": "ext_yt_ar_hub",
                            "coverArt": cover_id,
                            "songCount": 1,
                            "duration": 210,
                            "year": now_year,
                            "genre": "Quick Picks",
                            "coverUrl": thumb,
                            "source": "youtube_quick_pick",
                            "tracks": [song_id],
                        },
                    )
                )
        else:
            section = next(
                (
                    s
                    for s in sections
                    if any(
                        re.search(r"top albums|charts", r.get("text", ""), re.I)
                        for r in s.get("musicCarouselShelfRenderer", {})
                        .get("header", {})
                        .get("musicCarouselShelfBasicHeaderRenderer", {})
                        .get("title", {})
                        .get("runs", [])
                    )
                ),
                None,
            )
            for idx, it in enumerate((section or {}).get("musicCarouselShelfRenderer", {}).get("contents", [])):
                tr = it.get("musicTwoRowItemRenderer")
                mr = it.get("musicResponsiveListItemRenderer")
                title = artist = b_id = thumb = None
                if tr:
                    title = ((tr.get("title") or {}).get("runs") or [{}])[0].get("text")
                    artist = "".join(r.get("text", "") for r in (tr.get("subtitle") or {}).get("runs") or []) or "Top Charts"
                    b_id = tr.get("navigationEndpoint", {}).get("browseEndpoint", {}).get("browseId")
                    thumbs = tr.get("thumbnailRenderer", {}).get("musicThumbnailRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
                    thumb = thumbs[-1].get("url") if thumbs else None
                elif mr:
                    cols = mr.get("flexColumns") or []
                    title = ((cols[0].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or [{}])[0].get("text")) if cols else None
                    artist = ((cols[1].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or [{}])[0].get("text")) if len(cols) > 1 else "Top Charts"
                    b_id = mr.get("navigationEndpoint", {}).get("browseEndpoint", {}).get("browseId")
                    thumbs = mr.get("thumbnail", {}).get("musicThumbnailRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
                    thumb = thumbs[-1].get("url") if thumbs else None
                if not title:
                    continue
                album_id = f"ext_yt_al_{b_id}" if b_id else f"ext_yt_al_chart_{idx}"
                cover_id = f"ext_cov_yt_al_{b_id}" if b_id else "ext_cov_yt_logo"
                items.append(
                    register_virtual_album(
                        metadata,
                        {
                            "id": album_id,
                            "name": title,
                            "title": title,
                            "artist": artist,
                            "artistId": "ext_yt_ar_hub",
                            "coverArt": cover_id,
                            "songCount": 12,
                            "duration": 2400,
                            "year": now_year,
                            "genre": "Charts",
                            "coverUrl": thumb,
                            "source": "youtube_browse_album",
                            "browseId": b_id,
                        },
                    )
                )

        if items:
            self._home_cache[key] = (now + 1800.0, items)
        return items

    async def get_ytmusic_curated_playlists(self, metadata: MetadataStore) -> list[dict[str, Any]]:
        now = time.monotonic()
        if self._playlists_cache and now < self._playlists_cache[0]:
            return self._playlists_cache[1]

        data = await self._post_json(
            "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false",
            {"context": {"client": _YTM_CLIENT}, "browseId": "FEmusic_explore"},
            timeout=4.0,
        )
        sections = (
            data.get("contents", {})
            .get("singleColumnBrowseResultsRenderer", {})
            .get("tabs", [{}])[0]
            .get("tabRenderer", {})
            .get("content", {})
            .get("sectionListRenderer", {})
            .get("contents", [])
        )
        playlists: list[dict[str, Any]] = []
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        for sec in sections:
            for it in sec.get("musicCarouselShelfRenderer", {}).get("contents", []):
                tr = it.get("musicTwoRowItemRenderer")
                if not tr:
                    continue
                b_id = tr.get("navigationEndpoint", {}).get("browseEndpoint", {}).get("browseId") or ""
                if not b_id.startswith("VL"):
                    continue
                title = ((tr.get("title") or {}).get("runs") or [{}])[0].get("text")
                subtitle = "".join(r.get("text", "") for r in (tr.get("subtitle") or {}).get("runs") or []) or "Curated Mix"
                thumbs = tr.get("thumbnailRenderer", {}).get("musicThumbnailRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
                thumb = thumbs[-1].get("url") if thumbs else None
                if not title:
                    continue
                pl_id = f"ext_yt_pl_{b_id}"
                cov_id = f"ext_cov_yt_pl_{b_id}"
                pl_meta = {
                    "id": pl_id,
                    "name": title,
                    "comment": subtitle,
                    "owner": "YouTube Music",
                    "public": True,
                    "songCount": 25,
                    "duration": 5400,
                    "created": now_iso,
                    "changed": now_iso,
                    "coverArt": cov_id,
                    "coverUrl": thumb,
                    "source": "youtube_playlist",
                }
                metadata.playlists[pl_id] = pl_meta
                if thumb:
                    metadata.cover_url_map[cov_id] = thumb
                    metadata.cover_url_map[pl_id] = thumb
                playlists.append(pl_meta)
                if len(playlists) >= 20:
                    break
            if len(playlists) >= 20:
                break

        if playlists:
            self._playlists_cache = (now + 1800.0, playlists)
            metadata.dirty = True
        return playlists

    async def browse_ytmusic_album(
        self,
        browse_id: str,
        album_id: str,
        metadata: MetadataStore,
    ) -> list[dict[str, Any]]:
        data = await self._post_json(
            "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false",
            {"context": {"client": _YTM_CLIENT}, "browseId": browse_id},
            timeout=4.5,
        )
        tc = data.get("contents", {}).get("twoColumnBrowseResultsRenderer", {})
        sec_list = tc.get("secondaryContents", {}).get("sectionListRenderer", {}).get("contents", [])
        raw_tracks = (sec_list[0].get("musicShelfRenderer", {}).get("contents", []) if sec_list else [])
        album_meta = metadata.albums.get(album_id) or {}
        now_year = datetime.now(timezone.utc).year
        songs: list[dict[str, Any]] = []

        for idx, it in enumerate(raw_tracks):
            mr = it.get("musicResponsiveListItemRenderer")
            if not mr:
                continue
            cols = mr.get("flexColumns") or []
            r0 = (cols[0].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []) if cols else []
            r1 = (cols[1].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []) if len(cols) > 1 else []
            vid = (mr.get("playlistItemData") or {}).get("videoId") or (
                r0[0].get("navigationEndpoint", {}).get("watchEndpoint", {}).get("videoId") if r0 else None
            )
            if not vid:
                continue
            title = r0[0].get("text", "Track") if r0 else "Track"
            artist = r1[0].get("text") if r1 else album_meta.get("artist", "YouTube Music")
            fixed = mr.get("fixedColumns") or []
            dur_str = ((fixed[0].get("musicResponsiveListItemFixedColumnRenderer", {}).get("text", {}).get("runs") or [{}])[0].get("text")) if fixed else None
            dur_sec = parse_duration_to_seconds(dur_str) or 210
            thumbs = mr.get("thumbnail", {}).get("musicThumbnailRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
            thumb = (thumbs[-1].get("url") if thumbs else None) or album_meta.get("coverUrl")

            songs.append(
                register_virtual_track(
                    metadata,
                    {
                        "id": f"ext_ytv_{vid}",
                        "parent": album_id,
                        "isDir": False,
                        "title": title,
                        "album": album_meta.get("name") or "YouTube Album",
                        "albumId": album_id,
                        "artist": artist,
                        "artistId": "ext_yt_ar_hub",
                        "track": idx + 1,
                        "discNumber": 1,
                        "year": album_meta.get("year") or now_year,
                        "genre": resolve_genre_name(album_meta.get("genre"), "Music"),
                        "coverArt": f"ext_cov_ytv_{vid}",
                        "coverUrl": thumb,
                        "size": round(dur_sec * 16000),
                        "contentType": "audio/mp4",
                        "suffix": "m4a",
                        "duration": dur_sec,
                        "bitRate": 160,
                        "type": "music",
                        "videoId": vid,
                        "source": "youtube_video",
                    },
                )
            )
        return songs

    async def browse_ytmusic_playlist(
        self,
        browse_id: str,
        playlist_id: str,
        metadata: MetadataStore,
    ) -> tuple[str, str, list[dict[str, Any]]]:
        pl_meta = metadata.playlists.get(playlist_id) or {}
        data = await self._post_json(
            "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false",
            {"context": {"client": _YTM_CLIENT}, "browseId": browse_id},
            timeout=4.5,
        )
        tc = data.get("contents", {}).get("twoColumnBrowseResultsRenderer", {})
        tab_secs = (tc.get("tabs") or [{}])[0].get("tabRenderer", {}).get("content", {}).get("sectionListRenderer", {}).get("contents", [])
        header = (tab_secs[0].get("musicResponsiveHeaderRenderer") if tab_secs else {}) or {}
        pl_title = "".join(r.get("text", "") for r in (header.get("title") or {}).get("runs") or []) or pl_meta.get("name", "YouTube Music Mix")
        pl_sub = "".join(r.get("text", "") for r in (header.get("subtitle") or {}).get("runs") or []) or pl_meta.get("comment", "Curated Mix")

        sec_list = tc.get("secondaryContents", {}).get("sectionListRenderer", {}).get("contents", [])
        raw_tracks = (sec_list[0].get("musicPlaylistShelfRenderer", {}).get("contents", []) if sec_list else [])
        now_year = datetime.now(timezone.utc).year
        songs: list[dict[str, Any]] = []

        for idx, it in enumerate(raw_tracks):
            mr = it.get("musicResponsiveListItemRenderer")
            if not mr:
                continue
            cols = mr.get("flexColumns") or []
            r0 = (cols[0].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []) if cols else []
            r1 = (cols[1].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []) if len(cols) > 1 else []
            vid = (mr.get("playlistItemData") or {}).get("videoId") or (
                r0[0].get("navigationEndpoint", {}).get("watchEndpoint", {}).get("videoId") if r0 else None
            )
            if not vid:
                continue
            title = r0[0].get("text", "Track") if r0 else "Track"
            artist = r1[0].get("text") if r1 else "YouTube Music"
            fixed = mr.get("fixedColumns") or []
            dur_str = ((fixed[0].get("musicResponsiveListItemFixedColumnRenderer", {}).get("text", {}).get("runs") or [{}])[0].get("text")) if fixed else None
            dur_sec = parse_duration_to_seconds(dur_str) or 210
            thumbs = mr.get("thumbnail", {}).get("musicThumbnailRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
            thumb = thumbs[-1].get("url") if thumbs else None

            songs.append(
                register_virtual_track(
                    metadata,
                    {
                        "id": f"ext_ytv_{vid}",
                        "parent": playlist_id,
                        "isDir": False,
                        "title": title,
                        "album": pl_title,
                        "albumId": playlist_id,
                        "artist": artist,
                        "artistId": "ext_yt_ar_hub",
                        "track": idx + 1,
                        "discNumber": 1,
                        "year": now_year,
                        "genre": "Playlist",
                        "coverArt": f"ext_cov_ytv_{vid}",
                        "coverUrl": thumb,
                        "size": round(dur_sec * 16000),
                        "contentType": "audio/mp4",
                        "suffix": "m4a",
                        "duration": dur_sec,
                        "bitRate": 160,
                        "type": "music",
                        "videoId": vid,
                        "source": "youtube_video",
                    },
                )
            )
        return pl_title, pl_sub, songs

    async def get_ytmusic_automix(
        self,
        video_id: str,
        count: int,
        metadata: MetadataStore,
    ) -> list[dict[str, Any]]:
        data = await self._post_json(
            "https://music.youtube.com/youtubei/v1/next?prettyPrint=false",
            {"context": {"client": _YTM_CLIENT}, "playlistId": f"RDAMVM{video_id}", "videoId": video_id},
            timeout=3.5,
        )
        raw_items = (
            data.get("contents", {})
            .get("singleColumnMusicWatchNextResultsRenderer", {})
            .get("tabbedRenderer", {})
            .get("watchNextTabbedResultsRenderer", {})
            .get("tabs", [{}])[0]
            .get("tabRenderer", {})
            .get("content", {})
            .get("musicQueueRenderer", {})
            .get("content", {})
            .get("playlistPanelRenderer", {})
            .get("contents", [])
        )
        now_year = datetime.now(timezone.utc).year
        songs: list[dict[str, Any]] = []
        for idx, it in enumerate(raw_items[:count]):
            r = it.get("playlistPanelVideoRenderer")
            if not r or not r.get("videoId"):
                continue
            vid = r["videoId"]
            title = ((r.get("title") or {}).get("runs") or [{}])[0].get("text", "Track")
            artist = ((r.get("longBylineText") or {}).get("runs") or [{}])[0].get("text", "YouTube Music")
            dur_str = ((r.get("lengthText") or {}).get("runs") or [{}])[0].get("text")
            dur_sec = parse_duration_to_seconds(dur_str) or 210
            thumbs = (r.get("thumbnail") or {}).get("thumbnails") or []
            thumb = thumbs[-1].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

            songs.append(
                register_virtual_track(
                    metadata,
                    {
                        "id": f"ext_ytv_{vid}",
                        "parent": "ext_yt_al_hub",
                        "isDir": False,
                        "title": title,
                        "album": "YouTube Radio",
                        "albumId": "ext_yt_al_hub",
                        "artist": artist,
                        "artistId": "ext_yt_ar_hub",
                        "track": idx + 1,
                        "discNumber": 1,
                        "year": now_year,
                        "genre": "Automix",
                        "coverArt": f"ext_cov_ytv_{vid}",
                        "coverUrl": thumb,
                        "size": round(dur_sec * 16000),
                        "contentType": "audio/mp4",
                        "suffix": "m4a",
                        "duration": dur_sec,
                        "bitRate": 160,
                        "type": "music",
                        "videoId": vid,
                        "source": "youtube_video",
                    },
                )
            )
        return songs


def _date_sort_int(release_date: str | None) -> int:
    if not release_date:
        return 0
    digits = "".join(ch for ch in str(release_date) if ch.isdigit())
    return int(digits[:8].ljust(8, "0")) if digits else 0
