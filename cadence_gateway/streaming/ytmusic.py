"""YouTube Music Innertube API client for high-accuracy Art-Track (Song) resolution."""

from __future__ import annotations

import html
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_YTM_CLIENT = {
    "clientName": "WEB_REMIX",
    "clientVersion": "1.20240101.01.00",
    "hl": "en",
    "gl": "US",
}

# Protobuf parameter for filter="songs" in YouTube Music Innertube search
_SONGS_FILTER_PARAMS = "EgWKAQIIAWoSEAMQCRAEEAUQChAVEBAQDhAR"

_STOP_WORDS = frozenset(
    {"the", "a", "an", "and", "or", "in", "on", "at", "to", "for", "of", "with", "by", "feat", "ft"}
)

_BAD_TOKENS = (
    "karaoke",
    "instrumental",
    "tribute",
    "cover",
    "slowed",
    "reverb",
    "nightcore",
    "8d audio",
    "tutorial",
    "lesson",
    "reaction",
    "piano version",
    "guitar cover",
    "drum cover",
    "bass cover",
    "lyrics video",
    "full album",
)

_ALT_TOKENS = (
    "live",
    "concert",
    "acoustic",
    "remix",
    "sped up",
)


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _clean_text(text: str | None) -> str:
    if not text:
        return ""
    norm = _strip_accents(str(text))
    cleaned = re.sub(r"[^\w\s]+", " ", norm)
    return " ".join(cleaned.split())


def _extract_keywords(text: str | None) -> list[str]:
    clean = _clean_text(text)
    return [w for w in clean.split() if len(w) > 1 and w not in _STOP_WORDS]


def parse_duration_text(raw: str | None) -> int:
    """Parse 'M:SS' or 'H:MM:SS' strings into total seconds."""
    if not raw or not isinstance(raw, str):
        return 0
    parts = [p.strip() for p in raw.strip().split(":")]
    if not parts or not all(p.isdigit() for p in parts):
        return 0
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total


@dataclass(frozen=True)
class YtMusicCandidate:
    video_id: str
    title: str
    artist: str
    album: str
    duration_sec: int


@dataclass(frozen=True)
class YtMusicMatch:
    video_id: str
    title: str
    artist: str
    album: str
    duration_sec: int


