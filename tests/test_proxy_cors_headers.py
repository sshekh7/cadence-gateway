"""Tests preventing duplicate CORS/Date/Server headers on proxied Subsonic endpoints."""

from __future__ import annotations

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.subsonic.proxy import NavidromeProxy


def test_filtered_response_headers_dedups_cors_and_strips_server_managed() -> None:
    proxy = NavidromeProxy("http://127.0.0.1:4534")
    upstream_headers = httpx.Headers(
        [
            ("access-control-allow-origin", "*"),
            ("access-control-expose-headers", "X-Nd-Authorization"),
            ("date", "Thu, 24 Dec 2026 18:40:46 GMT"),
            ("server", "navidrome"),
            ("content-encoding", "gzip"),
            ("transfer-encoding", "chunked"),
            ("content-type", "application/json"),
            ("accept-ranges", "bytes"),
            ("content-range", "bytes 0-99/500"),
            ("content-length", "100"),
        ]
    )

    filtered = proxy._filtered_response_headers(upstream_headers)
    lower_keys = [k.lower() for k in filtered.keys()]

    assert lower_keys.count("access-control-allow-origin") == 1
    assert lower_keys.count("access-control-expose-headers") == 1
    assert "date" not in lower_keys
    assert "server" not in lower_keys
    assert "content-encoding" not in lower_keys
    assert "transfer-encoding" not in lower_keys
    assert filtered["Access-Control-Allow-Origin"] == "*"
    assert "Content-Range" in filtered["Access-Control-Expose-Headers"]
    assert "Accept-Ranges" in filtered["Access-Control-Expose-Headers"]
    assert "Content-Length" in filtered["Access-Control-Expose-Headers"]
    assert filtered["accept-ranges"] == "bytes"
    assert filtered["content-range"] == "bytes 0-99/500"
    assert filtered["content-length"] == "100"


def test_options_preflight_on_rest_skips_auth_and_returns_single_cors(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        res = client.options(
            "/rest/getGenres.view?f=json",
            headers={
                "Origin": "https://player.cadencehifi.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert res.status_code == 204
        assert res.headers.get_list("access-control-allow-origin") == ["*"]
        assert "GET" in (res.headers.get("access-control-allow-methods") or "")
