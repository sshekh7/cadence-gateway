"""Spotify-style hybrid multi-signal candidate ranker."""

from __future__ import annotations

import math
import random
from typing import Any

from cadence_gateway.catalog.blending import clean_search_text
from cadence_gateway.taste.store import TasteStore


def _parse_int_year(val: Any) -> int:
    try:
        y = int(val or 0)
        return y if 1900 <= y <= 2100 else 0
    except (TypeError, ValueError):
        return 0


def rank_candidates(
    candidates: list[dict[str, Any]],
    taste: TasteStore | None,
    *,
    seed_track: dict[str, Any] | None = None,
    seed_track_id: str | None = None,
    exploration_bias: float = 0.0,
    session_strict: bool = False,
    jitter: float = 3.0,
    now_epoch: float | None = None,
    user_id: str = "admin",
) -> list[dict[str, Any]]:
    """Score and sort candidate tracks using seed vibe, affinity, co-play, novelty, and skip/cooldown penalties."""
    if not candidates:
        return []

    track_ids = [str(c.get("id") or "") for c in candidates if c.get("id")]
    artist_names = [str(c.get("artist") or "") for c in candidates if c.get("artist")]

    ctx = (
        taste.get_ranking_context(
            track_ids,
            artist_names,
            seed_track_id=seed_track_id or (str(seed_track.get("id")) if isinstance(seed_track, dict) and seed_track.get("id") else None),
            now_epoch=now_epoch,
            user_id=user_id,
        )
        if taste is not None
        else {"tracks": {}, "artists": {}, "genres": {}, "co_play": {}, "now": now_epoch or 0.0}
    )

    track_map: dict[str, dict[str, Any]] = ctx["tracks"]
    artist_map: dict[str, dict[str, Any]] = ctx["artists"]
    genre_map: dict[str, dict[str, Any]] = ctx["genres"]
    co_play_map: dict[str, float] = ctx["co_play"]
    now_ts = float(ctx["now"])

    seed_genre = clean_search_text((seed_track or {}).get("genre"))
    seed_year = _parse_int_year((seed_track or {}).get("year"))
    seed_artist_norm = clean_search_text((seed_track or {}).get("artist"))

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, cand in enumerate(candidates):
        if not isinstance(cand, dict):
            continue
        tid = str(cand.get("id") or "")
        art_norm = clean_search_text(cand.get("artist"))
        gen_norm = clean_search_text(cand.get("genre"))
        cand_year = _parse_int_year(cand.get("year"))

        # 1. Upstream / Seed Order Prior (preserves YTM Automix / Deezer Radio acoustic order)
        prior_base = 28.0 if session_strict else 25.0
        prior_step = 1.1 if session_strict else 1.0
        score = max(0.0, prior_base - idx * prior_step)

        t_stat = track_map.get(tid) or {}
        a_stat = artist_map.get(art_norm) or {}
        g_stat = genre_map.get(gen_norm) or {}

        # 0. Hard Ban Filter (console-managed bans never reach any mix/radio output)
        if int(t_stat.get("banned") or 0) == 1 or int(a_stat.get("banned") or 0) == 1:
            continue

        # Manual console boost (track + artist overrides, applied straight to score)
        score += float(t_stat.get("manual_boost") or 0.0) + float(a_stat.get("manual_boost") or 0.0)

        # 2. Personal Affinity (dampened in session_strict mode so global history doesn't hijack genre switches)
        t_aff = float(t_stat.get("decayed_affinity") or 0.0)
        a_aff = float(a_stat.get("decayed_affinity") or 0.0)
        g_aff = float(g_stat.get("affinity_score") or 0.0)
        global_scale = 0.25 if session_strict else 1.0

        if t_aff > 0:
            score += min(18.0, t_aff * 2.5) * global_scale
        if a_aff > 0:
            score += min(14.0, a_aff * 1.8) * global_scale
        if g_aff > 0:
            score += min(6.0, g_aff * 0.6) * global_scale

        if t_stat.get("starred"):
            score += 4.0 if session_strict else 8.0

        # 3. Co-Play Session Graph Boost
        co_weight = co_play_map.get(tid, 0.0)
        if co_weight > 0:
            score += min(24.0, 14.0 * math.log1p(co_weight))

        # 4. Seed Vibe Compatibility (Genre + Era)
        if seed_genre and gen_norm:
            if gen_norm == seed_genre:
                score += 12.0 if session_strict else 8.0
            elif seed_genre in gen_norm or gen_norm in seed_genre:
                score += 6.0 if session_strict else 4.0

        if seed_year and cand_year:
            year_diff = abs(seed_year - cand_year)
            if year_diff <= 4:
                score += 5.0
            elif year_diff <= 10:
                score += 2.0

        # Slight nudge away from repeating seed artist too aggressively unless affinity is high
        if seed_artist_norm and art_norm == seed_artist_norm:
            score -= 4.0

        # 5. Exploration / Novelty Bonus (unplayed tracks)
        play_count = int(t_stat.get("play_count") or 0)
        if play_count == 0:
            score += 5.0 + (exploration_bias * 12.0)
        elif exploration_bias > 0 and play_count > 3:
            score -= exploration_bias * 8.0

        # 6. Negative Signals: Early Skips (lifted when redeemed by a newer completion)
        skip_count = int(t_stat.get("skip_count") or 0)
        if skip_count > 0:
            last_skip = float(t_stat.get("last_skipped_at") or 0.0)
            last_complete = float(t_stat.get("last_completed_at") or 0.0)
            complete_count = int(t_stat.get("complete_count") or 0)
            redeemed = last_complete > last_skip
            effective_skips = max(0, skip_count - complete_count) if redeemed else skip_count
            if effective_skips > 0:
                recent_skip = (not redeemed) and (now_ts - last_skip) < (7 * 86400.0) if last_skip > 0 else False
                score -= effective_skips * (18.0 if recent_skip else 7.0)

        a_skips = int(a_stat.get("skip_count") or 0)
        a_completes = int(a_stat.get("complete_count") or 0)
        if a_skips > a_completes + 1:
            score -= min(18.0, (a_skips - a_completes) * 4.0)

        # 7. Recency Cooldown (tracks actually played recently)
        ts_val = float(t_stat.get("last_played_at") or 0.0)
        if ts_val > 0:
            age = now_ts - ts_val
            if age < 3 * 3600.0:
                score -= 45.0
            elif age < 12 * 3600.0:
                score -= 18.0

        # 8. Duration Hygiene
        try:
            dur = int(cand.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0
        if dur > 0:
            if dur < 45:
                score -= 40.0
            elif dur > 900:
                score -= 30.0
            elif 120 <= dur <= 360:
                score += 4.0

        # 9. Controlled Jitter for Session Freshness
        if jitter > 0:
            score += random.uniform(-jitter, jitter)

        scored.append((score, idx, cand))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored]
