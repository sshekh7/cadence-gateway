"""Cross-platform configuration management compatible with legacy cadence.json."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from cadence_gateway.store.atomic import atomic_write_json, read_json_safe


def get_default_data_dir() -> Path:
    """Resolve persistent data directory across Windows, macOS, and Linux."""
    env_override = os.environ.get("CADENCE_DATA_DIR")
    if env_override:
        return Path(env_override).expanduser().resolve()

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "cadence-gateway"

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "cadence-gateway"

    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    return base / "cadence-gateway"


def _detect_default_binary(name: str, extra_candidates: list[Path] | None = None) -> str | None:
    """Locate an executable on PATH or known local Windows/POSIX paths."""
    found = shutil.which(name)
    if found:
        return found

    for candidate in extra_candidates or []:
        if candidate.is_file():
            return str(candidate)
    return None


class SlskdConfig(BaseModel):
    """Optional Soulseek (slskd) add-on configuration."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    enabled: bool = False
    url: str = "http://127.0.0.1:5030"
    username: str = "slskd"
    password: str = "slskd"
    downloads_dir: str = Field(default="D:\\Cadence", alias="downloadsDir")
    library_dir: str = Field(default="D:\\Cadence\\Library", alias="libraryDir")
    auto_start: bool = Field(default=False, alias="autoStart")
    exe_path: str | None = Field(default=None, alias="exePath")
    soulseek_username: str | None = Field(default=None, alias="soulseekUsername")


class PrecacheConfig(BaseModel):
    """Tuning controls for album head pre-warming and queue lookahead."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    head_bytes: int = Field(default=512 * 1024, alias="headBytes")
    max_album_tracks: int = Field(default=15, alias="maxAlbumTracks")
    yt_workers: int = Field(default=2, alias="ytWorkers")
    queue_lookahead: int = Field(default=2, alias="queueLookahead")
    long_track_max_seconds: int = Field(default=1500, alias="longTrackMaxSeconds")
    long_track_max_mb: int = Field(default=100, alias="longTrackMaxMb")


class FeedConfig(BaseModel):
    """Catalog and home feed blending toggles."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    blend_cloud_albums: bool = Field(default=True, alias="blendCloudAlbums")


class NavidromeConfig(BaseModel):
    """Optional Navidrome binary discovery and supervision settings."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    auto_start: bool = Field(default=False, alias="autoStart")
    exe_path: str | None = Field(default=None, alias="exePath")
    config_path: str | None = Field(default=None, alias="configPath")


class GatewayConfig(BaseModel):
    """Top-level configuration matching %APPDATA%/cadence-gateway/cadence.json."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    listen_host: str = Field(default="0.0.0.0", alias="listenHost")
    listen_port: int = Field(default=4533, alias="listenPort")
    navidrome_url: str = Field(default="http://127.0.0.1:4534", alias="navidromeUrl")
    cache_max_gb: float = Field(default=25.0, alias="cacheMaxGb")
    primary_tiers: list[str] = Field(
        default_factory=lambda: ["jiosaavn_320k", "ytdlp_m4a"],
        alias="primaryTiers",
    )
    slskd: SlskdConfig = Field(default_factory=SlskdConfig)
    precache: PrecacheConfig = Field(default_factory=PrecacheConfig)
    feed: FeedConfig = Field(default_factory=FeedConfig)
    navidrome: NavidromeConfig = Field(default_factory=NavidromeConfig)
    library_mode: Literal["navidrome", "native"] = Field(default="navidrome", alias="libraryMode")
    music_dirs: list[str] = Field(default_factory=list, alias="musicDirs")
    default_music_dir: str | None = Field(default=None, alias="defaultMusicDir")
    metadata_ttl_days: int = Field(default=30, alias="metadataTtlDays")
    mdns_enabled: bool = Field(default=True, alias="mdnsEnabled")
    search_debounce_ms: int = Field(default=350, alias="searchDebounceMs")
    soulseek_delay_seconds: int = Field(default=300, alias="soulseekDelaySeconds")
    star_when_slskd_disabled: Literal["virtual_only", "promote_cached"] = Field(
        default="virtual_only",
        alias="starWhenSlskdDisabled",
    )

    def effective_download_library_dir(self) -> str | None:
        """Return explicit slskd.library_dir, or '<default_music_dir>/Cadence Downloads'."""
        explicit = (self.slskd.library_dir or "").strip()
        if explicit:
            return explicit
        base = (self.default_music_dir or "").strip() or (self.music_dirs[0].strip() if self.music_dirs else "")
        if base:
            return str(Path(base) / "Cadence Downloads")
        return None


class RuntimePaths:
    """Resolved runtime filesystem layout under the active data directory."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = (data_dir or get_default_data_dir()).expanduser().resolve()
        self.config_file = self.data_dir / "cadence.json"
        self.metadata_file = self.data_dir / "virtual_metadata.json"
        self.acquisition_queue_file = self.data_dir / "acquisition_queue.json"
        self.library_db = self.data_dir / "library.db"
        self.cookies_file = self.data_dir / "cookies.txt"

        self.audio_cache_dir = self.data_dir / "audio_cache"
        self.head_cache_dir = self.data_dir / "head_cache"
        self.image_cache_dir = self.data_dir / "image_cache"
        self.bin_dir = self.data_dir / "bin"
        self.tmp_dir = self.data_dir / "tmp"

    def ensure_dirs(self) -> None:
        """Create required cache and runtime directories if absent."""
        for folder in (
            self.data_dir,
            self.audio_cache_dir,
            self.head_cache_dir,
            self.image_cache_dir,
            self.bin_dir,
            self.tmp_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)


def load_config(paths: RuntimePaths) -> GatewayConfig:
    """Load cadence.json if present, preserving existing fields and applying defaults."""
    paths.ensure_dirs()
    raw, _ = read_json_safe(paths.config_file, dict)
    config = GatewayConfig.model_validate(raw)

    # Populate helpful local binary hints in-memory without mutating existing file unnecessarily.
    if not config.navidrome.exe_path:
        config.navidrome.exe_path = _detect_default_binary(
            "navidrome.exe" if sys.platform == "win32" else "navidrome",
            [
                paths.bin_dir / ("navidrome.exe" if sys.platform == "win32" else "navidrome"),
                Path.home() / "navidrome" / ("navidrome.exe" if sys.platform == "win32" else "navidrome"),
            ],
        )

    if not config.slskd.exe_path and sys.platform == "win32":
        local_appdata = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        config.slskd.exe_path = _detect_default_binary(
            "slskd.exe",
            [
                paths.bin_dir / "slskd" / "slskd.exe",
                local_appdata / "Slskd" / "slskd.exe",
            ],
        )

    return config


def save_config(paths: RuntimePaths, config: GatewayConfig) -> None:
    """Persist configuration atomically using camelCase schema keys."""
    paths.ensure_dirs()
    payload = config.model_dump(by_alias=True, exclude_none=False)
    atomic_write_json(paths.config_file, payload, indent=2, create_backup=True)
