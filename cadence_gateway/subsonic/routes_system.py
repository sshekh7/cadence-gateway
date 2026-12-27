"""OpenSubsonic system routes (ping, extensions, playQueue, scrobble, Navidrome passthrough)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request, Response

from cadence_gateway.library import subsonic_queries as lq
from cadence_gateway.store.metadata import MetadataStore
from cadence_gateway.subsonic.playqueue import PlayQueueStore
from cadence_gateway.subsonic.proxy import NavidromeProxy
from cadence_gateway.subsonic.responses import rewrite_identity_in_response, subsonic_response
from cadence_gateway.taste.warmer import resolve_seed_metadata, warm_track_context_and_autoplay

LOCAL_META_RESOLVE_TIMEOUT_SEC = 0.4


async def _resolve_local_track_meta(
    rt: Any,
    track_id: str,
    existing_meta: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Fast-skip metadata gap fix.

    For local Navidrome tracks whose taste.db row is missing or has a blank title
    (fast-skipped tracks never carry catalog metadata through scrobble), resolve full
    metadata from Navidrome with a short timeout and memoize it so repeated plays
    never re-query. Returns the resolved metadata dict, or None when nothing new
    could be resolved.
    """
    if isinstance(existing_meta, dict) and existing_meta.get("title"):
        return None

    cached = rt.local_meta_cache.get(track_id)
    if isinstance(cached, dict) and cached:
        return cached

    stat = rt.taste.get_track_stat(track_id)
    if stat is not None and str(stat.get("title") or ""):
        return None

    try:
        resolved = await asyncio.wait_for(
            resolve_seed_metadata(rt, track_id),
            timeout=LOCAL_META_RESOLVE_TIMEOUT_SEC,
        )
    except Exception:
        return None

    if isinstance(resolved, dict) and resolved.get("title"):
        rt.local_meta_cache[track_id] = resolved
        return resolved
    return None


