"""Incremental mutagen-based music library scanner for LibraryStore."""

from __future__ import annotations

import hashlib
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import mutagen

from cadence_gateway.catalog.blending import clean_search_text
from cadence_gateway.library.store import LibraryStore

logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {".flac", ".mp3", ".m4a", ".mp4", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".wv"}
_LOSSLESS_EXTENSIONS = {"flac", "wav", "aiff", "alac", "wv"}
_SKIP_SUFFIXES = {".part", ".tmp", ".crdownload"}


def _stable_id(prefix: str, key: str) -> str:
    return hashlib.md5(f"{prefix}:{key}".encode("utf-8")).hexdigest()[:22]


def _first_tag(tags: Any, *keys: str, default: str = "") -> str:
    if not tags:
        return default
    for k in keys:
        val = tags.get(k)
        if isinstance(val, (list, tuple)) and val:
            s = str(val[0]).strip()
            if s:
                return s
        elif isinstance(val, str) and val.strip():
            return val.strip()
    return default


def _parse_int_prefix(raw: str, default: int = 0) -> int:
    if not raw:
        return default
    head = raw.split("/", 1)[0].strip()
    try:
        return int(head)
    except ValueError:
        return default


def _has_embedded_art(raw_audio: Any) -> bool:
    if raw_audio is None:
        return False
    if hasattr(raw_audio, "pictures") and getattr(raw_audio, "pictures", None):
        return True
    tags = getattr(raw_audio, "tags", None)
    if tags is None:
        return False
    try:
        for k in tags.keys():
            ks = str(k)
            if ks.startswith("APIC") or ks == "covr" or ks == "metadata_block_picture":
                return True
    except Exception:
        pass
    return False


def extract_embedded_art(file_path: Path) -> tuple[bytes, str] | None:
    """Extract embedded cover art bytes + MIME type from an audio file using mutagen."""
    try:
        audio = mutagen.File(str(file_path))
    except Exception:
        return None
    if audio is None:
        return None

    # FLAC / Ogg
    pics = getattr(audio, "pictures", None)
    if pics:
        pic = pics[0]
        data = getattr(pic, "data", b"")
        mime = getattr(pic, "mime", "image/jpeg") or "image/jpeg"
        if data:
            return bytes(data), str(mime)

    tags = getattr(audio, "tags", None)
    if not tags:
        return None

    # ID3 (MP3 / AIFF)
    for k in list(tags.keys()):
        if str(k).startswith("APIC"):
            frame = tags.get(k)
            data = getattr(frame, "data", b"")
            mime = getattr(frame, "mime", "image/jpeg") or "image/jpeg"
            if data:
                return bytes(data), str(mime)

    # MP4 / M4A
    covr = tags.get("covr")
    if isinstance(covr, list) and covr:
        item = covr[0]
        data = bytes(item)
        fmt = getattr(item, "imageformat", None)
        mime = "image/png" if fmt == 14 else "image/jpeg"
        if data:
            return data, mime

    return None


def _read_audio_metadata(file_path: Path) -> dict[str, Any]:
    easy = mutagen.File(str(file_path), easy=True)
    raw = mutagen.File(str(file_path))
    info = getattr(raw, "info", None) or getattr(easy, "info", None)
    tags = getattr(easy, "tags", None)

    title = _first_tag(tags, "title", default=file_path.stem)
    artist = _first_tag(tags, "artist", "performer", default="Unknown Artist")
    album_artist = _first_tag(tags, "albumartist", "album artist", default=artist)
    album = _first_tag(tags, "album", default="Unknown Album")
    genre = _first_tag(tags, "genre", default="")
    date_str = _first_tag(tags, "date", "year", "originaldate", default="")
    year = _parse_int_prefix(date_str[:4] if len(date_str) >= 4 else date_str, 0)
    track_no = _parse_int_prefix(_first_tag(tags, "tracknumber", default="0"), 0)
    disc_no = max(1, _parse_int_prefix(_first_tag(tags, "discnumber", default="1"), 1))
    comp_raw = _first_tag(tags, "compilation", default="0").lower()
    compilation = 1 if comp_raw in ("1", "true", "yes") else 0

    duration = float(getattr(info, "length", 0.0) or 0.0)
    raw_br = int(getattr(info, "bitrate", 0) or 0)
    bit_rate = raw_br // 1000 if raw_br > 2000 else raw_br
    sample_rate = int(getattr(info, "sample_rate", 0) or 0)
    channels = int(getattr(info, "channels", 0) or 0)
    suffix = file_path.suffix.lstrip(".").lower()

    return {
        "title": title,
        "artist": artist,
        "album_artist": album_artist,
        "album": album,
        "genre": genre,
        "year": year,
        "track_number": track_no,
        "disc_number": disc_no,
        "compilation": compilation,
        "duration": round(duration, 3),
        "bit_rate": bit_rate,
        "sample_rate": sample_rate,
        "channels": channels,
        "suffix": suffix,
        "has_cover_art": 1 if _has_embedded_art(raw) else 0,
        "sort_title": title.lower(),
    }


