"""Subsonic stream.view and download.view router."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from pathlib import Path
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from cadence_gateway.streaming.cache import MIME_BY_EXT, serve_cached_file
from cadence_gateway.subsonic.routes_system import extract_subsonic_params

_TRANSCODE_ARGS: dict[str, tuple[str, list[str], str]] = {
    "mp3": ("mp3", ["-c:a", "libmp3lame"], "audio/mpeg"),
    "aac": ("adts", ["-c:a", "aac"], "audio/aac"),
    "m4a": ("adts", ["-c:a", "aac"], "audio/aac"),
    "opus": ("ogg", ["-c:a", "libopus"], "audio/ogg; codecs=opus"),
    "ogg": ("ogg", ["-c:a", "libvorbis"], "audio/ogg"),
}


async def _transcode_stream(
    ffmpeg_bin: str,
    file_path: Path,
    fmt: str,
    max_bitrate: int,
) -> StreamingResponse:
    muxer, codec_args, mime = _TRANSCODE_ARGS.get(fmt, ("mp3", ["-c:a", "libmp3lame"], "audio/mpeg"))
    br = max(64, min(max_bitrate or 192, 320))
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-i",
        str(file_path),
        "-vn",
        *codec_args,
        "-b:a",
        f"{br}k",
        "-f",
        muxer,
        "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def _iter() -> AsyncIterator[bytes]:
        assert proc.stdout is not None
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()

    return StreamingResponse(
        _iter(),
        status_code=200,
        media_type=mime,
        headers={"Access-Control-Allow-Origin": "*", "X-Cadence-Transcode": fmt},
    )


def build_stream_router() -> APIRouter:
    """Create APIRouter intercepting virtual ext_* and native local stream/download requests."""
    router = APIRouter()

    @router.api_route("/rest/stream", methods=["GET", "HEAD"])
    @router.api_route("/rest/stream.view", methods=["GET", "HEAD"])
    @router.api_route("/rest/download", methods=["GET", "HEAD"])
    @router.api_route("/rest/download.view", methods=["GET", "HEAD"])
    async def stream_or_download(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        track_id = params.get("id") or ""
        is_download = request.url.path.endswith(("download", "download.view"))

        if track_id and request.method == "GET" and not is_download:
            rt.precache.on_track_play(
                track_id,
                username=params.get("u") or "admin",
                client_key=params.get("c"),
            )

        if track_id.startswith(("ext_dz_", "ext_it_", "ext_ytv_")):
            return await rt.streaming.handle_stream(request, track_id)

        if rt.config.library_mode == "native":
            tr = rt.library.get_track(track_id) if track_id else None
            if not tr or not tr.get("abs_path"):
                raise HTTPException(status_code=404, detail="Track not found")
            file_path = Path(str(tr["abs_path"]))
            if not file_path.is_file():
                raise HTTPException(status_code=404, detail="Audio file missing on disk")

            mime = MIME_BY_EXT.get(file_path.suffix.lower(), "application/octet-stream")
            if request.method == "HEAD":
                return Response(
                    status_code=200,
                    media_type=mime,
                    headers={
                        "Accept-Ranges": "bytes",
                        "Content-Length": str(file_path.stat().st_size),
                        "Access-Control-Allow-Origin": "*",
                    },
                )

            req_fmt = (params.get("format") or "").strip().lower()
            try:
                max_br = int(params.get("maxBitRate") or 0)
            except ValueError:
                max_br = 0
            cur_suffix = str(tr.get("suffix") or file_path.suffix.lstrip(".")).lower()
            cur_br = int(tr.get("bit_rate") or 0)

            needs_transcode = (
                not is_download
                and ((req_fmt and req_fmt not in ("raw", cur_suffix)) or (max_br > 0 and (cur_br == 0 or max_br < cur_br)))
            )
            if needs_transcode:
                ffmpeg_bin = shutil.which("ffmpeg")
                if ffmpeg_bin:
                    target_fmt = req_fmt if req_fmt in _TRANSCODE_ARGS else "mp3"
                    return await _transcode_stream(ffmpeg_bin, file_path, target_fmt, max_br)

            resp = serve_cached_file(request, file_path, content_type=mime)
            if is_download:
                resp.headers["Content-Disposition"] = f'attachment; filename="{file_path.name}"'
            return resp

        return await rt.proxy.forward(request)

    return router
