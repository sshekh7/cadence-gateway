"""Apple Music's public catalog (the iTunes Search API): songs, full albums, artists and artwork.

Apple allows roughly 20 requests a minute from one address, and answers "too many" for about a minute after that.
So every answer is cached (on disk too), identical lookups that arrive together share one request, and the strip
paces itself under Apple's limit: a request that doesn't fit waits a moment, or is skipped as a quiet miss.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import httpx

from cadence_strip.cache import TtlCache

logger = logging.getLogger(__name__)

SEARCH_URL = "https://itunes.apple.com/search"
LOOKUP_URL = "https://itunes.apple.com/lookup"
ARTIST_PAGE_URL = "https://music.apple.com/{country}/artist/{artist_id}"

TRACK = "gw_ext_it_"
ALBUM = "gw_ext_it_al_"
ARTIST = "gw_ext_it_ar_"

_DAY = 24 * 3600.0
_SEARCH_TTL = 6 * 3600.0
_COOLDOWN = 60.0
_PER_MINUTE = 18  # Under Apple's limit, so Apple never shuts us out.
_MAX_WAIT = 2.5  # How long a request may wait for its turn before it is skipped.
_OG_IMAGE = re.compile(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"|<meta[^>]+content="([^"]+)"[^>]+property="og:image"')
_KIND_SUFFIX = re.compile(r"\s+-\s+(Single|EP)$")


class AppleBusy(Exception):
    """Apple asked us to slow down."""


def kind_of(item_id: str) -> str:
    if item_id.startswith(ALBUM):
        return "album"
    if item_id.startswith(ARTIST):
        return "artist"
    if item_id.startswith(TRACK) and item_id[len(TRACK):].isdigit():
        return "track"
    return ""


def raw_id(item_id: str) -> str:
    for prefix in (ALBUM, ARTIST, TRACK):
        if item_id.startswith(prefix):
            return item_id[len(prefix):]
    return ""


def sized_artwork(url: str, size: int, *, square_crop: bool = False) -> str:
    """Apple artwork URLs end in "100x100bb.jpg"; asking for another size there gets that size.

    "bb" fits the picture inside the square, which is right for covers. Artist photos are often wide, so they use
    "cc", which crops the middle to a square.
    """
    size = max(60, min(3000, int(size or 600)))
    mode = "cc" if square_crop else "bb"
    return re.sub(r"/[^/]+\.(jpg|png|webp)$", f"/{size}x{size}{mode}.jpg", url) if url else url


def _year(value: Any) -> int | None:
    text = str(value or "")
    return int(text[:4]) if text[:4].isdigit() else None


def _album_name(raw: str) -> tuple[str, list[str]]:
    """Apple names singles "Song - Single" and EPs "Name - EP". Cadence shows the kind on its own."""
    match = _KIND_SUFFIX.search(raw or "")
    if match:
        return raw[: match.start()], [match.group(1)]
    return raw or "", ["Album"]


def track_from(raw: dict[str, Any]) -> dict[str, Any] | None:
    if raw.get("wrapperType") != "track" or raw.get("kind") not in (None, "song") or not raw.get("trackId"):
        return None
    album, _ = _album_name(str(raw.get("collectionName") or ""))
    out: dict[str, Any] = {
        "id": f"{TRACK}{raw['trackId']}",
        "title": str(raw.get("trackName") or ""),
        "artist": str(raw.get("artistName") or ""),
        "album": album,
        "duration": int(round((raw.get("trackTimeMillis") or 0) / 1000)),
        "suffix": "m4a",
        "contentType": "audio/mp4",
    }
    if raw.get("artistId"):
        out["artistId"] = f"{ARTIST}{raw['artistId']}"
    if raw.get("collectionId"):
        out["albumId"] = f"{ALBUM}{raw['collectionId']}"
        out["coverArt"] = out["albumId"]
    for src, dst in (("trackNumber", "track"), ("discNumber", "discNumber")):
        if raw.get(src):
            out[dst] = int(raw[src])
    if (year := _year(raw.get("releaseDate"))) is not None:
        out["year"] = year
    if raw.get("primaryGenreName"):
        out["genre"] = str(raw["primaryGenreName"])
    if raw.get("trackExplicitness") == "cleaned":
        out["_clean"] = True
    return out


def album_from(raw: dict[str, Any]) -> dict[str, Any] | None:
    if raw.get("wrapperType") != "collection" or not raw.get("collectionId"):
        return None
    name, kinds = _album_name(str(raw.get("collectionName") or ""))
    out: dict[str, Any] = {
        "id": f"{ALBUM}{raw['collectionId']}",
        "title": name,
        "name": name,
        "artist": str(raw.get("artistName") or ""),
        "songCount": int(raw.get("trackCount") or 0),
        "coverArt": f"{ALBUM}{raw['collectionId']}",
        "releaseTypes": kinds,
    }
    if raw.get("artistId"):
        out["artistId"] = f"{ARTIST}{raw['artistId']}"
    if (year := _year(raw.get("releaseDate"))) is not None:
        out["year"] = year
    if raw.get("primaryGenreName"):
        out["genre"] = str(raw["primaryGenreName"])
    if raw.get("collectionExplicitness") == "cleaned":
        out["_clean"] = True
    out["_released"] = str(raw.get("releaseDate") or "")
    return out


def artist_from(raw: dict[str, Any]) -> dict[str, Any] | None:
    if raw.get("wrapperType") != "artist" or not raw.get("artistId"):
        return None
    aid = f"{ARTIST}{raw['artistId']}"
    return {"id": aid, "name": str(raw.get("artistName") or ""), "coverArt": aid}


class Pacer:
    """At most `per_minute` requests in any 60 seconds."""

    def __init__(self, per_minute: int = _PER_MINUTE, clock=time.monotonic) -> None:
        self._per_minute = per_minute
        self._sent: list[float] = []
        self._clock = clock
        self._lock = asyncio.Lock()

    async def turn(self, max_wait: float = _MAX_WAIT) -> bool:
        async with self._lock:
            now = self._clock()
            self._sent = [t for t in self._sent if now - t < 60.0]
            if len(self._sent) >= self._per_minute:
                wait = 60.0 - (now - self._sent[0])
                if wait > max_wait:
                    return False
                await asyncio.sleep(wait)
                now = self._clock()
                self._sent = [t for t in self._sent if now - t < 60.0]
            self._sent.append(now)
            return True


class AppleMusic:
    def __init__(self, client: httpx.AsyncClient, cache: TtlCache | None = None, pacer: Pacer | None = None) -> None:
        self._client = client
        self._cache = cache or TtlCache()
        self._pacer = pacer or Pacer()
        self._busy_until = 0.0
        self._artwork: dict[str, str] = {}  # Our ID -> Apple artwork URL, learned from every answer.

    # -- status -------------------------------------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return time.monotonic() < self._busy_until

    # -- raw requests -------------------------------------------------------------------------------------------

    async def _get(self, url: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if self.busy or not await self._pacer.turn():
            raise AppleBusy()
        try:
            res = await self._client.get(url, params=params)
        except httpx.HTTPError as exc:
            logger.info("[apple] request failed: %s", exc)
            raise
        if res.status_code in (403, 429) or res.status_code >= 500:
            if res.status_code in (403, 429):
                self._busy_until = time.monotonic() + _COOLDOWN
                logger.warning("[apple] asked to slow down; waiting %.0fs", _COOLDOWN)
                raise AppleBusy()
            res.raise_for_status()
        if res.status_code == 404:
            return []
        res.raise_for_status()
        try:
            body = res.json()
        except ValueError:
            return []
        results = body.get("results") if isinstance(body, dict) else None
        rows = [r for r in results if isinstance(r, dict)] if isinstance(results, list) else []
        self._learn_artwork(rows)
        return rows

    def _learn_artwork(self, rows: list[dict[str, Any]]) -> None:
        for r in rows:
            art = r.get("artworkUrl100") or r.get("artworkUrl60")
            if art and r.get("collectionId"):
                self._artwork.setdefault(f"{ALBUM}{r['collectionId']}", art)

    async def _cached(self, key: str, url: str, params: dict[str, Any], ttl: float) -> list[dict[str, Any]]:
        return await self._cache.get_or_fetch(key, lambda: self._get(url, params), ttl, empty_ttl=300.0)

    # -- search -------------------------------------------------------------------------------------------------

    async def search(
        self, query: str, *, country: str, limit: int, offset: int = 0, typed_artist: Any = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Songs and albums in one request. Artists need a second request, which is skipped when `typed_artist`
        says the songs and albums already name an artist that was typed (each request counts against Apple's limit)."""
        term = " ".join(query.split())
        fetch = 25 if limit + offset <= 15 else max(10, min(200, limit + offset + 10))  # Extra, as copies are dropped.
        base = {"term": term, "media": "music", "country": country, "limit": fetch}
        rows = await self._cached(
            f"s:{country}:{fetch}:{term.lower()}", SEARCH_URL, {**base, "entity": "song,album"}, _SEARCH_TTL
        )
        tracks = [t for r in rows if (t := track_from(r))]
        albums = [a for r in rows if (a := album_from(r))]
        artists: list[dict[str, Any]] = []
        if typed_artist is None or not typed_artist(tracks, albums):
            try:
                artist_rows = await self._cached(
                    f"a:{country}:{term.lower()}", SEARCH_URL, {**base, "entity": "musicArtist", "limit": 10}, _SEARCH_TTL
                )
                artists = [a for r in artist_rows if (a := artist_from(r))]
            except (AppleBusy, httpx.HTTPError):
                pass  # Songs and albums are still worth showing.
        return {"tracks": tracks, "albums": albums, "artists": artists}

    # -- items --------------------------------------------------------------------------------------------------

    async def album(self, item_id: str, *, country: str) -> dict[str, Any] | None:
        rid = raw_id(item_id)
        if not rid.isdigit():
            return None
        rows = await self._cached(
            f"al:{country}:{rid}", LOOKUP_URL, {"id": rid, "entity": "song", "limit": 200, "country": country}, _DAY
        )
        info = next((a for r in rows if (a := album_from(r))), None)
        if info is None:
            return None
        tracks = [t for r in rows if (t := track_from(r)) and t.get("albumId") == info["id"]]
        tracks.sort(key=lambda t: (t.get("discNumber") or 1, t.get("track") or 0))
        info["tracks"] = tracks
        info["songCount"] = len(tracks) or info.get("songCount") or 0
        info["duration"] = sum(t["duration"] for t in tracks)
        return info

    async def track(self, item_id: str, *, country: str) -> dict[str, Any] | None:
        rid = raw_id(item_id)
        if not rid.isdigit():
            return None
        rows = await self._cached(f"tr:{country}:{rid}", LOOKUP_URL, {"id": rid, "country": country}, _DAY)
        return next((t for r in rows if (t := track_from(r))), None)

    async def artist(self, item_id: str, *, country: str) -> dict[str, Any] | None:
        rid = raw_id(item_id)
        if not rid.isdigit():
            return None
        rows = await self._cached(
            f"ar:{country}:{rid}", LOOKUP_URL, {"id": rid, "entity": "album", "limit": 200, "country": country}, _DAY
        )
        info = next((a for r in rows if (a := artist_from(r))), None)
        if info is None:
            return None
        albums = [a for r in rows if (a := album_from(r)) and a.get("artistId") == info["id"]]
        albums.sort(key=lambda a: a.get("_released") or "", reverse=True)  # Newest first.
        info["albums"] = albums
        info["albumCount"] = len(albums)
        return info

    async def artist_named(self, name: str, *, country: str) -> dict[str, Any] | None:
        """The Apple artist with exactly this name, with albums, or None."""
        from cadence_strip.ranking import words  # Here to keep the sources free of ranking at import time.

        want = " ".join(words(name))
        if not want:
            return None
        rows = await self._cached(
            f"an:{country}:{want}",
            SEARCH_URL,
            {"term": name, "media": "music", "entity": "musicArtist", "attribute": "artistTerm", "limit": 5, "country": country},
            _DAY,
        )
        match = next((a for r in rows if (a := artist_from(r)) and " ".join(words(a["name"])) == want), None)
        return await self.artist(match["id"], country=country) if match else None

    # -- artwork ------------------------------------------------------------------------------------------------

    async def artwork_url(self, item_id: str, *, country: str) -> str | None:
        kind = kind_of(item_id)
        if kind == "artist":
            return await self._artist_photo(item_id, country=country)
        album_id = item_id
        if kind == "track":
            found = await self.track(item_id, country=country)
            album_id = (found or {}).get("albumId") or ""
        if not album_id:
            return None
        if album_id not in self._artwork:
            rid = raw_id(album_id)
            if rid.isdigit():
                await self._cached(f"art:{country}:{rid}", LOOKUP_URL, {"id": rid, "country": country}, _DAY)
        return self._artwork.get(album_id)

    async def _artist_photo(self, item_id: str, *, country: str) -> str | None:
        """Apple's catalog API has no artist photos; the artist's public page names one. The newest cover stands in."""

        async def fetch() -> str:
            rid = raw_id(item_id)
            try:
                res = await self._client.get(
                    ARTIST_PAGE_URL.format(country=country.lower(), artist_id=rid),
                    headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)", "Accept": "text/html"},
                    follow_redirects=True,
                )
                if res.status_code == 200:
                    match = _OG_IMAGE.search(res.text[:400_000])
                    if match:
                        url = match.group(1) or match.group(2)
                        return re.sub(r"/[^/]+\.(jpg|png|webp)$", "/600x600cc.jpg", url)
            except httpx.HTTPError as exc:
                logger.info("[apple] artist page failed: %s", exc)
            return ""

        photo = await self._cache.get_or_fetch(f"photo:{country}:{item_id}", fetch, 7 * _DAY, empty_ttl=3600.0)
        if photo:
            return photo
        info = await self.artist(item_id, country=country)
        newest = next(iter((info or {}).get("albums") or []), None)
        return self._artwork.get(newest["id"]) if newest else None