async def extract_subsonic_params(request: Request) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Extract query and POST form parameters into flat dict + raw multi-value pairs."""
    pairs: list[tuple[str, str]] = list(request.query_params.multi_items())
    flat: dict[str, str] = {k: v for k, v in pairs}

    if request.method == "POST":
        content_type = (request.headers.get("content-type") or "").lower()
        if "application/x-www-form-urlencoded" in content_type:
            raw_body = (await request.body()).decode("utf-8", errors="ignore")
            for k, vals in parse_qs(raw_body, keep_blank_values=True).items():
                for v in vals:
                    pairs.append((k, v))
                    flat[k] = v

    return flat, pairs


def _collect_param_list(pairs: list[tuple[str, str]], key: str) -> list[str]:
    values: list[str] = []
    for k, v in pairs:
        if k == key and v:
            values.extend(part.strip() for part in v.split(",") if part.strip())
    return values


async def _resolve_queue_entries(
    track_ids: list[str],
    metadata: MetadataStore,
    proxy: NavidromeProxy,
    auth_params: dict[str, str],
    library: Any = None,
    native_mode: bool = False,
) -> list[dict[str, Any]]:
    """Resolve virtual ext_* and local Navidrome/LibraryStore song objects for getPlayQueue."""
    entries: list[dict[str, Any] | None] = [None] * len(track_ids)
    local_indices: list[tuple[int, str]] = []

    for idx, tid in enumerate(track_ids):
        if tid in metadata.tracks:
            entries[idx] = metadata.tracks[tid]
        elif native_mode and library is not None and not tid.startswith("ext_"):
            tr = library.get_track(tid)
            if tr is not None:
                entries[idx] = lq.track_to_subsonic(tr)
        elif not tid.startswith("ext_"):
            local_indices.append((idx, tid))

    if local_indices:
        base_auth = {
            k: auth_params[k]
            for k in ("u", "p", "t", "s", "v", "c")
            if k in auth_params
        }

        async def fetch_local(idx: int, tid: str) -> None:
            res = await proxy.query_json(
                "/rest/getSong.view",
                params={**base_auth, "id": tid, "f": "json"},
            )
            song = (res or {}).get("subsonic-response", {}).get("song")
            if isinstance(song, dict):
                entries[idx] = song

        await asyncio.gather(*(fetch_local(i, tid) for i, tid in local_indices))

    return [item for item in entries if item is not None]


def build_system_router() -> APIRouter:
    """Create APIRouter handling Subsonic system endpoints and Navidrome fallback."""
    router = APIRouter()

    @router.api_route("/rest/ping", methods=["GET", "POST"])
    @router.api_route("/rest/ping.view", methods=["GET", "POST"])
    async def ping(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        fmt = params.get("f")
        callback = params.get("callback")

        # Unauthenticated LAN/Bonjour server-type probe expects Subsonic error 10 + Cadence identity.
        if not params.get("u"):
            return subsonic_response(
                fmt=fmt,
                callback=callback,
                status="failed",
                error={"code": 10, "message": "Required parameter is missing"},
            )

        if rt.config.library_mode == "native":
            return subsonic_response({}, fmt=fmt, callback=callback)

        raw = await rt.proxy.query_raw("/rest/ping.view", params=pairs)
        if raw is not None:
            rewritten = rewrite_identity_in_response(raw[1], fmt=fmt, callback=callback, status_code=raw[0])
            if rewritten is not None:
                return rewritten

        return subsonic_response(
            fmt=fmt,
            callback=callback,
            status="failed",
            error={"code": 0, "message": "Navidrome upstream unavailable"},
        )

    @router.api_route("/rest/getUser", methods=["GET", "POST"])
    @router.api_route("/rest/getUser.view", methods=["GET", "POST"])
    async def get_user(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        target = (params.get("username") or params.get("u") or "admin").strip().lower() or "admin"
        row = rt.library.get_user(target)
        is_admin = bool(row["is_admin"]) if row else (target == "admin")
        folders = [f["id"] for f in rt.library.list_folders()] or [1]
        return subsonic_response(
            {
                "user": {
                    "username": target,
                    "scrobblingEnabled": True,
                    "adminRole": is_admin,
                    "settingsRole": is_admin,
                    "downloadRole": True,
                    "uploadRole": False,
                    "playlistRole": True,
                    "coverArtRole": True,
                    "commentRole": False,
                    "podcastRole": False,
                    "streamRole": True,
                    "jukeboxRole": False,
                    "shareRole": False,
                    "videoConversionRole": False,
                    "folder": folders,
                }
            },
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getOpenSubsonicExtensions", methods=["GET", "POST"])
    @router.api_route("/rest/getOpenSubsonicExtensions.view", methods=["GET", "POST"])
    async def get_opensubsonic_extensions(request: Request) -> Response:
        params, _ = await extract_subsonic_params(request)
        return subsonic_response(
            {
                "openSubsonicExtensions": [
                    {"name": "songLyrics", "versions": [1, 2]},
                    {"name": "formPost", "versions": [1]},
                    {"name": "transcodeOffset", "versions": [1]},
                ]
            },
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/savePlayQueue", methods=["GET", "POST"])
    @router.api_route("/rest/savePlayQueue.view", methods=["GET", "POST"])
    async def save_play_queue(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        track_ids = _collect_param_list(pairs, "id")
        try:
            position_ms = int(params.get("position") or 0)
        except ValueError:
            position_ms = 0

        play_queue: PlayQueueStore = rt.play_queue
        current_id = params.get("current")
        await play_queue.save_queue(
            params.get("u") or "admin",
            track_ids=track_ids,
            current_id=current_id,
            position_ms=position_ms,
            client_name=params.get("c") or "Cadence",
        )
        if current_id:
            rt.precache.on_track_play(
                current_id,
                username=params.get("u") or "admin",
                client_key=params.get("c"),
            )
        return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

    @router.api_route("/rest/getPlayQueue", methods=["GET", "POST"])
    @router.api_route("/rest/getPlayQueue.view", methods=["GET", "POST"])
    async def get_play_queue(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        username = params.get("u") or "admin"
        queue = rt.play_queue.get_queue(username)

        if not queue:
            if rt.config.library_mode == "native":
                now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                return subsonic_response(
                    {
                        "playQueue": {
                            "entry": [],
                            "username": username,
                            "changed": now_iso,
                            "changedBy": params.get("c") or "Cadence",
                        }
                    },
                    fmt=params.get("f"),
                    callback=params.get("callback"),
                )
            return await rt.proxy.forward(request)

        entries = await _resolve_queue_entries(
            queue.get("trackIds") or [],
            rt.metadata,
            rt.proxy,
            params,
            library=rt.library,
            native_mode=(rt.config.library_mode == "native"),
        )
        return subsonic_response(
            {
                "playQueue": {
                    "current": queue.get("current"),
                    "position": queue.get("position", 0),
                    "username": username,
                    "changed": queue.get("changed"),
                    "changedBy": queue.get("changedBy", "Cadence"),
                    "entry": entries,
                }
            },
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getLicense", methods=["GET", "POST"])
    @router.api_route("/rest/getLicense.view", methods=["GET", "POST"])
    async def get_license(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        return subsonic_response(
            {"license": {"valid": True}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/startScan", methods=["GET", "POST"])
    @router.api_route("/rest/startScan.view", methods=["GET", "POST"])
    async def start_scan(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        if not rt.scanner.scanning:
            task = asyncio.create_task(asyncio.to_thread(rt.scanner.scan_all))
            rt.bg_tasks.add(task)
            task.add_done_callback(lambda t: rt.bg_tasks.discard(t))
        return subsonic_response(
            {"scanStatus": {"scanning": True, "count": rt.library.stats()["tracks"]}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getScanStatus", methods=["GET", "POST"])
    @router.api_route("/rest/getScanStatus.view", methods=["GET", "POST"])
    async def get_scan_status(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        st = rt.library.stats()
        return subsonic_response(
            {
                "scanStatus": {
                    "scanning": rt.scanner.scanning,
                    "count": st["tracks"],
                    "folderCount": st["folders"],
                    "lastScan": rt.scanner.last_scan_at or "",
                    "elapsedTime": 0,
                    "scanType": "full",
                }
            },
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/setRating", methods=["GET", "POST"])
    @router.api_route("/rest/setRating.view", methods=["GET", "POST"])
    async def set_rating(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        uid = (params.get("u") or "admin").strip().lower() or "admin"
        iid = (params.get("id") or "").strip()
        try:
            rating = int(params.get("rating") or 0)
        except ValueError:
            rating = 0
        if iid:
            lq.set_rating(rt.library, uid, iid, rating)
        return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

    @router.api_route("/rest/scrobble", methods=["GET", "POST"])
    @router.api_route("/rest/scrobble.view", methods=["GET", "POST"])
    async def scrobble(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        ids = _collect_param_list(pairs, "id")
        raw_sub = str(params.get("submission") or "true").strip().lower()
        is_submission = raw_sub not in {"false", "0", "no"}
        uid = (params.get("u") or "admin").strip().lower() or "admin"
        client_key = f"{uid}::{params.get('c') or 'Cadence'}"

        for tid in ids:
            meta = rt.metadata.tracks.get(tid)
            if not tid.startswith("ext_"):
                # Local track: backfill blank/missing taste metadata before on_scrobble so
                # fast-skipped songs never enter taste.db with empty artist/title.
                resolved_local = await _resolve_local_track_meta(rt, tid, meta if isinstance(meta, dict) else None)
                if resolved_local is not None:
                    meta = resolved_local
            rt.taste.on_scrobble(
                tid,
                submission=is_submission,
                client_key=client_key,
                track_meta=meta if isinstance(meta, dict) else None,
                user_id=uid,
            )
            if is_submission and rt.config.library_mode == "native" and not tid.startswith("ext_"):
                lq.record_play(rt.library, uid, tid)
            if not is_submission:
                task = asyncio.create_task(
                    warm_track_context_and_autoplay(rt, tid, meta if isinstance(meta, dict) else None)
                )
                rt.bg_tasks.add(task)
                task.add_done_callback(lambda t: rt.bg_tasks.discard(t))

        virtual_ids = [tid for tid in ids if tid.startswith("ext_")]

        if virtual_ids:
            for tid in virtual_ids:
                rt.metadata.touch_track(tid)
            if len(virtual_ids) == len(ids):
                return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

        if rt.config.library_mode == "native":
            return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

        return await rt.proxy.forward(request)

    return router


def build_passthrough_router() -> APIRouter:
    """Create the lowest-priority catch-all router forwarding unhandled routes to Navidrome.

    Must be registered AFTER all dedicated Subsonic routers (/rest/stream, catalog, etc.).
    """
    router = APIRouter()

    @router.api_route("/rest/{endpoint:path}", methods=["GET", "POST", "HEAD", "PUT", "DELETE", "OPTIONS"])
    async def subsonic_passthrough(request: Request, endpoint: str = "") -> Response:
        """Transparently proxy unhandled Subsonic endpoints directly to Navidrome (or error 70 in native mode)."""
        rt = request.app.state.runtime
        if rt.config.library_mode == "native":
            params, _ = await extract_subsonic_params(request)
            return subsonic_response(
                status="failed",
                error={"code": 0, "message": f"Endpoint /{endpoint} not supported in native mode"},
                fmt=params.get("f"),
                callback=params.get("callback"),
            )
        return await rt.proxy.forward(request)

    @router.api_route("/app/{endpoint:path}", methods=["GET", "POST", "HEAD", "PUT", "DELETE", "OPTIONS"])
    @router.api_route("/share/{endpoint:path}", methods=["GET", "HEAD"])
    async def navidrome_assets_passthrough(request: Request) -> Response:
        """Forward Navidrome built-in /app UI and /share links when accessed on :4533."""
        return await request.app.state.runtime.proxy.forward(request)

    return router
