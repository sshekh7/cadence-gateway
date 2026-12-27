"""SQLite-backed local music library store with FTS5 search."""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS music_folders (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    is_default INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0,
    password_enc TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS artists (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sort_name TEXT NOT NULL DEFAULT '',
    mbz_artist_id TEXT NOT NULL DEFAULT '',
    album_count INTEGER NOT NULL DEFAULT 0,
    song_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS albums (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    artist_id TEXT NOT NULL DEFAULT '',
    artist_name TEXT NOT NULL DEFAULT '',
    sort_name TEXT NOT NULL DEFAULT '',
    min_year INTEGER NOT NULL DEFAULT 0,
    max_year INTEGER NOT NULL DEFAULT 0,
    genre TEXT NOT NULL DEFAULT '',
    compilation INTEGER NOT NULL DEFAULT 0,
    song_count INTEGER NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    embed_art_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tracks (
    id TEXT PRIMARY KEY,
    folder_id INTEGER NOT NULL DEFAULT 1,
    path TEXT NOT NULL,
    abs_path TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    album TEXT NOT NULL DEFAULT '',
    album_id TEXT NOT NULL DEFAULT '',
    artist TEXT NOT NULL DEFAULT '',
    artist_id TEXT NOT NULL DEFAULT '',
    album_artist TEXT NOT NULL DEFAULT '',
    album_artist_id TEXT NOT NULL DEFAULT '',
    genre TEXT NOT NULL DEFAULT '',
    track_number INTEGER NOT NULL DEFAULT 0,
    disc_number INTEGER NOT NULL DEFAULT 1,
    year INTEGER NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0,
    bit_rate INTEGER NOT NULL DEFAULT 0,
    sample_rate INTEGER NOT NULL DEFAULT 0,
    channels INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    suffix TEXT NOT NULL DEFAULT '',
    has_cover_art INTEGER NOT NULL DEFAULT 0,
    compilation INTEGER NOT NULL DEFAULT 0,
    sort_title TEXT NOT NULL DEFAULT '',
    lyrics TEXT NOT NULL DEFAULT '',
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS playlists (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT 'admin',
    public INTEGER NOT NULL DEFAULT 1,
    song_count INTEGER NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    PRIMARY KEY (playlist_id, position)
);

CREATE TABLE IF NOT EXISTS user_annotations (
    user_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    item_type TEXT NOT NULL,
    starred INTEGER NOT NULL DEFAULT 0,
    starred_at TEXT NOT NULL DEFAULT '',
    rating INTEGER NOT NULL DEFAULT 0,
    play_count INTEGER NOT NULL DEFAULT 0,
    play_date TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, item_id, item_type)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks (album_id, disc_number, track_number);
CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks (artist_id);
CREATE INDEX IF NOT EXISTS idx_tracks_abs_path ON tracks (abs_path);
CREATE INDEX IF NOT EXISTS idx_albums_artist ON albums (artist_id);
CREATE INDEX IF NOT EXISTS idx_annotations_user_starred ON user_annotations (user_id, item_type, starred);

CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
    track_id UNINDEXED,
    title,
    artist,
    album,
    genre
);
"""


class LibraryStore:
    """Thread-safe SQLite store for local tracks, albums, artists, playlists, and user annotations."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(_SCHEMA_SQL)
            self._migrate_columns(conn)
            conn.commit()
            self._conn = conn
            logger.info("LibraryStore opened at %s", self.db_path)

    @staticmethod
    def _migrate_columns(conn: sqlite3.Connection) -> None:
        mf_cols = {r["name"] for r in conn.execute("PRAGMA table_info(music_folders)").fetchall()}
        if "is_default" not in mf_cols:
            conn.execute("ALTER TABLE music_folders ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0")
        tr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tracks)").fetchall()}
        if "is_duplicate" not in tr_cols:
            conn.execute("ALTER TABLE tracks ADD COLUMN is_duplicate INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._require_conn().execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            conn = self._require_conn()
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            conn.commit()

    def stats(self) -> dict[str, int]:
        with self._lock:
            conn = self._require_conn()
            return {
                "folders": int(conn.execute("SELECT COUNT(*) FROM music_folders").fetchone()[0]),
                "users": int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]),
                "artists": int(conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0]),
                "albums": int(conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]),
                "tracks": int(conn.execute("SELECT COUNT(*) FROM tracks WHERE is_duplicate = 0").fetchone()[0]),
                "duplicates": int(conn.execute("SELECT COUNT(*) FROM tracks WHERE is_duplicate = 1").fetchone()[0]),
                "playlists": int(conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0]),
                "annotations": int(conn.execute("SELECT COUNT(*) FROM user_annotations").fetchone()[0]),
            }

    def list_folders(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._require_conn().execute(
                "SELECT id, name, path, is_default FROM music_folders ORDER BY is_default DESC, id ASC"
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "name": str(r["name"]),
                    "path": str(r["path"]),
                    "isDefault": bool(r["is_default"]),
                }
                for r in rows
            ]

    def add_folder(self, path: str, *, name: str | None = None, is_default: bool | None = None) -> dict[str, Any]:
        resolved = str(Path(path).expanduser().resolve())
        label = (name or Path(resolved).name or "Music").strip()
        with self._lock:
            conn = self._require_conn()
            existing = conn.execute("SELECT * FROM music_folders WHERE path = ?", (resolved,)).fetchone()
            if existing is not None:
                if is_default:
                    conn.execute("UPDATE music_folders SET is_default = 0")
                    conn.execute("UPDATE music_folders SET is_default = 1 WHERE id = ?", (existing["id"],))
                    conn.commit()
                row = conn.execute("SELECT * FROM music_folders WHERE id = ?", (existing["id"],)).fetchone()
                assert row is not None
                return {"id": int(row["id"]), "name": str(row["name"]), "path": str(row["path"]), "isDefault": bool(row["is_default"])}

            count = int(conn.execute("SELECT COUNT(*) FROM music_folders").fetchone()[0])
            make_default = (count == 0) if is_default is None else bool(is_default)
            if make_default:
                conn.execute("UPDATE music_folders SET is_default = 0")
            cur = conn.execute(
                "INSERT INTO music_folders (name, path, is_default) VALUES (?, ?, ?)",
                (label, resolved, 1 if make_default else 0),
            )
            conn.commit()
            return {"id": int(cur.lastrowid or 1), "name": label, "path": resolved, "isDefault": make_default}

    def set_default_folder(self, folder_id: int) -> bool:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT id FROM music_folders WHERE id = ?", (folder_id,)).fetchone()
            if row is None:
                return False
            conn.execute("UPDATE music_folders SET is_default = 0")
            conn.execute("UPDATE music_folders SET is_default = 1 WHERE id = ?", (folder_id,))
            conn.commit()
            return True

    def remove_folder(self, folder_id: int) -> bool:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT id, is_default FROM music_folders WHERE id = ?", (folder_id,)).fetchone()
            if row is None:
                return False
            was_default = bool(row["is_default"])
            conn.execute("DELETE FROM tracks WHERE folder_id = ?", (folder_id,))
            conn.execute("DELETE FROM music_folders WHERE id = ?", (folder_id,))
            if was_default:
                nxt = conn.execute("SELECT id FROM music_folders ORDER BY id ASC LIMIT 1").fetchone()
                if nxt is not None:
                    conn.execute("UPDATE music_folders SET is_default = 1 WHERE id = ?", (nxt["id"],))
            conn.commit()
            self.rebuild_fts()
            return True

    def rebuild_fts(self) -> None:
        with self._lock:
            conn = self._require_conn()
            conn.execute("DELETE FROM tracks_fts")
            conn.execute(
                "INSERT INTO tracks_fts (track_id, title, artist, album, genre) "
                "SELECT id, title, artist, album, genre FROM tracks WHERE is_duplicate = 0"
            )
            conn.commit()

    def search_tracks(self, query: str, limit: int = 25) -> list[dict[str, Any]]:
        tokens = [tok.strip().replace('"', "") for tok in (query or "").split() if tok.strip()]
        if not tokens:
            return []
        fts_expr = " ".join(f'"{tok}"*' for tok in tokens)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT t.*
                FROM tracks_fts f
                JOIN tracks t ON t.id = f.track_id
                WHERE tracks_fts MATCH ?
                LIMIT ?
                """,
                (fts_expr, max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_track(self, track_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._require_conn().execute(
                "SELECT * FROM tracks WHERE id = ?", (track_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_album(self, album_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._require_conn().execute(
                "SELECT * FROM albums WHERE id = ?", (album_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_artist(self, artist_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._require_conn().execute(
                "SELECT * FROM artists WHERE id = ?", (artist_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._require_conn().execute(
                """
                SELECT id, username, name, is_admin,
                       CASE WHEN password_enc != '' THEN 1 ELSE 0 END AS has_password,
                       created_at
                FROM users
                ORDER BY username ASC
                """
            ).fetchall()
            return [
                {
                    "id": str(r["id"]),
                    "username": str(r["username"]),
                    "name": str(r["name"] or r["username"]),
                    "isAdmin": bool(r["is_admin"]),
                    "hasPassword": bool(r["has_password"]),
                    "createdAt": str(r["created_at"] or ""),
                }
                for r in rows
            ]

    def get_user(self, username: str) -> dict[str, Any] | None:
        uname = (username or "").strip().lower()
        if not uname:
            return None
        with self._lock:
            row = self._require_conn().execute(
                "SELECT * FROM users WHERE username = ?", (uname,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_user(
        self,
        username: str,
        *,
        name: str | None = None,
        password_enc: str | None = None,
        is_admin: bool | None = None,
    ) -> dict[str, Any]:
        import uuid
        from datetime import datetime, timezone

        uname = (username or "").strip().lower()
        if not uname:
            raise ValueError("username is required")
        with self._lock:
            conn = self._require_conn()
            existing = conn.execute(
                "SELECT * FROM users WHERE username = ?", (uname,)
            ).fetchone()
            if existing is None:
                uid = str(uuid.uuid4())
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    INSERT INTO users (id, username, name, is_admin, password_enc, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uid,
                        uname,
                        (name or uname).strip(),
                        1 if is_admin else 0,
                        password_enc or "",
                        now_iso,
                    ),
                )
            else:
                new_name = (name if name is not None else str(existing["name"])).strip() or uname
                new_admin = (1 if is_admin else 0) if is_admin is not None else int(existing["is_admin"])
                new_pw = password_enc if password_enc is not None else str(existing["password_enc"] or "")
                conn.execute(
                    """
                    UPDATE users
                    SET name = ?, is_admin = ?, password_enc = ?
                    WHERE username = ?
                    """,
                    (new_name, new_admin, new_pw, uname),
                )
            conn.commit()
            row = conn.execute(
                """
                SELECT id, username, name, is_admin,
                       CASE WHEN password_enc != '' THEN 1 ELSE 0 END AS has_password,
                       created_at
                FROM users WHERE username = ?
                """,
                (uname,),
            ).fetchone()
            assert row is not None
            return {
                "id": str(row["id"]),
                "username": str(row["username"]),
                "name": str(row["name"] or row["username"]),
                "isAdmin": bool(row["is_admin"]),
                "hasPassword": bool(row["has_password"]),
                "createdAt": str(row["created_at"] or ""),
            }

    def delete_user(self, username: str) -> bool:
        uname = (username or "").strip().lower()
        if not uname or uname == "admin":
            return False
        with self._lock:
            conn = self._require_conn()
            cur = conn.execute("DELETE FROM users WHERE username = ?", (uname,))
            conn.commit()
            return int(cur.rowcount) > 0
