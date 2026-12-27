"""Connected OpenSubsonic client registry and gateway-level access controls."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def make_client_id(user: str, client_name: str, ip: str) -> str:
    raw = f"{user.strip().lower()}::{client_name.strip().lower()}::{ip.strip()}"
    return f"cl_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]}"


class ClientRegistry:
    """Tracks connected OpenSubsonic clients and enforces pause/download policies."""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self._lock = threading.RLock()
        self._clients: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self._last_saved_at = 0.0
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return
        rows = raw.get("clients") if isinstance(raw, dict) else raw
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("id"):
                    self._clients[str(row["id"])] = row

    def _save(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_saved_at < 3.0:
            self._dirty = True
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {"clients": list(self._clients.values())}
            self.state_file.write_text(json.dumps(payload, indent=1), encoding="utf-8")
            self._dirty = False
            self._last_saved_at = now
        except Exception as exc:
            logger.debug("clients.json save failed: %s", exc)

    def flush(self) -> None:
        with self._lock:
            if self._dirty:
                self._save(force=True)

    def record_request(
        self,
        *,
        user: str,
        client_name: str,
        ip: str,
        endpoint: str,
        user_agent: str = "",
        current_track: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        u = (user or "admin").strip().lower() or "admin"
        c = (client_name or "Subsonic Client").strip() or "Subsonic Client"
        host = (ip or "unknown").strip() or "unknown"
        cid = make_client_id(u, c, host)
        now_ms = int(time.time() * 1000)

        with self._lock:
            entry = self._clients.get(cid)
            if entry is None:
                entry = {
                    "id": cid,
                    "user": u,
                    "clientName": c,
                    "ip": host,
                    "userAgent": user_agent[:120],
                    "firstSeenAt": now_ms,
                    "lastSeenAt": now_ms,
                    "requestCount": 1,
                    "lastEndpoint": endpoint,
                    "currentTrack": current_track,
                    "blocked": False,
                    "allowDownloads": True,
                }
                self._clients[cid] = entry
                self._save(force=True)
            else:
                entry["lastSeenAt"] = now_ms
                entry["requestCount"] = int(entry.get("requestCount") or 0) + 1
                entry["lastEndpoint"] = endpoint
                if user_agent:
                    entry["userAgent"] = user_agent[:120]
                if current_track is not None:
                    entry["currentTrack"] = current_track
                self._save()
            return dict(entry)

    def get_policy(self, user: str, client_name: str, ip: str) -> tuple[bool, bool]:
        """Return (blocked, allow_downloads) for the given client tuple."""
        cid = make_client_id(
            (user or "admin").strip().lower() or "admin",
            (client_name or "Subsonic Client").strip() or "Subsonic Client",
            (ip or "unknown").strip() or "unknown",
        )
        with self._lock:
            entry = self._clients.get(cid)
            if entry is None:
                return False, True
            return bool(entry.get("blocked", False)), bool(entry.get("allowDownloads", True))

    def list_clients(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(v) for v in self._clients.values()]
        rows.sort(key=lambda r: int(r.get("lastSeenAt") or 0), reverse=True)
        return rows

    def update_state(
        self,
        client_id: str,
        *,
        blocked: bool | None = None,
        allow_downloads: bool | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            entry = self._clients.get(client_id)
            if entry is None:
                return None
            if blocked is not None:
                entry["blocked"] = bool(blocked)
            if allow_downloads is not None:
                entry["allowDownloads"] = bool(allow_downloads)
            self._save(force=True)
            return dict(entry)

    def remove(self, client_id: str) -> bool:
        with self._lock:
            if client_id not in self._clients:
                return False
            del self._clients[client_id]
            self._save(force=True)
            return True
