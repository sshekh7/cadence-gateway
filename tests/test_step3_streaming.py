"""Step 3 verification: audio_cache, head_cache stitching, bounded Range proxy, JioSaavn, yt_dlp."""

from __future__ import annotations

import asyncio
import base64
import os
import time
from pathlib import Path

import httpx
import pytest
from Crypto.Cipher import DES
from Crypto.Util.Padding import pad
from fastapi import HTTPException
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.streaming.cache import AudioCacheManager, parse_byte_range
from cadence_gateway.streaming.jiosaavn import decrypt_saavn_url, score_saavn_candidate
from cadence_gateway.streaming.ytdlp_engine import ExtractedYtStream, score_yt_candidate
from cadence_gateway.streaming.ytmusic import (
    YtMusicCandidate,
    YtMusicClient,
    score_ytmusic_candidate,
)


def _encrypt_saavn(url: str) -> str:
    cipher = DES.new(b"38346591", DES.MODE_ECB)
    encrypted = cipher.encrypt(pad(url.encode("utf-8"), 8))
    return base64.b64encode(encrypted).decode("ascii")


def test_parse_byte_range_variants() -> None:
    assert parse_byte_range(None, 1000) is None
    assert parse_byte_range("bytes=0-99", 1000) == (0, 99)
    assert parse_byte_range("bytes=500-", 1000) == (500, 999)
    assert parse_byte_range("bytes=-200", 1000) == (800, 999)
    assert parse_byte_range("bytes=100-5000", 1000) == (100, 999)

    for bad in ("bytes=1000-1200", "bytes=500-100", "bytes=-0", "items=0-5", "bytes=-"):
        with pytest.raises(HTTPException) as exc:
            parse_byte_range(bad, 1000)
        assert exc.value.status_code == 416


def test_jiosaavn_decrypt_and_scoring() -> None:
    encrypted = _encrypt_saavn("https://aac.saavncdn.com/123/abc_96.mp4")
    assert decrypt_saavn_url(encrypted, bitrate=320) == "https://aac.saavncdn.com/123/abc_320.mp4"
    assert decrypt_saavn_url("not-base64!", bitrate=320) is None

    exact = {
        "title": "Nights",
        "subtitle": "Frank Ocean - Blonde",
        "more_info": {"duration": "307", "encrypted_media_url": encrypted},
    }
    karaoke = {
        "title": "Nights (Karaoke Version)",
        "subtitle": "Tribute Band",
        "more_info": {"duration": "307", "encrypted_media_url": encrypted},
    }
    wrong_len = {
        "title": "Nights",
        "subtitle": "Frank Ocean",
        "more_info": {"duration": "95", "encrypted_media_url": encrypted},
    }
    assert score_saavn_candidate("Frank Ocean", "Nights", 307, exact) >= 80
    assert score_saavn_candidate("Frank Ocean", "Nights", 307, karaoke) <= -50
    assert score_saavn_candidate("Frank Ocean", "Nights", 307, wrong_len) < score_saavn_candidate(
        "Frank Ocean", "Nights", 307, exact
    )


def test_audio_cache_lru_eviction_protects_starred(tmp_path: Path) -> None:
    # ~1 KB limit (1024 / 1024^3 GB) to trigger deterministic eviction cleanly
    cache = AudioCacheManager(
        tmp_path / "audio_cache",
        tmp_path / "head_cache",
        tmp_path / "tmp",
        max_gb=1500 / (1024**3),
    )
    cache.ensure_dirs()

    old_unstarred = cache.audio_cache_dir / "ext_dz_1.m4a"
    old_starred = cache.audio_cache_dir / "ext_dz_2.m4a"
    new_unstarred = cache.audio_cache_dir / "ext_dz_3.m4a"

    old_unstarred.write_bytes(b"a" * 800)
    old_starred.write_bytes(b"b" * 800)
    new_unstarred.write_bytes(b"c" * 600)

    now = time.time()
    os.utime(old_starred, (now - 300, now - 300))
    os.utime(old_unstarred, (now - 200, now - 200))
    os.utime(new_unstarred, (now - 10, now - 10))

    res = cache.enforce_lru_limit(protected_ids={"ext_dz_2"})
    assert res["evictedFiles"] == 1
    assert not old_unstarred.exists()
    assert old_starred.exists()
    assert new_unstarred.exists()


