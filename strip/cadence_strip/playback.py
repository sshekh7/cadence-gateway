"""Passing a song's audio on to Cadence Server, with seeking (HTTP Range).

YouTube slows a long open-ended download to a crawl, so its audio is fetched in 2 MiB slices, the way the gateway
did (3 MiB there); JioSaavn's CDN is fetched in one go. Either way the player sees one file with a known length.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

import httpx
from fastapi.responses import Response, StreamingResponse

logger = logging.getLogger(__name__)

SLICE = 2 * 1024 * 1024
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
_TOTAL = re.compile(r"/(\d+)$")
_EXPIRED = (401, 403, 410)


@dataclass
class Source:
    url: str
    headers: dict[str, str]
    content_type: str = "audio/mp4"
    sliced: bool = False
    name: str = ""


Refresh = Callable[[], Awaitable[Source]]


def parse_range(header: str) -> tuple[int, int | None] | None:
    """(start, end or None) for "bytes=start-end"; None for no header or one this doesn't handle (suffix ranges
    and multiple ranges are answered as the whole file)."""
    m = _RANGE.match((header or "").strip())
    if not m or not m.group(1):
        return None
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else None
    if end is not None and end < start:
        return None
    return start, end


async def _get(client: httpx.AsyncClient, src: Source, start: int, end: int | None) -> httpx.Response:
    span = f"bytes={start}-{'' if end is None else end}"
    req = client.build_request("GET", src.url, headers={**src.headers, "Range": span}, timeout=httpx.Timeout(10.0, read=30.0))
    return await client.send(req, stream=True)


async def serve(
    client: httpx.AsyncClient, src: Source, *, range_header: str, method: str, refresh: Refresh | None = None
) -> Response | None:
    """The audio, or None when the source refused it (so the caller can try another)."""
    wanted = parse_range(range_header)
    start = wanted[0] if wanted else 0
    ask_end = wanted[1] if wanted else None
    first_end = start if method == "HEAD" else (start + SLICE - 1 if src.sliced else ask_end)
    if src.sliced and ask_end is not None and first_end is not None:
        first_end = min(first_end, ask_end)

    upstream = await _get(client, src, start, first_end)
    if upstream.status_code in _EXPIRED and refresh is not None:
        await upstream.aclose()
        src = await refresh()
        upstream = await _get(client, src, start, first_end)
    if upstream.status_code == 416:
        await upstream.aclose()
        return Response(status_code=416, headers={"Accept-Ranges": "bytes"})
    if upstream.status_code not in (200, 206):
        logger.info("[play] %s answered HTTP %s", src.name, upstream.status_code)
        await upstream.aclose()
        return None

    total_match = _TOTAL.search(upstream.headers.get("content-range") or "")
    if total_match:
        total = int(total_match.group(1))
    elif upstream.status_code == 200 and upstream.headers.get("content-length"):
        total = int(upstream.headers["content-length"])
        start = 0  # The source ignored the range: it is sending the whole file.
    else:
        await upstream.aclose()
        return None
    if start >= total:
        await upstream.aclose()
        return Response(status_code=416, headers={"Accept-Ranges": "bytes", "Content-Range": f"bytes */{total}"})
    end = total - 1 if ask_end is None else min(ask_end, total - 1)

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1), "Cache-Control": "no-store"}
    status = 200
    if wanted is not None:
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    if method == "HEAD":
        await upstream.aclose()
        return Response(status_code=status, headers=headers, media_type=src.content_type)

    async def body() -> AsyncIterator[bytes]:
        nonlocal src
        sent = start
        current: httpx.Response | None = upstream
        try:
            while sent <= end:
                if current is None:
                    stop = min(sent + SLICE - 1, end) if src.sliced else end
                    current = await _get(client, src, sent, stop)
                    if current.status_code in _EXPIRED and refresh is not None:
                        await current.aclose()
                        src = await refresh()
                        current = await _get(client, src, sent, stop)
                    if current.status_code not in (200, 206):
                        logger.info("[play] %s stopped at byte %d (HTTP %s)", src.name, sent, current.status_code)
                        return
                async for chunk in current.aiter_bytes():
                    chunk = chunk[: end - sent + 1]
                    if chunk:
                        sent += len(chunk)
                        yield chunk
                    if sent > end:
                        break
                await current.aclose()
                current = None
                if not src.sliced:
                    return
        except httpx.HTTPError as exc:
            logger.info("[play] %s dropped at byte %d: %s", src.name, sent, exc)
        finally:
            if current is not None:
                await current.aclose()

    return StreamingResponse(body(), status_code=status, headers=headers, media_type=src.content_type)
