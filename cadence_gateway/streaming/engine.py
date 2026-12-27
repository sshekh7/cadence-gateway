"""Hybrid stream orchestrator unifying disk cache, head_cache, JioSaavn 320k, and yt_dlp."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse

from cadence_gateway.config import GatewayConfig, RuntimePaths
from cadence_gateway.store.metadata import MetadataStore
from cadence_gateway.streaming.cache import (
    AudioCacheManager,
    HeadCacheEntry,
    serve_cached_file,
)
from cadence_gateway.streaming.jiosaavn import JioSaavnClient
from cadence_gateway.streaming.range_proxy import (
    DEFAULT_RANGE_CHUNK_BYTES,
    TAIL_PROBE_MIN_BYTES,
    UpstreamRangeError,
    fetch_head_bytes,
    is_googlevideo_url,
    prepare_bounded_stream_response,
    probe_tail_accessible,
    probe_upstream_stream,
)
from cadence_gateway.streaming.ytdlp_engine import YtDlpEngine
from cadence_gateway.streaming.ytmusic import YtMusicClient

logger = logging.getLogger(__name__)


def _is_byte_zero_or_full_request(request: Request) -> bool:
    """Return True if request has no Range header or starts at byte 0."""
    rng = (request.headers.get("range") or "").strip().lower()
    if not rng:
        return True
    if rng.startswith("bytes=0-"):
        return True
    return False


@dataclass
class ResolvedTarget:
    """Resolved upstream stream source before bounded Range proxying or HLS download."""

    source: str
    url: str
    http_headers: dict[str, str]
    total_size: int | None
    content_type: str
    suffix: str
    protocol: str
    duration_sec: int | None
    video_id: str | None
    is_long_mix: bool
    extract_ms: float = 0.0
    hls_url: str | None = None
    hls_headers: dict[str, str] | None = None
    tail_verified: bool = False


class StreamEngine:
    """Coordinates audio playback, deduplicated pre-warm/caching, and metrics."""

    def __init__(
        self,
        paths: RuntimePaths,
        config: GatewayConfig,
        metadata: MetadataStore,
    ) -> None:
        self.paths = paths
        self.config = config
        self.metadata = metadata

        self.cache = AudioCacheManager(
            paths.audio_cache_dir,
            paths.head_cache_dir,
            paths.tmp_dir,
            max_gb=config.cache_max_gb,
        )
        self.cache.ensure_dirs()

        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=6.0, read=25.0, write=10.0, pool=10.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=16),
        )
        self.jiosaavn = JioSaavnClient(self._http)
        self.ytmusic = YtMusicClient(self._http)
        self.ytdlp = YtDlpEngine(paths.cookies_file)

        self.metrics: dict[str, Any] = {
            "audioCacheHits": 0,
            "headStitchHits": 0,
            "jiosaavnStreams": 0,
            "ytmusicStreams": 0,
            "ytdlpStreams": 0,
            "longMixBypassCount": 0,
            "streamErrors": 0,
        }
        self.recent_events: deque[dict[str, Any]] = deque(maxlen=40)
        self._last_resolved_vids: dict[str, str] = {}

    async def close(self) -> None:
        await self._http.aclose()

    def _is_long_mix(self, duration_sec: int | None, total_size: int | None) -> bool:
        max_sec = self.config.precache.long_track_max_seconds
        max_bytes = self.config.precache.long_track_max_mb * 1024 * 1024
        if duration_sec and duration_sec > max_sec:
            return True
        if total_size and total_size > max_bytes:
            return True
        return False

    def _record_event(
        self,
        track_id: str,
        title: str,
        tier: str,
        *,
        latency_ms: float,
        cache_status: str,
    ) -> None:
        self.recent_events.appendleft(
            {
                "timestamp": int(time.time() * 1000),
                "trackId": track_id,
                "title": title,
                "tier": tier,
                "latencyMs": round(latency_ms, 1),
                "cache": cache_status,
            }
        )

    async def get_or_fetch_virtual_track(self, track_id: str) -> dict[str, Any] | None:
        """Return track metadata from store, or fetch on-demand if pruned/deep-linked."""
        existing = self.metadata.tracks.get(track_id)
        if isinstance(existing, dict):
            self.metadata.touch_track(track_id)
            return existing

        fetched: dict[str, Any] | None = None
        if track_id.startswith("ext_it_"):
            raw_id = track_id.removeprefix("ext_it_")
            try:
                res = await self._http.get("https://itunes.apple.com/lookup", params={"id": raw_id}, timeout=5.0)
                results = res.json().get("results") or []
                if results:
                    it = results[0]
                    cover = (it.get("artworkUrl100") or "").replace("100x100bb.jpg", "1400x1400bb.jpg")
                    cover_id = f"ext_cov_it_{it.get('collectionId') or raw_id}"
                    fetched = {
                        "id": track_id,
                        "title": it.get("trackName") or "Track",
                        "artist": it.get("artistName") or "Unknown Artist",
                        "album": it.get("collectionName") or "Single",
                        "albumId": f"ext_it_al_{it.get('collectionId') or raw_id}",
                        "duration": round((it.get("trackTimeMillis") or 0) / 1000),
                        "coverArt": cover_id,
                        "coverUrl": cover,
                        "suffix": "m4a",
                        "contentType": "audio/mp4",
                        "isDir": False,
                        "type": "music",
                        "source": "apple",
                    }
            except Exception:
                fetched = None
        elif track_id.startswith("ext_dz_"):
            raw_id = track_id.removeprefix("ext_dz_")
            try:
                res = await self._http.get(f"https://api.deezer.com/track/{raw_id}", timeout=5.0)
                dz = res.json()
                if dz and dz.get("title"):
                    album = dz.get("album") or {}
                    cover = album.get("cover_xl") or album.get("cover_big")
                    cover_id = f"ext_cov_dz_{album.get('id') or raw_id}"
                    fetched = {
                        "id": track_id,
                        "title": dz["title"],
                        "artist": (dz.get("artist") or {}).get("name") or "Unknown Artist",
                        "album": album.get("title") or "Single",
                        "albumId": f"ext_dz_al_{album.get('id') or raw_id}",
                        "duration": dz.get("duration") or 0,
                        "coverArt": cover_id,
                        "coverUrl": cover,
                        "suffix": "m4a",
                        "contentType": "audio/mp4",
                        "isDir": False,
                        "type": "music",
                        "deezerId": dz.get("id"),
                    }
            except Exception:
                fetched = None
        elif track_id.startswith("ext_ytv_"):
            video_id = track_id.removeprefix("ext_ytv_")
            extracted = await self.ytdlp.extract(video_id=video_id)
            if extracted:
                fetched = {
                    "id": track_id,
                    "title": extracted.title,
                    "artist": "YouTube Music",
                    "album": "YouTube",
                    "duration": extracted.duration_sec or 0,
                    "suffix": extracted.suffix.lstrip("."),
                    "contentType": extracted.content_type,
                    "isDir": False,
                    "type": "music",
                    "videoId": video_id,
                    "source": "youtube_video",
                }

        if fetched is not None:
            fetched["lastSeenAt"] = int(time.time() * 1000)
            self.metadata.tracks[track_id] = fetched
            if fetched.get("coverArt") and fetched.get("coverUrl"):
                self.metadata.cover_url_map[str(fetched["coverArt"])] = str(fetched["coverUrl"])
                self.metadata.cover_url_map[track_id] = str(fetched["coverUrl"])
            self.metadata.mark_dirty()

        return fetched

    async def resolve_stream_target(
        self,
        track: dict[str, Any],
        *,
        allow_youtube: bool = True,
    ) -> ResolvedTarget | None:
        """Resolve an audio URL across JioSaavn 320k, YouTube Music Songs, and yt_dlp."""
        track_id = str(track.get("id") or "")
        artist = str(track.get("artist") or "")
        title = str(track.get("title") or "")
        album = str(track.get("album") or "")
        raw_dur = track.get("duration")
        duration = int(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else None
        rejected_video_ids = list(track.get("rejectedVideoIds") or [])

        video_id = track.get("videoId") or (track_id.removeprefix("ext_ytv_") if track_id.startswith("ext_ytv_") else None)
        if video_id and video_id in rejected_video_ids:
            video_id = None

        tiers = ["ytdlp_m4a"] if video_id else list(self.config.primary_tiers)

        # Parallel race: resolve JioSaavn and YTM metadata concurrently on cold tracks
        prefetched_saavn = None
        prefetched_ytm = None
        has_saavn = "jiosaavn_320k" in tiers
        has_yt = any(t in ("ytdlp_m4a", "youtube_opus") for t in tiers) and allow_youtube
        if not video_id and artist and title and has_saavn and has_yt:
            saavn_res, ytm_res = await asyncio.gather(
                self.jiosaavn.resolve_track(artist, title, duration, album=album),
                self.ytmusic.resolve_track(
                    artist,
                    title,
                    album=album,
                    duration_sec=duration,
                    rejected_video_ids=rejected_video_ids,
                ),
                return_exceptions=True,
            )
            prefetched_saavn = saavn_res if not isinstance(saavn_res, BaseException) else None
            prefetched_ytm = ytm_res if not isinstance(ytm_res, BaseException) else None

        for tier in tiers:
            if tier == "jiosaavn_320k" and artist and title:
                t0 = time.perf_counter()
                saavn = prefetched_saavn if (prefetched_saavn is not None or has_yt) else await self.jiosaavn.resolve_track(
                    artist, title, duration, album=album
                )
                if saavn:
                    total_size, ctype = await probe_upstream_stream(
                        self._http,
                        saavn.url,
                        {"User-Agent": "Mozilla/5.0"},
                    )
                    if total_size is not None or ctype is not None:
                        dur = duration or saavn.duration_sec
                        self.metrics["jiosaavnStreams"] += 1
                        return ResolvedTarget(
                            source="jiosaavn_320k",
                            url=saavn.url,
                            http_headers={"User-Agent": "Mozilla/5.0"},
                            total_size=total_size,
                            content_type=ctype or "audio/mp4",
                            suffix=".m4a",
                            protocol="https",
                            duration_sec=dur,
                            video_id=None,
                            is_long_mix=self._is_long_mix(dur, total_size),
                            extract_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        )

            elif tier in ("ytdlp_m4a", "youtube_opus") and allow_youtube:
                if video_id:
                    extracted = await self.ytdlp.extract(video_id=str(video_id))
                    if extracted:
                        total_size = extracted.content_length
                        ctype = extracted.content_type
                        if "m3u8" not in extracted.protocol and total_size is None:
                            probed_len, probed_ctype = await probe_upstream_stream(
                                self._http,
                                extracted.url,
                                extracted.http_headers,
                            )
                            if probed_len:
                                total_size = probed_len
                            if probed_ctype:
                                ctype = probed_ctype
                        dur = duration or extracted.duration_sec
                        self.metrics["ytdlpStreams"] += 1
                        vid = extracted.video_id or str(video_id)
                        self._last_resolved_vids[track_id] = vid
                        target = ResolvedTarget(
                            source="ytdlp_m4a",
                            url=extracted.url,
                            http_headers=extracted.http_headers,
                            total_size=total_size,
                            content_type=ctype,
                            suffix=extracted.suffix,
                            protocol=extracted.protocol,
                            duration_sec=dur,
                            video_id=vid,
                            is_long_mix=self._is_long_mix(dur, total_size),
                            extract_ms=extracted.extract_ms,
                            hls_url=extracted.hls_url,
                            hls_headers=extracted.hls_headers,
                        )
                        return await self._validate_and_finalize_target(track_id, target)

                # Prioritize official YouTube Music Songs (Art-Tracks)
                if artist and title:
                    t_ytm = time.perf_counter()
                    ytm = prefetched_ytm if (prefetched_ytm is not None or has_saavn) else await self.ytmusic.resolve_track(
                        artist,
                        title,
                        album=album,
                        duration_sec=duration,
                        rejected_video_ids=rejected_video_ids,
                    )
                    if ytm:
                        extracted = await self.ytdlp.extract(video_id=ytm.video_id)
                        if extracted:
                            total_size = extracted.content_length
                            ctype = extracted.content_type
                            if "m3u8" not in extracted.protocol and total_size is None:
                                probed_len, probed_ctype = await probe_upstream_stream(
                                    self._http,
                                    extracted.url,
                                    extracted.http_headers,
                                )
                                if probed_len:
                                    total_size = probed_len
                                if probed_ctype:
                                    ctype = probed_ctype
                            dur = duration or extracted.duration_sec or ytm.duration_sec
                            self.metrics["ytmusicStreams"] += 1
                            self._last_resolved_vids[track_id] = ytm.video_id
                            track["videoId"] = ytm.video_id
                            target = ResolvedTarget(
                                source="ytmusic_song",
                                url=extracted.url,
                                http_headers=extracted.http_headers,
                                total_size=total_size,
                                content_type=ctype,
                                suffix=extracted.suffix,
                                protocol=extracted.protocol,
                                duration_sec=dur,
                                video_id=ytm.video_id,
                                is_long_mix=self._is_long_mix(dur, total_size),
                                extract_ms=round((time.perf_counter() - t_ytm) * 1000.0, 1),
                                hls_url=extracted.hls_url,
                                hls_headers=extracted.hls_headers,
                            )
                            return await self._validate_and_finalize_target(track_id, target)

                # General ytsearch5 scrape fallback
                extracted = await self.ytdlp.extract(
                    artist=artist or None,
                    title=title or None,
                    album=album or None,
                    duration_sec=duration,
                    rejected_video_ids=rejected_video_ids,
                )
                if extracted:
                    total_size = extracted.content_length
                    ctype = extracted.content_type
                    if "m3u8" not in extracted.protocol and total_size is None:
                        probed_len, probed_ctype = await probe_upstream_stream(
                            self._http,
                            extracted.url,
                            extracted.http_headers,
                        )
                        if probed_len:
                            total_size = probed_len
                        if probed_ctype:
                            ctype = probed_ctype
                    dur = duration or extracted.duration_sec
                    self.metrics["ytdlpStreams"] += 1
                    if extracted.video_id:
                        self._last_resolved_vids[track_id] = extracted.video_id
                        track["videoId"] = extracted.video_id
                    target = ResolvedTarget(
                        source="ytdlp_m4a",
                        url=extracted.url,
                        http_headers=extracted.http_headers,
                        total_size=total_size,
                        content_type=ctype,
                        suffix=extracted.suffix,
                        protocol=extracted.protocol,
                        duration_sec=dur,
                        video_id=extracted.video_id,
                        is_long_mix=self._is_long_mix(dur, total_size),
                        extract_ms=extracted.extract_ms,
                        hls_url=extracted.hls_url,
                        hls_headers=extracted.hls_headers,
                    )
                    return await self._validate_and_finalize_target(track_id, target)

        return None

    async def _validate_and_finalize_target(self, track_id: str, target: ResolvedTarget) -> ResolvedTarget:
        """Probe the tail byte on progressive googlevideo URLs (>1 MiB) and pivot to HLS on 403."""
        if "m3u8" in target.protocol:
            return target
        if not is_googlevideo_url(target.url) or not target.total_size or target.total_size <= TAIL_PROBE_MIN_BYTES:
            target.tail_verified = True
            return target

        ok, status = await probe_tail_accessible(
            self._http,
            target.url,
            target.http_headers,
            target.total_size,
        )
        if ok:
            target.tail_verified = True
            return target

        logger.warning(
            "[STREAM GUARD] Tail probe failed (HTTP %d) for %s (vid=%s, size=%d); switching to HLS fallback",
            status,
            track_id,
            target.video_id or "?",
            target.total_size,
        )
        if target.video_id:
            self.ytdlp.invalidate(f"vid:{target.video_id}")
        target.tail_verified = False
        if target.hls_url and not target.is_long_mix:
            target.protocol = "m3u8_fallback"
        return target

    def _invalidate_yt_cache(self, track_id: str, track: dict[str, Any], video_id: str | None = None) -> None:
        self.cache.remove_head(track_id)
        vid = video_id or track.get("videoId") or self._last_resolved_vids.get(track_id)
        if not vid and track_id.startswith("ext_ytv_"):
            vid = track_id.removeprefix("ext_ytv_")
        if vid:
            vid_str = str(vid)
            self.ytdlp.invalidate(f"vid:{vid_str}")
            for k in list(self.ytdlp._url_cache.keys()):
                entry = self.ytdlp._url_cache.get(k)
                if entry and entry.video_id == vid_str:
                    self.ytdlp._url_cache.pop(k, None)

    def _record_stream_error(self, track_id: str, exc: UpstreamRangeError, *, video_id: str | None = None) -> None:
        self.metrics["streamErrors"] += 1
        self.cache.remove_head(track_id)
        if video_id:
            self.ytdlp.invalidate(f"vid:{video_id}")
        logger.warning(
            "[STREAM ERROR] %s offset=%d status=%d detail=%s",
            track_id,
            exc.offset,
            exc.status_code,
            exc.detail,
        )

    async def _re_resolve_same_size(
        self,
        track_id: str,
        track: dict[str, Any],
        expected_total_size: int,
        *,
        video_id: str | None = None,
    ) -> tuple[str, dict[str, str]] | None:
        """Obtain a fresh progressive URL ONLY if it matches the exact byte size and passes tail probe."""
        self._invalidate_yt_cache(track_id, track, video_id=video_id)
        fresh = await self.resolve_stream_target(track, allow_youtube=True)
        if (
            fresh is not None
            and "m3u8" not in fresh.protocol
            and fresh.tail_verified
            and fresh.total_size == expected_total_size
        ):
            return fresh.url, fresh.http_headers
        return None

    def _representation_mismatch_response(self, track_id: str, detail: str) -> JSONResponse:
        return JSONResponse(
            status_code=502,
            content={
                "error": detail,
                "trackId": track_id,
                "representationChanged": True,
                "hint": "Full verified audio is cached; retry from byte 0.",
            },
            headers={
                "X-Cadence-Cache": "hls-warmed",
                "X-Cadence-Representation-Changed": "1",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def purge_track_and_re_resolve(self, track_id: str) -> ResolvedTarget | None:
        """Purge disk/head cache, blacklist current videoId, and force fresh re-resolution."""
        # Purge disk and head cache safely immediately
        self.cache.purge_track(track_id)

        track = await self.get_or_fetch_virtual_track(track_id)
        if not track:
            self.cache.unban_track(track_id)
            return None

        # Capture and blacklist currently bound/last resolved videoId
        current_vid = track.get("videoId") or self._last_resolved_vids.get(track_id)
        if current_vid:
            rejected = track.setdefault("rejectedVideoIds", [])
            if current_vid not in rejected:
                rejected.append(current_vid)
            track["videoId"] = None
            self.metadata.mark_dirty()

        # Evict in-memory resolver caches for this track
        artist = str(track.get("artist") or "")
        title = str(track.get("title") or "")
        for k in list(self.ytmusic._cache.keys()):
            if artist.lower() in k and title.lower() in k:
                self.ytmusic._cache.pop(k, None)
        for k in list(self.jiosaavn._cache.keys()):
            if artist.lower() in k and title.lower() in k:
                self.jiosaavn._cache.pop(k, None)
        for k in list(self.ytdlp._url_cache.keys()):
            if artist.lower() in k and title.lower() in k:
                self.ytdlp._url_cache.pop(k, None)

        # Re-resolve fresh stream target
        target = await self.resolve_stream_target(track, allow_youtube=True)
        self.cache.unban_track(track_id)
        return target

    def _on_cached_callback(self) -> None:
        protected = self.metadata.protected_track_ids(
            self.paths.audio_cache_dir,
            self.paths.head_cache_dir,
        )
        self.cache.enforce_lru_limit(protected_ids=protected)

    async def handle_stream(self, request: Request, track_id: str) -> Response:
        """Serve full audio_cache, verified head_cache stitch, bounded Range stream, or HLS fallback."""
        t0 = time.perf_counter()
        track = await self.get_or_fetch_virtual_track(track_id)
        if not track:
            raise HTTPException(status_code=404, detail=f"Track not found: {track_id}")

        title = str(track.get("title") or track_id)

        # Tier 1: Complete verified audio_cache (< 5ms)
        full_file = self.cache.find_full_track(track_id)
        if full_file is not None:
            self.metrics["audioCacheHits"] += 1
            self._record_event(
                track_id,
                title,
                "audio_cache",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                cache_status="hit",
            )
            return serve_cached_file(request, full_file)

        # Tier 1.5: Valid pre-warmed head_cache entry -> validate tail if legacy unverified googlevideo URL
        head_entry: HeadCacheEntry | None = self.cache.get_valid_head(track_id)
        if head_entry is not None:
            head_usable = True
            if (
                not head_entry.tail_verified
                and is_googlevideo_url(head_entry.upstream_url)
                and head_entry.content_length > TAIL_PROBE_MIN_BYTES
            ):
                ok, tail_status = await probe_tail_accessible(
                    self._http,
                    head_entry.upstream_url,
                    head_entry.http_headers,
                    head_entry.content_length,
                )
                if not ok:
                    logger.warning(
                        "[HEAD GUARD] Evicting poisoned/stale head_cache entry %s (tail HTTP %d)",
                        track_id,
                        tail_status,
                    )
                    self._invalidate_yt_cache(track_id, track)
                    head_usable = False

            if head_usable:
                is_long = self._is_long_mix(
                    int(track.get("duration") or 0) or None,
                    head_entry.content_length,
                )
                head_vid = str(track.get("videoId") or "") or (
                    track_id.removeprefix("ext_ytv_") if track_id.startswith("ext_ytv_") else None
                )
                try:
                    resp = await prepare_bounded_stream_response(
                        request,
                        client=self._http,
                        cache=self.cache,
                        track_id=track_id,
                        url=head_entry.upstream_url,
                        http_headers=head_entry.http_headers,
                        total_size=head_entry.content_length,
                        content_type=head_entry.content_type,
                        suffix=head_entry.suffix,
                        is_long_mix=is_long,
                        head_entry=head_entry,
                        on_cached=lambda _p: self._on_cached_callback(),
                        on_upstream_error=lambda exc: self._record_stream_error(track_id, exc, video_id=head_vid),
                        re_resolve_same_size=lambda _off, sz: self._re_resolve_same_size(
                            track_id, track, sz, video_id=head_vid
                        ),
                    )
                    self.metrics["headStitchHits"] += 1
                    self._record_event(
                        track_id,
                        title,
                        head_entry.source,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        cache_status="head-stitch",
                    )
                    return resp
                except UpstreamRangeError as exc:
                    self._record_stream_error(track_id, exc, video_id=head_vid)
                    self._invalidate_yt_cache(track_id, track, video_id=head_vid)
                    # Fall through cleanly to Tier 2/3 live resolution before any response bytes commit.

        # Tier 2/3: Live resolve across JioSaavn & in-process yt_dlp (with tail validation)
        target = await self.resolve_stream_target(track, allow_youtube=True)
        if target is None:
            self.metrics["streamErrors"] += 1
            raise HTTPException(status_code=502, detail="Unable to resolve audio stream")

        # HLS/SABR (or progressive URL that failed tail probe) -> fast parallel remux into audio_cache
        if "m3u8" in target.protocol and target.video_id:
            if target.is_long_mix:
                self.metrics["streamErrors"] += 1
                raise HTTPException(status_code=502, detail="Upstream long-mix stream rejected range requests")
            cached_path = await self._download_hls_dedup(
                track_id,
                target.video_id,
                hls_url=target.hls_url or (target.url if "m3u8" in target.protocol and target.protocol != "m3u8_fallback" else None),
                hls_headers=target.hls_headers or target.http_headers,
            )
            self.metrics["ytdlpStreams"] += 1
            self._record_event(
                track_id,
                title,
                "ytdlp_hls",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                cache_status="hls-cached",
            )
            cached_size = cached_path.stat().st_size
            if (
                not _is_byte_zero_or_full_request(request)
                and not request.headers.get("if-range")
                and target.protocol == "m3u8_fallback"
                and target.total_size
                and cached_size != target.total_size
            ):
                return self._representation_mismatch_response(
                    track_id,
                    "Upstream progressive stream rejected byte range; HLS copy cached for restart.",
                )
            return serve_cached_file(request, cached_path)

        try:
            resp = await prepare_bounded_stream_response(
                request,
                client=self._http,
                cache=self.cache,
                track_id=track_id,
                url=target.url,
                http_headers=target.http_headers,
                total_size=target.total_size,
                content_type=target.content_type,
                suffix=target.suffix,
                is_long_mix=target.is_long_mix,
                on_cached=lambda _p: self._on_cached_callback(),
                on_upstream_error=lambda exc: self._record_stream_error(track_id, exc, video_id=target.video_id),
                re_resolve_same_size=lambda _off, sz: self._re_resolve_same_size(
                    track_id, track, sz, video_id=target.video_id
                ),
            )
        except UpstreamRangeError as exc:
            self._record_stream_error(track_id, exc, video_id=target.video_id)
            self._invalidate_yt_cache(track_id, track, video_id=target.video_id)
            if target.video_id and not target.is_long_mix:
                cached_path = await self._download_hls_dedup(
                    track_id,
                    target.video_id,
                    hls_url=target.hls_url,
                    hls_headers=target.hls_headers,
                )
                self.metrics["ytdlpStreams"] += 1
                self._record_event(
                    track_id,
                    title,
                    "ytdlp_hls",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    cache_status="hls-recovered",
                )
                cached_size = cached_path.stat().st_size
                if (
                    not _is_byte_zero_or_full_request(request)
                    and not request.headers.get("if-range")
                    and target.total_size
                    and cached_size != target.total_size
                ):
                    return self._representation_mismatch_response(
                        track_id,
                        "Upstream progressive stream rejected byte range; HLS copy cached for restart.",
                    )
                return serve_cached_file(request, cached_path)
            raise HTTPException(status_code=502, detail=exc.detail) from exc

        if target.source == "jiosaavn_320k":
            self.metrics["jiosaavnStreams"] += 1
        else:
            self.metrics["ytdlpStreams"] += 1
        if target.is_long_mix:
            self.metrics["longMixBypassCount"] += 1

        self._record_event(
            track_id,
            title,
            target.source,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            cache_status="bypass-long" if target.is_long_mix else "miss-stream",
        )
        return resp

    async def _download_hls_dedup(
        self,
        track_id: str,
        video_id: str,
        *,
        hls_url: str | None = None,
        hls_headers: dict[str, str] | None = None,
    ) -> Path:
        lock = self.cache.inflight.lock_for(f"full:{track_id}")
        async with lock:
            existing = self.cache.find_full_track(track_id)
            if existing is not None:
                return existing
            stem = self.cache.temp_path_for(track_id, ".m4a").with_suffix("")
            downloaded: Path | None = None

            if not hls_url:
                cached_yt = self.ytdlp._url_cache.get(f"vid:{video_id}")
                if cached_yt and cached_yt.expires_at > time.time() and cached_yt.hls_url:
                    hls_url = cached_yt.hls_url
                    hls_headers = cached_yt.hls_headers

            if hls_url:
                try:
                    downloaded = await self.ytdlp.download_hls_fast(
                        self._http,
                        hls_url,
                        hls_headers,
                        stem,
                    )
                    logger.info("[HLS FAST] Remuxed %s (vid=%s) -> %s", track_id, video_id, downloaded.name)
                except Exception as exc:
                    logger.warning("[HLS FAST] Falling back to yt_dlp downloader for %s (vid=%s): %s", track_id, video_id, exc)
                    downloaded = None

            if downloaded is None:
                downloaded = await self.ytdlp.download_hls_fallback(video_id, stem)

            final_path = await asyncio.to_thread(
                self.cache.promote_temp_to_full, downloaded, track_id, downloaded.suffix
            )
            self._on_cached_callback()
            return final_path

    async def warm_track_head(self, track_id: str, *, head_bytes: int | None = None) -> bool:
        """Download strictly the prefix bytes into head_cache (skipping poisoned/HLS-only targets)."""
        if self.cache.find_full_track(track_id) or self.cache.get_valid_head(track_id):
            return False

        lock = self.cache.inflight.lock_for(f"head:{track_id}")
        async with lock:
            if self.cache.find_full_track(track_id) or self.cache.get_valid_head(track_id):
                return False
            track = await self.get_or_fetch_virtual_track(track_id)
            if not track:
                return False

            raw_dur = track.get("duration")
            if isinstance(raw_dur, (int, float)) and raw_dur > self.config.precache.long_track_max_seconds:
                return False

            allow_yt = not self.ytdlp.in_cooldown
            target = await self.resolve_stream_target(track, allow_youtube=allow_yt)
            if not target or target.is_long_mix or "m3u8" in target.protocol:
                return False
            if is_googlevideo_url(target.url) and not target.tail_verified:
                return False

            desired = head_bytes or self.config.precache.head_bytes
            data, total_len, ctype = await fetch_head_bytes(
                self._http,
                target.url,
                target.http_headers,
                head_bytes=desired,
            )
            resolved_total = total_len or target.total_size or len(data)
            if resolved_total <= len(data):
                # Short track fit entirely inside head slice: promote straight to full audio_cache.
                tmp_file = self.cache.temp_path_for(track_id, target.suffix)
                tmp_file.parent.mkdir(parents=True, exist_ok=True)
                tmp_file.write_bytes(data)
                await asyncio.to_thread(self.cache.promote_temp_to_full, tmp_file, track_id, target.suffix)
                self._on_cached_callback()
                return True

            self.cache.write_head(
                track_id,
                data,
                upstream_url=target.url,
                http_headers=target.http_headers,
                content_length=resolved_total,
                content_type=ctype or target.content_type,
                suffix=target.suffix,
                source=target.source,
                tail_verified=target.tail_verified,
            )
            return True

    async def cache_full_track(self, track_id: str) -> Path | None:
        """Download complete track into audio_cache via bounded Range chunks or fast HLS remux."""
        existing = self.cache.find_full_track(track_id)
        if existing is not None:
            return existing

        lock = self.cache.inflight.lock_for(f"full:{track_id}")
        async with lock:
            existing = self.cache.find_full_track(track_id)
            if existing is not None:
                return existing

            track = await self.get_or_fetch_virtual_track(track_id)
            if not track:
                return None

            target = await self.resolve_stream_target(track, allow_youtube=not self.ytdlp.in_cooldown)
            if not target or target.is_long_mix:
                return None

            if "m3u8" in target.protocol and target.video_id:
                stem = self.cache.temp_path_for(track_id, ".m4a").with_suffix("")
                dl: Path | None = None
                if target.hls_url:
                    try:
                        dl = await self.ytdlp.download_hls_fast(
                            self._http,
                            target.hls_url,
                            target.hls_headers,
                            stem,
                        )
                    except Exception as exc:
                        logger.warning("[PRECACHE HLS FAST] Falling back for %s: %s", track_id, exc)
                if dl is None:
                    dl = await self.ytdlp.download_hls_fallback(target.video_id, stem)
                final_path = await asyncio.to_thread(self.cache.promote_temp_to_full, dl, track_id, dl.suffix)
                self._on_cached_callback()
                return final_path

            total_size = target.total_size
            if not total_size:
                total_size, _ = await probe_upstream_stream(self._http, target.url, target.http_headers)
            if not total_size or total_size <= 0:
                return None

            tmp_file = self.cache.temp_path_for(track_id, target.suffix)
            tmp_file.parent.mkdir(parents=True, exist_ok=True)
            cursor = 0
            written = 0
            try:
                with open(tmp_file, "wb") as handle:
                    head_entry = self.cache.get_valid_head(track_id)
                    if (
                        head_entry
                        and head_entry.head_path.is_file()
                        and head_entry.content_length == total_size
                        and (head_entry.tail_verified or not is_googlevideo_url(head_entry.upstream_url))
                    ):
                        head_data = await asyncio.to_thread(head_entry.head_path.read_bytes)
                        handle.write(head_data)
                        cursor = len(head_data)
                        written = len(head_data)

                    while cursor < total_size:
                        end = min(cursor + DEFAULT_RANGE_CHUNK_BYTES - 1, total_size - 1)
                        hdrs = {**target.http_headers, "Range": f"bytes={cursor}-{end}"}
                        async with self._http.stream("GET", target.url, headers=hdrs, timeout=25.0) as res:
                            if res.status_code >= 400:
                                raise RuntimeError(f"HTTP {res.status_code}")
                            async for chunk in res.aiter_bytes(chunk_size=131072):
                                handle.write(chunk)
                                cursor += len(chunk)
                                written += len(chunk)
                if written == total_size:
                    final_path = await asyncio.to_thread(
                        self.cache.promote_temp_to_full, tmp_file, track_id, target.suffix
                    )
                    self._on_cached_callback()
                    return final_path
            except Exception as exc:
                logger.warning("[PRECACHE FULL ERR] %s failed progressive fetch (%s); trying HLS", track_id, exc)
                if tmp_file.exists():
                    try:
                        tmp_file.unlink()
                    except OSError:
                        pass
                if target.video_id:
                    try:
                        stem = self.cache.temp_path_for(track_id, ".m4a").with_suffix("")
                        dl = None
                        if target.hls_url:
                            try:
                                dl = await self.ytdlp.download_hls_fast(
                                    self._http,
                                    target.hls_url,
                                    target.hls_headers,
                                    stem,
                                )
                            except Exception:
                                dl = None
                        if dl is None:
                            dl = await self.ytdlp.download_hls_fallback(target.video_id, stem)
                        final_path = await asyncio.to_thread(
                            self.cache.promote_temp_to_full, dl, track_id, dl.suffix
                        )
                        self._on_cached_callback()
                        return final_path
                    except Exception as hls_exc:
                        logger.warning("[PRECACHE HLS FALLBACK ERR] %s: %s", track_id, hls_exc)
                return None

            if tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass
            return None

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "cache": self.cache.stats(),
            "metrics": dict(self.metrics),
            "ytdlp": {
                **self.ytdlp.status_snapshot(),
                "lastExtractMs": self.ytdlp.last_extract_ms,
                "inCooldown": self.ytdlp.in_cooldown,
                "cooldownRemainingSec": self.ytdlp.cooldown_remaining_sec(),
                "lastError": self.ytdlp.last_error,
            },
            "recentStreams": list(self.recent_events),
        }
