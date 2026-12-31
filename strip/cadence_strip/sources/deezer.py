"""Deezer's public API: songs with popularity, full albums, discographies and artist photos.

Deezer allows about 50 requests every 5 seconds from one address, far more than Apple, and answers "Quota limit
exceeded" (error code 4) past that. Answers are cached like Apple's, and the strip paces itself under the limit.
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

API = "https://api.deezer.com"
IMAGE = "https://cdn-images.dzcdn.net/images/{kind}/{md5}/{size}x{size}-000000-80-0-0.jpg"

# The same IDs the old power strip used, so favorites and playlists made with it keep working.
TRACK = "gw_ext_dz_"
ALBUM = "gw_ext_al_"
ARTIST = "gw_ext_ar_"

_DAY = 24 * 3600.0
_SEARCH_TTL = 6 * 3600.0
_COOLDOWN = 10.0
_PICTURE_MD5 = re.compile(r"/images/artist/([0-9a-f]{32})/")
# Titles of label mixes and playlists-as-albums, which don't get the new-release pass.
_MIX_WORDS = ("mashup", "non-stop", "non stop", "nonstop", "party", "mix", "best of", "hits", "collection", "special",
              "anthems", "playlist", "jukebox", "vol.", "chillout", "lofi", "lo-fi")
_BRACKETS = re.compile(r"\s*[(\[][^)\]]*[)\]]")
_FEAT = re.compile(r"\s+(?:ft\.?|feat\.?|featuring)\s+", re.I)
_RELEASE_TYPES = {"album": "Album", "single": "Single", "ep": "EP", "compile": "Compilation"}


class DeezerBusy(Exception):
    """Deezer asked us to slow down."""


def kind_of(item_id: str) -> str:
    for prefix, kind in ((TRACK, "track"), (ALBUM, "album"), (ARTIST, "artist")):
        if item_id.startswith(prefix) and item_id[len(prefix):].isdigit():
            return kind
    return ""


def raw_id(item_id: str) -> str:
    for prefix in (TRACK, ALBUM, ARTIST):
        if item_id.startswith(prefix):
            return item_id[len(prefix):]
    return ""


def image_url(kind: str, md5: str, size: int) -> str:
    size = max(56, min(1900, int(size or 600)))
    return IMAGE.format(kind=kind, md5=md5, size=size)


def _year(value: Any) -> int | None:
    text = str(value or "")
    return int(text[:4]) if text[:4].isdigit() and text[:4] != "0000" else None


def _artist_md5(raw: dict[str, Any]) -> str:
    if raw.get("md5_image"):
        return str(raw["md5_image"])
    match = _PICTURE_MD5.search(str(raw.get("picture_xl") or raw.get("picture_big") or raw.get("picture_medium") or ""))
    return match.group(1) if match else ""


def track_from(raw: dict[str, Any], album: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if raw.get("type") not in (None, "track") or not raw.get("id") or raw.get("readable") is False:
        return None
    al = album or raw.get("album") or {}
    ar = raw.get("artist") or {}
    out: dict[str, Any] = {
        "id": f"{TRACK}{raw['id']}",
        "title": str(raw.get("title") or ""),
        "artist": str(ar.get("name") or ""),
        "album": str(al.get("title") or ""),
        "duration": int(raw.get("duration") or 0),
        "suffix": "m4a",
        "contentType": "audio/mp4",
    }
    if ar.get("id"):
        out["artistId"] = f"{ARTIST}{ar['id']}"
    if al.get("id"):
        out["albumId"] = f"{ALBUM}{al['id']}"
        out["coverArt"] = out["albumId"]
    if raw.get("track_position"):
        out["track"] = int(raw["track_position"])
    if raw.get("disk_number"):
        out["discNumber"] = int(raw["disk_number"])
    if (year := _year(al.get("release_date") or raw.get("release_date"))) is not None:
        out["year"] = year
    out["_rank"] = int(raw.get("rank") or 0)
    if credits := [str(c.get("name")) for c in raw.get("contributors") or [] if isinstance(c, dict) and c.get("name")]:
        out["_credits"] = ", ".join(credits)  # Everyone on the song (a track lookup has them), for finding copies.
    if raw.get("explicit_lyrics") is False and raw.get("explicit_content_lyrics") == 3:
        out["_clean"] = True  # Deezer's "edited" copy.
    return out


def album_from(raw: dict[str, Any]) -> dict[str, Any] | None:
    if raw.get("type") not in (None, "album") or not raw.get("id"):
        return None
    ar = raw.get("artist") or {}
    aid = f"{ALBUM}{raw['id']}"
    name = str(raw.get("title") or "")
    out: dict[str, Any] = {
        "id": aid,
        "title": name,
        "name": name,
        "artist": str(ar.get("name") or ""),
        "songCount": int(raw.get("nb_tracks") or 0),
        "coverArt": aid,
        "releaseTypes": [_RELEASE_TYPES.get(str(raw.get("record_type") or "album"), "Album")],
    }
    if ar.get("id"):
        out["artistId"] = f"{ARTIST}{ar['id']}"
    if (year := _year(raw.get("release_date"))) is not None:
        out["year"] = year
    genres = (raw.get("genres") or {}).get("data") or []
    if genres and genres[0].get("name"):
        out["genre"] = str(genres[0]["name"])
    if raw.get("explicit_lyrics") is False and raw.get("explicit_content_lyrics") == 3:
        out["_clean"] = True
    out["_released"] = str(raw.get("release_date") or "")
    out["_fans"] = int(raw.get("fans") or 0)
    return out


def artist_from(raw: dict[str, Any]) -> dict[str, Any] | None:
    if raw.get("type") not in (None, "artist") or not raw.get("id"):
        return None
    aid = f"{ARTIST}{raw['id']}"
    out: dict[str, Any] = {"id": aid, "name": str(raw.get("name") or ""), "coverArt": aid}
    if raw.get("nb_album"):
        out["albumCount"] = int(raw["nb_album"])
    out["_fans"] = int(raw.get("nb_fan") or 0)
    return out


def trim_discography(albums: list[dict[str, Any]], *, today: str | None = None) -> list[dict[str, Any]]:
    """Some artists have hundreds of releases on Deezer, most of them label mashups and "Best of" uploads nobody
    follows. For a long list, keep releases with at least 1% of the fans of the artist's best-loved one, and
    anything from the last 30 days (new releases haven't gathered fans yet)."""
    if len(albums) <= 40:
        return albums
    top = max((a.get("_fans") or 0) for a in albums)
    if top <= 0:
        return albums
    floor = top * 0.01
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 30 * 86400)) if today is None else today

    def new_release(a: dict[str, Any]) -> bool:
        title = str(a.get("title") or a.get("name") or "").lower()
        return (a.get("_released") or "") >= cutoff and not any(w in title for w in _MIX_WORDS)

    return [a for a in albums if (a.get("_fans") or 0) >= floor or new_release(a)]


