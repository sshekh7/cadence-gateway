"""SQLite-backed taste telemetry, skip detection, co-play graph, and similarity cache."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Literal

from cadence_gateway.catalog.blending import clean_search_text

HALF_LIFE_SECONDS = 14.0 * 86400.0
SESSION_EDGE_WINDOW_SECONDS = 1800.0
DEFAULT_SIMILAR_CACHE_TTL_SECONDS = 86400.0


def _norm_user(user_id: str | None) -> str:
    return (user_id or "admin").strip().lower() or "admin"


def _decay_factor(age_seconds: float) -> float:
    """Compute exponential recency weight with a 14-day half-life."""
    if age_seconds <= 0:
        return 1.0
    return math.exp(-math.log(2.0) * (age_seconds / HALF_LIFE_SECONDS))


class TasteStore:
    """Persistent WAL-mode SQLite store for listening events, taste scores, and similarity graph."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def open(self) -> None:
        """Open SQLite connection, enable WAL mode, and ensure schema exists."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if self._conn is not None:
                return
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            self._create_schema(conn)
            self._conn = conn

    def close(self) -> None:
        """Close the underlying SQLite connection cleanly."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS play_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'admin',
                track_id TEXT NOT NULL,
                artist_norm TEXT NOT NULL DEFAULT '',
                title_norm TEXT NOT NULL DEFAULT '',
                genre_norm TEXT NOT NULL DEFAULT '',
                event_type TEXT NOT NULL,
                elapsed_sec REAL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_play_events_track_ts ON play_events(track_id, ts DESC);
            CREATE INDEX IF NOT EXISTS idx_play_events_ts ON play_events(ts DESC);

            CREATE TABLE IF NOT EXISTS track_stats (
                user_id TEXT NOT NULL DEFAULT 'admin',
                track_id TEXT NOT NULL,
                artist TEXT NOT NULL DEFAULT '',
                artist_norm TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                title_norm TEXT NOT NULL DEFAULT '',
                album TEXT NOT NULL DEFAULT '',
                genre TEXT NOT NULL DEFAULT '',
                genre_norm TEXT NOT NULL DEFAULT '',
                duration INTEGER NOT NULL DEFAULT 0,
                year INTEGER NOT NULL DEFAULT 0,
                play_count INTEGER NOT NULL DEFAULT 0,
                complete_count INTEGER NOT NULL DEFAULT 0,
                skip_count INTEGER NOT NULL DEFAULT 0,
                starred INTEGER NOT NULL DEFAULT 0,
                last_played_at REAL NOT NULL DEFAULT 0,
                last_completed_at REAL NOT NULL DEFAULT 0,
                last_skipped_at REAL NOT NULL DEFAULT 0,
                last_served_at REAL NOT NULL DEFAULT 0,
                affinity_score REAL NOT NULL DEFAULT 0,
                meta_json TEXT,
                PRIMARY KEY (user_id, track_id)
            );
            CREATE INDEX IF NOT EXISTS idx_track_stats_affinity ON track_stats(affinity_score DESC);
            CREATE INDEX IF NOT EXISTS idx_track_stats_artist ON track_stats(artist_norm);

            CREATE TABLE IF NOT EXISTS artist_stats (
                user_id TEXT NOT NULL DEFAULT 'admin',
                artist_norm TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                play_count INTEGER NOT NULL DEFAULT 0,
                complete_count INTEGER NOT NULL DEFAULT 0,
                skip_count INTEGER NOT NULL DEFAULT 0,
                star_count INTEGER NOT NULL DEFAULT 0,
                last_played_at REAL NOT NULL DEFAULT 0,
                affinity_score REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, artist_norm)
            );
            CREATE INDEX IF NOT EXISTS idx_artist_stats_affinity ON artist_stats(affinity_score DESC);

            CREATE TABLE IF NOT EXISTS genre_stats (
                user_id TEXT NOT NULL DEFAULT 'admin',
                genre_norm TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                play_count INTEGER NOT NULL DEFAULT 0,
                complete_count INTEGER NOT NULL DEFAULT 0,
                skip_count INTEGER NOT NULL DEFAULT 0,
                last_played_at REAL NOT NULL DEFAULT 0,
                affinity_score REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, genre_norm)
            );

            CREATE TABLE IF NOT EXISTS co_play_edges (
                user_id TEXT NOT NULL DEFAULT 'admin',
                source_track_id TEXT NOT NULL,
                target_track_id TEXT NOT NULL,
                weight REAL NOT NULL DEFAULT 1.0,
                last_seen_at REAL NOT NULL,
                PRIMARY KEY (user_id, source_track_id, target_track_id)
            );
            CREATE INDEX IF NOT EXISTS idx_co_play_source ON co_play_edges(source_track_id, weight DESC);

            CREATE TABLE IF NOT EXISTS similarity_cache (
                seed_key TEXT PRIMARY KEY,
                candidates_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS active_sessions (
                client_key TEXT PRIMARY KEY,
                user_id TEXT NOT NULL DEFAULT 'admin',
                track_id TEXT NOT NULL,
                started_at REAL NOT NULL,
                duration_sec INTEGER NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        TasteStore._migrate_control_columns(conn)
        TasteStore._migrate_user_columns(conn)
        conn.commit()

    @staticmethod
    def _migrate_control_columns(conn: sqlite3.Connection) -> None:
        """Idempotent additive migration: banned/manual_boost console control columns."""
        for table in ("track_stats", "artist_stats"):
            existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if "banned" not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN banned INTEGER NOT NULL DEFAULT 0")
            if "manual_boost" not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN manual_boost REAL NOT NULL DEFAULT 0.0")

    @staticmethod
    def _migrate_user_columns(conn: sqlite3.Connection) -> None:
        """Idempotent migration: add user_id scoping and composite PKs for multi-account taste."""
        pe_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(play_events)").fetchall()}
        if "user_id" not in pe_cols:
            conn.execute("ALTER TABLE play_events ADD COLUMN user_id TEXT NOT NULL DEFAULT 'admin'")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_play_events_user_ts ON play_events(user_id, ts DESC)")

        sess_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(active_sessions)").fetchall()}
        if "user_id" not in sess_cols:
            conn.execute("ALTER TABLE active_sessions ADD COLUMN user_id TEXT NOT NULL DEFAULT 'admin'")

        ts_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(track_stats)").fetchall()}
        if "user_id" not in ts_cols:
            conn.executescript(
                """
                CREATE TABLE track_stats_v2 (
                    user_id TEXT NOT NULL DEFAULT 'admin',
                    track_id TEXT NOT NULL,
                    artist TEXT NOT NULL DEFAULT '',
                    artist_norm TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    title_norm TEXT NOT NULL DEFAULT '',
                    album TEXT NOT NULL DEFAULT '',
                    genre TEXT NOT NULL DEFAULT '',
                    genre_norm TEXT NOT NULL DEFAULT '',
                    duration INTEGER NOT NULL DEFAULT 0,
                    year INTEGER NOT NULL DEFAULT 0,
                    play_count INTEGER NOT NULL DEFAULT 0,
                    complete_count INTEGER NOT NULL DEFAULT 0,
                    skip_count INTEGER NOT NULL DEFAULT 0,
                    starred INTEGER NOT NULL DEFAULT 0,
                    last_played_at REAL NOT NULL DEFAULT 0,
                    last_completed_at REAL NOT NULL DEFAULT 0,
                    last_skipped_at REAL NOT NULL DEFAULT 0,
                    last_served_at REAL NOT NULL DEFAULT 0,
                    affinity_score REAL NOT NULL DEFAULT 0,
                    meta_json TEXT,
                    banned INTEGER NOT NULL DEFAULT 0,
                    manual_boost REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (user_id, track_id)
                );
                INSERT INTO track_stats_v2
                SELECT 'admin', track_id, artist, artist_norm, title, title_norm, album,
                       genre, genre_norm, duration, year, play_count, complete_count,
                       skip_count, starred, last_played_at, last_completed_at,
                       last_skipped_at, last_served_at, affinity_score, meta_json,
                       banned, manual_boost
                FROM track_stats;
                DROP TABLE track_stats;
                ALTER TABLE track_stats_v2 RENAME TO track_stats;
                CREATE INDEX IF NOT EXISTS idx_track_stats_affinity ON track_stats(affinity_score DESC);
                CREATE INDEX IF NOT EXISTS idx_track_stats_artist ON track_stats(artist_norm);
                """
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_track_stats_user_aff ON track_stats(user_id, affinity_score DESC)")

        ar_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(artist_stats)").fetchall()}
        if "user_id" not in ar_cols:
            conn.executescript(
                """
                CREATE TABLE artist_stats_v2 (
                    user_id TEXT NOT NULL DEFAULT 'admin',
                    artist_norm TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    play_count INTEGER NOT NULL DEFAULT 0,
                    complete_count INTEGER NOT NULL DEFAULT 0,
                    skip_count INTEGER NOT NULL DEFAULT 0,
                    star_count INTEGER NOT NULL DEFAULT 0,
                    last_played_at REAL NOT NULL DEFAULT 0,
                    affinity_score REAL NOT NULL DEFAULT 0,
                    banned INTEGER NOT NULL DEFAULT 0,
                    manual_boost REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (user_id, artist_norm)
                );
                INSERT INTO artist_stats_v2
                SELECT 'admin', artist_norm, display_name, play_count, complete_count,
                       skip_count, star_count, last_played_at, affinity_score,
                       banned, manual_boost
                FROM artist_stats;
                DROP TABLE artist_stats;
                ALTER TABLE artist_stats_v2 RENAME TO artist_stats;
                CREATE INDEX IF NOT EXISTS idx_artist_stats_affinity ON artist_stats(affinity_score DESC);
                """
            )

        ge_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(genre_stats)").fetchall()}
        if "user_id" not in ge_cols:
            conn.executescript(
                """
                CREATE TABLE genre_stats_v2 (
                    user_id TEXT NOT NULL DEFAULT 'admin',
                    genre_norm TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    play_count INTEGER NOT NULL DEFAULT 0,
                    complete_count INTEGER NOT NULL DEFAULT 0,
                    skip_count INTEGER NOT NULL DEFAULT 0,
                    last_played_at REAL NOT NULL DEFAULT 0,
                    affinity_score REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (user_id, genre_norm)
                );
                INSERT INTO genre_stats_v2
                SELECT 'admin', genre_norm, display_name, play_count, complete_count,
                       skip_count, last_played_at, affinity_score
                FROM genre_stats;
                DROP TABLE genre_stats;
                ALTER TABLE genre_stats_v2 RENAME TO genre_stats;
                """
            )

        cp_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(co_play_edges)").fetchall()}
        if "user_id" not in cp_cols:
            conn.executescript(
                """
                CREATE TABLE co_play_edges_v2 (
                    user_id TEXT NOT NULL DEFAULT 'admin',
                    source_track_id TEXT NOT NULL,
                    target_track_id TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 1.0,
                    last_seen_at REAL NOT NULL,
                    PRIMARY KEY (user_id, source_track_id, target_track_id)
                );
                INSERT INTO co_play_edges_v2
                SELECT 'admin', source_track_id, target_track_id, weight, last_seen_at
                FROM co_play_edges;
                DROP TABLE co_play_edges;
                ALTER TABLE co_play_edges_v2 RENAME TO co_play_edges;
                CREATE INDEX IF NOT EXISTS idx_co_play_source ON co_play_edges(source_track_id, weight DESC);
                """
            )

    def list_users(self) -> list[str]:
        """Return all known user_ids with taste history."""
        with self._lock:
            conn = self._require_conn()
            users: set[str] = {"admin"}
            for tbl in ("track_stats", "play_events"):
                for r in conn.execute(f"SELECT DISTINCT user_id FROM {tbl}").fetchall():
                    u = str(r[0] or "").strip().lower()
                    if u:
                        users.add(u)
            return sorted(users)

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    @staticmethod
    def _extract_fields(track_id: str, meta: dict[str, Any] | None) -> dict[str, Any]:
        m = meta or {}
        artist = str(m.get("artist") or "")
        title = str(m.get("title") or "")
        album = str(m.get("album") or "")
        genre = str(m.get("genre") or "")
        try:
            duration = int(m.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0
        try:
            year = int(m.get("year") or 0)
        except (TypeError, ValueError):
            year = 0
        return {
            "track_id": track_id,
            "artist": artist,
            "artist_norm": clean_search_text(artist),
            "title": title,
            "title_norm": clean_search_text(title),
            "album": album,
            "genre": genre,
            "genre_norm": clean_search_text(genre),
            "duration": duration,
            "year": year,
            "meta_json": json.dumps(m, ensure_ascii=False) if m else None,
        }

    def _ensure_track_row(self, conn: sqlite3.Connection, fields: dict[str, Any], user_id: str = "admin") -> None:
        uid = _norm_user(user_id)
        conn.execute(
            """
            INSERT INTO track_stats (
                user_id, track_id, artist, artist_norm, title, title_norm, album,
                genre, genre_norm, duration, year, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, track_id) DO UPDATE SET
                artist = CASE WHEN excluded.artist != '' THEN excluded.artist ELSE track_stats.artist END,
                artist_norm = CASE WHEN excluded.artist_norm != '' THEN excluded.artist_norm ELSE track_stats.artist_norm END,
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE track_stats.title END,
                title_norm = CASE WHEN excluded.title_norm != '' THEN excluded.title_norm ELSE track_stats.title_norm END,
                album = CASE WHEN excluded.album != '' THEN excluded.album ELSE track_stats.album END,
                genre = CASE WHEN excluded.genre != '' THEN excluded.genre ELSE track_stats.genre END,
                genre_norm = CASE WHEN excluded.genre_norm != '' THEN excluded.genre_norm ELSE track_stats.genre_norm END,
                duration = CASE WHEN excluded.duration > 0 THEN excluded.duration ELSE track_stats.duration END,
                year = CASE WHEN excluded.year > 0 THEN excluded.year ELSE track_stats.year END,
                meta_json = COALESCE(excluded.meta_json, track_stats.meta_json)
            """,
            (
                uid,
                fields["track_id"],
                fields["artist"],
                fields["artist_norm"],
                fields["title"],
                fields["title_norm"],
                fields["album"],
                fields["genre"],
                fields["genre_norm"],
                fields["duration"],
                fields["year"],
                fields["meta_json"],
            ),
        )

    def _ensure_artist_row(self, conn: sqlite3.Connection, artist_norm: str, display_name: str, user_id: str = "admin") -> None:
        if not artist_norm:
            return
        uid = _norm_user(user_id)
        conn.execute(
            """
            INSERT INTO artist_stats (user_id, artist_norm, display_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, artist_norm) DO UPDATE SET
                display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE artist_stats.display_name END
            """,
            (uid, artist_norm, display_name),
        )

    def _ensure_genre_row(self, conn: sqlite3.Connection, genre_norm: str, display_name: str, user_id: str = "admin") -> None:
        if not genre_norm:
            return
        uid = _norm_user(user_id)
        conn.execute(
            """
            INSERT INTO genre_stats (user_id, genre_norm, display_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, genre_norm) DO UPDATE SET
                display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE genre_stats.display_name END
            """,
            (uid, genre_norm, display_name),
        )

    def upsert_track_metadata(self, track_id: str, track_meta: dict[str, Any] | None, *, user_id: str = "admin") -> None:
        """Backfill track/artist/genre metadata without altering play counts or active sessions."""
        if not track_id or not isinstance(track_meta, dict):
            return
        uid = _norm_user(user_id)
        fields = self._extract_fields(track_id, track_meta)
        with self._lock:
            conn = self._require_conn()
            self._ensure_track_row(conn, fields, uid)
            self._ensure_artist_row(conn, fields["artist_norm"], fields["artist"], uid)
            self._ensure_genre_row(conn, fields["genre_norm"], fields["genre"], uid)
            conn.commit()

    def on_scrobble(
        self,
        track_id: str,
        *,
        submission: bool,
        client_key: str = "default",
        user_id: str = "admin",
        track_meta: dict[str, Any] | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Record a Subsonic scrobble ping/submission and infer early skips + session co-play edges."""
        if not track_id:
            return {"inferred_skip": None, "co_play_edge": None}

        uid = _norm_user(user_id)
        ts = now_epoch if now_epoch is not None else time.time()
        fields = self._extract_fields(track_id, track_meta)
        inferred_skip: str | None = None
        co_play_edge: tuple[str, str] | None = None

        with self._lock:
            conn = self._require_conn()
            self._ensure_track_row(conn, fields, uid)
            self._ensure_artist_row(conn, fields["artist_norm"], fields["artist"], uid)
            self._ensure_genre_row(conn, fields["genre_norm"], fields["genre"], uid)

            if not submission:
                # Check previous active track on this client for skip vs co-play transition
                prev = conn.execute(
                    "SELECT track_id, started_at, duration_sec, completed FROM active_sessions WHERE client_key = ?",
                    (client_key,),
                ).fetchone()

                if prev and prev["track_id"] != track_id:
                    prev_id = str(prev["track_id"])
                    elapsed = ts - float(prev["started_at"])
                    prev_dur = int(prev["duration_sec"] or 0)
                    skip_cutoff = min(30.0, max(10.0, (prev_dur or 180) * 0.35))

                    if int(prev["completed"]) == 0 and 0 < elapsed < skip_cutoff:
                        # Inferred early skip!
                        inferred_skip = prev_id
                        prev_row = conn.execute(
                            "SELECT artist_norm, title_norm, genre_norm FROM track_stats WHERE user_id = ? AND track_id = ?",
                            (uid, prev_id),
                        ).fetchone()
                        prev_art = prev_row["artist_norm"] if prev_row else ""
                        prev_tit = prev_row["title_norm"] if prev_row else ""
                        prev_gen = prev_row["genre_norm"] if prev_row else ""
                        conn.execute(
                            """
                            INSERT INTO play_events (user_id, track_id, artist_norm, title_norm, genre_norm, event_type, elapsed_sec, ts)
                            VALUES (?, ?, ?, ?, ?, 'skip_early', ?, ?)
                            """,
                            (uid, prev_id, prev_art, prev_tit, prev_gen, elapsed, ts),
                        )
                        conn.execute(
                            """
                            UPDATE track_stats
                            SET skip_count = skip_count + 1,
                                last_skipped_at = ?,
                                affinity_score = affinity_score - 1.5
                            WHERE user_id = ? AND track_id = ?
                            """,
                            (ts, uid, prev_id),
                        )
                        if prev_art:
                            conn.execute(
                                """
                                UPDATE artist_stats
                                SET skip_count = skip_count + 1,
                                    affinity_score = affinity_score - 0.8
                                WHERE user_id = ? AND artist_norm = ?
                                """,
                                (uid, prev_art),
                            )
                        if prev_gen:
                            conn.execute(
                                """
                                UPDATE genre_stats
                                SET skip_count = skip_count + 1,
                                    affinity_score = affinity_score - 0.4
                                WHERE user_id = ? AND genre_norm = ?
                                """,
                                (uid, prev_gen),
                            )
                    elif int(prev["completed"]) == 1 and 0 <= elapsed <= SESSION_EDGE_WINDOW_SECONDS:
                        # Positive session transition A -> B
                        co_play_edge = (prev_id, track_id)
                        conn.execute(
                            """
                            INSERT INTO co_play_edges (user_id, source_track_id, target_track_id, weight, last_seen_at)
                            VALUES (?, ?, ?, 1.0, ?)
                            ON CONFLICT(user_id, source_track_id, target_track_id) DO UPDATE SET
                                weight = co_play_edges.weight + 1.0,
                                last_seen_at = excluded.last_seen_at
                            """,
                            (uid, prev_id, track_id, ts),
                        )

                # Update active session & record play_start
                conn.execute(
                    """
                    INSERT INTO active_sessions (client_key, user_id, track_id, started_at, duration_sec, completed)
                    VALUES (?, ?, ?, ?, ?, 0)
                    ON CONFLICT(client_key) DO UPDATE SET
                        user_id = excluded.user_id,
                        track_id = excluded.track_id,
                        started_at = excluded.started_at,
                        duration_sec = excluded.duration_sec,
                        completed = 0
                    """,
                    (client_key, uid, track_id, ts, fields["duration"]),
                )
                conn.execute(
                    """
                    INSERT INTO play_events (user_id, track_id, artist_norm, title_norm, genre_norm, event_type, ts)
                    VALUES (?, ?, ?, ?, ?, 'play_start', ?)
                    """,
                    (uid, track_id, fields["artist_norm"], fields["title_norm"], fields["genre_norm"], ts),
                )
                conn.execute(
                    """
                    UPDATE track_stats
                    SET play_count = play_count + 1,
                        last_played_at = ?,
                        affinity_score = affinity_score + 0.4
                    WHERE user_id = ? AND track_id = ?
                    """,
                    (ts, uid, track_id),
                )
                if fields["artist_norm"]:
                    conn.execute(
                        """
                        UPDATE artist_stats
                        SET play_count = play_count + 1,
                            last_played_at = ?,
                            affinity_score = affinity_score + 0.3
                        WHERE user_id = ? AND artist_norm = ?
                        """,
                        (ts, uid, fields["artist_norm"]),
                    )
                if fields["genre_norm"]:
                    conn.execute(
                        """
                        UPDATE genre_stats
                        SET play_count = play_count + 1,
                            last_played_at = ?,
                            affinity_score = affinity_score + 0.2
                        WHERE user_id = ? AND genre_norm = ?
                        """,
                        (ts, uid, fields["genre_norm"]),
                    )
            else:
                # submission=True -> track crossed 50% / 240s threshold
                conn.execute(
                    """
                    UPDATE active_sessions
                    SET completed = 1
                    WHERE client_key = ? AND track_id = ?
                    """,
                    (client_key, track_id),
                )
                conn.execute(
                    """
                    INSERT INTO play_events (user_id, track_id, artist_norm, title_norm, genre_norm, event_type, ts)
                    VALUES (?, ?, ?, ?, ?, 'play_complete', ?)
                    """,
                    (uid, track_id, fields["artist_norm"], fields["title_norm"], fields["genre_norm"], ts),
                )
                conn.execute(
                    """
                    UPDATE track_stats
                    SET complete_count = complete_count + 1,
                        last_completed_at = ?,
                        affinity_score = affinity_score + 1.5
                    WHERE user_id = ? AND track_id = ?
                    """,
                    (ts, uid, track_id),
                )
                if fields["artist_norm"]:
                    conn.execute(
                        """
                        UPDATE artist_stats
                        SET complete_count = complete_count + 1,
                            affinity_score = affinity_score + 1.0
                        WHERE user_id = ? AND artist_norm = ?
                        """,
                        (uid, fields["artist_norm"]),
                    )
                if fields["genre_norm"]:
                    conn.execute(
                        """
                        UPDATE genre_stats
                        SET complete_count = complete_count + 1,
                            affinity_score = affinity_score + 0.6
                        WHERE user_id = ? AND genre_norm = ?
                        """,
                        (uid, fields["genre_norm"]),
                    )

            conn.commit()

        return {"inferred_skip": inferred_skip, "co_play_edge": co_play_edge}

    def on_star(
        self,
        track_id: str,
        *,
        is_starred: bool,
        user_id: str = "admin",
        track_meta: dict[str, Any] | None = None,
        now_epoch: float | None = None,
    ) -> None:
        """Record star/unstar taste feedback for any local or virtual track."""
        if not track_id:
            return
        uid = _norm_user(user_id)
        ts = now_epoch if now_epoch is not None else time.time()
        fields = self._extract_fields(track_id, track_meta)

        with self._lock:
            conn = self._require_conn()
            self._ensure_track_row(conn, fields, uid)
            self._ensure_artist_row(conn, fields["artist_norm"], fields["artist"], uid)

            prev = conn.execute(
                "SELECT starred FROM track_stats WHERE user_id = ? AND track_id = ?",
                (uid, track_id),
            ).fetchone()
            was_starred = bool(prev["starred"]) if prev else False

            if is_starred and not was_starred:
                conn.execute(
                    "UPDATE track_stats SET starred = 1, affinity_score = affinity_score + 3.0 WHERE user_id = ? AND track_id = ?",
                    (uid, track_id),
                )
                if fields["artist_norm"]:
                    conn.execute(
                        "UPDATE artist_stats SET star_count = star_count + 1, affinity_score = affinity_score + 2.0 WHERE user_id = ? AND artist_norm = ?",
                        (uid, fields["artist_norm"]),
                    )
            elif not is_starred and was_starred:
                conn.execute(
                    "UPDATE track_stats SET starred = 0, affinity_score = affinity_score - 3.0 WHERE user_id = ? AND track_id = ?",
                    (uid, track_id),
                )
                if fields["artist_norm"]:
                    conn.execute(
                        "UPDATE artist_stats SET star_count = MAX(0, star_count - 1), affinity_score = affinity_score - 2.0 WHERE user_id = ? AND artist_norm = ?",
                        (uid, fields["artist_norm"]),
                    )

            conn.execute(
                """
                INSERT INTO play_events (user_id, track_id, artist_norm, title_norm, genre_norm, event_type, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    track_id,
                    fields["artist_norm"],
                    fields["title_norm"],
                    fields["genre_norm"],
                    "star" if is_starred else "unstar",
                    ts,
                ),
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Import seeding (Blueprint Micro-Step 6: YTM / Spotify importers)
    # ------------------------------------------------------------------

    IMPORT_EVENT_TYPES: tuple[str, ...] = ("play_start", "play_complete", "skip_early", "star")

    def import_play_event(
        self,
        track_id: str,
        *,
        event_type: str,
        artist: str = "",
        title: str = "",
        album: str = "",
        genre: str = "",
        duration: int = 0,
        elapsed_sec: float | None = None,
        ts: float | None = None,
        user_id: str = "admin",
    ) -> None:
        """Seed a historical playback event at an explicit timestamp.

        Mirrors the stats/affinity deltas used by live scrobbles so imported
        history participates in decay, ranking, and console views identically.
        """
        if not track_id:
            return
        if event_type not in self.IMPORT_EVENT_TYPES:
            raise ValueError(f"Unknown import event type: {event_type!r}")
        uid = _norm_user(user_id)
        when = float(ts) if ts is not None else time.time()
        fields = self._extract_fields(
            track_id,
            {"artist": artist, "title": title, "album": album, "genre": genre, "duration": duration},
        )

        with self._lock:
            conn = self._require_conn()
            self._ensure_track_row(conn, fields, user_id=uid)
            self._ensure_artist_row(conn, fields["artist_norm"], fields["artist"], user_id=uid)
            if fields["genre_norm"]:
                self._ensure_genre_row(conn, fields["genre_norm"], fields["genre"], user_id=uid)

            if event_type == "play_start":
                conn.execute(
                    """
                    INSERT INTO play_events (user_id, track_id, artist_norm, title_norm, genre_norm, event_type, ts)
                    VALUES (?, ?, ?, ?, ?, 'play_start', ?)
                    """,
                    (uid, track_id, fields["artist_norm"], fields["title_norm"], fields["genre_norm"], when),
                )
                conn.execute(
                    """
                    UPDATE track_stats
                    SET play_count = play_count + 1,
                        last_played_at = MAX(last_played_at, ?),
                        affinity_score = affinity_score + 0.4
                    WHERE user_id = ? AND track_id = ?
                    """,
                    (when, uid, track_id),
                )
                if fields["artist_norm"]:
                    conn.execute(
                        """
                        UPDATE artist_stats
                        SET play_count = play_count + 1,
                            last_played_at = MAX(last_played_at, ?),
                            affinity_score = affinity_score + 0.3
                        WHERE user_id = ? AND artist_norm = ?
                        """,
                        (when, uid, fields["artist_norm"]),
                    )
            elif event_type == "play_complete":
                conn.execute(
                    """
                    INSERT INTO play_events (user_id, track_id, artist_norm, title_norm, genre_norm, event_type, elapsed_sec, ts)
                    VALUES (?, ?, ?, ?, ?, 'play_complete', ?, ?)
                    """,
                    (
                        uid,
                        track_id,
                        fields["artist_norm"],
                        fields["title_norm"],
                        fields["genre_norm"],
                        elapsed_sec,
                        when,
                    ),
                )
                conn.execute(
                    """
                    UPDATE track_stats
                    SET complete_count = complete_count + 1,
                        last_completed_at = MAX(last_completed_at, ?),
                        last_played_at = MAX(last_played_at, ?),
                        affinity_score = affinity_score + 1.5
                    WHERE user_id = ? AND track_id = ?
                    """,
                    (when, when, uid, track_id),
                )
                if fields["artist_norm"]:
                    conn.execute(
                        """
                        UPDATE artist_stats
                        SET complete_count = complete_count + 1,
                            affinity_score = affinity_score + 1.0
                        WHERE user_id = ? AND artist_norm = ?
                        """,
                        (uid, fields["artist_norm"]),
                    )
            elif event_type == "skip_early":
                conn.execute(
                    """
                    INSERT INTO play_events (user_id, track_id, artist_norm, title_norm, genre_norm, event_type, elapsed_sec, ts)
                    VALUES (?, ?, ?, ?, ?, 'skip_early', ?, ?)
                    """,
                    (
                        uid,
                        track_id,
                        fields["artist_norm"],
                        fields["title_norm"],
                        fields["genre_norm"],
                        elapsed_sec,
                        when,
                    ),
                )
                conn.execute(
                    """
                    UPDATE track_stats
                    SET skip_count = skip_count + 1,
                        last_skipped_at = MAX(last_skipped_at, ?),
                        last_played_at = MAX(last_played_at, ?),
                        affinity_score = affinity_score - 1.5
                    WHERE user_id = ? AND track_id = ?
                    """,
                    (when, when, uid, track_id),
                )
                if fields["artist_norm"]:
                    conn.execute(
                        """
                        UPDATE artist_stats
                        SET skip_count = skip_count + 1,
                            affinity_score = affinity_score - 0.8
                        WHERE user_id = ? AND artist_norm = ?
                        """,
                        (uid, fields["artist_norm"]),
                    )
            else:  # star — idempotent per track (liked-music imports repeat)
                prev = conn.execute(
                    "SELECT starred FROM track_stats WHERE user_id = ? AND track_id = ?",
                    (uid, track_id),
                ).fetchone()
                already = bool(prev and prev["starred"])
                if not already:
                    conn.execute(
                        """
                        INSERT INTO play_events (user_id, track_id, artist_norm, title_norm, genre_norm, event_type, ts)
                        VALUES (?, ?, ?, ?, ?, 'star', ?)
                        """,
                        (uid, track_id, fields["artist_norm"], fields["title_norm"], fields["genre_norm"], when),
                    )
                    conn.execute(
                        "UPDATE track_stats SET starred = 1, affinity_score = affinity_score + 3.0 WHERE user_id = ? AND track_id = ?",
                        (uid, track_id),
                    )
                    if fields["artist_norm"]:
                        conn.execute(
                            "UPDATE artist_stats SET star_count = star_count + 1, affinity_score = affinity_score + 2.0 WHERE user_id = ? AND artist_norm = ?",
                            (uid, fields["artist_norm"]),
                        )

            conn.commit()

    def import_co_play_edge(
        self,
        source_track_id: str,
        target_track_id: str,
        *,
        ts: float | None = None,
        user_id: str = "admin",
    ) -> None:
        """Seed a co-play graph edge between two consecutively completed tracks."""
        if not source_track_id or not target_track_id or source_track_id == target_track_id:
            return
        uid = _norm_user(user_id)
        when = float(ts) if ts is not None else time.time()
        with self._lock:
            conn = self._require_conn()
            conn.execute(
                """
                INSERT INTO co_play_edges (user_id, source_track_id, target_track_id, weight, last_seen_at)
                VALUES (?, ?, ?, 1.0, ?)
                ON CONFLICT(user_id, source_track_id, target_track_id) DO UPDATE SET
                    weight = co_play_edges.weight + 1.0,
                    last_seen_at = MAX(co_play_edges.last_seen_at, excluded.last_seen_at)
                """,
                (uid, source_track_id, target_track_id, when),
            )
            conn.commit()

    def mark_served(self, track_ids: list[str], now_epoch: float | None = None, *, user_id: str = "admin") -> None:
        """Stamp last_served_at on recommended tracks to prevent repetitive back-to-back recommendations."""
        clean_ids = [str(tid) for tid in track_ids if tid]
        if not clean_ids:
            return
        uid = _norm_user(user_id)
        ts = now_epoch if now_epoch is not None else time.time()
        with self._lock:
            conn = self._require_conn()
            for tid in clean_ids:
                conn.execute(
                    """
                    INSERT INTO track_stats (user_id, track_id, last_served_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id, track_id) DO UPDATE SET last_served_at = excluded.last_served_at
                    """,
                    (uid, tid, ts),
                )
            conn.commit()

    def get_cached_similar(
        self,
        seed_key: str,
        *,
        max_age_sec: float = DEFAULT_SIMILAR_CACHE_TTL_SECONDS,
        now_epoch: float | None = None,
    ) -> list[dict[str, Any]] | None:
        """Return cached similarity candidates if fresh."""
        if not seed_key:
            return None
        ts = now_epoch if now_epoch is not None else time.time()
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT candidates_json, updated_at FROM similarity_cache WHERE seed_key = ?",
                (seed_key,),
            ).fetchone()
            if not row:
                return None
            if (ts - float(row["updated_at"])) > max_age_sec:
                return None
            try:
                parsed = json.loads(row["candidates_json"])
                return parsed if isinstance(parsed, list) else None
            except Exception:
                return None

    def set_cached_similar(
        self,
        seed_key: str,
        candidates: list[dict[str, Any]],
        *,
        now_epoch: float | None = None,
    ) -> None:
        """Persist raw similarity candidates for fast <20ms subsequent lookups."""
        if not seed_key or not candidates:
            return
        ts = now_epoch if now_epoch is not None else time.time()
        payload = json.dumps(candidates, ensure_ascii=False)
        with self._lock:
            conn = self._require_conn()
            conn.execute(
                """
                INSERT INTO similarity_cache (seed_key, candidates_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(seed_key) DO UPDATE SET
                    candidates_json = excluded.candidates_json,
                    updated_at = excluded.updated_at
                """,
                (seed_key, payload, ts),
            )
            conn.commit()

    def get_co_play_neighbors(
        self,
        seed_track_id: str,
        limit: int = 20,
        *,
        user_id: str = "admin",
    ) -> list[tuple[str, float]]:
        """Return target track IDs most frequently completed before transitioning to them."""
        if not seed_track_id:
            return []
        uid = _norm_user(user_id)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT target_track_id, weight
                FROM co_play_edges
                WHERE user_id = ? AND source_track_id = ?
                ORDER BY weight DESC, last_seen_at DESC
                LIMIT ?
                """,
                (uid, seed_track_id, limit),
            ).fetchall()
            return [(str(r["target_track_id"]), float(r["weight"])) for r in rows]

    def get_track_stat(self, track_id: str, *, user_id: str = "admin") -> dict[str, Any] | None:
        if not track_id:
            return None
        uid = _norm_user(user_id)
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT * FROM track_stats WHERE user_id = ? AND track_id = ?",
                (uid, track_id),
            ).fetchone()
            return dict(row) if row else None

    def get_artist_stat(self, artist_name: str, *, user_id: str = "admin") -> dict[str, Any] | None:
        norm = clean_search_text(artist_name)
        if not norm:
            return None
        uid = _norm_user(user_id)
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT * FROM artist_stats WHERE user_id = ? AND artist_norm = ?",
                (uid, norm),
            ).fetchone()
            return dict(row) if row else None

    def get_ranking_context(
        self,
        track_ids: list[str],
        artist_names: list[str],
        *,
        seed_track_id: str | None = None,
        now_epoch: float | None = None,
        user_id: str = "admin",
    ) -> dict[str, Any]:
        """Batch-fetch track stats, artist stats, genre stats, and co-play weights in one lock."""
        uid = _norm_user(user_id)
        ts = now_epoch if now_epoch is not None else time.time()
        clean_tids = list({str(t) for t in track_ids if t})
        clean_arts = list({clean_search_text(a) for a in artist_names if a})

        track_map: dict[str, dict[str, Any]] = {}
        artist_map: dict[str, dict[str, Any]] = {}
        genre_map: dict[str, dict[str, Any]] = {}
        co_play_map: dict[str, float] = {}

        with self._lock:
            conn = self._require_conn()

            if clean_tids:
                placeholders = ",".join("?" for _ in clean_tids)
                rows = conn.execute(
                    f"SELECT * FROM track_stats WHERE user_id = ? AND track_id IN ({placeholders})",
                    [uid, *clean_tids],
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    age = max(0.0, ts - float(d.get("last_played_at") or ts))
                    d["decayed_affinity"] = float(d.get("affinity_score") or 0.0) * (0.4 + 0.6 * _decay_factor(age))
                    track_map[str(d["track_id"])] = d

            if clean_arts:
                placeholders = ",".join("?" for _ in clean_arts)
                rows = conn.execute(
                    f"SELECT * FROM artist_stats WHERE user_id = ? AND artist_norm IN ({placeholders})",
                    [uid, *clean_arts],
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    age = max(0.0, ts - float(d.get("last_played_at") or ts))
                    d["decayed_affinity"] = float(d.get("affinity_score") or 0.0) * (0.4 + 0.6 * _decay_factor(age))
                    artist_map[str(d["artist_norm"])] = d

            g_rows = conn.execute("SELECT * FROM genre_stats WHERE user_id = ?", (uid,)).fetchall()
            for r in g_rows:
                d = dict(r)
                genre_map[str(d["genre_norm"])] = d

            if seed_track_id:
                c_rows = conn.execute(
                    "SELECT target_track_id, weight FROM co_play_edges WHERE user_id = ? AND source_track_id = ?",
                    (uid, seed_track_id),
                ).fetchall()
                for r in c_rows:
                    co_play_map[str(r["target_track_id"])] = float(r["weight"])

        return {
            "tracks": track_map,
            "artists": artist_map,
            "genres": genre_map,
            "co_play": co_play_map,
            "now": ts,
        }

    @staticmethod
    def _attach_cover_art(row: dict[str, Any]) -> dict[str, Any]:
        cov: str | None = None
        raw_meta = row.get("meta_json")
        if isinstance(raw_meta, str) and raw_meta:
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict) and parsed.get("coverArt"):
                    cov = str(parsed["coverArt"])
            except Exception:
                pass
        if not cov:
            tid = str(row.get("track_id") or "")
            if tid.startswith("ext_ytv_"):
                cov = f"ext_cov_ytv_{tid.removeprefix('ext_ytv_')}"
        row["cover_art"] = cov
        return row

    def get_top_tracks(
        self,
        limit: int = 30,
        *,
        min_affinity: float = 0.5,
        user_id: str = "admin",
    ) -> list[dict[str, Any]]:
        """Return highest-affinity tracks with parsed meta_json when available."""
        uid = _norm_user(user_id)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM track_stats
                WHERE user_id = ? AND affinity_score >= ? AND title != ''
                ORDER BY affinity_score DESC, complete_count DESC, last_played_at DESC
                LIMIT ?
                """,
                (uid, min_affinity, limit),
            ).fetchall()
            return [self._attach_cover_art(dict(r)) for r in rows]

    def get_top_artists(self, limit: int = 10, *, user_id: str = "admin") -> list[dict[str, Any]]:
        uid = _norm_user(user_id)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM artist_stats
                WHERE user_id = ? AND affinity_score > 0 AND display_name != ''
                ORDER BY affinity_score DESC, complete_count DESC
                LIMIT ?
                """,
                (uid, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_top_genres(self, limit: int = 5, *, user_id: str = "admin") -> list[dict[str, Any]]:
        uid = _norm_user(user_id)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM genre_stats
                WHERE user_id = ? AND affinity_score > 0 AND display_name != ''
                ORDER BY affinity_score DESC, complete_count DESC
                LIMIT ?
                """,
                (uid, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_all_cached_similar_pools(self, limit: int = 25) -> list[dict[str, Any]]:
        """Return recently cached similarity candidates across seeds for Discover Mix generation."""
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT candidates_json FROM similarity_cache ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    parsed = json.loads(r["candidates_json"])
                    if isinstance(parsed, list):
                        out.extend(c for c in parsed if isinstance(c, dict))
                except Exception:
                    continue
            return out

    def stats_summary(self, *, user_id: str | None = None) -> dict[str, int]:
        """Return lightweight counts for diagnostics and dashboard."""
        with self._lock:
            conn = self._require_conn()
            if user_id is not None:
                uid = _norm_user(user_id)
                events = conn.execute("SELECT COUNT(*) FROM play_events WHERE user_id = ?", (uid,)).fetchone()[0]
                tracks = conn.execute("SELECT COUNT(*) FROM track_stats WHERE user_id = ?", (uid,)).fetchone()[0]
                artists = conn.execute("SELECT COUNT(*) FROM artist_stats WHERE user_id = ?", (uid,)).fetchone()[0]
                edges = conn.execute("SELECT COUNT(*) FROM co_play_edges WHERE user_id = ?", (uid,)).fetchone()[0]
            else:
                events = conn.execute("SELECT COUNT(*) FROM play_events").fetchone()[0]
                tracks = conn.execute("SELECT COUNT(*) FROM track_stats").fetchone()[0]
                artists = conn.execute("SELECT COUNT(*) FROM artist_stats").fetchone()[0]
                edges = conn.execute("SELECT COUNT(*) FROM co_play_edges").fetchone()[0]
            sim_cached = conn.execute("SELECT COUNT(*) FROM similarity_cache").fetchone()[0]
            return {
                "events": int(events),
                "tracks": int(tracks),
                "artists": int(artists),
                "coPlayEdges": int(edges),
                "similarCached": int(sim_cached),
            }

    # ------------------------------------------------------------------
    # Desktop Console control/history layer (Blueprint Micro-Step 1)
    # ------------------------------------------------------------------

    TRACK_OVERRIDE_ACTIONS: tuple[str, ...] = ("forgive_skips", "ban", "unban", "boost", "reset_boost", "remove")
    ARTIST_OVERRIDE_ACTIONS: tuple[str, ...] = ("ban", "unban", "forgive_skips", "boost", "reset_boost")
    MANUAL_BOOST_VALUE: float = 25.0
    SESSION_EVENT_TYPES: tuple[str, ...] = ("play_start", "play_complete", "skip_early", "star")
    _TASTE_TRACK_SORTS: dict[str, str] = {
        "affinity": "affinity_score DESC, last_played_at DESC",
        "recent": "last_played_at DESC, affinity_score DESC",
        "skips": "skip_count DESC, last_skipped_at DESC",
        "plays": "play_count DESC, last_played_at DESC",
    }

    def get_history(
        self,
        limit: int = 100,
        offset: int = 0,
        event_type: str | None = None,
        *,
        user_id: str = "admin",
    ) -> list[dict[str, Any]]:
        """Return recent play events joined with track metadata for the console timeline."""
        uid = _norm_user(user_id)
        with self._lock:
            conn = self._require_conn()
            query = """
                SELECT
                    pe.id AS id,
                    pe.track_id AS track_id,
                    COALESCE(NULLIF(ts.artist, ''), pe.artist_norm) AS artist,
                    COALESCE(NULLIF(ts.title, ''), pe.title_norm) AS title,
                    COALESCE(NULLIF(ts.album, ''), '') AS album,
                    COALESCE(NULLIF(ts.genre, ''), pe.genre_norm) AS genre,
                    pe.event_type AS event_type,
                    pe.elapsed_sec AS elapsed_sec,
                    pe.ts AS ts,
                    COALESCE(ts.starred, 0) AS starred,
                    COALESCE(ts.banned, 0) AS banned,
                    ts.meta_json AS meta_json
                FROM play_events pe
                LEFT JOIN track_stats ts ON ts.user_id = pe.user_id AND ts.track_id = pe.track_id
                WHERE pe.user_id = ?
            """
            params: list[Any] = [uid]
            if event_type:
                query += " AND pe.event_type = ?"
                params.append(str(event_type))
            query += " ORDER BY pe.ts DESC LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
            rows = conn.execute(query, params).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = self._attach_cover_art(dict(r))
                d.pop("meta_json", None)
                out.append(d)
            return out

    def get_sessions(
        self,
        limit: int = 20,
        gap_seconds: float = 1800.0,
        *,
        user_id: str = "admin",
    ) -> list[dict[str, Any]]:
        """Group playback events into chronological sessions split by inactivity gaps (newest first)."""
        uid = _norm_user(user_id)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT id, track_id, artist_norm, title_norm, genre_norm, event_type, elapsed_sec, ts
                FROM play_events
                WHERE user_id = ?
                ORDER BY ts ASC
                """,
                (uid,),
            ).fetchall()

        events = [dict(r) for r in rows if str(r["event_type"]) in self.SESSION_EVENT_TYPES]

        sessions: list[dict[str, Any]] = []
        current: list[dict[str, Any]] = []
        prev_ts: float | None = None
        for ev in events:
            ts_val = float(ev["ts"])
            if current and prev_ts is not None and (ts_val - prev_ts) > gap_seconds:
                sessions.append(self._build_session(current))
                current = []
            current.append(ev)
            prev_ts = ts_val
        if current:
            sessions.append(self._build_session(current))

        sessions.reverse()
        return sessions[: max(0, int(limit))]

    @staticmethod
    def _build_session(events: list[dict[str, Any]]) -> dict[str, Any]:
        started = float(events[0]["ts"])
        ended = float(events[-1]["ts"])
        track_ids = {str(e["track_id"]) for e in events}
        return {
            "sessionId": f"sess_{int(started)}_{len(events)}",
            "startedAt": started,
            "endedAt": ended,
            "trackCount": len(track_ids),
            "completedCount": sum(1 for e in events if e["event_type"] == "play_complete"),
            "skipCount": sum(1 for e in events if e["event_type"] == "skip_early"),
            "events": events,
        }

    def list_taste_tracks(
        self,
        limit: int = 100,
        offset: int = 0,
        sort: str = "affinity",
        search: str = "",
        filter_mode: str = "all",
        *,
        user_id: str = "admin",
    ) -> dict[str, Any]:
        """Searchable/filterable/sortable taste track listing for the console Taste page."""
        uid = _norm_user(user_id)
        order = self._TASTE_TRACK_SORTS.get(sort, self._TASTE_TRACK_SORTS["affinity"])
        where_parts: list[str] = ["user_id = ?"]
        params: list[Any] = [uid]
        if filter_mode == "starred":
            where_parts.append("starred = 1")
        elif filter_mode == "skipped":
            where_parts.append("skip_count > 0")
        elif filter_mode == "banned":
            where_parts.append("banned = 1")
        elif filter_mode == "boosted":
            where_parts.append("manual_boost > 0")
        if search:
            like = f"%{search}%"
            where_parts.append("(artist LIKE ? OR title LIKE ? OR album LIKE ?)")
            params.extend([like, like, like])
        where_sql = f" WHERE {' AND '.join(where_parts)}"

        with self._lock:
            conn = self._require_conn()
            total = int(conn.execute(f"SELECT COUNT(*) FROM track_stats{where_sql}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM track_stats{where_sql} ORDER BY {order} LIMIT ? OFFSET ?",
                [*params, int(limit), int(offset)],
            ).fetchall()
            return {"tracks": [self._attach_cover_art(dict(r)) for r in rows], "total": total}

    def list_taste_artists(self, limit: int = 100, search: str = "", *, user_id: str = "admin") -> list[dict[str, Any]]:
        """Searchable artist listing for the console Taste page."""
        uid = _norm_user(user_id)
        where_parts = ["user_id = ?"]
        params: list[Any] = [uid]
        if search:
            like = f"%{search}%"
            where_parts.append("(display_name LIKE ? OR artist_norm LIKE ?)")
            params.extend([like, like])
        where_sql = f" WHERE {' AND '.join(where_parts)}"
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                f"SELECT * FROM artist_stats{where_sql} ORDER BY affinity_score DESC, display_name ASC LIMIT ?",
                [*params, int(limit)],
            ).fetchall()
            return [dict(r) for r in rows]

    def set_track_override(
        self,
        track_id: str,
        *,
        action: Literal["forgive_skips", "ban", "unban", "boost", "reset_boost", "remove"],
        user_id: str = "admin",
    ) -> dict[str, Any]:
        """Apply a manual console control to a tracked track and return its updated stats."""
        if action not in self.TRACK_OVERRIDE_ACTIONS:
            raise ValueError(f"Unknown track override action: {action!r}")
        if not track_id:
            raise ValueError("track_id is required")
        uid = _norm_user(user_id)

        with self._lock:
            conn = self._require_conn()

            if action == "remove":
                cur = conn.execute("DELETE FROM track_stats WHERE user_id = ? AND track_id = ?", (uid, track_id))
                conn.execute("DELETE FROM play_events WHERE user_id = ? AND track_id = ?", (uid, track_id))
                conn.execute(
                    "DELETE FROM co_play_edges WHERE user_id = ? AND (source_track_id = ? OR target_track_id = ?)",
                    (uid, track_id, track_id),
                )
                conn.commit()
                return {"ok": True, "action": action, "trackId": track_id, "removed": int(cur.rowcount) > 0}

            row = conn.execute("SELECT * FROM track_stats WHERE user_id = ? AND track_id = ?", (uid, track_id)).fetchone()
            if row is None:
                raise KeyError(f"No track_stats row for {track_id!r}")

            if action == "forgive_skips":
                baseline = self._recompute_track_affinity(row)
                conn.execute(
                    "UPDATE track_stats SET skip_count = 0, last_skipped_at = 0, affinity_score = ? WHERE user_id = ? AND track_id = ?",
                    (baseline, uid, track_id),
                )
            elif action == "ban":
                conn.execute("UPDATE track_stats SET banned = 1 WHERE user_id = ? AND track_id = ?", (uid, track_id))
            elif action == "unban":
                conn.execute("UPDATE track_stats SET banned = 0 WHERE user_id = ? AND track_id = ?", (uid, track_id))
            elif action == "boost":
                conn.execute(
                    "UPDATE track_stats SET manual_boost = ? WHERE user_id = ? AND track_id = ?",
                    (self.MANUAL_BOOST_VALUE, uid, track_id),
                )
            elif action == "reset_boost":
                conn.execute("UPDATE track_stats SET manual_boost = 0.0 WHERE user_id = ? AND track_id = ?", (uid, track_id))

            conn.commit()
            updated = conn.execute("SELECT * FROM track_stats WHERE user_id = ? AND track_id = ?", (uid, track_id)).fetchone()
            return {
                "ok": True,
                "action": action,
                "trackId": track_id,
                "stat": dict(updated) if updated is not None else None,
            }

    @staticmethod
    def _recompute_track_affinity(row: sqlite3.Row) -> float:
        """Positive-only affinity baseline: play_start (+0.4) + play_complete (+1.5) + star (+3.0)."""
        play = int(row["play_count"] or 0)
        complete = int(row["complete_count"] or 0)
        starred = 1 if int(row["starred"] or 0) else 0
        return play * 0.4 + complete * 1.5 + starred * 3.0

    def set_artist_override(
        self,
        artist_norm: str,
        *,
        action: Literal["ban", "unban", "forgive_skips", "boost", "reset_boost"],
        user_id: str = "admin",
    ) -> dict[str, Any]:
        """Apply a manual console control to an artist and return its updated stats."""
        if action not in self.ARTIST_OVERRIDE_ACTIONS:
            raise ValueError(f"Unknown artist override action: {action!r}")
        norm = clean_search_text(artist_norm)
        if not norm:
            raise ValueError("artist is required")
        uid = _norm_user(user_id)

        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM artist_stats WHERE user_id = ? AND artist_norm = ?", (uid, norm)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO artist_stats (user_id, artist_norm, display_name) VALUES (?, ?, ?)",
                    (uid, norm, str(artist_norm).strip()),
                )

            if action == "forgive_skips":
                row = conn.execute("SELECT * FROM artist_stats WHERE user_id = ? AND artist_norm = ?", (uid, norm)).fetchone()
                baseline = (
                    int(row["play_count"] or 0) * 0.3
                    + int(row["complete_count"] or 0) * 1.0
                    + int(row["star_count"] or 0) * 2.0
                )
                conn.execute(
                    "UPDATE artist_stats SET skip_count = 0, affinity_score = ? WHERE user_id = ? AND artist_norm = ?",
                    (baseline, uid, norm),
                )
            elif action == "ban":
                conn.execute("UPDATE artist_stats SET banned = 1 WHERE user_id = ? AND artist_norm = ?", (uid, norm))
            elif action == "unban":
                conn.execute("UPDATE artist_stats SET banned = 0 WHERE user_id = ? AND artist_norm = ?", (uid, norm))
            elif action == "boost":
                conn.execute(
                    "UPDATE artist_stats SET manual_boost = ? WHERE user_id = ? AND artist_norm = ?",
                    (self.MANUAL_BOOST_VALUE, uid, norm),
                )
            elif action == "reset_boost":
                conn.execute("UPDATE artist_stats SET manual_boost = 0.0 WHERE user_id = ? AND artist_norm = ?", (uid, norm))

            conn.commit()
            updated = conn.execute("SELECT * FROM artist_stats WHERE user_id = ? AND artist_norm = ?", (uid, norm)).fetchone()
            return {
                "ok": True,
                "action": action,
                "artistNorm": norm,
                "stat": dict(updated) if updated is not None else None,
            }

    def list_similarity_cache(self, limit: int = 50) -> list[dict[str, Any]]:
        """Inspect cached similarity pools (seed keys, candidate counts, cache age) for the console."""
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT seed_key, candidates_json, updated_at FROM similarity_cache ORDER BY updated_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()

        now = time.time()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                parsed = json.loads(r["candidates_json"])
                candidates = parsed if isinstance(parsed, list) else []
            except Exception:
                candidates = []
            updated = float(r["updated_at"])
            out.append(
                {
                    "seedKey": str(r["seed_key"]),
                    "candidateCount": len(candidates),
                    "updatedAt": updated,
                    "ageSec": max(0.0, now - updated),
                    "candidates": candidates,
                }
            )
        return out

    def invalidate_similarity_cache(self, seed_key: str | None = None) -> int:
        """Delete one or all similarity cache entries; returns the number of rows removed."""
        with self._lock:
            conn = self._require_conn()
            if seed_key:
                cur = conn.execute("DELETE FROM similarity_cache WHERE seed_key = ?", (str(seed_key),))
            else:
                cur = conn.execute("DELETE FROM similarity_cache")
            conn.commit()
            return int(cur.rowcount)
