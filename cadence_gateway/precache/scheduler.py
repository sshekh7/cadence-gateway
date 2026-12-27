"""3-tier priority pre-caching scheduler with album-generation preemption and cooldown guards."""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from cadence_gateway.config import GatewayConfig
from cadence_gateway.store.metadata import MetadataStore
from cadence_gateway.streaming.engine import StreamEngine
from cadence_gateway.subsonic.playqueue import PlayQueueStore

logger = logging.getLogger(__name__)

P0_QUEUE = 0
P1_HEAD = 1
VIRTUAL_PREFIXES = ("ext_dz_", "ext_it_", "ext_ytv_")


@dataclass(order=True)
class _PrecacheJob:
    priority: int
    seq: int
    track_id: str = field(compare=False)
    generation: int = field(compare=False)


class PrecacheScheduler:
    """Schedules P0 full-track lookahead (K+1/K+2) ahead of P1 album head warming."""

    def __init__(
        self,
        config: GatewayConfig,
        metadata: MetadataStore,
        play_queue: PlayQueueStore,
        streaming: StreamEngine,
    ) -> None:
        self.config = config
        self.metadata = metadata
        self.play_queue = play_queue
        self.streaming = streaming

        self._heap: list[_PrecacheJob] = []
        self._seq = itertools.count()
        self._cond = asyncio.Condition()
        self._idle_event = asyncio.Event()
        self._idle_event.set()

        self._album_generation = 0
        self._pending_p0: set[str] = set()
        self._pending_p1: dict[str, int] = {}  # track_id -> generation
        self._active_jobs: dict[str, int] = {}  # worker_name -> priority
        self._active_p0_tracks: set[str] = set()
        self._active_tracks: set[str] = set()

        self._workers: list[asyncio.Task[None]] = []
        self._running = False

        self.stats: dict[str, int] = {
            "p0Queued": 0,
            "p1Queued": 0,
            "p0Completed": 0,
            "p1Completed": 0,
            "skippedAlreadyCached": 0,
            "skippedLongMix": 0,
            "skippedCooldown": 0,
            "skippedStaleAlbum": 0,
            "errors": 0,
        }
        self.recent_jobs: deque[dict[str, Any]] = deque(maxlen=30)

    @staticmethod
    def is_virtual_track(track_id: str) -> bool:
        return track_id.startswith(VIRTUAL_PREFIXES)

    def _is_long_mix_metadata(self, track_id: str) -> bool:
        meta = self.metadata.tracks.get(track_id)
        if not isinstance(meta, dict):
            return False
        dur = meta.get("duration")
        if isinstance(dur, (int, float)) and dur > self.config.precache.long_track_max_seconds:
            return True
        return False

    def _record_job(
        self,
        track_id: str,
        tier: str,
        outcome: str,
        *,
        elapsed_ms: float = 0.0,
    ) -> None:
        meta = self.metadata.tracks.get(track_id)
        title = str(meta.get("title")) if isinstance(meta, dict) and meta.get("title") else track_id
        self.recent_jobs.appendleft(
            {
                "timestamp": int(time.time() * 1000),
                "trackId": track_id,
                "title": title,
                "tier": tier,
                "outcome": outcome,
                "elapsedMs": round(elapsed_ms, 1),
            }
        )

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        yt_workers = max(1, int(self.config.precache.yt_workers))
        self._workers = [asyncio.create_task(self._worker_loop("p0-fast", p0_only=True))]
        for idx in range(yt_workers):
            self._workers.append(asyncio.create_task(self._worker_loop(f"worker-{idx}", p0_only=False)))

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        async with self._cond:
            self._heap.clear()
            self._pending_p0.clear()
            self._pending_p1.clear()
            self._cond.notify_all()

        for task in self._workers:
            task.cancel()
        for task in self._workers:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._workers.clear()
        self._update_idle_state()

    def _update_idle_state(self) -> None:
        if not self._heap and not self._active_jobs:
            self._idle_event.set()
        else:
            self._idle_event.clear()

    def _wake_workers(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _notify() -> None:
            async with self._cond:
                self._cond.notify_all()

        loop.create_task(_notify())

    def _skip_guard(self, track_id: str, *, check_head: bool) -> bool:
        """Return True if track should be skipped cleanly before entering the heap."""
        if not self.is_virtual_track(track_id):
            return True
        if self.streaming.cache.find_full_track(track_id) is not None:
            self.stats["skippedAlreadyCached"] += 1
            return True
        if check_head and self.streaming.cache.get_valid_head(track_id) is not None:
            self.stats["skippedAlreadyCached"] += 1
            return True
        if self._is_long_mix_metadata(track_id):
            self.stats["skippedLongMix"] += 1
            return True
        if self.streaming.ytdlp.in_cooldown and track_id.startswith("ext_ytv_"):
            self.stats["skippedCooldown"] += 1
            return True
        return False

    def schedule_queue_lookahead(self, track_ids: list[str]) -> list[str]:
        """Enqueue K+1..K+N full tracks at P0 priority (preempts all P1 album heads)."""
        limit = max(0, int(self.config.precache.queue_lookahead))
        if not track_ids or limit == 0 or not self._running:
            return []

        scheduled: list[str] = []
        for tid in track_ids[:limit]:
            if tid in self._pending_p0 or tid in self._active_p0_tracks:
                continue
            if self._skip_guard(tid, check_head=False):
                continue

            # P0 supersedes any pending P1 head job for the same track.
            self._pending_p1.pop(tid, None)
            self._pending_p0.add(tid)
            heapq.heappush(
                self._heap,
                _PrecacheJob(
                    priority=P0_QUEUE,
                    seq=next(self._seq),
                    track_id=tid,
                    generation=self._album_generation,
                ),
            )
            self.stats["p0Queued"] += 1
            scheduled.append(tid)

        if scheduled:
            self._update_idle_state()
            self._wake_workers()
        return scheduled

    def schedule_album_heads(self, track_ids: list[str]) -> list[str]:
        """Bump album generation and queue up to maxAlbumTracks prefixes at P1."""
        self._album_generation += 1
        gen = self._album_generation

        # Drop stale P1 pending keys so newly visible tracks can enqueue cleanly.
        stale_count = len(self._pending_p1)
        if stale_count:
            self._pending_p1.clear()
            self.stats["skippedStaleAlbum"] += stale_count

        cap = max(0, int(self.config.precache.max_album_tracks))
        if not track_ids or cap == 0 or not self._running:
            self._update_idle_state()
            return []

        scheduled: list[str] = []
        for tid in track_ids[:cap]:
            if tid in self._pending_p0 or tid in self._pending_p1 or tid in self._active_tracks:
                continue
            if self._skip_guard(tid, check_head=True):
                continue

            self._pending_p1[tid] = gen
            heapq.heappush(
                self._heap,
                _PrecacheJob(
                    priority=P1_HEAD,
                    seq=next(self._seq),
                    track_id=tid,
                    generation=gen,
                ),
            )
            self.stats["p1Queued"] += 1
            scheduled.append(tid)

        if scheduled:
            self._update_idle_state()
            self._wake_workers()
        return scheduled

    def on_track_play(
        self,
        track_id: str,
        *,
        username: str = "admin",
        client_key: str | None = None,
    ) -> list[str]:
        """Infer K+1..K+N tracks from playQueue or browse context and schedule P0 lookahead."""
        upcoming = self.play_queue.infer_next_tracks(
            current_track_id=track_id,
            username=username,
            client_key=client_key,
            count=self.config.precache.queue_lookahead,
        )
        return self.schedule_queue_lookahead(upcoming)

    def on_browse_container(self, context_key: str, track_ids: list[str]) -> list[str]:
        """Record browse order for lookahead and schedule P1 head pre-warming."""
        self.play_queue.record_browse_context(context_key, track_ids)
        return self.schedule_album_heads(track_ids)

    def schedule_autoplay_heads(self, track_ids: list[str], *, max_tracks: int = 2) -> list[str]:
        """Pre-warm 512KB head cache for top predicted autoplay tracks without preempting current album."""
        if not track_ids or not self._running:
            return []
        gen = self._album_generation
        scheduled: list[str] = []
        for tid in track_ids:
            if len(scheduled) >= max_tracks:
                break
            if tid in self._pending_p0 or tid in self._pending_p1 or tid in self._active_tracks:
                continue
            if self._skip_guard(tid, check_head=True):
                continue
            self._pending_p1[tid] = gen
            heapq.heappush(
                self._heap,
                _PrecacheJob(
                    priority=P1_HEAD,
                    seq=next(self._seq),
                    track_id=tid,
                    generation=gen,
                ),
            )
            self.stats["p1Queued"] += 1
            scheduled.append(tid)
        if scheduled:
            self._update_idle_state()
            self._wake_workers()
        return scheduled

    async def _pop_next_job(self, worker_name: str, *, p0_only: bool) -> _PrecacheJob | None:
        async with self._cond:
            while self._running:
                if self._heap:
                    top = self._heap[0]
                    if p0_only and top.priority != P0_QUEUE:
                        await self._cond.wait()
                        continue

                    job = heapq.heappop(self._heap)
                    if job.priority == P0_QUEUE:
                        self._pending_p0.discard(job.track_id)
                        self._active_jobs[worker_name] = job.priority
                        self._active_tracks.add(job.track_id)
                        self._active_p0_tracks.add(job.track_id)
                        self._update_idle_state()
                        return job

                    # P1 validation against latest-screen-wins generation
                    current_gen = self._pending_p1.get(job.track_id)
                    if current_gen is None or job.generation < self._album_generation:
                        self._update_idle_state()
                        continue
                    self._pending_p1.pop(job.track_id, None)
                    self._active_jobs[worker_name] = job.priority
                    self._active_tracks.add(job.track_id)
                    self._update_idle_state()
                    return job

                self._update_idle_state()
                await self._cond.wait()
            return None

    async def _worker_loop(self, worker_name: str, *, p0_only: bool) -> None:
        while self._running:
            job = await self._pop_next_job(worker_name, p0_only=p0_only)
            if job is None:
                return

            t0 = time.perf_counter()

            try:
                if self._is_long_mix_metadata(job.track_id):
                    self.stats["skippedLongMix"] += 1
                    self._record_job(job.track_id, "P0" if job.priority == P0_QUEUE else "P1", "skip-long-mix")
                    continue

                if job.priority == P0_QUEUE:
                    path = await self.streaming.cache_full_track(job.track_id)
                    elapsed = (time.perf_counter() - t0) * 1000.0
                    if path is not None:
                        self.stats["p0Completed"] += 1
                        self._record_job(job.track_id, "P0", "cached-full", elapsed_ms=elapsed)
                    else:
                        self._record_job(job.track_id, "P0", "skipped", elapsed_ms=elapsed)
                else:
                    if job.generation < self._album_generation:
                        self.stats["skippedStaleAlbum"] += 1
                        self._record_job(job.track_id, "P1", "stale-cancelled")
                        continue
                    ok = await self.streaming.warm_track_head(
                        job.track_id,
                        head_bytes=self.config.precache.head_bytes,
                    )
                    elapsed = (time.perf_counter() - t0) * 1000.0
                    if ok:
                        self.stats["p1Completed"] += 1
                        self._record_job(job.track_id, "P1", "warmed-head", elapsed_ms=elapsed)
                    else:
                        self._record_job(job.track_id, "P1", "skipped", elapsed_ms=elapsed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.stats["errors"] += 1
                self._record_job(
                    job.track_id,
                    "P0" if job.priority == P0_QUEUE else "P1",
                    f"error: {exc}",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )
                logger.debug("Precache job error for %s: %s", job.track_id, exc)
            finally:
                async with self._cond:
                    self._active_jobs.pop(worker_name, None)
                    self._active_tracks.discard(job.track_id)
                    if job.priority == P0_QUEUE:
                        self._active_p0_tracks.discard(job.track_id)
                    self._update_idle_state()

    async def drain(self, timeout: float = 5.0) -> bool:
        """Wait until queued and in-flight pre-cache jobs finish (up to timeout)."""
        # Yield briefly so already-queued call_soon / create_task notifications flush.
        await asyncio.sleep(0)
        try:
            await asyncio.wait_for(self._idle_event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def clear(self) -> dict[str, int]:
        """Clear pending queue and delete head_cache entries while keeping full audio_cache."""
        async with self._cond:
            dropped = len(self._heap)
            self._album_generation += 1
            self._heap.clear()
            self._pending_p0.clear()
            self._pending_p1.clear()
            self._update_idle_state()
            self._cond.notify_all()

        removed_files = 0
        head_dir = self.streaming.cache.head_cache_dir
        if head_dir.is_dir():
            for child in list(head_dir.iterdir()):
                if child.is_file():
                    try:
                        child.unlink()
                        removed_files += 1
                    except OSError:
                        pass

        return {"droppedJobs": dropped, "removedHeadFiles": removed_files}

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "albumGeneration": self._album_generation,
            "p0Queued": len(self._pending_p0),
            "p1Queued": len(self._pending_p1),
            "activeWorkers": len(self._active_jobs),
            "ytWorkersConfigured": self.config.precache.yt_workers,
            "headBytes": self.config.precache.head_bytes,
            "maxAlbumTracks": self.config.precache.max_album_tracks,
            "queueLookahead": self.config.precache.queue_lookahead,
            "stats": dict(self.stats),
            "recentJobs": list(self.recent_jobs),
        }
