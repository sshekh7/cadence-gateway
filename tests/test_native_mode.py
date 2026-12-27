from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.config import GatewayConfig, RuntimePaths, save_config
from cadence_gateway.library import LibraryScanner, LibraryStore


def _seed_native_library(lib: LibraryStore, music_root: Path) -> str:
    audio_file = music_root / "Daft Punk" / "Discovery" / "01 - One More Time.mp3"
    audio_file.parent.mkdir(parents=True, exist_ok=True)
    audio_file.write_bytes(b"ID3_FAKE_MP3_PAYLOAD_1234567890")
    cover_file = audio_file.parent / "cover.jpg"
    cover_file.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")

    with lib._lock:
        conn = lib._require_conn()
        conn.execute("INSERT OR IGNORE INTO music_folders (id, name, path) VALUES (1, 'Music', ?)", (str(music_root),))
        conn.execute("INSERT INTO artists (id, name, sort_name, album_count, song_count) VALUES ('ar1', 'Daft Punk', 'daft punk', 1, 1)")
        conn.execute(
            "INSERT INTO albums (id, name, artist_id, artist_name, sort_name, min_year, max_year, genre, song_count, duration, size) "
            "VALUES ('al1', 'Discovery', 'ar1', 'Daft Punk', 'discovery', 2001, 2001, 'Electronic', 1, 320.0, 31)"
        )
        conn.execute(
            "INSERT INTO tracks (id, folder_id, path, abs_path, title, album, album_id, artist, artist_id, album_artist, album_artist_id, genre, track_number, disc_number, year, duration, bit_rate, size, suffix, has_cover_art) "
            "VALUES ('tr1', 1, 'Daft Punk/Discovery/01 - One More Time.mp3', ?, 'One More Time', 'Discovery', 'al1', 'Daft Punk', 'ar1', 'Daft Punk', 'ar1', 'Electronic', 1, 1, 2001, 320.0, 320, 31, 'mp3', 0)",
            (str(audio_file),),
        )
        conn.commit()
    lib.rebuild_fts()
    return "tr1"


def test_native_scanner_incremental_and_prune(tmp_path: Path) -> None:
    music_root = tmp_path / "Music"
    music_root.mkdir()
    f1 = music_root / "bad.mp3"
    f1.write_bytes(b"not-a-valid-mp3")
    old_ts = time.time() - 10
    os.utime(f1, (old_ts, old_ts))

    lib = LibraryStore(tmp_path / "library.db")
    lib.open()
    try:
        scanner = LibraryScanner(lib, fallback_dirs=[str(music_root)])
        # Unreadable file is safely skipped without crashing
        res = scanner.scan_all()
        assert res["scanned"] == 0

        # Pre-seeded track gets pruned if deleted on disk
        _seed_native_library(lib, music_root)
        real_file = Path(lib.get_track("tr1")["abs_path"])  # type: ignore[index]
        real_file.unlink()
        res2 = scanner.scan_all()
        assert res2["pruned"] == 1
        assert lib.get_track("tr1") is None
    finally:
        lib.close()


