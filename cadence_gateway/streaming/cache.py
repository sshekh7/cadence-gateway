"""Audio disk cache (full verified tracks) and separate head cache (pre-warmed starts)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from cadence_gateway.store.atomic import atomic_write_bytes, atomic_write_json

AUDIO_EXTS = (".m4a", ".mp3", ".mp4", ".opus", ".flac", ".ogg", ".webm")

MIME_BY_EXT: dict[str, str] = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".opus": "audio/ogg; codecs=opus",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
}

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def parse_byte_range(range_header: str | None, total_size: int) -> tuple[int, int] | None:
    """Parse an HTTP Range header against known total_size.

    Returns (start, end) inclusive, or None if no Range header is present.
    Raises HTTPException(416) on malformed or unsatisfiable byte ranges.
    """
    if not range_header:
        return None

    spec = range_header.strip().split(",", 1)[0].strip()
    match = _RANGE_RE.match(spec)
    if not match or total_size <= 0:
        raise HTTPException(
            status_code=416,
            headers={"Content-Range": f"bytes */{max(total_size, 0)}"},
        )

    start_s, end_s = match.groups()
    if not start_s and not end_s:
        raise HTTPException(status_code=416, headers={"Content-Range": f"bytes */{total_size}"})

    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            raise HTTPException(status_code=416, headers={"Content-Range": f"bytes */{total_size}"})
        start = max(0, total_size - suffix)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else total_size - 1
        end = min(end, total_size - 1)

    if start >= total_size or start > end:
        raise HTTPException(status_code=416, headers={"Content-Range": f"bytes */{total_size}"})
    return start, end


async def _iter_file_slice(path: Path, start: int, length: int, chunk_size: int = 256 * 1024) -> AsyncIterator[bytes]:
    """Stream a bounded slice from disk off the event loop cleanly."""
    remaining = length
    offset = start
    while remaining > 0:
        to_read = min(chunk_size, remaining)

        def _read_block(pos: int, size: int) -> bytes:
            with open(path, "rb") as handle:
                handle.seek(pos)
                return handle.read(size)

        data = await asyncio.to_thread(_read_block, offset, to_read)
        if not data:
            break
        offset += len(data)
        remaining -= len(data)
        yield data


def _file_etag(file_path: Path, file_size: int) -> str:
    """Compute a stable strong ETag unaffected by LRU os.utime() touches."""
    return f'"{file_path.name}-{file_size}"'


def _if_range_matches(if_range: str | None, etag: str) -> bool:
    """Return True if no If-Range header is sent or it matches the representation ETag."""
    if not if_range:
        return True
    token = if_range.strip()
    if not token:
        return True
    if token.startswith("W/"):
        return False
    return token == etag


def serve_cached_file(request: Request, file_path: Path, content_type: str | None = None) -> Response:
    """Serve a complete cached audio file with HTTP 200/206 Range, HEAD, ETag, and If-Range support."""
    file_size = file_path.stat().st_size
    mime = content_type or MIME_BY_EXT.get(file_path.suffix.lower(), "application/octet-stream")
    etag = _file_etag(file_path, file_size)
    range_header = request.headers.get("range")
    if range_header and not _if_range_matches(request.headers.get("if-range"), etag):
        byte_range = None
    else:
        byte_range = parse_byte_range(range_header, file_size)

    try:
        now = time.time()
        os.utime(file_path, (now, now))
    except OSError:
        pass

    base_headers = {
        "Accept-Ranges": "bytes",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Type, ETag, X-Cadence-Cache",
        "ETag": etag,
        "X-Cadence-Cache": "audio-hit",
    }

    if byte_range is not None:
        start, end = byte_range
        length = end - start + 1
        headers = {
            **base_headers,
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(length),
        }
        if request.method == "HEAD":
            return Response(status_code=206, media_type=mime, headers=headers)
        return StreamingResponse(
            _iter_file_slice(file_path, start, length),
            status_code=206,
            media_type=mime,
            headers=headers,
        )

    headers = {**base_headers, "Content-Length": str(file_size)}
    if request.method == "HEAD":
        return Response(status_code=200, media_type=mime, headers=headers)
    return StreamingResponse(
        _iter_file_slice(file_path, 0, file_size),
        status_code=200,
        media_type=mime,
        headers=headers,
    )


@dataclass
class HeadCacheEntry:
    """Validated pre-warmed audio prefix residing strictly outside audio_cache."""

    track_id: str
    head_path: Path
    head_bytes: int
    upstream_url: str
    http_headers: dict[str, str]
    content_length: int
    content_type: str
    suffix: str
    source: str
    expires_at: float
    tail_verified: bool = False


class InflightRegistry:
    """Deduplicates concurrent background/streaming tasks per track ID."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock


