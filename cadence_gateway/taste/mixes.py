"""Synthesized virtual smart playlists served natively via OpenSubsonic getPlaylists/getPlaylist."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from cadence_gateway.catalog.blending import clean_search_text, filter_diverse_tracks
from cadence_gateway.store.metadata import MetadataStore
from cadence_gateway.taste.ranker import rank_candidates
from cadence_gateway.taste.store import TasteStore

MIX_DEFINITIONS: dict[str, dict[str, str]] = {
    "cadence_mix_on_repeat": {
        "name": "Cadence: On Repeat",
        "comment": "Your most replayed and completed favorites.",
    },
    "cadence_mix_daily_1": {
        "name": "Cadence: Daily Mix 1",
        "comment": "Personalized blend of your top taste clusters and adjacent discoveries.",
    },
    "cadence_mix_discover": {
        "name": "Cadence: Discover Mix",
        "comment": "Fresh, unplayed tracks tailored to your listening graph.",
    },
}


def _row_to_subsonic_track(row: dict[str, Any], metadata: MetadataStore) -> dict[str, Any] | None:
    tid = str(row.get("track_id") or "")
    if not tid:
        return None
    if tid in metadata.tracks and isinstance(metadata.tracks[tid], dict):
        return metadata.tracks[tid]
    raw_meta = row.get("meta_json")
    if isinstance(raw_meta, str) and raw_meta:
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict) and parsed.get("id"):
                return parsed
        except Exception:
            pass
    if row.get("title"):
        return {
            "id": tid,
            "title": row.get("title") or "Unknown",
            "artist": row.get("artist") or "Unknown Artist",
            "album": row.get("album") or "",
            "genre": row.get("genre") or "Music",
            "duration": int(row.get("duration") or 0),
            "year": int(row.get("year") or 2024) or 2024,
            "isDir": False,
        }
    return None


def build_virtual_mix_entries(
    mix_id: str,
    taste: TasteStore,
    metadata: MetadataStore,
    *,
    limit: int = 30,
    user_id: str = "admin",
) -> list[dict[str, Any]]:
    """Generate the ordered tracklist for a synthesized Cadence smart playlist."""
    if mix_id == "cadence_mix_on_repeat":
        top_rows = taste.get_top_tracks(limit=limit * 2, min_affinity=0.5, user_id=user_id)
        raw_tracks = [t for r in top_rows if (t := _row_to_subsonic_track(r, metadata)) is not None]
        return filter_diverse_tracks(raw_tracks, max_per_artist=2, dedupe_versions=True, limit=limit)

    if mix_id == "cadence_mix_daily_1":
        top_rows = taste.get_top_tracks(limit=30, min_affinity=0.3, user_id=user_id)
        top_tracks = [t for r in top_rows if (t := _row_to_subsonic_track(r, metadata)) is not None]
        sim_pool = taste.get_all_cached_similar_pools(limit=15)
        combined = [*top_tracks, *sim_pool]
        if not combined:
            combined = list(metadata.tracks.values())[: limit * 2]
        ranked = rank_candidates(combined, taste, exploration_bias=0.25, jitter=2.5, user_id=user_id)
        return filter_diverse_tracks(ranked, max_per_artist=2, dedupe_versions=True, limit=limit)

    if mix_id == "cadence_mix_discover":
        sim_pool = taste.get_all_cached_similar_pools(limit=25)
        if not sim_pool:
            top_genres = {clean_search_text(g.get("display_name")) for g in taste.get_top_genres(limit=3, user_id=user_id)}
            sim_pool = [
                t
                for t in metadata.tracks.values()
                if isinstance(t, dict)
                and (not top_genres or clean_search_text(t.get("genre")) in top_genres)
            ][: limit * 3]
        ranked = rank_candidates(sim_pool, taste, exploration_bias=1.0, jitter=3.0, user_id=user_id)
        return filter_diverse_tracks(ranked, max_per_artist=1, dedupe_versions=True, limit=limit)

    return []


def list_virtual_mix_playlists(
    taste: TasteStore,
    metadata: MetadataStore,
    *,
    owner: str = "Cadence",
    user_id: str = "admin",
) -> list[dict[str, Any]]:
    """Return Subsonic playlist summary objects for non-empty synthesized smart mixes."""
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    playlists: list[dict[str, Any]] = []

    for mix_id, info in MIX_DEFINITIONS.items():
        entries = build_virtual_mix_entries(mix_id, taste, metadata, limit=25, user_id=user_id)
        if not entries:
            continue
        playlists.append(
            {
                "id": mix_id,
                "name": info["name"],
                "comment": info["comment"],
                "owner": owner,
                "public": True,
                "songCount": len(entries),
                "duration": sum(int(s.get("duration") or 0) for s in entries),
                "created": now_iso,
                "changed": now_iso,
                "coverArt": entries[0].get("coverArt") or "",
            }
        )
    return playlists
