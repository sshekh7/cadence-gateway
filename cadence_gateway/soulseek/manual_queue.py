"""Manual Soulseek download queue: user-queued search -> download -> ingest pipeline.

Mirrors the AcquisitionWatchdog pipeline (multi-tier resolver, candidate ladder,
transfer monitoring, mutagen ingest) but driven by explicit user queueing from
the console instead of star/playlist scoping. State persists across restarts.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from cadence_gateway.config import GatewayConfig, RuntimePaths
from cadence_gateway.soulseek.client import SlskdClient, cleanup_partial_downloads
from cadence_gateway.soulseek.ingestor import LibraryIngestor
from cadence_gateway.soulseek.resolver import SoulseekResolver
from cadence_gateway.soulseek.watchdog import _find_downloaded_file, _match_transfer

logger = logging.getLogger(__name__)

POLL_INTERVAL_SEC = 1.0
QUEUE_TIMEOUT_SEC = 45.0
STALL_TIMEOUT_SEC = 45.0
MAX_CANDIDATES = 5
MAX_STORED_PEERS = 10
MAX_LOG_LINES = 60

_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")


def _norm_key(artist: str, title: str) -> str:
    return _NORMALIZE_RE.sub("", f"{artist} {title}".lower())


def _now_stamp() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


class ManualDownloadQueue:
    """User-driven Soulseek download queue with per-item logs and persistence."""

    def __init__(
        self,
        paths: RuntimePaths,
        config: GatewayConfig,
        client: SlskdClient,
        ingestor: LibraryIngestor,
    ) -> None:
        self.config = config
        self.client = client
        self.ingestor = ingestor
        self.resolver = SoulseekResolver(client)
        self.state_file = paths.data_dir / "manual_downloads.json"
        self.items: list[dict[str, Any]] = []
        self.running = True
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._active_process_task: asyncio.Task[None] | None = None
        self._active_item_id: str | None = None
        self._active_transfer: tuple[str, str] | None = None
        self._cancelled_ids: set[str] = set()
        self._paused_ids: set[str] = set()
        self._switch_target: dict[str, int] = {}
        self._await_task: asyncio.Task[tuple[str, str]] | None = None
        self._stop = False
        self._load()

    # ---------------------------------------------------------------- persist

    def _load(self) -> None:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return
        items = raw.get("items") if isinstance(raw, dict) else raw
        if isinstance(items, list):
            self.items = [x for x in items if isinstance(x, dict)]
            # Anything mid-flight when the process died goes back to the pool.
            for item in self.items:
                if item.get("status") in ("searching", "downloading"):
                    item["status"] = "pending"
                raw_logs = item.get("logs")
                if isinstance(raw_logs, list) and len(raw_logs) > 1:
                    deduped: list[dict[str, Any]] = []
                    for entry in raw_logs:
                        if not isinstance(entry, dict):
                            continue
                        if deduped and deduped[-1].get("msg") == entry.get("msg"):
                            continue
                        deduped.append(entry)
                    item["logs"] = deduped[-MAX_LOG_LINES:]

    def _save(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(
                json.dumps({"items": self.items}, indent=1), encoding="utf-8"
            )
        except Exception as exc:
            logger.debug("manual queue save failed: %s", exc)

    def _log(self, item: dict[str, Any], message: str) -> None:
        logs = item.setdefault("logs", [])
        if logs and logs[-1].get("msg") == message:
            return
        logs.append({"ts": _now_stamp(), "msg": message})
        if len(logs) > MAX_LOG_LINES:
            del logs[: len(logs) - MAX_LOG_LINES]

    # ---------------------------------------------------------------- mutators

    def add(
        self,
        *,
        artist: str,
        title: str,
        album: str | None = None,
        duration_seconds: int | None = None,
        track_id: str | None = None,
    ) -> dict[str, Any]:
        artist = (artist or "").strip()
        title = (title or "").strip()
        if not title:
            raise ValueError("title is required")
        key = _norm_key(artist, title)
        for existing in self.items:
            if existing.get("key") == key:
                status = existing.get("status")
                if status in ("failed", "succeeded"):
                    existing["status"] = "pending"
                    existing["attempts"] = 0
                    existing["progress"] = 0.0
                    existing["logs"] = []
                    existing.pop("candidates", None)
                    self._log(existing, f'Re-queued "{artist} - {title}" by user.')
                    self._save()
                    self._wake.set()
                return existing
        item: dict[str, Any] = {
            "id": f"mq-{int(time.time() * 1000)}",
            "key": key,
            "artist": artist,
            "title": title,
            "album": album or None,
            "durationSeconds": duration_seconds,
            "trackId": track_id,
            "status": "pending",
            "attempts": 0,
            "logs": [],
            "createdAt": int(time.time() * 1000),
        }
        self.items.append(item)
        self._log(item, f'Queued "{artist} - {title}" for Soulseek download.')
        self._save()
        self._wake.set()
        return item

    def remove(self, item_id: str) -> bool:
        before = len(self.items)
        self.items = [x for x in self.items if x.get("id") != item_id]
        self._cancelled_ids.add(item_id)
        if self._active_item_id == item_id and self._active_process_task is not None:
            self._active_process_task.cancel()
        if len(self.items) != before:
            self._save()
            return True
        return False

    async def cancel_and_remove(self, item_id: str) -> bool:
        """Remove an item from the queue and abort any active slskd search/transfer."""
        active_transfer = self._active_transfer if self._active_item_id == item_id else None
        removed = self.remove(item_id)
        if active_transfer is not None:
            username, remote_filename = active_transfer
            await self._abort_slskd_transfer(username, remote_filename)
        return removed

    async def _abort_slskd_transfer(self, username: str, remote_filename: str) -> None:
        downloads_dir = Path(self.config.slskd.downloads_dir) if self.config.slskd.downloads_dir else None
        try:
            entries = await self.client.get_downloads()
            match = _match_transfer(entries, username, remote_filename)
            if match is not None and match.id:
                await self.client.cancel_download(username, match.id, remove=True)
        except Exception as exc:
            logger.debug("cancel_download failed for %s/%s: %s", username, remote_filename, exc)
        if downloads_dir is not None:
            cleanup_partial_downloads(downloads_dir, remote_filename)

    def retry(self, item_id: str) -> dict[str, Any] | None:
        for item in self.items:
            if item.get("id") == item_id:
                item["status"] = "pending"
                item["attempts"] = 0
                item["logs"] = []
                self._log(item, "Retried by user.")
                self._save()
                self._wake.set()
                return item
        return None

    def clear_logs(self, item_id: str | None = None) -> int:
        """Clear persisted log lines for one item or all items."""
        cleared = 0
        for item in self.items:
            if item_id is not None and item.get("id") != item_id:
                continue
            if item.get("logs"):
                item["logs"] = []
                cleared += 1
        if cleared:
            self._save()
        return cleared

    def clear_finished(self) -> int:
        before = len(self.items)
        self.items = [
            x
            for x in self.items
            if x.get("status") in ("pending", "searching", "downloading", "paused")
        ]
        removed = before - len(self.items)
        if removed:
            self._save()
        return removed

    def set_replace(self, item_id: str, path: str) -> dict[str, Any] | None:
        """Mark an item so the pre-existing file at `path` is deleted on success."""
        for item in self.items:
            if item.get("id") == item_id:
                item["replacePath"] = path
                self._log(item, f"Will replace {Path(path).name} on success.")
                self._save()
                self._wake.set()
                return item
        return None

    async def pause_item(self, item_id: str) -> dict[str, Any] | None:
        """Pause a pending or active item, aborting any in-flight slskd transfer."""
        target = next((x for x in self.items if x.get("id") == item_id), None)
        if target is None:
            return None
        if target.get("status") in ("succeeded", "failed", "paused"):
            return target
        active_transfer = self._active_transfer if self._active_item_id == item_id else None
        self._paused_ids.add(item_id)
        target["status"] = "paused"
        self._log(target, "Paused by user.")
        self._save()
        if self._active_item_id == item_id and self._active_process_task is not None:
            self._active_process_task.cancel()
        if active_transfer is not None:
            await self._abort_slskd_transfer(*active_transfer)
        return target

    def resume_item(self, item_id: str) -> dict[str, Any] | None:
        """Resume a paused item back to pending."""
        target = next((x for x in self.items if x.get("id") == item_id), None)
        if target is None:
            return None
        self._paused_ids.discard(item_id)
        if target.get("status") == "paused":
            target["status"] = "pending"
            self._log(target, "Resumed by user.")
            self._save()
            self._wake.set()
        return target

    async def select_peer(self, item_id: str, index: int | None = None) -> dict[str, Any] | None:
        """Switch to a specific candidate peer (or the next one) without waiting for timeout."""
        target = next((x for x in self.items if x.get("id") == item_id), None)
        if target is None:
            return None
        candidates = target.get("candidates") or []
        if not candidates:
            return target
        curr_idx = int(target.get("activeCandidateIdx") or 0)
        next_idx = (curr_idx + 1) % len(candidates) if index is None else max(0, min(index, len(candidates) - 1))
        chosen = candidates[next_idx]
        self._log(target, f"Switching to peer {chosen.get('username')}…")
        target["startCandidateIdx"] = next_idx

        if self._active_item_id == item_id:
            self._switch_target[item_id] = next_idx
            active_transfer = self._active_transfer
            if self._await_task is not None:
                self._await_task.cancel()
            if active_transfer is not None:
                await self._abort_slskd_transfer(*active_transfer)
        else:
            target["status"] = "pending"
            target["progress"] = 0.0
            self._save()
            self._wake.set()
        return target

    async def download_youtube_fallback(
        self, item_id: str, ytdlp: Any, video_id: str | None = None
    ) -> dict[str, Any] | None:
        """Download a queued/failed track from YouTube via yt-dlp and ingest into the library."""
        target = next((x for x in self.items if x.get("id") == item_id), None)
        if target is None:
            return None
        if target.get("status") in ("searching", "downloading"):
            return target

        target["status"] = "downloading"
        target["progress"] = 0.0
        target["source"] = "youtube"
        target["logs"] = []
        self._log(
            target,
            f"Falling back to YouTube audio download{f' ({video_id})' if video_id else ''}…",
        )
        self._save()

        async def _run() -> None:
            artist = str(target.get("artist") or "")
            title = str(target.get("title") or "")
            album = target.get("album")
            dur = target.get("durationSeconds")
            dur_sec = int(dur) if isinstance(dur, (int, float)) and int(dur) > 0 else None
            track_id = str(target.get("trackId") or "")
            resolved_vid = (
                video_id
                or (track_id.removeprefix("ext_ytv_") if track_id.startswith("ext_ytv_") else None)
            )

            try:
                extracted = await ytdlp.extract(
                    video_id=resolved_vid,
                    artist=artist or None,
                    title=title or None,
                    duration_sec=dur_sec,
                )
                vid = extracted.video_id
                self._log(target, f'Matched YouTube video "{extracted.title}" ({vid}).')
                self._save()

                base_dir = (
                    Path(self.config.slskd.downloads_dir)
                    if self.config.slskd.downloads_dir
                    else Path(self.state_file).parent
                )
                base_dir.mkdir(parents=True, exist_ok=True)
                stem = base_dir / f"yt_{item_id}_{vid}"
                target["progress"] = 25.0
                self._save()

                dl_path: Path | None = None
                is_http = str(extracted.protocol or "").lower() in ("https", "http")
                if extracted.url and is_http:
                    suffix = extracted.suffix or ".m4a"
                    if not suffix.startswith("."):
                        suffix = f".{suffix}"
                    direct_dest = stem.with_suffix(suffix)
                    try:
                        import httpx

                        headers = dict(extracted.http_headers or {})
                        headers.setdefault(
                            "User-Agent",
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                        )
                        async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as hc:
                            async with hc.stream("GET", extracted.url, headers=headers) as resp:
                                resp.raise_for_status()
                                total = int(resp.headers.get("content-length") or 0)
                                target["totalBytes"] = total
                                got = 0
                                with direct_dest.open("wb") as fh:
                                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                                        fh.write(chunk)
                                        got += len(chunk)
                                        target["bytesTransferred"] = got
                                        if total > 0:
                                            target["progress"] = round(min(95.0, (got / total) * 90.0), 1)
                        if direct_dest.is_file() and direct_dest.stat().st_size > 0:
                            dl_path = direct_dest
                    except Exception as direct_exc:
                        logger.debug("Direct YT stream download failed (%s), falling back to yt_dlp", direct_exc)
                        with contextlib.suppress(OSError):
                            if direct_dest.is_file():
                                direct_dest.unlink()

                if dl_path is None:
                    dl_path = await ytdlp.download_hls_fallback(vid, stem)
                target["progress"] = 95.0
                self._save()

                track_meta = {
                    "id": item_id,
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "duration": dur_sec or int(extracted.duration_sec or 0) or None,
                }
                dest = await self.ingestor.ingest_file(
                    track_meta, dl_path, remove_source=True, downloads_root=base_dir
                )
                target["status"] = "succeeded"
                target["progress"] = 100.0
                target["attempts"] = int(target.get("attempts") or 0) + 1
                self._log(target, f"Imported from YouTube: {dl_path.name}")
                replace_path = target.pop("replacePath", None)
                if replace_path:
                    old = Path(str(replace_path))
                    new_resolved = Path(dest).resolve() if dest else None
                    if old.is_file() and (new_resolved is None or old.resolve() != new_resolved):
                        with contextlib.suppress(OSError):
                            old.unlink()
                self._save()
            except Exception as exc:
                target["status"] = "failed"
                target["progress"] = 0.0
                self._log(target, f"YouTube fallback failed: {exc}")
                self._save()

        asyncio.create_task(_run(), name=f"yt-fallback-{item_id}")
        return target

    async def set_running(self, running: bool) -> None:
        self.running = running
        if running:
            self._wake.set()
            return
        # Pausing the whole queue also aborts any active search/transfer cleanly.
        if self._active_item_id is not None:
            active_id = self._active_item_id
            active_transfer = self._active_transfer
            target = next((x for x in self.items if x.get("id") == active_id), None)
            if target is not None and target.get("status") in ("searching", "downloading"):
                target["status"] = "pending"
                self._log(target, "Paused (queue paused by user).")
                self._save()
            if self._active_process_task is not None:
                self._active_process_task.cancel()
            if active_transfer is not None:
                await self._abort_slskd_transfer(*active_transfer)

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.config.slskd.enabled,
            "running": self.running,
            "items": [dict(x) for x in self.items],
        }

    # ---------------------------------------------------------------- worker

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop = False
            self._task = asyncio.create_task(self._worker_loop(), name="manual-soulseek-queue")

    async def stop(self) -> None:
        self._stop = True
        self._wake.set()
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._task, timeout=5.0)
            self._task = None

    async def _worker_loop(self) -> None:
        while not self._stop:
            if not self.running:
                self._wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=5.0)
                continue
            item = next((x for x in self.items if x.get("status") == "pending"), None)
            if item is None:
                self._wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=5.0)
                continue
            item_id = str(item.get("id") or "")
            self._active_item_id = item_id
            self._active_transfer = None
            task = asyncio.create_task(self._process_item(item))
            self._active_process_task = task
            try:
                await task
            except asyncio.CancelledError:
                if self._stop:
                    raise
                if item_id in self._cancelled_ids:
                    logger.info("Manual download %s cancelled by user.", item_id)
                elif item_id in self._paused_ids or not self.running:
                    logger.info("Manual download %s paused by user.", item_id)
                else:
                    raise
            except Exception as exc:
                if item_id not in self._cancelled_ids and item_id not in self._paused_ids:
                    item["status"] = "failed"
                    self._log(item, f"Worker error: {exc}")
                    self._save()
                    await asyncio.sleep(2.0)
            finally:
                self._active_process_task = None
                self._active_item_id = None
                self._active_transfer = None
                self._cancelled_ids.discard(item_id)
                self._paused_ids.discard(item_id)

    async def _process_item(self, item: dict[str, Any]) -> None:
        item_id = str(item.get("id") or "")
        artist = str(item.get("artist") or "")
        title = str(item.get("title") or "")
        album = item.get("album")
        dur = item.get("durationSeconds")
        dur_sec = int(dur) if isinstance(dur, (int, float)) and int(dur) > 0 else None

        if item_id in self._cancelled_ids or item_id in self._paused_ids or not self.running:
            return

        stored_candidates = item.get("candidates") or []
        start_idx = int(item.pop("startCandidateIdx", 0) or 0)
        if stored_candidates and 0 <= start_idx < len(stored_candidates):
            candidate_dicts = stored_candidates
        else:
            item["status"] = "searching"
            self._log(item, f"Searching Soulseek for \"{artist} - {title}\"…")
            self._save()

            try:
                resolved = await self.resolver.resolve_track(
                    artist=artist, title=title, album=album, duration_seconds=dur_sec
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if item_id in self._cancelled_ids:
                    return
                item["status"] = "failed"
                self._log(item, f"Search error: {exc}")
                self._save()
                return

            if self._stop or item_id in self._cancelled_ids or item_id in self._paused_ids or not self.running:
                return

            for step in resolved.escalations:
                self._log(
                    item,
                    f'Tier {step.tier} "{step.tier_name}" ("{step.query}"): '
                    f"{step.reason} ({int(step.duration_ms)}ms).",
                )

            if resolved.files:
                self._log(
                    item,
                    f'Tier {resolved.tier_used} "{resolved.tier_name}" ("{resolved.search_query}"): '
                    f"{len(resolved.files)} candidate(s) after {int(resolved.duration_ms)}ms.",
                )
            else:
                self._log(
                    item,
                    f'Exhausted {len(resolved.escalations)} tier(s) after {int(resolved.duration_ms)}ms.',
                )
            if not resolved.files:
                item["status"] = "failed"
                self._log(item, "No Soulseek peers matched after all tiers.")
                self._save()
                return

            candidate_dicts = [
                {
                    "username": c.username,
                    "filename": c.filename,
                    "basename": c.basename,
                    "extension": c.extension,
                    "sizeBytes": c.size_bytes,
                    "sizeMb": c.size_mb,
                    "queueLength": c.queue_length,
                }
                for c in resolved.files[:MAX_STORED_PEERS]
            ]
            item["candidates"] = candidate_dicts
            start_idx = 0

        downloads_dir = Path(self.config.slskd.downloads_dir) if self.config.slskd.downloads_dir else None
        last_reason = "No matching Soulseek peers found"

        idx = start_idx
        tried = 0
        while idx < len(candidate_dicts) and tried < MAX_CANDIDATES:
            candidate = candidate_dicts[idx]
            if self._stop or not self.running:
                if item_id not in self._cancelled_ids and item_id not in self._paused_ids:
                    item["status"] = "pending"
                    self._save()
                return
            if item_id in self._cancelled_ids or item_id in self._paused_ids:
                return

            item["activeCandidateIdx"] = idx
            item["status"] = "downloading"
            item["progress"] = 0.0
            item["bytesTransferred"] = 0
            item["totalBytes"] = int(candidate["sizeBytes"] or 0)
            self._active_transfer = (candidate["username"], candidate["filename"])
            self._log(
                item,
                f"Downloading {candidate['basename']} from {candidate['username']} "
                f"({candidate['extension']}, {candidate['sizeMb']}).",
            )
            self._save()

            try:
                await self.client.queue_download(
                    candidate["username"], candidate["filename"], int(candidate["sizeBytes"])
                )
            except asyncio.CancelledError:
                await self._abort_slskd_transfer(candidate["username"], candidate["filename"])
                raise
            except Exception as exc:
                self._active_transfer = None
                last_reason = f"queue_download error: {exc}"
                self._log(item, last_reason)
                idx += 1
                tried += 1
                continue

            await_task = asyncio.create_task(
                self._await_transfer(
                    item, candidate["username"], candidate["filename"], downloads_dir
                )
            )
            self._await_task = await_task
            try:
                outcome, detail = await await_task
            except asyncio.CancelledError:
                await self._abort_slskd_transfer(candidate["username"], candidate["filename"])
                if item_id in self._switch_target:
                    idx = self._switch_target.pop(item_id)
                    continue
                raise
            finally:
                self._await_task = None
                self._active_transfer = None

            if item_id in self._cancelled_ids or item_id in self._paused_ids:
                await self._abort_slskd_transfer(candidate["username"], candidate["filename"])
                return
            if outcome == "cancelled":
                item["status"] = "pending"
                self._log(item, "Cancelled (queue stopped).")
                self._save()
                return
            if outcome == "completed":
                if downloads_dir is None:
                    last_reason = "slskd.downloads_dir not configured"
                    self._log(item, last_reason)
                    idx += 1
                    tried += 1
                    continue
                local_file = _find_downloaded_file(
                    downloads_dir, candidate["filename"], expected_size=int(candidate["sizeBytes"])
                )
                if local_file is None:
                    last_reason = f"Downloaded file missing in {downloads_dir}"
                    self._log(item, last_reason)
                    idx += 1
                    tried += 1
                    continue
                track = {
                    "id": str(item.get("id") or ""),
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "duration": dur_sec,
                }
                try:
                    dest = await self.ingestor.ingest_file(
                        track, local_file, remove_source=True, downloads_root=downloads_dir
                    )
                except Exception as exc:
                    last_reason = f"Ingest failed: {exc}"
                    self._log(item, last_reason)
                    idx += 1
                    tried += 1
                    continue
                item["status"] = "succeeded"
                item["progress"] = 100.0
                item["attempts"] = int(item.get("attempts") or 0) + 1
                self._log(item, f"Imported into library: {local_file.name}")
                replace_path = item.pop("replacePath", None)
                if replace_path:
                    old = Path(str(replace_path))
                    new_resolved = Path(dest).resolve() if dest else None
                    if old.is_file() and (new_resolved is None or old.resolve() != new_resolved):
                        try:
                            old.unlink()
                            self._log(item, f"Replaced previous file {old.name}.")
                        except OSError as exc:
                            self._log(item, f"Old file kept (could not remove: {exc}).")
                self._save()
                return

            last_reason = detail
            self._log(item, f"Transfer {outcome}: {detail}")
            idx += 1
            tried += 1

        item["status"] = "failed"
        item["attempts"] = int(item.get("attempts") or 0) + 1
        self._log(item, f"Exhausted candidates: {last_reason}")
        self._save()

    async def _await_transfer(
        self,
        item: dict[str, Any],
        username: str,
        remote_filename: str,
        downloads_dir: Path | None,
    ) -> tuple[str, str]:
        started_at = time.monotonic()
        last_progress_at = started_at
        last_bytes = -1
        saw_entry = False

        while not self._stop:
            entries = await self.client.get_downloads()
            match = _match_transfer(entries, username, remote_filename)
            now = time.monotonic()

            if match is not None:
                saw_entry = True
                item["progress"] = round(max(0.0, min(100.0, float(match.percent_complete or 0.0))), 1)
                item["bytesTransferred"] = int(match.bytes_transferred or 0)
                if match.size:
                    item["totalBytes"] = int(match.size)
                item["speedBps"] = float(match.average_speed or 0.0)
                state_l = match.state.lower()
                if "succeeded" in state_l or (
                    "completed" in state_l
                    and match.percent_complete >= 99.9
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
                elif match.bytes_transferred > 0 or "inprogress" in state_l:
                    if now - last_progress_at >= STALL_TIMEOUT_SEC:
                        if match.id:
                            await self.client.cancel_download(username, match.id, remove=True)
                        if downloads_dir:
                            cleanup_partial_downloads(downloads_dir, remote_filename)
                        return "failed", f"Transfer stalled for {int(now - last_progress_at)}s"
                else:
                    if now - started_at >= QUEUE_TIMEOUT_SEC:
                        if match.id:
                            await self.client.cancel_download(username, match.id, remove=True)
                        if downloads_dir:
                            cleanup_partial_downloads(downloads_dir, remote_filename)
                        return "failed", f"Peer queue timed out after {int(now - started_at)}s"
            else:
                if saw_entry:
                    if downloads_dir and _find_downloaded_file(downloads_dir, remote_filename) is not None:
                        return "completed", "Completed on disk"
                    if now - last_progress_at >= STALL_TIMEOUT_SEC:
                        return "failed", "Transfer disappeared from slskd"
                elif now - started_at >= QUEUE_TIMEOUT_SEC:
                    return "failed", "Transfer never appeared in slskd"

            await asyncio.sleep(POLL_INTERVAL_SEC)

        return "cancelled", "Queue stopped"