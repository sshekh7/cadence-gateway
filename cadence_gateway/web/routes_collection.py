"""Collection browse API over the native LibraryStore (artists/albums/tracks).

Powers the album-grid Library screen: album cards with cover-art flags and
quality/duplicate counts, flat track rows with duration/bitrate/sample-rate,
artist directory, collection stats, and path-based track deletion.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

logger = logging.getLogger(__name__)

_LOSSLESS = ("flac", "wav", "aiff", "wv", "alac")
_LOSSLESS_SQL = "'flac','wav','aiff','wv','alac'"  # inlined literal set (no bind params)

_ALBUM_SORTS = {
    "recent": "a.updated_at DESC, a.name COLLATE NOCASE ASC",
    "artist": "a.artist_name COLLATE NOCASE ASC, a.sort_name COLLATE NOCASE ASC",
    "year": "a.max_year DESC, a.name COLLATE NOCASE ASC",
    "name": "a.sort_name COLLATE NOCASE ASC, a.artist_name COLLATE NOCASE ASC",
    "size": "a.size DESC, a.name COLLATE NOCASE ASC",
}

_TRACK_SORTS = {
    "album": "t.album_id ASC, t.disc_number ASC, t.track_number ASC",
    "title": "t.sort_title ASC",
    "artist": "t.artist COLLATE NOCASE ASC, t.album_id ASC, t.track_number ASC",
    "size": "t.size DESC",
    "date": "t.mtime_ns DESC",
    "quality": "(CASE WHEN lower(t.suffix) IN ('flac','wav','aiff','wv','alac') THEN 1 ELSE 0 END) DESC, t.bit_rate DESC",
}


class TrackDeleteBody(BaseModel):
    path: str


def _album_rows(conn: Any, q: str, flt: str, sort: str, limit: int, offset: int) -> dict[str, Any]:
    where = ["a.song_count > 0"]
    args: list[Any] = []
    nq = (q or "").strip()
    if nq:
        where.append(
            "(a.name LIKE ? OR a.artist_name LIKE ? OR EXISTS ("
            "SELECT 1 FROM tracks t2 WHERE t2.album_id = a.id "
            "AND (t2.title LIKE ? OR t2.artist LIKE ? OR t2.album LIKE ?)))"
        )
        like = f"%{nq}%"
        args += [like, like, like, like, like]
    if flt == "duplicates":
        where.append("EXISTS (SELECT 1 FROM tracks d WHERE d.album_id = a.id AND d.is_duplicate = 1)")
    elif flt == "lossy":
        where.append(
            "EXISTS (SELECT 1 FROM tracks d WHERE d.album_id = a.id AND d.is_duplicate = 0 "
            f"AND lower(d.suffix) IN ({_LOSSLESS_SQL}))"
        )
    elif flt == "noart":
        where.append(
            "NOT EXISTS (SELECT 1 FROM tracks d WHERE d.album_id = a.id "
            "AND d.has_cover_art = 1 AND d.is_duplicate = 0)"
        )
    elif flt == "untagged":
        where.append("(a.min_year = 0 OR a.artist_name = '' OR a.name = 'Unknown Album')")

    where_sql = " AND ".join(where)
    total = int(
        conn.execute(f"SELECT COUNT(*) FROM albums a WHERE {where_sql}", args).fetchone()[0]
    )
    order = _ALBUM_SORTS.get(sort, _ALBUM_SORTS["recent"])
    rows = conn.execute(
        f"""
        SELECT a.id, a.name, a.artist_name, a.min_year, a.max_year, a.genre,
               a.compilation, a.song_count, a.duration, a.size, a.updated_at,
               EXISTS (SELECT 1 FROM tracks d WHERE d.album_id = a.id
                       AND d.has_cover_art = 1 AND d.is_duplicate = 0) AS has_art,
               (SELECT COUNT(*) FROM tracks d WHERE d.album_id = a.id AND d.is_duplicate = 0
                AND lower(d.suffix) IN ({_LOSSLESS_SQL})) AS lossless_count,
               (SELECT COUNT(*) FROM tracks d WHERE d.album_id = a.id AND d.is_duplicate = 1)
                AS duplicate_count
        FROM albums a
        WHERE {where_sql}
        ORDER BY {order}
        LIMIT ? OFFSET ?
        """,
        [*args, max(1, limit), max(0, offset)],
    ).fetchall()
    albums = [
        {
            "id": str(r["id"]),
            "name": str(r["name"]),
            "artist": str(r["artist_name"]),
            "year": int(r["max_year"] or r["min_year"] or 0),
            "genre": str(r["genre"] or ""),
            "compilation": bool(r["compilation"]),
            "songCount": int(r["song_count"] or 0),
            "durationSec": float(r["duration"] or 0),
            "sizeBytes": int(r["size"] or 0),
            "hasArt": bool(r["has_art"]),
            "losslessCount": int(r["lossless_count"] or 0),
            "duplicateCount": int(r["duplicate_count"] or 0),
            "updatedAt": str(r["updated_at"] or ""),
        }
        for r in rows
    ]
    return {"albums": albums, "total": total, "limit": limit, "offset": offset}


def _track_rows(
    conn: Any, q: str, flt: str, sort: str, limit: int, offset: int, album_id: str, artist_id: str
) -> dict[str, Any]:
    # "all" loads every track (duplicates included, flagged) so the UI can
    # narrow client-side; the "duplicates" filter isolates the redundant copies.
    where = ["t.is_duplicate = 1" if flt == "duplicates" else "1 = 1"]
    args: list[Any] = []
    if album_id:
        where.append("t.album_id = ?")
        args.append(album_id)
    if artist_id:
        where.append("(t.artist_id = ? OR t.album_artist_id = ?)")
        args += [artist_id, artist_id]
    nq = (q or "").strip()
    if nq:
        where.append(
            "(t.title LIKE ? OR t.artist LIKE ? OR t.album LIKE ? OR "
            "EXISTS (SELECT 1 FROM tracks_fts WHERE track_id = t.id AND tracks_fts MATCH ?))"
        )
        like = f"%{nq}%"
        fts = " ".join(f'"{tok}"*' for tok in nq.split() if tok)
        args += [like, like, like, fts or f'"{nq}"*']
    if flt == "lossy":
        where.append(f"lower(t.suffix) IN ({_LOSSLESS_SQL}) = 0")
    elif flt == "noart":
        where.append("t.has_cover_art = 0")
    elif flt == "untagged":
        where.append("t.year = 0")

    where_sql = " AND ".join(where)
    total = int(conn.execute(f"SELECT COUNT(*) FROM tracks t WHERE {where_sql}", args).fetchone()[0])
    order = _TRACK_SORTS.get(sort, _TRACK_SORTS["album"])
    rows = conn.execute(
        f"""
        SELECT t.id, t.abs_path, t.title, t.artist, t.album, t.album_id, t.artist_id,
               t.track_number, t.disc_number, t.year, t.duration, t.bit_rate,
               t.sample_rate, t.channels, t.size, t.suffix, t.has_cover_art,
               t.is_duplicate, t.genre, t.compilation, t.mtime_ns
        FROM tracks t
        WHERE {where_sql}
        ORDER BY {order}
        LIMIT ? OFFSET ?
        """,
        [*args, max(1, limit), max(0, offset)],
    ).fetchall()
    lossless_set = set(_LOSSLESS)
    tracks = [
        {
            "id": str(r["id"]),
            "path": str(r["abs_path"] or ""),
            "title": str(r["title"] or ""),
            "artist": str(r["artist"] or ""),
            "album": str(r["album"] or ""),
            "albumId": str(r["album_id"] or ""),
            "artistId": str(r["artist_id"] or ""),
            "trackNumber": int(r["track_number"] or 0),
            "discNumber": int(r["disc_number"] or 1),
            "year": int(r["year"] or 0),
            "durationSec": float(r["duration"] or 0),
            "bitRate": int(r["bit_rate"] or 0),
            "sampleRate": int(r["sample_rate"] or 0),
            "channels": int(r["channels"] or 0),
            "sizeBytes": int(r["size"] or 0),
            "ext": str(r["suffix"] or "").lstrip(".").lower(),
            "lossless": str(r["suffix"] or "").lstrip(".").lower() in lossless_set,
            "hasCoverArt": bool(r["has_cover_art"]),
            "isDuplicate": bool(r["is_duplicate"]),
            "genre": str(r["genre"] or ""),
            "compilation": bool(r["compilation"]),
            "mtimeMs": int(r["mtime_ns"] or 0) // 1_000_000,
        }
        for r in rows
    ]
    return {"tracks": tracks, "total": total, "limit": limit, "offset": offset}


def build_collection_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/cadence/collection/albums")
    async def list_albums(
        request: Request,
        q: str = "",
        filter: str = "all",
        sort: str = "recent",
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        rt = request.app.state.runtime
        with rt.library._lock:
            conn = rt.library._require_conn()
            return await asyncio.to_thread(
                _album_rows, conn, q, filter, sort, limit, offset
            )

    @router.get("/api/cadence/collection/tracks")
    async def list_tracks(
        q: str = "",
        filter: str = "all",
        sort: str = "album",
        limit: int = 5000,
        offset: int = 0,
        albumId: str = "",
        artistId: str = "",
        request: Request = None,  # type: ignore[assignment]
    ) -> dict[str, Any]:
        rt = request.app.state.runtime
        with rt.library._lock:
            conn = rt.library._require_conn()
            return await asyncio.to_thread(
                _track_rows, conn, q, filter, sort, limit, offset, albumId, artistId
            )

    @router.get("/api/cadence/collection/artists")
    async def list_artists(
        request: Request, q: str = "", limit: int = 500, offset: int = 0
    ) -> dict[str, Any]:
        rt = request.app.state.runtime
        args: list[Any] = []
        where = "song_count > 0"
        nq = (q or "").strip()
        if nq:
            where += " AND name LIKE ?"
            args.append(f"%{nq}%")
        with rt.library._lock:
            conn = rt.library._require_conn()
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM artists WHERE {where}", args).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT id, name, album_count, song_count FROM artists
                WHERE {where}
                ORDER BY sort_name ASC, name COLLATE NOCASE ASC
                LIMIT ? OFFSET ?
                """,
                [*args, max(1, limit), max(0, offset)],
            ).fetchall()
        artists = [
            {
                "id": str(r["id"]),
                "name": str(r["name"]),
                "albumCount": int(r["album_count"] or 0),
                "songCount": int(r["song_count"] or 0),
            }
            for r in rows
        ]
        return {"artists": artists, "total": total, "limit": limit, "offset": offset}

    @router.get("/api/cadence/collection/stats")
    async def collection_stats(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        with rt.library._lock:
            conn = rt.library._require_conn()
            row = conn.execute(
                f"""
                SELECT
                  COUNT(*) AS total_tracks,
                  COALESCE(SUM(CASE WHEN is_duplicate = 0 THEN 1 ELSE 0 END), 0) AS tracks,
                  COALESCE(SUM(is_duplicate), 0) AS duplicates,
                  COALESCE(SUM(CASE WHEN is_duplicate = 0 AND lower(suffix) IN
                    ('flac','wav','aiff','wv','alac') THEN 1 ELSE 0 END), 0) AS lossless_tracks,
                  COALESCE(SUM(CASE WHEN is_duplicate = 0 AND has_cover_art = 1 THEN 1 ELSE 0 END), 0)
                    AS with_art,
                  COALESCE(SUM(CASE WHEN is_duplicate = 0 AND year = 0 THEN 1 ELSE 0 END), 0)
                    AS untagged,
                  COALESCE(SUM(CASE WHEN is_duplicate = 0 THEN size ELSE 0 END), 0) AS total_bytes,
                  COALESCE(SUM(CASE WHEN is_duplicate = 0 THEN duration ELSE 0 END), 0)
                    AS total_duration
                FROM tracks
                """
            ).fetchone()
            albums = int(conn.execute("SELECT COUNT(*) FROM albums WHERE song_count > 0").fetchone()[0])
            artists = int(conn.execute("SELECT COUNT(*) FROM artists WHERE song_count > 0").fetchone()[0])
        tracks = int(row["tracks"] or 0)
        return {
            "tracks": tracks,
            "albums": albums,
            "artists": artists,
            "duplicates": int(row["duplicates"] or 0),
            "losslessTracks": int(row["lossless_tracks"] or 0),
            "losslessPct": round((int(row["lossless_tracks"] or 0) / tracks) * 100, 1) if tracks else 0.0,
            "withArt": int(row["with_art"] or 0),
            "untagged": int(row["untagged"] or 0),
            "totalBytes": int(row["total_bytes"] or 0),
            "totalDurationSec": float(row["total_duration"] or 0),
            "folders": len(rt.library.list_folders()),
        }

    @router.post("/api/cadence/collection/tracks/delete")
    async def delete_track(body: TrackDeleteBody, request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        folders = rt.library.list_folders()
        if not folders:
            raise HTTPException(status_code=400, detail="No music folders configured")
        target = Path(body.path).resolve()
        roots = [Path(str(f["path"])).resolve() for f in folders]
        if not any(target.is_relative_to(root) for root in roots):
            raise HTTPException(status_code=403, detail="Path is outside the music folders")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Library file not found")

        def _remove() -> None:
            target.unlink()
            for root in roots:
                if not target.is_relative_to(root):
                    continue
                parent = target.parent
                while parent != root and parent.is_dir():
                    try:
                        parent.rmdir()
                        parent = parent.parent
                    except OSError:
                        break
                break

        await asyncio.to_thread(_remove)
        with rt.library._lock:
            conn = rt.library._require_conn()
            conn.execute("DELETE FROM tracks WHERE abs_path = ?", (str(target),))
            conn.commit()
            rt.library.rebuild_fts()
        try:
            await rt.ingestor.trigger_navidrome_scan()
        except Exception:
            pass
        return {"ok": True, "path": str(target)}

    @router.get("/api/cadence/collection/cover")
    async def cover(request: Request, path: str) -> Response:
        """Serve embedded / sidecar cover art for an arbitrary file path.

        Used by the Downloads inbox, whose rows are slskd library-dir files
        without native track IDs. Mirrors the Subsonic getCoverArt resolution
        (embedded art first, then common sidecar names).
        """
        rt = request.app.state.runtime
        if not path:
            return Response(status_code=404)
        target = Path(path).resolve()
        roots: list[Path] = []
        try:
            for f in rt.library.list_folders():
                roots.append(Path(str(f["path"])).resolve())
        except Exception:
            pass
        lib = rt.config.slskd.library_dir
        if lib:
            try:
                roots.append(Path(lib).resolve())
            except Exception:
                pass
        if roots and not any(target.is_relative_to(r) for r in roots):
            return Response(status_code=403)

        art_bytes: bytes | None = None
        art_mime: str | None = None
        if target.is_file():
            from cadence_gateway.library.scanner import extract_embedded_art

            extracted = await asyncio.to_thread(extract_embedded_art, target)
            if extracted:
                art_bytes, art_mime = extracted
            else:
                for name in (
                    "cover.jpg",
                    "cover.png",
                    "folder.jpg",
                    "folder.png",
                    "front.jpg",
                    "front.png",
                ):
                    sidecar = target.parent / name
                    if sidecar.is_file():
                        art_bytes = await asyncio.to_thread(sidecar.read_bytes)
                        art_mime = "image/png" if sidecar.suffix.lower() == ".png" else "image/jpeg"
                        break
        if not art_bytes:
            return Response(status_code=404)
        return Response(
            content=art_bytes,
            media_type=art_mime or "image/jpeg",
            headers={"Cache-Control": "public, max-age=604800"},
        )

    return router