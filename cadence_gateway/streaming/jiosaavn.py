"""JioSaavn 320 kbps AAC resolver and DES-ECB URL decryptor."""

from __future__ import annotations

import base64
import html
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any

import httpx
from Crypto.Cipher import DES
from Crypto.Util.Padding import unpad

logger = logging.getLogger(__name__)

_SAAVN_DES_KEY = b"38346591"
_SAAVN_API = "https://www.jiosaavn.com/api.php"
_CLEAN_PAREN_RE = re.compile(r"\s*[\(\[](?:feat\.|ft\.|with|remaster|deluxe).*?[\)\]]", re.I)


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _clean_text(value: str | None) -> str:
    text = html.unescape(value or "")
    text = _CLEAN_PAREN_RE.sub("", text)
    norm = _strip_accents(text)
    cleaned = re.sub(r"[^\w\s]+", " ", norm)
    return " ".join(cleaned.split())


def decrypt_saavn_url(encrypted_url: str, *, bitrate: int = 320) -> str | None:
    """Decrypt JioSaavn encrypted_media_url using DES-ECB and upgrade bitrate suffix."""
    if not encrypted_url:
        return None
    try:
        raw = base64.b64decode(encrypted_url.strip())
        cipher = DES.new(_SAAVN_DES_KEY, DES.MODE_ECB)
        decrypted = unpad(cipher.decrypt(raw), 8).decode("utf-8")
    except Exception:
        return None

    for old in ("_96.mp4", "_160.mp4", "_320.mp4"):
        if decrypted.endswith(old):
            return decrypted[: -len(old)] + f"_{bitrate}.mp4"
    return decrypted


def score_saavn_candidate(
    target_artist: str,
    target_title: str,
    target_duration: int | None,
    candidate: dict[str, Any],
    target_album: str | None = None,
) -> float:
    """Score a JioSaavn search result; reject covers, karaoke, and duration mismatches."""
    c_title = _clean_text(candidate.get("title") or candidate.get("song"))
    more = candidate.get("more_info") if isinstance(candidate.get("more_info"), dict) else {}

    artist_bits = [candidate.get("subtitle") or ""]
    artist_map = more.get("artistMap") if isinstance(more.get("artistMap"), dict) else {}
    for bucket in ("primary_artists", "featured_artists", "artists"):
        for art in artist_map.get(bucket) or []:
            if isinstance(art, dict) and art.get("name"):
                artist_bits.append(art["name"])
    c_artist = _clean_text(" ".join(artist_bits))

    t_title = _clean_text(target_title)
    t_artist = _clean_text(target_artist)
    if not c_title or not t_title:
        return -100.0

    raw_lower = f"{candidate.get('title', '')} {candidate.get('subtitle', '')}".lower()
    if any(bad in raw_lower for bad in ("karaoke", "tribute", "ringtone", "instrumental cover")):
        if "karaoke" not in (target_title or "").lower():
            return -100.0

    score = 0.0
    if c_title == t_title:
        score += 50.0
    elif t_title in c_title or c_title in t_title:
        score += 30.0
    else:
        t_words = set(t_title.split())
        c_words = set(c_title.split())
        overlap = len(t_words & c_words) / max(len(t_words), 1)
        if overlap < 0.6:
            return -50.0
        score += overlap * 35.0

    if t_artist:
        if t_artist == c_artist:
            score += 40.0
        elif t_artist in c_artist:
            score += 32.0
        else:
            a_words = set(t_artist.split())
            ca_words = set(c_artist.split())
            a_overlap = len(a_words & ca_words) / max(len(a_words), 1)
            if a_overlap < 0.5:
                score -= 35.0
            else:
                score += a_overlap * 25.0

    if target_album:
        c_album = _clean_text(more.get("album") or candidate.get("album"))
        t_album = _clean_text(target_album)
        if t_album and c_album:
            if t_album == c_album or t_album in c_album or c_album in t_album:
                score += 25.0

    c_dur_raw = more.get("duration") or candidate.get("duration") or 0
    try:
        c_dur = int(c_dur_raw)
    except (TypeError, ValueError):
        c_dur = 0

    if target_duration and target_duration > 0 and c_dur > 0:
        diff = abs(c_dur - target_duration)
        max_tol = (
            min(15.0, max(5.0, target_duration * 0.18))
            if target_duration < 90
            else max(18.0, min(30.0, target_duration * 0.12))
        )
        if diff > max_tol:
            return -100.0
        if diff <= 3:
            score += 25.0
        elif diff <= 10:
            score += 12.0

    return score


@dataclass
class JioSaavnMatch:
    """Resolved 320 kbps JioSaavn stream candidate."""

    url: str
    bitrate: int
    duration_sec: int | None
    title: str


class JioSaavnClient:
    """Async JioSaavn search + encrypted stream resolver with short in-memory cache."""

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._external_client = http_client
        self._own_client: httpx.AsyncClient | None = None
        self._cache: dict[str, tuple[float, JioSaavnMatch | None]] = {}

    async def _client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._own_client is None:
            self._own_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=4.0, read=10.0, write=10.0, pool=5.0),
                headers={"User-Agent": "Mozilla/5.0"},
            )
        return self._own_client

    async def close(self) -> None:
        if self._own_client is not None:
            await self._own_client.aclose()
            self._own_client = None

    async def resolve_track(
        self,
        artist: str,
        title: str,
        duration_sec: int | None = None,
        album: str | None = None,
    ) -> JioSaavnMatch | None:
        """Search JioSaavn and return a verified 320k MP4 URL if confident."""
        cache_key = f"{_clean_text(artist)}::{_clean_text(title)}::{_clean_text(album)}::{duration_sec or 0}"
        cached = self._cache.get(cache_key)
        if cached and cached[0] > time.time():
            return cached[1]

        query = " ".join(part for part in (_clean_text(artist), _clean_text(title)) if part)
        if not query:
            return None

        client = await self._client()
        try:
            res = await client.get(
                _SAAVN_API,
                params={
                    "__call": "search.getResults",
                    "_format": "json",
                    "_marker": "0",
                    "cc": "in",
                    "includeMetaTags": "1",
                    "q": query,
                    "n": "6",
                },
                timeout=5.0,
            )
            if res.status_code != 200:
                return None
            payload = res.json()
        except Exception as exc:
            logger.debug("[JIOSAAVN] lookup failed for %r: %s", query, exc)
            return None

        results = payload.get("results") or []
        best_candidate: dict[str, Any] | None = None
        best_score = 45.0

        for cand in results:
            if not isinstance(cand, dict):
                continue
            sc = score_saavn_candidate(artist, title, duration_sec, cand, target_album=album)
            if sc > best_score:
                best_score = sc
                best_candidate = cand

        match: JioSaavnMatch | None = None
        if best_candidate is not None:
            more = best_candidate.get("more_info") if isinstance(best_candidate.get("more_info"), dict) else {}
            enc = more.get("encrypted_media_url") or best_candidate.get("encrypted_media_url")
            has_320 = str(more.get("320kbps", "")).lower() == "true"
            target_bitrate = 320 if has_320 else 160
            stream_url = decrypt_saavn_url(enc, bitrate=target_bitrate) if enc else None
            if stream_url:
                try:
                    dur = int(more.get("duration") or best_candidate.get("duration") or 0) or None
                except (TypeError, ValueError):
                    dur = None
                match = JioSaavnMatch(
                    url=stream_url,
                    bitrate=target_bitrate,
                    duration_sec=dur,
                    title=html.unescape(best_candidate.get("title") or title),
                )

        self._cache[cache_key] = (time.time() + 1200.0, match)
        return match