def test_native_subsonic_end_to_end_without_navidrome(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    music_root = tmp_path / "Music"
    paths = RuntimePaths(data_dir)
    save_config(
        paths,
        GatewayConfig(
            mdnsEnabled=False,
            libraryMode="native",
            navidromeUrl="http://127.0.0.1:59999",  # intentionally unreachable
        ),
    )

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        client.post("/api/cadence/users", json={"username": "admin", "password": "secret", "isAdmin": True})
        client.post("/api/cadence/users", json={"username": "alice", "password": "pw", "isAdmin": False})
        _seed_native_library(rt.library, music_root)

        q = "u=alice&p=pw&v=1.16.1&c=Cadence&f=json"

        # License & scan status
        assert client.get(f"/rest/getLicense.view?{q}").json()["subsonic-response"]["license"]["valid"] is True
        assert client.get(f"/rest/getScanStatus.view?{q}").json()["subsonic-response"]["scanStatus"]["count"] == 1

        # Folders, artists, indexes, genres, album list, search3
        assert len(client.get(f"/rest/getMusicFolders.view?{q}").json()["subsonic-response"]["musicFolders"]["musicFolder"]) == 1
        assert len(client.get(f"/rest/getArtists.view?{q}").json()["subsonic-response"]["artists"]["index"]) == 1
        assert len(client.get(f"/rest/getIndexes.view?{q}").json()["subsonic-response"]["indexes"]["index"]) == 1
        assert client.get(f"/rest/getGenres.view?{q}").json()["subsonic-response"]["genres"]["genre"][0]["value"] == "Electronic"
        assert len(client.get(f"/rest/getSongsByGenre.view?{q}&genre=Electronic").json()["subsonic-response"]["songsByGenre"]["song"]) == 1
        album_list = client.get(f"/rest/getAlbumList2.view?{q}&type=newest").json()["subsonic-response"]["albumList2"]["album"]
        assert album_list[0]["id"] == "al1"
        assert client.get(f"/rest/getAlbum.view?{q}&id=al1").json()["subsonic-response"]["album"]["song"][0]["id"] == "tr1"
        assert client.get(f"/rest/getArtist.view?{q}&id=ar1").json()["subsonic-response"]["artist"]["album"][0]["id"] == "al1"
        assert client.get(f"/rest/getSong.view?{q}&id=tr1").json()["subsonic-response"]["song"]["title"] == "One More Time"
        assert client.get(f"/rest/search3.view?{q}&query=One+More").json()["subsonic-response"]["searchResult3"]["song"][0]["id"] == "tr1"

        # Star/unstar/getStarred2 per user
        client.get(f"/rest/star.view?{q}&id=tr1")
        assert len(client.get(f"/rest/getStarred2.view?{q}").json()["subsonic-response"]["starred2"]["song"]) == 1
        admin_q = "u=admin&p=secret&v=1.16.1&c=Cadence&f=json"
        assert len(client.get(f"/rest/getStarred2.view?{admin_q}").json()["subsonic-response"]["starred2"]["song"]) == 0

        # Playlists CRUD
        pl_res = client.get(f"/rest/createPlaylist.view?{q}&name=Roadtrip&songId=tr1").json()
        pid = pl_res["subsonic-response"]["playlist"]["id"]
        pls = client.get(f"/rest/getPlaylists.view?{q}").json()["subsonic-response"]["playlists"]["playlist"]
        assert pid in [p["id"] for p in pls]
        assert len(client.get(f"/rest/getPlaylist.view?{q}&id={pid}").json()["subsonic-response"]["playlist"]["entry"]) == 1
        client.get(f"/rest/updatePlaylist.view?{q}&playlistId={pid}&songIndexToRemove=0")
        assert len(client.get(f"/rest/getPlaylist.view?{q}&id={pid}").json()["subsonic-response"]["playlist"]["entry"]) == 0
        client.get(f"/rest/deletePlaylist.view?{q}&id={pid}")
        pls_after = client.get(f"/rest/getPlaylists.view?{q}").json()["subsonic-response"]["playlists"]["playlist"]
        assert pid not in [p["id"] for p in pls_after]

        # Stream full + byte range + cover art
        full_stream = client.get(f"/rest/stream.view?{q}&id=tr1")
        assert full_stream.status_code == 200
        assert full_stream.content.startswith(b"ID3_FAKE_MP3")

        range_stream = client.get(f"/rest/stream.view?{q}&id=tr1", headers={"Range": "bytes=0-2"})
        assert range_stream.status_code == 206
        assert range_stream.content == b"ID3"

        cov = client.get(f"/rest/getCoverArt.view?{q}&id=al1")
        assert cov.status_code == 200
        assert cov.content.startswith(b"\xff\xd8\xff\xe0")


def test_multi_folder_default_and_song_dedup(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    dir_a = tmp_path / "MusicA"
    dir_b = tmp_path / "MusicB"
    dir_a.mkdir()
    dir_b.mkdir()
    paths = RuntimePaths(data_dir)
    save_config(paths, GatewayConfig(mdnsEnabled=False, libraryMode="native", slskd={"libraryDir": ""}))

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        r1 = client.post("/api/cadence/library/folders", json={"path": str(dir_a)})
        assert r1.status_code == 200
        assert r1.json()["folder"]["isDefault"] is True
        assert r1.json()["downloadsDir"] == str(dir_a / "Cadence Downloads")

        r2 = client.post("/api/cadence/library/folders", json={"path": str(dir_b)})
        assert r2.status_code == 200
        assert r2.json()["folder"]["isDefault"] is False
        fid_b = r2.json()["folder"]["id"]

        # Switching default updates downloadsDir to <dir_b>/Cadence Downloads
        r3 = client.post(f"/api/cadence/library/folders/{fid_b}/default")
        assert r3.status_code == 200
        assert r3.json()["downloadsDir"] == str(dir_b / "Cadence Downloads")

        # Seed same song in both folders (MP3 in dir_a, FLAC in dir_b)
        with rt.library._lock:
            conn = rt.library._require_conn()
            conn.execute("INSERT INTO artists (id, name) VALUES ('ar1', 'Daft Punk')")
            conn.execute("INSERT INTO albums (id, name, artist_id, artist_name) VALUES ('al1', 'Discovery', 'ar1', 'Daft Punk')")
            conn.execute(
                "INSERT INTO tracks (id, folder_id, path, abs_path, title, album, album_id, artist, artist_id, duration, bit_rate, size, suffix) "
                "VALUES ('t_mp3', 1, 'a.mp3', ?, 'One More Time', 'Discovery', 'al1', 'Daft Punk', 'ar1', 320.0, 320, 5000000, 'mp3')",
                (str(dir_a / "a.mp3"),),
            )
            conn.execute(
                "INSERT INTO tracks (id, folder_id, path, abs_path, title, album, album_id, artist, artist_id, duration, bit_rate, size, suffix) "
                "VALUES ('t_flac', ?, 'b.flac', ?, 'One More Time', 'Discovery', 'al1', 'Daft Punk', 'ar1', 320.0, 950, 25000000, 'flac')",
                (fid_b, str(dir_b / "b.flac")),
            )
            dups = rt.scanner._dedupe_tracks(conn)
            rt.scanner._recompute_aggregates(conn)
            conn.commit()
        rt.library.rebuild_fts()

        assert dups == 1
        stats = rt.library.stats()
        assert stats["tracks"] == 1
        assert stats["duplicates"] == 1
        # Canonical copy is the lossless FLAC
        hits = rt.library.search_tracks("One More Time")
        assert [h["id"] for h in hits] == ["t_flac"]


def test_native_lyrics_scrobble_directory_and_rating(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    data_dir = tmp_path / "data"
    music_root = tmp_path / "Music"
    paths = RuntimePaths(data_dir)
    save_config(paths, GatewayConfig(mdnsEnabled=False, libraryMode="native", navidromeUrl="http://127.0.0.1:59999"))

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        client.post("/api/cadence/users", json={"username": "alice", "password": "pw", "isAdmin": False})
        _seed_native_library(rt.library, music_root)

        q = "u=alice&p=pw&v=1.16.1&c=Cadence&f=json"

        # getMusicDirectory (folder -> artist -> album)
        assert client.get(f"/rest/getMusicDirectory.view?{q}&id=1").json()["subsonic-response"]["directory"]["child"][0]["id"] == "al1"
        assert client.get(f"/rest/getMusicDirectory.view?{q}&id=ar1").json()["subsonic-response"]["directory"]["child"][0]["id"] == "al1"
        assert client.get(f"/rest/getMusicDirectory.view?{q}&id=al1").json()["subsonic-response"]["directory"]["child"][0]["id"] == "tr1"

        # scrobble submission updates library.db user_annotations.play_count
        sc = client.get(f"/rest/scrobble.view?{q}&id=tr1&submission=true")
        assert sc.status_code == 200
        with rt.library._lock:
            row = rt.library._require_conn().execute(
                "SELECT play_count FROM user_annotations WHERE user_id = 'alice' AND item_id = 'tr1' AND item_type = 'media_file'"
            ).fetchone()
            assert row is not None and row["play_count"] == 1

        # setRating
        assert client.get(f"/rest/setRating.view?{q}&id=tr1&rating=5").json()["subsonic-response"]["status"] == "ok"

        # getPlayQueue empty in native mode
        assert client.get(f"/rest/getPlayQueue.view?{q}").json()["subsonic-response"]["playQueue"]["entry"] == []

        # getLyricsBySongId resolves local track artist/title from library.db
        rt.catalog.lyrics.get_lyrics = AsyncMock(  # type: ignore[method-assign]
            return_value={"synced": True, "lines": [{"start": 0, "value": "One more time"}], "plain": "One more time"}
        )
        lyr = client.get(f"/rest/getLyricsBySongId.view?{q}&id=tr1").json()["subsonic-response"]
        assert lyr["lyricsList"]["structuredLyrics"][0]["displayTitle"] == "One More Time"
        assert lyr["lyricsList"]["structuredLyrics"][0]["line"][0]["value"] == "One more time"
