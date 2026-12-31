"""YouTube Music: what people search for, as they type. No sign-in needed.

Ported from the gateway's get_ytmusic_suggestions: the same YouTube Music endpoint and client, the same 30-minute
memory of answers, and the same fallback to an earlier, shorter query's suggestions when YouTube returns nothing.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from cadence_strip.cache import TtlCache
from cadence_strip.ranking import fold, words

logger = logging.getLogger(__name__)

SUGGEST_URL = "https://music.youtube.com/youtubei/v1/music/get_search_suggestions?prettyPrint=false"
_CLIENT = {"clientName": "WEB_REMIX", "clientVersion": "1.20241211.01.00", "hl": "en", "gl": "US"}
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
    "Origin": "https://music.youtube.com",
    "Referer": "https://music.youtube.com/",
}
_TTL = 1800.0
_TIMEOUT = 2.5  # A suggestion that comes later than this is no use to someone typing.
_COOLDOWN = 30.0
_VISITOR_KEY = "yt:visitor"
_VISITOR_TTL = 30 * 86400.0
# Words YouTube tacks on that aren't part of a song's name.
_NOISE = re.compile(r"\s+(?:lyrics|lyric video|audio|official video|official audio|music video|full album|full song)$", re.I)
# Suggestions for edits of a song, shown after the plain ones.
_EDIT_WORDS = ("slowed", "sped up", "reverb", "bass boosted", "8d", "nightcore", "instrumental", "karaoke",
               "ringtone", "status", "remix", "cover", "lofi", "lo-fi")


# Film and featuring credits in a song's title, which nobody types: 'Tum Hi Aana (From "Marjaavaan")'.
_CREDIT = re.compile(r"\s*[(\[](?:from|feat\.?|ft\.?|with)\b[^)\]]*[)\]]", re.I)
_FIRST_ARTIST = re.compile(r",\s*|\s+&\s+|\s+(?:feat\.?|ft\.?|x)\s+", re.I)


class YouTubeBusy(Exception):
    """YouTube asked us to slow down."""


def parse(body: dict[str, Any]) -> list[str]:
    """Typed suggestions first, then artists and songs YouTube shows under them, each once."""
    typed: list[str] = []
    shown: list[str] = []
    for section in body.get("contents") or []:
        for entry in (section.get("searchSuggestionsSectionRenderer") or {}).get("contents") or []:
            if "searchSuggestionRenderer" in entry:
                runs = ((entry["searchSuggestionRenderer"].get("suggestion") or {}).get("runs")) or []
                typed.append("".join(r.get("text", "") for r in runs))
            elif "musicResponsiveListItemRenderer" in entry:
                text = _listed(entry["musicResponsiveListItemRenderer"])
                if text:
                    shown.append(text)
    out: list[str] = []
    seen: set[frozenset[str]] = set()
    for text in typed + shown:
        cleaned = " ".join(_NOISE.sub("", text).split())
        key = frozenset(words(cleaned))  # "HUMBLE. Kendrick Lamar" is the same search as "kendrick lamar humble".
        if cleaned and key and key not in seen:
            seen.add(key)
            out.append(cleaned)
    plain = [s for s in out if not _is_edit(s)]
    return plain + [s for s in out if _is_edit(s)]


def _listed(row: dict[str, Any]) -> str:
    """An artist row becomes its name; a song or album row becomes "title artist", what someone would type."""
    cols = [
        "".join(r.get("text", "") for r in ((c.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}).get("runs") or [])
        for c in row.get("flexColumns") or []
    ]
    if not cols or not cols[0]:
        return ""
    title = _CREDIT.sub("", cols[0]).strip()
    detail = cols[1].split(" • ") if len(cols) > 1 else []
    kind = detail[0].strip().lower() if detail else ""
    if kind in ("song", "album", "single", "ep") and len(detail) > 1:
        return f"{title} {_FIRST_ARTIST.split(detail[1].strip())[0]}"
    if kind in ("video", "episode", "podcast", "playlist", "profile"):
        return ""
    return title  # An artist: the second column is their audience.


def _is_edit(text: str) -> bool:
    low = f" {' '.join(words(text))} "
    return any(f" {' '.join(words(w))} " in low for w in _EDIT_WORDS)


class YouTubeMusic:
    def __init__(self, client: httpx.AsyncClient, cache: TtlCache) -> None:
        self.client = client
        self.cache = cache
        self._cooldown_until = 0.0
        self._visitor = ""

    @property
    def busy(self) -> bool:
        return time.monotonic() < self._cooldown_until

    async def suggestions(self, query: str, *, limit: int = 10) -> list[str]:
        q = " ".join(fold(query).split())
        if not q:
            return []
        found = await self.cache.get_or_fetch(f"yts:{q}", lambda: self._fetch(q), _TTL, empty_ttl=0)
        if not found and " " in q:
            found = self._from_shorter(q)
        return list(found or [])[:limit]

    async def _fetch(self, q: str, *, retried: bool = False) -> list[str]:
        if self.busy:
            raise YouTubeBusy("YouTube Music is busy.")
        res = await self.client.post(
            SUGGEST_URL, json={"input": q, "context": {"client": self._client_context()}}, headers=_HEADERS, timeout=_TIMEOUT
        )
        if res.status_code == 429:
            self._cooldown_until = time.monotonic() + _COOLDOWN
            raise YouTubeBusy("YouTube Music is busy.")
        res.raise_for_status()
        body = res.json()
        if not isinstance(body, dict):
            return []
        self._learn_visitor(body)
        found = parse(body)
        if not found and not retried:
            return await self._fetch(q, retried=True)  # YouTube now and then answers nothing for a query it knows.
        return found

    def _client_context(self) -> dict[str, Any]:
        """YouTube answers a steady visitor reliably; without one, about one query in seven comes back empty."""
        if not self._visitor:
            _, saved = self.cache.get(_VISITOR_KEY)
            self._visitor = saved if isinstance(saved, str) else ""
        return {**_CLIENT, "visitorData": self._visitor} if self._visitor else dict(_CLIENT)

    def _learn_visitor(self, body: dict[str, Any]) -> None:
        visitor = (body.get("responseContext") or {}).get("visitorData")
        if isinstance(visitor, str) and visitor and not self._visitor:
            self._visitor = visitor
            self.cache.set(_VISITOR_KEY, visitor, _VISITOR_TTL)

    def _from_shorter(self, q: str) -> list[str]:
        """Typed past what YouTube knows ("i wish i" after "i wish")? Keep the earlier suggestions that still fit."""
        words = q.split()
        for k in range(len(words) - 1, 0, -1):
            _, earlier = self.cache.get(f"yts:{' '.join(words[:k])}")
            fitting = [s for s in earlier or [] if q in fold(s)]
            if fitting:
                return fitting
        return []


# -- playlists ---------------------------------------------------------------------------------------------------------

BROWSE_URL = "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false"
PLAYLIST = "gw_yt_pl_"  # + YouTube's browse ID, which starts with "VL".
VIDEO = "gw_ext_ytv_"  # + a video ID: a song only YouTube has (or not yet matched to Deezer).
ALBUM_OF = "gw_ext_ytal_"  # + a video ID: that song's album, found when opened.
ARTIST_OF = "gw_ext_ytar_"  # + a video ID: that song's artist, found when opened.
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_BROWSE_ID = re.compile(r"^VL[A-Za-z0-9_-]{10,80}$")
_LIST_TTL = 6 * 3600.0
_PLAYLIST_TTL = 3600.0
_MOST_SONGS = 300
# The genre pages whose featured playlists are shown, and how many of each.
FEATURED_GENRES = ("Pop", "Hip-hop", "R&B & soul", "Chill")
_PER_GENRE = 3
# Words in a music video's title that aren't the song's: "Song (Official Video)".
_VIDEO_WORDS = re.compile(r"\s*[(\[][^)\]]*\b(?:official|video|audio|lyrics?|visuali[sz]er|mv|m/v|hd|4k)\b[^)\]]*[)\]]", re.I)


def kind_of(item_id: str) -> str:
    if item_id.startswith(PLAYLIST) and _BROWSE_ID.match(item_id[len(PLAYLIST):]):
        return "playlist"
    if item_id.startswith(RESULTS) and len(item_id) > len(RESULTS):
        return "results"
    for prefix, kind in ((VIDEO, "track"), (ALBUM_OF, "album"), (ARTIST_OF, "artist")):
        if item_id.startswith(prefix) and _VIDEO_ID.match(item_id[len(prefix):]):
            return kind
    return ""


def video_of(item_id: str) -> str:
    for prefix in (VIDEO, ALBUM_OF, ARTIST_OF):
        if item_id.startswith(prefix):
            return item_id[len(prefix):]
    return ""


def _runs(obj: Any) -> str:
    return "".join(r.get("text", "") for r in ((obj or {}).get("runs") or []))


def _thumb(renderer: dict[str, Any]) -> str:
    thumbs = ((renderer.get("thumbnail") or renderer.get("thumbnailRenderer") or {}).get("musicThumbnailRenderer") or {})
    rows = (thumbs.get("thumbnail") or {}).get("thumbnails") or []
    return str(rows[-1].get("url") or "") if rows else ""


def sized_thumb(url: str, size: int) -> str:
    """YouTube's square playlist art takes its size in the address ("=w60-h60-..."); video stills don't."""
    size = max(60, min(1200, int(size or 544)))
    if "googleusercontent.com" in url and "=" in url:
        return f"{url.split('=')[0]}=w{size}-h{size}-l90-rj"
    return url


def _duration(text: str) -> int:
    total = 0
    for part in text.strip().split(":"):
        if not part.isdigit():
            return 0
        total = total * 60 + int(part)
    return total


def clean_title(title: str, artist: str) -> str:
    """The song's own name from a video title: "Artist - Song (Official Video)" becomes "Song"."""
    text = _VIDEO_WORDS.sub("", title).strip()
    if " - " in text:
        left, right = text.split(" - ", 1)
        if words(left) and set(words(left)) <= set(words(artist)) | {"and", "x", "feat", "ft"}:
            text = right.strip()
    return text or title


