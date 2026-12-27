"""Tests for Desktop Console Blueprint Micro-Step 1.

Covers:
- taste.db schema migration (banned / manual_boost columns)
- TasteStore console controls: forgive_skips, ban/unban, boost/reset_boost, remove
- Artist overrides
- Banned track/artist exclusion from rank_candidates + manual boost scoring
- get_history joins + event_type filtering
- get_sessions grouping across a 31-minute gap
- list_taste_tracks / list_taste_artists / similarity cache inspect + invalidate
- Local Navidrome track scrobble populates artist/title (fast-skip metadata gap fix)
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.taste import TasteStore, rank_candidates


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


def _open_store(tmp_path: Path) -> TasteStore:
    store = TasteStore(tmp_path / "taste.db")
    store.open()
    return store


def test_schema_migration_adds_control_columns(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    try:
        store.on_scrobble("t_mig", submission=False, client_key="c", track_meta=_track("t_mig", "A", "B"), now_epoch=100.0)
        stat = store.get_track_stat("t_mig")
        assert stat is not None
        assert stat["banned"] == 0
        assert stat["manual_boost"] == 0.0
        artist_stat = store.get_artist_stat("A")
        assert artist_stat is not None
        assert artist_stat["banned"] == 0
        assert artist_stat["manual_boost"] == 0.0
    finally:
        store.close()

    # Re-opening an existing DB must be idempotent (no duplicate-column errors).
    store2 = _open_store(tmp_path)
    try:
        assert store2.get_track_stat("t_mig") is not None
    finally:
        store2.close()


def test_track_override_forgive_skips_ban_boost_remove(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    try:
        t_a = _track("t_a", "Artist A", "Song A")
        t_b = _track("t_b", "Artist B", "Song B")

        # Play A then skip it early by starting B 8 seconds later.
        store.on_scrobble("t_a", submission=False, client_key="c1", track_meta=t_a, now_epoch=1000.0)
        store.on_scrobble("t_b", submission=False, client_key="c1", track_meta=t_b, now_epoch=1008.0)

        stat = store.get_track_stat("t_a")
        assert stat is not None
        assert stat["skip_count"] == 1
        assert stat["affinity_score"] < 0  # skip penalty applied

        # forgive_skips clears skip penalty and restores a positive baseline.
        res = store.set_track_override("t_a", action="forgive_skips")
        assert res["ok"] is True
        assert res["stat"]["skip_count"] == 0
        assert res["stat"]["last_skipped_at"] == 0
        assert res["stat"]["affinity_score"] > 0  # positive baseline from plays/completes/stars

        # boost / reset_boost toggle manual_boost.
        store.set_track_override("t_a", action="boost")
        assert store.get_track_stat("t_a")["manual_boost"] == 25.0
        store.set_track_override("t_a", action="reset_boost")
        assert store.get_track_stat("t_a")["manual_boost"] == 0.0

        # ban excludes the track from rank_candidates; unban restores it.
        store.set_track_override("t_a", action="ban")
        assert store.get_track_stat("t_a")["banned"] == 1
        ranked_banned = rank_candidates([t_a, t_b], store, jitter=0.0, now_epoch=500000.0)
        assert [c["id"] for c in ranked_banned] == ["t_b"]

        store.set_track_override("t_a", action="unban")
        assert store.get_track_stat("t_a")["banned"] == 0
        ranked_unbanned = rank_candidates([t_a, t_b], store, jitter=0.0, now_epoch=500000.0)
        assert {c["id"] for c in ranked_unbanned} == {"t_a", "t_b"}

        # manual boost lifts ranking above an unboosted peer.
        t_c = _track("t_c", "Artist C", "Song C")
        store.on_scrobble("t_b", submission=True, client_key="c1", track_meta=t_b, now_epoch=1050.0)
        store.on_scrobble("t_c", submission=False, client_key="c1", track_meta=t_c, now_epoch=1060.0)
        assert store.get_co_play_neighbors("t_b") == [("t_c", 1.0)]
        store.set_track_override("t_c", action="boost")
        ranked_boost = rank_candidates([t_b, t_c], store, jitter=0.0, now_epoch=500000.0)
        assert ranked_boost[0]["id"] == "t_c"

        # remove wipes track_stats, play_events, and co_play_edges rows.
        res_rm = store.set_track_override("t_b", action="remove")
        assert res_rm["ok"] is True and res_rm["removed"] is True
        assert store.get_track_stat("t_b") is None
        assert store.get_co_play_neighbors("t_b") == []
        assert all(e["track_id"] != "t_b" for e in store.get_history(limit=100))

        # Unknown actions and missing tracks raise.
        with pytest.raises(ValueError):
            store.set_track_override("t_c", action="nope")  # type: ignore[arg-type]
        with pytest.raises(KeyError):
            store.set_track_override("t_missing", action="ban")
    finally:
        store.close()


def test_artist_overrides_and_ranker_exclusion(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    try:
        t_a = _track("ta_1", "Banned Band", "Track One")
        t_b = _track("tb_1", "Good Band", "Track Two")

        store.on_scrobble("ta_1", submission=False, client_key="c", track_meta=t_a, now_epoch=1000.0)
        store.on_scrobble("tb_1", submission=False, client_key="c", track_meta=t_b, now_epoch=1006.0)

        artist_stat = store.get_artist_stat("Banned Band")
        assert artist_stat is not None
        assert artist_stat["skip_count"] == 1
        assert artist_stat["affinity_score"] < 0

        res = store.set_artist_override("Banned Band", action="forgive_skips")
        assert res["ok"] is True
        assert res["stat"]["skip_count"] == 0
        assert res["stat"]["affinity_score"] >= 0

        store.set_artist_override("Banned Band", action="ban")
        assert store.get_artist_stat("Banned Band")["banned"] == 1
        ranked = rank_candidates([t_a, t_b], store, jitter=0.0, now_epoch=500000.0)
        assert [c["id"] for c in ranked] == ["tb_1"]

        store.set_artist_override("Banned Band", action="unban")
        store.set_artist_override("Good Band", action="boost")
        assert store.get_artist_stat("Good Band")["manual_boost"] == 25.0
        store.set_artist_override("Good Band", action="reset_boost")
        assert store.get_artist_stat("Good Band")["manual_boost"] == 0.0

        # Ban on an unseen artist creates the stats row on demand.
        res_new = store.set_artist_override("Fresh Artist", action="ban")
        assert res_new["ok"] is True
        assert store.get_artist_stat("Fresh Artist")["banned"] == 1

        with pytest.raises(ValueError):
            store.set_artist_override("Good Band", action="remove")  # type: ignore[arg-type]
    finally:
        store.close()


def test_get_history_joins_metadata_and_filters(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    try:
        t_a = _track("h_a", "Artist Hist", "Hist Song A")
        t_b = _track("h_b", "Artist Hist2", "Hist Song B")
        store.on_scrobble("h_a", submission=False, client_key="c", track_meta=t_a, now_epoch=1000.0)
        store.on_scrobble("h_b", submission=False, client_key="c", track_meta=t_b, now_epoch=1010.0)
        store.on_scrobble("h_b", submission=True, client_key="c", track_meta=t_b, now_epoch=1100.0)

        history = store.get_history(limit=100)
        assert len(history) == 4  # play_start a, skip_early a, play_start b, play_complete b
        assert all(h["ts"] >= h2["ts"] for h, h2 in zip(history, history[1:]))  # newest first
        top = history[0]
        assert top["event_type"] == "play_complete"
        assert top["track_id"] == "h_b"
        assert top["title"] == "Hist Song B"
        assert top["artist"] == "Artist Hist2"
        assert top["banned"] == 0
        assert top["starred"] == 0

        skips_only = store.get_history(limit=100, event_type="skip_early")
        assert len(skips_only) == 1
        assert skips_only[0]["track_id"] == "h_a"
        assert skips_only[0]["elapsed_sec"] is not None

        # Pagination offsets work.
        page = store.get_history(limit=2, offset=2)
        assert len(page) == 2
        assert {p["track_id"] for p in page} == {"h_a", "h_b"}
    finally:
        store.close()


def test_get_sessions_splits_on_31_minute_gap(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    try:
        t_a = _track("s_a", "Session A", "Song SA")
        t_b = _track("s_b", "Session B", "Song SB")
        t_c = _track("s_c", "Session C", "Song SC")

        store.on_scrobble("s_a", submission=False, client_key="c", track_meta=t_a, now_epoch=1000.0)
        store.on_scrobble("s_b", submission=False, client_key="c", track_meta=t_b, now_epoch=1010.0)  # skip_early s_a
        store.on_scrobble("s_b", submission=True, client_key="c", track_meta=t_b, now_epoch=1100.0)
        # 31-minute silence, then a new listening burst.
        store.on_scrobble("s_c", submission=False, client_key="c", track_meta=t_c, now_epoch=3000.0)
        store.on_scrobble("s_c", submission=True, client_key="c", track_meta=t_c, now_epoch=3150.0)

        sessions = store.get_sessions(limit=20, gap_seconds=1800.0)
        assert len(sessions) == 2

        # Newest session first.
        first, second = sessions[0], sessions[1]
        assert first["startedAt"] == 3000.0
        assert first["endedAt"] == 3150.0
        assert first["trackCount"] == 1
        assert first["completedCount"] == 1
        assert first["skipCount"] == 0
        assert len(first["events"]) == 2

        assert second["startedAt"] == 1000.0
        assert second["endedAt"] == 1100.0
        assert second["trackCount"] == 2
        assert second["completedCount"] == 1
        assert second["skipCount"] == 1
        assert len(second["events"]) == 4
        assert second["sessionId"].startswith("sess_")

        # A smaller gap threshold must not split the burst.
        tight = store.get_sessions(limit=20, gap_seconds=10_000.0)
        assert len(tight) == 1

        # Limit caps the returned sessions (newest first).
        assert len(store.get_sessions(limit=1)) == 1
    finally:
        store.close()


def test_list_taste_tracks_and_artists(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    try:
        t_lo = _track("lt_1", "Alpha Artist", "Boosted Song")
        t_hi = _track("lt_2", "Zeta Artist", "Popular Song")
        t_sk = _track("lt_3", "Gamma Artist", "Skip Trigger")
        for ts in range(10):
            store.on_scrobble("lt_2", submission=False, client_key="c", track_meta=t_hi, now_epoch=1000.0 + ts * 10)
            store.on_scrobble("lt_2", submission=True, client_key="c", track_meta=t_hi, now_epoch=1005.0 + ts * 10)
        store.on_scrobble("lt_1", submission=False, client_key="c", track_meta=t_lo, now_epoch=2000.0)
        store.on_scrobble("lt_3", submission=False, client_key="c", track_meta=t_sk, now_epoch=2010.0)  # early-skips lt_1
        store.set_track_override("lt_1", action="boost")
        store.set_track_override("lt_1", action="ban")

        # Default affinity sort, search by artist.
        res = store.list_taste_tracks(search="Zeta")
        assert res["total"] == 1
        assert res["tracks"][0]["track_id"] == "lt_2"

        # Filter modes.
        banned = store.list_taste_tracks(filter_mode="banned")
        assert [t["track_id"] for t in banned["tracks"]] == ["lt_1"]
        boosted = store.list_taste_tracks(filter_mode="boosted")
        assert [t["track_id"] for t in boosted["tracks"]] == ["lt_1"]
        skipped = store.list_taste_tracks(filter_mode="skipped")
        assert [t["track_id"] for t in skipped["tracks"]] == ["lt_1"]

        # Sort by plays.
        by_plays = store.list_taste_tracks(sort="plays", filter_mode="all")
        assert by_plays["tracks"][0]["track_id"] == "lt_2"

        # Artists listing + search.
        artists = store.list_taste_artists()
        assert {a["artist_norm"] for a in artists} >= {"alpha artist", "zeta artist"}
        zeta = store.list_taste_artists(search="Zeta")
        assert len(zeta) == 1
        assert zeta[0]["display_name"] == "Zeta Artist"
    finally:
        store.close()


def test_similarity_cache_inspect_and_invalidate(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    try:
        store.set_cached_similar("ext_dz_seed_1", [{"id": "ext_dz_x", "title": "X"}], now_epoch=1000.0)
        store.set_cached_similar("ext_dz_seed_2", [{"id": "ext_dz_y", "title": "Y"}], now_epoch=2000.0)

        listing = store.list_similarity_cache(limit=50)
        assert len(listing) == 2
        assert listing[0]["seedKey"] == "ext_dz_seed_2"  # newest first
        assert listing[0]["candidateCount"] == 1
        assert listing[0]["candidates"][0]["id"] == "ext_dz_y"
        assert listing[1]["seedKey"] == "ext_dz_seed_1"

        assert store.invalidate_similarity_cache("ext_dz_seed_1") == 1
        assert len(store.list_similarity_cache()) == 1
        assert store.invalidate_similarity_cache() == 1
        assert store.list_similarity_cache() == []
    finally:
        store.close()


@respx.mock
def test_local_scrobble_populates_artist_and_title(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fast-skip gap fix: scrobbling a local track with no cached metadata resolves it via Navidrome."""
    song_payload = {
        "id": "local-42",
        "title": "Local FLAC Song",
        "artist": "Local Artist",
        "album": "Local Album",
        "genre": "Electronic",
        "duration": 210,
    }
    get_song = respx.get("http://127.0.0.1:4534/rest/getSong.view").mock(
        return_value=httpx.Response(200, json={"subsonic-response": {"status": "ok", "song": song_payload}})
    )
    respx.get("http://127.0.0.1:4534/rest/scrobble.view").mock(
        return_value=httpx.Response(200, json={"subsonic-response": {"status": "ok", "version": "1.16.1"}})
    )

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        # Keep the background warm task from hitting real network providers.
        monkeypatch.setattr(rt.streaming.ytmusic, "resolve_track", AsyncMock(return_value=None))
        monkeypatch.setattr(rt.catalog.providers, "search_deezer_artist", AsyncMock(return_value=None))

        # First scrobble of an unknown local track must resolve full metadata inline.
        res = client.get("/rest/scrobble.view?u=admin&id=local-42&submission=false&f=json")
        assert res.status_code == 200

        stat = rt.taste.get_track_stat("local-42")
        assert stat is not None
        assert stat["title"] == "Local FLAC Song"
        assert stat["artist"] == "Local Artist"
        assert stat["album"] == "Local Album"
        assert get_song.call_count == 1
        assert rt.local_meta_cache.get("local-42", {}).get("title") == "Local FLAC Song"

        # Repeat scrobble must not re-query Navidrome (stats already populated).
        client.get("/rest/scrobble.view?u=admin&id=local-42&submission=false&f=json")
        assert get_song.call_count == 1


