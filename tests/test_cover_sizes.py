"""Covers arrive at the size asked for, one download serves every size, and lists are compressed."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient
from PIL import Image

from cadence_gateway.catalog.artwork import ArtworkProxy, fit_cover
from cadence_gateway.compression import TextCompression


def _cover(size: int, *, fmt: str = "JPEG", mode: str = "RGB") -> bytes:
    out = io.BytesIO()
    Image.effect_noise((size, size), 80).convert(mode).save(out, format=fmt)
    return out.getvalue()


def _width(data: bytes) -> int:
    return Image.open(io.BytesIO(data)).width


def _proxy(folder: Path, cover: bytes, requests: list[str]) -> ArtworkProxy:
    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, content=cover, headers={"content-type": "image/jpeg"})

    metadata = SimpleNamespace(cover_url_map={"ext_cov_1": "https://covers.test/1.jpg"}, tracks={}, albums={}, playlists={}, artists={})
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return ArtworkProxy(folder, client, SimpleNamespace(), metadata)  # type: ignore[arg-type]


async def test_one_download_serves_every_size(tmp_path: Path) -> None:
    requests: list[str] = []
    cover = _cover(1000)
    proxy = _proxy(tmp_path, cover, requests)
    for size in (160, 320, 160):
        data, mime = await proxy.get_cover_bytes("ext_cov_1", size=size) or (b"", "")
        assert (_width(data), mime) == (size, "image/jpeg")
        assert len(data) < len(cover) / 4
    assert (await proxy.get_cover_bytes("ext_cov_1") or (b"", ""))[0] == cover
    assert len(requests) == 1


async def test_full_size_copies_from_older_versions_are_shrunk(tmp_path: Path) -> None:
    requests: list[str] = []
    proxy = _proxy(tmp_path, b"", requests)
    stored = proxy._cache_path("ext_cov_1_160")
    stored.write_bytes(_cover(1000))
    data, _ = await proxy.get_cover_bytes("ext_cov_1", size=160) or (b"", "")
    assert _width(data) == 160
    assert _width(stored.read_bytes()) == 160
    assert not requests


def test_covers_that_fit_or_cannot_be_read_are_left_alone() -> None:
    small = _cover(100)
    assert fit_cover(small, 160) is small
    assert fit_cover(b"not an image", 160) == b"not an image"
    assert Image.open(io.BytesIO(fit_cover(_cover(400, fmt="PNG", mode="RGBA"), 160))).mode == "RGBA"


def test_lists_are_compressed_and_media_is_not() -> None:
    app = FastAPI()
    app.add_middleware(TextCompression)

    @app.get("/rest/getAlbum.view")
    def album() -> JSONResponse:
        return JSONResponse({"song": ["same words"] * 500})

    @app.get("/rest/stream.view")
    def stream() -> Response:
        return Response(b"\0" * 9000, media_type="audio/flac")

    client = TestClient(app)
    assert client.get("/rest/getAlbum.view").headers["content-encoding"] == "gzip"
    media = client.get("/rest/stream.view")
    assert "content-encoding" not in media.headers
    assert media.headers["content-length"] == "9000"