def playlist_card(item: dict[str, Any]) -> dict[str, Any] | None:
    """A playlist tile from a YouTube page."""
    browse_id = ((item.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId") or ""
    title = _runs(item.get("title"))
    if not _BROWSE_ID.match(browse_id) or not title:
        return None
    return {
        "id": f"{PLAYLIST}{browse_id}",
        "name": title,
        "comment": _runs(item.get("subtitle")),
        "owner": "YouTube Music",
        "coverArt": f"{PLAYLIST}{browse_id}",
        "_cover": _thumb(item),
    }


def song_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        mr = row.get("musicResponsiveListItemRenderer")
        if not mr:
            continue
        video = (mr.get("playlistItemData") or {}).get("videoId") or ""
        cols = [((c.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}) for c in mr.get("flexColumns") or []]
        if not _VIDEO_ID.match(video) or not cols:
            continue
        runs = (cols[1].get("runs") or []) if len(cols) > 1 else []
        artists = [r.get("text", "") for r in runs if (r.get("navigationEndpoint") or {}).get("browseEndpoint")]
        artist = ", ".join(artists) or (runs[0].get("text", "") if runs else "")
        fixed = mr.get("fixedColumns") or []
        length = _runs(((fixed[0].get("musicResponsiveListItemFixedColumnRenderer") or {}).get("text"))) if fixed else ""
        title = _runs(cols[0])
        out.append({
            "video": video,
            "title": clean_title(title, artist),
            "artist": artist,
            "album": _runs(cols[2]) if len(cols) > 2 else "",
            "duration": _duration(length),
            "cover": _thumb(mr),
        })
    return out


def video_track(row: dict[str, Any]) -> dict[str, Any]:
    """A song from a YouTube playlist not matched to Deezer yet. Its album and artist still open: they are found
    when someone taps them."""
    out = {
        "id": f"{VIDEO}{row['video']}",
        "albumId": row.get("albumId", f"{ALBUM_OF}{row['video']}"),
        "artistId": row.get("artistId", f"{ARTIST_OF}{row['video']}"),
        "title": row["title"],
        "artist": row["artist"],
        "album": row.get("album") or "",
        "duration": row.get("duration") or 0,
        "suffix": "m4a",
        "contentType": "audio/mp4",
        "coverArt": f"{VIDEO}{row['video']}",
    }
    return {k: v for k, v in out.items() if v != "" or k not in ("albumId", "artistId")}


class YouTubePlaylists:
    """YouTube Music's featured playlists and charts, opened without signing in."""

    def __init__(self, music: YouTubeMusic) -> None:
        self.music = music

    async def _browse(self, body: dict[str, Any], *, country: str) -> dict[str, Any]:
        music = self.music
        if music.busy:
            raise YouTubeBusy("YouTube Music is busy.")
        context = {"client": {**music._client_context(), "gl": country}}
        res = await music.client.post(BROWSE_URL, json={"context": context, **body}, headers=_HEADERS, timeout=6.0)
        if res.status_code == 429:
            music._cooldown_until = time.monotonic() + _COOLDOWN
            raise YouTubeBusy("YouTube Music is busy.")
        res.raise_for_status()
        data = res.json()
        if isinstance(data, dict):
            music._learn_visitor(data)
            return data
        return {}

    async def listed(self, *, show: str, country: str) -> list[dict[str, Any]]:
        """The playlists to show: "featured", "charts" or "both"."""
        parts: list[list[dict[str, Any]]] = []
        if show in ("featured", "both"):
            parts.append(await self.music.cache.get_or_fetch(f"ytpl:featured:{country}", lambda: self._featured(country), _LIST_TTL, empty_ttl=120))
        if show in ("charts", "both"):
            parts.append(await self.music.cache.get_or_fetch(f"ytpl:charts:{country}", lambda: self._charts(country), _LIST_TTL, empty_ttl=120))
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for card in (c for part in parts for c in part or []):
            if card["id"] not in seen:
                seen.add(card["id"])
                out.append(card)
        for card in out:  # Remember the art, so the cover answers without reopening the page.
            if card.get("_cover"):
                self.music.cache.set(f"ytcov:{card['id']}", card["_cover"], _LIST_TTL * 4)
        return out

    async def _featured(self, country: str) -> list[dict[str, Any]]:
        page = await self._browse({"browseId": "FEmusic_moods_and_genres"}, country=country)
        buttons = {
            _runs(b.get("buttonText")): (b.get("clickCommand") or {}).get("browseEndpoint")
            for b in _find(page, "musicNavigationButtonRenderer")
        }
        out: list[dict[str, Any]] = []
        for genre in FEATURED_GENRES:
            endpoint = buttons.get(genre)
            if not endpoint:
                continue
            try:
                genre_page = await self._browse(endpoint, country=country)
            except (YouTubeBusy, httpx.HTTPError, ValueError):
                continue
            out.extend(_editors_picks(genre_page)[:_PER_GENRE])
        return out

    async def _charts(self, country: str) -> list[dict[str, Any]]:
        page = await self._browse({"browseId": "FEmusic_charts"}, country=country)
        return [c for item in _find(page, "musicTwoRowItemRenderer") if (c := playlist_card(item))]

    async def playlist(self, item_id: str, *, country: str) -> dict[str, Any] | None:
        browse_id = item_id[len(PLAYLIST):]
        return await self.music.cache.get_or_fetch(
            f"ytpl:{country}:{browse_id}", lambda: self._playlist(item_id, browse_id, country), _PLAYLIST_TTL, empty_ttl=60
        )

    async def _playlist(self, item_id: str, browse_id: str, country: str) -> dict[str, Any] | None:
        page = await self._browse({"browseId": browse_id}, country=country)
        two = (page.get("contents") or {}).get("twoColumnBrowseResultsRenderer") or {}
        if not two:
            return None
        header = next(iter(_find(two.get("tabs") or [], "musicResponsiveHeaderRenderer")), {})
        shelf = next(iter(_find(two.get("secondaryContents") or {}, "musicPlaylistShelfRenderer")), {})
        rows = list(shelf.get("contents") or [])
        while len(rows) < _MOST_SONGS and (token := _continuation(rows)):
            try:
                more = await self._browse({"continuation": token}, country=country)
            except (YouTubeBusy, httpx.HTTPError, ValueError):
                break
            added = [r for action in more.get("onResponseReceivedActions") or []
                     for r in ((action.get("appendContinuationItemsAction") or {}).get("continuationItems") or [])]
            if not added:
                break
            rows = [r for r in rows if "continuationItemRenderer" not in r] + added
        songs = song_rows(rows)[:_MOST_SONGS]
        cover = _thumb(header)
        if cover:
            self.music.cache.set(f"ytcov:{item_id}", cover, _LIST_TTL * 4)
        return {
            "id": item_id,
            "name": _runs(header.get("title")) or "YouTube Music",
            "comment": _runs(header.get("description", {}).get("musicDescriptionShelfRenderer", {}).get("description"))
            or _runs(header.get("subtitle")),
            "owner": "YouTube Music",
            "coverArt": item_id,
            "_songs": songs,
        }

    def cover_url(self, item_id: str, size: int) -> str | None:
        if item_id.startswith(VIDEO):
            return f"https://i.ytimg.com/vi/{item_id[len(VIDEO):]}/hqdefault.jpg"
        _, found = self.music.cache.get(f"ytcov:{item_id}")
        return sized_thumb(found, size) if isinstance(found, str) and found else None


def _editors_picks(page: dict[str, Any]) -> list[dict[str, Any]]:
    """A genre page's "Featured playlists" shelf. Mood pages (Chill, Focus) have none and open with themed shelves
    ("Coffee shop blends") instead; the first of those stands in. Community playlists are never taken."""
    shelves: list[tuple[str, list[dict[str, Any]]]] = []
    for shelf in _find(page, "musicCarouselShelfRenderer"):
        head = _runs(((shelf.get("header") or {}).get("musicCarouselShelfBasicHeaderRenderer") or {}).get("title")).lower()
        cards = [c for i in shelf.get("contents") or [] if (c := playlist_card(i.get("musicTwoRowItemRenderer") or {}))]
        if cards and "community" not in head:
            shelves.append((head, cards))
    featured = [cards for head, cards in shelves if head == "featured playlists"]
    return featured[0] if featured else (shelves[0][1] if shelves else [])


def _continuation(rows: list[dict[str, Any]]) -> str:
    last = rows[-1] if rows else {}
    cont = last.get("continuationItemRenderer") or {}
    return str(((cont.get("continuationEndpoint") or {}).get("continuationCommand") or {}).get("token") or "")


def _find(obj: Any, key: str) -> list[dict[str, Any]]:
    """Every object under `key`, anywhere in a YouTube page."""
    found: list[dict[str, Any]] = []
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if isinstance(cur.get(key), dict):
                found.append(cur[key])
            stack.extend(reversed(list(cur.values())))
        elif isinstance(cur, list):
            stack.extend(reversed(cur))
    return found


# -- YouTube results in search ---------------------------------------------------------------------------------------

SEARCH_URL = "https://www.youtube.com/youtubei/v1/search?prettyPrint=false"
RESULTS = "gw_yt_q_"  # + the search, base64url: an album of YouTube's video results for it.
_WEB_CLIENT = {"clientName": "WEB", "clientVersion": "2.20241211.01.00", "hl": "en"}
_VIDEOS_ONLY = "EgIQAQ%3D%3D"
_RESULTS_TTL = 6 * 3600.0
_SHORTEST = 45  # Seconds. Shorter clips aren't songs.


def results_id(query: str) -> str:
    import base64

    q = " ".join(str(query).split())[:100]
    return RESULTS + base64.urlsafe_b64encode(q.encode()).decode().rstrip("=")


def results_query(item_id: str) -> str:
    import base64
    import binascii

    raw = item_id[len(RESULTS):]
    try:
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode().strip()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return ""


def results_card(query: str) -> dict[str, Any]:
    """The search's YouTube album, before anyone opens it: opening it runs the YouTube search.

    It carries no song count on purpose: Cadence Server completes library albums from catalog search results and
    skips any album with fewer songs than the library's copy, so it can never mistake this card for a real album."""
    item_id = results_id(query)
    return {"id": item_id, "name": f"YouTube: {' '.join(query.split())}", "artist": "YouTube", "coverArt": item_id}


def video_rows(page: dict[str, Any], *, album_id: str, album: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for v in _find(page, "videoRenderer"):
        video = str(v.get("videoId") or "")
        length = (v.get("lengthText") or {}).get("simpleText") or ""
        live = any(((b.get("metadataBadgeRenderer") or {}).get("style") or "").endswith("LIVE_NOW") for b in v.get("badges") or [])
        seconds = _duration(length)
        if not _VIDEO_ID.match(video) or live or seconds < _SHORTEST:
            continue
        channel = _runs(v.get("ownerText") or v.get("shortBylineText")) or "YouTube"
        out.append({
            "video": video,
            "title": _runs(v.get("title")) or "YouTube video",
            "artist": channel,
            "album": album,
            "duration": seconds,
            "cover": f"https://i.ytimg.com/vi/{video}/hqdefault.jpg",
            "albumId": album_id,  # "Go to album" returns to these results.
            "artistId": "",  # A channel is not an artist page.
        })
    seen: set[str] = set()
    return [r for r in out if not (r["video"] in seen or seen.add(r["video"]))]


class YouTubeVideos:
    def __init__(self, music: YouTubeMusic) -> None:
        self.music = music

    async def results(self, item_id: str, *, country: str) -> dict[str, Any] | None:
        query = results_query(item_id)
        if not query:
            return None
        rows = await self.music.cache.get_or_fetch(
            f"ytq:{country}:{query.lower()}", lambda: self._search(item_id, query, country), _RESULTS_TTL, empty_ttl=60
        )
        if not rows:
            return None
        return {**results_card(query), "_songs": rows}

    async def _search(self, item_id: str, query: str, country: str) -> list[dict[str, Any]]:
        music = self.music
        if music.busy:
            raise YouTubeBusy("YouTube is busy.")
        body = {"context": {"client": {**_WEB_CLIENT, "gl": country}}, "query": query, "params": _VIDEOS_ONLY}
        res = await music.client.post(SEARCH_URL, json=body, headers=_HEADERS, timeout=6.0)
        if res.status_code == 429:
            music._cooldown_until = time.monotonic() + _COOLDOWN
            raise YouTubeBusy("YouTube is busy.")
        res.raise_for_status()
        page = res.json()
        return video_rows(page, album_id=item_id, album=results_card(query)["name"]) if isinstance(page, dict) else []
