"""Unified Subsonic play queue store and browse-context tracker."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cadence_gateway.store.atomic import atomic_write_json, read_json_safe


class PlayQueueStore:
    """Persists savePlayQueue/getPlayQueue state across local and virtual ext_* tracks."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self._queues: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        # Tracks most recent ordered album/playlist/artist lists per client key for lookahead inference.
        self._browse_contexts: dict[str, list[str]] = {}

    def load(self) -> None:
        loaded, _ = read_json_safe(self.file_path, dict, fallback_to_backup=True)
        self._queues = loaded if isinstance(loaded, dict) else {}

    def flush_sync(self) -> None:
        atomic_write_json(self.file_path, self._queues, indent=2, create_backup=True)

    async def save_queue(
        self,
        username: str,
        *,
        track_ids: list[str],
        current_id: str | None = None,
        position_ms: int = 0,
        client_name: str = "Cadence",
    ) -> None:
        key = username or "admin"
        self._queues[key] = {
            "current": current_id,
            "position": position_ms,
            "trackIds": track_ids,
            "username": key,
            "changed": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "changedBy": client_name,
        }
        async with self._lock:
            await asyncio.to_thread(self.flush_sync)

    def get_queue(self, username: str) -> dict[str, Any] | None:
        return self._queues.get(username or "admin")

    def record_browse_context(self, context_key: str, track_ids: list[str]) -> None:
        """Remember the ordered track IDs for an opened album/playlist/queue fallback."""
        if track_ids:
            self._browse_contexts[context_key] = list(track_ids)

    def infer_next_tracks(
        self,
        *,
        current_track_id: str,
        username: str = "admin",
        client_key: str | None = None,
        count: int = 2,
    ) -> list[str]:
        """Find K+1..K+count upcoming track IDs from explicit playQueue or recent browse context."""
        if count <= 0:
            return []

        queue = self._queues.get(username)
        if queue:
            q_ids = queue.get("trackIds") or []
            if current_track_id in q_ids:
                idx = q_ids.index(current_track_id)
                return q_ids[idx + 1 : idx + 1 + count]

        keys_to_check = [client_key] if client_key else []
        keys_to_check.extend(k for k in self._browse_contexts.keys() if k != client_key)
        for key in keys_to_check:
            if not key:
                continue
            ctx = self._browse_contexts.get(key) or []
            if current_track_id in ctx:
                idx = ctx.index(current_track_id)
                return ctx[idx + 1 : idx + 1 + count]

        return []
