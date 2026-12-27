"""Regression tests for YouTube ~1.07 MiB 403 cliff, anonymous cookies, pre-commit checks, and HLS recovery."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.streaming.engine import ResolvedTarget
from cadence_gateway.streaming.ytdlp_engine import (
    YtDlpEngine,
    _pick_best_hls_audio_format,
    has_authenticated_youtube_cookies,
)


def _write_netscape_cookies(path: Path, entries: list[tuple[str, str, str, int]]) -> None:
    lines = ["# Netscape HTTP Cookie File"]
    for domain, name, value, expiry in entries:
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t{expiry}\t{name}\t{value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_has_authenticated_youtube_cookies_filters_anonymous_and_expired(tmp_path: Path) -> None:
    future = int(time.time()) + 86400 * 30
    past = int(time.time()) - 3600

    anon_file = tmp_path / "anon.txt"
    _write_netscape_cookies(
        anon_file,
        [
            (".youtube.com", "PREF", "f6=400", 0),
            (".youtube.com", "SOCS", "CAI", future),
            (".youtube.com", "VISITOR_INFO1_LIVE", "abc123", future),
            (".youtube.com", "__Secure-YNID", "xyz", future),
        ],
    )
    assert has_authenticated_youtube_cookies(anon_file) is False

    expired_file = tmp_path / "expired.txt"
    _write_netscape_cookies(
        expired_file,
        [(".youtube.com", "SID", "old-token", past)],
    )
    assert has_authenticated_youtube_cookies(expired_file) is False

    auth_file = tmp_path / "auth.txt"
    _write_netscape_cookies(
        auth_file,
        [(".youtube.com", "SID", "real-token", future)],
    )
    assert has_authenticated_youtube_cookies(auth_file) is True

    engine_anon = YtDlpEngine(anon_file)
    assert engine_anon.cookies_authenticated is False
    with engine_anon._cookiefile_copy(allow_cookies=True) as copied:
        assert copied is None

    engine_auth = YtDlpEngine(auth_file)
    assert engine_auth.cookies_authenticated is True
    original_bytes = auth_file.read_bytes()
    with engine_auth._cookiefile_copy(allow_cookies=True) as copied:
        assert copied is not None
        copied_path = Path(copied)
        assert copied_path != auth_file
        copied_path.write_text("mutated by yt-dlp", encoding="utf-8")
    assert not copied_path.exists()
    assert auth_file.read_bytes() == original_bytes


def test_pick_best_hls_audio_format_prefers_234_over_233_and_skips_video() -> None:
    info = {
        "formats": [
            {"format_id": "616", "protocol": "m3u8_native", "vcodec": "vp09", "acodec": "none", "url": "https://m/v.m3u8"},
            {"format_id": "233", "protocol": "m3u8_native", "vcodec": "none", "acodec": None, "url": "https://m/233.m3u8"},
            {"format_id": "234", "protocol": "m3u8_native", "vcodec": "none", "acodec": None, "url": "https://m/234.m3u8"},
        ]
    }
    chosen = _pick_best_hls_audio_format(info)
    assert chosen is not None
    assert chosen["format_id"] == "234"


def test_poisoned_legacy_head_cache_evicted_and_recovered_via_fresh_url(tmp_path: Path) -> None:
    payload = bytes((i * 7) % 256 for i in range(2_581_483))
    track_id = "ext_ytv_08frIHeh06I"
    bad_url = "https://rr7---test.googlevideo.com/videoplayback?bad=1"
    good_url = "https://rr7---test.googlevideo.com/videoplayback?good=1"

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks[track_id] = {
            "id": track_id,
            "title": "YEDA YUNG",
            "artist": "YUNG DSA",
            "duration": 159,
            "videoId": "08frIHeh06I",
        }
        # Legacy head_cache entry without tail_verified pointing at a URL that 403s past ~1.07 MiB.
        rt.streaming.cache.write_head(
            track_id,
            payload[:524_288],
            upstream_url=bad_url,
            http_headers={},
            content_length=len(payload),
            content_type="audio/mp4",
            suffix=".m4a",
            source="ytdlp_m4a",
            tail_verified=False,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            rng = request.headers.get("Range") or ""
            start, end = 0, len(payload) - 1
            if rng.startswith("bytes="):
                s_p, _, e_p = rng[6:].partition("-")
                start = int(s_p) if s_p else 0
                end = min(int(e_p) if e_p else len(payload) - 1, len(payload) - 1)
            if "bad=1" in str(request.url) and end > 1_072_000:
                return httpx.Response(403)
            chunk = payload[start : end + 1]
            return httpx.Response(
                206 if rng else 200,
                content=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                    "Content-Length": str(len(chunk)),
                    "Content-Type": "audio/mp4",
                },
            )

        async def _swap() -> None:
            await rt.streaming._http.aclose()
            rt.streaming._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        asyncio.run(_swap())

        async def fake_resolve(_track: dict, *, allow_youtube: bool = True) -> ResolvedTarget:
            return ResolvedTarget(
                source="ytdlp_m4a",
                url=good_url,
                http_headers={},
                total_size=len(payload),
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="https",
                duration_sec=159,
                video_id="08frIHeh06I",
                is_long_mix=False,
                tail_verified=True,
            )

        rt.streaming.resolve_stream_target = fake_resolve  # type: ignore[method-assign]

        # Exact failing Range from iOS report must return 206 with all 524,288 bytes (never 0 bytes / dropped).
        res = client.get(
            f"/rest/stream.view?id={track_id}",
            headers={"Range": "bytes=1032192-1556479"},
        )
        assert res.status_code == 206
        assert len(res.content) == 524_288
        assert res.content == payload[1_032_192:1_556_480]
        assert rt.streaming.cache.get_valid_head(track_id) is None


def test_hls_fallback_guards_representation_mismatch_and_serves_full_from_zero(tmp_path: Path) -> None:
    prog_size = 3_292_629
    hls_payload = b"HLS_REMUXED_M4A_" + b"\x22" * 2048
    track_id = "ext_ytv_6cCVuQJUxCI"

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks[track_id] = {
            "id": track_id,
            "title": "Mafia",
            "artist": "Bhartiya Radio",
            "duration": 203,
            "videoId": "6cCVuQJUxCI",
        }

        async def fake_resolve(_track: dict, *, allow_youtube: bool = True) -> ResolvedTarget:
            return ResolvedTarget(
                source="ytdlp_m4a",
                url="https://rr7---test.googlevideo.com/videoplayback?blocked=1",
                http_headers={},
                total_size=prog_size,
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="m3u8_fallback",
                duration_sec=203,
                video_id="6cCVuQJUxCI",
                is_long_mix=False,
                hls_url="https://manifest.test/234.m3u8",
                tail_verified=False,
            )

        async def fake_hls_fast(_client, _url, _hdrs, temp_stem: Path, **kwargs) -> Path:
            out = temp_stem.with_suffix(".m4a")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(hls_payload)
            return out

        rt.streaming.resolve_stream_target = fake_resolve  # type: ignore[method-assign]
        rt.streaming.ytdlp.download_hls_fast = fake_hls_fast  # type: ignore[method-assign]

        # 1. Mid-stream continuation without If-Range must NOT splice remuxed 234 bytes into 140 offsets.
        r_mid = client.get(
            f"/rest/stream.view?id={track_id}",
            headers={"Range": "bytes=1032192-1556479"},
        )
        assert r_mid.status_code == 502
        assert r_mid.headers.get("X-Cadence-Representation-Changed") == "1"
        assert r_mid.headers.get("X-Cadence-Cache") == "hls-warmed"

        # 2. Next request from byte 0 immediately hits the verified cached HLS M4A with strong ETag.
        r_full = client.get(f"/rest/stream.view?id={track_id}")
        assert r_full.status_code == 200
        assert r_full.headers.get("X-Cadence-Cache") == "audio-hit"
        assert r_full.headers.get("ETag")
        assert r_full.content == hls_payload

        # 3. Mismatched If-Range returns full 200 per RFC 9110 §13.1.5.
        r_mismatch = client.get(
            f"/rest/stream.view?id={track_id}",
            headers={"Range": "bytes=100-200", "If-Range": '"old-etag"'},
        )
        assert r_mismatch.status_code == 200
        assert r_mismatch.content == hls_payload

        # 4. HEAD returns headers only with matching Content-Length and ETag.
        r_head = client.head(f"/rest/stream.view?id={track_id}")
        assert r_head.status_code == 200
        assert r_head.headers.get("Content-Length") == str(len(hls_payload))
        assert r_head.headers.get("ETag") == r_full.headers.get("ETag")
        assert r_head.content == b""


def test_mid_stream_403_recovers_with_same_size_fresh_url(tmp_path: Path) -> None:
    payload = bytes((i * 11) % 256 for i in range(2_200_000))
    track_id = "ext_ytv_recover123"
    first_url = "https://rr7---test.googlevideo.com/videoplayback?gen=1"
    second_url = "https://rr7---test.googlevideo.com/videoplayback?gen=2"
    resolve_calls = 0

    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks[track_id] = {
            "id": track_id,
            "title": "Recoverable",
            "artist": "Test",
            "duration": 140,
            "videoId": "recover123",
        }
        rt.streaming.cache.write_head(
            track_id,
            payload[:524_288],
            upstream_url=first_url,
            http_headers={},
            content_length=len(payload),
            content_type="audio/mp4",
            suffix=".m4a",
            source="ytdlp_m4a",
            tail_verified=True,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            rng = request.headers.get("Range") or ""
            s_p, _, e_p = rng[6:].partition("-")
            start = int(s_p)
            end = min(int(e_p), len(payload) - 1)
            # First URL dies with 403 right after head_cache ends; fresh URL serves cleanly.
            if "gen=1" in str(request.url) and start >= 524_288:
                return httpx.Response(403)
            chunk = payload[start : end + 1]
            return httpx.Response(
                206,
                content=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                    "Content-Length": str(len(chunk)),
                    "Content-Type": "audio/mp4",
                },
            )

        async def _swap() -> None:
            await rt.streaming._http.aclose()
            rt.streaming._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        asyncio.run(_swap())

        async def fake_resolve(_track: dict, *, allow_youtube: bool = True) -> ResolvedTarget:
            nonlocal resolve_calls
            resolve_calls += 1
            return ResolvedTarget(
                source="ytdlp_m4a",
                url=second_url,
                http_headers={},
                total_size=len(payload),
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="https",
                duration_sec=140,
                video_id="recover123",
                is_long_mix=False,
                tail_verified=True,
            )

        rt.streaming.resolve_stream_target = fake_resolve  # type: ignore[method-assign]

        res = client.get(f"/rest/stream.view?id={track_id}")
        assert res.status_code == 200
        assert res.content == payload
        assert resolve_calls == 1
        assert rt.streaming.metrics["streamErrors"] == 1
        assert rt.streaming.cache.find_full_track(track_id) is not None


def test_serve_cached_file_etag_stable_across_utime(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks["ext_dz_etag"] = {
            "id": "ext_dz_etag",
            "title": "ETag Test",
            "artist": "Test",
            "duration": 60,
        }
        rt.streaming.cache.ensure_dirs()
        audio_file = rt.streaming.cache.audio_cache_dir / "ext_dz_etag.m4a"
        data = b"ETAG_TEST_" * 100
        audio_file.write_bytes(data)

        r1 = client.get("/rest/stream.view?id=ext_dz_etag", headers={"Range": "bytes=0-9"})
        etag1 = r1.headers.get("ETag")
        assert r1.status_code == 206 and etag1

        # Calling again triggers os.utime(); ETag must remain unchanged so If-Range succeeds.
        r2 = client.get(
            "/rest/stream.view?id=ext_dz_etag",
            headers={"Range": "bytes=10-19", "If-Range": etag1},
        )
        assert r2.status_code == 206
        assert r2.headers.get("ETag") == etag1
        assert r2.content == data[10:20]


@pytest.mark.asyncio
async def test_download_hls_fast_rejects_encrypted_or_init_map_playlists(tmp_path: Path) -> None:
    engine = YtDlpEngine()

    def enc_handler(request: httpx.Request) -> httpx.Response:
        if "enc.m3u8" in str(request.url):
            return httpx.Response(200, text="#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k\"\nseg0.ts\n")
        return httpx.Response(200, text="#EXTM3U\n#EXT-X-MAP:URI=\"init.mp4\"\nseg0.m4s\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(enc_handler)) as client:
        with pytest.raises(RuntimeError, match="encryption or init map"):
            await engine.download_hls_fast(client, "https://m.test/enc.m3u8", None, tmp_path / "a")
        with pytest.raises(RuntimeError, match="encryption or init map"):
            await engine.download_hls_fast(client, "https://m.test/map.m3u8", None, tmp_path / "b")


def test_handle_stream_pre_commit_403_never_returns_empty_206(tmp_path: Path) -> None:
    """When upstream rejects a Range request and no HLS fallback is possible, return real HTTP 502."""
    track_id = "ext_ytv_dead403"
    app = create_app(data_dir=tmp_path, enable_mdns=False)
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.metadata.tracks[track_id] = {
            "id": track_id,
            "title": "Dead Stream",
            "artist": "Test",
            "duration": 180,
            "videoId": "dead403",
        }

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(403)

        async def _swap() -> None:
            await rt.streaming._http.aclose()
            rt.streaming._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        asyncio.run(_swap())

        async def fake_resolve(_track: dict, *, allow_youtube: bool = True) -> ResolvedTarget:
            return ResolvedTarget(
                source="ytdlp_m4a",
                url="https://rr7---test.googlevideo.com/videoplayback?dead=1",
                http_headers={},
                total_size=2_500_000,
                content_type="audio/mp4",
                suffix=".m4a",
                protocol="https",
                duration_sec=180,
                video_id=None,  # No HLS fallback available
                is_long_mix=False,
                tail_verified=False,
            )

        rt.streaming.resolve_stream_target = fake_resolve  # type: ignore[method-assign]

        res = client.get(
            f"/rest/stream.view?id={track_id}",
            headers={"Range": "bytes=1032192-1556479"},
        )
        assert res.status_code == 502
        assert rt.streaming.metrics["streamErrors"] == 1