@respx.mock
def test_local_scrobble_uses_meta_cache_when_stats_wiped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once resolved, local metadata is memoized so later plays never re-query Navidrome."""
    song_payload = {"id": "local-77", "title": "Cached Song", "artist": "Cached Artist", "duration": 180}
    get_song = respx.get("http://127.0.0.1:4534/rest/getSong.view").mock(
        return_value=httpx.Response(200, json={"subsonic-response": {"status": "ok", "song": song_payload}})
    )
    respx.get("http://127.0.0.1:4534/rest/scrobble.view").mock(
        return_value=httpx.Response(200, json={"subsonic-response": {"status": "ok", "version": "1.16.1"}})
    )

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        monkeypatch.setattr(rt.streaming.ytmusic, "resolve_track", AsyncMock(return_value=None))
        monkeypatch.setattr(rt.catalog.providers, "search_deezer_artist", AsyncMock(return_value=None))

        client.get("/rest/scrobble.view?u=admin&id=local-77&f=json")
        assert get_song.call_count == 1

        # Wipe the taste row but keep the in-memory memo; re-scrobble must reuse the cache.
        with rt.taste._lock:
            rt.taste._require_conn().execute("DELETE FROM track_stats WHERE track_id = ?", ("local-77",))
            rt.taste._require_conn().execute("DELETE FROM play_events WHERE track_id = ?", ("local-77",))
            rt.taste._require_conn().commit()

        client.get("/rest/scrobble.view?u=admin&id=local-77&f=json")
        assert get_song.call_count == 1  # served from local_meta_cache, not Navidrome
        stat = rt.taste.get_track_stat("local-77")
        assert stat is not None
        assert stat["title"] == "Cached Song"
        assert stat["artist"] == "Cached Artist"