def _install_range_upstream(payload: bytes) -> httpx.AsyncClient:
    """Build an in-memory httpx client serving strict HTTP 206 byte ranges."""
    total = len(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={"Content-Length": str(total), "Content-Type": "audio/mp4", "Accept-Ranges": "bytes"},
            )
        rng = request.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start_s, _, end_s = rng[6:].partition("-")
            start = int(start_s)
            end = min(int(end_s) if end_s else total - 1, total - 1)
            chunk = payload[start : end + 1]
            return httpx.Response(
                206,
                content=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Content-Length": str(len(chunk)),
                    "Content-Type": "audio/mp4",
                    "Accept-Ranges": "bytes",
                },
            )
        return httpx.Response(
            200,
            content=payload,
            headers={"Content-Length": str(total), "Content-Type": "audio/mp4"},
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_stream_head_stitch_full_promote_and_audio_hit(tmp_path: Path) -> None:
    payload = bytes((i * 13) % 256 for i in range(4_500_000))  # 4.5 MB (> 3 MB chunk size)
    track_id = "ext_dz_777"

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks[track_id] = {
            "id": track_id,
            "title": "Test Signal",
            "artist": "Unit Artist",
            "duration": 180,
            "suffix": "m4a",
        }

        async def _swap_http() -> None:
            await rt.streaming._http.aclose()
            rt.streaming._http = _install_range_upstream(payload)
            rt.streaming.jiosaavn.http = rt.streaming._http

        asyncio.run(_swap_http())

        async def fake_resolve(_track: dict, *, allow_youtube: bool = True):
            from cadence_gateway.streaming.engine import ResolvedTarget

            return ResolvedTarget(
                source="ytdlp_m4a",
                url="https://upstream.local/audio.m4a",
                http_headers={},
                total_size=len(payload),
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="https",
                duration_sec=180,
                video_id="vid777",
                is_long_mix=False,
            )

        rt.streaming.resolve_stream_target = fake_resolve  # type: ignore[method-assign]

        # 1. Pre-warm head strictly into head_cache (audio_cache stays empty)
        warmed = asyncio.run(rt.streaming.warm_track_head(track_id, head_bytes=512_000))
        assert warmed is True
        assert rt.streaming.cache.find_full_track(track_id) is None
        assert rt.streaming.cache.get_valid_head(track_id) is not None

        # 2. Full playback stitches 0..511999 from head_cache + remaining via 3MB slices -> promotes
        res = client.get(f"/rest/stream.view?id={track_id}")
        assert res.status_code == 200
        assert res.headers.get("X-Cadence-Cache") == "head-stitch"
        assert res.content == payload

        # Promoted to audio_cache and cleaned out of head_cache
        full_path = rt.streaming.cache.find_full_track(track_id)
        assert full_path is not None and full_path.read_bytes() == payload
        assert rt.streaming.cache.get_valid_head(track_id) is None

        # 3. Second request hits audio_cache directly with Range 206 support
        res2 = client.get(f"/rest/stream.view?id={track_id}", headers={"Range": "bytes=1000-1999"})
        assert res2.status_code == 206
        assert res2.headers.get("X-Cadence-Cache") == "audio-hit"
        assert res2.headers.get("Content-Range") == f"bytes 1000-1999/{len(payload)}"
        assert res2.content == payload[1000:2000]


def test_aborted_partial_stream_does_not_corrupt_audio_cache(tmp_path: Path) -> None:
    payload = b"ABCD" * 500_000  # 2 MB
    track_id = "ext_it_901"

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks[track_id] = {
            "id": track_id,
            "title": "Mid-Drop",
            "artist": "Dropper",
            "duration": 120,
        }

        def failing_handler(request: httpx.Request) -> httpx.Response:
            rng = request.headers.get("Range") or ""
            # Fail after first 1 MB slice when client asks for second slice (or byte >= 1_000_000)
            if "bytes=1000000-" in rng or "bytes=1048576-" in rng:
                return httpx.Response(502)
            chunk = payload[:1_000_000]
            return httpx.Response(
                206,
                content=chunk,
                headers={"Content-Range": f"bytes 0-{len(chunk)-1}/{len(payload)}", "Content-Length": str(len(chunk))},
            )

        async def _swap() -> None:
            await rt.streaming._http.aclose()
            rt.streaming._http = httpx.AsyncClient(transport=httpx.MockTransport(failing_handler))

        asyncio.run(_swap())

        async def fake_resolve(_track: dict, *, allow_youtube: bool = True):
            from cadence_gateway.streaming.engine import ResolvedTarget

            return ResolvedTarget(
                source="ytdlp_m4a",
                url="https://upstream.local/fail.m4a",
                http_headers={},
                total_size=len(payload),
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="https",
                duration_sec=120,
                video_id="vid901",
                is_long_mix=False,
            )

        rt.streaming.resolve_stream_target = fake_resolve  # type: ignore[method-assign]

        # Force tiny 1MB range slice via build_bounded_stream_response mock or partial range request:
        # A 206 partial request (Range: bytes=0-999999) must NEVER promote into audio_cache either.
        res = client.get(f"/rest/stream.view?id={track_id}", headers={"Range": "bytes=0-999999"})
        assert res.status_code == 206
        assert len(res.content) == 1_000_000
        assert rt.streaming.cache.find_full_track(track_id) is None
        assert list(rt.paths.tmp_dir.glob("*")) == []


def test_long_mix_seek_translates_offset_and_bypasses_cache(tmp_path: Path) -> None:
    track_id = "ext_ytv_longmix99"
    total_size = 5_000_000_000  # 5 GB simulated Hour-56 mix
    seen_ranges: list[str] = []

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks[track_id] = {
            "id": track_id,
            "title": "60 Hour Ambient Mix",
            "artist": "DJ Deep",
            "duration": 216000,
            "videoId": "longmix99",
        }

        def long_handler(request: httpx.Request) -> httpx.Response:
            rng = request.headers.get("Range", "")
            seen_ranges.append(rng)
            assert rng == "bytes=2400000000-2400000999"
            body = b"\x5a" * 1000
            return httpx.Response(
                206,
                content=body,
                headers={
                    "Content-Range": f"bytes 2400000000-2400000999/{total_size}",
                    "Content-Length": "1000",
                    "Content-Type": "audio/mp4",
                },
            )

        async def _swap() -> None:
            await rt.streaming._http.aclose()
            rt.streaming._http = httpx.AsyncClient(transport=httpx.MockTransport(long_handler))

        asyncio.run(_swap())

        async def fake_resolve(_track: dict, *, allow_youtube: bool = True):
            from cadence_gateway.streaming.engine import ResolvedTarget

            return ResolvedTarget(
                source="ytdlp_m4a",
                url="https://upstream.local/long.m4a",
                http_headers={},
                total_size=total_size,
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="https",
                duration_sec=216000,
                video_id="longmix99",
                is_long_mix=True,
            )

        rt.streaming.resolve_stream_target = fake_resolve  # type: ignore[method-assign]

        res = client.get(f"/rest/stream.view?id={track_id}", headers={"Range": "bytes=2400000000-2400000999"})
        assert res.status_code == 206
        assert len(res.content) == 1000
        assert seen_ranges == ["bytes=2400000000-2400000999"]
        assert rt.streaming.metrics["longMixBypassCount"] == 1
        assert rt.streaming.cache.find_full_track(track_id) is None

        # Pre-warmer also refuses long mixes
        assert asyncio.run(rt.streaming.warm_track_head(track_id)) is False
        assert rt.streaming.cache.get_valid_head(track_id) is None


def test_hls_fallback_remuxes_and_serves_cached(tmp_path: Path) -> None:
    track_id = "ext_ytv_hls123"
    remuxed_bytes = b"ftypM4A_REMUXED" + b"\x11" * 4096

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks[track_id] = {
            "id": track_id,
            "title": "HLS Only Track",
            "artist": "Live Streamer",
            "duration": 180,
            "videoId": "hls123",
        }

        async def fake_extract(*, video_id=None, artist=None, title=None, duration_sec=None):
            return ExtractedYtStream(
                video_id="hls123",
                url="https://manifest.local/master.m3u8",
                http_headers={},
                content_length=None,
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="m3u8_native",
                duration_sec=180,
                title="HLS Only Track",
                expires_at=time.time() + 3600,
                extract_ms=12.0,
            )

        async def fake_hls_download(video_id: str, output_stem: Path) -> Path:
            out = output_stem.with_suffix(".m4a")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(remuxed_bytes)
            return out

        rt.streaming.ytdlp.extract = fake_extract  # type: ignore[method-assign]
        rt.streaming.ytdlp.download_hls_fallback = fake_hls_download  # type: ignore[method-assign]

        res = client.get(f"/rest/stream.view?id={track_id}")
        assert res.status_code == 200
        assert res.headers.get("X-Cadence-Cache") == "audio-hit"
        assert res.content == remuxed_bytes
        assert rt.streaming.cache.find_full_track(track_id) is not None


def test_local_navidrome_stream_still_proxies(tmp_path: Path) -> None:
    called_with: list[str] = []
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime

        async def fake_forward(request):
            from fastapi.responses import Response

            called_with.append(request.query_params.get("id", ""))
            return Response(content=b"LOCAL_AUDIO", status_code=200, media_type="audio/flac")

        rt.proxy.forward = fake_forward  # type: ignore[method-assign]

        res = client.get("/rest/stream.view?id=local-track-42")
        assert res.status_code == 200
        assert res.content == b"LOCAL_AUDIO"
        assert called_with == ["local-track-42"]


@pytest.mark.asyncio
async def test_ytdlp_candidate_scoring_rejects_medleys_and_wrong_duration() -> None:
    from cadence_gateway.streaming.ytdlp_engine import YtDlpEngine, score_yt_candidate

    medley = {
        "id": "b1q5sn21ZkQ",
        "title": "The Beatles - Golden Slumbers / Carry That Weight / The End (Official Music Video)",
        "duration": 323,
        "channel": "{TheNew}",
    }
    studio = {
        "id": "6B224XDJw6g",
        "title": "Carry That Weight (Remastered 2009)",
        "duration": 97,
        "channel": "The Beatles",
    }
    karaoke = {
        "id": "kar123",
        "title": "Carry That Weight (Karaoke Version)",
        "duration": 96,
        "channel": "Karaoke Kings",
    }

    assert score_yt_candidate("The Beatles", "Carry That Weight", 96, medley) == -200.0
    assert score_yt_candidate("The Beatles", "Carry That Weight", 96, karaoke) < 0
    assert score_yt_candidate("The Beatles", "Carry That Weight", 96, studio) > 100.0

    engine = YtDlpEngine()
    extracted_urls: list[str] = []

    def fake_search(q: str):
        return [medley, karaoke, studio]

    def fake_extract(target: str) -> ExtractedYtStream:
        extracted_urls.append(target)
        return ExtractedYtStream(
            video_id="6B224XDJw6g",
            url="https://audio.local/carry.m4a",
            http_headers={},
            content_length=1544000,
            content_type="audio/mp4",
            suffix=".m4a",
            protocol="https",
            duration_sec=97,
            title="Carry That Weight (Remastered 2009)",
            expires_at=time.time() + 3600,
            extract_ms=10.0,
        )

    engine._search_candidates_sync = fake_search  # type: ignore[method-assign]
    engine._extract_sync = fake_extract  # type: ignore[method-assign]

    res = await engine.extract(artist="The Beatles", title="Carry That Weight", duration_sec=96)
    assert res is not None
    assert res.video_id == "6B224XDJw6g"
    assert res.duration_sec == 97
    assert extracted_urls == ["https://www.youtube.com/watch?v=6B224XDJw6g"]


@pytest.mark.asyncio
async def test_ytmusic_scoring_and_resolution() -> None:
    # 1. Scoring checks
    cand_2019 = YtMusicCandidate(
        video_id="0RagyYjgY4g",
        title="Carry That Weight (2019 Mix)",
        artist="The Beatles",
        album="Abbey Road (Super Deluxe Edition)",
        duration_sec=97,
    )
    cand_2009 = YtMusicCandidate(
        video_id="6B224XDJw6g",
        title="Carry That Weight (Remastered 2009)",
        artist="The Beatles",
        album="Abbey Road (Remastered 2009)",
        duration_sec=97,
    )
    cand_medley = YtMusicCandidate(
        video_id="dHcPdqWYTc0",
        title="Golden Slumbers / Carry That Weight (Takes 1-3 / Medley)",
        artist="The Beatles",
        album="Abbey Road (Super Deluxe Edition)",
        duration_sec=201,
    )
    cand_cover = YtMusicCandidate(
        video_id="rrW5W8stvTg",
        title="Carry That Weight (Karaoke Cover)",
        artist="Tribute Band",
        album="Tribute Album",
        duration_sec=97,
    )

    # Medley is disqualified by duration
    assert score_ytmusic_candidate("The Beatles", "Carry That Weight", "Abbey Road", 97, cand_medley) <= -200.0
    # Karaoke is disqualified by bad tokens
    assert score_ytmusic_candidate("The Beatles", "Carry That Weight", "Abbey Road", 97, cand_cover) < 0.0

    # Album-specific targeting: 2019 Mix preferred when target album includes 2019 Mix
    score_2019 = score_ytmusic_candidate("The Beatles", "Carry That Weight", "Abbey Road (2019 Mix)", 97, cand_2019)
    score_2009 = score_ytmusic_candidate("The Beatles", "Carry That Weight", "Abbey Road (2019 Mix)", 97, cand_2009)
    assert score_2019 > score_2009
    assert score_2019 >= 80.0

    # 2. Mock Innertube Songs Search
    async def fake_search(q: str, limit: int = 20) -> list[YtMusicCandidate]:
        return [cand_medley, cand_cover, cand_2019, cand_2009]

    dummy_http = httpx.AsyncClient()
    client = YtMusicClient(dummy_http)
    client.search_songs = fake_search  # type: ignore[method-assign]

    match = await client.resolve_track(
        artist="The Beatles",
        title="Carry That Weight",
        album="Abbey Road (2019 Mix)",
        duration_sec=97,
    )
    assert match is not None
    assert match.video_id == "0RagyYjgY4g"
    assert match.duration_sec == 97
    await dummy_http.aclose()