def score_ytmusic_candidate(
    target_artist: str,
    target_title: str,
    target_album: str | None,
    target_duration_sec: int | None,
    cand: YtMusicCandidate,
    rejected_video_ids: set[str] | list[str] | None = None,
) -> float:
    """Score a YouTube Music song candidate with duration bounds and album bonus."""
    if rejected_video_ids and cand.video_id in rejected_video_ids:
        return -500.0

    score = 0.0

    # 1. Strict Duration Guard
    if target_duration_sec and target_duration_sec > 0:
        if not cand.duration_sec or cand.duration_sec <= 0:
            return -200.0
        diff = abs(cand.duration_sec - target_duration_sec)
        # Tighter bounds on short tracks (<90s) to prevent medley / clip false positives
        if target_duration_sec < 90:
            max_tol = min(15.0, max(5.0, target_duration_sec * 0.18))
        else:
            max_tol = max(18.0, min(35.0, target_duration_sec * 0.12))

        if diff > max_tol:
            return -300.0

        if diff <= 2:
            score += 65.0
        elif diff <= 6:
            score += 45.0
        elif diff <= 12:
            score += 25.0
        else:
            score += 10.0

    c_title = _clean_text(cand.title)
    t_title = _clean_text(target_title)
    c_raw = cand.title.lower()
    t_raw = target_title.lower()

    # Reject medley dividers in candidate if not in target
    if (" / " in cand.title or " | " in cand.title) and (" / " not in target_title and " | " not in target_title):
        score -= 65.0

    # Penalize unwanted edits
    for bad in _BAD_TOKENS:
        if bad in c_raw and bad not in t_raw:
            score -= 85.0

    for alt in _ALT_TOKENS:
        if alt in c_raw and alt not in t_raw:
            score -= 45.0

    # 2. Title Match
    if c_title == t_title:
        score += 55.0
    elif t_title and t_title in c_title:
        score += 38.0
    else:
        t_kw = _extract_keywords(target_title)
        c_kw = _extract_keywords(cand.title)
        if t_kw and c_kw:
            matched = sum(1 for k in t_kw if k in c_kw)
            overlap = matched / len(t_kw)
            if overlap >= 0.6:
                score += overlap * 35.0
            else:
                return -150.0
        else:
            return -150.0

    # 3. Artist Match
    c_art = _clean_text(cand.artist)
    t_art = _clean_text(target_artist)
    if t_art and c_art:
        if t_art == c_art or t_art in c_art or c_art in t_art:
            score += 45.0
        else:
            t_kw = _extract_keywords(target_artist)
            c_kw = _extract_keywords(cand.artist)
            if t_kw and c_kw and any(k in c_kw for k in t_kw):
                score += 25.0
            else:
                score -= 40.0

    # 4. Album & Edition Match (Key Disambiguator across mixes / editions)
    if target_album:
        c_alb = _clean_text(cand.album)
        t_alb = _clean_text(target_album)
        if t_alb and c_alb:
            if t_alb == c_alb or t_alb in c_alb or c_alb in t_alb:
                score += 45.0
            else:
                t_kw = _extract_keywords(target_album)
                c_kw = _extract_keywords(cand.album)
                if t_kw and c_kw:
                    matched = sum(1 for k in t_kw if k in c_kw)
                    ratio = matched / len(t_kw)
                    if ratio >= 0.6:
                        score += 35.0
                    elif matched >= 1:
                        score += 15.0

        # Disambiguate specific edition / mix keywords (e.g. 2019, 2009, remastered, mix, deluxe)
        t_album_lower = target_album.lower()
        cand_lower = f"{cand.title} {cand.album}".lower()
        t_years = re.findall(r"\b(19\d{2}|20\d{2})\b", t_album_lower)
        if t_years:
            yr = t_years[0]
            if yr in cand_lower:
                score += 25.0
            else:
                cand_yrs = re.findall(r"\b(19\d{2}|20\d{2})\b", cand_lower)
                if cand_yrs and yr not in cand_yrs:
                    score -= 25.0

        if "mix" in t_album_lower and "mix" in cand_lower:
            score += 15.0

    return score


