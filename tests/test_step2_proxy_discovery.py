"""Tests for 30-day metadata pruning, OpenSubsonic system routes, Navidrome proxy, and Bonjour."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import respx
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.discovery import bonjour as bonjour_mod
from cadence_gateway.store.atomic import atomic_write_json
from cadence_gateway.store.metadata import MetadataStore


def test_metadata_30_day_cleanup_preserves_protected_entries(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio_cache"
    head_dir = tmp_path / "head_cache"
    audio_dir.mkdir()
    head_dir.mkdir()
    (audio_dir / "ext_dz_cached.mp3").write_bytes(b"audio")
    (head_dir / "ext_ytv_head.head").write_bytes(b"head")

    now_ms = 1_800_000_000_000
    old_ms = now_ms - (31 * 86_400_000)
    recent_ms = now_ms - (5 * 86_400_000)

    payload = {
        "tracks": {
            "ext_dz_old_unseen": {"id": "ext_dz_old_unseen", "albumId": "ext_al_old", "artistId": "ar_old", "lastSeenAt": old_ms},
            "ext_dz_recent": {"id": "ext_dz_recent", "albumId": "ext_al_recent", "artistId": "ar_recent", "lastSeenAt": recent_ms},
            "ext_dz_starred": {"id": "ext_dz_starred", "albumId": "ext_al_star", "artistId": "ar_star", "lastSeenAt": old_ms},
            "ext_dz_playlist": {"id": "ext_dz_playlist", "albumId": "ext_al_pl", "artistId": "ar_pl", "lastSeenAt": old_ms},
            "ext_dz_cached": {"id": "ext_dz_cached", "lastSeenAt": old_ms},
            "ext_ytv_head": {"id": "ext_ytv_head", "lastSeenAt": old_ms},
            "ext_dz_legacy": {"id": "ext_dz_legacy"},
        },
        "albums": {
            "ext_al_old": {"id": "ext_al_old", "artistId": "ar_old", "lastSeenAt": old_ms},
            "ext_al_recent": {"id": "ext_al_recent", "artistId": "ar_recent", "lastSeenAt": recent_ms},
            "ext_al_star": {"id": "ext_al_star", "artistId": "ar_star", "lastSeenAt": old_ms},
            "ext_al_pl": {"id": "ext_al_pl", "artistId": "ar_pl", "lastSeenAt": old_ms},
        },
        "artists": {
            "ar_old": {"id": "ar_old", "lastSeenAt": old_ms},
            "ar_recent": {"id": "ar_recent", "lastSeenAt": recent_ms},
            "ar_star": {"id": "ar_star", "lastSeenAt": old_ms},
            "ar_pl": {"id": "ar_pl", "lastSeenAt": old_ms},
        },
        "starred": {"ext_dz_starred": old_ms},
        "playlists": {},
        "userPlaylistTracks": {"user_pl_1": ["ext_dz_playlist"]},
    }
    meta_path = tmp_path / "virtual_metadata.json"
    atomic_write_json(meta_path, payload)

    store = MetadataStore(meta_path)
    store.load()
    stats = store.prune_expired(
        ttl_days=30,
        audio_cache_dir=audio_dir,
        head_cache_dir=head_dir,
        now_ms=now_ms,
    )

    assert stats == {"tracks": 1, "albums": 1, "artists": 1}
    assert "ext_dz_old_unseen" not in store.tracks
    assert "ext_al_old" not in store.albums
    assert "ar_old" not in store.artists
    # Protected and recent entries stay intact; legacy entry receives initial grace timestamp.
    for kept in ("ext_dz_recent", "ext_dz_starred", "ext_dz_playlist", "ext_dz_cached", "ext_ytv_head", "ext_dz_legacy"):
        assert kept in store.tracks
    assert store.tracks["ext_dz_legacy"]["lastSeenAt"] == now_ms


def test_unauthenticated_ping_returns_cadence_identity_json_and_xml(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        res_json = client.get("/rest/ping.view?f=json&v=1.16.1&c=Cadence")
        assert res_json.status_code == 200
        inner = res_json.json()["subsonic-response"]
        assert inner["status"] == "failed"
        assert inner["type"] == "cadence-backend"
        assert inner["serverVersion"] == "1.0.0"
        assert inner["openSubsonic"] is True
        assert inner["error"]["code"] == 10

        res_xml = client.get("/rest/ping?v=1.16.1&c=Cadence")
        assert res_xml.status_code == 200
        root = ET.fromstring(res_xml.content)
        assert root.attrib["status"] == "failed"
        assert root.attrib["type"] == "cadence-backend"
        assert root.attrib["serverVersion"] == "1.0.0"
        assert root.attrib["openSubsonic"] == "true"


@respx.mock
def test_authenticated_ping_rewrites_navidrome_identity_and_proxies_rest(tmp_path: Path) -> None:
    respx.get("http://127.0.0.1:4534/rest/ping.view").mock(
        return_value=httpx.Response(
            200,
            json={
                "subsonic-response": {
                    "status": "ok",
                    "version": "1.16.1",
                    "type": "navidrome",
                    "serverVersion": "0.64.2",
                    "openSubsonic": True,
                }
            },
        )
    )
    respx.get("http://127.0.0.1:4534/rest/getMusicFolders.view").mock(
        return_value=httpx.Response(
            200,
            json={
                "subsonic-response": {
                    "status": "ok",
                    "version": "1.16.1",
                    "musicFolders": {"musicFolder": [{"id": 1, "name": "Music"}]},
                }
            },
        )
    )

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        ping_res = client.get("/rest/ping.view?u=admin&p=test&v=1.16.1&c=Cadence&f=json")
        assert ping_res.status_code == 200
        inner = ping_res.json()["subsonic-response"]
        assert inner["status"] == "ok"
        assert inner["type"] == "cadence-backend"
        assert inner["serverVersion"] == "1.0.0"

        folders_res = client.get("/rest/getMusicFolders.view?u=admin&f=json")
        assert folders_res.status_code == 200
        assert folders_res.json()["subsonic-response"]["musicFolders"]["musicFolder"][0]["name"] == "Music"

        status_res = client.get("/api/cadence/status")
        assert status_res.status_code == 200
        assert status_res.json()["navidromeReachable"] is True


@respx.mock
def test_play_queue_mixed_tracks_scrobble_and_502_fallback(tmp_path: Path) -> None:
    meta_path = tmp_path / "virtual_metadata.json"
    atomic_write_json(
        meta_path,
        {
            "tracks": {
                "ext_ytv_abc": {"id": "ext_ytv_abc", "title": "Virtual Song", "artist": "YT"},
            },
            "albums": {},
            "artists": {},
            "starred": {},
            "playlists": {},
            "userPlaylistTracks": {},
        },
    )

    respx.get("http://127.0.0.1:4534/rest/getSong.view").mock(
        return_value=httpx.Response(
            200,
            json={"subsonic-response": {"status": "ok", "song": {"id": "local-1", "title": "Local FLAC"}}},
        )
    )
    respx.get("http://127.0.0.1:4534/rest/getArtists.view").mock(side_effect=httpx.ConnectError("down"))

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        save_res = client.post(
            "/rest/savePlayQueue.view",
            data={"u": "admin", "f": "json", "current": "local-1", "position": "42000", "id": ["local-1", "ext_ytv_abc"]},
        )
        assert save_res.status_code == 200

        get_res = client.get("/rest/getPlayQueue.view?u=admin&f=json")
        assert get_res.status_code == 200
        pq = get_res.json()["subsonic-response"]["playQueue"]
        assert pq["current"] == "local-1"
        assert pq["position"] == 42000
        assert [s["id"] for s in pq["entry"]] == ["local-1", "ext_ytv_abc"]

        assert app.state.runtime.play_queue.infer_next_tracks(current_track_id="local-1", username="admin") == ["ext_ytv_abc"]

        scrobble_ext = client.get("/rest/scrobble.view?u=admin&id=ext_ytv_abc&f=json")
        assert scrobble_ext.status_code == 200
        assert "lastSeenAt" in app.state.runtime.metadata.tracks["ext_ytv_abc"]

        ext_res = client.get("/rest/getOpenSubsonicExtensions.view?u=admin&f=json")
        assert ext_res.status_code == 200
        ext_names = {e["name"] for e in ext_res.json()["subsonic-response"]["openSubsonicExtensions"]}
        assert {"songLyrics", "formPost", "transcodeOffset"} <= ext_names

        down_res = client.get("/rest/getArtists.view?u=admin&f=json")
        assert down_res.status_code == 502
        assert down_res.json()["subsonic-response"]["error"]["code"] == 0


async def test_bonjour_advertiser_registers_subsonic_and_cadence_services(monkeypatch) -> None:
    registered = []
    closed = []

    class FakeAsyncZeroconf:
        async def async_register_service(self, info) -> None:
            registered.append(info)

        async def async_unregister_service(self, info) -> None:
            return None

        async def async_close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(bonjour_mod, "AsyncZeroconf", FakeAsyncZeroconf)
    monkeypatch.setattr(bonjour_mod, "get_lan_ipv4_addresses", lambda: [b"\xc0\xa8\x01\x5a"])

    advertiser = bonjour_mod.BonjourAdvertiser(4533, enabled=True)
    await advertiser.start()
    assert advertiser.status()["active"] is True
    assert {info.type for info in registered} == {"_subsonic._tcp.local.", "_cadence._tcp.local."}
    sub_props = {
        k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else str(v)
        for k, v in registered[0].properties.items()
    }
    assert sub_props["path"] == "/rest"
    assert sub_props["scheme"] == "http"
    assert sub_props["name"] == "cadence-backend"

    await advertiser.stop()
    assert closed == [True]
    assert advertiser.status()["active"] is False