class LibraryScanner:
    """Incremental filesystem scanner that keeps LibraryStore synchronized with disk."""

    def __init__(self, library: LibraryStore, fallback_dirs: list[str] | None = None) -> None:
        self.library = library
        self.fallback_dirs = [d for d in (fallback_dirs or []) if d]
        self.scanning = False
        self.last_scan_count = 0
        self.last_scan_at: str | None = None

    def _resolve_folders(self) -> list[tuple[int, Path]]:
        with self.library._lock:
            conn = self.library._require_conn()
            rows = conn.execute("SELECT id, path FROM music_folders ORDER BY id ASC").fetchall()
            if rows:
                return [(int(r["id"]), Path(str(r["path"]))) for r in rows]

            out: list[tuple[int, Path]] = []
            for idx, d in enumerate(self.fallback_dirs, start=1):
                p = Path(d).expanduser()
                if p.is_dir():
                    conn.execute(
                        "INSERT OR IGNORE INTO music_folders (id, name, path) VALUES (?, ?, ?)",
                        (idx, p.name or "Music", str(p)),
                    )
                    out.append((idx, p))
            conn.commit()
            return out

    def _upsert_track_row(
        self,
        conn: Any,
        *,
        folder_id: int,
        rel_path: str,
        abs_path: str,
        st_size: int,
        st_mtime_ns: int,
        meta: dict[str, Any],
        existing_artists: dict[str, str],
        existing_albums: dict[tuple[str, str], str],
    ) -> None:
        existing = conn.execute(
            "SELECT id FROM tracks WHERE abs_path = ? OR (folder_id = ? AND path = ?)",
            (abs_path, folder_id, rel_path),
        ).fetchone()
        track_id = str(existing["id"]) if existing else _stable_id("tr", rel_path.lower())

        artist_norm = meta["artist"].strip().lower()
        album_artist_norm = meta["album_artist"].strip().lower() or artist_norm
        album_norm = meta["album"].strip().lower()

        artist_id = existing_artists.get(artist_norm)
        if not artist_id:
            artist_id = _stable_id("ar", artist_norm)
            existing_artists[artist_norm] = artist_id
            conn.execute(
                "INSERT OR IGNORE INTO artists (id, name, sort_name) VALUES (?, ?, ?)",
                (artist_id, meta["artist"], artist_norm),
            )

        album_artist_id = existing_artists.get(album_artist_norm)
        if not album_artist_id:
            album_artist_id = _stable_id("ar", album_artist_norm)
            existing_artists[album_artist_norm] = album_artist_id
            conn.execute(
                "INSERT OR IGNORE INTO artists (id, name, sort_name) VALUES (?, ?, ?)",
                (album_artist_id, meta["album_artist"], album_artist_norm),
            )

        album_key = (album_artist_norm, album_norm)
        album_id = existing_albums.get(album_key)
        if not album_id:
            album_id = _stable_id("al", f"{album_artist_norm}|{album_norm}")
            existing_albums[album_key] = album_id
            conn.execute(
                """
                INSERT OR IGNORE INTO albums
                    (id, name, artist_id, artist_name, sort_name, genre, compilation, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    album_id,
                    meta["album"],
                    album_artist_id,
                    meta["album_artist"],
                    album_norm,
                    meta["genre"],
                    meta["compilation"],
                    datetime.now(timezone.utc).isoformat(),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT OR REPLACE INTO tracks
                (id, folder_id, path, abs_path, title, album, album_id, artist, artist_id,
                 album_artist, album_artist_id, genre, track_number, disc_number, year,
                 duration, bit_rate, sample_rate, channels, size, suffix, has_cover_art,
                 compilation, sort_title, lyrics, mtime_ns, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?)
            """,
            (
                track_id,
                folder_id,
                rel_path,
                abs_path,
                meta["title"],
                meta["album"],
                album_id,
                meta["artist"],
                artist_id,
                meta["album_artist"],
                album_artist_id,
                meta["genre"],
                meta["track_number"],
                meta["disc_number"],
                meta["year"],
                meta["duration"],
                meta["bit_rate"],
                meta["sample_rate"],
                meta["channels"],
                st_size,
                meta["suffix"],
                meta["has_cover_art"],
                meta["compilation"],
                meta["sort_title"],
                st_mtime_ns,
                now_iso,
                now_iso,
            ),
        )

    def _dedupe_tracks(self, conn: Any) -> int:
        """Mark duplicate copies across folders, keeping the highest-quality canonical file."""
        default_row = conn.execute("SELECT id FROM music_folders WHERE is_default = 1 LIMIT 1").fetchone()
        default_fid = int(default_row["id"]) if default_row else 1

        rows = conn.execute(
            "SELECT id, folder_id, artist, title, duration, suffix, bit_rate, size FROM tracks"
        ).fetchall()

        groups: dict[tuple[str, str], list[Any]] = {}
        for r in rows:
            a_norm = clean_search_text(str(r["artist"] or ""))
            t_norm = clean_search_text(str(r["title"] or ""))
            if not a_norm or not t_norm:
                continue
            groups.setdefault((a_norm, t_norm), []).append(r)

        dup_ids: list[str] = []
        keep_ids: list[str] = []

        for candidates in groups.values():
            if len(candidates) == 1:
                keep_ids.append(str(candidates[0]["id"]))
                continue

            # Rank by lossless > bitrate > file size > default folder
            def _rank(row: Any) -> tuple[int, int, int, int]:
                suf = str(row["suffix"] or "").lower()
                return (
                    1 if suf in _LOSSLESS_EXTENSIONS else 0,
                    int(row["bit_rate"] or 0),
                    int(row["size"] or 0),
                    1 if int(row["folder_id"] or 0) == default_fid else 0,
                )

            ordered = sorted(candidates, key=_rank, reverse=True)
            canon = ordered[0]
            canon_dur = float(canon["duration"] or 0)
            keep_ids.append(str(canon["id"]))

            for other in ordered[1:]:
                other_dur = float(other["duration"] or 0)
                if canon_dur <= 0 or other_dur <= 0 or abs(canon_dur - other_dur) <= 4.0:
                    dup_ids.append(str(other["id"]))
                else:
                    keep_ids.append(str(other["id"]))

        if keep_ids:
            conn.executemany("UPDATE tracks SET is_duplicate = 0 WHERE id = ?", [(i,) for i in keep_ids])
        if dup_ids:
            conn.executemany("UPDATE tracks SET is_duplicate = 1 WHERE id = ?", [(i,) for i in dup_ids])
        return len(dup_ids)

    def _recompute_aggregates(self, conn: Any) -> None:
        conn.execute(
            """
            UPDATE albums SET
                song_count = COALESCE((SELECT COUNT(*) FROM tracks t WHERE t.album_id = albums.id AND t.is_duplicate = 0), 0),
                duration = COALESCE((SELECT SUM(t.duration) FROM tracks t WHERE t.album_id = albums.id AND t.is_duplicate = 0), 0),
                size = COALESCE((SELECT SUM(t.size) FROM tracks t WHERE t.album_id = albums.id AND t.is_duplicate = 0), 0),
                min_year = COALESCE((SELECT MIN(NULLIF(t.year, 0)) FROM tracks t WHERE t.album_id = albums.id AND t.is_duplicate = 0), 0),
                max_year = COALESCE((SELECT MAX(NULLIF(t.year, 0)) FROM tracks t WHERE t.album_id = albums.id AND t.is_duplicate = 0), 0)
            """
        )
        conn.execute(
            """
            UPDATE artists SET
                song_count = COALESCE((SELECT COUNT(*) FROM tracks t WHERE t.artist_id = artists.id AND t.is_duplicate = 0), 0),
                album_count = COALESCE((SELECT COUNT(DISTINCT t.album_id) FROM tracks t WHERE (t.artist_id = artists.id OR t.album_artist_id = artists.id) AND t.is_duplicate = 0), 0)
            """
        )

    def scan_file(self, file_path: Path) -> bool:
        """Scan and upsert a single newly ingested audio file immediately."""
        if not file_path.is_file() or file_path.suffix.lower() not in AUDIO_EXTENSIONS:
            return False
        folders = self._resolve_folders()
        folder_id = 1
        rel_path = file_path.name
        resolved = file_path.resolve()
        for fid, root in folders:
            try:
                rel_path = resolved.relative_to(root.resolve()).as_posix()
                folder_id = fid
                break
            except ValueError:
                continue

        st = file_path.stat()
        meta = _read_audio_metadata(file_path)

        with self.library._lock:
            conn = self.library._require_conn()
            existing_artists = {
                str(r["name"]).strip().lower(): str(r["id"])
                for r in conn.execute("SELECT id, name FROM artists").fetchall()
            }
            existing_albums = {
                (str(r["artist_name"]).strip().lower(), str(r["name"]).strip().lower()): str(r["id"])
                for r in conn.execute("SELECT id, artist_name, name FROM albums").fetchall()
            }
            self._upsert_track_row(
                conn,
                folder_id=folder_id,
                rel_path=rel_path,
                abs_path=str(resolved),
                st_size=st.st_size,
                st_mtime_ns=st.st_mtime_ns,
                meta=meta,
                existing_artists=existing_artists,
                existing_albums=existing_albums,
            )
            self._dedupe_tracks(conn)
            self._recompute_aggregates(conn)
            conn.commit()
        self.library.rebuild_fts()
        return True

    def scan_all(self) -> dict[str, int]:
        """Incrementally scan all configured music folders and prune deleted files."""
        self.scanning = True
        scanned = 0
        skipped = 0
        pruned = 0
        now = time.time()
        try:
            folders = self._resolve_folders()
            with self.library._lock:
                conn = self.library._require_conn()
                known_rows = conn.execute(
                    "SELECT id, abs_path, mtime_ns, size FROM tracks"
                ).fetchall()
                known_by_path = {
                    str(r["abs_path"]): (str(r["id"]), int(r["mtime_ns"] or 0), int(r["size"] or 0))
                    for r in known_rows
                    if r["abs_path"]
                }
                existing_artists = {
                    str(r["name"]).strip().lower(): str(r["id"])
                    for r in conn.execute("SELECT id, name FROM artists").fetchall()
                }
                existing_albums = {
                    (str(r["artist_name"]).strip().lower(), str(r["name"]).strip().lower()): str(r["id"])
                    for r in conn.execute("SELECT id, artist_name, name FROM albums").fetchall()
                }

            seen_paths: set[str] = set()
            to_upsert: list[tuple[int, str, str, int, int, dict[str, Any]]] = []

            for fid, root in folders:
                if not root.is_dir():
                    continue
                for dirpath, _, filenames in os.walk(root):
                    for fname in filenames:
                        fpath = Path(dirpath) / fname
                        suf = fpath.suffix.lower()
                        if suf in _SKIP_SUFFIXES or suf not in AUDIO_EXTENSIONS:
                            continue
                        try:
                            st = fpath.stat()
                        except OSError:
                            continue
                        if (now - st.st_mtime) < 2.0:
                            continue
                        abs_str = str(fpath.resolve())
                        seen_paths.add(abs_str)
                        prev = known_by_path.get(abs_str)
                        if prev and prev[1] == st.st_mtime_ns and prev[2] == st.st_size:
                            skipped += 1
                            continue
                        try:
                            meta = _read_audio_metadata(fpath)
                        except Exception as exc:
                            logger.debug("Skipping unreadable audio %s: %s", fpath, exc)
                            continue
                        rel_path = fpath.resolve().relative_to(root.resolve()).as_posix()
                        to_upsert.append((fid, rel_path, abs_str, st.st_size, st.st_mtime_ns, meta))

            with self.library._lock:
                conn = self.library._require_conn()
                for fid, rel_path, abs_str, st_size, st_mtime_ns, meta in to_upsert:
                    self._upsert_track_row(
                        conn,
                        folder_id=fid,
                        rel_path=rel_path,
                        abs_path=abs_str,
                        st_size=st_size,
                        st_mtime_ns=st_mtime_ns,
                        meta=meta,
                        existing_artists=existing_artists,
                        existing_albums=existing_albums,
                    )
                    scanned += 1

                if folders:
                    for abs_str, (tid, _, _) in known_by_path.items():
                        if abs_str not in seen_paths and not Path(abs_str).is_file():
                            conn.execute("DELETE FROM tracks WHERE id = ?", (tid,))
                            pruned += 1

                if scanned or pruned:
                    dups = self._dedupe_tracks(conn)
                    self._recompute_aggregates(conn)
                else:
                    dups = 0
                conn.commit()

            if scanned or pruned:
                self.library.rebuild_fts()

            self.last_scan_count = scanned + skipped
            self.last_scan_at = datetime.now(timezone.utc).isoformat()
            return {"scanned": scanned, "skipped": skipped, "pruned": pruned, "duplicates": dups}
        finally:
            self.scanning = False
