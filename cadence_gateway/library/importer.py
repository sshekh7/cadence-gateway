"""One-time / idempotent importer from Navidrome's SQLite database into LibraryStore."""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cadence_gateway.library.store import LibraryStore

logger = logging.getLogger(__name__)


def _safe_stat_mtime_ns(path_str: str) -> int:
    try:
        return os.stat(path_str).st_mtime_ns
    except OSError:
        return 0


def import_from_navidrome(nav_db_path: Path, library: LibraryStore) -> dict[str, Any]:
    """Copy Navidrome users, folders, artists, albums, tracks, playlists, and annotations.

    Preserves all Navidrome entity IDs so existing Subsonic clients, offline caches,
    and TasteStore history remain 100% compatible.
    """
    if not nav_db_path.is_file():
        raise FileNotFoundError(f"Navidrome DB not found: {nav_db_path}")

    src = sqlite3.connect(f"file:{nav_db_path}?mode=ro", uri=True, timeout=5.0)
    src.row_factory = sqlite3.Row
    try:
        folders = src.execute("SELECT id, name, path FROM library").fetchall()
        folder_map = {int(r["id"]): str(r["path"]) for r in folders}

        users = src.execute(
            "SELECT id, user_name, name, is_admin, created_at FROM user"
        ).fetchall()
        user_id_to_name = {
            str(r["id"]): (str(r["user_name"] or "admin").strip().lower() or "admin")
            for r in users
        }

        artists = src.execute(
            "SELECT id, name, sort_artist_name, mbz_artist_id, updated_at FROM artist WHERE COALESCE(missing, 0) = 0"
        ).fetchall()

        albums = src.execute(
            """
            SELECT id, name, album_artist_id, album_artist, sort_album_name,
                   min_year, max_year, genre, compilation, song_count, duration,
                   size, embed_art_path, created_at, updated_at
            FROM album
            WHERE COALESCE(missing, 0) = 0
            """
        ).fetchall()

        tracks = src.execute(
            """
            SELECT id, library_id, path, title, album, album_id, artist, artist_id,
                   album_artist, album_artist_id, genre, track_number, disc_number,
                   year, duration, bit_rate, sample_rate, channels, size, suffix,
                   has_cover_art, compilation, sort_title, lyrics, created_at, updated_at
            FROM media_file
            WHERE COALESCE(missing, 0) = 0
            """
        ).fetchall()

        playlists = src.execute(
            "SELECT id, name, comment, owner_id, public, song_count, duration, created_at, updated_at FROM playlist"
        ).fetchall()

        pl_tracks = src.execute(
            "SELECT id, playlist_id, media_file_id FROM playlist_tracks ORDER BY playlist_id, id"
        ).fetchall()

        annotations = src.execute(
            "SELECT user_id, item_id, item_type, starred, starred_at, rating, play_count, play_date FROM annotation"
        ).fetchall()
    finally:
        src.close()

    with library._lock:
        conn = library._require_conn()

        for r in folders:
            conn.execute(
                "INSERT OR REPLACE INTO music_folders (id, name, path) VALUES (?, ?, ?)",
                (int(r["id"]), str(r["name"] or "Music"), str(r["path"])),
            )

        for r in users:
            uname = str(r["user_name"] or "admin").strip().lower() or "admin"
            conn.execute(
                """
                INSERT INTO users (id, username, name, is_admin, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    username = excluded.username,
                    name = excluded.name,
                    is_admin = excluded.is_admin
                """,
                (
                    str(r["id"]),
                    uname,
                    str(r["name"] or uname),
                    1 if r["is_admin"] else 0,
                    str(r["created_at"] or ""),
                ),
            )

        # Precompute artist song/album counts from imported tracks/albums
        artist_songs: dict[str, int] = {}
        artist_albums: dict[str, set[str]] = {}
        for t in tracks:
            aid = str(t["artist_id"] or "")
            if aid:
                artist_songs[aid] = artist_songs.get(aid, 0) + 1
                if t["album_id"]:
                    artist_albums.setdefault(aid, set()).add(str(t["album_id"]))

        for r in artists:
            aid = str(r["id"])
            conn.execute(
                """
                INSERT OR REPLACE INTO artists
                    (id, name, sort_name, mbz_artist_id, album_count, song_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    str(r["name"] or "Unknown Artist"),
                    str(r["sort_artist_name"] or ""),
                    str(r["mbz_artist_id"] or ""),
                    len(artist_albums.get(aid, ())),
                    artist_songs.get(aid, 0),
                    str(r["updated_at"] or ""),
                ),
            )

        for r in albums:
            conn.execute(
                """
                INSERT OR REPLACE INTO albums
                    (id, name, artist_id, artist_name, sort_name, min_year, max_year,
                     genre, compilation, song_count, duration, size, embed_art_path,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(r["id"]),
                    str(r["name"] or "Unknown Album"),
                    str(r["album_artist_id"] or ""),
                    str(r["album_artist"] or ""),
                    str(r["sort_album_name"] or ""),
                    int(r["min_year"] or 0),
                    int(r["max_year"] or 0),
                    str(r["genre"] or ""),
                    1 if r["compilation"] else 0,
                    int(r["song_count"] or 0),
                    float(r["duration"] or 0.0),
                    int(r["size"] or 0),
                    str(r["embed_art_path"] or ""),
                    str(r["created_at"] or ""),
                    str(r["updated_at"] or ""),
                ),
            )

        for r in tracks:
            fid = int(r["library_id"] or 1)
            rel_path = str(r["path"] or "")
            root = folder_map.get(fid, "")
            abs_path = str(Path(root) / rel_path) if root and rel_path else rel_path
            mtime_ns = _safe_stat_mtime_ns(abs_path) if abs_path else 0
            conn.execute(
                """
                INSERT OR REPLACE INTO tracks
                    (id, folder_id, path, abs_path, title, album, album_id, artist,
                     artist_id, album_artist, album_artist_id, genre, track_number,
                     disc_number, year, duration, bit_rate, sample_rate, channels,
                     size, suffix, has_cover_art, compilation, sort_title, lyrics,
                     mtime_ns, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(r["id"]),
                    fid,
                    rel_path,
                    abs_path,
                    str(r["title"] or ""),
                    str(r["album"] or ""),
                    str(r["album_id"] or ""),
                    str(r["artist"] or ""),
                    str(r["artist_id"] or ""),
                    str(r["album_artist"] or ""),
                    str(r["album_artist_id"] or ""),
                    str(r["genre"] or ""),
                    int(r["track_number"] or 0),
                    int(r["disc_number"] or 1),
                    int(r["year"] or 0),
                    float(r["duration"] or 0.0),
                    int(r["bit_rate"] or 0),
                    int(r["sample_rate"] or 0),
                    int(r["channels"] or 0),
                    int(r["size"] or 0),
                    str(r["suffix"] or ""),
                    1 if r["has_cover_art"] else 0,
                    1 if r["compilation"] else 0,
                    str(r["sort_title"] or ""),
                    str(r["lyrics"] or ""),
                    mtime_ns,
                    str(r["created_at"] or ""),
                    str(r["updated_at"] or ""),
                ),
            )

        for r in playlists:
            owner = user_id_to_name.get(str(r["owner_id"] or ""), "admin")
            conn.execute(
                """
                INSERT OR REPLACE INTO playlists
                    (id, name, comment, owner, public, song_count, duration, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(r["id"]),
                    str(r["name"] or ""),
                    str(r["comment"] or ""),
                    owner,
                    1 if r["public"] else 0,
                    int(r["song_count"] or 0),
                    float(r["duration"] or 0.0),
                    str(r["created_at"] or ""),
                    str(r["updated_at"] or ""),
                ),
            )

        # Group playlist_tracks per playlist to assign sequential 0-based positions
        pos_by_pl: dict[str, int] = {}
        conn.execute("DELETE FROM playlist_tracks")
        for r in pl_tracks:
            pid = str(r["playlist_id"])
            pos = pos_by_pl.get(pid, 0)
            pos_by_pl[pid] = pos + 1
            conn.execute(
                "INSERT OR REPLACE INTO playlist_tracks (playlist_id, position, track_id) VALUES (?, ?, ?)",
                (pid, pos, str(r["media_file_id"])),
            )

        for r in annotations:
            uname = user_id_to_name.get(str(r["user_id"] or ""), str(r["user_id"] or "admin").lower())
            conn.execute(
                """
                INSERT OR REPLACE INTO user_annotations
                    (user_id, item_id, item_type, starred, starred_at, rating, play_count, play_date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uname,
                    str(r["item_id"]),
                    str(r["item_type"] or "media_file"),
                    1 if r["starred"] else 0,
                    str(r["starred_at"] or ""),
                    int(r["rating"] or 0),
                    int(r["play_count"] or 0),
                    str(r["play_date"] or ""),
                ),
            )

        imported_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('navidrome_imported_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (imported_at,),
        )
        conn.commit()

    library.rebuild_fts()
    stats = library.stats()
    logger.info("Imported Navidrome DB (%s) into library.db: %s", nav_db_path, stats)
    return {"ok": True, "importedAt": imported_at, "navidromeDbPath": str(nav_db_path), "stats": stats}
