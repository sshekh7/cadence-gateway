"""Optional slskd binary discovery, 1-click GitHub bootstrap, config sync, and supervision."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import httpx

from cadence_gateway.config import GatewayConfig, RuntimePaths
from cadence_gateway.soulseek.client import SlskdClient
from cadence_gateway.store.atomic import atomic_write_bytes

logger = logging.getLogger(__name__)

_SLSKD_LATEST_RELEASE_API = "https://api.github.com/repos/slskd/slskd/releases/latest"


def _target_asset_tokens() -> tuple[str, ...]:
    machine = platform.machine().lower()
    is_arm = "arm" in machine or "aarch64" in machine
    if sys.platform == "win32":
        return ("win-arm64.zip",) if is_arm else ("win-x64.zip",)
    if sys.platform == "darwin":
        return ("osx-arm64.tar.gz", "osx-arm64.zip") if is_arm else ("osx-x64.tar.gz", "osx-x64.zip")
    return ("linux-arm64.tar.gz", "linux-arm64.zip") if is_arm else ("linux-x64.tar.gz", "linux-x64.zip")


def _safe_extract_zip(archive_bytes: bytes, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        for member in zf.infolist():
            target = (dest_resolved / member.filename).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise ValueError(f"Unsafe zip path: {member.filename}")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src:
                    atomic_write_bytes(target, src.read())


def _safe_extract_tar_gz(archive_bytes: bytes, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            target = (dest_resolved / member.name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise ValueError(f"Unsafe tar path: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                extracted = tf.extractfile(member)
                if extracted is not None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_bytes(target, extracted.read())


class SlskdProcessManager:
    """Detects external slskd, manages gateway-owned slskd, and handles 1-click install."""

    def __init__(self, paths: RuntimePaths, config: GatewayConfig, client: SlskdClient) -> None:
        self.paths = paths
        self.config = config
        self.client = client
        self._proc: subprocess.Popen[bytes] | None = None
        self._managed_by_gateway = False
        self._install_lock = asyncio.Lock()

    @property
    def managed_dir(self) -> Path:
        return self.paths.bin_dir / "slskd"

    @property
    def app_data_dir(self) -> Path:
        return self.paths.data_dir / "slskd_data"

    @property
    def config_yml_path(self) -> Path:
        return self.app_data_dir / "slskd.yml"

    def find_binary(self) -> Path | None:
        exe_name = "slskd.exe" if sys.platform == "win32" else "slskd"
        candidates: list[Path] = []
        if self.config.slskd.exe_path:
            candidates.append(Path(self.config.slskd.exe_path))
        candidates.append(self.managed_dir / exe_name)
        if sys.platform == "win32":
            local_app = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
            candidates.append(local_app / "Slskd" / "slskd.exe")
        for cand in candidates:
            if cand.is_file():
                return cand
        on_path = shutil.which(exe_name)
        return Path(on_path) if on_path else None

    def sync_config_yml(self, *, soulseek_password: str | None = None) -> Path:
        """Write clean slskd.yml pointing downloads to staging dir (never overwriting live Navidrome)."""
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        downloads = Path(self.config.slskd.downloads_dir)
        incomplete = downloads / "incomplete"
        downloads.mkdir(parents=True, exist_ok=True)
        incomplete.mkdir(parents=True, exist_ok=True)

        slsk_user = self.config.slskd.soulseek_username or ""
        slsk_pass = soulseek_password or os.environ.get("SLSKD_SOULSEEK_PASSWORD", "")

        lines = [
            "directories:",
            f"  downloads: '{downloads}'",
            f"  incomplete: '{incomplete}'",
            "web:",
            "  authentication:",
            "    disabled: false",
            f"    username: '{self.config.slskd.username}'",
            f"    password: '{self.config.slskd.password}'",
        ]
        if slsk_user:
            lines.extend(
                [
                    "soulseek:",
                    f"  username: '{slsk_user}'",
                    f"  password: '{slsk_pass}'",
                ]
            )
        content = ("\n".join(lines) + "\n").encode("utf-8")
        atomic_write_bytes(self.config_yml_path, content)
        return self.config_yml_path

    async def install_slskd(self, http_client: httpx.AsyncClient | None = None) -> Path:
        """Download and unpack the official slskd release binary into bin/slskd."""
        async with self._install_lock:
            existing = self.managed_dir / ("slskd.exe" if sys.platform == "win32" else "slskd")
            if existing.is_file():
                return existing

            client = http_client or httpx.AsyncClient(timeout=30.0, follow_redirects=True)
            close_client = http_client is None
            try:
                rel_res = await client.get(
                    _SLSKD_LATEST_RELEASE_API,
                    headers={"Accept": "application/vnd.github+json", "User-Agent": "CadenceGateway/1.0"},
                )
                rel_res.raise_for_status()
                assets = rel_res.json().get("assets") or []
                tokens = _target_asset_tokens()
                chosen = next(
                    (
                        a
                        for tok in tokens
                        for a in assets
                        if tok in str(a.get("name") or "").lower()
                    ),
                    None,
                )
                if not chosen or not chosen.get("browser_download_url"):
                    raise RuntimeError(f"No matching slskd release asset found for {tokens}")

                dl_res = await client.get(chosen["browser_download_url"])
                dl_res.raise_for_status()

                self.managed_dir.mkdir(parents=True, exist_ok=True)
                asset_name = str(chosen["name"]).lower()
                if asset_name.endswith(".zip"):
                    await asyncio.to_thread(_safe_extract_zip, dl_res.content, self.managed_dir)
                elif asset_name.endswith(".tar.gz"):
                    await asyncio.to_thread(_safe_extract_tar_gz, dl_res.content, self.managed_dir)
                else:
                    raise RuntimeError(f"Unsupported slskd archive format: {asset_name}")

                exe = self.find_binary()
                if exe is None:
                    raise RuntimeError("Extracted slskd archive did not contain executable binary")
                if sys.platform != "win32":
                    os.chmod(exe, 0o755)
                self.config.slskd.exe_path = str(exe)
                return exe
            finally:
                if close_client:
                    await client.aclose()

    async def start_process(self) -> dict[str, Any]:
        """Start slskd if not already reachable externally (never duplicates or steals external :5030)."""
        if await self.client.is_reachable():
            return {"started": False, "mode": "external" if not self._managed_by_gateway else "gateway_managed"}

        binary = self.find_binary()
        if binary is None:
            raise FileNotFoundError("slskd binary not found; install slskd first or configure exePath")

        self.sync_config_yml()
        cmd = [str(binary), "--app-dir", str(self.app_data_dir), "--config", str(self.config_yml_path)]
        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(binary.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
        self._managed_by_gateway = True

        # Wait briefly for slskd HTTP port to come online
        for _ in range(20):
            if await self.client.is_reachable():
                return {"started": True, "mode": "gateway_managed", "pid": self._proc.pid}
            if self._proc.poll() is not None:
                self._managed_by_gateway = False
                raise RuntimeError(f"slskd exited early with code {self._proc.returncode}")
            await asyncio.sleep(0.25)

        return {"started": True, "mode": "gateway_managed", "pid": self._proc.pid}

    async def stop_process(self) -> dict[str, Any]:
        """Stop ONLY gateway-managed slskd (leaves user-launched external slskd untouched)."""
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
        reachable = await self.client.is_reachable()
        if reachable:
            mode = "gateway_managed" if self._managed_by_gateway else "external"
        elif binary is not None:
            mode = "stopped"
        else:
            mode = "not_installed"

        return {
            "enabled": self.config.slskd.enabled,
            "url": self.config.slskd.url,
            "installed": binary is not None,
            "binaryPath": str(binary) if binary else None,
            "reachable": reachable,
            "mode": mode,
            "managedByGateway": self._managed_by_gateway,
            "downloadsDir": self.config.slskd.downloads_dir,
            "libraryDir": self.config.slskd.library_dir,
            "autoStart": self.config.slskd.auto_start,
        }
