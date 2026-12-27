"""Strict-scoped acquisition watchdog managing P2P peer failover, partials, and cache fallback."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cadence_gateway.config import GatewayConfig
from cadence_gateway.soulseek.client import SlskdClient, TransferEntry, cleanup_partial_downloads
from cadence_gateway.soulseek.ingestor import LibraryIngestor
from cadence_gateway.soulseek.resolver import SoulseekResolver
from cadence_gateway.store.metadata import AcquisitionQueueStore, MetadataStore

if TYPE_CHECKING:
    from cadence_gateway.streaming.engine import StreamEngine

logger = logging.getLogger(__name__)

DEFAULT_QUEUE_TIMEOUT_SEC = 60.0
DEFAULT_STALL_TIMEOUT_SEC = 35.0
DEFAULT_POLL_INTERVAL_SEC = 2.0
DEFAULT_MAX_ATTEMPTS = 3


def _remote_basename(remote_filename: str) -> str:
    parts = [p for p in re.split(r"[\\/]", remote_filename or "") if p]
    return parts[-1] if parts else ""


def _find_downloaded_file(downloads_dir: Path, remote_filename: str, expected_size: int = 0) -> Path | None:
    """Locate a completed download under downloads_dir matching remote_filename."""
    base = _remote_basename(remote_filename).lower()
    if not base or not downloads_dir.is_dir():
        return None

    candidates: list[Path] = []
    for path in downloads_dir.rglob("*"):
        if not path.is_file():
            continue
        parts_lower = {p.lower() for p in path.parts}
        if "incomplete" in parts_lower or "library" in parts_lower:
            continue
        if path.name.lower() == base:
            candidates.append(path)

    if not candidates:
        return None
    if expected_size > 0:
        for path in candidates:
            try:
                if path.stat().st_size == expected_size:
                    return path
            except OSError:
                continue
    return candidates[0]


def _match_transfer(entries: list[TransferEntry], username: str, remote_filename: str) -> TransferEntry | None:
    base = _remote_basename(remote_filename).lower()
    for entry in entries:
        if entry.username == username and entry.filename == remote_filename:
            return entry
    for entry in entries:
        if entry.username == username and _remote_basename(entry.filename).lower() == base:
            return entry
    return None


class AcquisitionWatchdog:
    """Strictly scoped background acquisition queue for starred tracks and user playlists."""

    def __init__(
        self,
        config: GatewayConfig,
        metadata: MetadataStore,
        queue_store: AcquisitionQueueStore,
        client: SlskdClient,
        ingestor: LibraryIngestor,
        *,
        resolver: SoulseekResolver | None = None,
        streaming: StreamEngine | None = None,
        queue_timeout_sec: float = DEFAULT_QUEUE_TIMEOUT_SEC,
        stall_timeout_sec: float = DEFAULT_STALL_TIMEOUT_SEC,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        self.config = config
        self.metadata = metadata
        self.queue_store = queue_store
        self.client = client
        self.ingestor = ingestor
        self.resolver = resolver or SoulseekResolver(client)
        self.streaming = streaming
        self.queue_timeout_sec = queue_timeout_sec
        self.stall_timeout_sec = stall_timeout_sec
        self.poll_interval_sec = poll_interval_sec
        self.max_attempts = max(1, max_attempts)

        self._worker_task: asyncio.Task[None] | None = None
        self._wake_event = asyncio.Event()
        self._stop_requested = False
        self._active_track_id: str | None = None
        self._cancel_active_requested = False
        self._promote_tasks: set[asyncio.Task[Any]] = set()
        self._last_error: str | None = None
        self._stats: dict[str, int] = {
            "completedSoulseek": 0,
            "completedCacheFallback": 0,
            "failed": 0,
            "cancelled": 0,
        }

    def start(self) -> None:
        if self._worker_task and not self._worker_task.done():
            return
        self._stop_requested = False
        self._worker_task = asyncio.create_task(self._worker_loop(), name="acquisition-watchdog")
        if self._pending_jobs():
            self._wake_event.set()

    async def stop(self) -> None:
        self._stop_requested = True
        self._wake_event.set()
        if self._worker_task:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None
        for task in list(self._promote_tasks):
            task.cancel()
        if self._promote_tasks:
            await asyncio.gather(*self._promote_tasks, return_exceptions=True)
        await self.queue_store.flush()

    def _in_any_playlist(self, track_id: str) -> bool:
        for items in self.metadata.user_playlist_tracks.values():
            if not isinstance(items, list):
                continue
            for entry in items:
                if entry == track_id:
                    return True
                if isinstance(entry, dict) and str(entry.get("id") or "") == track_id:
                    return True
        return False

    def _is_track_wanted(self, track_id: str) -> bool:
        return self.metadata.is_starred_by_any(track_id) or self._in_any_playlist(track_id)

    def _queued_list(self) -> list[dict[str, Any]]:
        return self.queue_store.data.setdefault("queued", [])

    def _completed_set(self) -> set[str]:
        return {str(x) for x in self.queue_store.data.get("completedIds") or []}

    def _mark_completed(self, track_id: str, *, method: str) -> None:
        completed = self.queue_store.data.setdefault("completedIds", [])
        if track_id not in completed:
            completed.append(track_id)
        self.queue_store.data["queued"] = [
            item for item in self._queued_list() if item.get("trackId") != track_id
        ]
        if method == "soulseek":
            self._stats["completedSoulseek"] += 1
        elif method == "cache":
            self._stats["completedCacheFallback"] += 1

    def _pending_jobs(self) -> list[dict[str, Any]]:
        now_ms = int(time.time() * 1000)
        min_age_ms = max(0, int(getattr(self.config, "soulseek_delay_seconds", 300))) * 1000
        return [
            item
            for item in self._queued_list()
            if item.get("status", "pending") == "pending"
            and self._is_track_wanted(str(item.get("trackId") or ""))
            and (now_ms - int(item.get("addedAt") or 0)) >= min_age_ms
        ]

    def _time_until_next_eligible_job(self) -> float | None:
        now_ms = int(time.time() * 1000)
        delay_sec = max(0, int(getattr(self.config, "soulseek_delay_seconds", 300)))
        min_age_ms = delay_sec * 1000
        earliest_wait_ms: int | None = None

        for item in self._queued_list():
            if item.get("status", "pending") != "pending":
                continue
            tid = str(item.get("trackId") or "")
            if not self._is_track_wanted(tid):
                continue
            added_at = int(item.get("addedAt") or 0)
            remaining_ms = (added_at + min_age_ms) - now_ms
            if remaining_ms <= 0:
                return 0.0
            if earliest_wait_ms is None or remaining_ms < earliest_wait_ms:
                earliest_wait_ms = remaining_ms

        if earliest_wait_ms is None:
            return None
        return max(0.5, earliest_wait_ms / 1000.0)


    def _schedule_promote_only(self, track_id: str) -> None:
        async def _run() -> None:
            with contextlib.suppress(Exception):
                promoted = await self.ingestor.promote_from_cache(track_id, fetch_if_missing=False)
                if promoted is not None:
                    self._mark_completed(track_id, method="cache")
                    await self.queue_store.flush()

        task = asyncio.create_task(_run(), name=f"promote-cache:{track_id}")
        self._promote_tasks.add(task)
        task.add_done_callback(self._promote_tasks.discard)

    async def enqueue_track(self, track_id: str, *, source: str = "star") -> bool:
        """Schedule acquisition for a virtual starred/playlist track according to strict scoping."""
        if not track_id.startswith("ext_"):
            return False

        if not self.config.slskd.enabled:
            if self.config.star_when_slskd_disabled == "promote_cached":
                self._schedule_promote_only(track_id)
                return True
            return False

        track = self.metadata.tracks.get(track_id)
        if isinstance(track, dict) and self.ingestor.find_existing_library_track(track) is not None:
            self._mark_completed(track_id, method="existing")
            await self.queue_store.flush()
            return False

        if track_id in self._completed_set():
            return False

        for job in self._queued_list():
            if job.get("trackId") == track_id:
                if job.get("status") == "failed":
                    job["status"] = "pending"
                    job["lastError"] = None
                    await self.queue_store.flush()
                    self._wake_event.set()
                    return True
                return False

        self._queued_list().append(
            {
                "trackId": track_id,
                "source": source,
                "addedAt": int(time.time() * 1000),
                "status": "pending",
                "attempts": 0,
                "lastError": None,
            }
        )
        await self.queue_store.flush()
        self._wake_event.set()
        return True

    async def enqueue_star(self, track_id: str) -> bool:
        return await self.enqueue_track(track_id, source="star")

    async def cancel_unstar(self, track_id: str) -> bool:
        """Cancel queued/active download on unstar ONLY if not present in any user playlist."""
        if not track_id.startswith("ext_"):
            return False
        if self._in_any_playlist(track_id):
            return False

        removed = False
        before = len(self._queued_list())
        self.queue_store.data["queued"] = [
            item for item in self._queued_list() if item.get("trackId") != track_id
        ]
        if len(self._queued_list()) != before:
            removed = True

        if self._active_track_id == track_id:
            self._cancel_active_requested = True
            removed = True

        if removed:
            self._stats["cancelled"] += 1
            await self.queue_store.flush()
        return removed

    async def sync_playlist(self, playlist_id: str, track_ids: list[str]) -> int:
        """Enqueue tracks in a user playlist and prune stale unstarred jobs removed from playlists."""
        added = 0
        for tid in track_ids:
            if await self.enqueue_track(tid, source=f"playlist:{playlist_id}"):
                added += 1

        # Cancel pending jobs that were removed from all playlists and are not starred.
        kept: list[dict[str, Any]] = []
        pruned = False
        for item in self._queued_list():
            tid = str(item.get("trackId") or "")
            if tid and not self._is_track_wanted(tid):
                pruned = True
                if self._active_track_id == tid:
                    self._cancel_active_requested = True
                continue
            kept.append(item)
        if pruned:
            self.queue_store.data["queued"] = kept
            await self.queue_store.flush()

        return added

    async def delete_playlist(self, playlist_id: str) -> int:
        removed = 0
        kept: list[dict[str, Any]] = []
        for item in self._queued_list():
            tid = str(item.get("trackId") or "")
            if tid and not self._is_track_wanted(tid):
                removed += 1
                if self._active_track_id == tid:
                    self._cancel_active_requested = True
                continue
            kept.append(item)
        if removed:
            self.queue_store.data["queued"] = kept
            await self.queue_store.flush()
        return removed

    async def backfill_all(self, *, retry_failed: bool = True) -> dict[str, int]:
        """Sweep all starred songs and user playlists and enqueue missing acquisitions."""
        if not self.config.slskd.enabled and self.config.star_when_slskd_disabled != "promote_cached":
            return {"enqueued": 0, "alreadyPresent": 0}

        if retry_failed:
            for item in self._queued_list():
                if item.get("status") == "failed":
                    item["status"] = "pending"
                    item["lastError"] = None

        wanted: list[tuple[str, str]] = []
        seen: set[str] = set()
        for tid in self.metadata.all_starred_ids():
            if tid.startswith("ext_") and tid not in seen:
                seen.add(tid)
                wanted.append((tid, "star"))

        for pl_id, entries in self.metadata.user_playlist_tracks.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                tid = entry if isinstance(entry, str) else str((entry or {}).get("id") or "")
                if tid.startswith("ext_") and tid not in seen:
                    seen.add(tid)
                    wanted.append((tid, f"playlist:{pl_id}"))

        enqueued = 0
        already_present = 0
        for tid, src in wanted:
            track = self.metadata.tracks.get(tid)
            if isinstance(track, dict) and self.ingestor.find_existing_library_track(track) is not None:
                self._mark_completed(tid, method="existing")
                already_present += 1
                continue
            if await self.enqueue_track(tid, source=src):
                enqueued += 1

        await self.queue_store.flush()
        return {"enqueued": enqueued, "alreadyPresent": already_present}

    async def _worker_loop(self) -> None:
        while not self._stop_requested:
            try:
                pending = self._pending_jobs()
                if not pending or not self.config.slskd.enabled:
                    self._wake_event.clear()
                    wait_timeout = self._time_until_next_eligible_job() if self.config.slskd.enabled else None
                    if wait_timeout is not None:
                        try:
                            await asyncio.wait_for(self._wake_event.wait(), timeout=wait_timeout)
                        except asyncio.TimeoutError:
                            pass
                    else:
                        await self._wake_event.wait()
                    continue

                job = pending[0]
                await self._process_job(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("AcquisitionWatchdog iteration error: %s", exc)
                await asyncio.sleep(2.0)

    async def _try_cache_fallback(self, track_id: str, *, fetch_if_missing: bool) -> bool:
        try:
            promoted = await self.ingestor.promote_from_cache(
                track_id, fetch_if_missing=fetch_if_missing
            )
            if promoted is not None:
                self._mark_completed(track_id, method="cache")
                await self.queue_store.flush()
                return True
        except Exception as exc:
            logger.debug("Cache promotion fallback failed for %s: %s", track_id, exc)
        return False

    async def _process_job(self, job: dict[str, Any]) -> None:
        track_id = str(job.get("trackId") or "")
        if not track_id:
            return

        if not self._is_track_wanted(track_id):
            self.queue_store.data["queued"] = [
                item for item in self._queued_list() if item.get("trackId") != track_id
            ]
            await self.queue_store.flush()
            return

        self._active_track_id = track_id
        self._cancel_active_requested = False
        job["status"] = "active"

        try:
            track = self.metadata.tracks.get(track_id)
            if not track and self.streaming is not None:
                track = await self.streaming.get_or_fetch_virtual_track(track_id)

            if not isinstance(track, dict):
                job["status"] = "failed"
                job["lastError"] = "Track metadata unavailable"
                self._stats["failed"] += 1
                await self.queue_store.flush()
                return

            if self.ingestor.find_existing_library_track(track) is not None:
                self._mark_completed(track_id, method="existing")
                await self.queue_store.flush()
                return

            # If slskd daemon is unreachable, allow immediate cached promotion if already in audio_cache.
            if not await self.client.is_reachable():
                if await self._try_cache_fallback(track_id, fetch_if_missing=False):
                    return
                job["status"] = "pending"
                job["lastError"] = "slskd unreachable"
                await self.queue_store.flush()
                await asyncio.sleep(min(5.0, max(0.5, self.poll_interval_sec)))
                return

            raw_dur = track.get("duration")
            dur_sec = int(raw_dur) if isinstance(raw_dur, (int, float)) and int(raw_dur) > 0 else None
            resolved = await self.resolver.resolve_track(
                artist=str(track.get("artist") or ""),
                title=str(track.get("title") or ""),
                album=str(track.get("album") or "") or None,
                duration_seconds=dur_sec,
            )

            downloads_dir = Path(self.config.slskd.downloads_dir) if self.config.slskd.downloads_dir else None
            last_fail_reason = "No matching Soulseek peers found"

            for candidate in resolved.files[: self.max_attempts]:
                if self._stop_requested or self._cancel_active_requested or not self._is_track_wanted(track_id):
                    job["lastError"] = "Cancelled"
                    self.queue_store.data["queued"] = [
                        item for item in self._queued_list() if item.get("trackId") != track_id
                    ]
                    await self.queue_store.flush()
                    return

                job["attempts"] = int(job.get("attempts") or 0) + 1
                try:
                    await self.client.queue_download(
                        candidate.username, candidate.filename, candidate.size_bytes
                    )
                except Exception as exc:
                    last_fail_reason = f"queue_download error: {exc}"
                    continue

                outcome, detail = await self._await_transfer(
                    track_id=track_id,
                    username=candidate.username,
                    remote_filename=candidate.filename,
                    downloads_dir=downloads_dir,
                )
                if outcome == "cancelled":
                    self.queue_store.data["queued"] = [
                        item for item in self._queued_list() if item.get("trackId") != track_id
                    ]
                    await self.queue_store.flush()
                    return
                if outcome == "completed":
                    if downloads_dir is None:
                        last_fail_reason = "slskd.downloads_dir not configured"
                        continue
                    local_file = _find_downloaded_file(
                        downloads_dir, candidate.filename, expected_size=candidate.size_bytes
                    )
                    if local_file is None:
                        last_fail_reason = f"Downloaded file missing in {downloads_dir}"
                        continue
                    await self.ingestor.ingest_file(
                        track,
                        local_file,
                        remove_source=True,
                        downloads_root=downloads_dir,
                    )
                    self._mark_completed(track_id, method="soulseek")
                    await self.queue_store.flush()
                    return

                last_fail_reason = detail

            # P2P exhausted — fall back cleanly to cached/hybrid stream promotion.
            if await self._try_cache_fallback(track_id, fetch_if_missing=True):
                return

            job["status"] = "failed"
            job["lastError"] = last_fail_reason
            self._last_error = last_fail_reason
            self._stats["failed"] += 1
            await self.queue_store.flush()
        finally:
            self._active_track_id = None
            self._cancel_active_requested = False

    async def _await_transfer(
        self,
        *,
        track_id: str,
        username: str,
        remote_filename: str,
        downloads_dir: Path | None,
    ) -> tuple[str, str]:
        """Monitor a single slskd peer transfer until completion, error, stall, or cancellation."""
        started_at = time.monotonic()
        last_progress_at = started_at
        last_bytes = -1
        saw_entry = False

        while not self._stop_requested:
            if self._cancel_active_requested or not self._is_track_wanted(track_id):
                entries = await self.client.get_downloads()
                match = _match_transfer(entries, username, remote_filename)
                if match and match.id:
                    await self.client.cancel_download(username, match.id, remove=True)
                if downloads_dir:
                    cleanup_partial_downloads(downloads_dir, remote_filename)
                return "cancelled", "Cancelled by user unstar/playlist removal"

            entries = await self.client.get_downloads()
            match = _match_transfer(entries, username, remote_filename)
            now = time.monotonic()

            if match is not None:
                saw_entry = True
                state_l = match.state.lower()

                if "succeeded" in state_l or (
                    "completed" in state_l and match.percent_complete >= 99.9
                    and "error" not in state_l
                    and "reject" not in state_l
                    and "cancel" not in state_l
                ):
                    return "completed", match.state

                if any(tok in state_l for tok in ("error", "reject", "cancel", "timedout", "abort")):
                    if match.id:
                        await self.client.cancel_download(username, match.id, remove=True)
                    if downloads_dir:
                        cleanup_partial_downloads(downloads_dir, remote_filename)
                    return "failed", f"Peer transfer failed: {match.state}"

                if match.bytes_transferred > last_bytes:
                    last_bytes = match.bytes_transferred
                    last_progress_at = now
                elif (match.bytes_transferred > 0 or "inprogress" in state_l or "initializing" in state_l):
                    if now - last_progress_at >= self.stall_timeout_sec:
                        if match.id:
                            await self.client.cancel_download(username, match.id, remove=True)
                        if downloads_dir:
                            cleanup_partial_downloads(downloads_dir, remote_filename)
                        return "failed", f"Transfer stalled for {int(now - last_progress_at)}s"
                else:
                    if now - started_at >= self.queue_timeout_sec:
                        if match.id:
                            await self.client.cancel_download(username, match.id, remove=True)
                        if downloads_dir:
                            cleanup_partial_downloads(downloads_dir, remote_filename)
                        return "failed", f"Peer queue timed out after {int(now - started_at)}s"
            else:
                if saw_entry:
                    if downloads_dir and _find_downloaded_file(downloads_dir, remote_filename) is not None:
                        return "completed", "Completed on disk"
                    if now - last_progress_at >= self.stall_timeout_sec:
                        return "failed", "Transfer disappeared from slskd"
                elif now - started_at >= self.queue_timeout_sec:
                    return "failed", "Transfer never appeared in slskd"

            await asyncio.sleep(self.poll_interval_sec)

        return "cancelled", "Watchdog stopped"

    def status_snapshot(self) -> dict[str, Any]:
        queued = self._queued_list()
        pending = sum(1 for x in queued if x.get("status", "pending") == "pending")
        active = sum(1 for x in queued if x.get("status") == "active")
        failed = sum(1 for x in queued if x.get("status") == "failed")
        return {
            "enabled": self.config.slskd.enabled,
            "starWhenSlskdDisabled": self.config.star_when_slskd_disabled,
            "activeTrackId": self._active_track_id,
            "queuedCount": len(queued),
            "pendingCount": pending,
            "activeCount": active,
            "failedCount": failed,
            "completedCount": len(self._completed_set()),
            "stats": dict(self._stats),
            "lastError": self._last_error,
            "queued": queued[:25],
        }
