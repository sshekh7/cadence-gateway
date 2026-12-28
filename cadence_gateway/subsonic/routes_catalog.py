"""Subsonic catalog routes: search blending, albums, artists, playlists, artwork, and lyrics."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from cadence_gateway.catalog.blending import (
    apple_song_to_subsonic,
    build_blended_search_results,
    clean_search_text,
    clean_title_base,
    deezer_song_to_subsonic,
    filter_diverse_tracks,
    interleave_tracks,
    register_virtual_album,
    score_local_track,
    upgrade_itunes_artwork,
)
from cadence_gateway.catalog.artwork import _sniff_image_mime, fit_cover
from cadence_gateway.catalog.providers import extract_youtube_video_id
from cadence_gateway.library import subsonic_queries as lq
from cadence_gateway import navidrome_local as nlocal
from cadence_gateway.store.metadata import resolve_genre_name
from cadence_gateway.subsonic.proxy import get_public_base_url, rewrite_upstream_urls_in_obj
from cadence_gateway.subsonic.responses import subsonic_response
from cadence_gateway.subsonic.routes_system import extract_subsonic_params
from cadence_gateway.taste import (
    MIX_DEFINITIONS,
    build_virtual_mix_entries,
    list_virtual_mix_playlists,
    rank_candidates,
)
from cadence_gateway.taste.warmer import fetch_or_get_similar_pool, resolve_seed_metadata


def _nav_json_pairs(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return upstream query pairs forcing f=json so Navidrome returns parseable JSON."""
    cleaned = [(k, v) for k, v in pairs if k != "f"]
    cleaned.append(("f", "json"))
    return cleaned


