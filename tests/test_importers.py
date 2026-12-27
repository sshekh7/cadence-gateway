"""Micro-Step 6 tests: Spotify CSV + extended-history importers, YTM taste sync,
and their management API routes."""

from __future__ import annotations

import base64
import io
import json
import sqlite3
import time
import zipfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.catalog.importer import HydratedTrack, PlaylistPreview
from cadence_gateway.taste.importers import (
    classify_spotify_history_entry,
    import_spotify_csv,
    import_spotify_history,
    import_ytm_taste,
    parse_spotify_csv,
    parse_spotify_history,
    parse_ytm_items,
    _parse_spotify_ts,
    _spotify_track_id,
)
from cadence_gateway.taste.store import TasteStore

# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

EXPORTIFY_CSV = """Artist,Album,Track Name,Album Artist,Track Duration (ms)
Daft Punk,Discovery,One More Time,Daft Punk,320
Justice,Cross,D.A.N.C.E.,Justice,294
"""

SOUNDIIZ_CSV = """Track Name,Artist,Album,ISRC
One More Time,Daft Punk,Discovery,FR6X60500001
D.A.N.C.E.,Justice,Cross,FR6Z20700030
"""


def test_parse_spotify_csv_exportify_and_soundiiz() -> None:
    rows = parse_spotify_csv(EXPORTIFY_CSV)
    assert len(rows) == 2
    assert rows[0] == {"artist": "Daft Punk", "title": "One More Time", "album": "Discovery"}
    assert rows[1]["title"] == "D.A.N.C.E."

    rows2 = parse_spotify_csv(SOUNDIIZ_CSV)
    assert len(rows2) == 2
    assert rows2[0]["artist"] == "Daft Punk"
    assert rows2[1]["album"] == "Cross"

    # Headerless positional fallback (Artist,Title[,Album])
    rows3 = parse_spotify_csv("Radiohead,Paranoid Android,OK Computer\n")
    assert rows3 == [
        {"artist": "Radiohead", "title": "Paranoid Android", "album": "OK Computer"}
    ]


def test_classify_spotify_history_entry() -> None:
    assert classify_spotify_history_entry({"skipped": True, "ms_played": 5000}) == "skip_early"
    assert classify_spotify_history_entry({"skipped": False, "ms_played": 5000, "reason_end": "fwdbtn"}) == "skip_early"
    assert classify_spotify_history_entry({"skipped": False, "ms_played": 60000, "reason_end": "trackdone"}) == "play_complete"
    assert classify_spotify_history_entry({"skipped": False, "ms_played": 45000}) == "play_complete"
    # Short non-forward play (e.g. natural end) stays a neutral play_start
    assert classify_spotify_history_entry({"skipped": False, "ms_played": 10000, "reason_end": "complete"}) == "play_start"


def test_parse_spotify_ts_formats() -> None:
    iso = _parse_spotify_ts("2024-03-01T12:34:56Z")
    plain = _parse_spotify_ts("2024-03-01 12:34:56")
    assert iso is not None and plain is not None
    assert abs(iso - plain) < 1.0
    assert _parse_spotify_ts("") is None
    assert _parse_spotify_ts("garbage") is None


