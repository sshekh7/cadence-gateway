"""Step 4 verification: Priority PrecacheScheduler (P0/P1, generation preemption, guards, HTTP hooks)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.config import GatewayConfig, RuntimePaths
from cadence_gateway.precache import PrecacheScheduler
from cadence_gateway.store.metadata import MetadataStore
from cadence_gateway.streaming import StreamEngine
from cadence_gateway.subsonic.playqueue import PlayQueueStore


def _make_runtime_components(tmp_path: Path, *, max_album: int = 15, yt_workers: int = 2):
    paths = RuntimePaths(tmp_path)
    paths.ensure_dirs()
    config = GatewayConfig()
    config.precache.max_album_tracks = max_album
    config.precache.yt_workers = yt_workers
    config.precache.queue_lookahead = 2

    metadata = MetadataStore(paths.metadata_file)
    play_queue = PlayQueueStore(paths.data_dir / "play_queue.json")
    streaming = StreamEngine(paths, config, metadata)
    scheduler = PrecacheScheduler(config, metadata, play_queue, streaming)
    return paths, config, metadata, play_queue, streaming, scheduler


@pytest.mark.asyncio
async def test_p0_queue_lookahead_preempts_slow_p1_album_heads(tmp_path: Path) -> None:
    paths, _, metadata, play_queue, streaming, scheduler = _make_runtime_components(tmp_path, yt_workers=2)
    order: list[tuple[str, str]] = []
    p1_gate = asyncio.Event()
    p1_started = asyncio.Event()
    p0_done = asyncio.Event()
    active_p1 = 0
    max_concurrent_p1 = 0

    for i in range(1, 10):
        tid = f"ext_dz_{i}"
        metadata.tracks[tid] = {"id": tid, "title": f"Track {i}", "duration": 180}

    async def fake_warm(track_id: str, *, head_bytes=None) -> bool:
        nonlocal active_p1, max_concurrent_p1
        active_p1 += 1
        max_concurrent_p1 = max(max_concurrent_p1, active_p1)
        order.append(("P1", track_id))
        p1_started.set()
        await p1_gate.wait()
        active_p1 -= 1
        return True

    async def fake_cache_full(track_id: str) -> Path:
        order.append(("P0", track_id))
        out = streaming.cache.audio_cache_dir / f"{track_id}.m4a"
        out.write_bytes(b"FULL_AUDIO")
        if sum(1 for tier, _ in order if tier == "P0") >= 2:
            p0_done.set()
        return out

    streaming.warm_track_head = fake_warm  # type: ignore[method-assign]
    streaming.cache_full_track = fake_cache_full  # type: ignore[method-assign]

    await scheduler.start()
    try:
        scheduler.on_browse_container("clientA", [f"ext_dz_{i}" for i in range(1, 7)])
        await asyncio.wait_for(p1_started.wait(), timeout=2.0)

        # While the 2 P1 workers are pinned inside p1_gate, play track 1 -> K+1/K+2 enqueue at P0
        queued = scheduler.on_track_play("ext_dz_1", client_key="clientA")
        assert queued == ["ext_dz_2", "ext_dz_3"]

        # P0 dedicated fast worker completes K+1 and K+2 BEFORE P1 is even released!
        await asyncio.wait_for(p0_done.wait(), timeout=2.0)
        assert [item for item in order if item[0] == "P0"] == [
            ("P0", "ext_dz_2"),
            ("P0", "ext_dz_3"),
        ]

        p1_gate.set()
        assert await scheduler.drain(timeout=3.0) is True
        assert max_concurrent_p1 <= 2
        assert scheduler.stats["p0Completed"] == 2
    finally:
        await scheduler.stop()
        await streaming.close()


@pytest.mark.asyncio
async def test_latest_screen_wins_cancels_stale_album_p1_jobs(tmp_path: Path) -> None:
    _, _, metadata, _, streaming, scheduler = _make_runtime_components(tmp_path, yt_workers=1)
    ran_tracks: list[str] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    for tid in [f"ext_dz_a{i}" for i in range(6)] + [f"ext_dz_b{i}" for i in range(3)]:
        metadata.tracks[tid] = {"id": tid, "title": tid, "duration": 180}

    async def fake_warm(track_id: str, *, head_bytes=None) -> bool:
        ran_tracks.append(track_id)
        if track_id == "ext_dz_a0":
            first_entered.set()
            await release_first.wait()
        return True

    streaming.warm_track_head = fake_warm  # type: ignore[method-assign]

    await scheduler.start()
    try:
        scheduler.schedule_album_heads([f"ext_dz_a{i}" for i in range(6)])
        await asyncio.wait_for(first_entered.wait(), timeout=2.0)

        # User immediately taps Album B while a0 is running and a1..a5 are still queued
        b_queued = scheduler.schedule_album_heads([f"ext_dz_b{i}" for i in range(3)])
        assert b_queued == ["ext_dz_b0", "ext_dz_b1", "ext_dz_b2"]
        assert scheduler.stats["skippedStaleAlbum"] >= 5

        release_first.set()
        assert await scheduler.drain(timeout=3.0) is True

        # a1..a5 must NEVER execute; all b0..b2 complete cleanly
        for stale_id in [f"ext_dz_a{i}" for i in range(1, 6)]:
            assert stale_id not in ran_tracks
        for fresh_id in ["ext_dz_b0", "ext_dz_b1", "ext_dz_b2"]:
            assert fresh_id in ran_tracks
    finally:
        await scheduler.stop()
        await streaming.close()


@pytest.mark.asyncio
async def test_precache_guards_long_mixes_local_tracks_and_youtube_cooldown(tmp_path: Path) -> None:
    _, _, metadata, _, streaming, scheduler = _make_runtime_components(tmp_path, max_album=4, yt_workers=2)
    warmed: list[str] = []

    metadata.tracks["ext_dz_long"] = {"id": "ext_dz_long", "title": "3 Hour Mix", "duration": 10800}
    metadata.tracks["ext_ytv_cool"] = {"id": "ext_ytv_cool", "title": "YT Song", "duration": 200}
    for i in range(1, 7):
        metadata.tracks[f"ext_dz_ok{i}"] = {"id": f"ext_dz_ok{i}", "title": f"OK {i}", "duration": 190}

    # Put yt_dlp in cooldown (simulated recent 429)
    streaming.ytdlp._cooldown_until = time.time() + 120

    async def fake_warm(track_id: str, *, head_bytes=None) -> bool:
        warmed.append(track_id)
        return True

    streaming.warm_track_head = fake_warm  # type: ignore[method-assign]

    await scheduler.start()
    try:
        # Batch 1: local track, long mix, cooldown YouTube track, then valid track (cap=4 slice)
        queued = scheduler.schedule_album_heads(
            ["local-track-1", "ext_dz_long", "ext_ytv_cool", "ext_dz_ok1"]
        )
        assert queued == ["ext_dz_ok1"]
        assert scheduler.stats["skippedLongMix"] == 1
        assert scheduler.stats["skippedCooldown"] == 1

        # Batch 2: 6 virtual tracks capped strictly to max_album_tracks=4
        queued2 = scheduler.schedule_album_heads([f"ext_dz_ok{i}" for i in range(1, 7)])
        assert queued2 == ["ext_dz_ok1", "ext_dz_ok2", "ext_dz_ok3", "ext_dz_ok4"]

        assert await scheduler.drain(timeout=3.0) is True
        assert "ext_dz_long" not in warmed
        assert "ext_ytv_cool" not in warmed
        assert "local-track-1" not in warmed
        assert len([x for x in warmed if x.startswith("ext_dz_ok")]) == 4
    finally:
        await scheduler.stop()
        await streaming.close()


def test_http_hooks_status_and_clear_endpoint(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        cached_calls: list[str] = []

        for tid in ("ext_dz_1", "ext_dz_2", "ext_dz_3"):
            rt.metadata.tracks[tid] = {"id": tid, "title": tid, "duration": 180}

        # Populate audio_cache for ext_dz_1 so stream.view returns cleanly without network
        rt.streaming.cache.audio_cache_dir.mkdir(parents=True, exist_ok=True)
        (rt.streaming.cache.audio_cache_dir / "ext_dz_1.m4a").write_bytes(b"TRACK_1_BYTES")

        # Populate a head_cache file to verify /api/cadence/precache/clear removes only head_cache
        rt.streaming.cache.write_head(
            "ext_dz_head",
            b"HEAD_BYTES",
            upstream_url="https://example.invalid/head.m4a",
            http_headers={},
            content_length=100000,
            content_type="audio/mp4",
            suffix=".m4a",
            source="jiosaavn_320k",
        )

        async def fake_cache_full(track_id: str) -> Path:
            cached_calls.append(track_id)
            out = rt.streaming.cache.audio_cache_dir / f"{track_id}.m4a"
            out.write_bytes(b"PRE_CACHED_FULL")
            return out

        rt.streaming.cache_full_track = fake_cache_full  # type: ignore[method-assign]

        # Save play queue with 3 tracks and play track 1 -> P0 schedules track 2 & 3
        save_res = client.get(
            "/rest/savePlayQueue.view?id=ext_dz_1&id=ext_dz_2&id=ext_dz_3&current=ext_dz_1&f=json"
        )
        assert save_res.status_code == 200

        # Wait briefly via drain on the app portal / test loop
        stream_res = client.get("/rest/stream.view?id=ext_dz_1")
        assert stream_res.status_code == 200
        assert stream_res.content == b"TRACK_1_BYTES"

        # Poll briefly until background worker finishes caching K+1/K+2
        for _ in range(40):
            if len(cached_calls) >= 2:
                break
            time.sleep(0.025)
        assert set(cached_calls) >= {"ext_dz_2", "ext_dz_3"}

        # Status includes live precache stats
        status_res = client.get("/api/cadence/status")
        assert status_res.status_code == 200
        precache_info = status_res.json()["precache"]
        assert precache_info["running"] is True
        assert precache_info["stats"]["p0Completed"] >= 2

        # Clear removes head_cache files while preserving verified full audio_cache
        clear_res = client.post("/api/cadence/precache/clear")
        assert clear_res.status_code == 200
        assert clear_res.json()["removedHeadFiles"] >= 2
        assert (rt.streaming.cache.audio_cache_dir / "ext_dz_1.m4a").is_file()
