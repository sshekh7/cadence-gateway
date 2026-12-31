"""JioSaavn: 320 kbps AAC copies of songs, when JioSaavn has the real one.

Ported from the gateway's JioSaavnClient: the same search call and the same DES key for the media link. Matching is
stricter, because JioSaavn answers most international hits with karaoke and nightcore copies: the title must be the
same song, an artist must be in common, and the length must agree within a few seconds.
"""

from __future__ import annotations

import base64
import html
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from cadence_strip.cache import TtlCache
from cadence_strip.ranking import fold, is_variant, words

logger = logging.getLogger(__name__)

API = "https://www.jiosaavn.com/api.php"
_DES_KEY = b"38346591"
_TTL = 7 * 24 * 3600.0
_MISS_TTL = 24 * 3600.0
_KEY = "saavn2:"  # The number changes whenever matching improves, so old matches are looked up again.
_KNOCKOFF = ("karaoke", "tribute", "cover", "instrumental", "nightcore", "originally performed", "made famous",
             "lullaby", "8d", "slowed", "sped up", "reverb", "ringtone", "(by ", "lo fi", "lofi", " mix", "remix", "mashup")
# Bracketed notes that leave the song itself unchanged; any other bracket ("DJ X Lo Fi Mix") makes it another version.
_HARMLESS = re.compile(r"\s*[(\[]\s*(?:from|feat\.?|ft\.?|with|remaster(?:ed)?|\d{4} remaster(?:ed)?|original motion picture)\b[^)\]]*[)\]]", re.I)


def core_title(text: str) -> str:
    """The title as the song itself: "Tum Hi Ho (From \"Aashiqui 2\")" is "tum hi ho", a lo-fi mix is not."""
    return " ".join(words(_HARMLESS.sub("", html.unescape(text or ""))))


class SaavnBusy(Exception):
    """JioSaavn asked us to slow down."""


@dataclass(frozen=True)
class SaavnCopy:
    url: str
    bitrate: int
    duration: int


def media_url(encrypted: str, bitrate: int) -> str | None:
    """JioSaavn's encrypted_media_url, decrypted, at the bitrate asked for."""
    try:
        from Crypto.Cipher import DES
        from Crypto.Util.Padding import unpad

        plain = unpad(DES.new(_DES_KEY, DES.MODE_ECB).decrypt(base64.b64decode(encrypted.strip())), 8).decode()
    except Exception:  # A malformed link is a miss, never a crash.
        return None
    stem, dot, ext = plain.rpartition(".")
    if dot and re.search(r"_\d+$", stem):
        return f"{re.sub(r'_\d+$', '', stem)}_{bitrate}.{ext}"
    return plain


def _names(row: dict[str, Any]) -> set[str]:
    """Who performs it. Never the songwriters ("music"): a cover lists the original artists there."""
    raw = ", ".join(str(row.get(k) or "") for k in ("primary_artists", "singers", "featured_artists"))
    more = row.get("more_info") if isinstance(row.get("more_info"), dict) else {}
    artist_map = more.get("artistMap") if isinstance(more.get("artistMap"), dict) else {}
    for bucket in ("primary_artists", "featured_artists"):
        raw += ", " + ", ".join(str(a.get("name") or "") for a in artist_map.get(bucket) or [] if isinstance(a, dict))
    return {" ".join(words(n)) for n in re.split(r",|&| and ", html.unescape(raw)) if words(n)}


def _field(row: dict[str, Any], key: str) -> Any:
    more = row.get("more_info") if isinstance(row.get("more_info"), dict) else {}
    return row.get(key) if row.get(key) not in (None, "") else more.get(key)


def pick(rows: list[dict[str, Any]], *, title: str, artist: str, duration: int) -> dict[str, Any] | None:
    """The row that is this song, or None."""
    want = core_title(title)
    credited = {" ".join(words(a)) for a in re.split(r",|&| and | feat\.? | ft\.? | x ", artist) if words(a)}
    variant = is_variant({"title": title})
    best: tuple[int, dict[str, Any]] | None = None
    for row in rows:
        name = html.unescape(str(_field(row, "song") or row.get("title") or ""))
        album = html.unescape(str(_field(row, "album") or ""))
        text = fold(f" {name} {album} {_field(row, 'primary_artists') or ''} ")
        if any(w in text and w not in fold(title) for w in _KNOCKOFF):
            continue
        if core_title(name) != want or is_variant({"title": name}) != variant:
            continue
        if not (_names(row) & credited):
            continue
        try:
            length = int(_field(row, "duration") or 0)
        except (TypeError, ValueError):
            length = 0
        gap = abs(length - duration) if duration and length else 0
        if duration and (not length or gap > max(4, duration * 0.03)):
            continue
        if not _field(row, "encrypted_media_url"):
            continue
        if best is None or gap < best[0]:
            best = (gap, row)
    return best[1] if best else None


class JioSaavn:
    def __init__(self, client: httpx.AsyncClient, cache: TtlCache) -> None:
        self.client = client
        self.cache = cache

    async def find(self, *, title: str, artist: str, duration: int) -> SaavnCopy | None:
        lead = re.split(r",|&| feat\.? | ft\.? ", artist)[0].strip()
        plain = re.sub(r"\s*[(\[][^)\]]*[)\]]", "", title).strip() or title
        key = f"{_KEY}{fold(lead)}:{fold(plain)}:{duration // 5}"
        found = await self.cache.get_or_fetch(
            key, lambda: self._find(lead, plain, title, artist, duration), _TTL, empty_ttl=_MISS_TTL
        )
        if not found:
            return None
        return SaavnCopy(url=found["url"], bitrate=int(found["bitrate"]), duration=int(found.get("duration") or 0))

    async def _find(self, lead: str, plain: str, title: str, artist: str, duration: int) -> dict[str, Any]:
        params = {"__call": "search.getResults", "_format": "json", "_marker": "0", "cc": "in",
                  "includeMetaTags": "1", "q": f"{lead} {plain}", "n": "10"}
        res = await self.client.get(API, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=5.0)
        if res.status_code == 429:
            raise SaavnBusy()
        res.raise_for_status()
        try:
            body = res.json()
        except ValueError:
            return {}
        rows = [r for r in (body.get("results") or []) if isinstance(r, dict)] if isinstance(body, dict) else []
        row = pick(rows, title=title, artist=artist, duration=duration)
        if row is None:
            return {}  # Remembered for a day, as a miss.
        bitrate = 320 if str(_field(row, "320kbps")).lower() == "true" else 160
        url = media_url(str(_field(row, "encrypted_media_url")), bitrate)
        if not url:
            return {}
        return {"url": url, "bitrate": bitrate, "duration": int(_field(row, "duration") or 0)}
