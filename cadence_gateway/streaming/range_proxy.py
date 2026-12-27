"""Bounded HTTP Range streamer with head_cache stitching, pre-commit upstream checks, and tee-to-disk caching."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable

import httpx
from fastapi import Request, Response
from fastapi.responses import StreamingResponse

from cadence_gateway.streaming.cache import (
    AudioCacheManager,
    HeadCacheEntry,
    _if_range_matches,
    parse_byte_range,
)

logger = logging.getLogger(__name__)

# 3 MiB slices defeat YouTube's ~30 KB/s open-stream throttle while enabling instant random seeks.
DEFAULT_RANGE_CHUNK_BYTES = 3 * 1024 * 1024
# YouTube's PO-token-less 403 cliff consistently triggers around ~1.07 MiB; verify tail past 1 MiB.
TAIL_PROBE_MIN_BYTES = 1024 * 1024
_CR_TOTAL_RE = re.compile(r"/(\d+)$")
_UPSTREAM_TIMEOUT = httpx.Timeout(connect=6.0, read=25.0, write=10.0, pool=10.0)


class UpstreamRangeError(Exception):
    """Raised when an upstream CDN rejects or drops a bounded Range request."""

    def __init__(self, status_code: int, offset: int, detail: str = "") -> None:
        super().__init__(detail or f"Upstream HTTP {status_code} at byte {offset}")
        self.status_code = status_code
        self.offset = offset
        self.detail = detail or f"Upstream HTTP {status_code}"


def is_googlevideo_url(url: str) -> bool:
    return "googlevideo.com" in (url or "").lower()


def _stream_etag(safe_track_id: str, total_size: int) -> str:
    return f'"{safe_track_id}-{total_size}"'


def _total_from_headers(headers: httpx.Headers) -> int | None:
    content_range = headers.get("content-range") or ""
    match = _CR_TOTAL_RE.search(content_range.strip())
    if match:
        return int(match.group(1))
    cl = headers.get("content-length")
    if cl and cl.isdigit():
        return int(cl)
    return None


async def probe_upstream_stream(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
) -> tuple[int | None, str | None]:
    """Probe exact byte size and content-type using a 1-byte Range request (no open GET throttle)."""
    probe_headers = {**headers, "Range": "bytes=0-0"}
    try:
        async with client.stream("GET", url, headers=probe_headers, timeout=8.0) as res:
            if res.status_code >= 400:
                return None, None
            total = _total_from_headers(res.headers)
            ctype = res.headers.get("content-type")
            return total, ctype
    except httpx.RequestError as exc:
        logger.debug("[RANGE PROBE] failed for %s: %s", url[:64], exc)
        return None, None


async def probe_tail_accessible(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    total_size: int | None,
) -> tuple[bool, int]:
    """Verify the final byte of a googlevideo stream (>1 MiB) is readable (defeats ~1.07 MiB 403 cliff)."""
    if not total_size or total_size <= TAIL_PROBE_MIN_BYTES or not is_googlevideo_url(url):
        return True, 206
    last_byte = total_size - 1
    probe_headers = {**headers, "Range": f"bytes={last_byte}-{last_byte}"}
    try:
        async with client.stream("GET", url, headers=probe_headers, timeout=6.0) as res:
            ok = res.status_code in (200, 206)
            return ok, res.status_code
    except httpx.RequestError as exc:
        logger.debug("[TAIL PROBE] failed for %s: %s", url[:64], exc)
        return False, 0


async def fetch_head_bytes(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    head_bytes: int = 512 * 1024,
) -> tuple[bytes, int | None, str | None]:
    """Download strictly the first head_bytes slice for album pre-warming."""
    end_byte = max(1, head_bytes) - 1
    req_headers = {**headers, "Range": f"bytes=0-{end_byte}"}
    async with client.stream("GET", url, headers=req_headers, timeout=12.0) as res:
        if res.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"Head fetch returned HTTP {res.status_code}",
                request=res.request,
                response=res,
            )
        total = _total_from_headers(res.headers)
        ctype = res.headers.get("content-type")
        buf = bytearray()
        async for chunk in res.aiter_bytes(chunk_size=65536):
            buf.extend(chunk)
            if len(buf) >= head_bytes:
                break
        return bytes(buf[:head_bytes]), total, ctype


async def _read_file_slice(path: Path, offset: int, size: int) -> bytes:
    def _do() -> bytes:
        with open(path, "rb") as handle:
            handle.seek(offset)
            return handle.read(size)

    return await asyncio.to_thread(_do)


async def _open_upstream_slice(
    client: httpx.AsyncClient,
    url: str,
    http_headers: dict[str, str],
    start: int,
    end: int,
) -> tuple[httpx.Response | None, int]:
    """Open an upstream Range stream; raise UpstreamRangeError before response headers commit."""
    req_hdrs = {**http_headers, "Range": f"bytes={start}-{end}"}
    last_err: UpstreamRangeError | None = None
    for attempt in range(2):
        try:
            req = client.build_request("GET", url, headers=req_hdrs, timeout=_UPSTREAM_TIMEOUT)
            res = await client.send(req, stream=True)
        except httpx.RequestError as exc:
            last_err = UpstreamRangeError(502, start, f"Upstream request error: {exc}")
            if attempt == 0:
                await asyncio.sleep(0.15)
                continue
            raise last_err from exc

        if res.status_code == 416:
            await res.aclose()
            return None, 416

        if res.status_code >= 400:
            status = res.status_code
            await res.aclose()
            # 403/404/410 are deterministic on poisoned/expired CDN URLs; fail fast for recovery.
            if status in (401, 403, 404, 410):
                raise UpstreamRangeError(status, start, f"Upstream HTTP {status}")
            last_err = UpstreamRangeError(status, start, f"Upstream HTTP {status}")
            if attempt == 0:
                await asyncio.sleep(0.15)
                continue
            raise last_err

        return res, res.status_code

    assert last_err is not None
    raise last_err


async def prepare_bounded_stream_response(
    request: Request,
    *,
    client: httpx.AsyncClient,
    cache: AudioCacheManager,
    track_id: str,
    url: str,
    http_headers: dict[str, str],
    total_size: int | None,
    content_type: str,
    suffix: str,
    is_long_mix: bool,
    head_entry: HeadCacheEntry | None = None,
    chunk_bytes: int = DEFAULT_RANGE_CHUNK_BYTES,
    on_cached: Callable[[Path], None] | None = None,
    on_upstream_error: Callable[[UpstreamRangeError], None] | None = None,
    re_resolve_same_size: Callable[[int, int], Awaitable[tuple[str, dict[str, str]] | None]] | None = None,
) -> Response:
    """Validate upstream Range availability BEFORE committing headers, then stream bounded slices."""
    range_header = request.headers.get("range")
    safe_id = cache.safe_track_id(track_id)

    if total_size and total_size > 0:
        etag = _stream_etag(safe_id, total_size)
        if range_header and not _if_range_matches(request.headers.get("if-range"), etag):
            byte_range = None
        else:
            byte_range = parse_byte_range(range_header, total_size)
        if byte_range is not None:
            req_start, req_end = byte_range
            status_code = 206
        else:
            req_start, req_end = 0, total_size - 1
            status_code = 200
        resp_headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(req_end - req_start + 1),
            "ETag": etag,
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Type, ETag, X-Cadence-Cache",
            "X-Cadence-Cache": "head-stitch" if head_entry and req_start < head_entry.head_bytes else "range-stream",
        }
        if status_code == 206:
            resp_headers["Content-Range"] = f"bytes {req_start}-{req_end}/{total_size}"
    else:
        req_start = 0
        req_end = None
        status_code = 200
        if range_header and range_header.startswith("bytes="):
            part = range_header[6:].split(",", 1)[0].strip()
            s_part, _, e_part = part.partition("-")
            if s_part.isdigit():
                req_start = int(s_part)
                status_code = 206
            if e_part.isdigit():
                req_end = int(e_part)
        resp_headers = {
            "Accept-Ranges": "bytes",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Type, ETag, X-Cadence-Cache",
            "X-Cadence-Cache": "range-stream",
        }

    # Only cache complete sequential tracks starting at byte 0 under the long-mix threshold.
    should_tee = (
        not is_long_mix
        and total_size is not None
        and total_size > 0
        and req_start == 0
        and req_end == total_size - 1
        and cache.find_full_track(track_id) is None
    )

    if request.method == "HEAD":
        return Response(status_code=status_code, headers=resp_headers, media_type=content_type)

    # Pre-commit check: whenever the request starts past head_cache (or there is no head_cache),
    # open the first upstream slice BEFORE returning StreamingResponse so errors yield a real HTTP
    # status (or trigger clean recovery in StreamEngine) instead of a dropped 206 with 0 bytes.
    initial_res: httpx.Response | None = None
    initial_slice_end: int | None = None
    initial_got_eof = False
    need_immediate_upstream = head_entry is None or req_start >= head_entry.head_bytes
    if need_immediate_upstream:
        initial_slice_end = (
            min(req_start + chunk_bytes - 1, req_end)
            if req_end is not None
            else req_start + chunk_bytes - 1
        )
        initial_res, up_status = await _open_upstream_slice(
            client, url, http_headers, req_start, initial_slice_end
        )
        if up_status == 416:
            initial_got_eof = True

    async def _body_generator() -> AsyncIterator[bytes]:
        nonlocal initial_res, initial_got_eof
        cursor = req_start
        bytes_written = 0
        tmp_path: Path | None = cache.temp_path_for(track_id, suffix) if should_tee else None
        tmp_handle = None
        active_url = url
        active_headers = http_headers
        recovered_once = False
        pending_res = initial_res
        pending_eof = initial_got_eof
        initial_res = None

        try:
            if tmp_path is not None:
                cache.ensure_dirs()
                tmp_handle = open(tmp_path, "wb")

            # Step A: Instant bytes from head_cache when cursor falls inside pre-warmed prefix.
            if head_entry is not None and cursor < head_entry.head_bytes:
                head_limit = min(head_entry.head_bytes - 1, req_end) if req_end is not None else head_entry.head_bytes - 1
                while cursor <= head_limit:
                    read_len = min(256 * 1024, head_limit - cursor + 1)
                    data = await _read_file_slice(head_entry.head_path, cursor, read_len)
                    if not data:
                        break
                    cursor += len(data)
                    if tmp_handle is not None:
                        tmp_handle.write(data)
                        bytes_written += len(data)
                    yield data

            # Step B: Bounded Range chunks from upstream CDN (supports arbitrary seek offsets).
            while req_end is None or cursor <= req_end:
                if pending_eof:
                    break
                slice_end = (
                    min(cursor + chunk_bytes - 1, req_end)
                    if req_end is not None
                    else cursor + chunk_bytes - 1
                )

                upstream_res: httpx.Response | None = None
                if pending_res is not None:
                    upstream_res = pending_res
                    pending_res = None
                else:
                    try:
                        upstream_res, up_status = await _open_upstream_slice(
                            client, active_url, active_headers, cursor, slice_end
                        )
                        if up_status == 416:
                            break
                    except UpstreamRangeError as exc:
                        logger.warning(
                            "[RANGE MID-STREAM ERR] %s at %d-%d: HTTP %d (%s)",
                            track_id,
                            cursor,
                            slice_end,
                            exc.status_code,
                            exc.detail,
                        )
                        if on_upstream_error is not None:
                            on_upstream_error(exc)
                        if not recovered_once and re_resolve_same_size is not None and total_size:
                            recovered_once = True
                            fresh = await re_resolve_same_size(cursor, total_size)
                            if fresh is not None:
                                active_url, active_headers = fresh
                                continue
                        return

                assert upstream_res is not None
                received_in_slice = 0
                got_eof = False
                slice_start = cursor
                try:
                    if upstream_res.status_code == 200 and cursor > 0:
                        # Rare upstream ignored Range; skip cleanly to cursor.
                        to_skip = cursor
                        async for chunk in upstream_res.aiter_bytes(chunk_size=131072):
                            if to_skip >= len(chunk):
                                to_skip -= len(chunk)
                                continue
                            piece = chunk[to_skip:] if to_skip > 0 else chunk
                            to_skip = 0
                            if req_end is not None and cursor + len(piece) - 1 > req_end:
                                piece = piece[: req_end - cursor + 1]
                            if piece:
                                cursor += len(piece)
                                received_in_slice += len(piece)
                                if tmp_handle is not None:
                                    tmp_handle.write(piece)
                                    bytes_written += len(piece)
                                yield piece
                            if req_end is not None and cursor > req_end:
                                break
                        got_eof = True
                    else:
                        async for chunk in upstream_res.aiter_bytes(chunk_size=131072):
                            if not chunk:
                                continue
                            if req_end is not None and cursor + len(chunk) - 1 > req_end:
                                chunk = chunk[: req_end - cursor + 1]
                            cursor += len(chunk)
                            received_in_slice += len(chunk)
                            if tmp_handle is not None:
                                tmp_handle.write(chunk)
                                bytes_written += len(chunk)
                            yield chunk
                            if req_end is not None and cursor > req_end:
                                break
                except httpx.RequestError as exc:
                    err = UpstreamRangeError(502, cursor, f"Upstream read interrupted: {exc}")
                    logger.warning("[RANGE READ DROP] %s at %d: %s", track_id, cursor, exc)
                    if on_upstream_error is not None:
                        on_upstream_error(err)
                    if not recovered_once and re_resolve_same_size is not None and total_size:
                        recovered_once = True
                        fresh = await re_resolve_same_size(cursor, total_size)
                        if fresh is not None:
                            active_url, active_headers = fresh
                            continue
                    return
                finally:
                    await upstream_res.aclose()

                if got_eof or received_in_slice == 0:
                    break
                if received_in_slice < (slice_end - slice_start + 1) and req_end is None:
                    # Short slice without explicit Content-Length indicates natural EOF.
                    break
        finally:
            if pending_res is not None:
                with contextlib.suppress(Exception):
                    await pending_res.aclose()
            if initial_res is not None:
                with contextlib.suppress(Exception):
                    await initial_res.aclose()
            if tmp_handle is not None:
                tmp_handle.close()
            if tmp_path is not None and tmp_path.exists():
                if total_size and bytes_written == total_size:
                    final_path = await asyncio.to_thread(
                        cache.promote_temp_to_full, tmp_path, track_id, suffix
                    )
                    if on_cached is not None:
                        on_cached(final_path)
                else:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

    return StreamingResponse(
        _body_generator(),
        status_code=status_code,
        media_type=content_type,
        headers=resp_headers,
    )
