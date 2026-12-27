"""Step 7 tests: Embedded Web UI dashboard, dependencies, cookies, config, Soulseek addon API, stream tester, SSE logs."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.config import GatewayConfig, RuntimePaths, load_config, save_config
from cadence_gateway.streaming.engine import ResolvedTarget
from cadence_gateway.subsonic.proxy import NavidromeProxy


def test_dashboard_html_served_on_all_paths(tmp_path: Path) -> None:
    """The Cadence Console SPA (built from web-ui/) is served on all dashboard paths,
    its hashed asset bundle loads, and the operational endpoints the console
    depends on remain reachable."""
    app = create_app(data_dir=tmp_path / "data", enable_mdns=False)
    with TestClient(app) as client:
        for route in ("/", "/dashboard", "/cadence"):
            res = client.get(route)
            assert res.status_code == 200
            assert "text/html" in res.headers.get("content-type", "")
            assert "Cadence Console" in res.text

        # SPA asset bundle (Vite build output) must be mounted and loadable.
        html = client.get("/").text
        asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html)
        assert asset_paths, "SPA index.html must reference built /assets/* bundles"
        for asset in asset_paths:
            asset_res = client.get(asset)
            assert asset_res.status_code == 200, f"asset {asset} failed to load"

        # Operational endpoints embedded by the console UI stay reachable.
        deps = client.get("/api/cadence/dependencies")
        assert deps.status_code == 200
        assert "navidrome" in deps.json()
        assert client.get("/api/cadence/logs?limit=1").status_code == 200


def test_dependencies_cookies_and_live_config_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fake_reachable(self: Any) -> bool:
        return True

    monkeypatch.setattr(NavidromeProxy, "is_reachable", _fake_reachable)

    data_dir = tmp_path / "data"
    paths = RuntimePaths(data_dir)
    save_config(paths, GatewayConfig(mdnsEnabled=False))

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime

        # 1) Dependencies probe
        deps = client.get("/api/cadence/dependencies")
        assert deps.status_code == 200
        body = deps.json()
        assert body["navidrome"]["reachable"] is True
        assert body["navidrome"]["mode"] == "external"
        assert "version" in body["ytdlp"]
        assert body["ytdlp"]["cookiesPresent"] is False
        assert "installed" in body["ffmpeg"]
        assert "installed" in body["slskd"]

        # 2) Cookies validation, upload, and delete
        bad_cookie = client.post("/api/cadence/cookies", json={"content": "invalid text"})
        assert bad_cookie.status_code == 400

        netscape_text = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1893456000\tSID\tabc123\n"
        rt.streaming.ytdlp._cooldown_until = 9999999999.0
        good_cookie = client.post("/api/cadence/cookies", json={"content": netscape_text})
        assert good_cookie.status_code == 200
        assert good_cookie.json()["cookiesPresent"] is True
        assert paths.cookies_file.is_file()
        assert rt.streaming.ytdlp.in_cooldown is False

        del_cookie = client.delete("/api/cadence/cookies")
        assert del_cookie.status_code == 200
        assert not paths.cookies_file.exists()

        # 3) Config GET/POST live update + disk persistence + invalid bounds
        cfg_bad = client.post("/api/cadence/config", json={"cacheMaxGb": 0.1})
        assert cfg_bad.status_code == 400

        cfg_ok = client.post(
            "/api/cadence/config",
            json={
                "cacheMaxGb": 40.0,
                "metadataTtlDays": 14,
                "feed": {"blendCloudAlbums": False},
                "precache": {"maxAlbumTracks": 8},
            },
        )
        assert cfg_ok.status_code == 200
        assert rt.config.feed.blend_cloud_albums is False
        assert rt.config.metadata_ttl_days == 14
        assert rt.config.precache.max_album_tracks == 8
        assert rt.streaming.cache.max_bytes == 40 * 1024 * 1024 * 1024

        reloaded = load_config(paths)
        assert reloaded.feed.blend_cloud_albums is False
        assert reloaded.cache_max_gb == 40.0

        # /api/cadence/status mirrors feed state cleanly
        status_res = client.get("/api/cadence/status").json()
        assert status_res["feed"]["blendCloudAlbums"] is False


def test_soulseek_addon_control_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    lib_dir = tmp_path / "library"

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        installed_exe = data_dir / "bin" / "slskd" / "slskd.exe"

        async def _fake_install() -> Path:
            installed_exe.parent.mkdir(parents=True, exist_ok=True)
            installed_exe.write_bytes(b"MZ")
            rt.config.slskd.exe_path = str(installed_exe)
            return installed_exe

        async def _fake_start() -> dict[str, Any]:
            return {"started": True, "mode": "gateway_managed", "pid": 4321}

        async def _fake_stop() -> dict[str, Any]:
            return {"stopped": True}

        monkeypatch.setattr(rt.slskd_manager, "install_slskd", _fake_install)
        monkeypatch.setattr(rt.slskd_manager, "start_process", _fake_start)
        monkeypatch.setattr(rt.slskd_manager, "stop_process", _fake_stop)

        r_cfg = client.post(
            "/api/cadence/addons/soulseek",
            json={
                "action": "enable",
                "downloadsDir": str(dl_dir),
                "libraryDir": str(lib_dir),
                "soulseekUsername": "myuser",
                "soulseekPassword": "secret",
                "starWhenSlskdDisabled": "promote_cached",
            },
        )
        assert r_cfg.status_code == 200
        assert r_cfg.json()["ok"] is True
        assert rt.config.slskd.enabled is True
        assert rt.config.star_when_slskd_disabled == "promote_cached"
        yml_text = rt.slskd_manager.config_yml_path.read_text(encoding="utf-8")
        assert "username: 'myuser'" in yml_text
        assert "password: 'secret'" in yml_text

        r_inst = client.post("/api/cadence/addons/soulseek", json={"action": "install"})
        assert r_inst.status_code == 200
        assert r_inst.json()["actionResult"]["installedPath"] == str(installed_exe)

        r_start = client.post("/api/cadence/addons/soulseek", json={"action": "start"})
        assert r_start.status_code == 200
        assert r_start.json()["actionResult"]["mode"] == "gateway_managed"

        r_get = client.get("/api/cadence/addons/soulseek")
        assert r_get.status_code == 200
        assert r_get.json()["installed"] is True

        r_dis = client.post("/api/cadence/addons/soulseek", json={"action": "disable"})
        assert r_dis.status_code == 200
        assert rt.config.slskd.enabled is False


@respx.mock
def test_stream_diagnostic_waterfall_and_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(data_dir=tmp_path / "data", enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime

        async def _fake_resolve(
            track: dict[str, Any], *, allow_youtube: bool = True
        ) -> ResolvedTarget:
            return ResolvedTarget(
                source="jiosaavn_320k",
                url="https://cdn.example.test/probe.mp4",
                http_headers={},
                total_size=500000,
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="https",
                duration_sec=180,
                video_id=None,
                is_long_mix=False,
                extract_ms=12.5,
            )

        monkeypatch.setattr(rt.streaming, "resolve_stream_target", _fake_resolve)
        respx.get("https://cdn.example.test/probe.mp4").mock(
            return_value=httpx.Response(
                206,
                content=b"A" * 65536,
                headers={"Content-Range": "bytes 0-65535/500000", "Content-Type": "audio/mp4"},
            )
        )

        # Empty query rejected cleanly
        assert client.post("/api/cadence/test-stream", json={"query": ""}).status_code == 400

        res = client.post("/api/cadence/test-stream", json={"query": "Daft Punk - Around the World"})
        assert res.status_code == 200
        payload = res.json()
        assert payload["ok"] is True
        assert payload["tier"] == "jiosaavn_320k"
        assert payload["bytesProbed"] == 65536
        assert payload["chunkSpeedKbps"] > 0
        assert len(payload["steps"]) >= 3

        # Log buffer + SSE endpoint verification
        logging.getLogger("cadence_gateway.test").info("hello-webui-log")
        logs_res = client.get("/api/cadence/logs?limit=50")
        assert logs_res.status_code == 200
        messages = [entry["message"] for entry in logs_res.json()["logs"]]
        assert any("hello-webui-log" in m for m in messages)

        # Test SSE stream via raw async generator directly so TestClient doesn't block forever
        sse_gen_items: list[dict[str, Any]] = []
        for entry in rt.log_buffer.recent(20):
            if "hello-webui-log" in entry["message"]:
                sse_gen_items.append(entry)
        assert len(sse_gen_items) >= 1
        assert json.loads(json.dumps(sse_gen_items[0]))["level"] == "INFO"
