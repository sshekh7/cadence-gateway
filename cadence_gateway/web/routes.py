"""Web UI routes: HTML dashboard, dependency probes, Soulseek add-on control, config, cookies, SSE logs, stream tester."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from cadence_gateway.catalog.providers import extract_youtube_video_id
from cadence_gateway.config import GatewayConfig, RuntimePaths, save_config
from cadence_gateway.discovery.bonjour import get_lan_ipv4_addresses
from cadence_gateway import navidrome_local as nlocal
from cadence_gateway.store.atomic import atomic_write_bytes
from cadence_gateway.subsonic.proxy import NavidromeProxy
from cadence_gateway.taste.store import TasteStore

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_HTML = _STATIC_DIR / "index.html"
_TOOL_CACHE: dict[str, dict[str, Any]] = {}

# Disk-backed cache of bare-id -> title/artist resolutions (Spotify/YT oEmbed).
_ID_ENRICH_CACHE: dict[str, dict[str, str]] = {}
_ID_ENRICH_LOADED = False

_TAILSCALE_CACHE: dict[str, Any] = {"ts": 0.0, "value": None}
_TAILSCALE_TTL_SECONDS = 60.0
_TAILSCALE_PROBE_TIMEOUT_SEC = 1.0


async def _tailscale_status() -> dict[str, Any]:
    """Resolve Tailscale DNSName/hostname via `tailscale status --json` (1s timeout, 60s cache)."""
    now = time.monotonic()
    cached = _TAILSCALE_CACHE.get("value")
    if cached is not None and (now - float(_TAILSCALE_CACHE.get("ts") or 0.0)) < _TAILSCALE_TTL_SECONDS:
        return dict(cached)

    value: dict[str, Any] = {"available": False, "dnsName": None, "hostname": None}
    exe = shutil.which("tailscale")
    if exe:
        proc = None
        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    exe,
                    "status",
                    "--json",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                ),
                timeout=_TAILSCALE_PROBE_TIMEOUT_SEC,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_TAILSCALE_PROBE_TIMEOUT_SEC)
            if proc.returncode == 0 and stdout:
                data = json.loads(stdout.decode("utf-8", errors="ignore"))
                self_info = data.get("Self") or {}
                dns_name = str(self_info.get("DNSName") or "").strip().rstrip(".")
                host_name = str(self_info.get("HostName") or "").strip()
                if dns_name:
                    value = {
                        "available": True,
                        "dnsName": dns_name,
                        "hostname": host_name or dns_name.split(".")[0],
                    }
        except Exception:
            value = {"available": False, "dnsName": None, "hostname": None}
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass

    _TAILSCALE_CACHE["ts"] = now
    _TAILSCALE_CACHE["value"] = value
    return dict(value)


def _lan_ipv4_addresses() -> list[str]:
    """Human-readable non-loopback IPv4 addresses for pairing cards."""
    out: list[str] = []
    seen: set[str] = set()
    for packed in get_lan_ipv4_addresses():
        try:
            addr = socket.inet_ntoa(packed)
        except OSError:
            continue
        if addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def _scan_dir_stats(dir_path: Path) -> dict[str, int]:
    """Fast file count + byte total for a cache directory (runs in a worker thread)."""
    files = 0
    total_bytes = 0
    try:
        with os.scandir(dir_path) as entries:
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        files += 1
                        total_bytes += int(entry.stat(follow_symlinks=False).st_size)
                except OSError:
                    continue
    except OSError:
        return {"files": 0, "bytes": 0}
    return {"files": files, "bytes": total_bytes}


def _probe_binary_sync(exe_names: tuple[str, ...], version_arg: str) -> dict[str, Any]:
    path_str: str | None = None
    for name in exe_names:
        found = shutil.which(name)
        if found:
            path_str = found
            break

    if not path_str:
        return {"installed": False, "path": None, "version": None}

    version_line: str | None = None
    try:
        proc = subprocess.run(
            [path_str, version_arg],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        raw = (proc.stdout or proc.stderr or "").strip()
        if raw:
            version_line = raw.splitlines()[0].strip()[:120]
    except Exception:
        version_line = "detected"

    return {"installed": True, "path": path_str, "version": version_line or "detected"}


async def _get_ffmpeg_status() -> dict[str, Any]:
    now = time.monotonic()
    cached = _TOOL_CACHE.get("ffmpeg_bundle")
    if cached and (now - cached["ts"]) < 60.0:
        return cached["value"]

    ffmpeg_info, ffprobe_info = await asyncio.gather(
        asyncio.to_thread(_probe_binary_sync, ("ffmpeg", "ffmpeg.exe"), "-version"),
        asyncio.to_thread(_probe_binary_sync, ("ffprobe", "ffprobe.exe"), "-version"),
    )
    value = {"ffmpeg": ffmpeg_info, "ffprobe": ffprobe_info}
    _TOOL_CACHE["ffmpeg_bundle"] = {"ts": now, "value": value}
    return value


def _deep_merge(base: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def _apply_config_in_place(target: GatewayConfig, updated: GatewayConfig) -> None:
    target.listen_host = updated.listen_host
    target.listen_port = updated.listen_port
    target.navidrome_url = updated.navidrome_url
    target.cache_max_gb = updated.cache_max_gb
    target.primary_tiers = list(updated.primary_tiers)
    target.metadata_ttl_days = updated.metadata_ttl_days
    target.mdns_enabled = updated.mdns_enabled
    target.star_when_slskd_disabled = updated.star_when_slskd_disabled
    target.slskd = updated.slskd
    target.precache = updated.precache
    target.feed = updated.feed
    target.navidrome = updated.navidrome


class NavidromeProcessManager:
    """Optional Navidrome supervision respecting externally running instances."""

    def __init__(self, paths: RuntimePaths, config: GatewayConfig, proxy: NavidromeProxy) -> None:
        self.paths = paths
        self.config = config
        self.proxy = proxy
        self._proc: subprocess.Popen[bytes] | None = None
        self._managed_by_gateway = False

    def find_binary(self) -> Path | None:
        exe_name = "navidrome.exe" if sys.platform == "win32" else "navidrome"
        candidates: list[Path] = []
        if self.config.navidrome.exe_path:
            candidates.append(Path(self.config.navidrome.exe_path))
        candidates.append(self.paths.bin_dir / exe_name)
        for cand in candidates:
            if cand.is_file():
                return cand
        on_path = shutil.which(exe_name)
        return Path(on_path) if on_path else None

    async def start_process(self) -> dict[str, Any]:
        if await self.proxy.is_reachable():
            return {"started": False, "mode": "gateway_managed" if self._managed_by_gateway else "external"}

        binary = self.find_binary()
        if binary is None:
            raise FileNotFoundError("Navidrome binary not found; configure navidrome.exePath or place on PATH")

        cmd = [str(binary)]
        if self.config.navidrome.config_path and Path(self.config.navidrome.config_path).is_file():
            cmd.extend(["--configfile", self.config.navidrome.config_path])

        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(binary.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
        self._managed_by_gateway = True

        for _ in range(20):
            if await self.proxy.is_reachable():
                return {"started": True, "mode": "gateway_managed", "pid": self._proc.pid}
            if self._proc.poll() is not None:
                self._managed_by_gateway = False
                raise RuntimeError(f"Navidrome exited early with code {self._proc.returncode}")
            await asyncio.sleep(0.25)

        return {"started": True, "mode": "gateway_managed", "pid": self._proc.pid}

    async def stop_process(self) -> dict[str, Any]:
        if not self._managed_by_gateway or self._proc is None:
            return {"stopped": False, "reason": "not_managed_by_gateway"}

        proc = self._proc
        self._proc = None
        self._managed_by_gateway = False
        if proc.poll() is None:
            proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 5)
            except subprocess.TimeoutExpired:
                proc.kill()
        return {"stopped": True}

    async def status_snapshot(self) -> dict[str, Any]:
        binary = self.find_binary()
        reachable = await self.proxy.is_reachable()
        if reachable:
            mode = "gateway_managed" if self._managed_by_gateway else "external"
        elif binary is not None:
            mode = "stopped"
        else:
            mode = "not_installed"
        return {
            "url": self.config.navidrome_url,
            "reachable": reachable,
            "installed": binary is not None,
            "binaryPath": str(binary) if binary else None,
            "configPath": self.config.navidrome.config_path,
            "mode": mode,
            "managedByGateway": self._managed_by_gateway,
        }


def build_web_router() -> APIRouter:
    """Create APIRouter serving the embedded dashboard and operational API endpoints."""
    router = APIRouter()

    # Serve the compiled Cadence Console SPA asset bundle (hashed JS/CSS).
    _assets_dir = _STATIC_DIR / "assets"
    if _assets_dir.is_dir():
        router.mount("/assets", StaticFiles(directory=_assets_dir), name="cadence-console-assets")

    # Official Cadence brand mark (sidebar badge, favicon, apple-touch-icon).
    @router.get("/cadence-icon.png")
    async def brand_icon() -> Response:
        icon_path = _STATIC_DIR / "cadence-icon.png"
        if not icon_path.is_file():
            raise HTTPException(status_code=404, detail="Brand icon missing")
        data = await asyncio.to_thread(icon_path.read_bytes)
        return Response(
            content=data,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=604800"},
        )

    @router.get("/", response_class=HTMLResponse)
    @router.get("/dashboard", response_class=HTMLResponse)
    @router.get("/cadence", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        if not _STATIC_HTML.is_file():
            raise HTTPException(status_code=500, detail="Dashboard static asset missing")
        html = await asyncio.to_thread(_STATIC_HTML.read_text, encoding="utf-8")
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

    @router.get("/api/cadence/dependencies")
    async def get_dependencies(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        nav_status, slskd_status, media_tools = await asyncio.gather(
            rt.navidrome_manager.status_snapshot(),
            rt.slskd_manager.status_snapshot(),
            _get_ffmpeg_status(),
        )
        cookies_path = rt.paths.cookies_file
        cookies_present = cookies_path.is_file() and cookies_path.stat().st_size > 0
        cookies_updated_at = (
            int(cookies_path.stat().st_mtime * 1000) if cookies_present else None
        )
        return {
            "navidrome": nav_status,
            "ytdlp": {
                **rt.streaming.ytdlp.status_snapshot(),
                "cookiesPath": str(cookies_path),
                "cookiesPresent": cookies_present,
                "cookiesUpdatedAt": cookies_updated_at,
                "inCooldown": rt.streaming.ytdlp.in_cooldown,
                "cooldownRemainingSec": rt.streaming.ytdlp.cooldown_remaining_sec(),
                "lastExtractMs": rt.streaming.ytdlp.last_extract_ms,
                "lastError": rt.streaming.ytdlp.last_error,
            },
            "ffmpeg": media_tools["ffmpeg"],
            "ffprobe": media_tools["ffprobe"],
            "bonjour": rt.bonjour.status(),
            "slskd": slskd_status,
        }

    @router.post("/api/cadence/dependencies/navidrome")
    async def control_navidrome(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str((body or {}).get("action") or "probe").lower()

        if action == "start":
            try:
                res = await rt.navidrome_manager.start_process()
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        elif action == "stop":
            res = await rt.navidrome_manager.stop_process()
        else:
            res = {"probed": True}

        return {"ok": True, "action": action, "result": res, "navidrome": await rt.navidrome_manager.status_snapshot()}

    @router.post("/api/cadence/cookies")
    async def upload_cookies(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        content_type = (request.headers.get("content-type") or "").lower()
        raw_text = ""
        if "application/json" in content_type:
            body = await request.json()
            raw_text = str((body or {}).get("content") or "")
        else:
            raw_text = (await request.body()).decode("utf-8", errors="ignore")

        cleaned = raw_text.strip()
        if not cleaned or ("\t" not in cleaned and "youtube" not in cleaned.lower() and "netscape" not in cleaned.lower()):
            raise HTTPException(
                status_code=400,
                detail="Invalid cookies content. Export cookies.txt in Netscape format.",
            )

        await asyncio.to_thread(atomic_write_bytes, rt.paths.cookies_file, (cleaned + "\n").encode("utf-8"))
        rt.streaming.ytdlp._url_cache.clear()
        rt.streaming.ytdlp._cooldown_until = 0.0
        rt.streaming.ytdlp.last_error = None
        logger.info("Updated cookies.txt (%d bytes) and cleared yt_dlp URL cache", len(cleaned))
        return {"ok": True, "bytes": len(cleaned), "cookiesPresent": True}

    @router.delete("/api/cadence/cookies")
    async def delete_cookies(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        if rt.paths.cookies_file.is_file():
            rt.paths.cookies_file.unlink()
        rt.streaming.ytdlp._url_cache.clear()
        return {"ok": True, "cookiesPresent": False}

    @router.get("/api/cadence/config")
    async def get_config(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        return {
            "config": rt.config.model_dump(by_alias=True, exclude_none=False),
            "paths": {
                "dataDir": str(rt.paths.data_dir),
                "configFile": str(rt.paths.config_file),
                "audioCacheDir": str(rt.paths.audio_cache_dir),
                "headCacheDir": str(rt.paths.head_cache_dir),
                "imageCacheDir": str(rt.paths.image_cache_dir),
            },
        }

    @router.post("/api/cadence/config")
    async def update_config(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            patch = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Expected JSON body") from exc
        if not isinstance(patch, dict):
            raise HTTPException(status_code=400, detail="Config payload must be a JSON object")

        current_dump = rt.config.model_dump(by_alias=True, exclude_none=False)
        merged = _deep_merge(current_dump, patch)
        try:
            validated = GatewayConfig.model_validate(merged)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if validated.cache_max_gb < 1.0 or validated.metadata_ttl_days < 0:
            raise HTTPException(status_code=400, detail="Invalid cacheMaxGb or metadataTtlDays")

        prev_nav_url = rt.config.navidrome_url
        _apply_config_in_place(rt.config, validated)
        rt.streaming.cache.max_bytes = int(rt.config.cache_max_gb * 1024 * 1024 * 1024)
        rt.slskd_client.config = rt.config.slskd
        rt.slskd_client.invalidate_token()
        if rt.config.navidrome_url != prev_nav_url:
            rt.proxy.base_url = rt.config.navidrome_url.rstrip("/")

        await asyncio.to_thread(save_config, rt.paths, rt.config)
        logger.info("Updated configuration cleanly via Web UI")
        return {"ok": True, "config": rt.config.model_dump(by_alias=True, exclude_none=False)}

    @router.get("/api/cadence/addons/soulseek")
    async def get_soulseek_addon(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        slskd_status = await rt.slskd_manager.status_snapshot()
        transfers: list[dict[str, Any]] = []
        if slskd_status.get("reachable"):
            try:
                raw_transfers = await rt.slskd_client.get_downloads()
                transfers = [
                    {
                        "id": t.id,
                        "username": t.username,
                        "filename": t.filename,
                        "state": t.state,
                        "size": t.size,
                        "bytesTransferred": t.bytes_transferred,
                        "percentComplete": round(t.percent_complete, 1),
                        "averageSpeed": round(t.average_speed, 1),
                    }
                    for t in raw_transfers[:30]
                ]
            except Exception:
                transfers = []
        return {
            **slskd_status,
            "starWhenSlskdDisabled": rt.config.star_when_slskd_disabled,
            "soulseekUsername": rt.config.slskd.soulseek_username or "",
            "slskdUsername": rt.config.slskd.username,
            "watchdog": rt.watchdog.status_snapshot(),
            "transfers": transfers,
        }

    @router.post("/api/cadence/addons/soulseek")
    async def control_soulseek_addon(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload must be JSON object")

        action = str(body.get("action") or "configure").lower()

        # Apply optional configuration fields before running lifecycle action
        slskd_patch: dict[str, Any] = {}
        for key in (
            "enabled",
            "autoStart",
            "url",
            "username",
            "password",
            "downloadsDir",
            "libraryDir",
            "exePath",
            "soulseekUsername",
        ):
            if key in body and body[key] is not None:
                slskd_patch[key] = body[key]

        if action == "enable":
            slskd_patch["enabled"] = True
        elif action == "disable":
            slskd_patch["enabled"] = False

        top_patch: dict[str, Any] = {}
        if slskd_patch:
            top_patch["slskd"] = slskd_patch
        if body.get("starWhenSlskdDisabled") in {"virtual_only", "promote_cached"}:
            top_patch["starWhenSlskdDisabled"] = body["starWhenSlskdDisabled"]

        if top_patch:
            merged = _deep_merge(rt.config.model_dump(by_alias=True, exclude_none=False), top_patch)
            try:
                validated = GatewayConfig.model_validate(merged)
            except ValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            _apply_config_in_place(rt.config, validated)
            rt.slskd_client.config = rt.config.slskd
            rt.slskd_client.invalidate_token()
            await asyncio.to_thread(save_config, rt.paths, rt.config)

        soulseek_password = str(body.get("soulseekPassword") or "").strip() or None
        if slskd_patch or soulseek_password:
            rt.slskd_manager.sync_config_yml(soulseek_password=soulseek_password)

        action_result: dict[str, Any] = {"configured": bool(top_patch)}
        try:
            if action == "install":
                exe = await rt.slskd_manager.install_slskd()
                await asyncio.to_thread(save_config, rt.paths, rt.config)
                action_result["installedPath"] = str(exe)
            elif action == "start":
                action_result.update(await rt.slskd_manager.start_process())
            elif action == "stop":
                action_result.update(await rt.slskd_manager.stop_process())
            elif action == "restart":
                await rt.slskd_manager.stop_process()
                action_result.update(await rt.slskd_manager.start_process())
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if rt.config.slskd.enabled and action in {"enable", "start", "restart", "configure"}:
            action_result["backfill"] = await rt.watchdog.backfill_all(retry_failed=False)
            rt.watchdog._wake_event.set()

        snapshot = await get_soulseek_addon(request)
        return {"ok": True, "action": action, "actionResult": action_result, "soulseek": snapshot}

    @router.get("/api/cadence/logs")
    async def get_logs(request: Request, limit: int = 150) -> dict[str, Any]:
        rt = request.app.state.runtime
        return {"logs": rt.log_buffer.recent(limit)}

    @router.get("/api/cadence/logs/stream")
    async def stream_logs(request: Request) -> StreamingResponse:
        rt = request.app.state.runtime
        token = rt.log_buffer.subscribe()
        _, queue = token

        async def _events() -> Any:
            try:
                for entry in rt.log_buffer.recent(80):
                    yield f"data: {json.dumps(entry)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        entry = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {json.dumps(entry)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                rt.log_buffer.unsubscribe(token)

        return StreamingResponse(
            _events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/api/cadence/test-stream")
    async def test_stream(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Expected JSON payload") from exc

        query = str((body or {}).get("query") or "").strip()
        if not query:
            raise HTTPException(status_code=400, detail="Enter a song name, ext_* ID, or YouTube URL")

        t0 = time.perf_counter()
        steps: list[dict[str, Any]] = []
        track: dict[str, Any] | None = None

        vid = extract_youtube_video_id(query)
        if query.startswith(("ext_dz_", "ext_it_", "ext_ytv_")):
            t_meta = time.perf_counter()
            track = await rt.streaming.get_or_fetch_virtual_track(query)
            steps.append(
                {
                    "stage": "Metadata Lookup",
                    "ms": round((time.perf_counter() - t_meta) * 1000.0, 1),
                    "detail": (track or {}).get("title") or "Not found",
                }
            )
        elif vid:
            track = {
                "id": f"ext_ytv_{vid}",
                "title": query,
                "artist": "YouTube Music",
                "videoId": vid,
                "duration": 0,
            }
            steps.append({"stage": "YouTube URL Parse", "ms": 0.1, "detail": f"videoId={vid}"})
        else:
            parts = [p.strip() for p in query.split(" - ", 1)]
            track = {
                "id": "diag_probe",
                "title": parts[1] if len(parts) == 2 else query,
                "artist": parts[0] if len(parts) == 2 else "",
                "duration": 0,
            }
            steps.append({"stage": "Query Parse", "ms": 0.1, "detail": query})

        if not track:
            return {"ok": False, "query": query, "error": "Track metadata not found", "steps": steps}

        track_id = str(track.get("id") or "diag_probe")
        full_hit = rt.streaming.cache.find_full_track(track_id) if track_id.startswith("ext_") else None
        head_hit = rt.streaming.cache.get_valid_head(track_id) if track_id.startswith("ext_") else None
        cache_state = "full_audio_cache" if full_hit else ("head_cache_512kb" if head_hit else "cold_upstream")

        t_extract = time.perf_counter()
        target = await rt.streaming.resolve_stream_target(
            track, allow_youtube=not rt.streaming.ytdlp.in_cooldown
        )
        extract_ms = round((time.perf_counter() - t_extract) * 1000.0, 1)
        if not target:
            steps.append({"stage": "Tier Extraction", "ms": extract_ms, "detail": "No upstream source matched"})
            return {
                "ok": False,
                "query": query,
                "cacheState": cache_state,
                "error": "No stream source resolved (check network / yt-dlp cooldown)",
                "steps": steps,
            }

        steps.append(
            {
                "stage": f"Resolve ({target.source})",
                "ms": extract_ms,
                "detail": f"{target.content_type} | protocol={target.protocol}",
            }
        )

        # Probe first 64 KB without pulling full song to measure first-byte latency and bandwidth.
        first_byte_ms: float | None = None
        bytes_probed = 0
        chunk_kbps = 0.0
        probe_status = 0

        t_probe = time.perf_counter()
        if "m3u8" not in target.protocol:
            try:
                headers = {**target.http_headers, "Range": "bytes=0-65535"}
                async with rt.streaming._http.stream("GET", target.url, headers=headers, timeout=10.0) as res:
                    probe_status = res.status_code
                    async for chunk in res.aiter_bytes(chunk_size=16384):
                        if first_byte_ms is None:
                            first_byte_ms = round((time.perf_counter() - t_probe) * 1000.0, 1)
                        bytes_probed += len(chunk)
                        if bytes_probed >= 65536:
                            break
            except Exception as exc:
                steps.append({"stage": "First-Byte Range Probe", "ms": round((time.perf_counter() - t_probe) * 1000.0, 1), "detail": f"Error: {exc}"})
        else:
            probe_status = 200
            first_byte_ms = 0.0

        probe_total_ms = max(0.5, (time.perf_counter() - t_probe) * 1000.0)
        if bytes_probed > 0:
            chunk_kbps = round((bytes_probed * 8.0 / 1000.0) / (probe_total_ms / 1000.0), 1)
        steps.append(
            {
                "stage": "First-Byte Range Probe",
                "ms": first_byte_ms if first_byte_ms is not None else round(probe_total_ms, 1),
                "detail": f"HTTP {probe_status} | {bytes_probed} B @ {chunk_kbps} kbps",
            }
        )

        return {
            "ok": True,
            "query": query,
            "trackId": track_id,
            "title": track.get("title"),
            "artist": track.get("artist"),
            "tier": target.source,
            "protocol": target.protocol,
            "contentType": target.content_type,
            "totalSizeBytes": target.total_size,
            "cacheState": cache_state,
            "extractMs": extract_ms,
            "firstByteMs": first_byte_ms,
            "totalMs": round((time.perf_counter() - t0) * 1000.0, 1),
            "bytesProbed": bytes_probed,
            "chunkSpeedKbps": chunk_kbps,
            "steps": steps,
        }

    @router.post("/api/cadence/cache/purge")
    async def purge_cache(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}

        track_id = str(body.get("trackId") or body.get("query") or "").strip()
        if not track_id:
            raise HTTPException(status_code=400, detail="Missing trackId or query in request body")

        # If user passed a query instead of trackId, look it up in metadata
        resolved_track_id = track_id
        if not track_id.startswith("ext_"):
            for tid, t in rt.metadata.tracks.items():
                title = str(t.get("title") or "").lower()
                artist = str(t.get("artist") or "").lower()
                q_low = track_id.lower()
                if q_low in f"{artist} - {title}".lower() or q_low == title:
                    resolved_track_id = tid
                    break

        new_target = await rt.streaming.purge_track_and_re_resolve(resolved_track_id)
        return {
            "ok": True,
            "trackId": resolved_track_id,
            "purged": True,
            "reResolved": new_target is not None,
            "newSource": new_target.source if new_target else None,
            "newUrl": new_target.url if new_target else None,
        }

    @router.post("/api/cadence/playlists/inspect")
    @router.post("/api/cadence/playlists/inspect-url")
    async def inspect_playlist(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}

        raw_input = str(body.get("url") or body.get("content") or "").strip()
        if not raw_input:
            raise HTTPException(status_code=400, detail="Missing playlist URL or text content.")

        try:
            raw_pl = await rt.importer.extract_from_input(raw_input)
            preview = await rt.importer.reconcile_playlist(rt, raw_pl)
            return preview.to_dict()
        except Exception as exc:
            logger.warning("Playlist inspection failed: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/api/cadence/playlists/preview/{preview_id}")
    async def get_playlist_preview(request: Request, preview_id: str) -> dict[str, Any]:
        rt = request.app.state.runtime
        preview = rt.importer.previews.get(preview_id)
        if not preview:
            raise HTTPException(status_code=404, detail="Playlist preview not found or expired.")
        return preview.to_dict()

    @router.post("/api/cadence/playlists/confirm")
    @router.post("/api/cadence/playlists/confirm-import")
    async def confirm_playlist(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}

        preview_id = str(body.get("previewId") or "").strip()
        if not preview_id:
            raise HTTPException(status_code=400, detail="Missing previewId.")

        try:
            res = await rt.importer.confirm_import(
                rt,
                preview_id,
                custom_name=body.get("name"),
                custom_description=body.get("description"),
                selected_track_ids=body.get("selectedTrackIds"),
                auto_download=bool(body.get("autoDownload")),
            )
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            logger.warning("Playlist import confirmation failed: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/api/cadence/playlists")
    async def list_imported_playlists(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        playlists = [
            pl
            for pid, pl in rt.metadata.playlists.items()
            if isinstance(pl, dict) and not pid.startswith("ext_yt_pl_")
        ]
        return {"playlists": playlists}

    # ------------------------------------------------------------------
    # Desktop Console Management APIs (Blueprint Micro-Step 2)
    # ------------------------------------------------------------------

    @router.get("/api/cadence/pairing")
    async def cadence_pairing(request: Request) -> dict[str, Any]:
        """LAN/Tailscale iOS pairing info with ready-to-scan Subsonic URLs."""
        rt = request.app.state.runtime
        lan_ips = _lan_ipv4_addresses()
        port = int(rt.config.listen_port)
        tailscale = await _tailscale_status()

        subsonic_urls = [f"http://{ip}:{port}" for ip in lan_ips]
        if tailscale.get("available") and tailscale.get("dnsName"):
            subsonic_urls.append(f"https://{tailscale['dnsName']}")

        return {
            "lanAddresses": lan_ips,
            "port": port,
            "tailscale": tailscale,
            "subsonicUrls": subsonic_urls,
            "username": "admin",
            "note": "Password is your Navidrome admin password.",
        }

    @router.get("/api/cadence/history")
    async def cadence_history(
        request: Request,
        limit: int = 100,
        offset: int = 0,
        eventType: str | None = None,
        user: str = "admin",
    ) -> dict[str, Any]:
        rt = request.app.state.runtime
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        uid = (user or "admin").strip().lower() or "admin"
        events = rt.taste.get_history(limit=limit, offset=offset, event_type=eventType, user_id=uid)
        return {"events": events, "limit": limit, "offset": offset, "eventType": eventType, "user": uid}

    @router.get("/api/cadence/sessions")
    async def cadence_sessions(
        request: Request,
        limit: int = 20,
        gapSeconds: float = 1800.0,
        user: str = "admin",
    ) -> dict[str, Any]:
        rt = request.app.state.runtime
        limit = max(1, min(int(limit), 100))
        gap_seconds = max(60.0, float(gapSeconds))
        uid = (user or "admin").strip().lower() or "admin"
        sessions = rt.taste.get_sessions(limit=limit, gap_seconds=gap_seconds, user_id=uid)
        return {"sessions": sessions, "limit": limit, "gapSeconds": gap_seconds, "user": uid}

    async def _backfill_missing_track_rows(rt: Any, rows: list[dict[str, Any]]) -> None:
        """Lazily hydrate blank track titles/artwork from metadata or Navidrome (bounded 1.2s)."""
        missing = [r for r in rows if not r.get("title") or not r.get("artist")][:8]
        if not missing:
            return

        binary = None
        try:
            binary = rt.navidrome_manager.find_binary()
        except Exception:
            binary = None
        nav_db = await asyncio.to_thread(nlocal.navidrome_db_path, binary)

        async def _hydrate(row: dict[str, Any]) -> None:
            tid = str(row.get("track_id") or "")
            if not tid:
                return
            meta = rt.metadata.tracks.get(tid)
            if not isinstance(meta, dict) or not meta.get("title"):
                if nav_db is not None:
                    local = await asyncio.to_thread(nlocal.lookup_track, nav_db, tid)
                    if local:
                        meta = {
                            "title": local["title"],
                            "artist": local["artist"],
                            "album": local["album"],
                        }
            if not (isinstance(meta, dict) and meta.get("title")):
                try:
                    nav = await asyncio.wait_for(
                        rt.proxy.query_json(
                            "/rest/getSong.view",
                            params={
                                **rt.ingestor.last_auth_params(),
                                "id": tid,
                                "f": "json",
                            },
                        ),
                        timeout=0.8,
                    )
                    song = (nav or {}).get("subsonic-response", {}).get("song")
                    if isinstance(song, dict) and song.get("title"):
                        meta = song
                except Exception:
                    pass
            if not (isinstance(meta, dict) and meta.get("title")):
                # Bare Spotify/YouTube ids: resolve via public oEmbed (cached on disk).
                enriched = await _oembed_resolve(rt, tid)
                if enriched:
                    meta = {
                        "title": enriched.get("title") or "",
                        "artist": enriched.get("artist") or "",
                        "album": row.get("album") or "",
                        "coverArt": enriched.get("coverArt") or "",
                    }
            if isinstance(meta, dict) and meta.get("title"):
                rt.taste.upsert_track_metadata(tid, meta)
                row["title"] = meta.get("title") or row.get("title") or ""
                row["artist"] = meta.get("artist") or row.get("artist") or ""
                row["album"] = meta.get("album") or row.get("album") or ""
                if meta.get("coverArt"):
                    row["cover_art"] = str(meta["coverArt"])

        await asyncio.gather(*[_hydrate(r) for r in missing], return_exceptions=True)

    def _id_enrich_cache_path(rt: Any) -> Path:
        return Path(rt.paths.data_dir) / "id_enrichment.json"

    def _load_id_enrich_cache(rt: Any) -> dict[str, dict[str, str]]:
        global _ID_ENRICH_LOADED
        if not _ID_ENRICH_LOADED:
            _ID_ENRICH_LOADED = True
            try:
                raw = json.loads(_id_enrich_cache_path(rt).read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    _ID_ENRICH_CACHE.update(
                        {str(k): v for k, v in raw.items() if isinstance(v, dict)}
                    )
            except Exception:
                pass
        return _ID_ENRICH_CACHE

    def _save_id_enrich_cache(rt: Any) -> None:
        try:
            atomic_write_bytes(
                _id_enrich_cache_path(rt),
                json.dumps(_ID_ENRICH_CACHE, indent=1).encode("utf-8"),
            )
        except Exception:
            logger.debug("id enrichment cache save failed", exc_info=True)

    async def _oembed_resolve(rt: Any, tid: str) -> dict[str, str] | None:
        """Resolve a bare or prefixed catalog id to real title/artist/cover.

        Handles bare Spotify (22-char) and YouTube (11-char) ids plus the
        gateway's synthetic prefixes (ext_dz_, ext_ytv_, ext_it_).
        """
        cache = _load_id_enrich_cache(rt)
        hit = cache.get(tid)
        if isinstance(hit, dict) and hit.get("title"):
            return hit

        url: str | None = None
        kind = ""
        if re.fullmatch(r"[A-Za-z0-9]{22}", tid):
            kind = "spotify"
            url = (
                "https://open.spotify.com/oembed"
                f"?url=https%3A%2F%2Fopen.spotify.com%2Ftrack%2F{tid}&format=json"
            )
        elif re.fullmatch(r"[A-Za-z0-9_-]{11}", tid):
            kind = "youtube"
            url = (
                "https://www.youtube.com/oembed"
                f"?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3D{tid}&format=json"
            )
        elif tid.startswith("ext_ytv_") and re.fullmatch(r"[A-Za-z0-9_-]{11}", tid[8:]):
            kind = "youtube"
            url = (
                "https://www.youtube.com/oembed"
                f"?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3D{tid[8:]}&format=json"
            )
        elif tid.startswith("ext_dz_") and tid[8:].isdigit():
            kind = "deezer"
            url = f"https://api.deezer.com/track/{tid[8:]}"
        elif tid.startswith("ext_it_") and tid[7:].split("/")[0].isdigit():
            kind = "itunes"
            num = tid[7:].split("/")[0]
            url = f"https://itunes.apple.com/lookup?id={num}&entity=song"
        else:
            return None

        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
                resp = await client.get(url)
            if resp.status_code != 200:
                return None
            data = resp.json()
        except Exception:
            return None

        title = ""
        artist = ""
        cover = ""
        if kind == "spotify" or kind == "youtube":
            title = str((data or {}).get("title") or "").strip()
            artist = str(
                (data or {}).get("author_name") or (data or {}).get("author") or ""
            ).strip()
            cover = str((data or {}).get("thumbnail_url") or "").strip()
        elif kind == "deezer":
            title = str((data or {}).get("title") or (data or {}).get("name") or "").strip()
            artist = str(((data or {}).get("artist") or {}).get("name") or "").strip()
            cover = str(((data or {}).get("album") or {}).get("cover_medium") or "").strip()
        elif kind == "itunes":
            results = (data or {}).get("results") or []
            first = results[0] if results else {}
            title = str(first.get("trackName") or "").strip()
            artist = str(first.get("artistName") or "").strip()
            cover = str(first.get("artworkUrl100") or "").strip()
        if not title:
            return None
        out = {"title": title, "artist": artist, "coverArt": cover}
        cache[tid] = out
        _save_id_enrich_cache(rt)
        return out

    @router.get("/api/cadence/taste/overview")
    async def cadence_taste_overview(request: Request, user: str = "admin") -> dict[str, Any]:
        rt = request.app.state.runtime
        uid = (user or "admin").strip().lower() or "admin"
        stats = rt.taste.stats_summary(user_id=uid)
        top_tracks = rt.taste.get_top_tracks(limit=15, user_id=uid)
        await _backfill_missing_track_rows(rt, top_tracks)
        return {
            "user": uid,
            "stats": stats,
            "topTracks": top_tracks,
            "topArtists": rt.taste.get_top_artists(limit=15, user_id=uid),
            "topGenres": rt.taste.get_top_genres(limit=10, user_id=uid),
            "similarityCacheCount": stats["similarCached"],
        }

    @router.get("/api/cadence/taste/tracks")
    async def cadence_taste_tracks(
        request: Request,
        limit: int = 100,
        offset: int = 0,
        sort: str = "affinity",
        q: str = "",
        filter: str = "all",
        user: str = "admin",
    ) -> dict[str, Any]:
        rt = request.app.state.runtime
        if sort not in TasteStore._TASTE_TRACK_SORTS:
            raise HTTPException(status_code=400, detail=f"sort must be one of {sorted(TasteStore._TASTE_TRACK_SORTS)}")
        if filter not in {"all", "starred", "skipped", "banned", "boosted"}:
            raise HTTPException(status_code=400, detail="filter must be one of: all, starred, skipped, banned, boosted")
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        uid = (user or "admin").strip().lower() or "admin"
        result = rt.taste.list_taste_tracks(
            limit=limit, offset=offset, sort=sort, search=q, filter_mode=filter, user_id=uid
        )
        await _backfill_missing_track_rows(rt, result["tracks"])
        return {"tracks": result["tracks"], "total": result["total"], "limit": limit, "offset": offset, "user": uid}

    @router.post("/api/cadence/taste/tracks/{track_id}/action")
    async def cadence_taste_track_action(request: Request, track_id: str, user: str = "admin") -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Expected JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload must be a JSON object")

        action = str(body.get("action") or "").strip()
        if action not in TasteStore.TRACK_OVERRIDE_ACTIONS:
            raise HTTPException(
                status_code=400,
                detail=f"action must be one of: {', '.join(TasteStore.TRACK_OVERRIDE_ACTIONS)}",
            )

        uid = (str(body.get("user") or user or "admin")).strip().lower() or "admin"
        try:
            return rt.taste.set_track_override(track_id, action=action, user_id=uid)  # type: ignore[arg-type]
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Track {track_id!r} not found in taste.db")

    @router.get("/api/cadence/taste/artists")
    async def cadence_taste_artists(
        request: Request,
        limit: int = 100,
        q: str = "",
        user: str = "admin",
    ) -> dict[str, Any]:
        rt = request.app.state.runtime
        limit = max(1, min(int(limit), 500))
        uid = (user or "admin").strip().lower() or "admin"
        artists = rt.taste.list_taste_artists(limit=limit, search=q, user_id=uid)
        return {"artists": artists, "limit": limit, "user": uid}

    @router.post("/api/cadence/taste/artists/{artist_norm}/action")
    async def cadence_taste_artist_action(request: Request, artist_norm: str, user: str = "admin") -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Expected JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload must be a JSON object")

        action = str(body.get("action") or "").strip()
        if action not in TasteStore.ARTIST_OVERRIDE_ACTIONS:
            raise HTTPException(
                status_code=400,
                detail=f"action must be one of: {', '.join(TasteStore.ARTIST_OVERRIDE_ACTIONS)}",
            )

        uid = (str(body.get("user") or user or "admin")).strip().lower() or "admin"
        try:
            return rt.taste.set_artist_override(artist_norm, action=action, user_id=uid)  # type: ignore[arg-type]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/api/cadence/taste/similar-cache")
    async def cadence_similar_cache_list(request: Request, limit: int = 50) -> dict[str, Any]:
        rt = request.app.state.runtime
        limit = max(1, min(int(limit), 200))
        entries = rt.taste.list_similarity_cache(limit=limit)
        return {"entries": entries, "limit": limit}

    @router.delete("/api/cadence/taste/similar-cache")
    async def cadence_similar_cache_delete(request: Request, seedKey: str | None = None) -> dict[str, Any]:
        rt = request.app.state.runtime
        removed = rt.taste.invalidate_similarity_cache(seedKey)
        return {"ok": True, "removed": removed, "seedKey": seedKey}

    @router.get("/api/cadence/cache/stats")
    async def cadence_cache_stats(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        audio_stats, head_stats, image_stats = await asyncio.gather(
            asyncio.to_thread(_scan_dir_stats, rt.paths.audio_cache_dir),
            asyncio.to_thread(_scan_dir_stats, rt.paths.head_cache_dir),
            asyncio.to_thread(_scan_dir_stats, rt.paths.image_cache_dir),
        )

        # Join the newest cached audio files with virtual metadata for human titles.
        top_cached: list[dict[str, Any]] = []
        try:
            entries: list[tuple[float, str]] = []
            with os.scandir(rt.paths.audio_cache_dir) as dir_entries:
                for entry in dir_entries:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            entries.append((entry.stat(follow_symlinks=False).st_mtime, entry.name))
                    except OSError:
                        continue
            entries.sort(reverse=True)
            for mtime, name in entries[:20]:
                stem = name.rsplit(".", 1)[0]
                meta = rt.metadata.tracks.get(stem)
                top_cached.append(
                    {
                        "trackId": stem,
                        "title": str((meta or {}).get("title") or ""),
                        "artist": str((meta or {}).get("artist") or ""),
                        "cachedAt": mtime,
                    }
                )
        except OSError:
            pass

        return {
            "audioCache": {**audio_stats, "maxBytes": int(rt.config.cache_max_gb * 1024 * 1024 * 1024)},
            "headCache": head_stats,
            "imageCache": image_stats,
            "topCachedTracks": top_cached,
        }

    @router.post("/api/cadence/taste/ytm-sync")
    async def cadence_ytm_sync(request: Request) -> dict[str, Any]:
        """YouTube Music connection probe (full taste/history import arrives in Step 6)."""
        rt = request.app.state.runtime
        cookies_path = rt.paths.cookies_file
        cookies_present = cookies_path.is_file() and cookies_path.stat().st_size > 0

        ytmusic_reachable: bool | None = None
        if cookies_present:
            try:
                albums = await asyncio.wait_for(
                    rt.catalog.providers.get_ytmusic_home_albums("frequent", rt.metadata),
                    timeout=6.0,
                )
                ytmusic_reachable = isinstance(albums, list)
            except Exception as exc:
                logger.debug("YTM InnerTube connectivity probe failed: %s", exc)
                ytmusic_reachable = False

        return {
            "ok": True,
            "cookiesPresent": cookies_present,
            "cookiesPath": str(cookies_path),
            "ytmusicReachable": ytmusic_reachable,
            "syncedEvents": 0,
            "message": (
                "Connection probe only — run POST /api/cadence/ytm/import-taste to sync taste."
            ),
        }

    # ------------------------------------------------------------------
    # Migration importers (Blueprint Micro-Step 6)
    # ------------------------------------------------------------------

    @router.post("/api/cadence/ytm/import-taste")
    async def cadence_ytm_import_taste(request: Request) -> dict[str, Any]:
        """Sync YouTube Music Liked Music + History into taste.db (cookies.txt auth)."""
        from cadence_gateway.taste.importers import import_ytm_taste

        rt = request.app.state.runtime
        try:
            return await asyncio.wait_for(import_ytm_taste(rt), timeout=30.0)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="YTM import timed out.") from None
        except Exception as exc:
            logger.warning("YTM taste import failed: %s", exc)
            raise HTTPException(status_code=502, detail=f"YouTube Music import failed: {exc}") from exc

    @router.post("/api/cadence/import/spotify-csv")
    async def cadence_import_spotify_csv(request: Request) -> dict[str, Any]:
        """Import a Soundiiz/TuneMyMusic/Exportify CSV or JSON export."""
        from cadence_gateway.taste.importers import import_spotify_csv

        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}
        content = str((body or {}).get("content") or "").strip()
        if not content:
            raise HTTPException(status_code=400, detail="Missing 'content' (CSV/JSON text).")

        try:
            return await import_spotify_csv(
                rt,
                content,
                playlist_name=(body or {}).get("name") or None,
                auto_download=bool((body or {}).get("autoDownload")),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.warning("Spotify CSV import failed: %s", exc)
            raise HTTPException(status_code=502, detail=f"Spotify CSV import failed: {exc}") from exc

    @router.post("/api/cadence/import/spotify-history")
    async def cadence_import_spotify_history(request: Request) -> dict[str, Any]:
        """Replay a Spotify Extended Streaming History ZIP/JSON into taste.db."""
        import base64 as _b64

        from cadence_gateway.taste.importers import import_spotify_history

        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}

        payload: bytes | str | None = None
        encoded = str((body or {}).get("contentBase64") or "")
        if encoded:
            try:
                payload = _b64.b64decode(encoded)
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Invalid base64 content.") from exc
        else:
            raw_content = (body or {}).get("content")
            if isinstance(raw_content, str) and raw_content.strip():
                payload = raw_content

        if payload is None:
            raise HTTPException(
                status_code=400,
                detail="Missing 'contentBase64' (ZIP) or 'content' (JSON text).",
            )

        try:
            return await import_spotify_history(rt, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.warning("Spotify history import failed: %s", exc)
            raise HTTPException(status_code=502, detail=f"Spotify history import failed: {exc}") from exc

    @router.get("/api/cadence/library/status")
    async def cadence_library_status(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        binary = None
        try:
            binary = rt.navidrome_manager.find_binary()
        except Exception:
            binary = None
        nav_db = await asyncio.to_thread(nlocal.navidrome_db_path, binary)
        return {
            "libraryMode": rt.config.library_mode,
            "dbPath": str(rt.paths.library_db),
            "importedAt": rt.library.get_meta("navidrome_imported_at"),
            "navidromeDbPath": str(nav_db) if nav_db else None,
            "scanning": rt.scanner.scanning,
            "lastScanAt": rt.scanner.last_scan_at,
            "folders": rt.library.list_folders(),
            "downloadsDir": rt.config.effective_download_library_dir(),
            "stats": rt.library.stats(),
        }

    @router.get("/api/cadence/library/folders")
    async def cadence_library_folders(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        return {
            "folders": rt.library.list_folders(),
            "downloadsDir": rt.config.effective_download_library_dir(),
        }

    @router.post("/api/cadence/library/folders")
    async def cadence_library_add_folder(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_path = str((body or {}).get("path") or "").strip()
        if not raw_path:
            raise HTTPException(status_code=400, detail="Folder path is required")
        folder_path = Path(raw_path).expanduser()
        if not folder_path.is_dir():
            raise HTTPException(status_code=400, detail=f"Folder does not exist: {raw_path}")

        is_default = (body or {}).get("isDefault")
        folder = rt.library.add_folder(
            str(folder_path),
            name=(body or {}).get("name") or None,
            is_default=bool(is_default) if is_default is not None else None,
        )
        folders = rt.library.list_folders()
        rt.config.music_dirs = [f["path"] for f in folders]
        default_f = next((f for f in folders if f["isDefault"]), folders[0] if folders else None)
        rt.config.default_music_dir = default_f["path"] if default_f else None
        save_config(rt.paths, rt.config)
        return {
            "ok": True,
            "folder": folder,
            "folders": folders,
            "downloadsDir": rt.config.effective_download_library_dir(),
        }

    @router.post("/api/cadence/library/folders/{folder_id}/default")
    async def cadence_library_set_default_folder(folder_id: int, request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        if not rt.library.set_default_folder(folder_id):
            raise HTTPException(status_code=404, detail="Folder not found")
        folders = rt.library.list_folders()
        default_f = next((f for f in folders if f["isDefault"]), folders[0] if folders else None)
        rt.config.default_music_dir = default_f["path"] if default_f else None
        save_config(rt.paths, rt.config)
        return {
            "ok": True,
            "folders": folders,
            "downloadsDir": rt.config.effective_download_library_dir(),
        }

    @router.delete("/api/cadence/library/folders/{folder_id}")
    async def cadence_library_remove_folder(folder_id: int, request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        if not rt.library.remove_folder(folder_id):
            raise HTTPException(status_code=404, detail="Folder not found")
        folders = rt.library.list_folders()
        rt.config.music_dirs = [f["path"] for f in folders]
        default_f = next((f for f in folders if f["isDefault"]), folders[0] if folders else None)
        rt.config.default_music_dir = default_f["path"] if default_f else None
        save_config(rt.paths, rt.config)
        return {
            "ok": True,
            "folders": folders,
            "downloadsDir": rt.config.effective_download_library_dir(),
        }

    @router.post("/api/cadence/library/scan")
    async def cadence_library_scan(request: Request) -> dict[str, Any]:
        rt = request.app.state.runtime
        if rt.scanner.scanning:
            return {"ok": True, "alreadyScanning": True, "stats": rt.library.stats()}
        counts = await asyncio.to_thread(rt.scanner.scan_all)
        return {"ok": True, **counts, "stats": rt.library.stats()}

    @router.post("/api/cadence/library/import-navidrome")
    async def cadence_library_import_navidrome(request: Request) -> dict[str, Any]:
        from cadence_gateway.library import import_from_navidrome

        rt = request.app.state.runtime
        binary = None
        try:
            binary = rt.navidrome_manager.find_binary()
        except Exception:
            binary = None
        nav_db = await asyncio.to_thread(nlocal.navidrome_db_path, binary)
        if nav_db is None or not nav_db.is_file():
            raise HTTPException(status_code=404, detail="Local navidrome.db not found")
        try:
            return await asyncio.to_thread(import_from_navidrome, nav_db, rt.library)
        except Exception as exc:
            logger.warning("Navidrome DB import failed: %s", exc)
            raise HTTPException(status_code=500, detail=f"Navidrome DB import failed: {exc}") from exc

    return router
