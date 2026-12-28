"""Transparent async HTTP reverse proxy for upstream Navidrome."""

from __future__ import annotations

import json
import logging
from typing import Any

from urllib.parse import urlparse

import httpx
from fastapi import Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from cadence_gateway.streaming.flac_labels import HeaderRelabeler, starts_flac
from cadence_gateway.subsonic.responses import subsonic_response

logger = logging.getLogger(__name__)


def get_public_base_url(request: Request) -> str:
    """Resolve the client-facing scheme + host (supporting Tailscale/reverse-proxy headers)."""
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    scheme = fwd_proto or request.url.scheme or "http"
    host = fwd_host or request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}".rstrip("/")


def rewrite_upstream_url_text(text: str, upstream_base: str, public_base: str) -> str:
    """Replace internal Navidrome origin URLs (e.g. http://127.0.0.1:4534) with the public gateway origin."""
    if not text or not public_base:
        return text
    parsed = urlparse(upstream_base)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    candidates = {
        upstream_base.rstrip("/"),
        f"{parsed.scheme}://127.0.0.1:{port}",
        f"{parsed.scheme}://localhost:{port}",
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
    }
    out = text
    for old in candidates:
        if old and old in out:
            out = out.replace(old, public_base)
    return out


def rewrite_upstream_urls_in_obj(obj: Any, upstream_base: str, public_base: str) -> Any:
    """Recursively rewrite internal Navidrome URLs inside parsed JSON dicts/lists."""
    if isinstance(obj, str):
        return rewrite_upstream_url_text(obj, upstream_base, public_base)
    if isinstance(obj, list):
        return [rewrite_upstream_urls_in_obj(item, upstream_base, public_base) for item in obj]
    if isinstance(obj, dict):
        return {k: rewrite_upstream_urls_in_obj(v, upstream_base, public_base) for k, v in obj.items()}
    return obj

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

_SKIP_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | frozenset(
    {
        "date",
        "server",
        "content-encoding",
        "access-control-allow-origin",
        "access-control-allow-credentials",
        "access-control-allow-methods",
        "access-control-allow-headers",
        "access-control-expose-headers",
    }
)

_EXPOSE_HEADERS = (
    "Content-Length, Content-Range, Accept-Ranges, Content-Type, ETag, "
    "X-Content-Duration, X-Total-Count, X-Cadence-Cache"
)


class NavidromeProxy:
    """Pooled async HTTP client forwarding Subsonic/HTTP calls to Navidrome."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        # Generous read idle timeout without whole-body cutoff; connect fails fast if Navidrome is down.
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=60.0, write=30.0, pool=10.0),
            follow_redirects=False,
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _build_upstream_url(self, path_and_query: str) -> str:
        rel = path_and_query if path_and_query.startswith("/") else f"/{path_and_query}"
        return f"{self.base_url}{rel}"

    def _filtered_request_headers(self, request: Request) -> dict[str, str]:
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() != "accept-encoding"
        }
        # Avoid compressed upstream payloads mismatching forwarded Content-Length/Range offsets.
        headers["accept-encoding"] = "identity"
        public_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
        public_proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
        if public_host:
            headers.setdefault("x-forwarded-host", public_host)
            headers.setdefault("x-forwarded-proto", public_proto)
        return headers

    def _filtered_response_headers(self, upstream_headers: httpx.Headers) -> dict[str, str]:
        headers = {
            k: v
            for k, v in upstream_headers.items()
            if k.lower() not in _SKIP_RESPONSE_HEADERS
        }
        headers["Access-Control-Allow-Origin"] = "*"
        headers["Access-Control-Expose-Headers"] = _EXPOSE_HEADERS
        return headers

    async def forward(self, request: Request) -> Response:
        """Stream an incoming FastAPI request directly to Navidrome and back."""
        path_with_query = request.url.path
        if request.url.query:
            path_with_query = f"{path_with_query}?{request.url.query}"

        url = self._build_upstream_url(path_with_query)
        req_headers = self._filtered_request_headers(request)
        body = await request.body() if request.method not in ("GET", "HEAD", "OPTIONS") else None

        try:
            upstream_req = self._client.build_request(
                method=request.method,
                url=url,
                headers=req_headers,
                content=body,
            )
            upstream_res = await self._client.send(upstream_req, stream=True)
        except httpx.RequestError as exc:
            logger.warning("[PROXY] Upstream Navidrome error for %s: %s", path_with_query, exc)
            fmt = request.query_params.get("f")
            if request.url.path.startswith("/rest/"):
                return subsonic_response(
                    fmt=fmt,
                    callback=request.query_params.get("callback"),
                    status="failed",
                    error={"code": 0, "message": "Navidrome upstream unavailable"},
                    status_code=502,
                )
            return Response(content="Navidrome upstream error", status_code=502)

        resp_headers = self._filtered_response_headers(upstream_res.headers)
        ctype = (upstream_res.headers.get("content-type") or "").lower()
        if request.url.path.startswith("/rest/") and (
            "application/json" in ctype or "text/xml" in ctype or "application/xml" in ctype
        ):
            raw_bytes = await upstream_res.aread()
            await upstream_res.aclose()
            public_base = get_public_base_url(request)
            rewritten = rewrite_upstream_url_text(
                raw_bytes.decode("utf-8", errors="replace"),
                self.base_url,
                public_base,
            ).encode("utf-8")
            resp_headers = {k: v for k, v in resp_headers.items() if k.lower() != "content-length"}
            return Response(
                content=rewritten,
                status_code=upstream_res.status_code,
                headers=resp_headers,
                media_type=upstream_res.headers.get("content-type"),
            )

        body_stream = upstream_res.aiter_raw()
        if starts_flac(
            request.url.path, upstream_res.status_code, ctype, upstream_res.headers.get("content-range") or ""
        ):
            header = HeaderRelabeler(request.headers.get("user-agent") or "")
            body_stream = (header.feed(chunk) async for chunk in upstream_res.aiter_raw())

        return StreamingResponse(
            body_stream,
            status_code=upstream_res.status_code,
            headers=resp_headers,
            media_type=upstream_res.headers.get("content-type"),
            background=BackgroundTask(upstream_res.aclose),
        )

    async def query_raw(
        self,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, str]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes] | None:
        """Fetch raw response bytes from Navidrome, or None if unreachable."""
        url = self._build_upstream_url(path)
        req_headers = {"accept-encoding": "identity"}
        if headers:
            for k, v in headers.items():
                if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() != "accept-encoding":
                    req_headers[k] = v
        try:
            res = await self._client.get(url, params=params, headers=req_headers, timeout=10.0)
            return res.status_code, res.content
        except httpx.RequestError as exc:
            logger.debug("[PROXY] query_raw failed for %s: %s", path, exc)
            return None

    async def query_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, str]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Query a Navidrome endpoint expecting JSON, returning parsed dict or None."""
        raw = await self.query_raw(path, params=params, headers=headers)
        if not raw:
            return None
        _, body = raw
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    async def is_reachable(self) -> bool:
        """Lightweight reachability check for status endpoints and diagnostics."""
        raw = await self.query_raw("/rest/ping.view", params={"f": "json", "v": "1.16.1", "c": "CadenceProbe"})
        return raw is not None and raw[0] < 500
