"""Library ingestion: safe pathing, mutagen metadata/cover tagging, atomic move, Navidrome scan."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TDRC, TIT2, TPE1, TPE2, TRCK
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from cadence_gateway.config import GatewayConfig
from cadence_gateway.store.metadata import MetadataStore
from cadence_gateway.subsonic.proxy import NavidromeProxy

if TYPE_CHECKING:
    from cadence_gateway.catalog.artwork import ArtworkProxy
    from cadence_gateway.streaming.engine import StreamEngine

logger = logging.getLogger(__name__)

_INVALID_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MULTISPACE_RE = re.compile(r"\s+")
_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".mp4", ".ogg", ".opus", ".wav", ".aac"}
_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")


def sanitize_path_component(value: str | None, fallback: str = "Unknown") -> str:
    """Sanitize an artist, album, or title string into a Windows/POSIX-safe path component."""
    if not value:
        return fallback
    cleaned = _INVALID_PATH_CHARS_RE.sub(" ", str(value))
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip().strip(".")
    # Avoid Windows reserved device names.
    if cleaned.upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        cleaned = f"_{cleaned}"
    return cleaned[:120].strip() or fallback


def _norm_key(value: str) -> str:
    return _NORMALIZE_RE.sub("", value.lower())


def build_target_path(library_dir: Path, track: dict[str, Any], ext: str) -> Path:
    """Compute `<library_dir>/<Artist>/<Album>/<Track#> - <Title>.<ext>`."""
    artist = sanitize_path_component(
        str(track.get("albumArtist") or track.get("artist") or "Unknown Artist"),
        fallback="Unknown Artist",
    )
    album = sanitize_path_component(
        str(track.get("album") or track.get("title") or "Singles"),
        fallback="Singles",
    )
    title = sanitize_path_component(str(track.get("title") or track.get("id") or "Track"), fallback="Track")

    raw_track_num = track.get("track")
    track_num = 0
    if isinstance(raw_track_num, (int, float)) and int(raw_track_num) > 0:
        track_num = int(raw_track_num)
    elif isinstance(raw_track_num, str) and raw_track_num.strip().isdigit():
        track_num = max(0, int(raw_track_num.strip()))

    clean_ext = ext if ext.startswith(".") else f".{ext}"
    clean_ext = clean_ext.lower()
    filename = f"{track_num:02d} - {title}{clean_ext}" if track_num > 0 else f"{title}{clean_ext}"
    return library_dir / artist / album / filename


def tag_audio_file_sync(
    file_path: Path,
    track: dict[str, Any],
    artwork_bytes: bytes | None = None,
    artwork_mime: str = "image/jpeg",
) -> bool:
    """Embed artist, album, title, track number, year, and cover art via mutagen."""
    title = str(track.get("title") or "").strip()
    artist = str(track.get("artist") or "").strip()
    album_artist = str(track.get("albumArtist") or artist).strip()
    album = str(track.get("album") or title or "Singles").strip()
    year_val = track.get("year")
    year_str = str(year_val).strip() if year_val else ""
    raw_track = track.get("track")
    track_num = int(raw_track) if isinstance(raw_track, (int, float)) and int(raw_track) > 0 else 0

    suffix = file_path.suffix.lower()
    try:
        if suffix == ".mp3":
            try:
                tags = ID3(file_path)
            except ID3NoHeaderError:
                tags = ID3()

            if title:
                tags["TIT2"] = TIT2(encoding=3, text=[title])
            if artist:
                tags["TPE1"] = TPE1(encoding=3, text=[artist])
            if album_artist:
                tags["TPE2"] = TPE2(encoding=3, text=[album_artist])
            if album:
                tags["TALB"] = TALB(encoding=3, text=[album])
            if track_num > 0:
                tags["TRCK"] = TRCK(encoding=3, text=[str(track_num)])
            if year_str:
                tags["TDRC"] = TDRC(encoding=3, text=[year_str])
            if artwork_bytes:
                tags.delall("APIC")
                tags.add(
                    APIC(
                        encoding=3,
                        mime=artwork_mime or "image/jpeg",
                        type=3,
                        desc="Cover",
                        data=artwork_bytes,
                    )
                )
            tags.save(file_path, v2_version=3)
            return True

        if suffix in {".m4a", ".mp4", ".aac"}:
            mp4 = MP4(file_path)
            if mp4.tags is None:
                mp4.add_tags()
            tags = mp4.tags
            assert tags is not None
            if title:
                tags["\xa9nam"] = [title]
            if artist:
                tags["\xa9ART"] = [artist]
            if album_artist:
                tags["aART"] = [album_artist]
            if album:
                tags["\xa9alb"] = [album]
            if year_str:
                tags["\xa9day"] = [year_str]
            if track_num > 0:
                tags["trkn"] = [(track_num, 0)]
            if artwork_bytes:
                img_fmt = (
                    MP4Cover.FORMAT_PNG
                    if "png" in (artwork_mime or "").lower()
                    else MP4Cover.FORMAT_JPEG
                )
                tags["covr"] = [MP4Cover(artwork_bytes, imageformat=img_fmt)]
            mp4.save(file_path)
            return True

        if suffix == ".flac":
            flac = FLAC(file_path)
            if title:
                flac["title"] = [title]
            if artist:
                flac["artist"] = [artist]
            if album_artist:
                flac["albumartist"] = [album_artist]
            if album:
                flac["album"] = [album]
            if track_num > 0:
                flac["tracknumber"] = [str(track_num)]
            if year_str:
                flac["date"] = [year_str]
            if artwork_bytes:
                flac.clear_pictures()
                pic = Picture()
                pic.type = 3
                pic.mime = artwork_mime or "image/jpeg"
                pic.desc = "Cover"
                pic.data = artwork_bytes
                flac.add_picture(pic)
            flac.save()
            return True

        if suffix in {".ogg", ".opus"}:
            ogg = OggOpus(file_path) if suffix == ".opus" else OggVorbis(file_path)
            if title:
                ogg["title"] = [title]
            if artist:
                ogg["artist"] = [artist]
            if album_artist:
                ogg["albumartist"] = [album_artist]
            if album:
                ogg["album"] = [album]
            if track_num > 0:
                ogg["tracknumber"] = [str(track_num)]
            if year_str:
                ogg["date"] = [year_str]
            if artwork_bytes:
                pic = Picture()
                pic.type = 3
                pic.mime = artwork_mime or "image/jpeg"
                pic.desc = "Cover"
                pic.data = artwork_bytes
                ogg["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
            ogg.save()
            return True
    except Exception as exc:
        logger.warning("Mutagen tagging failed for %s: %s", file_path, exc)
        return False

    return False


class LibraryIngestor:
    """Handles duplicate checks, metadata/cover tagging, atomic ingest, and Navidrome scan triggers."""

    def __init__(
        self,
        config: GatewayConfig,
        metadata: MetadataStore,
        proxy: NavidromeProxy,
        artwork: ArtworkProxy | None = None,
        streaming: StreamEngine | None = None,
        scanner: Any | None = None,
    ) -> None:
        self.config = config
        self.metadata = metadata
        self.proxy = proxy
        self.artwork = artwork
        self.scanner = scanner
        self.streaming = streaming
        self._last_auth_params: dict[str, str] = {}

    def update_navidrome_auth(self, pairs: list[tuple[str, str]] | dict[str, str]) -> None:
        """Remember recent valid Subsonic auth params so background scans authenticate cleanly."""
        items = pairs.items() if isinstance(pairs, dict) else pairs
        captured: dict[str, str] = {}
        for k, v in items:
            if k in {"u", "p", "t", "s", "v", "c"} and v:
                captured[k] = v
        if captured.get("u") and (captured.get("t") or captured.get("p")):
            self._last_auth_params = captured

    def last_auth_params(self) -> dict[str, str]:
        """Copy of the most recent valid Subsonic auth params (empty until captured)."""
        return dict(self._last_auth_params)

    def find_existing_library_track(self, track: dict[str, Any]) -> Path | None:
        """Return an existing file in library_dir matching artist/album/title to prevent duplicates."""
        eff_dir = self.config.effective_download_library_dir()
        if not eff_dir:
            return None
        lib_dir = Path(eff_dir)
        if not lib_dir.is_dir():
            return None

        artist = sanitize_path_component(
            str(track.get("albumArtist") or track.get("artist") or ""),
            fallback="Unknown Artist",
        )
        album = sanitize_path_component(
            str(track.get("album") or track.get("title") or ""),
            fallback="Singles",
        )
        target_title_norm = _norm_key(str(track.get("title") or ""))
        if not target_title_norm:
            return None

        album_dir = lib_dir / artist / album
        if not album_dir.is_dir():
            return None

        for child in album_dir.iterdir():
            if not child.is_file() or child.name.startswith("."):
                continue
            if child.suffix.lower() not in _AUDIO_EXTS:
                continue
            stem = re.sub(r"^\d+\s*-\s*", "", child.stem)
            if _norm_key(stem) == target_title_norm:
                return child
        return None

    async def trigger_navidrome_scan(self) -> bool:
        """Ask Navidrome to rescan library_dir immediately if recent Subsonic auth exists."""
        if not self._last_auth_params:
            return False
        params = {**self._last_auth_params, "f": "json"}
        res = await self.proxy.query_json("/rest/startScan.view", params=params)
        if not res:
            return False
        return res.get("subsonic-response", {}).get("status") == "ok"

    async def _fetch_cover_for_track(self, track: dict[str, Any]) -> tuple[bytes, str] | None:
        if self.artwork is None:
            return None
        cover_id = str(track.get("coverArt") or track.get("id") or "")
        if not cover_id:
            return None
        try:
            return await self.artwork.get_cover_bytes(cover_id, size=600)
        except Exception as exc:
            logger.debug("Cover fetch skipped for %s: %s", cover_id, exc)
            return None

    async def ingest_file(
        self,
        track: dict[str, Any],
        source_path: Path,
        *,
        remove_source: bool = False,
        downloads_root: Path | None = None,
    ) -> Path:
        """Tag audio file with metadata + artwork and atomically place it into library_dir."""
        eff_dir = self.config.effective_download_library_dir()
        if not eff_dir:
            raise RuntimeError("No music folder or download directory is configured")

        lib_dir = Path(eff_dir)
        dest_path = build_target_path(lib_dir, track, source_path.suffix or ".mp3")
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        cover = await self._fetch_cover_for_track(track)
        art_bytes, art_mime = cover if cover else (None, "image/jpeg")

        tmp_dest = dest_path.with_name(f".{dest_path.stem}.tmp.{os.getpid()}{dest_path.suffix}")

        def _stage_and_place() -> Path:
            try:
                shutil.copy2(source_path, tmp_dest)
                tag_audio_file_sync(tmp_dest, track, art_bytes, art_mime)
                with open(tmp_dest, "r+b") as handle:
                    os.fsync(handle.fileno())
                os.replace(tmp_dest, dest_path)
            except Exception:
                if tmp_dest.exists():
                    try:
                        tmp_dest.unlink()
                    except OSError:
                        pass
                raise

            if remove_source and source_path.exists():
                try:
                    source_path.unlink()
                except OSError as exc:
                    logger.debug("Could not unlink source %s: %s", source_path, exc)
                # Clean empty album/transfer directories left behind in downloads_dir.
                if downloads_root:
                    parent = source_path.parent
                    try:
                        resolved_root = downloads_root.resolve()
                        while parent != resolved_root and resolved_root in parent.resolve().parents:
                            if any(parent.iterdir()):
                                break
                            parent.rmdir()
                            parent = parent.parent
                    except OSError:
                        pass
            return dest_path

        placed = await asyncio.to_thread(_stage_and_place)
        if self.scanner is not None:
            try:
                await asyncio.to_thread(self.scanner.scan_file, placed)
            except Exception as exc:
                logger.debug("Single-file library scan failed for %s: %s", placed, exc)
        if self.config.library_mode != "native":
            await self.trigger_navidrome_scan()
        return placed

    async def promote_from_cache(self, track_id: str, *, fetch_if_missing: bool = False) -> Path | None:
        """Promote a full cached audio file from audio_cache into library_dir (hybrid fallback)."""
        if self.streaming is None or not self.config.effective_download_library_dir():
            return None

        track = self.metadata.tracks.get(track_id)
        if not isinstance(track, dict):
            return None

        existing = self.find_existing_library_track(track)
        if existing is not None:
            return existing

        cached_file = self.streaming.cache.find_full_track(track_id)
        if cached_file is None and fetch_if_missing:
            cached_file = await self.streaming.cache_full_track(track_id)

        if cached_file is None or not cached_file.is_file():
            return None

        return await self.ingest_file(track, cached_file, remove_source=False)
