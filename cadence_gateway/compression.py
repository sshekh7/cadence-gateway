"""Compresses text responses, such as song lists, and leaves media alone."""

from __future__ import annotations

from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

_TEXT_AREAS = ("/rest/", "/api/")
# Already compressed, or read by byte position, or sent a piece at a time.
_MEDIA = ("stream", "/download", "/getcoverart", "/getavatar", "/cover")


class TextCompression:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.compressed = GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path") or "").lower().removesuffix(".view")
        is_text = scope["type"] == "http" and path.startswith(_TEXT_AREAS) and not path.endswith(_MEDIA)
        if is_text and not any(name == b"range" for name, _ in scope["headers"]):
            await self.compressed(scope, receive, send)
        else:
            await self.app(scope, receive, send)
