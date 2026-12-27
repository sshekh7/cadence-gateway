"""OpenSubsonic library mutation & acquisition-scoped routes (star, unstar, getStarred, playlists)."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request, Response

from cadence_gateway.library import subsonic_queries as lq
from cadence_gateway.subsonic.responses import subsonic_response
from cadence_gateway.subsonic.routes_system import _collect_param_list, extract_subsonic_params

logger = logging.getLogger(__name__)

_star_knock_tracker: dict[str, list[tuple[float, bool]]] = {}
KNOCK_WINDOW_SEC = 5.0
KNOCK_MIN_INTERVAL_SEC = 0.12  # Anti-flapping / TCP retry filter
KNOCK_MIN_TOGGLES = 3


def record_and_check_knock(track_id: str, is_star: bool) -> bool:
    """Record a star toggle and check if the 'secret knock' pattern (>=3 rapid alternating toggles within 5s) was triggered."""
    now = time.monotonic()

    # Periodic housekeeping: prune stale keys if tracker grows
    if len(_star_knock_tracker) > 50:
        stale_keys = [
            k for k, v in _star_knock_tracker.items()
            if not v or (now - v[-1][0]) > KNOCK_WINDOW_SEC
        ]
        for k in stale_keys:
            _star_knock_tracker.pop(k, None)

    history = _star_knock_tracker.setdefault(track_id, [])
    # Prune events older than window
    history[:] = [entry for entry in history if (now - entry[0]) <= KNOCK_WINDOW_SEC]

    if history:
        last_time, last_state = history[-1]
        if last_state == is_star or (now - last_time) < KNOCK_MIN_INTERVAL_SEC:
            return False

    history.append((now, is_star))

    if len(history) >= KNOCK_MIN_TOGGLES:
        # Check alternating states
        is_alternating = all(
            history[i][1] != history[i - 1][1]
            for i in range(1, len(history))
        )
        if is_alternating:
            _star_knock_tracker.pop(track_id, None)
            return True

    return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _nav_json_pairs(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    cleaned = [(k, v) for k, v in pairs if k != "f"]
    cleaned.append(("f", "json"))
    return cleaned


def _parse_int_list(values: list[str]) -> list[int]:
    out: list[int] = []
    for v in values:
        try:
            out.append(int(v))
        except ValueError:
            continue
    return out


def build_library_router() -> APIRouter:
    """Create APIRouter intercepting star/unstar/getStarred and user playlist mutations."""
    router = APIRouter()

    @router.api_route("/rest/star", methods=["GET", "POST"])
    @router.api_route("/rest/star.view", methods=["GET", "POST"])
    async def star(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        rt.ingestor.update_navidrome_auth(pairs)

        ids = _collect_param_list(pairs, "id")
        album_ids = _collect_param_list(pairs, "albumId")
        artist_ids = _collect_param_list(pairs, "artistId")

        virtual_ids = [i for i in ids if i.startswith("ext_")]
        local_ids = [i for i in ids if not i.startswith("ext_")]
        local_album_ids = [i for i in album_ids if not i.startswith("ext_")]
        local_artist_ids = [i for i in artist_ids if not i.startswith("ext_")]

        uid = (params.get("u") or "admin").strip().lower() or "admin"
        user_starred = rt.metadata.get_user_starred(uid)
        now = _now_iso()
        for tid in virtual_ids:
            track = rt.metadata.tracks.get(tid)
            if not isinstance(track, dict):
                track = await rt.streaming.get_or_fetch_virtual_track(tid)
            entry = dict(track) if isinstance(track, dict) else {"id": tid}
            entry["starred"] = now
            user_starred[tid] = entry
            rt.metadata.touch_track(tid)
            rt.metadata.mark_dirty()
            rt.taste.on_star(tid, is_starred=True, track_meta=entry, user_id=uid)

            is_knock = record_and_check_knock(tid, True)
            if is_knock:
                logger.info(
                    "Secret knock star pattern detected for %s: triggering cache purge and re-resolution",
                    tid,
                )
                asyncio.create_task(rt.streaming.purge_track_and_re_resolve(tid))
                await rt.watchdog.cancel_unstar(tid)
                await rt.watchdog.enqueue_star(tid)
            else:
                await rt.watchdog.enqueue_star(tid)

        if virtual_ids:
            await rt.metadata.flush()

        if local_ids or local_album_ids or local_artist_ids:
            for tid in local_ids:
                rt.taste.on_star(tid, is_starred=True, user_id=uid)
            if rt.config.library_mode == "native":
                lq.set_starred(
                    rt.library,
                    uid,
                    track_ids=local_ids,
                    album_ids=local_album_ids,
                    artist_ids=local_artist_ids,
                    starred=True,
                )
            else:
                # Forward local Navidrome entities with only local IDs so Navidrome doesn't 404 on ext_* IDs.
                filtered_pairs = [
                    (k, v)
                    for k, v in pairs
                    if k not in {"id", "albumId", "artistId"} or not v.startswith("ext_")
                ]
                await rt.proxy.query_raw("/rest/star.view", params=filtered_pairs)

        return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

    @router.api_route("/rest/unstar", methods=["GET", "POST"])
    @router.api_route("/rest/unstar.view", methods=["GET", "POST"])
    async def unstar(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        rt.ingestor.update_navidrome_auth(pairs)

        ids = _collect_param_list(pairs, "id")
        album_ids = _collect_param_list(pairs, "albumId")
        artist_ids = _collect_param_list(pairs, "artistId")

        virtual_ids = [i for i in ids if i.startswith("ext_")]
        local_ids = [i for i in ids if not i.startswith("ext_")]
        local_album_ids = [i for i in album_ids if not i.startswith("ext_")]
        local_artist_ids = [i for i in artist_ids if not i.startswith("ext_")]

        uid = (params.get("u") or "admin").strip().lower() or "admin"
        user_starred = rt.metadata.get_user_starred(uid)
        for tid in virtual_ids:
            track_meta = user_starred.pop(tid, None) or rt.metadata.tracks.get(tid)
            rt.taste.on_star(tid, is_starred=False, track_meta=track_meta if isinstance(track_meta, dict) else None, user_id=uid)
            rt.metadata.mark_dirty()
            await rt.watchdog.cancel_unstar(tid)

            is_knock = record_and_check_knock(tid, False)
            if is_knock:
                logger.info(
                    "Secret knock unstar pattern detected for %s: triggering cache purge and re-resolution",
                    tid,
                )
                asyncio.create_task(rt.streaming.purge_track_and_re_resolve(tid))

        if virtual_ids:
            await rt.metadata.flush()

        if local_ids or local_album_ids or local_artist_ids:
            for tid in local_ids:
                rt.taste.on_star(tid, is_starred=False, user_id=uid)
            if rt.config.library_mode == "native":
                lq.set_starred(
                    rt.library,
                    uid,
                    track_ids=local_ids,
                    album_ids=local_album_ids,
                    artist_ids=local_artist_ids,
                    starred=False,
                )
            else:
                filtered_pairs = [
                    (k, v)
                    for k, v in pairs
                    if k not in {"id", "albumId", "artistId"} or not v.startswith("ext_")
                ]
                await rt.proxy.query_raw("/rest/unstar.view", params=filtered_pairs)

        return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

    @router.api_route("/rest/getStarred", methods=["GET", "POST"])
    @router.api_route("/rest/getStarred.view", methods=["GET", "POST"])
    @router.api_route("/rest/getStarred2", methods=["GET", "POST"])
    @router.api_route("/rest/getStarred2.view", methods=["GET", "POST"])
    async def get_starred(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        rt.ingestor.update_navidrome_auth(pairs)

        is_v2 = request.url.path.endswith(("getStarred2", "getStarred2.view"))
        resp_key = "starred2" if is_v2 else "starred"
        upstream = "/rest/getStarred2.view" if is_v2 else "/rest/getStarred.view"

        uid = (params.get("u") or "admin").strip().lower() or "admin"
        if rt.config.library_mode == "native":
            local_block = lq.query_starred(rt.library, uid)
        else:
            local_data = await rt.proxy.query_json(upstream, params=_nav_json_pairs(pairs))
            local_block = (local_data or {}).get("subsonic-response", {}).get(resp_key) or {}
            if not isinstance(local_block, dict):
                local_block = {}

        local_songs = list(local_block.get("song") or [])
        seen_ids = {str(s.get("id")) for s in local_songs if isinstance(s, dict) and s.get("id")}

        merged_songs = [*local_songs]
        for tid, starred_item in rt.metadata.get_user_starred(uid).items():
            if tid in seen_ids:
                continue
            track = rt.metadata.tracks.get(tid)
            entry = dict(track) if isinstance(track, dict) else dict(starred_item)
            if isinstance(starred_item, dict) and starred_item.get("starred"):
                entry["starred"] = starred_item["starred"]
            merged_songs.append(entry)
            seen_ids.add(tid)

        payload: dict[str, Any] = {
            "artist": list(local_block.get("artist") or []),
            "album": list(local_block.get("album") or []),
            "song": merged_songs,
        }
        return subsonic_response({resp_key: payload}, fmt=params.get("f"), callback=params.get("callback"))

    @router.api_route("/rest/createPlaylist", methods=["GET", "POST"])
    @router.api_route("/rest/createPlaylist.view", methods=["GET", "POST"])
    async def create_playlist(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        rt.ingestor.update_navidrome_auth(pairs)

        song_ids = _collect_param_list(pairs, "songId")
        existing_pid = (params.get("playlistId") or "").strip()
        name = (params.get("name") or "").strip() or "New Playlist"
        owner = params.get("u") or "admin"

        has_virtual = any(sid.startswith("ext_") for sid in song_ids)
        is_virtual_pid = existing_pid.startswith("ext_pl_") or existing_pid in rt.metadata.playlists

        if not has_virtual and not is_virtual_pid:
            if rt.config.library_mode == "native":
                pl = lq.save_playlist(
                    rt.library,
                    playlist_id=existing_pid or None,
                    name=name,
                    owner=owner,
                    song_ids=song_ids,
                )
                return subsonic_response(
                    {"playlist": pl},
                    fmt=params.get("f"),
                    callback=params.get("callback"),
                )
            return await rt.proxy.forward(request)

        # Ensure metadata is populated for every virtual track added to playlist.
        for sid in song_ids:
            if sid.startswith("ext_") and sid not in rt.metadata.tracks:
                await rt.streaming.get_or_fetch_virtual_track(sid)

        pid = existing_pid or f"ext_pl_{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        prev_meta = rt.metadata.playlists.get(pid) if isinstance(rt.metadata.playlists.get(pid), dict) else {}
        entries = [rt.metadata.tracks[sid] for sid in song_ids if sid in rt.metadata.tracks]

        rt.metadata.user_playlist_tracks[pid] = list(song_ids)
        pl_obj = {
            "id": pid,
            "name": name if not existing_pid or params.get("name") else prev_meta.get("name", name),
            "comment": prev_meta.get("comment", ""),
            "owner": prev_meta.get("owner") or owner,
            "public": True,
            "songCount": len(entries) or len(song_ids),
            "duration": sum(int(e.get("duration") or 0) for e in entries),
            "created": prev_meta.get("created") or now,
            "changed": now,
            "coverArt": prev_meta.get("coverArt") or (entries[0].get("coverArt") if entries else ""),
        }
        rt.metadata.playlists[pid] = pl_obj
        rt.metadata.mark_dirty()
        await rt.metadata.flush()

        await rt.watchdog.sync_playlist(pid, song_ids)

        return subsonic_response(
            {"playlist": {**pl_obj, "entry": entries}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/updatePlaylist", methods=["GET", "POST"])
    @router.api_route("/rest/updatePlaylist.view", methods=["GET", "POST"])
    async def update_playlist(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        rt.ingestor.update_navidrome_auth(pairs)

        pid = (params.get("playlistId") or "").strip()
        add_ids = _collect_param_list(pairs, "songIdToAdd")
        remove_indices = sorted(
            set(_parse_int_list(_collect_param_list(pairs, "songIndexToRemove"))),
            reverse=True,
        )

        is_virtual_pl = pid.startswith("ext_pl_") or pid in rt.metadata.playlists or pid in rt.metadata.user_playlist_tracks
        has_virtual_add = any(sid.startswith("ext_") for sid in add_ids)

        if not is_virtual_pl and not has_virtual_add:
            if rt.config.library_mode == "native":
                cur = lq.query_playlist(rt.library, pid, params.get("u") or "admin")
                if cur is not None:
                    cur_ids = [str(e.get("id")) for e in (cur.get("entry") or []) if e.get("id")]
                    for idx in remove_indices:
                        if 0 <= idx < len(cur_ids):
                            cur_ids.pop(idx)
                    cur_ids.extend(add_ids)
                    lq.save_playlist(
                        rt.library,
                        playlist_id=pid,
                        name=params.get("name") or str(cur.get("name") or "Playlist"),
                        owner=str(cur.get("owner") or params.get("u") or "admin"),
                        song_ids=cur_ids,
                    )
                return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))
            return await rt.proxy.forward(request)

        # If modifying a Navidrome playlist by adding a virtual track, clone existing entries into gateway playlist state.
        if pid and pid not in rt.metadata.user_playlist_tracks and not pid.startswith("ext_pl_"):
            nav_pl = await rt.proxy.query_json("/rest/getPlaylist.view", params=_nav_json_pairs([("id", pid), *pairs]))
            nav_obj = (nav_pl or {}).get("subsonic-response", {}).get("playlist") or {}
            initial_ids = [str(e.get("id")) for e in (nav_obj.get("entry") or []) if isinstance(e, dict) and e.get("id")]
            rt.metadata.user_playlist_tracks[pid] = initial_ids
            if isinstance(nav_obj, dict) and nav_obj.get("name"):
                rt.metadata.playlists[pid] = {
                    "id": pid,
                    "name": nav_obj["name"],
                    "comment": nav_obj.get("comment") or "",
                    "owner": nav_obj.get("owner") or params.get("u") or "admin",
                    "public": bool(nav_obj.get("public", True)),
                    "created": nav_obj.get("created") or _now_iso(),
                    "changed": _now_iso(),
                    "coverArt": nav_obj.get("coverArt") or "",
                }

        track_ids = list(rt.metadata.user_playlist_tracks.get(pid) or [])
        for idx in remove_indices:
            if 0 <= idx < len(track_ids):
                track_ids.pop(idx)

        for sid in add_ids:
            if sid.startswith("ext_") and sid not in rt.metadata.tracks:
                await rt.streaming.get_or_fetch_virtual_track(sid)
            track_ids.append(sid)

        rt.metadata.user_playlist_tracks[pid] = track_ids
        pl_meta = dict(rt.metadata.playlists.get(pid) or {"id": pid, "name": "Playlist", "created": _now_iso()})
        if params.get("name"):
            pl_meta["name"] = params["name"]
        if "comment" in params:
            pl_meta["comment"] = params["comment"]
        if "public" in params:
            pl_meta["public"] = params["public"].lower() == "true"

        entries = [rt.metadata.tracks[tid] for tid in track_ids if tid in rt.metadata.tracks]
        pl_meta["songCount"] = len(track_ids)
        pl_meta["duration"] = sum(int(e.get("duration") or 0) for e in entries)
        pl_meta["changed"] = _now_iso()
        if not pl_meta.get("coverArt") and entries:
            pl_meta["coverArt"] = entries[0].get("coverArt") or ""
        rt.metadata.playlists[pid] = pl_meta
        rt.metadata.mark_dirty()
        await rt.metadata.flush()

        await rt.watchdog.sync_playlist(pid, track_ids)
        return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

    @router.api_route("/rest/deletePlaylist", methods=["GET", "POST"])
    @router.api_route("/rest/deletePlaylist.view", methods=["GET", "POST"])
    async def delete_playlist(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        rt.ingestor.update_navidrome_auth(pairs)

        pid = (params.get("id") or "").strip()
        existed = pid in rt.metadata.playlists or pid in rt.metadata.user_playlist_tracks
        if existed:
            rt.metadata.playlists.pop(pid, None)
            rt.metadata.user_playlist_tracks.pop(pid, None)
            rt.metadata.mark_dirty()
            await rt.metadata.flush()
            await rt.watchdog.delete_playlist(pid)
            if not pid.startswith("ext_pl_") and rt.config.library_mode != "native":
                await rt.proxy.query_raw("/rest/deletePlaylist.view", params=pairs)
            return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

        if rt.config.library_mode == "native":
            lq.delete_playlist(rt.library, pid)
            return subsonic_response({}, fmt=params.get("f"), callback=params.get("callback"))

        return await rt.proxy.forward(request)

    return router