def _history_zip_bytes(entries: list[dict]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Streaming_History_Audio_2020-2024_0.json", json.dumps(entries))
    return buf.getvalue()


def test_parse_spotify_history_from_zip() -> None:
    entries = [
        {
            "ts": "2024-03-01 12:00:00",
            "master_metadata_track_name": "Song A",
            "master_metadata_album_artist_name": "Artist A",
            "master_metadata_album_name": "Album A",
            "ms_played": 60000,
            "skipped": False,
            "reason_end": "trackdone",
        }
    ]
    parsed = parse_spotify_history(_history_zip_bytes(entries))
    assert len(parsed) == 1
    assert parsed[0]["title"] == "Song A"
    assert parsed[0]["ts"] is not None

    # Bare JSON string payload also works
    parsed2 = parse_spotify_history(json.dumps(entries))
    assert len(parsed2) == 1


# ---------------------------------------------------------------------------
# Spotify history replay -> taste.db
# ---------------------------------------------------------------------------


def test_import_spotify_history_replay(tmp_path) -> None:
    store = TasteStore(tmp_path / "taste.db")
    runtime = SimpleNamespace(taste=store)

    base = _parse_spotify_ts("2024-03-01 12:00:00")
    assert base is not None
    entries = [
        # completed at base
        {"ts": "2024-03-01 12:00:00", "master_metadata_track_name": "Song A", "master_metadata_album_artist_name": "Artist A", "ms_played": 60000, "skipped": False, "reason_end": "trackdone"},
        # completed 10 minutes later -> co-play edge A->B (within 30 min)
        {"ts": "2024-03-01 12:10:00", "master_metadata_track_name": "Song B", "master_metadata_album_artist_name": "Artist A", "ms_played": 90000, "skipped": False, "reason_end": "trackdone"},
        # skipped 20 minutes later
        {"ts": "2024-03-01 12:20:00", "master_metadata_track_name": "Song C", "master_metadata_album_artist_name": "Artist B", "ms_played": 4000, "skipped": True, "reason_end": "fwdbtn"},
        # completed 45 minutes after B -> outside co-play window, no edge
        {"ts": "2024-03-01 12:55:00", "master_metadata_track_name": "Song D", "master_metadata_album_artist_name": "Artist C", "ms_played": 120000, "skipped": False, "reason_end": "trackdone"},
        # forward-button skip under 30s
        {"ts": "2024-03-01 13:05:00", "master_metadata_track_name": "Song E", "master_metadata_album_artist_name": "Artist B", "ms_played": 5000, "skipped": False, "reason_end": "fwdbtn"},
        # neutral short play
        {"ts": "2024-03-01 13:10:00", "master_metadata_track_name": "Song F", "master_metadata_album_artist_name": "Artist C", "ms_played": 10000, "skipped": False, "reason_end": "complete"},
    ]

    import asyncio

    result = asyncio.run(import_spotify_history(runtime, _history_zip_bytes(entries)))
    assert result["ok"] is True
    assert result["events"] == 6
    assert result["completed"] == 3
    assert result["skipped"] == 2
    assert result["starts"] == 1
    assert result["coPlayEdges"] == 1  # A->B only
    assert result["artists"] == 3

    # Verify persisted state directly in sqlite.
    conn = sqlite3.connect(tmp_path / "taste.db")
    conn.row_factory = sqlite3.Row

    ts_a = _parse_spotify_ts("2024-03-01 12:00:00")
    row_a = conn.execute(
        "SELECT * FROM track_stats WHERE track_id = ?", (_spotify_track_id("Artist A", "Song A"),)
    ).fetchone()
    assert row_a is not None
    assert row_a["complete_count"] == 1
    # Original timestamp preserved so decay applies naturally
    assert abs(row_a["last_played_at"] - ts_a) < 1.0

    row_c = conn.execute(
        "SELECT * FROM track_stats WHERE track_id = ?", (_spotify_track_id("Artist B", "Song C"),)
    ).fetchone()
    assert row_c["skip_count"] == 1

    edges = conn.execute("SELECT source_track_id, target_track_id FROM co_play_edges").fetchall()
    assert len(edges) == 1
    assert edges[0]["source_track_id"] == _spotify_track_id("Artist A", "Song A")
    assert edges[0]["target_track_id"] == _spotify_track_id("Artist A", "Song B")

    event_types = [
        r["event_type"]
        for r in conn.execute("SELECT event_type FROM play_events ORDER BY ts").fetchall()
    ]
    assert event_types.count("play_complete") == 3
    assert event_types.count("skip_early") == 2
    assert event_types.count("play_start") == 1
    conn.close()


# ---------------------------------------------------------------------------
# Spotify CSV import -> playlist + auto-star seeding
# ---------------------------------------------------------------------------


def _fake_runtime_for_csv(store: TasteStore) -> SimpleNamespace:
    async def fake_reconcile(runtime, raw):
        tracks = [
            HydratedTrack(
                trackId="local_1",
                title="One More Time",
                artist="Daft Punk",
                album="Discovery",
                durationSeconds=320,
                coverArtUrl=None,
                isrc=None,
                inLibrary=True,
            ),
            HydratedTrack(
                trackId="ext_ytv_missing",
                title="D.A.N.C.E.",
                artist="Justice",
                album="Cross",
                durationSeconds=294,
                coverArtUrl=None,
                isrc=None,
                inLibrary=False,
            ),
        ]
        return PlaylistPreview(
            previewId="pv_test",
            source="spotify_csv",
            sourceUrl="upload",
            name="Spotify Import",
            description="",
            coverArtUrl=None,
            totalTracks=len(raw.tracks),
            inLibraryCount=1,
            missingCount=1,
            expiresAt=time.time() + 600,
            tracks=tracks,
        )

    async def fake_confirm(
        runtime,
        preview_id,
        *,
        custom_name=None,
        custom_description=None,
        selected_track_ids=None,
        auto_download=False,
    ):
        return {
            "success": True,
            "playlistId": "ext_pl_test123",
            "name": custom_name or "Spotify Import",
            "description": "",
            "trackCount": 2,
            "inLibraryCount": 1,
            "missingCount": 1,
            "autoDownloadEnqueued": 0,
        }

    return SimpleNamespace(
        taste=store,
        metadata=SimpleNamespace(tracks={"local_1": {"title": "One More Time", "artist": "Daft Punk", "genre": "Electronic"}}),
        importer=SimpleNamespace(
            reconcile_playlist=fake_reconcile,
            confirm_import=fake_confirm,
        ),
    )


def test_import_spotify_csv_seeds_taste_and_stars(tmp_path) -> None:
    import asyncio

    store = TasteStore(tmp_path / "taste.db")
    runtime = _fake_runtime_for_csv(store)

    result = asyncio.run(import_spotify_csv(runtime, EXPORTIFY_CSV, playlist_name="My Day-1"))
    assert result["ok"] is True
    assert result["playlistId"] == "ext_pl_test123"
    assert result["name"] == "My Day-1"
    assert result["totalTracks"] == 2
    assert result["starredSeeded"] == 1  # only the in-library track

    conn = sqlite3.connect(tmp_path / "taste.db")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM track_stats WHERE track_id = 'local_1'").fetchone()
    assert row is not None
    assert row["starred"] == 1
    assert row["title"] == "One More Time"
    star_events = conn.execute(
        "SELECT COUNT(*) AS n FROM play_events WHERE track_id = 'local_1' AND event_type = 'star'"
    ).fetchone()
    assert star_events["n"] == 1
    conn.close()

    # Empty/unparseable content raises ValueError -> 400 at the route level
    with pytest.raises(ValueError):
        asyncio.run(import_spotify_csv(runtime, ""))


# ---------------------------------------------------------------------------
# YouTube Music taste sync
# ---------------------------------------------------------------------------


def _ytm_response(video_ids: list[str]) -> dict:
    contents = [
        {
            "musicResponsiveListItemRenderer": {
                "playlistItemData": {"videoId": vid},
                "flexColumns": [
                    {
                        "musicResponsiveListItemFlexColumnRenderer": {
                            "text": {"runs": [{"text": f"Song {vid}"}]}
                        }
                    },
                    {
                        "musicResponsiveListItemFlexColumnRenderer": {
                            "text": {"runs": [{"text": f"Artist {vid}"}]}
                        }
                    },
                ],
            }
        }
        for vid in video_ids
    ]
    return {
        "contents": {
            "twoColumnBrowseResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "content": {
                                "sectionListRenderer": {
                                    "contents": [{"musicPlaylistShelfRenderer": {"contents": contents}}]
                                }
                            }
                        }
                    }
                ]
            }
        }
    }