class Pacer:
    """At most `limit` requests in any `window` seconds."""

    def __init__(self, limit: int = 40, window: float = 5.0, clock=time.monotonic) -> None:
        self._limit, self._window, self._clock = limit, window, clock
        self._sent: list[float] = []
        self._lock = asyncio.Lock()

    async def turn(self, max_wait: float = 2.0, *, spare: int = 0) -> bool:
        """Wait for a slot, up to `max_wait` seconds. `spare` keeps that many slots free for others: background
        work passes it so it never takes the requests someone searching needs."""
        cap = max(1, self._limit - spare)
        waited = 0.0
        while True:
            async with self._lock:  # Held only to look and take a slot, never while sleeping.
                now = self._clock()
                self._sent = [t for t in self._sent if now - t < self._window]
                if len(self._sent) < cap:
                    self._sent.append(now)
                    return True
                wait = max(0.01, self._window - (now - self._sent[len(self._sent) - cap]))
            if waited + wait > max_wait:
                return False
            await asyncio.sleep(wait)
            waited += wait


class Deezer:
    def __init__(self, client: httpx.AsyncClient, cache: TtlCache | None = None, pacer: Pacer | None = None) -> None:
        self._client = client
        self._cache = cache or TtlCache()
        self._pacer = pacer or Pacer()
        self._busy_until = 0.0
        self._art: dict[str, tuple[str, str]] = {}  # Our ID -> ("cover" or "artist", md5), learned from answers.

    @property
    def busy(self) -> bool:
        return time.monotonic() < self._busy_until

    async def _get(
        self, path: str, params: dict[str, Any] | None = None, *, spare: int = 0, max_wait: float = 2.0
    ) -> dict[str, Any]:
        if self.busy or not await self._pacer.turn(max_wait, spare=spare):
            raise DeezerBusy()
        res = await self._client.get(f"{API}{path}", params=params)
        if res.status_code == 429:
            self._busy_until = time.monotonic() + _COOLDOWN
            raise DeezerBusy()
        if res.status_code == 404:
            return {}
        res.raise_for_status()
        try:
            body = res.json()
        except ValueError:
            return {}
        if not isinstance(body, dict):
            return {}
        error = body.get("error")
        if isinstance(error, dict):
            if error.get("code") == 4:  # Quota limit exceeded.
                self._busy_until = time.monotonic() + _COOLDOWN
                logger.warning("[deezer] asked to slow down; waiting %.0fs", _COOLDOWN)
                raise DeezerBusy()
            return {}  # "No data" and the like: a normal miss.
        self._learn_art(body)
        return body

    def _learn_art(self, body: dict[str, Any]) -> None:
        rows = body.get("data") if isinstance(body.get("data"), list) else [body]
        for r in rows:
            if not isinstance(r, dict):
                continue
            al = r if r.get("type") == "album" else r.get("album") or {}
            if al.get("id") and al.get("md5_image"):
                self._art.setdefault(f"{ALBUM}{al['id']}", ("cover", str(al["md5_image"])))
            ar = r if r.get("type") == "artist" else r.get("artist") or {}
            if ar.get("id") and (md5 := _artist_md5(ar)):
                self._art.setdefault(f"{ARTIST}{ar['id']}", ("artist", md5))

    async def _cached(
        self, key: str, path: str, params: dict[str, Any] | None, ttl: float, *, spare: int = 0, max_wait: float = 2.0
    ) -> dict[str, Any]:
        return await self._cache.get_or_fetch(
            key, lambda: self._get(path, params, spare=spare, max_wait=max_wait), ttl, empty_ttl=300.0
        )

    async def _all_pages(self, key: str, path: str, ttl: float, *, most: int = 300) -> list[dict[str, Any]]:
        """Deezer lists come in pages of up to 100."""

        async def fetch() -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            index = 0
            while index < most:
                page = await self._get(path, {"limit": 100, "index": index})
                data = [r for r in page.get("data") or [] if isinstance(r, dict)]
                rows.extend(data)
                if len(data) < 100 or not page.get("next"):
                    break
                index += 100
            return rows

        return await self._cache.get_or_fetch(key, fetch, ttl, empty_ttl=300.0)

    # -- search -------------------------------------------------------------------------------------------------

    async def search(self, query: str, *, limit: int, offset: int = 0) -> dict[str, list[dict[str, Any]]]:
        term = " ".join(query.split())
        fetch = max(15, min(100, limit + offset + 10))
        key = term.lower()
        tracks, albums, artists = await asyncio.gather(
            self._cached(f"dz:s:{fetch}:{key}", "/search", {"q": term, "limit": fetch}, _SEARCH_TTL),
            self._cached(f"dz:sal:{key}", "/search/album", {"q": term, "limit": 25}, _SEARCH_TTL),
            self._cached(f"dz:sar:{key}", "/search/artist", {"q": term, "limit": 10}, _SEARCH_TTL),
            return_exceptions=True,
        )
        parts = [tracks, albums, artists]
        if all(isinstance(p, BaseException) for p in parts):
            raise parts[0]  # type: ignore[misc]

        def rows(part: Any) -> list[dict[str, Any]]:
            if isinstance(part, dict):
                data = part.get("data")
                if isinstance(data, list):
                    self._learn_art(part)  # Answers from the disk cache teach artwork too.
                    return [r for r in data if isinstance(r, dict)]
            return []

        return {
            "tracks": [t for r in rows(tracks) if (t := track_from(r))],
            "albums": [a for r in rows(albums) if (a := album_from(r))],
            "artists": [a for r in rows(artists) if (a := artist_from(r))],
        }

    async def find_track(self, artist: str, title: str, *, spare: int = 15) -> dict[str, Any] | None:
        """The Deezer copy of one song known by name, or None. Used to give songs from YouTube playlists their album,
        artist page and artwork."""
        from cadence_strip.ranking import base_title, words

        credited = [" ".join(words(a)) for a in re.split(r",|&| and | x ", artist) if words(a)]
        lead = artist.split(",")[0].strip()
        plain = _FEAT.split(_BRACKETS.sub("", title))[0].strip() or title  # "Song (as featured in X) ft. Y" -> "Song"
        want = base_title(plain)
        if not want or not credited:
            return None

        def name_of(t: dict[str, Any]) -> str:
            return base_title(str(t["title"]).split(" | ")[0])  # "Arz Kiya Hai | Coke Studio Bharat"

        def by_credited(t: dict[str, Any]) -> bool:
            first = re.split(r",|&| and | feat\.? | ft\.? | x ", t.get("artist") or "")[0]
            return " ".join(words(first)) in credited

        def plain_copy(t: dict[str, Any]) -> tuple[bool, bool, int]:
            # The plain song over its "Vocals Only" or "Sped Up" copies, then the explicit copy, then the most played.
            return (set(words(t["title"].split(" | ")[0])) != set(words(plain)), bool(t.get("_clean")), -int(t.get("_rank") or 0))

        for n, term in enumerate((f'artist:"{lead}" track:"{plain}"', f"{lead} {plain}")):
            body = await self._cached(
                f"dz:ft:{term.lower()}", "/search", {"q": term, "limit": 10}, _DAY, spare=spare, max_wait=10.0
            )
            found = [t for r in body.get("data") or [] if isinstance(r, dict) and (t := track_from(r))]
            exact = [t for t in found if name_of(t) == want and by_credited(t)]
            close = [
                t for t in found
                if by_credited(t)
                and (name_of(t).startswith(want) or want.startswith(name_of(t)))
                and set(words(name_of(t))) - set(words(plain)) <= {"remastered", "remaster", "version", "edit", "radio"}
            ]
            if exact or close:
                return min(exact or close, key=plain_copy)
            # Indian film songs are often filed under the composer, not the singer YouTube names. Then the song's
            # full credits must name one of YouTube's artists.
            if n == 1 and found and name_of(found[0]) == want:
                detail = await self._cached(
                    f"dz:tr:{raw_id(found[0]['id'])}", f"/track/{raw_id(found[0]['id'])}", None, _DAY, spare=spare, max_wait=10.0
                )
                names = {" ".join(words(c.get("name"))) for c in detail.get("contributors") or [] if isinstance(c, dict)}
                if names & set(credited):
                    return found[0]
        return None

    async def artist_named(self, name: str) -> dict[str, Any] | None:
        """The Deezer artist with exactly this name (the one with the most fans), with their releases."""
        from cadence_strip.ranking import words

        want = " ".join(words(name))
        if not want:
            return None
        body = await self._cached(f"dz:an:{want}", "/search/artist", {"q": name, "limit": 10}, _DAY)
        found = [a for r in body.get("data") or [] if isinstance(r, dict) and (a := artist_from(r))]
        same = [a for a in found if " ".join(words(a["name"])) == want]
        if not same:
            return None
        best = max(same, key=lambda a: int(a.get("_fans") or 0))
        return await self.artist(best["id"])

    async def artist_id_named(self, name: str) -> str:
        """The ID of the Deezer artist with exactly this name (the one with the most fans), or ""."""
        from cadence_strip.ranking import words

        want = " ".join(words(name))
        if not want:
            return ""
        body = await self._cached(f"dz:an:{want}", "/search/artist", {"q": name, "limit": 10}, _DAY)
        same = [a for r in body.get("data") or [] if isinstance(r, dict) and (a := artist_from(r)) and " ".join(words(a["name"])) == want]
        return max(same, key=lambda a: int(a.get("_fans") or 0))["id"] if same else ""

    async def top_tracks(self, item_id: str, limit: int) -> list[dict[str, Any]]:
        """The artist's most played songs on Deezer, one version of each."""
        from cadence_strip.ranking import is_variant, song_key

        rid = raw_id(item_id)
        if not rid.isdigit():
            return []
        body = await self._cached(f"dz:top:{rid}", f"/artist/{rid}/top", {"limit": 50}, _DAY)
        self._learn_art(body)
        out: list[dict[str, Any]] = []
        place: dict[str, int] = {}
        for row in body.get("data") or []:
            track = track_from(row) if isinstance(row, dict) else None
            if not track:
                continue
            key = song_key(track)
            if key not in place:
                place[key] = len(out)
                out.append(track)
            elif is_variant(out[place[key]]) and not is_variant(track):
                out[place[key]] = track  # The original, where the remix was more played.
        return out[:limit]

    # -- items --------------------------------------------------------------------------------------------------

    async def album(self, item_id: str) -> dict[str, Any] | None:
        rid = raw_id(item_id)
        if not rid.isdigit():
            return None
        body, tracks = await asyncio.gather(
            self._cached(f"dz:al:{rid}", f"/album/{rid}", None, _DAY),
            self._all_pages(f"dz:alt:{rid}", f"/album/{rid}/tracks", _DAY),
        )
        self._learn_art(body)
        info = album_from(body) if body else None
        if info is None:
            return None
        listed = [t for r in tracks if (t := track_from(r, album=body))]
        listed.sort(key=lambda t: (t.get("discNumber") or 1, t.get("track") or 0))
        info["tracks"] = listed
        info["songCount"] = len(listed) or info.get("songCount") or 0
        info["duration"] = sum(t["duration"] for t in listed)
        return info

    async def track(self, item_id: str) -> dict[str, Any] | None:
        rid = raw_id(item_id)
        if not rid.isdigit():
            return None
        body = await self._cached(f"dz:tr:{rid}", f"/track/{rid}", None, _DAY)
        self._learn_art(body)
        return track_from(body) if body else None

    async def artist(self, item_id: str) -> dict[str, Any] | None:
        rid = raw_id(item_id)
        if not rid.isdigit():
            return None
        body, albums = await asyncio.gather(
            self._cached(f"dz:ar:{rid}", f"/artist/{rid}", None, _DAY),
            self._all_pages(f"dz:ara:{rid}", f"/artist/{rid}/albums", _DAY),
        )
        self._learn_art(body)
        info = artist_from(body) if body else None
        if info is None:
            return None
        artist_stub = {"id": body.get("id"), "name": body.get("name")}
        found = [a for r in albums if (a := album_from({**r, "artist": r.get("artist") or artist_stub}))]
        found.sort(key=lambda a: a.get("_released") or "", reverse=True)
        info["albums"] = trim_discography(found)
        info["albumCount"] = len(found)
        return info

    # -- artwork ------------------------------------------------------------------------------------------------

    async def artwork_url(self, item_id: str, size: int) -> str | None:
        kind = kind_of(item_id)
        if not kind:
            return None
        key = item_id
        if kind == "track":
            found = await self.track(item_id)
            key = (found or {}).get("albumId") or ""
        if key and key not in self._art:
            if kind_of(key) == "album":
                rid = raw_id(key)
                self._learn_art(await self._cached(f"dz:al:{rid}", f"/album/{rid}", None, _DAY))
            elif kind_of(key) == "artist":
                rid = raw_id(key)
                self._learn_art(await self._cached(f"dz:ar:{rid}", f"/artist/{rid}", None, _DAY))
        art = self._art.get(key)
        return image_url(art[0], art[1], size) if art else None
