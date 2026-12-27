"""Step 6 tests: Soulseek resolver/matcher, peer failover, mutagen ingestion, strict scoping, cache promotion."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import ID3
from mutagen.mp3 import MP3

from cadence_gateway.app import create_app
from cadence_gateway.config import GatewayConfig, RuntimePaths, SlskdConfig, save_config
from cadence_gateway.soulseek.client import SearchState, SlskdClient, TransferEntry
from cadence_gateway.soulseek.ingestor import LibraryIngestor, build_target_path
from cadence_gateway.soulseek.matcher import MatchCriteria, SoulseekFile, score_and_filter_results
from cadence_gateway.soulseek.resolver import SoulseekResolver
from cadence_gateway.soulseek.sanitizer import generate_query_tiers
from cadence_gateway.soulseek.watchdog import AcquisitionWatchdog
from cadence_gateway.store.metadata import AcquisitionQueueStore, MetadataStore
from cadence_gateway.subsonic.proxy import NavidromeProxy


def _make_minimal_mp3() -> bytes:
    """Build two valid MPEG1 Layer III 128kbps 44.1kHz frames so mutagen ID3 saves cleanly."""
    frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)
    return frame * 4


def _make_sf(
    *,
    id: str = "f1",
    username: str = "peer1",
    filename: str = "Artist/Album/01 - Song.flac",
    ext: str = "flac",
    size_bytes: int = 28_000_000,
    is_lossless: bool = True,
    bitrate: int | None = 900,
    length_seconds: int | None = 200,
    queue_length: int | None = 0,
) -> SoulseekFile:
    basename = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return SoulseekFile(
        id=id,
        username=username,
        filename=filename,
        basename=basename,
        extension=ext,
        size_bytes=size_bytes,
        size_mb=f"{size_bytes / (1024 * 1024):.1f}",
        is_lossless=is_lossless,
        bitrate=bitrate,
        length_seconds=length_seconds,
        queue_length=queue_length,
    )


def test_sanitizer_5_tier_collaboration_ordering() -> None:
    tiers = generate_query_tiers(
        artist="Drake, 21 Savage",
        title="Rich Flex (feat. Project Pat) (2022 Remastered)",
        album="Her Loss (Deluxe Edition)",
    )
    assert [t.tier for t in tiers] == [1, 2, 3, 4, 5]
    assert tiers[0].name == "Title + Collaborator"
    assert tiers[4].name == "Title Only"
    assert "Drake" in tiers[1].query
    assert "21 Savage" in tiers[1].query
    assert "Remastered" not in tiers[0].query
    assert "Project Pat" in tiers[0].query
    assert "Her Loss" in tiers[3].query


def test_matcher_compact_flac_beats_vinyl_rip_and_mp3_and_duration_guard() -> None:
    compact_flac = _make_sf(
        id="compact",
        username="good_flac",
        filename="Music/Daft Punk/Discovery/01 One More Time.flac",
        ext="flac",
        size_bytes=32 * 1024 * 1024,
        is_lossless=True,
        bitrate=950,
        length_seconds=320,
    )
    bloated_vinyl = _make_sf(
        id="vinyl",
        username="vinyl_ripper",
        filename="Music/Daft Punk/Discovery/01 One More Time.flac",
        ext="flac",
        size_bytes=85 * 1024 * 1024,
        is_lossless=True,
        bitrate=2800,
        length_seconds=320,
    )
    mp3_320 = _make_sf(
        id="mp3",
        username="mp3_peer",
        filename="Music/Daft Punk/Discovery/01 One More Time.mp3",
        ext="mp3",
        size_bytes=12 * 1024 * 1024,
        is_lossless=False,
        bitrate=320,
        length_seconds=320,
    )
    wrong_duration = _make_sf(
        id="wrong_dur",
        username="remix_peer",
        filename="Music/Daft Punk/Discovery/01 One More Time.flac",
        ext="flac",
        size_bytes=30 * 1024 * 1024,
        is_lossless=True,
        length_seconds=490,  # >25s delta -> rejected
    )

    criteria = MatchCriteria(
        artist="Daft Punk",
        title="One More Time",
        album="Discovery",
        duration_seconds=320,
    )
    ranked = score_and_filter_results(
        [bloated_vinyl, wrong_duration, mp3_320, compact_flac],
        criteria,
        tier=1,
    )
    ids = [r.file.id for r in ranked]
    assert "wrong_dur" not in ids
    assert ids[0] == "compact"
    assert ranked[0].score > ranked[1].score
    assert "mp3" in ids


@pytest.mark.asyncio
async def test_resolver_early_drop_at_zero_responses_and_put_finalize() -> None:
    calls: list[str] = []

    class FakeClient:
        def __init__(self) -> None:
            self.poll_n: dict[str, int] = {}
            self.next_id = 0
            self.finalized_ids: set[str] = set()

        async def start_search(self, query: str) -> str:
            self.next_id += 1
            sid = f"s-{self.next_id}"
            calls.append(f"start:{sid}:{query}")
            self.poll_n[sid] = 0
            return sid

        async def get_search_state(self, search_id: str, include_files: bool = False) -> SearchState:
            self.poll_n[search_id] += 1
            # Search 1 returns 0 responses so early_drop_poll=3 kicks in rapidly.
            if search_id == "s-1":
                return SearchState(search_id, "", False, 0, 0, [])
            # Search 2 holds peer files in buffer until finalize_search PUT flushes them.
            if search_id not in self.finalized_ids:
                return SearchState(search_id, "", False, 0, 1, [])
            return SearchState(
                search_id,
                "",
                True,
                1,
                1,
                [
                    _make_sf(
                        id="hit",
                        username="flac_peer",
                        filename="Daft Punk/Discovery/01 One More Time.flac",
                        length_seconds=320,
                    )
                ],
            )

        async def finalize_search(self, search_id: str) -> None:
            self.finalized_ids.add(search_id)
            calls.append(f"put:{search_id}")

        async def stop_search(self, search_id: str) -> None:
            calls.append(f"stop:{search_id}")

    resolver = SoulseekResolver(
        FakeClient(),  # type: ignore[arg-type]
        poll_interval_sec=0.005,
        early_drop_poll=3,
        finalize_poll=4,
        max_polls=8,
    )
    res = await resolver.resolve_track(
        artist="Daft Punk",
        title="One More Time",
        album="Discovery",
        duration_seconds=320,
    )
    assert res.tier_used == 2
    assert len(res.files) == 1
    assert res.files[0].id == "hit"
    assert "stop:s-1" in calls
    assert "put:s-2" in calls
    assert "stop:s-2" in calls


@pytest.mark.asyncio
async def test_watchdog_failover_partial_cleanup_mutagen_tagging_and_scan(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    library_dir = tmp_path / "library"
    incomplete_dir = downloads_dir / "incomplete"
    incomplete_dir.mkdir(parents=True)
    library_dir.mkdir(parents=True)

    # Plant partial leftover for failing candidate 1
    (incomplete_dir / "Track One.mp3.part").write_bytes(b"partial-junk")

    scans: list[str] = []

    class FakeProxy(NavidromeProxy):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:4534")

        async def query_json(self, path: str, *, params: Any = None) -> dict[str, Any] | None:
            scans.append(path)
            return {"subsonic-response": {"status": "ok"}}

    class FakeArtwork:
        async def get_cover_bytes(self, cover_id: str, *, size: int | None = None) -> tuple[bytes, str]:
            # Minimal JPEG header + EOI bytes
            return (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9", "image/jpeg")

    cfg = GatewayConfig(
        slskd=SlskdConfig(
            enabled=True,
            downloadsDir=str(downloads_dir),
            libraryDir=str(library_dir),
        )
    )
    paths = RuntimePaths(tmp_path / "data")
    metadata = MetadataStore(paths.metadata_file)
    track = {
        "id": "ext_dz_101",
        "title": "Track: One?",
        "artist": "Test/Artist",
        "album": "Test*Album",
        "track": 3,
        "year": 2024,
        "duration": 180,
        "coverArt": "ext_cov_55",
    }
    metadata.tracks["ext_dz_101"] = track
    metadata.starred["ext_dz_101"] = {**track, "starred": "2026-01-01T00:00:00Z"}

    qstore = AcquisitionQueueStore(paths.acquisition_queue_file)
    qstore.load()

    ingestor = LibraryIngestor(cfg, metadata, FakeProxy(), artwork=FakeArtwork())  # type: ignore[arg-type]
    ingestor.update_navidrome_auth({"u": "admin", "p": "pw", "v": "1.16.1", "c": "Cadence"})

    queued_calls: list[str] = []
    cancelled_calls: list[str] = []
    poll_counter = 0

    class FailoverSlskdClient:
        async def is_reachable(self) -> bool:
            return True

        async def queue_download(self, username: str, filename: str, size: int) -> None:
            queued_calls.append(username)
            if username == "good_peer":
                peer_dir = downloads_dir / "good_peer"
                peer_dir.mkdir(parents=True, exist_ok=True)
                (peer_dir / "Track One.mp3").write_bytes(_make_minimal_mp3())

        async def get_downloads(self) -> list[TransferEntry]:
            nonlocal poll_counter
            poll_counter += 1
            if "good_peer" not in queued_calls:
                return [
                    TransferEntry(
                        id="tx-bad",
                        username="bad_peer",
                        filename="Music\\Track One.mp3",
                        state="Completed, Errored",
                        size=5000,
                        bytes_transferred=100,
                        percent_complete=2.0,
                        average_speed=0.0,
                    )
                ]
            return [
                TransferEntry(
                    id="tx-good",
                    username="good_peer",
                    filename="Music\\Track One.mp3",
                    state="Completed, Succeeded",
                    size=len(_make_minimal_mp3()),
                    bytes_transferred=len(_make_minimal_mp3()),
                    percent_complete=100.0,
                    average_speed=50000.0,
                )
            ]

        async def cancel_download(self, username: str, transfer_id: str, *, remove: bool = True) -> None:
            cancelled_calls.append(f"{username}:{transfer_id}")

    class FakeResolver:
        async def resolve_track(self, **_: Any) -> Any:
            return type(
                "Res",
                (),
                {
                    "files": [
                        _make_sf(
                            id="cand1",
                            username="bad_peer",
                            filename="Music\\Track One.mp3",
                            ext="mp3",
                            size_bytes=5000,
                            is_lossless=False,
                        ),
                        _make_sf(
                            id="cand2",
                            username="good_peer",
                            filename="Music\\Track One.mp3",
                            ext="mp3",
                            size_bytes=len(_make_minimal_mp3()),
                            is_lossless=False,
                        ),
                    ]
                },
            )()

    watchdog = AcquisitionWatchdog(
        cfg,
        metadata,
        qstore,
        FailoverSlskdClient(),  # type: ignore[arg-type]
        ingestor,
        resolver=FakeResolver(),  # type: ignore[arg-type]
        poll_interval_sec=0.01,
        queue_timeout_sec=0.2,
        stall_timeout_sec=0.2,
    )

    await watchdog.enqueue_star("ext_dz_101")
    job = qstore.data["queued"][0]
    await watchdog._process_job(job)

    assert queued_calls == ["bad_peer", "good_peer"]
    assert "bad_peer:tx-bad" in cancelled_calls
    assert not (incomplete_dir / "Track One.mp3.part").exists()
    assert "ext_dz_101" in qstore.data["completedIds"]
    assert qstore.data["queued"] == []
    assert "/rest/startScan.view" in scans

    dest = build_target_path(library_dir, track, ".mp3")
    assert dest.is_file()
    id3 = ID3(dest)
    assert str(id3["TIT2"]) == "Track: One?"
    assert str(id3["TPE1"]) == "Test/Artist"
    assert str(id3["TALB"]) == "Test*Album"
    assert str(id3["TRCK"]) == "3"
    assert len(id3.getall("APIC")) == 1
    assert ingestor.find_existing_library_track(track) == dest


def test_strict_scoping_http_star_unstar_playlists_and_cache_promote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "gw_data"
    lib_dir = tmp_path / "lib"
    paths = RuntimePaths(data_dir)
    save_config(
        paths,
        GatewayConfig(
            slskd=SlskdConfig(enabled=False, libraryDir=str(lib_dir)),
            mdnsEnabled=False,
            starWhenSlskdDisabled="promote_cached",
        ),
    )

    # Avoid real outbound Navidrome HTTP calls in unit test.
    async def _fake_query_json(self: Any, path: str, *, params: Any = None) -> dict[str, Any]:
        if "getStarred2" in path:
            return {
                "subsonic-response": {
                    "status": "ok",
                    "starred2": {
                        "artist": [],
                        "album": [],
                        "song": [{"id": "loc_1", "title": "Local Song"}],
                    },
                }
            }
        return {"subsonic-response": {"status": "ok"}}

    async def _fake_query_raw(self: Any, path: str, *, params: Any = None) -> tuple[int, bytes, str]:
        return (200, b"{}", "application/json")

    monkeypatch.setattr(NavidromeProxy, "query_json", _fake_query_json)
    monkeypatch.setattr(NavidromeProxy, "query_raw", _fake_query_raw)

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks["ext_dz_500"] = {
            "id": "ext_dz_500",
            "title": "Cached Hit",
            "artist": "Cache Artist",
            "album": "Cache Album",
            "track": 1,
            "duration": 150,
        }
        rt.metadata.tracks["ext_dz_600"] = {
            "id": "ext_dz_600",
            "title": "Playlist Only",
            "artist": "List Artist",
            "album": "List Album",
            "track": 2,
            "duration": 190,
        }
        # Pre-seed audio_cache for ext_dz_500 so promote_cached puts it into library_dir
        paths.audio_cache_dir.mkdir(parents=True, exist_ok=True)
        (paths.audio_cache_dir / "ext_dz_500.mp3").write_bytes(_make_minimal_mp3())

        # 1) Starring while slskd.enabled=False succeeds and promotes cached song into library_dir
        r_star = client.get("/rest/star.view?id=ext_dz_500&u=admin&p=x&v=1.16.1&c=Cadence&f=json")
        assert r_star.status_code == 200
        assert r_star.json()["subsonic-response"]["status"] == "ok"

        # 2) getStarred2 merges local + virtual starred
        r_list = client.get("/rest/getStarred2.view?u=admin&p=x&v=1.16.1&c=Cadence&f=json")
        assert r_list.status_code == 200
        songs = r_list.json()["subsonic-response"]["starred2"]["song"]
        song_ids = {s["id"] for s in songs}
        assert {"loc_1", "ext_dz_500"}.issubset(song_ids)

        # 3) Enable slskd gating on runtime to verify star/unstar vs playlist scoping in queue
        rt.config.slskd.enabled = True

        # Star ext_dz_600 AND put it into a playlist -> unstarring MUST keep it in acquisition queue
        client.get("/rest/star.view?id=ext_dz_600&u=admin&p=x&v=1.16.1&c=Cadence&f=json")
        r_pl = client.get(
            "/rest/createPlaylist.view?name=RoadTrip&songId=ext_dz_600&u=admin&p=x&v=1.16.1&c=Cadence&f=json"
        )
        assert r_pl.status_code == 200
        pl_id = r_pl.json()["subsonic-response"]["playlist"]["id"]
        assert pl_id.startswith("ext_pl_")
        assert any(j["trackId"] == "ext_dz_600" for j in rt.acquisition_queue.data["queued"])

        # Unstar ext_dz_600 -> still wanted by RoadTrip playlist so job remains!
        client.get("/rest/unstar.view?id=ext_dz_600&u=admin&p=x&v=1.16.1&c=Cadence&f=json")
        assert "ext_dz_600" not in rt.metadata.starred
        assert any(j["trackId"] == "ext_dz_600" for j in rt.acquisition_queue.data["queued"])

        # Delete playlist -> now neither starred nor in playlist, so job is cancelled cleanly!
        r_del = client.get(f"/rest/deletePlaylist.view?id={pl_id}&u=admin&p=x&v=1.16.1&c=Cadence&f=json")
        assert r_del.status_code == 200
        assert not any(j["trackId"] == "ext_dz_600" for j in rt.acquisition_queue.data["queued"])

        # 4) Backfill sweeps starred items cleanly via HTTP API
        client.get("/rest/star.view?id=ext_dz_600&u=admin&p=x&v=1.16.1&c=Cadence&f=json")
        rt.acquisition_queue.data["queued"].clear()
        r_bf = client.post("/api/cadence/backfill")
        assert r_bf.status_code == 200
        assert r_bf.json()["enqueued"] == 1
        assert any(j["trackId"] == "ext_dz_600" for j in rt.acquisition_queue.data["queued"])

        # 5) /api/cadence/status reports soulseek addon block
        r_st = client.get("/api/cadence/status")
        assert r_st.status_code == 200
        assert "soulseek" in r_st.json()
        assert "watchdog" in r_st.json()["soulseek"]
        assert "mode" in r_st.json()["soulseek"]

        # Verify cache promotion wrote the tagged file into library_dir
        promoted_dest = build_target_path(lib_dir, rt.metadata.tracks["ext_dz_500"], ".mp3")
        import time

        deadline = time.monotonic() + 2.0
        while not promoted_dest.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert promoted_dest.is_file()
        promoted_id3 = ID3(promoted_dest)
        assert str(promoted_id3["TIT2"]) == "Cached Hit"