def test_parse_ytm_items() -> None:
    items = parse_ytm_items(_ytm_response(["abc123", "def456"]))
    assert len(items) == 2
    assert items[0]["videoId"] == "abc123"
    assert items[0]["title"] == "Song abc123"
    assert items[0]["artist"] == "Artist abc123"
    # Deduplication
    assert len(parse_ytm_items({"a": _ytm_response(["abc123"]), "b": _ytm_response(["abc123"])})) == 1


def test_import_ytm_taste_and_idempotent_stars(tmp_path) -> None:
    import asyncio

    store = TasteStore(tmp_path / "taste.db")
    runtime = SimpleNamespace(
        taste=store,
        paths=SimpleNamespace(cookies_file=tmp_path / "cookies.txt"),
    )

    async def fake_fetch(url: str, payload: dict) -> dict:
        if "playlist" in url:
            return _ytm_response(["vid1", "vid2"])
        return _ytm_response(["vid3"])

    result = asyncio.run(import_ytm_taste(runtime, fetch=fake_fetch))
    assert result["ok"] is True
    assert result["cookiesPresent"] is False
    assert result["likedImported"] == 2
    assert result["historyImported"] == 1
    assert result["total"] == 3

    # Re-running must not double-count stars (idempotent per track).
    result2 = asyncio.run(import_ytm_taste(runtime, fetch=fake_fetch))
    assert result2["likedImported"] == 2

    conn = sqlite3.connect(tmp_path / "taste.db")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM track_stats WHERE track_id = 'ext_ytv_vid1'").fetchone()
    assert row is not None
    assert row["starred"] == 1
    star_count = conn.execute(
        "SELECT COUNT(*) AS n FROM play_events WHERE track_id = 'ext_ytv_vid1' AND event_type = 'star'"
    ).fetchone()["n"]
    assert star_count == 1  # no duplicate star event on re-import

    # History plays accumulate per sync run (only star events are idempotent).
    hist = conn.execute(
        "SELECT COUNT(*) AS n FROM play_events WHERE track_id = 'ext_ytv_vid3' AND event_type = 'play_complete'"
    ).fetchone()["n"]
    assert hist == 2
    conn.close()