def _parse_int(value: str | None, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except ValueError:
        return default


def _parse_year(date_str: str | None, default: int = 2024) -> int:
    if date_str and len(date_str) >= 4 and date_str[:4].isdigit():
        yr = int(date_str[:4])
        if yr > 1900:
            return yr
    return default


def _spawn_bg(rt: Any, coro: Any) -> None:
    """Launch a non-blocking background coroutine tracked safely against GC."""
    task = asyncio.create_task(coro)
    rt.bg_tasks.add(task)
    task.add_done_callback(lambda t: rt.bg_tasks.discard(t))


async def _resolve_deezer_artist(rt: Any, artist_ref: str) -> dict[str, Any] | None:
    """Resolve an ext_ar_* ID, Navidrome local artist ID, or artist name into a Deezer artist payload."""
    if not artist_ref:
        return None

    # Case 1: Virtual artist ID (ext_ar_*)
    if artist_ref.startswith("ext_ar_"):
        raw = artist_ref.removeprefix("ext_ar_")

        # 1a: Check if stored in virtual metadata with a known name
        stored = rt.metadata.artists.get(artist_ref)
        if isinstance(stored, dict) and stored.get("name"):
            dz = await rt.catalog.providers.search_deezer_artist(stored["name"])
            if dz and dz.get("id"):
                return dz
            return {"id": raw, "name": stored["name"], "isApple": True}

        # 1b: Try raw Deezer lookup if numeric
        if raw.isdigit():
            dz = await rt.catalog.providers.get_deezer_artist(raw)
            if dz and dz.get("id") and dz.get("name") and not dz.get("error"):
                return dz

            # 1c: If Deezer had no match, it's likely an Apple Music artist ID. Look up iTunes artist name.
            apple_name = await rt.catalog.providers.lookup_apple_artist_name(raw)
            if apple_name:
                rt.metadata.artists[artist_ref] = {"id": artist_ref, "name": apple_name}
                dz = await rt.catalog.providers.search_deezer_artist(apple_name)
                if dz and dz.get("id"):
                    return dz
                return {"id": raw, "name": apple_name, "isApple": True}

        return None

    # Case 2: Local artist ID (native LibraryStore or Navidrome)
    if rt.config.library_mode == "native":
        ar = rt.library.get_artist(artist_ref)
        if ar and ar.get("name"):
            dz = await rt.catalog.providers.search_deezer_artist(str(ar["name"]))
            if dz and dz.get("id"):
                return dz
            return {"id": artist_ref, "name": str(ar["name"])}
    else:
        try:
            nav_res = await rt.proxy.query_json("/rest/getArtist.view", params={"id": artist_ref, "f": "json"})
            artist_obj = (nav_res or {}).get("subsonic-response", {}).get("artist", {})
            if artist_obj and artist_obj.get("name"):
                dz = await rt.catalog.providers.search_deezer_artist(artist_obj["name"])
                if dz and dz.get("id"):
                    return dz
                return {"id": artist_ref, "name": artist_obj["name"]}
        except Exception:
            pass

    # Case 3: Plain artist name string
    return await rt.catalog.providers.search_deezer_artist(artist_ref)


async def _fetch_discovery_for_anchors(
    rt: Any,
    anchors: list[dict[str, Any]],
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Fetch discovery recommendations anchored to the user's local tracks."""
    candidates: list[dict[str, Any]] = []
    if not anchors:
        return candidates

    anchor1 = anchors[0]
    vid = anchor1.get("videoId")
    seed_artist = anchor1.get("artist") or ""
    seed_title = anchor1.get("title") or ""
    seed_album = anchor1.get("album")

    # Step 1: Tier 1 Automix resolution on primary anchor
    if not vid and seed_artist and seed_title:
        try:
            match = await rt.streaming.ytmusic.resolve_track(seed_artist, seed_title, seed_album)
            if match and match.video_id:
                vid = match.video_id
        except Exception:
            pass

    if vid:
        try:
            automix_tracks = await rt.catalog.providers.get_ytmusic_automix(vid, limit, rt.metadata)
            if automix_tracks:
                candidates.extend(automix_tracks)
        except Exception:
            pass

    # Step 2: Deezer Artist Radio & Top Songs on anchors if we still need candidates
    for anchor in anchors:
        if len(candidates) >= limit:
            break
        art_name = anchor.get("artist") or ""
        if not art_name:
            continue
        try:
            dz_artist = await _resolve_deezer_artist(rt, art_name)
            dz_id = str(dz_artist["id"]) if dz_artist and not dz_artist.get("isApple") else None
            if dz_id:
                radio = await rt.catalog.providers.get_deezer_artist_radio(dz_id)
                if len(radio) < limit:
                    radio.extend(await rt.catalog.providers.get_deezer_artist_top(dz_id, limit=limit))
                for t in radio:
                    if t.get("id"):
                        mapped = deezer_song_to_subsonic(t, rt.metadata, genre_fallback=anchor.get("genre") or "Radio")
                        candidates.append(mapped)
        except Exception:
            pass

    # Step 3: Match from existing virtual metadata cache by genre if still under limit
    if len(candidates) < limit:
        genres = {str(a.get("genre") or "").lower() for a in anchors if a.get("genre")}
        for t in rt.metadata.tracks.values():
            if isinstance(t, dict):
                t_genre = str(t.get("genre") or "").lower()
                if any(g in t_genre for g in genres if g):
                    candidates.append(t)
            if len(candidates) >= limit * 2:
                break

    return candidates


def _normalize_release_types(record_type: str | None) -> list[str] | None:
    """Map provider record_type to standard OpenSubsonic AlbumID3 releaseTypes values."""
    rt_norm = (record_type or "").strip().lower()
    mapping = {
        "album": ["Album"],
        "ep": ["EP"],
        "single": ["Single"],
        "compile": ["Compilation"],
        "compilation": ["Compilation"],
    }
    return mapping.get(rt_norm)


def _fallback_song_count_for_release(record_type: str | None) -> int:
    """Derive a classification-safe songCount when /artist/{id}/albums omits nb_tracks."""
    rt_norm = (record_type or "").strip().lower()
    if rt_norm == "single":
        return 1
    if rt_norm == "ep":
        return 3
    if rt_norm in ("album", "compile"):
        return 10
    return 1


def _format_deezer_artist_albums(
    rt: Any,
    releases: list[dict[str, Any]],
    *,
    artist_id: str,
    artist_name: str,
    default_year: int = 2024,
) -> list[dict[str, Any]]:
    albums: list[dict[str, Any]] = []
    for al in releases:
        al_id = al.get("id")
        if not al_id:
            continue
        is_apple = bool(al.get("isApple"))
        album_id = f"ext_it_al_{al_id}" if is_apple else f"ext_al_{al_id}"
        cover_id = f"ext_cov_it_{al_id}" if is_apple else f"ext_cov_{al_id}"
        cover_url = al.get("cover_xl") or al.get("cover_big")
        record_type = str(al.get("record_type") or "").strip().lower() or None
        song_count = al.get("nb_tracks") or _fallback_song_count_for_release(record_type)
        payload: dict[str, Any] = {
            "id": album_id,
            "name": al.get("title") or "Album",
            "title": al.get("title") or "Album",
            "artist": artist_name,
            "artistId": artist_id,
            "coverArt": cover_id,
            "songCount": song_count,
            "duration": 1800,
            "year": _parse_year(al.get("release_date"), default_year),
            "genre": al.get("genre_name") or resolve_genre_name(al.get("genre_id"), "Music"),
            "coverUrl": cover_url,
        }
        release_types = _normalize_release_types(record_type)
        if release_types:
            payload["releaseTypes"] = release_types
        albums.append(register_virtual_album(rt.metadata, payload))
    return albums


def build_catalog_router() -> APIRouter:
    """Build Subsonic router handling zero-auth cloud search, browsing, covers, and lyrics."""
    router = APIRouter()

    # ------------------------------------------------------------------
    # Search Suggestions
    # ------------------------------------------------------------------

    @router.api_route("/rest/getSearchSuggestions", methods=["GET", "POST"])
    @router.api_route("/rest/getSearchSuggestions.view", methods=["GET", "POST"])
    @router.get("/api/cadence/suggest")
    @router.get("/api/suggest")
    async def search_suggestions(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        raw_query = (params.get("query") or params.get("q") or "").strip()
        logger.info("[CLIENT_EVENT] Suggestions requested for query='%s' (from %s)", raw_query, request.client.host if request.client else "unknown")
        is_api = request.url.path.startswith("/api/")
        fmt = params.get("f")
        callback = params.get("callback")

        if not raw_query:
            if is_api:
                return JSONResponse({"query": "", "suggestions": []})
            return subsonic_response({"searchSuggestions": {"suggestion": []}}, fmt=fmt, callback=callback)

        vid = extract_youtube_video_id(raw_query)
        if vid:
            existing = rt.metadata.tracks.get(f"ext_ytv_{vid}")
            label = f"YouTube Video ({vid})"
            if isinstance(existing, dict):
                t_title = str(existing.get("title") or "")
                t_artist = str(existing.get("artist") or "")
                label = t_title if t_title.lower().startswith(t_artist.lower()) else f"{t_artist} - {t_title}"
            if is_api:
                return JSONResponse({"query": raw_query, "suggestions": [label]})
            return subsonic_response(
                {"searchSuggestions": {"suggestion": [{"value": label}]}},
                fmt=fmt,
                callback=callback,
            )

        suggestions = await rt.catalog.providers.get_ytmusic_suggestions(raw_query)
        if suggestions:
            rt.catalog.debouncer.record_suggestions(suggestions)
        if is_api:
            return JSONResponse({"query": raw_query, "suggestions": suggestions})
        return subsonic_response(
            {"searchSuggestions": {"suggestion": [{"value": s} for s in suggestions]}},
            fmt=fmt,
            callback=callback,
        )

    # ------------------------------------------------------------------
    # Search2 / Search3 (Local + Apple + Deezer + YouTube)
    # ------------------------------------------------------------------

    @router.api_route("/rest/search2", methods=["GET", "POST"])
    @router.api_route("/rest/search2.view", methods=["GET", "POST"])
    @router.api_route("/rest/search3", methods=["GET", "POST"])
    @router.api_route("/rest/search3.view", methods=["GET", "POST"])
    async def search_catalog(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        search_query = (params.get("query") or "").strip()
        logger.info("[CLIENT_EVENT] FULL SEARCH requested for query='%s' (from %s)", search_query, request.client.host if request.client else "unknown")
        is_v2 = request.url.path.endswith(("search2", "search2.view"))
        resp_key = "searchResult2" if is_v2 else "searchResult3"
        fmt = params.get("f")
        callback = params.get("callback")

        if not search_query:
            if rt.config.library_mode == "native":
                return subsonic_response(
                    {resp_key: {"song": [], "album": [], "artist": []}},
                    fmt=fmt,
                    callback=callback,
                )
            return await rt.proxy.forward(request)

        providers = rt.catalog.providers
        direct_vid = extract_youtube_video_id(search_query)
        direct_track: dict[str, Any] | None = None
        if direct_vid:
            direct_track = await providers.resolve_direct_youtube_track(direct_vid, rt.metadata)

        if rt.config.library_mode == "native":
            local_box = lq.query_search(
                rt.library,
                search_query,
                user_id=(params.get("u") or "admin").strip().lower() or "admin",
                song_count=_parse_int(params.get("songCount"), 20),
                song_offset=_parse_int(params.get("songOffset"), 0),
                album_count=_parse_int(params.get("albumCount"), 20),
                album_offset=_parse_int(params.get("albumOffset"), 0),
                artist_count=_parse_int(params.get("artistCount"), 20),
                artist_offset=_parse_int(params.get("artistOffset"), 0),
            )
        else:
            # Query local Navidrome in parallel-friendly safe manner
            upstream_path = "/rest/search2.view" if is_v2 else "/rest/search3.view"
            local_data = rewrite_upstream_urls_in_obj(
                await rt.proxy.query_json(upstream_path, params=_nav_json_pairs(pairs)),
                rt.proxy.base_url,
                get_public_base_url(request),
            )
            local_box = (local_data or {}).get("subsonic-response", {}).get(resp_key, {})
        local_songs = list(local_box.get("song") or [])
        local_albums = list(local_box.get("album") or [])
        local_artists = list(local_box.get("artist") or [])

        canonical_query = search_query
        if direct_track:
            canonical_query = f"{direct_track.get('artist', '')} {direct_track.get('title', '')}".strip()

        # Check search debouncer: cancels previous keystrokes, fast-paths suggestions and enter, gates < 3 chars
        client_key = f"{request.client.host if request.client else 'local'}:{params.get('u', 'admin')}:{params.get('c', 'default')}"
        if direct_track:
            should_skip_cloud = False
        else:
            decision = await rt.catalog.debouncer.evaluate(client_key, search_query)
            should_skip_cloud = decision.should_skip_cloud
            logger.info(
                "[SEARCH_DEBOUNCE] query='%s' client=%s decision=%s reason=%s",
                search_query,
                client_key,
                "SKIP_CLOUD" if should_skip_cloud else "RUN_CLOUD",
                decision.reason,
            )

        if should_skip_cloud:
            fallback_songs = [direct_track, *local_songs] if direct_track else local_songs
            return subsonic_response(
                {resp_key: {"song": fallback_songs, "album": local_albums, "artist": local_artists}},
                fmt=fmt,
                callback=callback,
            )

        try:
            yt_coro = (
                asyncio.wait_for(providers.query_youtube_videos(canonical_query, limit=20), timeout=2.0)
                if len(canonical_query) >= 3
                else asyncio.sleep(0, result=[])
            )
            apple_res, dz_res, yt_videos = await asyncio.gather(
                providers.query_apple_music(canonical_query, song_limit=30, album_limit=15),
                providers.search_deezer_all(canonical_query),
                yt_coro,
                return_exceptions=True,
            )
            apple_songs, apple_albums = apple_res if isinstance(apple_res, tuple) else ([], [])
            dz_tracks, dz_albums, dz_artists = dz_res if isinstance(dz_res, tuple) else ([], [], [])
            yt_list = yt_videos if isinstance(yt_videos, list) else []

            songs, albums, artists, covers = build_blended_search_results(
                canonical_query=canonical_query,
                local_songs=local_songs,
                local_albums=local_albums,
                local_artists=local_artists,
                apple_songs=apple_songs,
                apple_albums=apple_albums,
                dz_tracks=dz_tracks,
                dz_albums=dz_albums,
                dz_artists=dz_artists,
                yt_videos=yt_list,
                direct_track=direct_track,
                metadata=rt.metadata,
            )

            if covers:
                _spawn_bg(rt, rt.catalog.artwork.prime_covers(covers))

            top_search_ext = [
                str(s["id"])
                for s in songs[:5]
                if isinstance(s, dict) and str(s.get("id") or "").startswith("ext_")
            ]
            if top_search_ext:
                rt.precache.schedule_autoplay_heads(top_search_ext, max_tracks=2)

            if params.get("includeYouTube") == "1":
                seen_ids = {str(s.get("id") or "") for s in songs if isinstance(s, dict)}
                yt_songs: list[dict[str, Any]] = []
                for alb in albums:
                    if isinstance(alb, dict) and str(alb.get("id") or "").startswith("ext_yt_al_"):
                        for tid in list(alb.get("tracks") or [])[:8]:
                            meta = rt.metadata.tracks.get(str(tid))
                            if isinstance(meta, dict) and str(tid) not in seen_ids:
                                yt_songs.append(meta)
                                seen_ids.add(str(tid))
                        break
                if yt_songs:
                    songs = [*songs, *yt_songs]

            return subsonic_response(
                {resp_key: {"song": songs, "album": albums, "artist": artists}},
                fmt=fmt,
                callback=callback,
            )
        except Exception:
            fallback_songs = [direct_track, *local_songs] if direct_track else local_songs
            return subsonic_response(
                {resp_key: {"song": fallback_songs, "album": local_albums, "artist": local_artists}},
                fmt=fmt,
                callback=callback,
            )

    # ------------------------------------------------------------------
    # Random Songs, Home Album Feeds & Playlists
    # ------------------------------------------------------------------

    @router.api_route("/rest/getRandomSongs", methods=["GET", "POST"])
    @router.api_route("/rest/getRandomSongs.view", methods=["GET", "POST"])
    async def get_random_songs(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        size = max(1, min(_parse_int(params.get("size"), 30), 100))
        genre = (params.get("genre") or "").strip()
        uid = (params.get("u") or "admin").strip().lower() or "admin"

        if genre:
            # Tier 3: Genre Radio - find songs specifically matching the requested genre
            if rt.config.library_mode == "native":
                local_songs = lq.query_random_songs(rt.library, user_id=uid, size=size, genre=genre)
            else:
                local_data = await rt.proxy.query_json("/rest/getRandomSongs.view", params=_nav_json_pairs(pairs))
                local_songs = list((local_data or {}).get("subsonic-response", {}).get("randomSongs", {}).get("song") or [])

            if len(local_songs) >= size:
                return subsonic_response(
                    {"randomSongs": {"song": local_songs[:size]}},
                    fmt=params.get("f"),
                    callback=params.get("callback"),
                )

            # Match cached virtual tracks by genre substring
            norm_genre = genre.lower()
            matched_virtual = [
                t
                for t in rt.metadata.tracks.values()
                if isinstance(t, dict) and norm_genre in str(t.get("genre") or "").lower()
            ]

            combined = [*local_songs, *matched_virtual]
            if len(combined) < size:
                # Enrich with Deezer genre tracks
                dz_tracks = await rt.catalog.providers.search_deezer_genre_tracks(genre, limit=size)
                if dz_tracks:
                    mapped = [
                        deezer_song_to_subsonic(t, rt.metadata, genre_fallback=genre)
                        for t in dz_tracks
                        if t.get("id")
                    ]
                    combined.extend(mapped)

            ranked_genre = rank_candidates(combined, rt.taste, exploration_bias=0.35, user_id=uid)
            final_genre = filter_diverse_tracks(ranked_genre, max_per_artist=2, dedupe_versions=True, limit=size)
            rt.taste.mark_served([str(s.get("id") or "") for s in final_genre], user_id=uid)
            return subsonic_response(
                {"randomSongs": {"song": final_genre}},
                fmt=params.get("f"),
                callback=params.get("callback"),
            )

        # Tier 4: Library Random Fill with Local Prioritization & Discovery Enrichment
        from_year = _parse_int(params.get("fromYear"), 0)
        to_year = _parse_int(params.get("toYear"), 0)

        oversample_size = min(max(size * 3, 50), 200)
        local_songs: list[dict[str, Any]] = []
        starred_songs: list[dict[str, Any]] = []
        starred_artists: set[str] = set()

        if rt.config.library_mode == "native":
            local_songs = lq.query_random_songs(
                rt.library,
                user_id=uid,
                size=oversample_size,
                from_year=from_year,
                to_year=to_year,
            )
            starred_block = lq.query_starred(rt.library, uid)
            starred_songs = list(starred_block.get("song") or [])
            for ar in starred_block.get("artist") or []:
                if isinstance(ar, dict) and ar.get("name"):
                    starred_artists.add(clean_search_text(ar["name"]))
        else:
            oversample_pairs = [(k, v) for k, v in pairs if k not in ("size", "f")]
            oversample_pairs.extend([("size", str(oversample_size)), ("f", "json")])

            starred_pairs = [(k, v) for k, v in pairs if k not in ("size", "f")]
            starred_pairs.append(("f", "json"))

            # Concurrently query Navidrome for oversampled random pool and user starred tracks
            random_task = rt.proxy.query_json("/rest/getRandomSongs.view", params=oversample_pairs)
            starred_task = rt.proxy.query_json("/rest/getStarred2.view", params=starred_pairs)

            random_data, starred_data = await asyncio.gather(random_task, starred_task, return_exceptions=True)

            if isinstance(random_data, dict):
                local_songs = list(random_data.get("subsonic-response", {}).get("randomSongs", {}).get("song") or [])

            if isinstance(starred_data, dict):
                starred_block = starred_data.get("subsonic-response", {}).get("starred2", {})
                if isinstance(starred_block, dict):
                    starred_songs = list(starred_block.get("song") or [])
                    for ar in (starred_block.get("artist") or []):
                        if isinstance(ar, dict) and ar.get("name"):
                            starred_artists.add(clean_search_text(ar["name"]))

        # Also incorporate Gateway virtual starred songs & artists
        starred_song_ids = {str(s.get("id")) for s in starred_songs if isinstance(s, dict) and s.get("id")}
        for sid, starred_item in rt.metadata.get_user_starred(uid).items():
            starred_song_ids.add(str(sid))
            if isinstance(starred_item, dict):
                ar_name = starred_item.get("artist")
                if ar_name:
                    starred_artists.add(clean_search_text(ar_name))

        # Filter local songs by year if requested
        candidate_local: list[dict[str, Any]] = []
        seen_cand_ids: set[str] = set()

        for s in (*starred_songs, *local_songs):
            if not isinstance(s, dict):
                continue
            sid = str(s.get("id") or "")
            if not sid or sid in seen_cand_ids:
                continue
            # Year filtering if specified
            yr = _parse_year(str(s.get("year") or ""), default=0)
            if from_year and yr > 0 and yr < from_year:
                continue
            if to_year and yr > 0 and yr > to_year:
                continue
            seen_cand_ids.add(sid)
            candidate_local.append(s)

        # If zero local files in Navidrome
        if not candidate_local:
            candidates = list(rt.metadata.tracks.values())
            if not candidates:
                await rt.catalog.providers.get_ytmusic_home_albums("frequent", rt.metadata)
                candidates = list(rt.metadata.tracks.values())

            # Filter virtual by year if requested
            if from_year or to_year:
                candidates = [
                    c for c in candidates
                    if isinstance(c, dict)
                    and (not from_year or _parse_year(str(c.get("year") or ""), 0) >= from_year)
                    and (not to_year or _parse_year(str(c.get("year") or ""), 0) <= to_year)
                ]

            ranked_virtual = rank_candidates(candidates, rt.taste, exploration_bias=0.4, user_id=uid)
            final_virtual = filter_diverse_tracks(ranked_virtual, max_per_artist=2, dedupe_versions=True, limit=size)
            rt.taste.mark_served([str(s.get("id") or "") for s in final_virtual], user_id=uid)
            return subsonic_response(
                {"randomSongs": {"song": final_virtual}},
                fmt=params.get("f"),
                callback=params.get("callback"),
            )

        # Score local tracks by affinity, play count, rating, duration hygiene & freshness jitter
        now_epoch = time.time()
        scored_local: list[tuple[float, dict[str, Any]]] = [
            (score_local_track(s, starred_song_ids, starred_artists, now_epoch=now_epoch), s)
            for s in candidate_local
        ]
        scored_local.sort(key=lambda x: x[0], reverse=True)
        curated_local = filter_diverse_tracks([s for _, s in scored_local], max_per_artist=2)

        # If cloud blending is disabled by configuration, return 100% prioritized local songs
        if not rt.config.feed.blend_cloud_albums or len(curated_local) == 0:
            return subsonic_response(
                {"randomSongs": {"song": curated_local[:size]}},
                fmt=params.get("f"),
                callback=params.get("callback"),
            )

        # Compute adaptive blending ratio: 70% local favorites / 30% discovery
        cloud_target = max(1, round(size * 0.30))
        if len(curated_local) < (size - cloud_target):
            cloud_target = max(1, size - len(curated_local))
        local_target = max(0, size - cloud_target)

        selected_local = curated_local[:local_target]
        anchors = curated_local[:2]

        # Fetch high-quality discovery tracks anchored to the user's top local tracks
        discovery_candidates: list[dict[str, Any]] = []
        try:
            discovery_candidates = await asyncio.wait_for(
                _fetch_discovery_for_anchors(rt, anchors, limit=cloud_target * 2),
                timeout=2.0,
            )
        except Exception as e:
            logger.warning("[RANDOM_SONGS] Discovery fetch timed out or failed (%s); falling back to local files", e)

        # Deduplicate discovery against all local candidates
        local_keys = {
            f"{clean_search_text(s.get('artist'))}:::{clean_search_text(s.get('title'))}"
            for s in candidate_local
        }
        filtered_discovery = [
            d for d in discovery_candidates
            if f"{clean_search_text(d.get('artist'))}:::{clean_search_text(d.get('title'))}" not in local_keys
        ]
        if from_year or to_year:
            filtered_discovery = [
                d for d in filtered_discovery
                if (not from_year or _parse_year(str(d.get("year") or ""), 0) >= from_year)
                and (not to_year or _parse_year(str(d.get("year") or ""), 0) <= to_year)
            ]

        ranked_discovery = rank_candidates(filtered_discovery, rt.taste, exploration_bias=0.5, user_id=uid)
        diverse_discovery = filter_diverse_tracks(ranked_discovery, max_per_artist=2)
        selected_discovery = diverse_discovery[:cloud_target]

        # If discovery tracks fell short, backfill with remaining curated local tracks
        if len(selected_discovery) < cloud_target:
            shortfall = cloud_target - len(selected_discovery)
            remaining_local = curated_local[local_target:]
            selected_local.extend(remaining_local[:shortfall])

        # Seamlessly interleave local and discovery tracks
        final_queue = interleave_tracks(selected_local, selected_discovery, target_size=size)
        rt.taste.mark_served([str(s.get("id") or "") for s in final_queue], user_id=uid)

        return subsonic_response(
            {"randomSongs": {"song": final_queue}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getAlbumList", methods=["GET", "POST"])
    @router.api_route("/rest/getAlbumList.view", methods=["GET", "POST"])
    @router.api_route("/rest/getAlbumList2", methods=["GET", "POST"])
    @router.api_route("/rest/getAlbumList2.view", methods=["GET", "POST"])
    async def get_album_list(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        list_type = (params.get("type") or "newest").lower()
        size = max(1, min(_parse_int(params.get("size"), 20), 100))
        is_v2 = request.url.path.endswith(("getAlbumList2", "getAlbumList2.view"))
        resp_key = "albumList2" if is_v2 else "albumList"

        if not rt.config.feed.blend_cloud_albums:
            if rt.config.library_mode == "native":
                local_albums = lq.query_album_list(
                    rt.library,
                    user_id=(params.get("u") or "admin").strip().lower() or "admin",
                    list_type=list_type,
                    size=size,
                    offset=_parse_int(params.get("offset"), 0),
                    from_year=_parse_int(params.get("fromYear"), 0),
                    to_year=_parse_int(params.get("toYear"), 0),
                    genre=params.get("genre") or "",
                )
                return subsonic_response(
                    {resp_key: {"album": local_albums}},
                    fmt=params.get("f"),
                    callback=params.get("callback"),
                )
            return await rt.proxy.forward(request)

        if rt.config.library_mode == "native":
            local_albums = lq.query_album_list(
                rt.library,
                user_id=(params.get("u") or "admin").strip().lower() or "admin",
                list_type=list_type,
                size=size,
                offset=_parse_int(params.get("offset"), 0),
                from_year=_parse_int(params.get("fromYear"), 0),
                to_year=_parse_int(params.get("toYear"), 0),
                genre=params.get("genre") or "",
            )
        else:
            upstream_path = "/rest/getAlbumList2.view" if is_v2 else "/rest/getAlbumList.view"
            local_data = rewrite_upstream_urls_in_obj(
                await rt.proxy.query_json(upstream_path, params=_nav_json_pairs(pairs)),
                rt.proxy.base_url,
                get_public_base_url(request),
            )
            local_albums = list((local_data or {}).get("subsonic-response", {}).get(resp_key, {}).get("album") or [])

        yt_albums = await rt.catalog.providers.get_ytmusic_home_albums(list_type, rt.metadata)
        combined = [*local_albums, *yt_albums][:size]
        return subsonic_response(
            {resp_key: {"album": combined}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getPlaylists", methods=["GET", "POST"])
    @router.api_route("/rest/getPlaylists.view", methods=["GET", "POST"])
    async def get_playlists(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)

        uid = (params.get("u") or "admin").strip().lower() or "admin"
        if rt.config.library_mode == "native":
            local_playlists = lq.query_playlists(rt.library, uid)
        else:
            local_data = await rt.proxy.query_json("/rest/getPlaylists.view", params=_nav_json_pairs(pairs))
            local_playlists = list(
                (local_data or {}).get("subsonic-response", {}).get("playlists", {}).get("playlist") or []
            )

        # User-created virtual playlists always appear; YouTube curated playlists depend on feed toggle
        user_virtual = [
            pl
            for pid, pl in rt.metadata.playlists.items()
            if isinstance(pl, dict) and not pid.startswith("ext_yt_pl_")
        ]
        yt_playlists = (
            await rt.catalog.providers.get_ytmusic_curated_playlists(rt.metadata)
            if rt.config.feed.blend_cloud_albums
            else []
        )
        uid = (params.get("u") or "admin").strip().lower() or "admin"
        taste_mixes = list_virtual_mix_playlists(
            rt.taste,
            rt.metadata,
            owner=params.get("u") or "Cadence",
            user_id=uid,
        )
        seen_ids = {str(pl.get("id")) for pl in local_playlists}
        merged = [*local_playlists]
        for extra in (*taste_mixes, *user_virtual, *yt_playlists):
            pid = str(extra.get("id") or "")
            if pid and pid not in seen_ids:
                seen_ids.add(pid)
                merged.append(extra)

        return subsonic_response(
            {"playlists": {"playlist": merged}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getPlaylist", methods=["GET", "POST"])
    @router.api_route("/rest/getPlaylist.view", methods=["GET", "POST"])
    async def get_playlist(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        pid = params.get("id") or ""
        fmt = params.get("f")
        callback = params.get("callback")
        client_key = params.get("c") or "Cadence"

        uid = (params.get("u") or "admin").strip().lower() or "admin"
        if pid in MIX_DEFINITIONS:
            entries = build_virtual_mix_entries(pid, rt.taste, rt.metadata, limit=30, user_id=uid)
            rt.precache.on_browse_container(client_key, [str(e["id"]) for e in entries if e.get("id")])
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            info = MIX_DEFINITIONS[pid]
            return subsonic_response(
                {
                    "playlist": {
                        "id": pid,
                        "name": info["name"],
                        "comment": info["comment"],
                        "owner": params.get("u") or "Cadence",
                        "public": True,
                        "songCount": len(entries),
                        "duration": sum(int(e.get("duration") or 0) for e in entries),
                        "created": now_iso,
                        "changed": now_iso,
                        "coverArt": entries[0].get("coverArt") if entries else "",
                        "entry": entries,
                    }
                },
                fmt=fmt,
                callback=callback,
            )

        if pid.startswith("ext_yt_pl_"):
            browse_id = pid.removeprefix("ext_yt_pl_")
            title, sub, songs = await rt.catalog.providers.browse_ytmusic_playlist(browse_id, pid, rt.metadata)
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            pl_meta = rt.metadata.playlists.get(pid) or {}
            rt.precache.on_browse_container(client_key, [str(s["id"]) for s in songs])
            return subsonic_response(
                {
                    "playlist": {
                        "id": pid,
                        "name": title,
                        "comment": sub,
                        "owner": "YouTube Music",
                        "public": True,
                        "songCount": len(songs),
                        "duration": sum(int(s.get("duration") or 0) for s in songs),
                        "created": pl_meta.get("created") or now_iso,
                        "changed": now_iso,
                        "coverArt": pl_meta.get("coverArt") or f"ext_cov_yt_pl_{browse_id}",
                        "entry": songs,
                    }
                },
                fmt=fmt,
                callback=callback,
            )

        if pid in rt.metadata.playlists or pid in rt.metadata.user_playlist_tracks:
            pl_meta = rt.metadata.playlists.get(pid) or {"id": pid, "name": "Playlist"}
            track_ids = list(rt.metadata.user_playlist_tracks.get(pid) or pl_meta.get("tracks") or [])
            entries = [rt.metadata.tracks[tid] for tid in track_ids if tid in rt.metadata.tracks]
            rt.precache.on_browse_container(client_key, [str(e["id"]) for e in entries])
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            return subsonic_response(
                {
                    "playlist": {
                        "id": pid,
                        "name": pl_meta.get("name") or "Playlist",
                        "comment": pl_meta.get("comment") or "",
                        "owner": pl_meta.get("owner") or params.get("u") or "admin",
                        "public": True,
                        "songCount": len(entries),
                        "duration": sum(int(e.get("duration") or 0) for e in entries),
                        "created": pl_meta.get("created") or now_iso,
                        "changed": pl_meta.get("changed") or now_iso,
                        "coverArt": pl_meta.get("coverArt") or (entries[0].get("coverArt") if entries else ""),
                        "entry": entries,
                    }
                },
                fmt=fmt,
                callback=callback,
            )

        if rt.config.library_mode == "native":
            native_pl = lq.query_playlist(rt.library, pid, uid)
            if native_pl is not None:
                return subsonic_response({"playlist": native_pl}, fmt=fmt, callback=callback)
            return subsonic_response(
                status="failed",
                error={"code": 70, "message": "Playlist not found"},
                fmt=fmt,
                callback=callback,
            )

        return await rt.proxy.forward(request)

    # ------------------------------------------------------------------
    # Album & Artist Details (+ P1 Pre-Caching Hook on getAlbum)
    # ------------------------------------------------------------------

    @router.api_route("/rest/getAlbum", methods=["GET", "POST"])
    @router.api_route("/rest/getAlbum.view", methods=["GET", "POST"])
    async def get_album(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        album_id = params.get("id") or ""
        fmt = params.get("f")
        callback = params.get("callback")
        client_key = params.get("c") or "Cadence"
        providers = rt.catalog.providers

        if album_id.startswith("ext_yt_al_"):
            album_meta = rt.metadata.albums.get(album_id)
            songs: list[dict[str, Any]] = []
            if isinstance(album_meta, dict) and album_meta.get("tracks"):
                songs = [rt.metadata.tracks[tid] for tid in album_meta["tracks"] if tid in rt.metadata.tracks]

            if not songs:
                raw_id = album_id.removeprefix("ext_yt_al_")
                browse_id = (album_meta or {}).get("browseId") or (raw_id if raw_id.startswith("MPREb_") else None)
                if browse_id:
                    songs = await providers.browse_ytmusic_album(browse_id, album_id, rt.metadata)
                elif len(raw_id) == 11:
                    single = await providers.resolve_direct_youtube_track(raw_id, rt.metadata)
                    if single:
                        songs = [single]
                else:
                    try:
                        query_str = bytes.fromhex(raw_id).decode("utf-8")
                    except ValueError:
                        query_str = ""
                    if query_str:
                        _, _, _, _ = build_blended_search_results(
                            canonical_query=query_str,
                            local_songs=[],
                            local_albums=[],
                            local_artists=[],
                            apple_songs=[],
                            apple_albums=[],
                            dz_tracks=[],
                            dz_albums=[],
                            dz_artists=[],
                            yt_videos=await providers.query_youtube_videos(query_str, limit=20),
                            direct_track=None,
                            metadata=rt.metadata,
                        )
                        refreshed = rt.metadata.albums.get(album_id) or {}
                        songs = [rt.metadata.tracks[tid] for tid in refreshed.get("tracks", []) if tid in rt.metadata.tracks]

            eff = dict(album_meta) if isinstance(album_meta, dict) else {
                "id": album_id,
                "name": "YouTube",
                "title": "YouTube",
                "artist": "YouTube Music",
                "artistId": "ext_yt_ar_hub",
                "coverArt": "ext_cov_yt_logo",
                "year": datetime.now(timezone.utc).year,
                "genre": "YouTube",
            }
            eff["songCount"] = len(songs)
            eff["duration"] = sum(int(s.get("duration") or 0) for s in songs)
            if isinstance(album_meta, dict):
                album_meta["tracks"] = [s["id"] for s in songs]
                album_meta["songCount"] = len(songs)
                album_meta["duration"] = eff["duration"]
                rt.metadata.dirty = True

            rt.precache.on_browse_container(client_key, [str(s["id"]) for s in songs])
            return subsonic_response({"album": {**eff, "song": songs}}, fmt=fmt, callback=callback)

        if album_id.startswith("ext_it_al_"):
            raw_coll_id = album_id.removeprefix("ext_it_al_")
            coll, apple_songs = await providers.lookup_apple_collection(raw_coll_id)
            if coll or apple_songs:
                album_title = coll.get("collectionName") or (rt.metadata.albums.get(album_id) or {}).get("title") or "Album"
                artist_name = coll.get("artistName") or (rt.metadata.albums.get(album_id) or {}).get("artist") or "Unknown"
                songs = [apple_song_to_subsonic(t, rt.metadata) for t in apple_songs if t.get("trackId")]
                album_meta = register_virtual_album(
                    rt.metadata,
                    {
                        "id": album_id,
                        "name": album_title,
                        "title": album_title,
                        "artist": artist_name,
                        "artistId": f"ext_ar_{coll.get('artistId') or ''}",
                        "coverArt": f"ext_cov_it_{raw_coll_id}",
                        "songCount": len(songs),
                        "duration": sum(int(s.get("duration") or 0) for s in songs),
                        "year": _parse_year(coll.get("releaseDate")),
                        "genre": coll.get("primaryGenreName") or "Music",
                        "coverUrl": upgrade_itunes_artwork(coll.get("artworkUrl100")),
                    },
                )
                rt.precache.on_browse_container(client_key, [str(s["id"]) for s in songs])
                return subsonic_response({"album": {**album_meta, "song": songs}}, fmt=fmt, callback=callback)

        if album_id.startswith("ext_al_"):
            raw_dz_id = album_id.removeprefix("ext_al_")
            album_data, full_tracks = await asyncio.gather(
                providers.get_deezer_album(raw_dz_id),
                providers.get_full_album_tracks(raw_dz_id),
            )
            if album_data or full_tracks:
                songs = [
                    deezer_song_to_subsonic(
                        t,
                        rt.metadata,
                        album_override=album_data,
                        genre_fallback="Pop",
                    )
                    for t in full_tracks
                    if t.get("id")
                ]
                dz_artist = album_data.get("artist") or {}
                album_meta = register_virtual_album(
                    rt.metadata,
                    {
                        "id": album_id,
                        "name": album_data.get("title") or "Album",
                        "title": album_data.get("title") or "Album",
                        "artist": dz_artist.get("name") or "Unknown",
                        "artistId": f"ext_ar_{dz_artist.get('id') or raw_dz_id}",
                        "coverArt": f"ext_cov_{raw_dz_id}",
                        "songCount": len(songs),
                        "duration": album_data.get("duration") or sum(int(s.get("duration") or 0) for s in songs),
                        "year": _parse_year(album_data.get("release_date")),
                        "genre": resolve_genre_name(((album_data.get("genres") or {}).get("data") or [{}])[0].get("name"), "Pop"),
                        "coverUrl": album_data.get("cover_xl") or album_data.get("cover_big"),
                        **({"releaseTypes": rt_list} if (rt_list := _normalize_release_types(album_data.get("record_type"))) else {}),
                    },
                )
                rt.precache.on_browse_container(client_key, [str(s["id"]) for s in songs])
                return subsonic_response({"album": {**album_meta, "song": songs}}, fmt=fmt, callback=callback)

        # Local album -> enrich any missing cloud tracks if found on Deezer
        if rt.config.library_mode == "native":
            local_album = lq.query_album_detail(
                rt.library,
                album_id,
                user_id=(params.get("u") or "admin").strip().lower() or "admin",
            )
        else:
            local_data = await rt.proxy.query_json("/rest/getAlbum.view", params=_nav_json_pairs(pairs))
            local_album = (local_data or {}).get("subsonic-response", {}).get("album")
        if isinstance(local_album, dict) and local_album.get("name"):
            local_songs = list(local_album.get("song") or [])
            _, dz_albums, _ = await providers.search_deezer_all(
                f"{local_album.get('artist', '')} {local_album.get('name', '')}".strip()
            )
            if dz_albums and dz_albums[0].get("id"):
                dz_id = str(dz_albums[0]["id"])
                album_data, full_tracks = await asyncio.gather(
                    providers.get_deezer_album(dz_id),
                    providers.get_full_album_tracks(dz_id),
                )
                local_titles = {str(s.get("title") or "").lower().strip() for s in local_songs}
                missing = [
                    deezer_song_to_subsonic(t, rt.metadata, album_override=album_data or dz_albums[0])
                    for t in full_tracks
                    if t.get("id") and str(t.get("title") or "").lower().strip() not in local_titles
                ]
                merged_songs = [*local_songs, *missing]
                rt.precache.on_browse_container(client_key, [str(s["id"]) for s in missing])
                return subsonic_response(
                    {
                        "album": {
                            **local_album,
                            "songCount": len(merged_songs),
                            "song": merged_songs,
                        }
                    },
                    fmt=fmt,
                    callback=callback,
                )
            return subsonic_response({"album": local_album}, fmt=fmt, callback=callback)

        return await rt.proxy.forward(request)

    @router.api_route("/rest/getArtist", methods=["GET", "POST"])
    @router.api_route("/rest/getArtist.view", methods=["GET", "POST"])
    async def get_artist(request: Request) -> Response:
        rt = request.app.state.runtime
        params, pairs = await extract_subsonic_params(request)
        artist_id = params.get("id") or ""
        fmt = params.get("f")
        callback = params.get("callback")
        providers = rt.catalog.providers

        if artist_id.startswith("ext_ar_"):
            dz_artist = await _resolve_deezer_artist(rt, artist_id)
            raw_dz_id = str(dz_artist["id"]) if dz_artist and not dz_artist.get("isApple") else None
            artist_name = (dz_artist or {}).get("name") or (rt.metadata.artists.get(artist_id) or {}).get("name") or "Artist"
            artist_photo = (dz_artist or {}).get("picture_xl") or (dz_artist or {}).get("picture_big") or (rt.metadata.artists.get(artist_id) or {}).get("artistImageUrl")

            releases = await providers.get_full_artist_albums(raw_dz_id) if raw_dz_id else []
            if not releases:
                raw_apple_id = artist_id.removeprefix("ext_ar_")
                apple_albums = await providers.lookup_apple_artist_albums(raw_apple_id)
                releases = [
                    {
                        "id": al.get("collectionId"),
                        "title": al.get("collectionName"),
                        "release_date": (al.get("releaseDate") or "2024-01-01")[:10],
                        "genre_name": al.get("primaryGenreName"),
                        "cover_xl": upgrade_itunes_artwork(al.get("artworkUrl100")),
                        "nb_tracks": al.get("trackCount") or 1,
                        "isApple": True,
                    }
                    for al in apple_albums
                ]

            albums = _format_deezer_artist_albums(rt, releases, artist_id=artist_id, artist_name=artist_name)
            cover_art = albums[0]["coverArt"] if albums else (f"ext_cov_ar_{raw_dz_id}" if raw_dz_id else artist_id)
            rt.metadata.artists[artist_id] = {
                "id": artist_id,
                "name": artist_name,
                "artistImageUrl": artist_photo,
                "coverArt": cover_art,
            }
            if artist_photo:
                rt.metadata.cover_url_map[artist_id] = artist_photo
                rt.metadata.cover_url_map.setdefault(cover_art, artist_photo)

            return subsonic_response(
                {
                    "artist": {
                        "id": artist_id,
                        "name": artist_name,
                        "coverArt": cover_art,
                        "artistImageUrl": artist_photo,
                        "albumCount": len(albums),
                        "album": albums,
                    }
                },
                fmt=fmt,
                callback=callback,
            )

        # Local artist enrichment
        if rt.config.library_mode == "native":
            local_artist = lq.query_artist_detail(
                rt.library,
                artist_id,
                user_id=(params.get("u") or "admin").strip().lower() or "admin",
            )
        else:
            local_data = rewrite_upstream_urls_in_obj(
                await rt.proxy.query_json("/rest/getArtist.view", params=_nav_json_pairs(pairs)),
                rt.proxy.base_url,
                get_public_base_url(request),
            )
            local_artist = (local_data or {}).get("subsonic-response", {}).get("artist")
        if isinstance(local_artist, dict) and local_artist.get("name"):
            artist_name = str(local_artist["name"])
            dz = await providers.search_deezer_artist(artist_name)
            if dz and dz.get("id"):
                raw_id = str(dz["id"])
                full_artist, releases = await asyncio.gather(
                    providers.get_deezer_artist(raw_id),
                    providers.get_full_artist_albums(raw_id),
                )
                artist_photo = (full_artist or dz).get("picture_xl") or (full_artist or dz).get("picture_big") or local_artist.get("artistImageUrl")
                local_albums = [
                    {**la, "genre": resolve_genre_name(la.get("genre"), "Music")}
                    for la in (local_artist.get("album") or [])
                ]
                local_titles = {str(a.get("name") or a.get("title") or "").lower().strip() for a in local_albums}
                filtered = [r for r in releases if str(r.get("title") or "").lower().strip() not in local_titles]
                default_year = int(local_albums[0].get("year") or 2024) if local_albums else 2024
                synth_albums = _format_deezer_artist_albums(
                    rt,
                    filtered,
                    artist_id=artist_id,
                    artist_name=artist_name,
                    default_year=default_year,
                )
                merged = [*local_albums, *synth_albums]
                cover_art = local_albums[0].get("coverArt") if local_albums else (synth_albums[0]["coverArt"] if synth_albums else f"ext_cov_ar_{raw_id}")
                rt.metadata.artists[artist_id] = {
                    "id": artist_id,
                    "name": artist_name,
                    "artistImageUrl": artist_photo,
                    "coverArt": cover_art,
                }
                return subsonic_response(
                    {
                        "artist": {
                            **local_artist,
                            "artistImageUrl": artist_photo,
                            "coverArt": cover_art,
                            "albumCount": len(merged),
                            "album": merged,
                        }
                    },
                    fmt=fmt,
                    callback=callback,
                )
            return subsonic_response({"artist": local_artist}, fmt=fmt, callback=callback)

        return await rt.proxy.forward(request)

    @router.api_route("/rest/getArtistInfo", methods=["GET", "POST"])
    @router.api_route("/rest/getArtistInfo.view", methods=["GET", "POST"])
    @router.api_route("/rest/getArtistInfo2", methods=["GET", "POST"])
    @router.api_route("/rest/getArtistInfo2.view", methods=["GET", "POST"])
    async def get_artist_info(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        artist_id = params.get("id") or ""
        is_v2 = request.url.path.endswith(("getArtistInfo2", "getArtistInfo2.view"))
        resp_key = "artistInfo2" if is_v2 else "artistInfo"

        dz_artist = await _resolve_deezer_artist(rt, artist_id)
        raw_id = str(dz_artist["id"]) if dz_artist and not dz_artist.get("isApple") else None
        resolved_name = (dz_artist or {}).get("name") or (rt.metadata.artists.get(artist_id) or {}).get("name")
        photo = (dz_artist or {}).get("picture_xl") or (dz_artist or {}).get("picture_big") or (rt.metadata.artists.get(artist_id) or {}).get("artistImageUrl")

        if raw_id:
            related = await rt.catalog.providers.get_deezer_artist_related(raw_id, limit=15)
            similar: list[dict[str, Any]] = []
            for r in related:
                if not r.get("id"):
                    continue
                sim_id = f"ext_ar_{r['id']}"
                sim_photo = r.get("picture_xl") or r.get("picture_big")
                rt.metadata.artists[sim_id] = {
                    "id": sim_id,
                    "name": r.get("name"),
                    "artistImageUrl": sim_photo,
                    "coverArt": f"ext_cov_ar_{r['id']}",
                }
                if sim_photo:
                    rt.metadata.cover_url_map[sim_id] = sim_photo
                    rt.metadata.cover_url_map[f"ext_cov_ar_{r['id']}"] = sim_photo
                similar.append({"id": sim_id, "name": r.get("name"), "artistImageUrl": sim_photo})

            return subsonic_response(
                {
                    resp_key: {
                        "biography": f"{resolved_name or 'Artist'} — studio albums, EPs, and singles.",
                        "musicBrainzId": "",
                        "lastFmUrl": "",
                        "smallImageUrl": (dz_artist or {}).get("picture_small") or photo,
                        "mediumImageUrl": (dz_artist or {}).get("picture_medium") or photo,
                        "largeImageUrl": photo,
                        "similarArtist": similar,
                    }
                },
                fmt=params.get("f"),
                callback=params.get("callback"),
            )

        if resolved_name and resolved_name != "Artist":
            return subsonic_response(
                {
                    resp_key: {
                        "biography": f"{resolved_name} — studio albums, EPs, and singles.",
                        "musicBrainzId": "",
                        "lastFmUrl": "",
                        "smallImageUrl": photo,
                        "mediumImageUrl": photo,
                        "largeImageUrl": photo,
                        "similarArtist": [],
                    }
                },
                fmt=params.get("f"),
                callback=params.get("callback"),
            )

        if rt.config.library_mode == "native":
            return subsonic_response({"artistInfo2": {}}, fmt=params.get("f"), callback=params.get("callback"))

        return await rt.proxy.forward(request)

    # ------------------------------------------------------------------
    # Song Detail, Similar Songs Radio & Top Songs
    # ------------------------------------------------------------------

    @router.api_route("/rest/getSong", methods=["GET", "POST"])
    @router.api_route("/rest/getSong.view", methods=["GET", "POST"])
    async def get_song(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        track_id = params.get("id") or ""
        if track_id.startswith(("ext_dz_", "ext_it_", "ext_ytv_")):
            track = await rt.streaming.get_or_fetch_virtual_track(track_id)
            if track is not None:
                return subsonic_response({"song": track}, fmt=params.get("f"), callback=params.get("callback"))
        if rt.config.library_mode == "native":
            tr = rt.library.get_track(track_id)
            if tr is not None:
                return subsonic_response({"song": lq.track_to_subsonic(tr)}, fmt=params.get("f"), callback=params.get("callback"))
            return subsonic_response(status="failed", error={"code": 70, "message": "Song not found"}, fmt=params.get("f"), callback=params.get("callback"))
        return await rt.proxy.forward(request)

    @router.api_route("/rest/getArtists", methods=["GET", "POST"])
    @router.api_route("/rest/getArtists.view", methods=["GET", "POST"])
    @router.api_route("/rest/getIndexes", methods=["GET", "POST"])
    @router.api_route("/rest/getIndexes.view", methods=["GET", "POST"])
    async def get_artists_or_indexes(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        uid = (params.get("u") or "admin").strip().lower() or "admin"
        indices = lq.query_artists_index(rt.library, user_id=uid)
        is_idx = request.url.path.endswith(("getIndexes", "getIndexes.view"))
        key = "indexes" if is_idx else "artists"
        return subsonic_response(
            {
                key: {
                    "ignoredArticles": "The El La Los Las Le Les",
                    "lastModified": int(time.time() * 1000),
                    "index": indices,
                }
            },
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getGenres", methods=["GET", "POST"])
    @router.api_route("/rest/getGenres.view", methods=["GET", "POST"])
    async def get_genres(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        return subsonic_response(
            {"genres": {"genre": lq.query_genres(rt.library)}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getSongsByGenre", methods=["GET", "POST"])
    @router.api_route("/rest/getSongsByGenre.view", methods=["GET", "POST"])
    async def get_songs_by_genre(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        uid = (params.get("u") or "admin").strip().lower() or "admin"
        songs = lq.query_songs_by_genre(
            rt.library,
            params.get("genre") or "",
            user_id=uid,
            count=_parse_int(params.get("count"), 50),
            offset=_parse_int(params.get("offset"), 0),
        )
        return subsonic_response(
            {"songsByGenre": {"song": songs}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getMusicFolders", methods=["GET", "POST"])
    @router.api_route("/rest/getMusicFolders.view", methods=["GET", "POST"])
    async def get_music_folders(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        with rt.library._lock:
            rows = rt.library._require_conn().execute(
                "SELECT id, name FROM music_folders ORDER BY id ASC"
            ).fetchall()
        folders = [{"id": int(r["id"]), "name": str(r["name"])} for r in rows] or [{"id": 1, "name": "Music"}]
        return subsonic_response(
            {"musicFolders": {"musicFolder": folders}},
            fmt=params.get("f"),
            callback=params.get("callback"),
        )

    @router.api_route("/rest/getMusicDirectory", methods=["GET", "POST"])
    @router.api_route("/rest/getMusicDirectory.view", methods=["GET", "POST"])
    async def get_music_directory(request: Request) -> Response:
        rt = request.app.state.runtime
        if rt.config.library_mode != "native":
            return await rt.proxy.forward(request)
        params, _ = await extract_subsonic_params(request)
        dir_id = (params.get("id") or "1").strip()
        uid = (params.get("u") or "admin").strip().lower() or "admin"
        directory = lq.query_music_directory(rt.library, dir_id, user_id=uid)
        if directory is None:
            return subsonic_response(
                status="failed",
                error={"code": 70, "message": "Directory not found"},
                fmt=params.get("f"),
                callback=params.get("callback"),
            )
        return subsonic_response({"directory": directory}, fmt=params.get("f"), callback=params.get("callback"))

    @router.api_route("/rest/getSimilarSongs", methods=["GET", "POST"])
    @router.api_route("/rest/getSimilarSongs.view", methods=["GET", "POST"])
    @router.api_route("/rest/getSimilarSongs2", methods=["GET", "POST"])
    @router.api_route("/rest/getSimilarSongs2.view", methods=["GET", "POST"])
    async def get_similar_songs(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        seed_id = params.get("id") or ""
        count = max(1, min(_parse_int(params.get("count"), 25), 50))
        is_v2 = request.url.path.endswith(("getSimilarSongs2", "getSimilarSongs2.view"))
        resp_key = "similarSongs2" if is_v2 else "similarSongs"
        fmt = params.get("f")
        callback = params.get("callback")
        uid = (params.get("u") or "admin").strip().lower() or "admin"

        # Step A: Resolve seed track metadata
        seed_meta = await resolve_seed_metadata(rt, seed_id) if seed_id else {}
        seed_artist = str(seed_meta.get("artist") or "")
        seed_title = str(seed_meta.get("title") or "")

        # Step B: Co-play session graph neighbors + Cached/Fetched Similarity Pool
        candidates: list[dict[str, Any]] = []
        if seed_id:
            for neighbor_id, _weight in rt.taste.get_co_play_neighbors(seed_id, limit=10, user_id=uid):
                neighbor_meta = rt.metadata.tracks.get(neighbor_id)
                if isinstance(neighbor_meta, dict):
                    candidates.append(neighbor_meta)

        pool = await fetch_or_get_similar_pool(rt, seed_id, seed_meta, count=count)
        if pool:
            candidates.extend(pool)

        # Step C: Hybrid Taste Re-Ranking + Diversity + Cooldown Tracking
        ranked = rank_candidates(
            candidates,
            rt.taste,
            seed_track=seed_meta,
            seed_track_id=seed_id or None,
            exploration_bias=0.2,
            session_strict=True,
            jitter=0.4,
            user_id=uid,
        )
        diverse_songs = filter_diverse_tracks(
            ranked,
            max_per_artist=1,
            seed_artist=seed_artist,
            max_seed_artist=1,
            exclude_titles={seed_title} if seed_title else None,
            dedupe_versions=True,
            limit=count,
        )

        if diverse_songs:
            rt.taste.mark_served([str(s.get("id") or "") for s in diverse_songs], user_id=uid)
            return subsonic_response({resp_key: {"song": diverse_songs}}, fmt=fmt, callback=callback)

        if rt.config.library_mode == "native":
            return subsonic_response({resp_key: {"song": []}}, fmt=fmt, callback=callback)

        return await rt.proxy.forward(request)

    @router.api_route("/rest/getTopSongs", methods=["GET", "POST"])
    @router.api_route("/rest/getTopSongs.view", methods=["GET", "POST"])
    async def get_top_songs(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        raw_artist = (params.get("artist") or "").strip()
        artist_ref = params.get("artistId") or params.get("id") or raw_artist
        count = max(1, min(_parse_int(params.get("count"), 50), 50))

        dz_artist = await _resolve_deezer_artist(rt, artist_ref)
        target_id = str(dz_artist["id"]) if dz_artist and not dz_artist.get("isApple") else None
        resolved_name = (dz_artist or {}).get("name") or raw_artist

        tracks = await rt.catalog.providers.get_deezer_artist_top(target_id, limit=count * 2) if target_id else []
        if not tracks and resolved_name:
            tracks = await rt.catalog.providers.search_deezer_tracks_by_artist(resolved_name, limit=count * 2)

        if tracks:
            mapped_songs = [
                deezer_song_to_subsonic(t, rt.metadata, artist_override=resolved_name or "Artist")
                for t in tracks
                if t.get("id")
            ]
            seen_bases: set[str] = set()
            unique_top_songs: list[dict[str, Any]] = []
            for s in mapped_songs:
                base = clean_title_base(s.get("title"))
                if base and base in seen_bases:
                    continue
                if base:
                    seen_bases.add(base)
                unique_top_songs.append(s)
                if len(unique_top_songs) >= count:
                    break

            return subsonic_response(
                {"topSongs": {"song": unique_top_songs}},
                fmt=params.get("f"),
                callback=params.get("callback"),
            )

        if rt.config.library_mode == "native":
            return subsonic_response({"topSongs": {"song": []}}, fmt=params.get("f"), callback=params.get("callback"))

        return await rt.proxy.forward(request)

    # ------------------------------------------------------------------
    # High-Resolution Cover Artwork & Synced LRCLIB Lyrics
    # ------------------------------------------------------------------

    @router.api_route("/rest/getCoverArt", methods=["GET", "HEAD", "POST"])
    @router.api_route("/rest/getCoverArt.view", methods=["GET", "HEAD", "POST"])
    async def get_cover_art(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        cov_id = params.get("id") or ""
        size = _parse_int(params.get("size"), 0) or None
        if cov_id:
            resp = await rt.catalog.artwork.build_cover_response(cov_id, size=size)
            if resp is not None:
                return resp
        if cov_id and not cov_id.startswith("ext_"):
            # Try native LibraryStore embedded/folder artwork first
            art_bytes: bytes | None = None
            art_mime: str | None = None
            tr = rt.library.get_track(cov_id)
            candidate_path: Path | None = Path(str(tr["abs_path"])) if tr and tr.get("abs_path") else None
            if candidate_path is None:
                alb = rt.library.get_album(cov_id)
                if alb:
                    if alb.get("embed_art_path") and Path(str(alb["embed_art_path"])).is_file():
                        candidate_path = Path(str(alb["embed_art_path"]))
                    else:
                        with rt.library._lock:
                            row = rt.library._require_conn().execute(
                                "SELECT abs_path FROM tracks WHERE album_id = ? AND abs_path != '' LIMIT 1",
                                (cov_id,),
                            ).fetchone()
                            if row:
                                candidate_path = Path(str(row["abs_path"]))
            if candidate_path and candidate_path.is_file():
                from cadence_gateway.library.scanner import extract_embedded_art

                extracted = await asyncio.to_thread(extract_embedded_art, candidate_path)
                if extracted:
                    art_bytes, art_mime = extracted
                else:
                    for name in ("cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "front.png"):
                        sidecar = candidate_path.parent / name
                        if sidecar.is_file():
                            art_bytes = await asyncio.to_thread(sidecar.read_bytes)
                            art_mime = "image/png" if sidecar.suffix.lower() == ".png" else "image/jpeg"
                            break
            if art_bytes:
                fitted = await asyncio.to_thread(fit_cover, art_bytes, size)
                return Response(
                    content=fitted,
                    media_type=(art_mime or "image/jpeg") if fitted is art_bytes else _sniff_image_mime(fitted),
                    headers={"Cache-Control": "public, max-age=604800"},
                )

            if rt.config.library_mode == "native":
                return Response(status_code=404)

            # Navidrome fallback when in navidrome mode
            binary = None
            try:
                binary = rt.navidrome_manager.find_binary()
            except Exception:
                binary = None
            data, mime = await asyncio.to_thread(
                nlocal.cover_for_track_id, binary, cov_id
            )
            if data:
                return Response(
                    content=data,
                    media_type=mime or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800"},
                )
        if rt.config.library_mode == "native":
            return Response(status_code=404)
        return await rt.proxy.forward(request)

    @router.api_route("/rest/getLyricsBySongId", methods=["GET", "POST"])
    @router.api_route("/rest/getLyricsBySongId.view", methods=["GET", "POST"])
    @router.api_route("/rest/getLyrics", methods=["GET", "POST"])
    @router.api_route("/rest/getLyrics.view", methods=["GET", "POST"])
    async def get_lyrics(request: Request) -> Response:
        rt = request.app.state.runtime
        params, _ = await extract_subsonic_params(request)
        track_id = params.get("id") or ""
        is_by_id = request.url.path.endswith(("getLyricsBySongId", "getLyricsBySongId.view"))
        fmt = params.get("f")
        callback = params.get("callback")

        artist = (params.get("artist") or "").strip()
        title = (params.get("title") or "").strip()

        if track_id.startswith(("ext_dz_", "ext_it_", "ext_ytv_")):
            track = await rt.streaming.get_or_fetch_virtual_track(track_id)
            if track:
                artist = str(track.get("artist") or artist)
                title = str(track.get("title") or title)
        elif rt.config.library_mode == "native" and track_id:
            tr = rt.library.get_track(track_id)
            if tr:
                artist = str(tr.get("artist") or artist)
                title = str(tr.get("title") or title)

        if track_id.startswith(("ext_dz_", "ext_it_", "ext_ytv_")) or rt.config.library_mode == "native":
            lyrics = await rt.catalog.lyrics.get_lyrics(artist, title) if title else None
            if lyrics and lyrics.get("lines"):
                if is_by_id:
                    return subsonic_response(
                        {
                            "lyricsList": {
                                "structuredLyrics": [
                                    {
                                        "displayArtist": artist,
                                        "displayTitle": title,
                                        "lang": "eng",
                                        "synced": lyrics["synced"],
                                        "line": lyrics["lines"],
                                    }
                                ]
                            }
                        },
                        fmt=fmt,
                        callback=callback,
                    )
                return subsonic_response(
                    {"lyrics": {"artist": artist, "title": title, "value": lyrics["plain"]}},
                    fmt=fmt,
                    callback=callback,
                )

            if is_by_id:
                return subsonic_response({"lyricsList": {"structuredLyrics": []}}, fmt=fmt, callback=callback)
            return subsonic_response({"lyrics": {"value": ""}}, fmt=fmt, callback=callback)

        return await rt.proxy.forward(request)

    return router
