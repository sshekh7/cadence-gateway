"""Native Subsonic / OpenSubsonic query and serialization helpers backed by LibraryStore."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from cadence_gateway.library.store import LibraryStore
from cadence_gateway.streaming.cache import MIME_BY_EXT


def track_to_subsonic(row: dict[str, Any], *, starred_at: str | None = None, rating: int = 0) -> dict[str, Any]:
    suffix = str(row.get("suffix") or "").lower()
    mime = MIME_BY_EXT.get(f".{suffix}", "audio/mpeg") if suffix else "audio/mpeg"
    tid = str(row["id"])
    album_id = str(row.get("album_id") or "")
    artist_name = str(row.get("artist") or "")
    artist_id = str(row.get("artist_id") or "")
    album_artist = str(row.get("album_artist") or artist_name)
    album_artist_id = str(row.get("album_artist_id") or artist_id)
    genre = str(row.get("genre") or "")
    title = str(row.get("title") or tid)
    out: dict[str, Any] = {
        "id": tid,
        "parent": album_id or artist_id,
        "isDir": False,
        "title": title,
        "album": str(row.get("album") or ""),
        "artist": artist_name,
        "track": int(row.get("track_number") or 0),
        "discNumber": int(row.get("disc_number") or 1),
        "year": int(row.get("year") or 0),
        "genre": genre,
        "coverArt": tid if row.get("has_cover_art") else album_id,
        "size": int(row.get("size") or 0),
        "contentType": mime,
        "suffix": suffix,
        "duration": int(round(float(row.get("duration") or 0))),
        "bitRate": int(row.get("bit_rate") or 0),
        "samplingRate": int(row.get("sample_rate") or 0),
        "channelCount": int(row.get("channels") or 0),
        "bitDepth": 0,
        "bpm": 0,
        "comment": "",
        "sortName": str(row.get("sort_title") or title.lower()),
        "mediaType": "song",
        "musicBrainzId": "",
        "isrc": [],
        "genres": [{"name": genre}] if genre else [],
        "artists": [{"id": artist_id, "name": artist_name}] if artist_name else [],
        "displayArtist": artist_name,
        "albumArtists": [{"id": album_artist_id, "name": album_artist}] if album_artist else [],
        "displayAlbumArtist": album_artist,
        "contributors": [],
        "displayComposer": "",
        "explicitStatus": "",
        "groupings": [],
        "moods": [],
        "movements": [],
        "works": [],
        "replayGain": {},
        "path": str(row.get("path") or ""),
        "albumId": album_id,
        "artistId": artist_id,
        "type": "music",
        "isVideo": False,
        "created": str(row.get("created_at") or ""),
    }
    if starred_at:
        out["starred"] = starred_at
    if rating:
        out["userRating"] = rating
    return out


def album_to_subsonic(row: dict[str, Any], *, starred_at: str | None = None, rating: int = 0) -> dict[str, Any]:
    aid = str(row["id"])
    name = str(row.get("name") or aid)
    artist_name = str(row.get("artist_name") or "")
    artist_id = str(row.get("artist_id") or "")
    genre = str(row.get("genre") or "")
    year = int(row.get("min_year") or row.get("max_year") or 0)
    out: dict[str, Any] = {
        "id": aid,
        "name": name,
        "title": name,
        "artist": artist_name,
        "artistId": artist_id,
        "artists": [{"id": artist_id, "name": artist_name}] if artist_name else [],
        "displayArtist": artist_name,
        "coverArt": aid,
        "songCount": int(row.get("song_count") or 0),
        "duration": int(round(float(row.get("duration") or 0))),
        "year": year,
        "genre": genre,
        "genres": [{"name": genre}] if genre else [],
        "created": str(row.get("created_at") or ""),
        "isDir": True,
        "isCompilation": bool(row.get("compilation")),
        "sortName": str(row.get("sort_name") or name.lower()),
        "musicBrainzId": "",
        "explicitStatus": "",
        "discTitles": [],
        "moods": [],
        "recordLabels": [],
        "releaseTypes": [],
        "originalReleaseDate": {"year": year} if year else {},
        "releaseDate": {"year": year} if year else {},
        "userRating": rating,
        "version": "",
    }
    if starred_at:
        out["starred"] = starred_at
    return out


def artist_to_subsonic(row: dict[str, Any], *, starred_at: str | None = None) -> dict[str, Any]:
    arid = str(row["id"])
    name = str(row.get("name") or arid)
    out: dict[str, Any] = {
        "id": arid,
        "name": name,
        "sortName": str(row.get("sort_name") or name.lower()),
        "albumCount": int(row.get("album_count") or 0),
        "coverArt": arid,
        "artistImageUrl": "",
        "musicBrainzId": str(row.get("mbz_artist_id") or ""),
        "roles": ["artist", "albumartist"],
    }
    if starred_at:
        out["starred"] = starred_at
    return out


def _user_star_map(conn: Any, user_id: str, item_type: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT item_id, starred_at FROM user_annotations WHERE user_id = ? AND item_type = ? AND starred = 1",
        (user_id, item_type),
    ).fetchall()
    return {str(r["item_id"]): str(r["starred_at"] or "2026-01-01T00:00:00Z") for r in rows}


def query_search(
    library: LibraryStore,
    query: str,
    *,
    user_id: str = "admin",
    song_count: int = 20,
    song_offset: int = 0,
    album_count: int = 20,
    album_offset: int = 0,
    artist_count: int = 20,
    artist_offset: int = 0,
) -> dict[str, list[dict[str, Any]]]:
    tokens = [tok.strip().replace('"', "") for tok in (query or "").split() if tok.strip()]
    if not tokens:
        return {"song": [], "album": [], "artist": []}
    fts_expr = " ".join(f'"{tok}"*' for tok in tokens)
    like_pat = f"%{' '.join(tokens)}%"

    with library._lock:
        conn = library._require_conn()
        t_stars = _user_star_map(conn, user_id, "media_file")
        al_stars = _user_star_map(conn, user_id, "album")
        ar_stars = _user_star_map(conn, user_id, "artist")

        s_rows = conn.execute(
            """
            SELECT t.*
            FROM tracks_fts f
            JOIN tracks t ON t.id = f.track_id
            WHERE tracks_fts MATCH ?
            LIMIT ? OFFSET ?
            """,
            (fts_expr, max(0, song_count), max(0, song_offset)),
        ).fetchall()
        al_rows = conn.execute(
            "SELECT * FROM albums WHERE name LIKE ? OR artist_name LIKE ? ORDER BY name ASC LIMIT ? OFFSET ?",
            (like_pat, like_pat, max(0, album_count), max(0, album_offset)),
        ).fetchall()
        ar_rows = conn.execute(
            "SELECT * FROM artists WHERE name LIKE ? ORDER BY name ASC LIMIT ? OFFSET ?",
            (like_pat, max(0, artist_count), max(0, artist_offset)),
        ).fetchall()

        return {
            "song": [track_to_subsonic(dict(r), starred_at=t_stars.get(str(r["id"]))) for r in s_rows],
            "album": [album_to_subsonic(dict(r), starred_at=al_stars.get(str(r["id"]))) for r in al_rows],
            "artist": [artist_to_subsonic(dict(r), starred_at=ar_stars.get(str(r["id"]))) for r in ar_rows],
        }


def query_random_songs(
    library: LibraryStore,
    *,
    user_id: str = "admin",
    size: int = 30,
    genre: str = "",
    from_year: int = 0,
    to_year: int = 0,
) -> list[dict[str, Any]]:
    where: list[str] = ["is_duplicate = 0"]
    params: list[Any] = []
    if genre:
        where.append("LOWER(genre) LIKE ?")
        params.append(f"%{genre.strip().lower()}%")
    if from_year > 0:
        where.append("year >= ?")
        params.append(from_year)
    if to_year > 0:
        where.append("year > 0 AND year <= ?")
        params.append(to_year)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    with library._lock:
        conn = library._require_conn()
        t_stars = _user_star_map(conn, user_id, "media_file")
        rows = conn.execute(
            f"SELECT * FROM tracks {where_sql} ORDER BY RANDOM() LIMIT ?",
            [*params, max(1, size)],
        ).fetchall()
        return [track_to_subsonic(dict(r), starred_at=t_stars.get(str(r["id"]))) for r in rows]


def query_album_list(
    library: LibraryStore,
    *,
    user_id: str = "admin",
    list_type: str = "newest",
    size: int = 20,
    offset: int = 0,
    from_year: int = 0,
    to_year: int = 0,
    genre: str = "",
) -> list[dict[str, Any]]:
    lt = (list_type or "newest").lower()
    with library._lock:
        conn = library._require_conn()
        al_stars = _user_star_map(conn, user_id, "album")

        if lt == "starred":
            rows = conn.execute(
                """
                SELECT a.* FROM albums a
                JOIN user_annotations ua ON ua.item_id = a.id AND ua.item_type = 'album'
                WHERE ua.user_id = ? AND ua.starred = 1
                ORDER BY ua.starred_at DESC LIMIT ? OFFSET ?
                """,
                (user_id, size, offset),
            ).fetchall()
        elif lt in ("frequent", "recent"):
            order = "COALESCE(ua.play_count, 0) DESC, a.updated_at DESC" if lt == "frequent" else "COALESCE(ua.play_date, '') DESC, a.updated_at DESC"
            rows = conn.execute(
                f"""
                SELECT a.* FROM albums a
                LEFT JOIN user_annotations ua ON ua.item_id = a.id AND ua.item_type = 'album' AND ua.user_id = ?
                ORDER BY {order} LIMIT ? OFFSET ?
                """,
                (user_id, size, offset),
            ).fetchall()
        elif lt == "byyear":
            lo = min(from_year or 0, to_year or 9999)
            hi = max(from_year or 0, to_year or 9999)
            desc = (from_year or 0) > (to_year or 0)
            rows = conn.execute(
                f"SELECT * FROM albums WHERE max_year >= ? AND min_year <= ? ORDER BY min_year {'DESC' if desc else 'ASC'} LIMIT ? OFFSET ?",
                (lo, hi, size, offset),
            ).fetchall()
        elif lt == "bygenre" and genre:
            rows = conn.execute(
                "SELECT * FROM albums WHERE LOWER(genre) LIKE ? ORDER BY name ASC LIMIT ? OFFSET ?",
                (f"%{genre.lower()}%", size, offset),
            ).fetchall()
        elif lt == "random":
            rows = conn.execute("SELECT * FROM albums ORDER BY RANDOM() LIMIT ? OFFSET ?", (size, offset)).fetchall()
        elif lt == "alphabeticalbyartist":
            rows = conn.execute("SELECT * FROM albums ORDER BY LOWER(artist_name) ASC, LOWER(name) ASC LIMIT ? OFFSET ?", (size, offset)).fetchall()
        elif lt == "alphabeticalbyname":
            rows = conn.execute("SELECT * FROM albums ORDER BY LOWER(name) ASC LIMIT ? OFFSET ?", (size, offset)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM albums ORDER BY created_at DESC, updated_at DESC LIMIT ? OFFSET ?", (size, offset)).fetchall()

        return [album_to_subsonic(dict(r), starred_at=al_stars.get(str(r["id"]))) for r in rows]


def query_album_detail(library: LibraryStore, album_id: str, *, user_id: str = "admin") -> dict[str, Any] | None:
    with library._lock:
        conn = library._require_conn()
        alb = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
        if not alb:
            return None
        al_stars = _user_star_map(conn, user_id, "album")
        t_stars = _user_star_map(conn, user_id, "media_file")
        songs = conn.execute(
            "SELECT * FROM tracks WHERE album_id = ? AND is_duplicate = 0 ORDER BY disc_number ASC, track_number ASC, title ASC",
            (album_id,),
        ).fetchall()
        out = album_to_subsonic(dict(alb), starred_at=al_stars.get(album_id))
        out["song"] = [track_to_subsonic(dict(s), starred_at=t_stars.get(str(s["id"]))) for s in songs]
        return out


def query_artist_detail(library: LibraryStore, artist_id: str, *, user_id: str = "admin") -> dict[str, Any] | None:
    with library._lock:
        conn = library._require_conn()
        ar = conn.execute("SELECT * FROM artists WHERE id = ?", (artist_id,)).fetchone()
        if not ar:
            return None
        ar_stars = _user_star_map(conn, user_id, "artist")
        al_stars = _user_star_map(conn, user_id, "album")
        albums = conn.execute(
            "SELECT * FROM albums WHERE artist_id = ? ORDER BY min_year ASC, name ASC",
            (artist_id,),
        ).fetchall()
        out = artist_to_subsonic(dict(ar), starred_at=ar_stars.get(artist_id))
        out["album"] = [album_to_subsonic(dict(a), starred_at=al_stars.get(str(a["id"]))) for a in albums]
        return out


def query_artists_index(library: LibraryStore, *, user_id: str = "admin") -> list[dict[str, Any]]:
    with library._lock:
        conn = library._require_conn()
        ar_stars = _user_star_map(conn, user_id, "artist")
        rows = conn.execute("SELECT * FROM artists WHERE song_count > 0 ORDER BY LOWER(name) ASC").fetchall()

    buckets: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        name = str(r["name"] or "")
        ch = name[:1].upper() if name else "#"
        key = ch if "A" <= ch <= "Z" else "#"
        buckets.setdefault(key, []).append(artist_to_subsonic(dict(r), starred_at=ar_stars.get(str(r["id"]))))

    return [{"name": k, "artist": buckets[k]} for k in sorted(buckets.keys(), key=lambda x: ("~" if x == "#" else x))]


def query_genres(library: LibraryStore) -> list[dict[str, Any]]:
    with library._lock:
        conn = library._require_conn()
        rows = conn.execute(
            """
            SELECT genre, COUNT(*) AS songCount, COUNT(DISTINCT album_id) AS albumCount
            FROM tracks
            WHERE genre != '' AND is_duplicate = 0
            GROUP BY genre
            ORDER BY songCount DESC, genre ASC
            """
        ).fetchall()
        return [
            {"value": str(r["genre"]), "songCount": int(r["songCount"]), "albumCount": int(r["albumCount"])}
            for r in rows
        ]


def query_songs_by_genre(
    library: LibraryStore, genre: str, *, user_id: str = "admin", count: int = 50, offset: int = 0
) -> list[dict[str, Any]]:
    with library._lock:
        conn = library._require_conn()
        t_stars = _user_star_map(conn, user_id, "media_file")
        rows = conn.execute(
            "SELECT * FROM tracks WHERE LOWER(genre) = ? AND is_duplicate = 0 ORDER BY title ASC LIMIT ? OFFSET ?",
            (genre.strip().lower(), max(1, count), max(0, offset)),
        ).fetchall()
        return [track_to_subsonic(dict(r), starred_at=t_stars.get(str(r["id"]))) for r in rows]


def set_starred(
    library: LibraryStore,
    user_id: str,
    *,
    track_ids: list[str],
    album_ids: list[str],
    artist_ids: list[str],
    starred: bool,
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z") if starred else ""
    flag = 1 if starred else 0
    with library._lock:
        conn = library._require_conn()
        for item_type, ids in (("media_file", track_ids), ("album", album_ids), ("artist", artist_ids)):
            for iid in ids:
                if not iid or iid.startswith("ext_"):
                    continue
                conn.execute(
                    """
                    INSERT INTO user_annotations (user_id, item_id, item_type, starred, starred_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, item_id, item_type) DO UPDATE SET
                        starred = excluded.starred,
                        starred_at = excluded.starred_at
                    """,
                    (user_id, iid, item_type, flag, now_iso),
                )
        conn.commit()


def query_starred(library: LibraryStore, user_id: str) -> dict[str, list[dict[str, Any]]]:
    with library._lock:
        conn = library._require_conn()
        songs = conn.execute(
            """
            SELECT t.*, ua.starred_at FROM tracks t
            JOIN user_annotations ua ON ua.item_id = t.id AND ua.item_type = 'media_file'
            WHERE ua.user_id = ? AND ua.starred = 1
            ORDER BY ua.starred_at DESC
            """,
            (user_id,),
        ).fetchall()
        albums = conn.execute(
            """
            SELECT a.*, ua.starred_at FROM albums a
            JOIN user_annotations ua ON ua.item_id = a.id AND ua.item_type = 'album'
            WHERE ua.user_id = ? AND ua.starred = 1
            ORDER BY ua.starred_at DESC
            """,
            (user_id,),
        ).fetchall()
        artists = conn.execute(
            """
            SELECT ar.*, ua.starred_at FROM artists ar
            JOIN user_annotations ua ON ua.item_id = ar.id AND ua.item_type = 'artist'
            WHERE ua.user_id = ? AND ua.starred = 1
            ORDER BY ua.starred_at DESC
            """,
            (user_id,),
        ).fetchall()
        return {
            "song": [track_to_subsonic(dict(r), starred_at=str(r["starred_at"] or "")) for r in songs],
            "album": [album_to_subsonic(dict(r), starred_at=str(r["starred_at"] or "")) for r in albums],
            "artist": [artist_to_subsonic(dict(r), starred_at=str(r["starred_at"] or "")) for r in artists],
        }


def query_playlists(library: LibraryStore, user_id: str) -> list[dict[str, Any]]:
    with library._lock:
        rows = library._require_conn().execute(
            "SELECT * FROM playlists WHERE public = 1 OR owner = ? ORDER BY updated_at DESC, name ASC",
            (user_id,),
        ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "name": str(r["name"]),
                "comment": str(r["comment"] or ""),
                "owner": str(r["owner"] or "admin"),
                "public": bool(r["public"]),
                "songCount": int(r["song_count"] or 0),
                "duration": int(round(float(r["duration"] or 0))),
                "created": str(r["created_at"] or ""),
                "changed": str(r["updated_at"] or ""),
            }
            for r in rows
        ]


def query_playlist(library: LibraryStore, playlist_id: str, user_id: str) -> dict[str, Any] | None:
    with library._lock:
        conn = library._require_conn()
        pl = conn.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
        if not pl:
            return None
        t_stars = _user_star_map(conn, user_id, "media_file")
        rows = conn.execute(
            """
            SELECT t.* FROM playlist_tracks pt
            JOIN tracks t ON t.id = pt.track_id
            WHERE pt.playlist_id = ?
            ORDER BY pt.position ASC
            """,
            (playlist_id,),
        ).fetchall()
        entries = [track_to_subsonic(dict(r), starred_at=t_stars.get(str(r["id"]))) for r in rows]
        return {
            "id": str(pl["id"]),
            "name": str(pl["name"]),
            "comment": str(pl["comment"] or ""),
            "owner": str(pl["owner"] or "admin"),
            "public": bool(pl["public"]),
            "songCount": len(entries),
            "duration": sum(int(e.get("duration") or 0) for e in entries),
            "created": str(pl["created_at"] or ""),
            "changed": str(pl["updated_at"] or ""),
            "entry": entries,
        }


def save_playlist(
    library: LibraryStore,
    *,
    playlist_id: str | None = None,
    name: str = "Playlist",
    owner: str = "admin",
    song_ids: list[str] | None = None,
) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    pid = playlist_id or uuid.uuid4().hex[:22]
    clean_ids = [sid for sid in (song_ids or []) if sid]
    with library._lock:
        conn = library._require_conn()
        existing = conn.execute("SELECT * FROM playlists WHERE id = ?", (pid,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO playlists (id, name, owner, public, song_count, duration, created_at, updated_at) VALUES (?, ?, ?, 1, 0, 0, ?, ?)",
                (pid, name, owner, now_iso, now_iso),
            )
        else:
            conn.execute("UPDATE playlists SET name = ?, updated_at = ? WHERE id = ?", (name or existing["name"], now_iso, pid))
        if song_ids is not None:
            conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (pid,))
            for idx, sid in enumerate(clean_ids):
                conn.execute("INSERT INTO playlist_tracks (playlist_id, position, track_id) VALUES (?, ?, ?)", (pid, idx, sid))
        conn.execute(
            """
            UPDATE playlists SET
                song_count = (SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id = ?),
                duration = COALESCE((SELECT SUM(t.duration) FROM playlist_tracks pt JOIN tracks t ON t.id = pt.track_id WHERE pt.playlist_id = ?), 0)
            WHERE id = ?
            """,
            (pid, pid, pid),
        )
        conn.commit()
    return query_playlist(library, pid, owner) or {"id": pid, "name": name, "entry": []}


def delete_playlist(library: LibraryStore, playlist_id: str) -> bool:
    with library._lock:
        conn = library._require_conn()
        conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
        cur = conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
        conn.commit()
        return int(cur.rowcount) > 0


def record_play(library: LibraryStore, user_id: str, track_id: str) -> None:
    """Increment play_count and play_date for track and its parent album in user_annotations."""
    if not track_id or track_id.startswith("ext_"):
        return
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with library._lock:
        conn = library._require_conn()
        tr = conn.execute("SELECT album_id FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if tr is None:
            return
        targets = [("media_file", track_id)]
        if tr["album_id"]:
            targets.append(("album", str(tr["album_id"])))
        for item_type, item_id in targets:
            conn.execute(
                """
                INSERT INTO user_annotations (user_id, item_id, item_type, play_count, play_date)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(user_id, item_id, item_type) DO UPDATE SET
                    play_count = user_annotations.play_count + 1,
                    play_date = excluded.play_date
                """,
                (user_id, item_id, item_type, now_iso),
            )
        conn.commit()


def set_rating(library: LibraryStore, user_id: str, item_id: str, rating: int) -> None:
    clamped = max(0, min(5, int(rating)))
    with library._lock:
        conn = library._require_conn()
        conn.execute(
            """
            INSERT INTO user_annotations (user_id, item_id, item_type, rating)
            VALUES (?, ?, 'media_file', ?)
            ON CONFLICT(user_id, item_id, item_type) DO UPDATE SET rating = excluded.rating
            """,
            (user_id, item_id, clamped),
        )
        conn.commit()


def query_music_directory(library: LibraryStore, dir_id: str, *, user_id: str = "admin") -> dict[str, Any] | None:
    """Resolve folder, artist, or album directory listing for getMusicDirectory."""
    with library._lock:
        conn = library._require_conn()
        # Check music_folder id
        if dir_id.isdigit():
            folder = conn.execute("SELECT id, name FROM music_folders WHERE id = ?", (int(dir_id),)).fetchone()
            if folder:
                al_stars = _user_star_map(conn, user_id, "album")
                albums = conn.execute(
                    "SELECT * FROM albums WHERE song_count > 0 ORDER BY LOWER(artist_name) ASC, LOWER(name) ASC"
                ).fetchall()
                return {
                    "id": str(folder["id"]),
                    "name": str(folder["name"]),
                    "child": [album_to_subsonic(dict(a), starred_at=al_stars.get(str(a["id"]))) for a in albums],
                }
        # Check artist
        ar = conn.execute("SELECT id, name FROM artists WHERE id = ?", (dir_id,)).fetchone()
        if ar:
            al_stars = _user_star_map(conn, user_id, "album")
            albums = conn.execute("SELECT * FROM albums WHERE artist_id = ? ORDER BY min_year ASC, name ASC", (dir_id,)).fetchall()
            return {
                "id": str(ar["id"]),
                "name": str(ar["name"]),
                "child": [album_to_subsonic(dict(a), starred_at=al_stars.get(str(a["id"]))) for a in albums],
            }
        # Check album
        alb = conn.execute("SELECT id, name, artist_id FROM albums WHERE id = ?", (dir_id,)).fetchone()
        if alb:
            t_stars = _user_star_map(conn, user_id, "media_file")
            songs = conn.execute(
                "SELECT * FROM tracks WHERE album_id = ? AND is_duplicate = 0 ORDER BY disc_number ASC, track_number ASC, title ASC",
                (dir_id,),
            ).fetchall()
            return {
                "id": str(alb["id"]),
                "parent": str(alb["artist_id"] or ""),
                "name": str(alb["name"]),
                "coverArt": str(alb["id"]),
                "songCount": len(songs),
                "child": [track_to_subsonic(dict(s), starred_at=t_stars.get(str(s["id"]))) for s in songs],
            }
    return None
