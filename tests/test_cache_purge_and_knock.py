"""Unit and integration tests for secret knock cache purge, blacklisting, and Soulseek delayed acquisition."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.config import GatewayConfig, RuntimePaths, save_config
from cadence_gateway.soulseek.watchdog import AcquisitionWatchdog
from cadence_gateway.streaming.cache import AudioCacheManager
from cadence_gateway.streaming.ytmusic import YtMusicCandidate, score_ytmusic_candidate
from cadence_gateway.subsonic.routes_library import (
    KNOCK_MIN_INTERVAL_SEC,
    KNOCK_WINDOW_SEC,
    _star_knock_tracker,
    record_and_check_knock,
)


def test_secret_knock_toggle_detection() -> None:
    _star_knock_tracker.clear()
    tid = "ext_test_knock_1"

    # Step 1: Star
    assert record_and_check_knock(tid, True) is False

    # Step 2: Unstar after 150ms (> 120ms anti-flap)
    time.sleep(0.15)
    assert record_and_check_knock(tid, False) is False

    # Step 3: Star again after 150ms -> 3 alternating toggles within 5s -> True!
    time.sleep(0.15)
    assert record_and_check_knock(tid, True) is True

    # Tracker for this track should be cleared after firing
    assert tid not in _star_knock_tracker


def test_secret_knock_anti_flapping_and_duplicate_guard() -> None:
    _star_knock_tracker.clear()
    tid = "ext_test_knock_flap"

    # Duplicate star immediate retry
    assert record_and_check_knock(tid, True) is False
    assert record_and_check_knock(tid, True) is False  # Duplicate state ignored
    assert len(_star_knock_tracker[tid]) == 1

    # Rapid unstar < 120ms apart (e.g. 10ms)
    time.sleep(0.01)
    assert record_and_check_knock(tid, False) is False  # Ignored due to min interval
    assert len(_star_knock_tracker[tid]) == 1  # Still 1


def test_source_blacklisting_penalty() -> None:
    cand = YtMusicCandidate(
        video_id="bad_vid_123",
        title="Numb",
        artist="Linkin Park",
        album="Meteora",
        duration_sec=187,
    )
    score_clean = score_ytmusic_candidate(
        "Linkin Park", "Numb", "Meteora", 187, cand
    )
    score_banned = score_ytmusic_candidate(
        "Linkin Park",
        "Numb",
        "Meteora",
        187,
        cand,
        rejected_video_ids={"bad_vid_123"},
    )
    assert score_banned == -500.0
    assert score_banned < 0


def test_soulseek_watchdog_5min_delay(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    paths = RuntimePaths(data_dir)
    cfg = GatewayConfig(soulseekDelaySeconds=300, slskd={"enabled": True})
    save_config(paths, cfg)

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        watchdog = rt.watchdog

        now_ms = int(time.time() * 1000)
        # Add a track wanted
        rt.metadata.starred["ext_delayed_1"] = {"id": "ext_delayed_1"}
        watchdog.queue_store.data["queued"] = [
            {
                "trackId": "ext_delayed_1",
                "source": "star",
                "addedAt": now_ms,  # Just added
                "status": "pending",
            }
        ]

        # Should not be eligible immediately (< 300s)
        assert len(watchdog._pending_jobs()) == 0
        wait_time = watchdog._time_until_next_eligible_job()
        assert wait_time is not None
        assert 295.0 <= wait_time <= 300.0

        # Simulate 301 seconds passing
        watchdog.queue_store.data["queued"][0]["addedAt"] = now_ms - 301000
        assert len(watchdog._pending_jobs()) == 1
        assert watchdog._time_until_next_eligible_job() == 0.0


def test_cache_purge_web_api(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    paths = RuntimePaths(data_dir)
    save_config(paths, GatewayConfig(mdnsEnabled=False))

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        tid = "ext_am_purge_test"

        # Create dummy cached file in audio_cache
        safe_id = rt.streaming.cache.safe_track_id(tid)
        target_file = rt.streaming.cache.audio_cache_dir / f"{safe_id}.m4a"
        target_file.write_bytes(b"dummy audio data")
        assert rt.streaming.cache.find_full_track(tid) is not None

        # Call purge API
        res = client.post("/api/cadence/cache/purge", json={"trackId": tid})
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True
        assert data["trackId"] == tid
        assert data["purged"] is True

        # Cache file should be removed and find_full_track should return None
        assert rt.streaming.cache.find_full_track(tid) is None


def test_windows_file_lock_purge_handling(tmp_path: Path) -> None:
    cache = AudioCacheManager(
        audio_cache_dir=tmp_path / "audio_cache",
        head_cache_dir=tmp_path / "head_cache",
        tmp_dir=tmp_path / "tmp",
    )
    cache.ensure_dirs()
    tid = "ext_locked_track"
    safe_id = cache.safe_track_id(tid)
    file_path = cache.audio_cache_dir / f"{safe_id}.m4a"
    file_path.write_bytes(b"active streaming audio")

    assert cache.find_full_track(tid) == file_path

    # Simulate an open Windows file handle that locks the file
    with open(file_path, "rb") as active_handle:
        # Calling purge_track should handle lock gracefully without throwing
        cache.purge_track(tid)
        # Even if locked on disk, find_full_track MUST NOT serve it!
        assert cache.find_full_track(tid) is None

    # After active_handle closes, cleanup_pending_deletes clears stale files
    cleaned = cache.cleanup_pending_deletes()
    assert cache.find_full_track(tid) is None


def test_subsonic_secret_knock_flow(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    paths = RuntimePaths(data_dir)
    save_config(paths, GatewayConfig(mdnsEnabled=False))

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.auth.verify_subsonic_params = AsyncMock(return_value=(True, "u"))  # type: ignore[method-assign]
        tid = "ext_knock_flow"
        rt.metadata.tracks[tid] = {
            "id": tid,
            "title": "Knock Song",
            "artist": "Knock Artist",
            "videoId": "bad_vid_knock",
        }

        # Step 1: Star
        r1 = client.get(f"/rest/star.view?u=u&p=p&v=1.16.1&c=c&f=json&id={tid}")
        assert r1.status_code == 200
        assert tid in rt.metadata.get_user_starred("u")

        # Step 2: Unstar after 150ms
        time.sleep(0.15)
        r2 = client.get(f"/rest/unstar.view?u=u&p=p&v=1.16.1&c=c&f=json&id={tid}")
        assert r2.status_code == 200
        assert tid not in rt.metadata.get_user_starred("u")

        # Step 3: Star again after 150ms -> triggers secret knock!
        time.sleep(0.15)
        with patch.object(rt.streaming, "purge_track_and_re_resolve", new=AsyncMock()) as mock_purge:
            r3 = client.get(f"/rest/star.view?u=u&p=p&v=1.16.1&c=c&f=json&id={tid}")
            assert r3.status_code == 200
            assert tid in rt.metadata.get_user_starred("u")
            # Purge and re-resolve was triggered!
            mock_purge.assert_called_once_with(tid)

