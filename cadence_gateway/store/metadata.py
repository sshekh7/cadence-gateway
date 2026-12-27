"""Virtual catalog metadata and acquisition queue persistence."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from cadence_gateway.store.atomic import atomic_write_json, read_json_safe

DEEZER_GENRE_MAP: dict[int, str] = {
    0: "Music",
    132: "Pop",
    116: "Rap/Hip Hop",
    152: "Rock",
    113: "Dance",
    165: "R&B",
    85: "Alternative",
    106: "Electro",
    466: "Folk",
    144: "Reggae",
    129: "Jazz",
    98: "Classical",
    173: "Films/Games",
    464: "Metal",
    169: "Soul & Funk",
    2: "African Music",
    12: "Arabic Music",
    16: "Asian Music",
    15: "Blues",
    28: "Country",
    71: "Flamenco",
    81: "Indian Music",
    95: "Kids",
    197: "Latin Music",
    465: "Punk",
}


def resolve_genre_name(genre_val: Any, fallback: str = "Music") -> str:
    """Normalize numeric/string Deezer genre values for strict iOS Codable compatibility."""
    if isinstance(genre_val, str):
        stripped = genre_val.strip()
        if stripped and not stripped.lstrip("-").isdigit():
            return stripped
        if stripped.lstrip("-").isdigit():
            genre_val = int(stripped)

    if isinstance(genre_val, (int, float)) and not isinstance(genre_val, bool):
        mapped = DEEZER_GENRE_MAP.get(int(genre_val))
        if mapped:
            return mapped

    return fallback if isinstance(fallback, str) and fallback else "Music"


def _default_metadata_payload() -> dict[str, Any]:
    return {
        "tracks": {},
        "albums": {},
        "artists": {},
        "starred": {},
        "userStarred": {},
        "playlists": {},
        "userPlaylistTracks": {},
    }


class MetadataStore:
    """In-memory catalog store backed by debounced atomic virtual_metadata.json writes."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self.data: dict[str, Any] = _default_metadata_payload()
        self.cover_url_map: dict[str, str] = {}
        self.dirty = False
        self.recovered_from_backup = False
        self._flush_lock = asyncio.Lock()

    def load(self) -> None:
        """Load virtual_metadata.json, sanitize genres, and build O(1) cover lookup."""
        loaded, recovered = read_json_safe(
            self.file_path,
            _default_metadata_payload,
            fallback_to_backup=True,
        )
        self.recovered_from_backup = recovered

        base = _default_metadata_payload()
        if isinstance(loaded, dict):
            base.update(loaded)
            for required_key in ("tracks", "albums", "artists", "starred", "userStarred", "playlists", "userPlaylistTracks"):
                if not isinstance(base.get(required_key), dict):
                    base[required_key] = {}

        self.data = base
        sanitized = self._sanitize_genres()
        self.rebuild_cover_index()
        self.dirty = sanitized or recovered

    @property
    def tracks(self) -> dict[str, dict[str, Any]]:
        return self.data["tracks"]

    @property
    def albums(self) -> dict[str, dict[str, Any]]:
        return self.data["albums"]

    @property
    def artists(self) -> dict[str, dict[str, Any]]:
        return self.data["artists"]

    @property
    def starred(self) -> dict[str, Any]:
        return self.data["starred"]

    @property
    def user_starred(self) -> dict[str, dict[str, Any]]:
        bucket = self.data.setdefault("userStarred", {})
        if not isinstance(bucket, dict):
            bucket = {}
            self.data["userStarred"] = bucket
        return bucket

    def get_user_starred(self, user_id: str | None = "admin") -> dict[str, Any]:
        """Return the virtual starred dict for `user_id` (`admin` maps to legacy `starred`)."""
        uid = (user_id or "admin").strip().lower() or "admin"
        if uid == "admin":
            return self.starred
        bucket = self.user_starred.get(uid)
        if not isinstance(bucket, dict):
            bucket = {}
            self.user_starred[uid] = bucket
        return bucket

    def all_starred_ids(self) -> set[str]:
        """Return all virtual track IDs starred by any user."""
        ids: set[str] = {str(k) for k in self.starred.keys()}
        for bucket in self.user_starred.values():
            if isinstance(bucket, dict):
                ids.update(str(k) for k in bucket.keys())
        return ids

    def is_starred_by_any(self, track_id: str) -> bool:
        if track_id in self.starred:
            return True
        return any(isinstance(b, dict) and track_id in b for b in self.user_starred.values())

    @property
    def playlists(self) -> dict[str, dict[str, Any]]:
        return self.data["playlists"]

    @property
    def user_playlist_tracks(self) -> dict[str, Any]:
        return self.data["userPlaylistTracks"]

    def _sanitize_genres(self) -> bool:
        changed = False
        for album in self.albums.values():
            if not isinstance(album, dict):
                continue
            normalized = resolve_genre_name(album.get("genre"), "Music")
            if album.get("genre") != normalized:
                album["genre"] = normalized
                changed = True

        for track in self.tracks.values():
            if not isinstance(track, dict):
                continue
            normalized = resolve_genre_name(track.get("genre"), "Pop")
            if track.get("genre") != normalized:
                track["genre"] = normalized
                changed = True

        return changed

    def rebuild_cover_index(self) -> None:
        """Index coverArt IDs and entity IDs to remote artwork URLs."""
        index: dict[str, str] = {}
        for collection, url_field in (
            (self.tracks, "coverUrl"),
            (self.albums, "coverUrl"),
            (self.playlists, "coverUrl"),
            (self.artists, "artistImageUrl"),
        ):
            for item in collection.values():
                if not isinstance(item, dict):
                    continue
                art_url = item.get(url_field)
                if not art_url:
                    continue
                if item.get("coverArt"):
                    index[str(item["coverArt"])] = art_url
                if item.get("id"):
                    index[str(item["id"])] = art_url
        self.cover_url_map = index

    def mark_dirty(self) -> None:
        self.dirty = True

    @staticmethod
    def _now_ms() -> int:
        import time

        return int(time.time() * 1000)

    def touch_track(self, track_id: str, now_ms: int | None = None) -> None:
        """Refresh lastSeenAt on active search/browse/playback so active songs stay cached."""
        track = self.tracks.get(track_id)
        if isinstance(track, dict):
            track["lastSeenAt"] = now_ms if now_ms is not None else self._now_ms()
            self.dirty = True

    def protected_track_ids(
        self,
        audio_cache_dir: Path | None = None,
        head_cache_dir: Path | None = None,
    ) -> set[str]:
        """Collect track IDs exempt from 30-day cleanup (starred, playlists, disk cache)."""
        protected: set[str] = self.all_starred_ids()

        for items in self.user_playlist_tracks.values():
            if isinstance(items, list):
                for entry in items:
                    if isinstance(entry, str):
                        protected.add(entry)
                    elif isinstance(entry, dict) and entry.get("id"):
                        protected.add(str(entry["id"]))

        for playlist in self.playlists.values():
            if isinstance(playlist, dict):
                for tid in playlist.get("tracks") or []:
                    if tid:
                        protected.add(str(tid))

        for cache_dir in (audio_cache_dir, head_cache_dir):
            if cache_dir and cache_dir.is_dir():
                for child in cache_dir.iterdir():
                    if child.is_file() and not child.name.startswith("."):
                        stem = child.name.split(".", 1)[0]
                        if stem:
                            protected.add(stem)

        return protected

    def prune_expired(
        self,
        *,
        ttl_days: int = 30,
        audio_cache_dir: Path | None = None,
        head_cache_dir: Path | None = None,
        now_ms: int | None = None,
    ) -> dict[str, int]:
        """Remove unstarred, uncached search/browse items unseen past ttl_days."""
        if ttl_days <= 0:
            return {"tracks": 0, "albums": 0, "artists": 0}

        now = now_ms if now_ms is not None else self._now_ms()
        cutoff = now - (ttl_days * 86_400_000)
        protected = self.protected_track_ids(audio_cache_dir, head_cache_dir)

        pruned_tracks = 0
        for tid in list(self.tracks.keys()):
            item = self.tracks[tid]
            if not isinstance(item, dict):
                continue
            seen = item.get("lastSeenAt") or item.get("addedAt")
            if seen is None:
                # Grace period: stamp legacy entries on first run instead of wiping immediately.
                item["lastSeenAt"] = now
                self.dirty = True
                continue
            if tid not in protected and int(seen) < cutoff:
                del self.tracks[tid]
                pruned_tracks += 1

        referenced_albums: set[str] = set()
        referenced_artists: set[str] = set()
        for t in self.tracks.values():
            if not isinstance(t, dict):
                continue
            if t.get("albumId"):
                referenced_albums.add(str(t["albumId"]))
            if t.get("parent"):
                referenced_albums.add(str(t["parent"]))
            if t.get("artistId"):
                referenced_artists.add(str(t["artistId"]))

        pruned_albums = 0
        for aid in list(self.albums.keys()):
            alb = self.albums[aid]
            if not isinstance(alb, dict):
                continue
            seen = alb.get("lastSeenAt") or alb.get("addedAt")
            if seen is None:
                alb["lastSeenAt"] = now
                self.dirty = True
                continue
            if aid not in referenced_albums and int(seen) < cutoff:
                del self.albums[aid]
                pruned_albums += 1
            elif alb.get("artistId"):
                referenced_artists.add(str(alb["artistId"]))

        pruned_artists = 0
        for arid in list(self.artists.keys()):
            art = self.artists[arid]
            if not isinstance(art, dict):
                continue
            seen = art.get("lastSeenAt") or art.get("addedAt")
            if seen is None:
                art["lastSeenAt"] = now
                self.dirty = True
                continue
            if arid not in referenced_artists and int(seen) < cutoff:
                del self.artists[arid]
                pruned_artists += 1

        if pruned_tracks or pruned_albums or pruned_artists:
            self.rebuild_cover_index()
            self.dirty = True

        return {"tracks": pruned_tracks, "albums": pruned_albums, "artists": pruned_artists}

    def stats(self) -> dict[str, int]:
        return {
            "tracks": len(self.tracks),
            "albums": len(self.albums),
            "artists": len(self.artists),
            "starred": len(self.starred),
            "playlists": len(self.playlists),
            "userPlaylistTracks": len(self.user_playlist_tracks),
            "coverUrlsIndexed": len(self.cover_url_map),
        }

    def flush_sync(self, *, force: bool = False, create_backup: bool = True) -> bool:
        """Synchronously flush dirty metadata atomically to disk."""
        if not self.dirty and not force and self.file_path.exists():
            return False

        # Compact JSON (~12MB loads/writes faster and avoids wasted whitespace).
        atomic_write_json(
            self.file_path,
            self.data,
            indent=None,
            create_backup=create_backup,
        )
        self.dirty = False
        return True

    async def flush(self, *, force: bool = False, create_backup: bool = True) -> bool:
        """Async-safe flush offloading JSON serialization and fsync to worker thread."""
        async with self._flush_lock:
            if not self.dirty and not force and self.file_path.exists():
                return False
            return await asyncio.to_thread(
                self.flush_sync,
                force=force,
                create_backup=create_backup,
            )


def _default_queue_payload() -> dict[str, Any]:
    return {"queued": [], "completedIds": []}


class AcquisitionQueueStore:
    """Atomic persistence wrapper for acquisition_queue.json."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self.data: dict[str, Any] = _default_queue_payload()
        self._lock = asyncio.Lock()

    def load(self) -> None:
        loaded, _ = read_json_safe(self.file_path, _default_queue_payload, fallback_to_backup=True)
        base = _default_queue_payload()
        if isinstance(loaded, dict):
            base.update(loaded)
            if not isinstance(base.get("queued"), list):
                base["queued"] = []
            if not isinstance(base.get("completedIds"), list):
                base["completedIds"] = []
        self.data = base

    def flush_sync(self) -> None:
        atomic_write_json(self.file_path, self.data, indent=2, create_backup=True)

    async def flush(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self.flush_sync)
