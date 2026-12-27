from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.config import GatewayConfig, RuntimePaths, save_config
from cadence_gateway.library import LibraryStore, import_from_navidrome


def _build_fake_navidrome_db(db_path: Path, music_root: Path) -> None:
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE library (id INTEGER PRIMARY KEY, name TEXT, path TEXT);
        CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, name TEXT, is_admin INTEGER, created_at TEXT);
        CREATE TABLE artist (id TEXT PRIMARY KEY, name TEXT, sort_artist_name TEXT, mbz_artist_id TEXT, missing INTEGER, updated_at TEXT);
        CREATE TABLE album (id TEXT PRIMARY KEY, name TEXT, album_artist_id TEXT, album_artist TEXT, sort_album_name TEXT, min_year INTEGER, max_year INTEGER, genre TEXT, compilation INTEGER, song_count INTEGER, duration REAL, size INTEGER, embed_art_path TEXT, created_at TEXT, updated_at TEXT, missing INTEGER);
        CREATE TABLE media_file (id TEXT PRIMARY KEY, library_id INTEGER, path TEXT, title TEXT, album TEXT, album_id TEXT, artist TEXT, artist_id TEXT, album_artist TEXT, album_artist_id TEXT, genre TEXT, track_number INTEGER, disc_number INTEGER, year INTEGER, duration REAL, bit_rate INTEGER, sample_rate INTEGER, channels INTEGER, size INTEGER, suffix TEXT, has_cover_art INTEGER, compilation INTEGER, sort_title TEXT, lyrics TEXT, created_at TEXT, updated_at TEXT, missing INTEGER);
        CREATE TABLE playlist (id TEXT PRIMARY KEY, name TEXT, comment TEXT, owner_id TEXT, public INTEGER, song_count INTEGER, duration REAL, created_at TEXT, updated_at TEXT);
        CREATE TABLE playlist_tracks (id INTEGER PRIMARY KEY, playlist_id TEXT, media_file_id TEXT);
        CREATE TABLE annotation (user_id TEXT, item_id TEXT, item_type TEXT, starred INTEGER, starred_at TEXT, rating INTEGER, play_count INTEGER, play_date TEXT);
        """
    )
    con.execute("INSERT INTO library VALUES (1, 'Music', ?)", (str(music_root),))
    con.execute("INSERT INTO user VALUES ('u-uuid-1', 'Alice', 'Alice Smith', 0, '2026-01-01T00:00:00Z')")
    con.execute("INSERT INTO artist VALUES ('ar-1', 'Daft Punk', 'daft punk', '', 0, '2026-01-01T00:00:00Z')")
    con.execute(
        "INSERT INTO album VALUES ('al-1', 'Discovery', 'ar-1', 'Daft Punk', 'discovery', 2001, 2001, 'Electronic', 0, 1, 320.0, 20000000, '', '2026-01-01', '2026-01-01', 0)"
    )
    con.execute(
        "INSERT INTO media_file VALUES ('tr-1', 1, 'Daft Punk/Discovery/01 One More Time.flac', 'One More Time', 'Discovery', 'al-1', 'Daft Punk', 'ar-1', 'Daft Punk', 'ar-1', 'Electronic', 1, 1, 2001, 320.0, 900, 44100, 2, 20000000, 'flac', 1, 0, 'one more time', '', '2026-01-01', '2026-01-01', 0)"
    )
    # Missing track should be skipped
    con.execute(
        "INSERT INTO media_file VALUES ('tr-missing', 1, 'missing.flac', 'Ghost', 'Discovery', 'al-1', 'Daft Punk', 'ar-1', 'Daft Punk', 'ar-1', 'Electronic', 2, 1, 2001, 100.0, 320, 44100, 2, 1000, 'flac', 0, 0, 'ghost', '', '2026-01-01', '2026-01-01', 1)"
    )
    con.execute("INSERT INTO playlist VALUES ('pl-1', 'Favorites', 'Best tracks', 'u-uuid-1', 1, 1, 320.0, '2026-01-01', '2026-01-01')")
    con.execute("INSERT INTO playlist_tracks VALUES (1, 'pl-1', 'tr-1')")
    con.execute("INSERT INTO annotation VALUES ('u-uuid-1', 'tr-1', 'media_file', 1, '2026-01-02', 5, 3, '2026-01-03')")
    con.commit()
    con.close()


def test_import_from_navidrome_and_fts(tmp_path: Path) -> None:
    music_root = tmp_path / "Music"
    track_file = music_root / "Daft Punk" / "Discovery" / "01 One More Time.flac"
    track_file.parent.mkdir(parents=True, exist_ok=True)
    track_file.write_bytes(b"fakeflac")

    nav_db = tmp_path / "navidrome.db"
    _build_fake_navidrome_db(nav_db, music_root)

    lib = LibraryStore(tmp_path / "library.db")
    lib.open()
    try:
        res = import_from_navidrome(nav_db, lib)
        assert res["ok"] is True
        assert res["stats"]["tracks"] == 1
        assert res["stats"]["albums"] == 1
        assert res["stats"]["artists"] == 1
        assert res["stats"]["users"] == 1
        assert res["stats"]["playlists"] == 1
        assert res["stats"]["annotations"] == 1

        # Idempotent re-import
        res2 = import_from_navidrome(nav_db, lib)
        assert res2["stats"]["tracks"] == 1

        tr = lib.get_track("tr-1")
        assert tr is not None
        assert tr["abs_path"] == str(track_file)
        assert tr["mtime_ns"] > 0

        hits = lib.search_tracks("One More")
        assert [h["id"] for h in hits] == ["tr-1"]

        users = lib.list_users()
        assert [u["username"] for u in users] == ["alice"]
    finally:
        lib.close()


def test_library_status_endpoint(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    paths = RuntimePaths(data_dir)
    save_config(paths, GatewayConfig(mdnsEnabled=False))

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        resp = client.get("/api/cadence/library/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["libraryMode"] == "navidrome"
        assert "stats" in body
        assert body["stats"]["tracks"] == 0
