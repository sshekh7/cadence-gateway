"""Tests for Desktop Console Blueprint Micro-Step 2: Management Console REST APIs.

Covers every new /api/cadence/* route: pairing, history, sessions, taste overview,
taste tracks/artists listings + action endpoints (200 and 400/404 cases),
similarity cache inspect/invalidate, cache stats, and the YTM sync probe.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.web import routes as web_routes


def _track(tid: str, artist: str, title: str, *, genre: str = "Electronic", year: int = 2022, duration: int = 210) -> dict:
    return {
        "id": tid,
        "title": title,
        "artist": artist,
        "album": f"{title} EP",
        "genre": genre,
        "year": year,
        "duration": duration,
    }


@pytest.fixture()
def client(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "data", enable_mdns=False)
    with TestClient(app) as c:
        yield c


def _seed_listening(rt: Any) -> None:
    """Create a small realistic listening history: skip, complete, 31-min gap, replay."""
    t_a = _track("ext_dz_m1", "Artist One", "Song One")
    t_b = _track("ext_dz_m2", "Artist Two", "Song Two")
    t_c = _track("ext_dz_m3", "Artist Three", "Song Three")
    rt.taste.on_scrobble("ext_dz_m1", submission=False, client_key="ios", track_meta=t_a, now_epoch=1000.0)
    rt.taste.on_scrobble("ext_dz_m2", submission=False, client_key="ios", track_meta=t_b, now_epoch=1010.0)  # skips m1
    rt.taste.on_scrobble("ext_dz_m2", submission=True, client_key="ios", track_meta=t_b, now_epoch=1100.0)
    rt.taste.on_star("ext_dz_m3", is_starred=True, track_meta=t_c, now_epoch=1200.0)
    rt.taste.on_scrobble("ext_dz_m3", submission=False, client_key="ios", track_meta=t_c, now_epoch=5000.0)  # 31-min gap


# --- 1. Pairing ---------------------------------------------------------


def test_pairing_endpoint_lan_and_tailscale(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_ts() -> dict[str, Any]:
        return {"available": True, "dnsName": "quinoa-salad.tailnet-1234.ts.net", "hostname": "quinoa-salad"}

    monkeypatch.setattr(web_routes, "_tailscale_status", _fake_ts)
    res = client.get("/api/cadence/pairing")
    assert res.status_code == 200
    body = res.json()
    assert body["port"] == 4533
    assert isinstance(body["lanAddresses"], list)
    assert body["username"] == "admin"
    assert "https://quinoa-salad.tailnet-1234.ts.net" in body["subsonicUrls"]
    assert any(u.startswith("http://") and u.endswith(":4533") for u in body["subsonicUrls"])


def test_pairing_endpoint_tailscale_unavailable(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_ts() -> dict[str, Any]:
        return {"available": False, "dnsName": None, "hostname": None}

    monkeypatch.setattr(web_routes, "_tailscale_status", _fake_ts)
    res = client.get("/api/cadence/pairing")
    assert res.status_code == 200
    body = res.json()
    assert body["tailscale"]["available"] is False
    assert not any(u.startswith("https://") for u in body["subsonicUrls"])


# --- 2. History ----------------------------------------------------------


def test_history_endpoint_with_filters_and_pagination(client: TestClient) -> None:
    rt_state = client.app.state.runtime
    _seed_listening(rt_state)

    res = client.get("/api/cadence/history?limit=100")
    assert res.status_code == 200
    body = res.json()
    # 3 play_starts + 1 skip_early + 1 play_complete + 1 star event
    assert len(body["events"]) == 6
    ts_values = [e["ts"] for e in body["events"]]
    assert ts_values == sorted(ts_values, reverse=True)

    skips = client.get("/api/cadence/history?limit=100&eventType=skip_early").json()
    assert len(skips["events"]) == 1
    assert skips["events"][0]["track_id"] == "ext_dz_m1"

    page = client.get("/api/cadence/history?limit=2&offset=3").json()
    assert len(page["events"]) == 2

    # Invalid limit type -> FastAPI validation error (422)
    assert client.get("/api/cadence/history?limit=abc").status_code == 422


# --- 3. Sessions ---------------------------------------------------------


def test_sessions_endpoint_grouping(client: TestClient) -> None:
    rt_state = client.app.state.runtime
    _seed_listening(rt_state)

    res = client.get("/api/cadence/sessions?limit=20")
    assert res.status_code == 200
    body = res.json()
    assert len(body["sessions"]) == 2  # split at the 31-minute gap
    newest, oldest = body["sessions"][0], body["sessions"][1]
    assert newest["startedAt"] == 5000.0
    assert oldest["startedAt"] == 1000.0
    assert oldest["skipCount"] == 1
    assert oldest["completedCount"] == 1
    assert oldest["trackCount"] == 3  # m1, m2 played + m3 starred within the session

    limited = client.get("/api/cadence/sessions?limit=1").json()
    assert len(limited["sessions"]) == 1


# --- 4. Taste overview ---------------------------------------------------


def test_taste_overview_endpoint(client: TestClient) -> None:
    rt_state = client.app.state.runtime
    _seed_listening(rt_state)

    res = client.get("/api/cadence/taste/overview")
    assert res.status_code == 200
    body = res.json()
    assert body["stats"]["events"] >= 5
    assert body["stats"]["tracks"] == 3
    assert len(body["topTracks"]) >= 1
    assert len(body["topArtists"]) >= 1
    assert body["similarityCacheCount"] == 0


# --- 5/6. Taste tracks listing + actions ---------------------------------


def test_taste_tracks_listing_and_actions(client: TestClient) -> None:
    rt_state = client.app.state.runtime
    _seed_listening(rt_state)

    res = client.get("/api/cadence/taste/tracks?limit=100&sort=affinity")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 3

    searched = client.get("/api/cadence/taste/tracks?q=Artist+Two").json()
    assert searched["total"] == 1
    assert searched["tracks"][0]["track_id"] == "ext_dz_m2"

    assert client.get("/api/cadence/taste/tracks?sort=bogus").status_code == 400
    assert client.get("/api/cadence/taste/tracks?filter=bogus").status_code == 400

    # Ban via action endpoint; banned track must vanish from filter results.
    act = client.post("/api/cadence/taste/tracks/ext_dz_m1/action", json={"action": "ban"})
    assert act.status_code == 200
    assert act.json()["ok"] is True
    assert act.json()["stat"]["banned"] == 1

    banned = client.get("/api/cadence/taste/tracks?filter=banned").json()
    assert [t["track_id"] for t in banned["tracks"]] == ["ext_dz_m1"]

    # Boost + forgive_skips roundtrip.
    boost = client.post("/api/cadence/taste/tracks/ext_dz_m3/action", json={"action": "boost"})
    assert boost.json()["stat"]["manual_boost"] == 25.0
    boost_filter = client.get("/api/cadence/taste/tracks?filter=boosted").json()
    assert [t["track_id"] for t in boost_filter["tracks"]] == ["ext_dz_m3"]

    forgiven = client.post("/api/cadence/taste/tracks/ext_dz_m1/action", json={"action": "forgive_skips"})
    assert forgiven.json()["stat"]["skip_count"] == 0

    # Invalid action -> 400; unknown track -> 404; bad body -> 400.
    assert client.post("/api/cadence/taste/tracks/ext_dz_m1/action", json={"action": "nuke"}).status_code == 400
    assert client.post("/api/cadence/taste/tracks/ext_dz_nope/action", json={"action": "ban"}).status_code == 404
    assert client.post("/api/cadence/taste/tracks/ext_dz_m1/action", content="not-json").status_code == 400

    # Remove deletes the row entirely.
    rm = client.post("/api/cadence/taste/tracks/ext_dz_m1/action", json={"action": "remove"})
    assert rm.json()["removed"] is True
    assert client.get("/api/cadence/taste/tracks?q=Artist+One").json()["total"] == 0


# --- 7/8. Taste artists listing + actions --------------------------------


def test_taste_artists_listing_and_actions(client: TestClient) -> None:
    rt_state = client.app.state.runtime
    _seed_listening(rt_state)

    res = client.get("/api/cadence/taste/artists")
    assert res.status_code == 200
    assert len(res.json()["artists"]) >= 2

    searched = client.get("/api/cadence/taste/artists?q=Artist+Three").json()
    assert len(searched["artists"]) == 1

    act = client.post("/api/cadence/taste/artists/Artist%20Two/action", json={"action": "ban"})
    assert act.status_code == 200
    assert act.json()["stat"]["banned"] == 1

    assert client.post("/api/cadence/taste/artists/Artist%20Two/action", json={"action": "remove"}).status_code == 400
    assert client.post("/api/cadence/taste/artists/Artist%20Two/action", json={"action": "unban"}).status_code == 200

    # New artist row created on demand.
    fresh = client.post("/api/cadence/taste/artists/Brand%20New%20Band/action", json={"action": "boost"})
    assert fresh.json()["stat"]["manual_boost"] == 25.0


# --- 9. Similarity cache inspect/invalidate ------------------------------


def test_similar_cache_inspect_and_invalidate(client: TestClient) -> None:
    rt_state = client.app.state.runtime
    rt_state.taste.set_cached_similar("ext_dz_seed_a", [{"id": "ext_dz_x", "title": "X"}])
    rt_state.taste.set_cached_similar("ext_dz_seed_b", [{"id": "ext_dz_y", "title": "Y"}])

    res = client.get("/api/cadence/taste/similar-cache")
    assert res.status_code == 200
    entries = res.json()["entries"]
    assert len(entries) == 2
    assert entries[0]["candidateCount"] == 1

    one = client.delete("/api/cadence/taste/similar-cache?seedKey=ext_dz_seed_a")
    assert one.status_code == 200
    assert one.json()["removed"] == 1
    assert len(client.get("/api/cadence/taste/similar-cache").json()["entries"]) == 1

    all_del = client.delete("/api/cadence/taste/similar-cache")
    assert all_del.json()["removed"] == 1
    assert client.get("/api/cadence/taste/similar-cache").json()["entries"] == []


# --- 10. Cache stats -----------------------------------------------------


def test_cache_stats_endpoint(client: TestClient) -> None:
    rt_state = client.app.state.runtime
    rt_state.paths.audio_cache_dir.mkdir(parents=True, exist_ok=True)
    rt_state.paths.head_cache_dir.mkdir(parents=True, exist_ok=True)
    rt_state.paths.image_cache_dir.mkdir(parents=True, exist_ok=True)

    (rt_state.paths.audio_cache_dir / "ext_dz_m1.m4a").write_bytes(b"A" * 1000)
    (rt_state.paths.audio_cache_dir / "ext_dz_m2.m4a").write_bytes(b"B" * 2500)
    (rt_state.paths.head_cache_dir / "ext_dz_m1.head").write_bytes(b"H" * 512)
    (rt_state.paths.image_cache_dir / "art_1.jpg").write_bytes(b"I" * 100)

    rt_state.metadata.tracks["ext_dz_m1"] = _track("ext_dz_m1", "Artist One", "Song One")

    res = client.get("/api/cadence/cache/stats")
    assert res.status_code == 200
    body = res.json()
    assert body["audioCache"]["files"] == 2
    assert body["audioCache"]["bytes"] == 3500
    assert body["audioCache"]["maxBytes"] == int(rt_state.config.cache_max_gb * 1024**3)
    assert body["headCache"]["files"] == 1
    assert body["imageCache"]["files"] == 1
    titles = {t["trackId"]: t["title"] for t in body["topCachedTracks"]}
    assert titles.get("ext_dz_m1") == "Song One"


# --- 11. YTM sync probe --------------------------------------------------


def test_ytm_sync_probe_without_and_with_cookies(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    rt_state = client.app.state.runtime

    # No cookies file -> present=False, reachability untested.
    res = client.post("/api/cadence/taste/ytm-sync")
    assert res.status_code == 200
    body = res.json()
    assert body["cookiesPresent"] is False
    assert body["ytmusicReachable"] is None
    assert body["syncedEvents"] == 0

    # With cookies -> InnerTube probe runs.
    rt_state.paths.cookies_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    monkeypatch.setattr(
        rt_state.catalog.providers,
        "get_ytmusic_home_albums",
        AsyncMock(return_value=[{"id": "OLAK5uy_x"}]),
    )
    res2 = client.post("/api/cadence/taste/ytm-sync")
    assert res2.status_code == 200
    assert res2.json()["cookiesPresent"] is True
    assert res2.json()["ytmusicReachable"] is True

    # Failing probe -> reachable False.
    monkeypatch.setattr(
        rt_state.catalog.providers,
        "get_ytmusic_home_albums",
        AsyncMock(side_effect=RuntimeError("bot check")),
    )
    res3 = client.post("/api/cadence/taste/ytm-sync")
    assert res3.json()["ytmusicReachable"] is False