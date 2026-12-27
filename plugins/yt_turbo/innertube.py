"""Direct InnerTube player client for the yt_turbo plugin.

Why this exists: stock yt-dlp tops out around 160 kbps Opus (or 128 kbps AAC)
on ordinary YouTube videos. YouTube Music Premium unlocks a higher ceiling via
the InnerTube ``player`` endpoint: ~256 kbps Opus and, on supported tracks,
HiRes FLAC (16-bit/44.1 kHz). This client talks to that endpoint directly with
httpx (zero new dependencies) and applies a strict quality ladder:

    flac (HiRes lossless)  >  opus by bitrate  >  aac by bitrate

It also loads Netscape-format cookies.txt so logged-in Premium accounts get
their premium stream ladder instead of the anonymous one.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_MUSIC_CLIENT: dict[str, Any] = {
    "clientName": "WEB_REMIX",
    "clientVersion": "1.20240101.01.00",
    "hl": "en",
    "gl": "US",
}
_WEB_CLIENT: dict[str, Any] = {
    "clientName": "WEB",
    "clientVersion": "2.20240101.00.00",
    "hl": "en",
    "gl": "US",
}

_PLAYER_URL = "https://music.youtube.com/youtubei/v1/player?prettyPrint=false"

_YT_COOKIE_DOMAINS = ("youtube.com", "google.com", "youtubekids.com")


@dataclass(frozen=True)
class InnerTubeStream:
    url: str
    container: str          # "flac" | "opus" | "aac" | other codec token
    quality_label: str      # "hires_flac" | "opus_high" | "opus" | "aac_high" | "aac"
    bitrate_kbps: int | None
    approx_size_bytes: int | None
    audio_quality_field: str | None


@dataclass(frozen=True)
class InnerTubeResult:
    video_id: str
    title: str
    artist: str
    duration_sec: int | None
    stream: InnerTubeStream
    client_used: str


def load_cookie_header(cookies_file: Path | None) -> str | None:
    """Build a Cookie request header from a Netscape cookies.txt (YouTube domains only)."""
    if not cookies_file or not cookies_file.is_file():
        return None
    now = time.time()
    pairs: list[str] = []
    try:
        raw = cookies_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split("\t")
        if len(parts) < 7:
            continue
        domain, _, _, _, expiry_s, name, value = parts[:7]
        if not any(dom in domain.lower() for dom in _YT_COOKIE_DOMAINS):
            continue
        if not name or not value:
            continue
        if expiry_s.isdigit():
            exp = int(expiry_s)
            if exp > 0 and exp <= now:
                continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs) if pairs else None


def _parse_bitrate(raw: Any) -> int | None:
    try:
        kbps = int(raw) // 1000
        return kbps if kbps > 0 else None
    except (TypeError, ValueError):
        return None


def _codec_of(mime: str) -> str:
    match = re.search(r'codecs="([^"]+)"', mime or "")
    if not match:
        return "unknown"
    return match.group(1).split(".")[0].split(",")[0].strip().lower()


def pick_best_audio_stream(
    streams: list[dict[str, Any]],
    *,
    allow_hires: bool = True,
) -> InnerTubeStream | None:
    """Apply the quality ladder: HiRes FLAC first, then Opus by bitrate, then AAC."""
    candidates: list[InnerTubeStream] = []
    for item in streams:
        if not isinstance(item, dict):
            continue
        url = item.get("url") or item.get("cdn_url") or ""
        if not url and item.get("signatureCipher"):
            # Conservative: skip cipher-only entries (yt-dlp handles those better).
            continue
        mime = str(item.get("mimeType") or "")
        codec = _codec_of(mime)
        bitrate = _parse_bitrate(item.get("bitrate") or item.get("averageBitrate"))
        approx = item.get("contentLength")
        approx_size = int(approx) if isinstance(approx, (int, float)) and approx else None
        quality_field = str(item.get("audioQuality") or "") or None

        if codec == "flac":
            container, label = "flac", "hires_flac" if allow_hires else "flac"
        elif codec in ("opus", "webm"):
            container = "opus"
            label = "opus_high" if (bitrate or 0) >= 200 else "opus"
        elif codec in ("mp4a", "aac"):
            container = "aac"
            label = "aac_high" if (bitrate or 0) >= 192 else "aac"
        else:
            continue

        candidates.append(
            InnerTubeStream(
                url=str(url),
                container=container,
                quality_label=label,
                bitrate_kbps=bitrate,
                approx_size_bytes=approx_size,
                audio_quality_field=quality_field,
            )
        )

    if not candidates:
        return None

    def _rank(item: InnerTubeStream) -> tuple[int, int]:
        container_rank = {"flac": 3, "opus": 2, "aac": 1}.get(item.container, 0)
        return (container_rank, item.bitrate_kbps or 0)

    candidates.sort(key=_rank, reverse=True)
    return candidates[0]


def _extract_details(data: dict[str, Any]) -> tuple[str, str, str, int | None]:
    details = data.get("videoDetails") or {}
    microformat = (
        details.get("musicVideoDetails")
        or data.get("microformat", {}).get("playerMicroformatRenderer", {})
        or {}
    )
    title = str(details.get("title") or microformat.get("title") or "YouTube Audio")
    artist = str(
        details.get("author")
        or microformat.get("ownerChannelName")
        or details.get("channel")
        or "YouTube Music"
    )
    raw_len = details.get("lengthSeconds")
    duration = int(raw_len) if str(raw_len or "").isdigit() else None
    return str(details.get("videoId") or ""), title, artist, duration


async def fetch_player_stream(
    http: httpx.AsyncClient,
    video_id: str,
    *,
    cookie_header: str | None = None,
    allow_hires: bool = True,
) -> InnerTubeResult | None:
    """Query InnerTube for the best audio stream of a video id. Tries two clients."""
    headers: dict[str, str] = {
        "User-Agent": _UA,
        "Content-Type": "application/json",
        "Referer": "https://music.youtube.com/",
        "Origin": "https://music.youtube.com",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header

    for client in (_MUSIC_CLIENT, _WEB_CLIENT):
        payload = {
            "context": {"client": client},
            "videoId": video_id,
            "contentCheckOk": True,
            "racyCheckOk": True,
        }
        try:
            res = await http.post(_PLAYER_URL, headers=headers, json=payload, timeout=8.0)
        except Exception as exc:
            logger.warning("[TURBO/INNERTUBE] %s request failed for %s: %s", client["clientName"], video_id, exc)
            continue
        if res.status_code != 200:
            logger.warning("[TURBO/INNERTUBE] %s returned HTTP %s for %s", client["clientName"], res.status_code, video_id)
            continue
        try:
            data = res.json()
        except ValueError:
            continue

        playability = (data.get("playabilityStatus") or {}).get("status")
        if playability not in (None, "OK"):
            reason = (data.get("playabilityStatus") or {}).get("reason") or playability
            logger.info("[TURBO/INNERTUBE] %s not playable via %s: %s", video_id, client["clientName"], reason)
            continue

        streaming = data.get("streamingData") or {}
        streams = list(streaming.get("adaptiveFormats") or []) + list(streaming.get("formats") or [])
        audio_streams = [
            item for item in streams
            if _codec_of(str(item.get("mimeType") or "")) in ("flac", "opus", "webm", "mp4a", "aac")
        ]
        best = pick_best_audio_stream(audio_streams, allow_hires=allow_hires)
        if best is None:
            continue

        vid, title, artist, duration = _extract_details(data)
        return InnerTubeResult(
            video_id=vid or video_id,
            title=title,
            artist=artist,
            duration_sec=duration,
            stream=best,
            client_used=str(client["clientName"]),
        )
    return None