# ---------------------------------------------------------------------------
# Management API routes
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path):
    app = create_app(data_dir=tmp_path / "data", enable_mdns=False)
    with TestClient(app) as c:
        yield c


def test_spotify_csv_route_validation(client) -> None:
    res = client.post("/api/cadence/import/spotify-csv", json={})
    assert res.status_code == 400

    res = client.post("/api/cadence/import/spotify-history", json={})
    assert res.status_code == 400

    # Bad zip content -> 400 from ValueError
    res = client.post(
        "/api/cadence/import/spotify-history",
        json={"contentBase64": base64.b64encode(b"not a zip at all").decode()},
    )
    assert res.status_code == 400


def test_spotify_history_route_import(client) -> None:
    entries = [
        {
            "ts": "2024-03-01 12:00:00",
            "master_metadata_track_name": "Route Song",
            "master_metadata_album_artist_name": "Route Artist",
            "ms_played": 70000,
            "skipped": False,
            "reason_end": "trackdone",
        }
    ]
    payload = base64.b64encode(_history_zip_bytes(entries)).decode()
    res = client.post("/api/cadence/import/spotify-history", json={"contentBase64": payload})
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["events"] == 1
    assert data["completed"] == 1


def test_spotify_csv_route_with_stubbed_importer(client) -> None:
    rt = client.app.state.runtime

    async def fake_reconcile(runtime, raw):
        return PlaylistPreview(
            previewId="pv_route",
            source="spotify_csv",
            sourceUrl="upload",
            name="Spotify Import",
            description="",
            coverArtUrl=None,
            totalTracks=len(raw.tracks),
            inLibraryCount=0,
            missingCount=len(raw.tracks),
            expiresAt=time.time() + 600,
            tracks=[],
        )

    async def fake_confirm(runtime, preview_id, **kwargs):
        return {
            "success": True,
            "playlistId": "ext_pl_route",
            "name": kwargs.get("custom_name") or "Spotify Import",
            "description": "",
            "trackCount": 0,
            "inLibraryCount": 0,
            "missingCount": 0,
            "autoDownloadEnqueued": 0,
        }

    rt.importer.reconcile_playlist = fake_reconcile
    rt.importer.confirm_import = fake_confirm

    res = client.post("/api/cadence/import/spotify-csv", json={"content": EXPORTIFY_CSV})
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["playlistId"] == "ext_pl_route"
    assert data["totalTracks"] == 2
    assert data["starredSeeded"] == 0


def test_ytm_import_taste_route(client) -> None:
    # No cookies file in the temp data dir; InnerTube probe degrades gracefully
    # to zero items rather than erroring.
    res = client.post("/api/cadence/ytm/import-taste")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["cookiesPresent"] is False
    assert "message" in data