"""Verification suite for the yt_turbo plugin and the gateway plugin host.

All tests are offline-safe: no YouTube, no Navidrome, no network required.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.config import GatewayConfig, RuntimePaths
from cadence_gateway.plugins import discover_plugin_dirs, load_plugins, plugin_names

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "yt_turbo"


def _import_plugin_modules():
    """Import the plugin package through the gateway plugin host."""
    from cadence_gateway.plugins import _import_plugin_module

    return _import_plugin_module(PLUGIN_DIR)


# ----------------------------------------------------------------- host tests


def test_discover_plugin_dirs_finds_yt_turbo(tmp_path: Path) -> None:
    dirs = discover_plugin_dirs(tmp_path)
    assert PLUGIN_DIR.resolve() in [d.resolve() for d in dirs]


def _all_route_paths(app: FastAPI) -> set[str]:
    """Collect every route path, including routers attached via include_router."""
    paths: set[str] = set()

    def walk(router: Any) -> None:
        for route in getattr(router, "routes", []):
            path = getattr(route, "path", None)
            if path:
                paths.add(path)
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner)

    walk(app.router)
    return paths


def test_load_plugins_registers_turbo_router(tmp_path: Path) -> None:
    app = FastAPI()
    paths = RuntimePaths(tmp_path)
    config = GatewayConfig()
    loaded = load_plugins(app, paths, config)
    assert [entry.name for entry in loaded] == ["yt_turbo"]
    assert plugin_names(app) == ["yt_turbo"]
    routes = _all_route_paths(app)
    assert "/api/turbo/resolve" in routes
    assert "/api/turbo/stream" in routes
    assert "/api/turbo/status" in routes
    assert "/api/turbo/warm" in routes


def test_health_reports_plugins(tmp_path: Path) -> None:
    app = create_app(tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        body = client.get("/health").json()
    assert "yt_turbo" in body["plugins"]


# ------------------------------------------------------------- quality ladder


def _audio_item(url: str, mime: str, bitrate: int | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"url": url, "mimeType": mime}
    if bitrate is not None:
        item["bitrate"] = bitrate
    return item


def test_quality_ladder_prefers_flac_then_opus_by_bitrate() -> None:
    mod = _import_plugin_modules()
    streams = [
        _audio_item("https://x/aac.m4a", 'audio/mp4; codecs="mp4a.40.2"', 128000),
        _audio_item("https://x/opus_low.webm", 'audio/webm; codecs="opus"', 96000),
        _audio_item("https://x/opus_high.webm", 'audio/webm; codecs="opus"', 256000),
        _audio_item("https://x/flac.flac", 'audio/mp4; codecs="flac"', 1411000),
    ]
    best = mod.innertube.pick_best_audio_stream(streams)
    assert best is not None
    assert best.container == "flac"
    assert best.quality_label == "hires_flac"

    without_flac = mod.innertube.pick_best_audio_stream(streams, allow_hires=False)
    assert without_flac is not None
    assert without_flac.container == "flac"  # still allowed when not excluded

    strict = mod.innertube.pick_best_audio_stream(
        [s for s in streams if "flac" not in s["url"]], allow_hires=False
    )
    assert strict is not None
    assert strict.container == "opus"
    assert strict.bitrate_kbps == 256


def test_cookie_header_parsing(tmp_path: Path) -> None:
    mod = _import_plugin_modules()
    cookies = tmp_path / "cookies.txt"
    future = int(time.time()) + 86400
    expired = int(time.time()) - 100
    cookies.write_text(
        "\n".join(
            [
                "# Netscape HTTP Cookie File",
                f".youtube.com\tTRUE\t/\tTRUE\t{future}\tSID\tabc123",
                f".youtube.com\tTRUE\t/\tTRUE\t{expired}\tGONE\tzzz",
                f".example.com\tTRUE\t/\tTRUE\t{future}\tOTHER\tskip",
                "",
            ]
        ),
        encoding="utf-8",
    )
    header = mod.innertube.load_cookie_header(cookies)
    assert header == "SID=abc123"
    assert mod.innertube.load_cookie_header(None) is None


def test_youtube_video_id_extraction() -> None:
    mod = _import_plugin_modules()
    assert mod.turbo._youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert mod.turbo._youtube_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert mod.turbo._youtube_video_id("https://music.youtube.com/watch?v=abc12345678") == "abc12345678"
    assert mod.turbo._youtube_video_id("https://example.com/watch?v=x") is None


# --------------------------------------------------------------- resolver flow


class _FakeStream:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, http: Any, video_id: str, **kw: Any) -> Any:
        self.calls += 1
        mod = _import_plugin_modules()
        return mod.innertube.InnerTubeResult(
            video_id=video_id,
            title="Fake Song",
            artist="Fake Artist",
            duration_sec=200,
            stream=mod.innertube.InnerTubeStream(
                url="https://cache.example.com/fake.flac",
                container="flac",
                quality_label="hires_flac",
                bitrate_kbps=1411,
                approx_size_bytes=1024,
                audio_quality_field="HIFI",
            ),
            client_used="WEB_REMIX",
        )


async def test_resolver_caches_innertube_hit(tmp_path: Path) -> None:
    mod = _import_plugin_modules()
    fake = _FakeStream()
    monkeypatch_target = f"{mod.__name__}.innertube.fetch_player_stream"

    import sys

    real = sys.modules[mod.innertube.__name__].fetch_player_stream
    sys.modules[mod.innertube.__name__].fetch_player_stream = fake

    try:
        resolver = mod.TurboResolver(RuntimePaths(tmp_path), GatewayConfig())
        first = await resolver.resolve(url="https://music.youtube.com/watch?v=fakeid00001")
        assert first is not None
        assert first.source == "innertube"
        assert first.quality == "hires_flac"
        assert fake.calls == 1

        second = await resolver.resolve(url="https://music.youtube.com/watch?v=fakeid00001")
        assert second is not None
        assert fake.calls == 1  # served from resolver cache
        assert resolver.metrics["cacheHits"] == 1
        await resolver.close()
    finally:
        sys.modules[mod.innertube.__name__].fetch_player_stream = real


def test_status_endpoint_offline(tmp_path: Path) -> None:
    app = FastAPI()
    mod = _import_plugin_modules()
    from cadence_gateway.plugins import PluginContext

    ctx = PluginContext(app=app, paths=RuntimePaths(tmp_path), config=GatewayConfig(), plugin_dir=PLUGIN_DIR)
    mod.register(ctx)
    client = TestClient(app)
    body = client.get("/api/turbo/status").json()
    assert body["plugin"] == "yt_turbo"
    assert "ytdlpVersion" in body
    assert body["metrics"]["resolutions"] == 0


def test_resolve_requires_params(tmp_path: Path) -> None:
    app = FastAPI()
    mod = _import_plugin_modules()
    from cadence_gateway.plugins import PluginContext

    ctx = PluginContext(app=app, paths=RuntimePaths(tmp_path), config=GatewayConfig(), plugin_dir=PLUGIN_DIR)
    mod.register(ctx)
    client = TestClient(app)
    res = client.get("/api/turbo/resolve")
    assert res.status_code == 400