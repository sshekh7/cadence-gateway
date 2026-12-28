"""Streamed FLAC files hide what slows browsers down, whatever size pieces they arrive in."""

from __future__ import annotations

import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from cadence_gateway.streaming.flac_labels import HeaderRelabeler
from cadence_gateway.subsonic.proxy import NavidromeProxy


def _block(kind: int, body: bytes, *, last: bool = False) -> bytes:
    return bytes([kind | (0x80 if last else 0)]) + len(body).to_bytes(3, "big") + body


def _flac(kind: int) -> bytes:
    pictures = _block(kind, b"\x06" * 5000) + _block(4, b"\x86" * 40) + _block(kind, b"b" * 300, last=True)
    return b"fLaC" + _block(0, b"\x10" * 34) + pictures + b"\xff\xf8" + b"\x06" * 9000


def test_pictures_become_padding_in_any_size_of_piece() -> None:
    for size in (1, 3, 41, 4096, 100_000):
        header, stored = HeaderRelabeler(), _flac(6)
        assert b"".join(header.feed(stored[i : i + size]) for i in range(0, len(stored), size)) == _flac(1)
    assert HeaderRelabeler().feed(b"ID3\x06\x06\x06\x06") == b"ID3\x06\x06\x06\x06"


def test_seek_tables_are_hidden_from_chrome_only() -> None:
    def file(table: int) -> bytes:
        return b"fLaC" + _block(0, b"\x10" * 34) + _block(table, b"\0" * 36) + _block(4, b"t" * 9, last=True) + b"\xff\xf8"

    assert HeaderRelabeler("Mozilla/5.0 Chrome/140.0 Safari/537.36").feed(file(3)) == file(1)
    assert HeaderRelabeler("Mozilla/5.0 Version/26.0 Safari/605.1.15").feed(file(3)) == file(3)


def test_only_streams_from_the_start_are_changed() -> None:
    def navidrome(request: httpx.Request) -> httpx.Response:
        body = _flac(6)
        start = int((request.headers.get("range") or "bytes=0-")[6:].split("-")[0])
        headers = {"content-type": "audio/flac", "content-range": f"bytes {start}-{len(body) - 1}/{len(body)}"}
        return httpx.Response(206 if "range" in request.headers else 200, stream=httpx.ByteStream(body[start:]), headers=headers)

    proxy = NavidromeProxy("http://navidrome.test")
    proxy._client = httpx.AsyncClient(transport=httpx.MockTransport(navidrome))
    app = FastAPI()

    @app.get("/rest/{endpoint}")
    async def forward(request: Request):  # noqa: ANN202
        return await proxy.forward(request)

    client = TestClient(app)
    assert client.get("/rest/stream.view").content == _flac(1)
    assert client.get("/rest/stream", headers={"Range": "bytes=0-"}).content == _flac(1)
    assert client.get("/rest/stream", headers={"Range": "bytes=6000-"}).content == _flac(6)[6000:]
    assert client.get("/rest/download.view").content == _flac(6)
