"""Put the result people mean first, and keep karaoke, covers and duplicate copies out of the way."""

from __future__ import annotations

import re
import unicodedata
import math
from collections.abc import Callable
from typing import Any

_WORD = re.compile(r"[a-z0-9]+")
_BRACKETS = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_SUFFIX = re.compile(r"\s+-\s+(single|ep)$", re.IGNORECASE)

# Words that mean "not the original recording", unless the person typed them. Checked in the title and the album.
_KNOCKOFF_WORDS = (
    "karaoke",
    "instrumental",
    "tribute",
    "originally performed",
    "in the style of",
    "made famous",
    "lullaby",
    "lullabies",
    "renditions of",
    "cover",
    "8 bit",
    "8-bit",
    "piano version",
    "backing track",
    "homage",
    "parody",
    "inspired by",
    "as made famous",
)
_KNOCKOFF_ARTISTS = (
    "karaoke",
    "tribute",
    "lullab",
    "lullapop",
    "rockabye baby",
    "twinkle twinkle",
    "kidz bop",
    "string quartet",
    "the hit crew",
    "piano dreamers",
    "piano cover",
    "covers",
)
# Other recordings of a song: fine when asked for, but the plain one comes first.
_VARIANT_WORDS = ("remix", "version", "live", "acoustic", "sped up", "slowed", "reverb", "nightcore", "mix)", "edit)")


def fold(text: Any) -> str:
    """Lowercase, accents removed, so "Beyoncé" and "beyonce" match."""
    raw = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in raw if not unicodedata.combining(c)).lower().replace("&", " and ")


def words(text: Any) -> list[str]:
    return _WORD.findall(fold(text))


def base_title(text: Any) -> str:
    """The title without "(feat. …)", "[Remastered]" or " - Single", for spotting copies of one song or album."""
    plain = _SUFFIX.sub("", str(text or ""))
    return " ".join(words(_BRACKETS.sub("", plain)))


def _is_knockoff(title: str, artist: str, album: str, query: str) -> bool:
    text, a = fold(f"{title} {album}"), fold(artist)
    return any(w in text and w not in query for w in _KNOCKOFF_WORDS) or any(
        w in a and w not in query for w in _KNOCKOFF_ARTISTS
    )


def _covered(query_words: list[str], known: set[str]) -> int:
    return sum(1 for w in query_words if w in known or (len(w) > 1 and any(k.startswith(w) for k in known)))


def coverage(query: str, *texts: Any) -> float:
    """How much of what was typed appears in these texts, from 0 to 1."""
    qw = words(query)
    known: set[str] = set()
    for t in texts:
        known |= set(words(t))
    return _covered(qw, known) / len(qw) if qw else 0.0


def _score(query_words: list[str], query: str, title: str, artist: str, album: str = "") -> float:
    if not query_words:
        return 0.0
    main = set(words(title)) | set(words(artist))
    main_hits = _covered(query_words, main)
    # Words found only in the album count a little: "Lullaby Renditions of Kendrick Lamar" isn't Kendrick Lamar.
    album_hits = _covered(query_words, main | set(words(album))) - main_hits
    score = (main_hits + album_hits * 0.3) / len(query_words) * 10
    joined = " ".join(query_words)
    plain_title = base_title(title)
    if plain_title and (joined == plain_title or joined.endswith(" " + plain_title) or joined.startswith(plain_title + " ")):
        score += 4  # The whole title was typed.
    artist_words = set(words(artist))
    if artist_words and artist_words <= set(query_words):
        score += 4  # The whole artist was typed.
    if _is_knockoff(title, artist, album, query):
        score -= 10
    t = fold(title).replace("taylor's version", "")  # Her re-recordings are the main ones now.
    if any(w in t and w not in query for w in _VARIANT_WORDS):
        score -= 3
    return score


def rank(
    items: list[dict[str, Any]], query: str, kind: str, bonus: Callable[[dict[str, Any]], float] | None = None
) -> list[dict[str, Any]]:
    """Best match first. `bonus` adds popularity. Ties keep the order given, which already reflects the sources."""
    q = fold(query)
    qw = words(query)

    def key(pair: tuple[int, dict[str, Any]]) -> tuple[float, int]:
        index, item = pair
        if kind == "artist":
            name = item.get("name") or ""
            s = _score(qw, q, name, "")
            if " ".join(words(name)) == " ".join(qw):
                s += 6
        else:
            title = item.get("title") or item.get("name") or ""
            s = _score(qw, q, title, item.get("artist") or "", item.get("album") or "")
        if bonus is not None:
            s += bonus(item)
        return (-s, index)

    return [item for _, item in sorted(enumerate(items), key=key)]


def is_variant(item: dict[str, Any]) -> bool:
    """A remix, sped-up, live or other alternate version, judged by its title."""
    t = fold(item.get("title") or item.get("name")).replace("taylor's version", "")
    return any(w in t for w in (*_VARIANT_WORDS, "extended", "radio edit", "single version", "remaster"))


