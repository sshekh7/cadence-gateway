"""Read-only direct access to a local Navidrome sqlite database.

Used by the web backfill and cover-art routes so the console can resolve
Navidrome media-file ids and embedded artwork without Navidrome auth.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any


def navidrome_db_path(binary: Path | None = None) -> Path | None:
    """Best-guess location of the local Navidrome sqlite database."""
    candidates: list[Path] = []
    if binary is not None:
        candidates.append(binary.parent / "data" / "navidrome.db")
        candidates.append(binary.parent / "navidrome.db")
    candidates.append(Path.home() / "navidrome" / "data" / "navidrome.db")
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "navidrome" / "data" / "navidrome.db")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def lookup_track(db: Path, tid: str) -> dict[str, str] | None:
    """Resolve a Navidrome media-file id to title/album/artist, or None."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        cur = con.cursor()
        cur.execute(
            "select title, album, artist from media_file where id = ?", (tid,)
        )
        row = cur.fetchone()
        con.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    return {
        "title": str(row[0] or "").strip(),
        "album": str(row[1] or "").strip(),
        "artist": str(row[2] or "").strip(),
    }


def lookup_path(db: Path, tid: str) -> str | None:
    """Return the on-disk path for a Navidrome media-file id, or None."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        cur = con.cursor()
        cur.execute("select path from media_file where id = ?", (tid,))
        row = cur.fetchone()
        con.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    return str(row[0])


def _music_folder(binary: Path | None) -> Path | None:
    """MusicFolder declared in the Navidrome config next to its binary."""
    if binary is None:
        return None
    cfg = binary.parent / "navidrome.toml"
    if not cfg.is_file():
        return None
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    match = re.search(r'MusicFolder\s*=\s*"([^"]+)"', text)
    if not match:
        return None
    path = Path(match.group(1))
    return path if path.is_dir() else None


def _resolve_media_path(binary: Path | None, rel_path: str) -> Path | None:
    """Navidrome stores relative paths; anchor them at the music folder."""
    candidates: list[Path] = []
    music = _music_folder(binary)
    if music is not None:
        candidates.append(music / rel_path)
    if binary is not None:
        candidates.append(binary.parent / rel_path)
        candidates.append(binary.parent / "data" / rel_path)
    home = Path.home()
    candidates.append(home / "Music" / rel_path)
    candidates.append(home / rel_path)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _sniff_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def extract_cover(path: Path) -> tuple[bytes | None, str]:
    """Pull the largest embedded image out of an audio file, if any."""
    try:
        from mutagen import File as MFile

        f = MFile(str(path))
    except Exception:
        return None, ""
    if f is None:
        return None, ""

    best_len, best_data, best_mime = 0, None, "image/jpeg"
    tags = getattr(f, "tags", None)
    if tags is not None:
        try:
            values = list(tags.values())
        except Exception:
            values = []
        for v in values:
            subs = v if isinstance(v, (list, tuple)) else [v]
            for item in subs:
                mime = ""
                if isinstance(item, (bytes, bytearray)):
                    data = bytes(item)
                    mime = _sniff_image_mime(data) or ""
                    if not mime and type(item).__name__ == "MP4Cover":
                        mime = (
                            "image/png"
                            if getattr(item, "imageformat", 0) == 1
                            else "image/jpeg"
                        )
                else:
                    data = (
                        getattr(item, "data", None)
                        or getattr(item, "byte_data", None)
                        or getattr(item, "imagedata", None)
                    )
                    if not data:
                        continue
                    mime = str(getattr(item, "mime", "") or "")
                    if not mime.startswith("image/"):
                        mime = _sniff_image_mime(data) or ""
                        if not mime:
                            if type(item).__name__ == "MP4Cover":
                                mime = (
                                    "image/png"
                                    if getattr(item, "imageformat", 0) == 1
                                    else "image/jpeg"
                                )
                            else:
                                continue
                if len(data) > best_len:
                    best_len, best_data, best_mime = len(data), data, mime or "image/jpeg"

    for pic in getattr(f, "pictures", None) or []:
        data = getattr(pic, "data", None)
        if data and len(data) > best_len:
            best_len, best_data, best_mime = len(data), data, str(
                getattr(pic, "mime", None) or "image/jpeg"
            )

    if best_data:
        return best_data, best_mime
    return None, ""


def cover_for_track_id(binary: Path | None, tid: str) -> tuple[bytes | None, str]:
    """Embedded artwork for a Navidrome media-file id, via the local db."""
    db = navidrome_db_path(binary)
    if db is None:
        return None, ""
    rel = lookup_path(db, tid)
    if not rel:
        return None, ""
    resolved = _resolve_media_path(binary, rel)
    if resolved is None:
        return None, ""
    return extract_cover(resolved)


def track_for_id(binary: Path | None, tid: str) -> dict[str, Any] | None:
    db = navidrome_db_path(binary)
    if db is None:
        return None
    return lookup_track(db, tid)