"""TurboResolver: the fast-path audio resolver behind the yt_turbo plugin.

Same job the Smart Gateway's dynamic resolver does for virtual tracks, exposed
as a reusable component for anything:

    1. Explicit URL      -> in-process yt-dlp extraction (1800+ sites)
    2. YouTube video id  -> InnerTube premium ladder first, yt-dlp fallback
    3. Artist/title      -> YouTube Music InnerTube search, then the ladder

Quality ladder (best first):

    hires_flac  (YouTube Music Premium HiRes FLAC via InnerTube)
    opus_high   (~256 kbps Opus, Premium)
    opus        (~130-160 kbps Opus, anonymous ceiling)
    aac_high    (~128-192 kbps AAC)
    native      (whatever the source site provides: SoundCloud, Bandcamp, ...)

Every resolution is cached until the upstream URL expires, so repeat plays and
pre-warms cost nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx

from cadence_gateway.streaming.ytdlp_engine import YtDlpEngine
from cadence_gateway.streaming.ytmusic import YtMusicClient

from . import innertube

logger = logging.getLogger(__name__)

_URL_CACHE_TTL_FALLBACK_SEC = 3300.0
_RESOLVE_TIMEOUT_SEC = 60.0
_YT_URL_RE = re.compile(r"(?:youtube\.com|youtu\.be)", re.I)


@dataclass
class TurboResolution:
    """A ready-to-stream audio target with full provenance."""

    source: str                      # innertube | ytdlp | direct
    quality: str                     # hires_flac | opus_high | opus | aac_high | aac | native
    url: str
    headers: dict[str, str]
    suffix: str                      # ".flac" | ".opus" | ".m4a" | ...
    content_type: str
    bitrate_kbps: int | None
    duration_sec: int | None
    title: str
    artist: str
    video_id: str | None
    expires_at: float
    resolve_ms: float
    client_used: str | None = None
    hls_url: str | None = None
    hls_headers: dict[str, str] | None = None

    def cache_key_fragment(self) -> str:
        if self.video_id:
            return f"vid:{self.video_id}"
        return f"url:{hashlib_shorthash(self.url)}"

    def as_public_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "quality": self.quality,
            "url": self.url,
            "headers": self.headers,
            "suffix": self.suffix,
            "contentType": self.content_type,
            "bitrateKbps": self.bitrate_kbps,
            "durationSec": self.duration_sec,
            "title": self.title,
            "artist": self.artist,
            "videoId": self.video_id,
            "expiresAt": int(self.expires_at * 1000),
            "resolveMs": round(self.resolve_ms, 1),
            "clientUsed": self.client_used,
            "hlsUrl": self.hls_url,
        }


def hashlib_shorthash(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:16]


def _mime_for(suffix: str, container: str | None) -> str:
    if suffix == ".flac":
        return "audio/flac"
    if suffix in (".m4a", ".mp4", ".aac"):
        return "audio/mp4"
    if suffix == ".opus":
        return "audio/ogg; codecs=opus"
    if suffix == ".webm":
        return "audio/webm"
    if container == "opus":
        return "audio/ogg; codecs=opus"
    return "audio/mpeg"


class TurboResolver:
    """Resolves any query or URL into the best available stream, fast and cached."""

    def __init__(self, paths: Any, config: Any, http: httpx.AsyncClient | None = None) -> None:
        self.paths = paths
        self.config = config
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=6.0, read=30.0, write=10.0, pool=10.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=16),
        )
        self.ytdlp = YtDlpEngine(getattr(paths, "cookies_file", None))
        self.ytmusic = YtMusicClient(self.http)
        self._cookie_header: str | None = innertube.load_cookie_header(getattr(paths, "cookies_file", None))
        self._cache: dict[str, tuple[float, TurboResolution]] = {}
        self.metrics: dict[str, Any] = {
            "resolutions": 0,
            "cacheHits": 0,
            "innertubeStreams": 0,
            "ytdlpStreams": 0,
            "hiresFlacStreams": 0,
            "errors": 0,
        }
        self._runtime: Any = None

    # ------------------------------------------------------------------ runtime

    def attach_runtime(self, runtime: Any) -> None:
        """Wire into the live gateway runtime for cache reuse and diagnostics."""
        self._runtime = runtime

    async def close(self) -> None:
        if self._owns_http:
            await self.http.aclose()

    # ------------------------------------------------------------------ resolve

    async def resolve(
        self,
        *,
        url: str | None = None,
        q: str | None = None,
        artist: str | None = None,
        title: str | None = None,
        album: str | None = None,
        duration_sec: int | None = None,
        allow_youtube: bool = True,
    ) -> TurboResolution | None:
        """Resolve to the best stream. Returns None when nothing matched."""
        t0 = time.perf_counter()
        cache_key = self._cache_key(url=url, q=q, artist=artist, title=title, album=album, duration_sec=duration_sec)

        cached = self._cache.get(cache_key)
        if cached and cached[0] > time.time():
            self.metrics["cacheHits"] += 1
            cached[1].resolve_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return cached[1]

        resolution: TurboResolution | None = None
        try:
            if url:
                resolution = await asyncio.wait_for(self._resolve_url(url), _RESOLVE_TIMEOUT_SEC)
            elif artist and title:
                resolution = await asyncio.wait_for(
                    self._resolve_search(artist, title, album, duration_sec, allow_youtube),
                    _RESOLVE_TIMEOUT_SEC,
                )
            elif q:
                resolution = await asyncio.wait_for(
                    self._resolve_query(q, duration_sec, allow_youtube), _RESOLVE_TIMEOUT_SEC
                )
        except asyncio.TimeoutError:
            self.metrics["errors"] += 1
            logger.warning(
                "[TURBO] Resolve timed out after %.0fs for %r",
                _RESOLVE_TIMEOUT_SEC,
                url or q or f"{artist} - {title}",
            )
        except Exception as exc:
            self.metrics["errors"] += 1
            logger.warning("[TURBO] Resolve failed for %r: %s", url or q or f"{artist} - {title}", exc)

        if resolution is not None:
            self.metrics["resolutions"] += 1
            if resolution.quality == "hires_flac":
                self.metrics["hiresFlacStreams"] += 1
            expiry = resolution.expires_at - 30.0
            if expiry <= time.time():
                expiry = time.time() + _URL_CACHE_TTL_FALLBACK_SEC
            self._cache[cache_key] = (expiry, resolution)
        return resolution

    def _cache_key(self, **kw: Any) -> str:
        parts = [
            (kw.get("url") or "").lower(),
            (kw.get("q") or "").lower(),
            (kw.get("artist") or "").lower(),
            (kw.get("title") or "").lower(),
            (kw.get("album") or "").lower(),
            str(kw.get("duration_sec") or 0),
        ]
        return "|".join(parts)

    def invalidate(self, resolution: TurboResolution) -> None:
        """Drop cached entries pointing at a dead upstream URL."""
        dead = {key for key, (_exp, res) in self._cache.items() if res.url == resolution.url}
        for key in dead:
            self._cache.pop(key, None)

    # ------------------------------------------------------------------ paths

    async def _resolve_url(self, url: str) -> TurboResolution | None:
        """Any yt-dlp-supported URL: extract in-process, prefer best audio."""
        if _YT_URL_RE.search(url):
            video_id = _youtube_video_id(url)
            if video_id:
                via_internetube = await self._try_innertube(video_id)
                if via_internetube is not None:
                    return via_internetube

        # Universal path: in-process yt-dlp (handles 1800+ extractors).
        extracted = await asyncio.to_thread(self.ytdlp._extract_sync, url)
        if not extracted:
            return None
        self.metrics["ytdlpStreams"] += 1
        return TurboResolution(
            source="ytdlp",
            quality=_quality_from_suffix(extracted.suffix),
            url=extracted.url,
            headers=extracted.http_headers,
            suffix=extracted.suffix,
            content_type=extracted.content_type,
            bitrate_kbps=None,
            duration_sec=extracted.duration_sec,
            title=extracted.title,
            artist="",
            video_id=extracted.video_id or None,
            expires_at=extracted.expires_at,
            resolve_ms=0.0,
            hls_url=extracted.hls_url,
            hls_headers=extracted.hls_headers,
        )

    async def _resolve_search(
        self,
        artist: str,
        title: str,
        album: str | None,
        duration_sec: int | None,
        allow_youtube: bool,
    ) -> TurboResolution | None:
        if allow_youtube:
            match = await self.ytmusic.resolve_track(artist, title, album=album, duration_sec=duration_sec)
            if match:
                via_internetube = await self._try_innertube(match.video_id)
                if via_internetube is not None:
                    via_internetube.artist = via_internetube.artist or artist
                    via_internetube.title = via_internetube.title or title
                    return via_internetube
                # InnerTube player declined; let yt-dlp extract this exact video id.
                extracted = await self.ytdlp.extract(video_id=match.video_id)
                if extracted:
                    self.metrics["ytdlpStreams"] += 1
                    return self._from_extracted(extracted, artist=artist, title=title)

        extracted = await self.ytdlp.extract(
            artist=artist or None,
            title=title or None,
            album=album or None,
            duration_sec=duration_sec,
        )
        if extracted:
            self.metrics["ytdlpStreams"] += 1
            return self._from_extracted(extracted, artist=artist, title=title)
        return None

    async def _resolve_query(self, query: str, duration_sec: int | None, allow_youtube: bool) -> TurboResolution | None:
        if _YT_URL_RE.search(query) or query.startswith("http"):
            return await self._resolve_url(query)
        # Treat free text as "artist - title" or a plain title search.
        if " - " in query:
            artist, _, title = query.partition(" - ")
            return await self._resolve_search(artist.strip(), title.strip(), None, duration_sec, allow_youtube)
        return await self._resolve_search("", query, None, duration_sec, allow_youtube)

    async def _try_innertube(self, video_id: str) -> TurboResolution | None:
        result = await innertube.fetch_player_stream(
            self.http,
            video_id,
            cookie_header=self._cookie_header,
            allow_hires=True,
        )
        if result is None:
            return None
        self.metrics["innertubeStreams"] += 1
        stream = result.stream
        suffix = {
            "flac": ".flac",
            "opus": ".opus",
            "aac": ".m4a",
        }.get(stream.container, ".bin")
        return TurboResolution(
            source="innertube",
            quality=stream.quality_label,
            url=stream.url,
            headers={"User-Agent": innertube._UA, "Referer": "https://music.youtube.com/"},
            suffix=suffix,
            content_type=_mime_for(suffix, stream.container),
            bitrate_kbps=stream.bitrate_kbps,
            duration_sec=result.duration_sec,
            title=result.title,
            artist=result.artist,
            video_id=result.video_id or video_id,
            expires_at=time.time() + 5.5 * 3600.0,
            resolve_ms=0.0,
            client_used=result.client_used,
        )

    def _from_extracted(self, extracted: Any, *, artist: str, title: str) -> TurboResolution:
        return TurboResolution(
            source="ytdlp",
            quality=_quality_from_suffix(extracted.suffix),
            url=extracted.url,
            headers=extracted.http_headers,
            suffix=extracted.suffix,
            content_type=extracted.content_type,
            bitrate_kbps=None,
            duration_sec=extracted.duration_sec,
            title=extracted.title or title,
            artist=artist,
            video_id=extracted.video_id or None,
            expires_at=extracted.expires_at,
            resolve_ms=0.0,
            hls_url=extracted.hls_url,
            hls_headers=extracted.hls_headers,
        )

    # ------------------------------------------------------------------ warm / cache

    async def download_via_ytdlp(self, resolution: TurboResolution, tmp_stem: Path) -> Path | None:
        """Download the selected audio with yt-dlp's own downloader (survives
        googlevideo 403s that plain httpx clients hit), then return the file."""
        import yt_dlp

        url = resolution.url
        if resolution.video_id and _YT_URL_RE.search(url):
            # Hand yt-dlp the canonical watch URL so the youtube extractor
            # (not the generic one) resolves formats and signatures.
            url = f"https://www.youtube.com/watch?v={resolution.video_id}"
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": "bestaudio[acodec!=none]/bestaudio/best",
            "outtmpl": str(tmp_stem) + ".%(ext)s",
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
            },
        }
        if resolution.video_id and _YT_URL_RE.search(url):
            opts["extractor_args"] = {"youtube": {"player_client": ["web"]}}

        def _run() -> list[Path]:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            return sorted(tmp_stem.parent.glob(f"{tmp_stem.name}.*"))

        produced = await asyncio.to_thread(_run)
        candidates = [p for p in produced if p.suffix in (".m4a", ".mp4", ".opus", ".webm", ".flac", ".mp3", ".mka")]
        if not candidates:
            return None
        # Prefer the container matching the resolution suffix, else the first.
        for path in candidates:
            if path.suffix == resolution.suffix:
                return path
        return candidates[0]

    async def warm_full(self, resolution: TurboResolution, *, track_key: str | None = None) -> Path | None:
        """Download the complete stream into the gateway audio_cache (if attached)."""
        runtime = self._runtime
        if runtime is None:
            return None
        cache = runtime.streaming.cache
        key = track_key or f"turbo:{resolution.cache_key_fragment()}"
        existing = cache.find_full_track(key)
        if existing is not None:
            return existing

        stem = cache.temp_path_for(key, resolution.suffix).with_suffix("")
        stem.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = stem.with_suffix(resolution.suffix)

        total_size, _ctype = await _probe_size(self.http, resolution.url, resolution.headers)
        if not total_size:
            return None

        cursor = 0
        try:
            with open(tmp_file, "wb") as handle:
                while cursor < total_size:
                    end = min(cursor + 4 * 1024 * 1024 - 1, total_size - 1)
                    hdrs = {**resolution.headers, "Range": f"bytes={cursor}-{end}"}
                    async with self.http.stream("GET", resolution.url, headers=hdrs, timeout=30.0) as res:
                        if res.status_code >= 400:
                            raise RuntimeError(f"HTTP {res.status_code}")
                        async for chunk in res.aiter_bytes(chunk_size=262144):
                            handle.write(chunk)
                            cursor += len(chunk)
            if cursor < total_size:
                raise RuntimeError(f"Short read: {cursor}/{total_size}")
            final = await asyncio.to_thread(cache.promote_temp_to_full, tmp_file, key, resolution.suffix)
            return final
        except Exception as exc:
            logger.warning("[TURBO] warm_full failed for %s: %s", key, exc)
            if tmp_file.exists():
                tmp_file.unlink(missing_ok=True)
            return None

    def status_snapshot(self) -> dict[str, Any]:
        import yt_dlp

        return {
            "plugin": "yt_turbo",
            "ytdlpVersion": getattr(yt_dlp.version, "__version__", "unknown"),
            "cookiesAuthenticated": self.ytdlp.cookies_authenticated,
            "cookieHeaderLoaded": bool(self._cookie_header),
            "metrics": dict(self.metrics),
            "cachedResolutions": len(self._cache),
            "runtimeAttached": self._runtime is not None,
        }


# ---------------------------------------------------------------------- helpers


def _youtube_video_id(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host = parts.netloc.lower()
        if not _YT_URL_RE.search(host):
            return None
        if "youtu.be" in host:
            return parts.path.strip("/").split("/")[0] or None
        if "/watch" in parts.path:
            for key, val in parse_qsl_safe(parts.query):
                if key == "v":
                    return val
        for token in ("/shorts/", "/live/", "/embed/"):
            if token in parts.path:
                return parts.path.split(token, 1)[1].split("/")[0].split("?")[0] or None
    except ValueError:
        return None
    return None


def parse_qsl_safe(query: str) -> list[tuple[str, str]]:
    try:
        return parse_qsl(query)
    except ValueError:
        return []


def _quality_from_suffix(suffix: str) -> str:
    if suffix == ".flac":
        return "hires_flac"
    if suffix == ".opus":
        return "opus"
    if suffix in (".m4a", ".mp4"):
        return "aac"
    if suffix == ".mp3":
        return "mp3"
    return "native"


async def _probe_size(http: httpx.AsyncClient, url: str, headers: dict[str, str]) -> tuple[int | None, str | None]:
    try:
        async with http.stream("GET", url, headers={**headers, "Range": "bytes=0-0"}, timeout=12.0) as res:
            if res.status_code not in (200, 206):
                return None, None
            ctype = res.headers.get("content-type")
            cr = res.headers.get("content-range") or ""
            if "/" in cr:
                try:
                    return int(cr.rsplit("/", 1)[1]), ctype
                except ValueError:
                    pass
            cl = res.headers.get("content-length")
            return (int(cl) if cl and cl.isdigit() else None), ctype
    except Exception:
        return None, None