def dedupe(items: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """One copy of each song or album. The explicit copy wins over the clean one; otherwise the first stays."""
    best: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for item in items:
        if kind == "artist":
            k = " ".join(words(item.get("name")))
        else:
            k = song_key(item)
            if kind == "album" and item.get("releaseTypes"):
                k += "|" + ",".join(item["releaseTypes"])
        if not k.strip("|"):
            continue
        if k in best:
            kept = out[best[k]]
            # The plain release beats a remix or "Single Version" of it; the explicit copy beats the clean one.
            if (is_variant(kept), bool(kept.get("_clean"))) > (is_variant(item), bool(item.get("_clean"))):
                out[best[k]] = item
            continue
        best[k] = len(out)
        out.append(item)
    return out


def typed_artist_found(query: str, tracks: list[dict[str, Any]], albums: list[dict[str, Any]]) -> bool:
    """Whether the songs or albums found already name an artist whose whole name was typed."""
    typed = set(words(query))
    return any((w := set(words(i.get("artist")))) and w <= typed for i in [*tracks, *albums])


def artists_for(query: str, found_artists: list[dict[str, Any]], tracks: list[dict[str, Any]], albums: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Artists for a search. Apple's artist search reads the whole query ("kendrick lamar humble" finds E-40),
    so an artist whose whole name was typed, taken from the songs and albums found, comes first. Artists that
    match nothing typed are dropped."""
    typed = set(words(query))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    by_name = {" ".join(words(a.get("name"))): a for a in reversed(found_artists)}  # First one found wins.

    def add(artist: dict[str, Any]) -> None:
        name = " ".join(words(artist.get("name")))
        if artist["id"] in seen or name in seen:
            return
        seen.update((artist["id"], name))
        out.append(artist)

    for item in [*tracks, *albums]:
        aid, name = item.get("artistId"), item.get("artist") or ""
        name_words = set(words(name))
        if aid and name_words and name_words <= typed:
            add(by_name.get(" ".join(words(name))) or {"id": aid, "name": name, "coverArt": aid})
    for artist in found_artists:
        if coverage(query, artist.get("name")) > 0:
            add(artist)
    return out


def song_key(item: dict[str, Any]) -> str:
    """Spots one song across services: the plain title and the first artist."""
    artist = re.split(r",|&| and | feat\.? | ft\.? | x ", fold(item.get("artist")))[0]
    return f"{base_title(item.get('title') or item.get('name'))}|{' '.join(words(artist))}"


def _popularity(rank_value: float) -> float:
    """Deezer's rank (up to about a million) as up to 6 points. Enough to order songs with the same title, never
    enough to lift a popular song nobody typed above one that was."""
    return 6.0 * math.sqrt(max(0.0, min(float(rank_value), 1_000_000.0)) / 1_000_000.0)


def blend(query: str, parts: list[dict[str, list[dict[str, Any]]]]) -> dict[str, list[dict[str, Any]]]:
    """Results from several services as one list. `parts` comes in the strip's order (Deezer, then Apple); when two
    services have the same song or album, the first one's copy stays. Deezer's popularity orders all of them."""
    tracks = [t for p in parts for t in p.get("tracks", [])]
    albums = [a for p in parts for a in p.get("albums", [])]
    artists = [a for p in parts for a in p.get("artists", [])]

    song_rank: dict[str, int] = {}
    artist_rank: dict[str, int] = {}
    for t in tracks:
        if t.get("_rank"):
            k = song_key(t)
            song_rank[k] = max(song_rank.get(k, 0), t["_rank"])
            a = k.split("|", 1)[1]
            artist_rank[a] = max(artist_rank.get(a, 0), t["_rank"])

    def track_bonus(t: dict[str, Any]) -> float:
        k = song_key(t)
        if t.get("_rank") or k in song_rank:
            return _popularity(t.get("_rank") or song_rank[k])
        return _popularity(artist_rank.get(k.split("|", 1)[1], 0) * 0.5)

    ranked_albums_from_deezer = [a for a in albums if "_fans" in a or a["id"].startswith("gw_ext_al_")]
    album_place = {song_key(a): i for i, a in enumerate(ranked_albums_from_deezer)}

    def album_bonus(a: dict[str, Any]) -> float:
        place = album_place.get(song_key(a))
        if place is None:
            return 0.0
        return 3.0 * (1 - place / max(1, len(album_place)))

    def artist_bonus(a: dict[str, Any]) -> float:
        return min(3.0, 2.0 * math.log10(1 + (a.get("_fans") or 0)) / 7.0)

    # Artists whose whole name was typed. A song or album by someone else that carries their name in its title
    # ("coldplay yellow" by Serene Soundscapes, "Humble (Homage to Kendrick Lamar)") is a knockoff.
    typed = set(words(query))
    named = {
        " ".join(w)
        for i in [*tracks, *albums, *artists]
        if (w := words(i.get("artist") or i.get("name"))) and set(w) <= typed and len(" ".join(w)) > 2
    }

    def borrows_a_name(item: dict[str, Any]) -> bool:
        own = " ".join(words(item.get("artist")))
        title, album = base_title(item.get("title") or item.get("name")), base_title(item.get("album"))
        text = f" {title} {album} "
        # A title that is only the name is a song of that name, not a homage: Imagine Dragons' "Believer" is not
        # borrowing from an artist called Believer.
        return any(f" {n} " in text and n not in own and n not in (title, album) for n in named)

    def with_penalty(bonus: Callable[[dict[str, Any]], float]) -> Callable[[dict[str, Any]], float]:
        return lambda item: bonus(item) - (10.0 if borrows_a_name(item) else 0.0)

    ranked_tracks = dedupe(rank(tracks, query, "track", with_penalty(track_bonus)), "track")
    # The album of the best song found comes first: "kendrick lamar humble" means DAMN.
    lead_albums = {song_key({"title": t.get("album"), "artist": t.get("artist")}) for t in ranked_tracks[:1] if t.get("album")}

    def album_score(a: dict[str, Any]) -> float:
        return album_bonus(a) + (5.0 if song_key(a) in lead_albums else 0.0)

    ranked_albums = dedupe(rank(albums, query, "album", with_penalty(album_score)), "album")
    found_artists = rank(artists, query, "artist", artist_bonus)
    return {
        "tracks": ranked_tracks,
        "albums": ranked_albums,
        "artists": artists_for(query, found_artists, ranked_tracks, ranked_albums),
    }
