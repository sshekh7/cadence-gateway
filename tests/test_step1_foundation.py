"""Unit and integration tests for Step 1 foundation: config, paths, atomic stores, and app boot."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from cadence_gateway.__main__ import main as cli_main
from cadence_gateway.app import create_app
from cadence_gateway.config import RuntimePaths, load_config, save_config
from cadence_gateway.store.atomic import atomic_write_json
from cadence_gateway.store.metadata import AcquisitionQueueStore, MetadataStore, resolve_genre_name


def test_runtime_paths_creates_strict_cache_dirs(tmp_path: Path) -> None:
    paths = RuntimePaths(tmp_path / "cadence-data")
    paths.ensure_dirs()

    assert paths.audio_cache_dir.is_dir()
    assert paths.head_cache_dir.is_dir()
    assert paths.audio_cache_dir != paths.head_cache_dir
    assert paths.image_cache_dir.is_dir()
    assert paths.bin_dir.is_dir()
    assert paths.tmp_dir.is_dir()


def test_legacy_cadence_json_round_trip_preserves_fields(tmp_path: Path) -> None:
    paths = RuntimePaths(tmp_path)
    paths.ensure_dirs()
    legacy_payload = {
        "cacheMaxGb": 25,
        "navidromeUrl": "http://127.0.0.1:4534",
        "listenPort": 4533,
        "listenHost": "0.0.0.0",
        "primaryTiers": ["jiosaavn_320k", "ytdlp_m4a"],
        "customLegacyField": "keep-me",
        "slskd": {
            "enabled": True,
            "url": "http://127.0.0.1:5030",
            "username": "slskd",
            "password": "secret",
            "downloadsDir": "D:\\Cadence",
            "libraryDir": "D:\\Cadence\\Library",
        },
    }
    paths.config_file.write_text(json.dumps(legacy_payload), encoding="utf-8")

    cfg = load_config(paths)
    assert cfg.cache_max_gb == 25.0
    assert cfg.navidrome_url == "http://127.0.0.1:4534"
    assert cfg.listen_port == 4533
    assert cfg.slskd.enabled is True
    assert cfg.slskd.library_dir == "D:\\Cadence\\Library"
    assert cfg.precache.head_bytes == 512 * 1024
    assert cfg.precache.max_album_tracks == 15
    assert cfg.precache.yt_workers == 2

    save_config(paths, cfg)
    saved = json.loads(paths.config_file.read_text(encoding="utf-8"))
    assert saved["customLegacyField"] == "keep-me"
    assert saved["slskd"]["libraryDir"] == "D:\\Cadence\\Library"


def test_metadata_store_sanitizes_genres_indexes_covers_and_recovers_backup(tmp_path: Path) -> None:
    meta_path = tmp_path / "virtual_metadata.json"
    initial = {
        "tracks": {
            "ext_dz_1": {
                "id": "ext_dz_1",
                "title": "Track One",
                "genre": 132,
                "coverArt": "ext_cov_1",
                "coverUrl": "https://example.com/1.jpg",
            }
        },
        "albums": {
            "ext_al_1": {
                "id": "ext_al_1",
                "name": "Album One",
                "genre": "152",
                "coverArt": "ext_cov_al_1",
                "coverUrl": "https://example.com/al1.jpg",
            }
        },
        "artists": {},
        "starred": {"ext_dz_1": 1700000000000},
        "playlists": {},
        "userPlaylistTracks": {"user_pl_1": ["ext_dz_1"]},
        "futureField": {"preserved": True},
    }

    # First write creates primary; second write creates .bak before replacing.
    atomic_write_json(meta_path, initial, create_backup=True)
    initial["tracks"]["ext_dz_1"]["title"] = "Track One Updated"
    atomic_write_json(meta_path, initial, create_backup=True)

    # Simulate crash corrupting the primary metadata file.
    meta_path.write_text("{corrupt-json", encoding="utf-8")

    store = MetadataStore(meta_path)
    store.load()

    assert store.recovered_from_backup is True
    assert store.tracks["ext_dz_1"]["genre"] == "Pop"
    assert store.albums["ext_al_1"]["genre"] == "Rock"
    assert store.cover_url_map["ext_cov_1"] == "https://example.com/1.jpg"
    assert store.cover_url_map["ext_al_1"] == "https://example.com/al1.jpg"
    assert store.user_playlist_tracks == {"user_pl_1": ["ext_dz_1"]}
    assert store.data["futureField"] == {"preserved": True}

    store.flush_sync(force=True)
    reloaded = json.loads(meta_path.read_text(encoding="utf-8"))
    assert reloaded["tracks"]["ext_dz_1"]["genre"] == "Pop"


def test_resolve_genre_name_handles_edge_inputs() -> None:
    assert resolve_genre_name(116) == "Rap/Hip Hop"
    assert resolve_genre_name("Electronic") == "Electronic"
    assert resolve_genre_name("", fallback="Music") == "Music"
    assert resolve_genre_name(999999, fallback="Pop") == "Pop"


def test_acquisition_queue_store_round_trip(tmp_path: Path) -> None:
    q_path = tmp_path / "acquisition_queue.json"
    q_path.write_text(json.dumps({"queued": ["ext_dz_2"], "completedIds": ["ext_dz_1"]}), encoding="utf-8")
    store = AcquisitionQueueStore(q_path)
    store.load()
    assert store.data["queued"] == ["ext_dz_2"]
    assert store.data["completedIds"] == ["ext_dz_1"]


def test_fastapi_health_and_cli_check(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["type"] == "cadence-backend"
        assert body["serverVersion"] == "1.0.0"

    assert cli_main(["--data-dir", str(tmp_path), "--check"]) == 0
