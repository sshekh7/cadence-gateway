"""Zero-auth synced and plain lyrics client backed by LRCLIB."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_LRC_LINE_RE = re.compile(r"^\[(\d+):(\d+(?:\.\d+)?)\](.*)$")
_CACHE_TTL_SEC = 3600.0


def parse_lrc_lines(synced_lyrics: str | None, plain_lyrics: str | None) -> tuple[bool, list[dict[str, Any]]]:
    """Parse LRC '[mm:ss.xx]' lines into OpenSubsonic structuredLyrics line dicts."""
    if synced_lyrics:
        lines: list[dict[str, Any]] = []
        for raw_line in synced_lyrics.splitlines():
            match = _LRC_LINE_RE.match(raw_line.strip())
            if match:
                mins = int(match.group(1))
                secs = float(match.group(2))
                lines.append(
                    {
                        "start": round((mins * 60.0 + secs) * 1000.0),
                        "value": match.group(3).strip(),
                    }
                )
        if lines:
            return True, lines

    if plain_lyrics:
        return False, [{"value": line.strip()} for line in plain_lyrics.splitlines()]

    return False, []


class LyricsClient:
    """Fetches and caches synced/plain lyrics from LRCLIB."""

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self.http = http_client
        self._cache: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}

    async def get_lyrics(self, artist: str, title: str) -> dict[str, Any] | None:
        key = (artist.strip().lower(), title.strip().lower())
        if not key[1]:
            return None

        now = time.monotonic()
        cached = self._cache.get(key)
        if cached and now < cached[0]:
            return cached[1]

        payload: dict[str, Any] | None = None
        try:
            res = await self.http.get(
                "https://lrclib.net/api/get",
                params={"artist_name": artist, "track_name": title},
                timeout=5.0,
            )
            if res.status_code == 200:
                payload = res.json()
            elif res.status_code == 404:
                search_res = await self.http.get(
                    "https://lrclib.net/api/search",
                    params={"q": f"{artist} {title}".strip()},
                    timeout=5.0,
                )
                if search_res.status_code == 200:
                    candidates = search_res.json()
                    if isinstance(candidates, list) and candidates:
                        payload = candidates[0]
        except Exception as exc:
            logger.debug("LRCLIB lookup failed for %s - %s: %s", artist, title, exc)
            return None

        if not isinstance(payload, dict) or (not payload.get("syncedLyrics") and not payload.get("plainLyrics")):
            self._cache[key] = (now + 300.0, None)
            return None

        synced, lines = parse_lrc_lines(payload.get("syncedLyrics"), payload.get("plainLyrics"))
        if not lines:
            self._cache[key] = (now + 300.0, None)
            return None

        result = {
            "synced": synced,
            "lines": lines,
            "plain": str(payload.get("plainLyrics") or "\n".join(line["value"] for line in lines)),
        }
        self._cache[key] = (now + _CACHE_TTL_SEC, result)
        return result
