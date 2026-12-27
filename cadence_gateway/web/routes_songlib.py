"""Song library management: list every file on disk, edit tags, queue lossless/replace downloads.

Mirrors the original Cadence iOS song-management flow: one screen lists the whole
library; per song you can fix metadata (mutagen + Navidrome rescan), pull a
lossless copy over Soulseek, or replace an existing downloaded file.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from cadence_gateway.soulseek.ingestor import tag_audio_file_sync

logger = logging.getLogger(__name__)

_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".mp4", ".aac", ".ogg", ".opus", ".wav"}
_LOSSLESS_EXTS = {".flac", ".wav", ".aiff", ".aif", ".alac"}
_TRACKNUM_RE = re.compile(r"^(\d{1,3})\s*[-_.)]\s*")


class MetadataBody(BaseModel):
    path: str
    title: str | None = None
    artist: str | None = None
    albumArtist: str | None = None
    album: str | None = None
    track: int | None = None
    year: str | None = None


class SongDownloadBody(BaseModel):
    path: str
    replace: bool = False
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    durationSeconds: int | None = None


class SongDeleteBody(BaseModel):
    path: str


def _derive_from_path(path: Path) -> tuple[str, str, str]:
    """Folder fallback: <library>/[Artist/]Album/<NN - >Title.ext.

    Skips purely-numeric ancestors (some ingests leave a track-number folder
    between the library root and the album folder).
    """
    stem = path.stem
    m = _TRACKNUM_RE.match(stem)
    title = stem[m.end() :] if m else stem
    album = ""
    artist = ""
    for parent in path.parents:
        if not parent.is_dir():
            continue
        if parent.name.strip().isdigit():
            continue
        if not album:
            album = parent.name
            continue
        artist = parent.name
        break
    return artist, album, title


def _read_tags(path: Path) -> dict[str, Any]:
    """Best-effort easy-tag read; empty dict when mutagen cannot parse."""
    out: dict[str, Any] = {}
    try:
        from mutagen import File as MFile

        audio = MFile(str(path), easy=True)
        if audio is None:
            return out

        def first(key: str) -> str:
            value = audio.get(key)
            if isinstance(value, list):
                value = value[0] if value else ""
            return str(value or "").strip()

        title = first("title")
        artist = first("artist")
        album = first("album")
        date = first("date")
        track_raw = first("tracknumber")
        track: int | None = None
        if track_raw:
            digits = "".join(ch for ch in track_raw.split("/")[0] if ch.isdigit())
            track = int(digits) if digits else None
        if title:
            out["title"] = title
        if artist:
            out["artist"] = artist
        if album:
            out["album"] = album
        if date:
            out["year"] = date
        if track:
            out["track"] = track
    except Exception:
        return {}
    return out


def _tracknum_key(name: str) -> tuple[int, str]:
    m = _TRACKNUM_RE.match(name)
    return (int(m.group(1)) if m else 9999, name.lower())


def _scan_library(root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    files = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in _AUDIO_EXTS]
    files.sort(key=lambda p: (str(p.parent).lower(), _tracknum_key(p.name)))
    for p in files:
        suffix = p.suffix.lower()
        h_artist, h_album, h_title = _derive_from_path(p)
        tags = _read_tags(p)
        title = (tags.get("title") or h_title).strip()
        artist = (tags.get("artist") or h_artist).strip()
        album = (tags.get("album") or h_album).strip()
        m = _TRACKNUM_RE.match(p.stem)
        ext = suffix.lstrip(".")
        try:
            st = p.stat()
            size = st.st_size
            mtime = int(st.st_mtime * 1000)
        except OSError:
            size, mtime = 0, 0
        rows.append(
            {
                "path": str(p),
                "artist": artist,
                "album": album,
                "title": title,
                "track": tags.get("track") or (int(m.group(1)) if m else None),
                "ext": ext,
                "lossless": suffix in _LOSSLESS_EXTS,
                "sizeBytes": size,
                "sizeMb": f"{size / (1024 * 1024):.1f}",
                "mtimeMs": mtime,
            }
        )
    return rows


def build_songlib_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/cadence/songlib/tracks")
    async def list_tracks(
        request: Request, limit: int = 200, offset: int = 0, q: str = ""
    ) -> dict[str, Any]:
        rt = request.app.state.runtime
        lib = rt.config.slskd.library_dir
        if not lib:
            return {"tracks": [], "total": 0, "libraryDir": None, "limit": limit, "offset": offset}
        root = Path(lib)
        if not root.is_dir():
            return {"tracks": [], "total": 0, "libraryDir": str(root), "limit": limit, "offset": offset}
        rows = await asyncio.to_thread(_scan_library, root)
        nq = (q or "").strip().lower()
        if nq:
            rows = [
                r
                for r in rows
                if nq in f"{r['title']} {r['artist']} {r['album']}".lower()
            ]
        total = len(rows)
        page = rows[offset : offset + max(1, limit)]
        return {
            "tracks": page,
            "total": total,
            "libraryDir": str(root),
            "limit": limit,
            "offset": offset,
        }

    @router.post("/api/cadence/songlib/metadata")
    async def edit_metadata(body: MetadataBody, request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        path = Path(body.path)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Library file not found")
        patch = {
            key: value
            for key, value in {
                "title": body.title,
                "artist": body.artist,
                "albumArtist": body.albumArtist,
                "album": body.album,
                "track": body.track,
                "year": body.year,
            }.items()
            if value is not None and str(value).strip() != ""
        }
        if not patch:
            raise HTTPException(status_code=422, detail="No metadata fields supplied")

        def _apply() -> None:
            tag_audio_file_sync(path, patch)

        await asyncio.to_thread(_apply)
        scan = await rt.ingestor.trigger_navidrome_scan()
        return {"ok": True, "scan": scan, "path": str(path)}

    @router.post("/api/cadence/songlib/download")
    async def queue_song_download(body: SongDownloadBody, request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        path = Path(body.path)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Library file not found")
        d_artist, d_album, d_title = _derive_from_path(path)
        tags = _read_tags(path)
        item = rt.manual_queue.add(
            artist=(body.artist or tags.get("artist") or d_artist).strip(),
            title=(body.title or tags.get("title") or d_title).strip(),
            album=(body.album or tags.get("album") or d_album).strip() or None,
            duration_seconds=body.durationSeconds,
        )
        if body.replace:
            item = rt.manual_queue.set_replace(item["id"], str(path)) or item
        return {"ok": True, "item": item}

    @router.post("/api/cadence/songlib/delete")
    async def delete_song(body: SongDeleteBody, request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        lib = rt.config.slskd.library_dir
        if not lib:
            raise HTTPException(status_code=400, detail="Library directory not configured")
        root = Path(lib).resolve()
        target = Path(body.path).resolve()
        if not target.is_relative_to(root) or target == root:
            raise HTTPException(status_code=403, detail="Path is outside the library directory")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Library file not found")

        def _remove() -> None:
            target.unlink()
            parent = target.parent
            while parent != root and parent.is_dir():
                try:
                    parent.rmdir()
                    parent = parent.parent
                except OSError:
                    break

        await asyncio.to_thread(_remove)
        scan = await rt.ingestor.trigger_navidrome_scan()
        return {"ok": True, "scan": scan, "path": str(target)}

    return router