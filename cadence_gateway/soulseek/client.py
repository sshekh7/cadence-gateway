"""Async slskd REST API client with cached JWT session and 401 refresh."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from cadence_gateway.config import SlskdConfig
from cadence_gateway.soulseek.matcher import SoulseekFile

logger = logging.getLogger(__name__)

_AUDIO_EXTS = frozenset({"mp3", "flac", "m4a", "aac", "wav", "ogg", "opus", "alac"})
_LOSSLESS_EXTS = frozenset({"flac", "wav", "alac"})


@dataclass
class SearchState:
    search_id: str
    search_text: str
    is_complete: bool
    file_count: int
    response_count: int
    files: list[SoulseekFile]


@dataclass
class TransferEntry:
    id: str
    username: str
    filename: str
    state: str
    size: int
    bytes_transferred: int
    percent_complete: float
    average_speed: float


class SlskdClient:
    """Async REST wrapper for local or remote slskd instances."""

    def __init__(self, config: SlskdConfig, http_client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._owns_client = http_client is None
        self.http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=3.0, read=10.0, write=5.0, pool=5.0),
            follow_redirects=True,
        )
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    @property
    def base_url(self) -> str:
        return self.config.url.rstrip("/")

    async def close(self) -> None:
        if self._owns_client:
            await self.http.aclose()

    def invalidate_token(self) -> None:
        self._token = None
        self._token_expires_at = 0.0

    async def get_token(self, *, force_refresh: bool = False) -> str:
        now = time.time()
        if not force_refresh and self._token and self._token_expires_at > now + 60.0:
            return self._token

        res = await self.http.post(
            f"{self.base_url}/api/v0/session",
            json={"username": self.config.username, "password": self.config.password},
            timeout=4.0,
        )
        if res.status_code >= 400:
            self.invalidate_token()
            raise RuntimeError(f"slskd login failed ({res.status_code})")

        data = res.json()
        self._token = str(data["token"])
        expires_raw = float(data.get("expires") or 0)
        self._token_expires_at = expires_raw if expires_raw > 1e10 / 10 else (now + 3600.0)
        return self._token

    async def request(self, method: str, endpoint: str, **kwargs: Any) -> httpx.Response:
        token = await self.get_token()
        headers = {**dict(kwargs.pop("headers", {})), "Authorization": f"Bearer {token}"}
        res = await self.http.request(method, f"{self.base_url}{endpoint}", headers=headers, **kwargs)
        if res.status_code == 401:
            token = await self.get_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            res = await self.http.request(method, f"{self.base_url}{endpoint}", headers=headers, **kwargs)
        return res

    async def is_reachable(self) -> bool:
        try:
            res = await self.http.get(f"{self.base_url}/api/v0/session/enabled", timeout=2.0)
            if res.status_code in (200, 204, 401):
                return True
        except Exception:
            pass
        try:
            res2 = await self.http.get(f"{self.base_url}/api/v0/application", timeout=2.0)
            return res2.status_code in (200, 401)
        except Exception:
            return False

    async def get_application_status(self) -> dict[str, Any] | None:
        try:
            res = await self.request("GET", "/api/v0/application", timeout=3.0)
            if res.status_code == 200:
                data = res.json()
                return data if isinstance(data, dict) else None
        except Exception:
            pass
        return None

    async def start_search(self, search_text: str) -> str:
        res = await self.request("POST", "/api/v0/searches", json={"searchText": search_text}, timeout=5.0)
        if res.status_code >= 400:
            raise RuntimeError(f"Failed to start search ({res.status_code})")
        return str(res.json()["id"])

    async def finalize_search(self, search_id: str) -> bool:
        try:
            res = await self.request("PUT", f"/api/v0/searches/{quote(search_id, safe='')}", timeout=4.0)
            return res.status_code < 400
        except Exception:
            return False

    async def stop_search(self, search_id: str) -> bool:
        try:
            res = await self.request("DELETE", f"/api/v0/searches/{quote(search_id, safe='')}", timeout=4.0)
            return res.status_code < 400
        except Exception:
            return False

    async def get_search_state(self, search_id: str) -> SearchState:
        sid = quote(search_id, safe="")
        state_res = await self.request("GET", f"/api/v0/searches/{sid}", timeout=5.0)
        if state_res.status_code >= 400:
            raise RuntimeError(f"Failed to read search state ({state_res.status_code})")
        state = state_res.json()

        resp_res = await self.request("GET", f"/api/v0/searches/{sid}/responses", timeout=5.0)
        raw_responses = resp_res.json() if resp_res.status_code == 200 and isinstance(resp_res.json(), list) else []

        files: list[SoulseekFile] = []
        for peer in raw_responses:
            username = str(peer.get("username") or "Unknown")
            up_speed = peer.get("uploadSpeed")
            q_len = peer.get("queueLength")
            for raw_f in peer.get("files") or []:
                if raw_f.get("isLocked"):
                    continue
                full_path = str(raw_f.get("filename") or "")
                parts = re.split(r"[\\/]", full_path)
                basename = parts[-1] or full_path
                ext_match = re.search(r"\.([0-9a-z]+)$", basename, re.I)
                ext = ext_match.group(1).lower() if ext_match else ""
                if ext not in _AUDIO_EXTS:
                    continue

                size_bytes = int(raw_f.get("size") or 0)
                bit_depth = raw_f.get("bitDepth")
                is_lossless = (ext in _LOSSLESS_EXTS) or bool(isinstance(bit_depth, (int, float)) and bit_depth >= 16)
                raw_len = raw_f.get("length") or raw_f.get("duration")
                length_sec = int(raw_len) if isinstance(raw_len, (int, float)) and raw_len > 0 else None

                files.append(
                    SoulseekFile(
                        id=f"{username}-{basename}-{size_bytes}",
                        username=username,
                        filename=full_path,
                        basename=basename,
                        extension=ext.upper(),
                        size_bytes=size_bytes,
                        size_mb=f"{size_bytes / (1024 * 1024):.1f} MB",
                        bitrate=raw_f.get("bitRate"),
                        is_lossless=is_lossless,
                        sample_rate=raw_f.get("sampleRate"),
                        bit_depth=bit_depth,
                        length_seconds=length_sec,
                        is_locked=bool(raw_f.get("isLocked")),
                        upload_speed=up_speed,
                        queue_length=q_len,
                    )
                )

        files.sort(
            key=lambda x: (
                0 if x.is_lossless else 1,
                -(x.bitrate or 0),
                x.queue_length or 0,
            )
        )
        return SearchState(
            search_id=search_id,
            search_text=str(state.get("searchText") or ""),
            is_complete=bool(state.get("isComplete")),
            file_count=int(state.get("fileCount") or len(files)),
            response_count=int(state.get("responseCount") or 0),
            files=files,
        )

    async def queue_download(self, username: str, filename: str, size: int) -> None:
        res = await self.request(
            "POST",
            f"/api/v0/transfers/downloads/{quote(username, safe='')}",
            json=[{"filename": filename, "size": size}],
            timeout=6.0,
        )
        if res.status_code >= 400:
            raise RuntimeError(f"Failed to enqueue download ({res.status_code}): {res.text}")

    async def get_downloads(self) -> list[TransferEntry]:
        res = await self.request("GET", "/api/v0/transfers/downloads", timeout=5.0)
        if res.status_code >= 400:
            return []
        entries: list[TransferEntry] = []
        raw_users = res.json() if isinstance(res.json(), list) else []
        for user_block in raw_users:
            uname = str(user_block.get("username") or "")
            for directory in user_block.get("directories") or []:
                for f in directory.get("files") or []:
                    entries.append(
                        TransferEntry(
                            id=str(f.get("id") or ""),
                            username=uname,
                            filename=str(f.get("filename") or ""),
                            state=str(f.get("state") or ""),
                            size=int(f.get("size") or 0),
                            bytes_transferred=int(f.get("bytesTransferred") or 0),
                            percent_complete=float(f.get("percentComplete") or 0.0),
                            average_speed=float(f.get("averageSpeed") or 0.0),
                        )
                    )
        return entries

    async def cancel_download(self, username: str, transfer_id: str, *, remove: bool = True) -> None:
        if not username or not transfer_id:
            return
        u_enc = quote(username, safe="")
        t_enc = quote(transfer_id, safe="")
        try:
            await self.request("DELETE", f"/api/v0/transfers/downloads/{u_enc}/{t_enc}", timeout=4.0)
            if remove:
                await self.request(
                    "DELETE",
                    f"/api/v0/transfers/downloads/{u_enc}/{t_enc}",
                    params={"remove": "true"},
                    timeout=4.0,
                )
        except Exception:
            pass


def cleanup_partial_downloads(downloads_dir: Path, remote_filename: str) -> int:
    """Remove leftover .part/partial files from incomplete staging folder safely."""
    if not remote_filename:
        return 0
    base = re.split(r"[\\/]", remote_filename)[-1].strip().lower()
    if not base:
        return 0

    removed = 0
    for target_root in (downloads_dir / "incomplete", downloads_dir):
        if not target_root.is_dir():
            continue
        for path in list(target_root.rglob("*")):
            if not path.is_file():
                continue
            # Never touch finalized library directories inside downloads root
            if any(part.lower() == "library" for part in path.parts):
                continue
            name_lower = path.name.lower()
            if name_lower == base or name_lower == f"{base}.part" or name_lower.startswith(f"{base}."):
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
    return removed
