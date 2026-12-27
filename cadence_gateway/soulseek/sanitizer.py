"""Collaboration-aware query sanitizer and 5-tier P2P fallback generator."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_DISRUPTIVE_RE = re.compile(r"[\\/!?:;*#$^_~+=`|]+")
_QUOTES_RE = re.compile(r"[\"'<>]")
_WS_RE = re.compile(r"\s+")
_PAREN_FEAT_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring|with|w/)\s+([^()\[\]]+)[\)\]]",
    re.I,
)
_TRAILING_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with|w/)\s+(.+)$", re.I)
_VERSION_PAREN_RE = re.compile(
    r"\s*[\(\[]\s*(?:(?:\d{4}|\d+(?:st|nd|rd|th))\s+)?"
    r"(?:remaster(?:ed)?|deluxe|bonus|anniversary|expanded|reissue|radio edit|"
    r"original mix|extended mix|single version|explicit)[^)\]]*[\)\]]",
    re.I,
)
_ALBUM_EDITION_RE = re.compile(
    r"\s*[\(\[]\s*(?:(?:\d{4}|\d+(?:st|nd|rd|th))\s+)?"
    r"(?:deluxe|anniversary|expanded|remaster(?:ed)?|reissue|bonus track|edition|version)[^)\]]*[\)\]]",
    re.I,
)
_COLLAB_SPLIT_RE = re.compile(r"\s*(?:,|&|\band\b|\+)\s*", re.I)


@dataclass(frozen=True)
class FallbackTier:
    tier: int
    name: str
    query: str


def clean_text(text: str | None) -> str:
    if not text:
        return ""
    cleaned = _DISRUPTIVE_RE.sub(" ", text)
    cleaned = _QUOTES_RE.sub("", cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def normalize_str(text: str | None) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFD", text.lower())
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]", "", stripped).strip()


def extract_collaborators(title: str | None, artist: str | None = None) -> list[str]:
    """Extract featured/collaborating artist names from title and artist clauses."""
    collabs: list[str] = []
    if title:
        for match in _PAREN_FEAT_RE.finditer(title):
            for part in _COLLAB_SPLIT_RE.split(match.group(1)):
                cleaned = clean_text(part)
                if len(cleaned) > 1:
                    collabs.append(cleaned)
        no_paren = _PAREN_FEAT_RE.sub("", title)
        trail = _TRAILING_FEAT_RE.search(no_paren)
        if trail:
            for part in _COLLAB_SPLIT_RE.split(trail.group(1)):
                cleaned = clean_text(part)
                if len(cleaned) > 1:
                    collabs.append(cleaned)

    if artist:
        trail_art = _TRAILING_FEAT_RE.search(artist)
        if trail_art:
            for part in _COLLAB_SPLIT_RE.split(trail_art.group(1)):
                cleaned = clean_text(part)
                if len(cleaned) > 1:
                    collabs.append(cleaned)

    seen: list[str] = []
    for item in collabs:
        if item not in seen:
            seen.append(item)
    return seen


def clean_title(title: str | None) -> str:
    if not title:
        return ""
    text = _PAREN_FEAT_RE.sub("", title)
    text = _TRAILING_FEAT_RE.sub("", text)
    text = _VERSION_PAREN_RE.sub("", text)
    text = _DISRUPTIVE_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def clean_artist(artist: str | None) -> str:
    if not artist:
        return ""
    text = _TRAILING_FEAT_RE.sub("", artist)
    text = text.replace("&", " and ")
    text = _DISRUPTIVE_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def clean_album(album: str | None) -> str:
    if not album:
        return ""
    text = _ALBUM_EDITION_RE.sub("", album)
    text = _DISRUPTIVE_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def generate_query_tiers(
    *,
    artist: str,
    title: str,
    album: str | None = None,
) -> list[FallbackTier]:
    """Generate 3-to-5 tier collaboration-aware Soulseek fallback search queries."""
    c_title = clean_title(title)
    c_artist = clean_artist(artist)
    c_album = clean_album(album)
    collabs = extract_collaborators(title, artist)

    tiers: list[FallbackTier] = []
    seen_queries: set[str] = set()
    tier_num = 1

    def _add(name: str, query: str) -> None:
        nonlocal tier_num
        q = _WS_RE.sub(" ", query).strip()
        if not q or q.lower() in seen_queries:
            return
        seen_queries.add(q.lower())
        tiers.append(FallbackTier(tier=tier_num, name=name, query=q))
        tier_num += 1

    if collabs and c_title:
        collab_str = " ".join(collabs)
        _add("Title + Collaborator", f"{c_title} {collab_str}")
        if c_artist:
            _add("Artist + Title + Collaborator", f"{c_artist} {c_title} {collab_str}")

    if c_artist and c_title:
        _add("Artist + Title", f"{c_artist} {c_title}")

    if c_title and c_album and c_album.lower() != c_title.lower():
        _add("Title + Album", f"{c_title} {c_album}")

    if c_title:
        _add("Title Only", c_title)

    return tiers