class YtMusicClient:
    """Fast, lightweight YouTube Music Innertube client for official Song resolution."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http
        self._cache: dict[str, tuple[float, YtMusicMatch | None]] = {}

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": _UA,
            "Referer": "https://music.youtube.com/",
            "Origin": "https://music.youtube.com",
            "Content-Type": "application/json",
        }

    async def search_songs(self, query: str, *, limit: int = 20) -> list[YtMusicCandidate]:
        """Query YouTube Music's Innertube API filtered specifically to Songs."""
        q = query.strip()
        if not q:
            return []

        payload = {
            "context": {"client": _YTM_CLIENT},
            "query": q,
            "params": _SONGS_FILTER_PARAMS,
        }

        try:
            res = await self.http.post(
                "https://music.youtube.com/youtubei/v1/search?prettyPrint=false",
                headers=self._headers(),
                json=payload,
                timeout=4.5,
            )
            if res.status_code != 200:
                logger.warning("[YTMUSIC] Search failed with HTTP %s", res.status_code)
                return []
            data = res.json()
        except Exception as exc:
            logger.warning("[YTMUSIC] Search request failed for %r: %s", q, exc)
            return []

        candidates: list[YtMusicCandidate] = []
        contents = (
            data.get("contents", {})
            .get("tabbedSearchResultsRenderer", {})
            .get("tabs", [{}])[0]
            .get("tabRenderer", {})
            .get("content", {})
            .get("sectionListRenderer", {})
            .get("contents", [])
        )

        for sec in contents:
            # Check musicShelfRenderer
            shelf = sec.get("musicShelfRenderer")
            items = shelf.get("contents", []) if shelf else []
            # Or itemSectionRenderer
            if not items and "itemSectionRenderer" in sec:
                items = sec["itemSectionRenderer"].get("contents", [])

            for item in items:
                renderer = item.get("musicResponsiveListItemRenderer")
                if not renderer:
                    continue

                # Extract videoId
                nav = (
                    renderer.get("overlay", {})
                    .get("musicItemThumbnailOverlayRenderer", {})
                    .get("content", {})
                    .get("musicPlayButtonRenderer", {})
                    .get("playNavigationEndpoint", {})
                )
                vid = nav.get("watchEndpoint", {}).get("videoId") or renderer.get("playlistItemData", {}).get("videoId")
                if not vid or not isinstance(vid, str):
                    continue

                cols = renderer.get("flexColumns") or []
                if not cols:
                    continue

                col0_runs = cols[0].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []
                title = "".join(r.get("text", "") for r in col0_runs).strip()
                if not title:
                    continue

                col1_runs = (
                    cols[1].get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}).get("runs") or []
                    if len(cols) > 1
                    else []
                )

                # Col 1 runs in Songs search are separated by ' • '
                # Example: ['The Beatles', ' • ', 'Abbey Road (Super Deluxe Edition)', ' • ', '1:37']
                parts: list[str] = []
                for r in col1_runs:
                    txt = r.get("text", "").strip()
                    if txt and txt != "•":
                        parts.append(txt)

                cand_artist = parts[0] if len(parts) >= 1 else ""
                cand_album = parts[1] if len(parts) >= 2 else ""
                dur_text = parts[-1] if parts else ""
                dur_sec = parse_duration_text(dur_text)

                candidates.append(
                    YtMusicCandidate(
                        video_id=vid,
                        title=html.unescape(title),
                        artist=html.unescape(cand_artist),
                        album=html.unescape(cand_album),
                        duration_sec=dur_sec,
                    )
                )
                if len(candidates) >= limit:
                    break

            if len(candidates) >= limit:
                break

        return candidates

    async def resolve_track(
        self,
        artist: str,
        title: str,
        album: str | None = None,
        duration_sec: int | None = None,
        rejected_video_ids: set[str] | list[str] | None = None,
    ) -> YtMusicMatch | None:
        """Resolve track against YouTube Music Songs using multi-signal scoring."""
        rej_key = ",".join(sorted(rejected_video_ids or []))
        cache_key = f"{artist.lower()}:::{title.lower()}:::{album.lower() if album else ''}:::{duration_sec or 0}:::{rej_key}"
        cached = self._cache.get(cache_key)
        if cached and cached[0] > time.time():
            return cached[1]

        # First try: artist + title + album keyword
        album_hint = f" {album}" if album and len(album) <= 25 and not any(k in album.lower() for k in ("single", "ep")) else ""
        queries = [f"{artist} {title}{album_hint}".strip()]
        if album_hint:
            queries.append(f"{artist} {title}".strip())

        best_candidate: YtMusicCandidate | None = None
        best_score = 45.0 if duration_sec else 35.0

        for q in queries:
            candidates = await self.search_songs(q, limit=15)
            for cand in candidates:
                sc = score_ytmusic_candidate(
                    artist,
                    title,
                    album,
                    duration_sec,
                    cand,
                    rejected_video_ids=rejected_video_ids,
                )
                if sc > best_score:
                    best_score = sc
                    best_candidate = cand

            # Early exit if we have an authoritative match
            if best_candidate and best_score >= (70.0 if duration_sec else 50.0):
                break

        match: YtMusicMatch | None = None
        if best_candidate:
            match = YtMusicMatch(
                video_id=best_candidate.video_id,
                title=best_candidate.title,
                artist=best_candidate.artist,
                album=best_candidate.album,
                duration_sec=best_candidate.duration_sec,
            )
            logger.info(
                "[YTMUSIC] Matched %s (%r) score=%.1f dur=%ss for %s - %s",
                match.video_id,
                match.title,
                best_score,
                match.duration_sec,
                artist,
                title,
            )

        self._cache[cache_key] = (time.time() + 1800.0, match)
        return match
