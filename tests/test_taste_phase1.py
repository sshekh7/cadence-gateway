"""Tests for Phase 1 TasteStore, skip/co-play telemetry, hybrid ranker, similarity cache, and smart mixes."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.taste import TasteStore, build_virtual_mix_entries, rank_candidates


def _track(tid: str, artist: str, title: str, *, genre: str = "Electronic", year: int = 2022, duration: int = 210) -> dict:
    return {
        "id": tid,
        "title": title,
        "artist": artist,
        "album": f"{title} EP",
        "genre": genre,
        "year": year,
        "duration": duration,
        "coverArt": f"ext_cov_{tid}",
        "isDir": False,
    }


def test_taste_store_inferred_skip_and_coplay(tmp_path: Path) -> None:
    store = TasteStore(tmp_path / "taste.db")
    store.open()
    try:
        t_a = _track("ext_dz_1", "Daft Punk", "One More Time", duration=320)
        t_b = _track("ext_dz_2", "Justice", "D.A.N.C.E.", duration=240)
        t_c = _track("ext_dz_3", "Moderat", "Bad Kingdom", duration=260)

        # Play A at t=1000, skip after 8s by starting B at t=1008
        res1 = store.on_scrobble("ext_dz_1", submission=False, client_key="u::ios", track_meta=t_a, now_epoch=1000.0)
        assert res1["inferred_skip"] is None
        res2 = store.on_scrobble("ext_dz_2", submission=False, client_key="u::ios", track_meta=t_b, now_epoch=1008.0)
        assert res2["inferred_skip"] == "ext_dz_1"
        assert res2["co_play_edge"] is None

        stat_a = store.get_track_stat("ext_dz_1")
        assert stat_a is not None
        assert stat_a["skip_count"] == 1
        assert stat_a["affinity_score"] < 0
        assert store.get_co_play_neighbors("ext_dz_1") == []

        # Complete B at t=1150, then start C at t=1250 -> creates co-play edge B -> C
        store.on_scrobble("ext_dz_2", submission=True, client_key="u::ios", track_meta=t_b, now_epoch=1150.0)
        res3 = store.on_scrobble("ext_dz_3", submission=False, client_key="u::ios", track_meta=t_c, now_epoch=1250.0)
        assert res3["inferred_skip"] is None
        assert res3["co_play_edge"] == ("ext_dz_2", "ext_dz_3")

        neighbors = store.get_co_play_neighbors("ext_dz_2")
        assert neighbors == [("ext_dz_3", 1.0)]
    finally:
        store.close()


def test_taste_store_star_unstar_symmetry(tmp_path: Path) -> None:
    store = TasteStore(tmp_path / "taste.db")
    store.open()
    try:
        t_a = _track("ext_dz_10", "Caribou", "Odessa")
        store.on_star("ext_dz_10", is_starred=True, track_meta=t_a, now_epoch=2000.0)
        # Duplicate star should be idempotent
        store.on_star("ext_dz_10", is_starred=True, track_meta=t_a, now_epoch=2001.0)
        stat = store.get_track_stat("ext_dz_10")
        assert stat is not None
        assert stat["starred"] == 1
        assert pytest.approx(stat["affinity_score"], rel=1e-3) == 3.0

        store.on_star("ext_dz_10", is_starred=False, track_meta=t_a, now_epoch=2005.0)
        stat2 = store.get_track_stat("ext_dz_10")
        assert stat2 is not None
        assert stat2["starred"] == 0
        assert pytest.approx(stat2["affinity_score"], rel=1e-3) == 0.0
    finally:
        store.close()


def test_hybrid_ranker_prioritizes_coplay_and_penalizes_skips(tmp_path: Path) -> None:
    store = TasteStore(tmp_path / "taste.db")
    store.open()
    try:
        seed = _track("seed_1", "Bicep", "Glue", genre="Electronic", year=2017)
        skipped = _track("cand_skip", "Artist X", "Skipped Song", genre="Electronic", year=2018)
        coplay = _track("cand_coplay", "Four Tet", "Lush", genre="Electronic", year=2017)
        neutral = _track("cand_neutral", "Jon Hopkins", "Emerald Rush", genre="Electronic", year=2018)

        # Record early skip on cand_skip
        store.on_scrobble("cand_skip", submission=False, client_key="c1", track_meta=skipped, now_epoch=5000.0)
        store.on_scrobble("seed_1", submission=False, client_key="c1", track_meta=seed, now_epoch=5006.0)
        # Complete seed_1 then transition to cand_coplay
        store.on_scrobble("seed_1", submission=True, client_key="c1", track_meta=seed, now_epoch=5150.0)
        store.on_scrobble("cand_coplay", submission=False, client_key="c1", track_meta=coplay, now_epoch=5200.0)

        # Evaluate at now=60000 (outside 12h cooldown so co-play boost dominates)
        ranked = rank_candidates(
            [skipped, neutral, coplay],
            store,
            seed_track=seed,
            seed_track_id="seed_1",
            jitter=0.0,
            now_epoch=60000.0,
        )
        ranked_ids = [t["id"] for t in ranked]
        assert ranked_ids[0] == "cand_coplay"
        assert ranked_ids[-1] == "cand_skip"
    finally:
        store.close()


def test_similar_songs_cache_and_virtual_mix_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        seed = _track("ext_dz_100", "Disclosure", "Latch", genre="Electronic", year=2013)
        c1 = _track("ext_dz_101", "Kaytranada", "10%", genre="Electronic", year=2019)
        c2 = _track("ext_dz_102", "SBTRKT", "Wildfire", genre="Electronic", year=2011)
        rt.metadata.tracks["ext_dz_100"] = seed
        rt.metadata.tracks["ext_dz_101"] = c1
        rt.metadata.tracks["ext_dz_102"] = c2

        # Seed taste data so virtual smart playlists populate
        rt.taste.on_scrobble("ext_dz_100", submission=False, client_key="ios", track_meta=seed, now_epoch=time.time() - 600)
        rt.taste.on_scrobble("ext_dz_100", submission=True, client_key="ios", track_meta=seed, now_epoch=time.time() - 400)
        rt.taste.on_star("ext_dz_101", is_starred=True, track_meta=c1, now_epoch=time.time() - 300)

        # Mock YTM resolve & automix for first cold lookup
        ytm_mock = AsyncMock(return_value=None)
        monkeypatch.setattr(rt.streaming.ytmusic, "resolve_track", ytm_mock)
        dz_artist_mock = AsyncMock(return_value={"id": 999, "name": "Disclosure"})
        monkeypatch.setattr(rt.catalog.providers, "search_deezer_artist", dz_artist_mock)
        dz_radio_mock = AsyncMock(
            return_value=[
                {"id": 101, "title": "10%", "duration": 200, "artist": {"id": 201, "name": "Kaytranada"}, "album": {"id": 301, "title": "BUBBA"}},
                {"id": 102, "title": "Wildfire", "duration": 210, "artist": {"id": 202, "name": "SBTRKT"}, "album": {"id": 302, "title": "SBTRKT"}},
            ]
        )
        monkeypatch.setattr(rt.catalog.providers, "get_deezer_artist_radio", dz_radio_mock)
        monkeypatch.setattr(rt.catalog.providers, "get_deezer_artist_related", AsyncMock(return_value=[]))

        r1 = client.get("/rest/getSimilarSongs2.view?id=ext_dz_100&count=10&f=json")
        assert r1.status_code == 200
        songs1 = r1.json()["subsonic-response"]["similarSongs2"]["song"]
        assert len(songs1) == 2
        assert dz_radio_mock.await_count == 1

        # Second call must serve from SQLite similarity_cache with zero upstream calls
        r2 = client.get("/rest/getSimilarSongs2.view?id=ext_dz_100&count=10&f=json")
        assert r2.status_code == 200
        assert dz_radio_mock.await_count == 1

        # Virtual smart mixes exposed via standard getPlaylists & getPlaylist
        monkeypatch.setattr(rt.proxy, "query_json", AsyncMock(return_value={"subsonic-response": {"playlists": {"playlist": []}}}))
        pl_res = client.get("/rest/getPlaylists.view?f=json")
        assert pl_res.status_code == 200
        pl_ids = [p["id"] for p in pl_res.json()["subsonic-response"]["playlists"]["playlist"]]
        assert "cadence_mix_on_repeat" in pl_ids
        assert "cadence_mix_daily_1" in pl_ids

        mix_res = client.get("/rest/getPlaylist.view?id=cadence_mix_on_repeat&f=json")
        assert mix_res.status_code == 200
        entries = mix_res.json()["subsonic-response"]["playlist"]["entry"]
        assert len(entries) >= 1
        assert len(build_virtual_mix_entries("cadence_mix_on_repeat", rt.taste, rt.metadata)) >= 1


def test_ranker_lifts_skip_penalty_after_newer_completion(tmp_path: Path) -> None:
    store = TasteStore(tmp_path / "taste.db")
    store.open()
    try:
        t_redeemed = _track("t_redeemed", "Artist R", "Redeemed Song", genre="Electronic", year=2022)
        t_skipped = _track("t_skipped", "Artist S", "Still Skipped", genre="Electronic", year=2022)
        t_other = _track("t_other", "Artist O", "Other Song", genre="Electronic", year=2022)

        # Skip both t_skipped and t_redeemed early
        store.on_scrobble("t_skipped", submission=False, client_key="c1", track_meta=t_skipped, now_epoch=900.0)
        store.on_scrobble("t_redeemed", submission=False, client_key="c1", track_meta=t_redeemed, now_epoch=1000.0)
        store.on_scrobble("t_other", submission=False, client_key="c1", track_meta=t_other, now_epoch=1005.0)

        # Come back later at t=2000 and complete t_redeemed
        store.on_scrobble("t_redeemed", submission=False, client_key="c1", track_meta=t_redeemed, now_epoch=2000.0)
        store.on_scrobble("t_redeemed", submission=True, client_key="c1", track_meta=t_redeemed, now_epoch=2150.0)

        # Evaluate outside 12h cooldown; t_redeemed must outrank t_skipped
        ranked = rank_candidates([t_skipped, t_redeemed], store, jitter=0.0, now_epoch=60000.0)
        assert ranked[0]["id"] == "t_redeemed"
    finally:
        store.close()


def test_proxy_rewrites_navidrome_localhost_artist_image_urls(tmp_path: Path) -> None:
    import httpx

    app = create_app(data_dir=tmp_path, enable_mdns=False)

    def mock_navidrome(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "subsonic-response": {
                    "status": "ok",
                    "artists": {
                        "index": [
                            {
                                "name": "A",
                                "artist": [
                                    {
                                        "id": "ar-1",
                                        "name": "Arijit Singh",
                                        "artistImageUrl": "http://127.0.0.1:4534/rest/getCoverArt?id=ar-1",
                                    }
                                ],
                            }
                        ]
                    },
                }
            },
        )

    with TestClient(app) as client:
        rt = app.state.runtime
        rt.proxy._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_navidrome))
        res = client.get(
            "/rest/getArtists.view?f=json",
            headers={
                "Host": "quinoa-salad.tailnet-1234.ts.net",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "quinoa-salad.tailnet-1234.ts.net",
            },
        )
        assert res.status_code == 200
        artist = res.json()["subsonic-response"]["artists"]["index"][0]["artist"][0]
        assert artist["artistImageUrl"] == "https://quinoa-salad.tailnet-1234.ts.net/rest/getCoverArt?id=ar-1"


def test_artist_releases_preserve_album_vs_ep_vs_single_song_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        monkeypatch.setattr(
            rt.catalog.providers,
            "get_deezer_artist",
            AsyncMock(return_value={"id": 55, "name": "Test Artist", "picture_xl": "https://img.test/a.jpg"}),
        )
        monkeypatch.setattr(
            rt.catalog.providers,
            "get_full_artist_albums",
            AsyncMock(
                return_value=[
                    {"id": 1001, "title": "Studio LP", "record_type": "album", "release_date": "2024-01-01"},
                    {"id": 1002, "title": "Side EP", "record_type": "ep", "release_date": "2024-02-01"},
                    {"id": 1003, "title": "Lead Single", "record_type": "single", "release_date": "2024-03-01"},
                ]
            ),
        )

        res = client.get("/rest/getArtist.view?id=ext_ar_55&f=json")
        assert res.status_code == 200
        albums = res.json()["subsonic-response"]["artist"]["album"]
        by_id = {a["id"]: a for a in albums}

        assert by_id["ext_al_1001"]["songCount"] == 10
        assert by_id["ext_al_1001"]["releaseTypes"] == ["Album"]
        assert by_id["ext_al_1002"]["songCount"] == 3
        assert by_id["ext_al_1002"]["releaseTypes"] == ["EP"]
        assert by_id["ext_al_1003"]["songCount"] == 1
        assert by_id["ext_al_1003"]["releaseTypes"] == ["Single"]