class AudioCacheManager:
    """Manages audio_cache (complete verified files) and head_cache (song prefixes)."""

    def __init__(
        self,
        audio_cache_dir: Path,
        head_cache_dir: Path,
        tmp_dir: Path,
        *,
        max_gb: float = 25.0,
    ) -> None:
        self.audio_cache_dir = audio_cache_dir
        self.head_cache_dir = head_cache_dir
        self.tmp_dir = tmp_dir
        self.max_gb = max_gb
        self.inflight = InflightRegistry()
        self._pending_deletes: set[Path] = set()
        self._banned_track_ids: set[str] = set()

    def ensure_dirs(self) -> None:
        self.audio_cache_dir.mkdir(parents=True, exist_ok=True)
        self.head_cache_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def safe_track_id(track_id: str) -> str:
        return re.sub(r"[^a-zA-Z0-9._-]", "_", track_id)

    def find_full_track(self, track_id: str) -> Path | None:
        """Return path in audio_cache ONLY if a complete verified audio file exists and is not banned."""
        if track_id in self._banned_track_ids:
            return None
        safe_id = self.safe_track_id(track_id)
        for ext in AUDIO_EXTS:
            candidate = self.audio_cache_dir / f"{safe_id}{ext}"
            if candidate in self._pending_deletes:
                continue
            try:
                if candidate.is_file() and candidate.stat().st_size > 0:
                    return candidate
            except OSError:
                continue
        return None

    def purge_track(self, track_id: str) -> bool:
        """Purge full audio_cache and head_cache files safely with Windows file lock handling."""
        self._banned_track_ids.add(track_id)
        self.remove_head(track_id)

        safe_id = self.safe_track_id(track_id)
        for ext in AUDIO_EXTS:
            candidate = self.audio_cache_dir / f"{safe_id}{ext}"
            if not candidate.exists():
                continue
            try:
                candidate.unlink()
            except PermissionError:
                # File is actively open by streaming player on Windows: rename to stale and queue
                stale = candidate.with_name(f"{candidate.stem}.stale_{int(time.time() * 1000)}{candidate.suffix}")
                try:
                    candidate.rename(stale)
                    self._pending_deletes.add(stale)
                except Exception:
                    self._pending_deletes.add(candidate)
            except Exception:
                pass
        return True

    def unban_track(self, track_id: str) -> None:
        """Clear ban on track_id once a new verified target has been resolved."""
        self._banned_track_ids.discard(track_id)

    def cleanup_pending_deletes(self) -> int:
        """Attempt to delete stale files that were previously locked by Windows media handles."""
        cleaned = 0
        for p in list(self._pending_deletes):
            try:
                if p.exists():
                    p.unlink()
                self._pending_deletes.discard(p)
                cleaned += 1
            except OSError:
                pass
        return cleaned

    def temp_path_for(self, track_id: str, suffix: str = ".m4a") -> Path:
        safe_id = self.safe_track_id(track_id)
        ext = suffix if suffix.startswith(".") else f".{suffix}"
        return self.tmp_dir / f"{safe_id}.{os.getpid()}.{int(time.time() * 1000)}{ext}"

    def promote_temp_to_full(self, tmp_file: Path, track_id: str, suffix: str) -> Path:
        """Atomically promote a verified complete temp download into audio_cache."""
        self.ensure_dirs()
        safe_id = self.safe_track_id(track_id)
        ext = suffix if suffix.startswith(".") else f".{suffix}"
        dest = self.audio_cache_dir / f"{safe_id}{ext}"
        for attempt in range(4):
            try:
                os.replace(tmp_file, dest)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.02 * (attempt + 1))
        self.remove_head(track_id)
        return dest

    def _head_paths(self, track_id: str) -> tuple[Path, Path]:
        safe_id = self.safe_track_id(track_id)
        return (
            self.head_cache_dir / f"{safe_id}.head",
            self.head_cache_dir / f"{safe_id}.meta.json",
        )

    def write_head(
        self,
        track_id: str,
        head_data: bytes,
        *,
        upstream_url: str,
        http_headers: dict[str, str],
        content_length: int,
        content_type: str,
        suffix: str,
        source: str,
        ttl_seconds: int = 1800,
        tail_verified: bool = False,
    ) -> HeadCacheEntry:
        """Store pre-warmed audio prefix strictly in head_cache (never audio_cache)."""
        self.ensure_dirs()
        head_path, meta_path = self._head_paths(track_id)
        expires_at = time.time() + ttl_seconds
        meta_payload = {
            "trackId": track_id,
            "headBytes": len(head_data),
            "upstreamUrl": upstream_url,
            "httpHeaders": http_headers,
            "contentLength": content_length,
            "contentType": content_type,
            "suffix": suffix,
            "source": source,
            "expiresAt": expires_at,
            "tailVerified": bool(tail_verified),
        }
        atomic_write_bytes(head_path, head_data)
        atomic_write_json(meta_path, meta_payload, indent=None)
        return HeadCacheEntry(
            track_id=track_id,
            head_path=head_path,
            head_bytes=len(head_data),
            upstream_url=upstream_url,
            http_headers=http_headers,
            content_length=content_length,
            content_type=content_type,
            suffix=suffix,
            source=source,
            expires_at=expires_at,
            tail_verified=bool(tail_verified),
        )

    def get_valid_head(self, track_id: str, *, now: float | None = None) -> HeadCacheEntry | None:
        """Return unexpired head_cache entry, or remove stale fragments and return None."""
        head_path, meta_path = self._head_paths(track_id)
        if not head_path.is_file() or not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            actual_size = head_path.stat().st_size
        except (OSError, json.JSONDecodeError):
            self.remove_head(track_id)
            return None

        current_time = now if now is not None else time.time()
        expires_at = float(meta.get("expiresAt") or 0)
        total_len = int(meta.get("contentLength") or 0)
        if actual_size <= 0 or total_len <= actual_size or expires_at <= current_time:
            self.remove_head(track_id)
            return None

        return HeadCacheEntry(
            track_id=track_id,
            head_path=head_path,
            head_bytes=actual_size,
            upstream_url=str(meta["upstreamUrl"]),
            http_headers=dict(meta.get("httpHeaders") or {}),
            content_length=total_len,
            content_type=str(meta.get("contentType") or "audio/mp4"),
            suffix=str(meta.get("suffix") or ".m4a"),
            source=str(meta.get("source") or "unknown"),
            expires_at=expires_at,
            tail_verified=bool(meta.get("tailVerified", False)),
        )

    def remove_head(self, track_id: str) -> None:
        head_path, meta_path = self._head_paths(track_id)
        for path in (head_path, meta_path):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass

    def enforce_lru_limit(self, protected_ids: set[str] | None = None) -> dict[str, int]:
        """Evict oldest unstarred audio_cache files when total size exceeds cacheMaxGb."""
        if self.max_gb <= 0 or not self.audio_cache_dir.is_dir():
            return {"evictedFiles": 0, "evictedBytes": 0}

        max_bytes = int(self.max_gb * 1024 * 1024 * 1024)
        protected = protected_ids or set()

        entries: list[tuple[float, int, str, Path]] = []
        total_bytes = 0
        for child in self.audio_cache_dir.iterdir():
            if not child.is_file() or child.name.startswith("."):
                continue
            try:
                st = child.stat()
            except OSError:
                continue
            total_bytes += st.st_size
            stem = child.stem
            entries.append((st.st_mtime, st.st_size, stem, child))

        if total_bytes <= max_bytes:
            return {"evictedFiles": 0, "evictedBytes": 0}

        entries.sort(key=lambda item: item[0])
        evicted_files = 0
        evicted_bytes = 0
        for _, size, stem, path in entries:
            if total_bytes <= max_bytes:
                break
            if stem in protected:
                continue
            try:
                path.unlink()
                total_bytes -= size
                evicted_files += 1
                evicted_bytes += size
            except OSError:
                continue

        return {"evictedFiles": evicted_files, "evictedBytes": evicted_bytes}

    def stats(self) -> dict[str, Any]:
        """Compute counts and disk footprint separately for audio_cache and head_cache."""
        audio_count = 0
        audio_bytes = 0
        if self.audio_cache_dir.is_dir():
            for child in self.audio_cache_dir.iterdir():
                if child.is_file() and child.suffix.lower() in AUDIO_EXTS:
                    audio_count += 1
                    try:
                        audio_bytes += child.stat().st_size
                    except OSError:
                        pass

        head_count = 0
        head_bytes = 0
        if self.head_cache_dir.is_dir():
            for child in self.head_cache_dir.iterdir():
                if child.is_file() and child.suffix == ".head":
                    head_count += 1
                    try:
                        head_bytes += child.stat().st_size
                    except OSError:
                        pass

        return {
            "audioFiles": audio_count,
            "audioBytes": audio_bytes,
            "audioMB": round(audio_bytes / (1024 * 1024), 2),
            "headFiles": head_count,
            "headBytes": head_bytes,
            "headMB": round(head_bytes / (1024 * 1024), 2),
            "maxGb": self.max_gb,
        }
