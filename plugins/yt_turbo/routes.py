"""HTTP surface for the yt_turbo plugin: resolve, stream, warm, status.

All routes are unauthenticated on the LAN, matching the other /api/* surfaces
of the gateway. ``/api/turbo/stream`` is the "stream anything anytime" door:
pass a URL or an artist/title and get audio bytes with full Range support.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from cadence_gateway.streaming.cache import serve_cached_file

logger = logging.getLogger(__name__)

_FORWARDED_HEADERS = (
    "content-range",
    "content-length",
    "accept-ranges",
    "content-type",
    "etag",
    "last-modified",
)

_CHUNK_BYTES = 262144


class _CacheTee:
    """Side-channel that collects a streamed body into the gateway audio_cache."""

    def __init__(self, resolver: Any, runtime: Any, resolution: Any) -> None:
        self.resolver = resolver
        self.runtime = runtime
        self.resolution = resolution
        self.key = f"turbo:{resolution.cache_key_fragment()}"
        self._buf = bytearray()
        self._tmp: Path | None = None

    def feed(self, chunk: bytes) -> None:
        self._buf.extend(chunk)

    def finish(self) -> None:
        """Synchronous on purpose: runs inside a cancelled task's finally block,
        where any await would immediately re-raise CancelledError."""
        if not self._buf:
            logger.warning("[TURBO] tee finished with empty buffer for %s", self.key)
            return
        try:
            cache = self.runtime.streaming.cache
            tmp = cache.temp_path_for(self.key, self.resolution.suffix)
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(bytes(self._buf))
            cache.promote_temp_to_full(tmp, self.key, self.resolution.suffix)
            logger.info("[TURBO] Cached full stream for %s (%d bytes)", self.key, len(self._buf))
        except Exception as exc:
            logger.warning("[TURBO] Cache tee failed for %s: %s", self.key, exc)
        finally:
            self._buf.clear()


async def _serve_hls_fallback(
    request: Any,
    resolver: Any,
    runtime: Any,
    resolution: Any,
) -> Any:
    """Resilient download fallback: yt-dlp native download first, HLS last.

    googlevideo sometimes 403s plain httpx clients (TLS/header fingerprinting)
    while yt-dlp's own downloader sails through, so prefer that; only fall back
    to the segment-based HLS path when it fails too.
    """
    if runtime is None:
        return None
    cache = runtime.streaming.cache
    key = f"turbo:{resolution.cache_key_fragment()}"

    stem = cache.temp_path_for(f"turbo-dl-{resolution.video_id or 'url'}", resolution.suffix).with_suffix("")
    logger.info("[TURBO] ytdlp download fallback for %s", resolution.video_id or resolution.url)
    try:
        downloaded = await resolver.download_via_ytdlp(resolution, stem)
    except Exception as exc:
        logger.warning("[TURBO] ytdlp download fallback failed: %s", exc)
        downloaded = None

    if downloaded is None and resolution.video_id:
        logger.info("[TURBO] HLS fallback for %s", resolution.video_id)
        stem = cache.temp_path_for(f"turbo-hls-{resolution.video_id}", ".m4a").with_suffix("")
        try:
            downloaded = await resolver.ytdlp.download_hls_fallback(resolution.video_id, stem)
        except Exception as exc:
            logger.warning("[TURBO] HLS fallback failed: %s", exc)
            downloaded = None

    if downloaded is None:
        return None
    final = await asyncio.to_thread(cache.promote_temp_to_full, downloaded, key, downloaded.suffix)
    return serve_cached_file(request, final)


def build_turbo_router(resolver: Any, get_runtime: Callable[[], Any]) -> APIRouter:
    """Build the /api/turbo router bound to a TurboResolver instance."""
    router = APIRouter(prefix="/api/turbo", tags=["turbo"])

    async def _params(request: Request) -> dict[str, Any]:
        qp = request.query_params
        url = (qp.get("url") or "").strip() or None
        q = (qp.get("q") or "").strip() or None
        artist = (qp.get("artist") or "").strip() or None
        title = (qp.get("title") or "").strip() or None
        album = (qp.get("album") or "").strip() or None
        dur_raw = (qp.get("duration") or "").strip()
        duration = int(dur_raw) if dur_raw.isdigit() else None
        if not any((url, q, artist, title)):
            raise HTTPException(status_code=400, detail="Provide url, q, or artist+title")
        return {
            "url": url,
            "q": q,
            "artist": artist,
            "title": title,
            "album": album,
            "duration_sec": duration,
        }

    @router.get("/resolve")
    async def resolve_endpoint(request: Request) -> dict[str, Any]:
        params = await _params(request)
        resolution = await resolver.resolve(**params)
        if resolution is None:
            raise HTTPException(status_code=502, detail="No stream could be resolved")
        return resolution.as_public_dict()

    @router.get("/stream")
    async def stream_endpoint(request: Request) -> StreamingResponse:
        params = await _params(request)
        resolution = await resolver.resolve(**params)
        if resolution is None:
            raise HTTPException(status_code=502, detail="No stream could be resolved")

        runtime = get_runtime()

        # Tier 1: complete file already in the gateway audio_cache.
        if runtime is not None:
            key = f"turbo:{resolution.cache_key_fragment()}"
            full = runtime.streaming.cache.find_full_track(key)
            if full is not None:
                return serve_cached_file(request, full)

        range_hdr = (request.headers.get("range") or "").strip()

        client = resolver.http
        upstream = None
        for attempt in range(2):
            upstream_headers = dict(resolution.headers)
            if range_hdr:
                upstream_headers["Range"] = range_hdr
            else:
                # googlevideo throttles plain GETs to ~32 KB/s but serves
                # "bytes=0-" at full speed; ask for everything and map the
                # upstream 206 back to a clean 200 for the client.
                upstream_headers["Range"] = "bytes=0-"
            req = client.build_request("GET", resolution.url, headers=upstream_headers)
            try:
                upstream = await client.send(req, stream=True)
            except Exception as exc:
                if attempt == 1:
                    raise HTTPException(status_code=502, detail=f"Upstream connect failed: {exc}") from exc
                resolver.invalidate(resolution)
                fresh = await resolver.resolve(**params)
                if fresh is None:
                    raise HTTPException(status_code=502, detail="No stream could be resolved")
                resolution = fresh
                continue

            if upstream.status_code < 400:
                break

            code = upstream.status_code
            await upstream.aclose()
            if attempt == 1:
                # Last resort: in-process HLS download + remux, then serve from cache.
                fallback = await _serve_hls_fallback(request, resolver, runtime, resolution)
                if fallback is not None:
                    return fallback
                raise HTTPException(status_code=502, detail=f"Upstream returned HTTP {code}")

            resolver.invalidate(resolution)
            fresh = await resolver.resolve(**params)
            if fresh is None:
                raise HTTPException(status_code=502, detail=f"Upstream returned HTTP {code}")
            resolution = fresh

        if upstream is None:  # pragma: no cover - loop always sets it
            raise HTTPException(status_code=502, detail="No stream could be resolved")

        headers: dict[str, str] = {}
        for name in _FORWARDED_HEADERS:
            value = upstream.headers.get(name)
            if value:
                headers[name] = value
        client_status = 206 if (range_hdr and upstream.status_code == 206) else 200
        if not range_hdr and upstream.status_code == 206:
            # Upstream answered our bytes=0- probe-style request: present a
            # normal full-body 200 with a correct content-length instead.
            content_range = upstream.headers.get("content-range") or ""
            total = content_range.rsplit("/", 1)[-1].strip() if "/" in content_range else ""
            headers.pop("content-range", None)
            if total.isdigit():
                headers["content-length"] = total
        headers["X-Cadence-Turbo-Source"] = resolution.source
        headers["X-Cadence-Turbo-Quality"] = resolution.quality
        headers["Cache-Control"] = "no-store"
        headers["Access-Control-Allow-Origin"] = "*"

        tee = _CacheTee(resolver, runtime, resolution) if (runtime is not None and not range_hdr) else None
        logger.info(
            "[TURBO] stream source=%s quality=%s range=%r tee=%s",
            resolution.source,
            resolution.quality,
            bool(range_hdr),
            tee is not None,
        )

        async def _iterator() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_bytes(_CHUNK_BYTES):
                    if tee is not None:
                        tee.feed(chunk)
                    yield chunk
            finally:
                # The enclosing task may already be cancelled here (the HTTP
                # response finished), so no awaits: cleanup must be synchronous.
                if tee is not None:
                    tee.finish()
                with contextlib.suppress(Exception):
                    upstream.close()

        status_code = client_status
        return StreamingResponse(
            _iterator(),
            status_code=status_code,
            headers=headers,
            media_type=headers.get("content-type") or resolution.content_type,
        )

    @router.post("/warm")
    async def warm_endpoint(request: Request) -> dict[str, Any]:
        params = await _params(request)
        resolution = await resolver.resolve(**params)
        if resolution is None:
            raise HTTPException(status_code=502, detail="No stream could be resolved")
        if get_runtime() is None:
            raise HTTPException(status_code=503, detail="Gateway runtime not ready")
        t0 = time.perf_counter()
        cached = await resolver.warm_full(resolution)
        return {
            "cached": str(cached) if cached else None,
            "source": resolution.source,
            "quality": resolution.quality,
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    @router.get("/status")
    async def status_endpoint() -> dict[str, Any]:
        payload = resolver.status_snapshot()
        runtime = get_runtime()
        if runtime is not None:
            try:
                payload["gatewayCache"] = runtime.streaming.cache.stats()
            except Exception:
                pass
        return payload

    return router