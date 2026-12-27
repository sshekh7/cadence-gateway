"""Background similarity graph warming and predictive autoplay head pre-caching."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from cadence_gateway.catalog.blending import deezer_song_to_subsonic, filter_diverse_tracks
from cadence_gateway.taste.ranker import rank_candidates

logger = logging.getLogger(__name__)
_MULTI_ARTIST_SPLIT_RE = re.compile(r"\s*(?:,|&|feat\.?|ft\.?|x)\s+", re.I)


async def _resolve_deezer_artist_for_seed(rt: Any, artist_name: str) -> dict[str, Any] | None:
    if not artist_name:
        return None
    try:
        res = await rt.catalog.providers.search_deezer_artist(artist_name)
        if res and res.get("id"):
            return res
        primary = _MULTI_ARTIST_SPLIT_RE.split(artist_name, maxsplit=1)[0].strip()
        if primary and primary != artist_name:
            return await rt.catalog.providers.search_deezer_artist(primary)
        return res
    except Exception:
        return None


async def resolve_seed_metadata(rt: Any, seed_id: str) -> dict[str, Any]:
    """Resolve metadata dict for a virtual or local seed track."""
    if not seed_id:
        return {}
    track_meta = rt.metadata.tracks.get(seed_id)
    if seed_id.startswith("ext_ytv_"):
        vid = seed_id.removeprefix("ext_ytv_")
        meta = dict(track_meta) if isinstance(track_meta, dict) else {"id": seed_id}
        meta.setdefault("videoId", vid)
        return meta
    if seed_id.startswith(("ext_dz_", "ext_it_")):
        track = await rt.streaming.get_or_fetch_virtual_track(seed_id)
        if isinstance(track, dict):
            return dict(track)
        return dict(track_meta) if isinstance(track_meta, dict) else {"id": seed_id}

    # Local Navidrome track
    try:
        nav_data = await rt.proxy.query_json("/rest/getSong.view", params={"id": seed_id, "f": "json"})
        song = (nav_data or {}).get("subsonic-response", {}).get("song")
        if isinstance(song, dict) and song:
            return song
    except Exception:
        pass
    return dict(track_meta) if isinstance(track_meta, dict) else {"id": seed_id}


async def fetch_or_get_similar_pool(
    rt: Any,
    seed_id: str,
    seed_meta: dict[str, Any],
    *,
    count: int = 25,
) -> list[dict[str, Any]]:
    """Return cached similarity pool in <20ms, or fetch YTM Automix + Deezer Radio/Related and cache."""
    if seed_id:
        cached = rt.taste.get_cached_similar(seed_id)
        if cached:
            return cached

    seed_artist = str(seed_meta.get("artist") or "")
    seed_title = str(seed_meta.get("title") or "")
    seed_album = seed_meta.get("album")
    vid = str(seed_meta.get("videoId") or "") or (
        seed_id.removeprefix("ext_ytv_") if seed_id.startswith("ext_ytv_") else ""
    )

    candidates: list[dict[str, Any]] = []

    if not vid and seed_artist and seed_title:
        try:
            match = await rt.streaming.ytmusic.resolve_track(seed_artist, seed_title, seed_album)
            if match and match.video_id:
                vid = match.video_id
                if seed_id in rt.metadata.tracks and isinstance(rt.metadata.tracks[seed_id], dict):
                    rt.metadata.tracks[seed_id]["videoId"] = vid
        except Exception as exc:
            logger.warning("[SIMILAR_SONGS] YTM Automix resolution error for '%s - %s': %s", seed_artist, seed_title, exc)

    if vid:
        try:
            automix_songs = await rt.catalog.providers.get_ytmusic_automix(vid, max(count * 2, 30), rt.metadata)
            if automix_songs:
                candidates.extend(automix_songs)
        except Exception as exc:
            logger.warning("[SIMILAR_SONGS] YTM Automix fetch error: %s", exc)

    if seed_artist and len(candidates) < count:
        dz_artist = await _resolve_deezer_artist_for_seed(rt, seed_artist)
        dz_id = str(dz_artist["id"]) if dz_artist and not dz_artist.get("isApple") else None
        if dz_id:
            try:
                radio = await rt.catalog.providers.get_deezer_artist_radio(dz_id)
                if radio:
                    candidates.extend(
                        [deezer_song_to_subsonic(t, rt.metadata, genre_fallback="Radio") for t in radio if t.get("id")]
                    )
            except Exception:
                pass

            if len(candidates) < count:
                try:
                    related_artists = await rt.catalog.providers.get_deezer_artist_related(dz_id, limit=15)
                    top_tasks = [
                        rt.catalog.providers.get_deezer_artist_top(str(ra["id"]), limit=3)
                        for ra in related_artists
                        if ra.get("id")
                    ]
                    top_results = await asyncio.gather(*top_tasks, return_exceptions=True)
                    for res in top_results:
                        if isinstance(res, list) and res:
                            top_t = res[0]
                            if top_t.get("id"):
                                candidates.append(
                                    deezer_song_to_subsonic(top_t, rt.metadata, genre_fallback="Related")
                                )
                except Exception as exc:
                    logger.warning("[SIMILAR_SONGS] Deezer related artist fan-out error: %s", exc)

    if seed_id and candidates:
        rt.taste.set_cached_similar(seed_id, candidates)

    return candidates


async def warm_track_context_and_autoplay(
    rt: Any,
    track_id: str,
    track_meta: dict[str, Any] | None = None,
) -> None:
    """Background task on track play: ensure metadata, warm similarity cache, and pre-warm top 2 autoplay heads."""
    try:
        meta = track_meta if (isinstance(track_meta, dict) and track_meta.get("title")) else await resolve_seed_metadata(rt, track_id)
        if meta and not track_meta:
            rt.taste.upsert_track_metadata(track_id, meta)

        pool = await fetch_or_get_similar_pool(rt, track_id, meta, count=25)
        if not pool:
            return
        ranked = rank_candidates(pool, rt.taste, seed_track=meta, seed_track_id=track_id, session_strict=True, jitter=0.0)
        diverse = filter_diverse_tracks(
            ranked,
            max_per_artist=1,
            seed_artist=str(meta.get("artist") or "") or None,
            max_seed_artist=1,
            exclude_titles={str(meta.get("title") or "")} if meta.get("title") else None,
            dedupe_versions=True,
            limit=4,
        )
        autoplay_ids = [str(t["id"]) for t in diverse if t.get("id") and str(t["id"]).startswith("ext_")]
        if autoplay_ids:
            rt.precache.schedule_autoplay_heads(autoplay_ids, max_tracks=2)
    except Exception as exc:
        logger.debug("Background similarity/autoplay warm skipped for %s: %s", track_id, exc)
