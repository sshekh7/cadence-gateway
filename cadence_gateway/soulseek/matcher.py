"""Candidate peer file scoring with duration guards and <= 50 MB FLAC preference."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from cadence_gateway.soulseek.sanitizer import clean_album, clean_artist, clean_title

MAX_PREFERRED_FLAC_BYTES = 50 * 1024 * 1024  # 50 MB cap to reject oversized vinyl rips

_STOP_WORDS = frozenset(
    {"the", "a", "an", "and", "or", "in", "on", "at", "to", "for", "of", "with", "by", "feat", "ft"}
)


@dataclass
class SoulseekFile:
    id: str
    username: str
    filename: str
    basename: str
    extension: str
    size_bytes: int
    size_mb: str
    is_lossless: bool
    is_locked: bool = False
    bitrate: int | None = None
    sample_rate: int | None = None
    bit_depth: int | None = None
    length_seconds: int | None = None
    upload_speed: int | None = None
    queue_length: int | None = None


@dataclass
class ScoredSoulseekFile:
    file: SoulseekFile
    score: int
    match_tier: int
    match_reasons: list[str] = field(default_factory=list)


@dataclass
class MatchCriteria:
    artist: str
    title: str
    album: str | None = None
    duration_seconds: int | None = None
    collaborators: list[str] = field(default_factory=list)


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _extract_keywords(text: str) -> list[str]:
    if not text:
        return []
    cleaned = re.sub(r"[^a-z0-9\s]", " ", _strip_accents(text))
    return [w for w in cleaned.split() if len(w) > 1 and w not in _STOP_WORDS]


def score_and_filter_results(
    files: list[SoulseekFile],
    criteria: MatchCriteria,
    tier: int,
) -> list[ScoredSoulseekFile]:
    """Score, filter, and rank peer files for match quality and compact lossless audio."""
    title_kw = _extract_keywords(clean_title(criteria.title))
    artist_kw = _extract_keywords(clean_artist(criteria.artist))
    album_kw = _extract_keywords(clean_album(criteria.album))

    scored: list[ScoredSoulseekFile] = []

    for f in files:
        if f.is_locked:
            continue

        score = 0
        reasons: list[str] = []
        norm_path = _strip_accents(f.filename)
        norm_base = _strip_accents(f.basename)

        # 1. Title keywords match (>= 0.6 required in fallback tiers)
        if title_kw:
            matched_t = [k for k in title_kw if k in norm_base or k in norm_path]
            ratio = len(matched_t) / len(title_kw)
            if ratio == 1.0:
                score += 100
                reasons.append("Exact title match")
            elif ratio >= 0.6:
                score += round(ratio * 80)
                reasons.append(f"Partial title match ({len(matched_t)}/{len(title_kw)})")
            else:
                if tier > 1:
                    continue
                score -= 50

        # 2. Artist & collaborator matching
        has_artist = False
        if artist_kw:
            matched_a = [k for k in artist_kw if k in norm_path]
            if len(matched_a) >= min(len(artist_kw), 2):
                has_artist = True
                score += 80
                reasons.append("Artist match in path")
            elif matched_a:
                score += 40
                reasons.append("Partial artist match")

        has_collab = False
        for collab in criteria.collaborators:
            ckw = _extract_keywords(collab)
            if ckw and sum(1 for k in ckw if k in norm_base or k in norm_path) >= min(len(ckw), 2):
                has_collab = True
                score += 90
                reasons.append(f"Collaborator matched ({collab})")
                break

        # 3. Album keywords match
        has_album = False
        if album_kw:
            matched_al = [k for k in album_kw if k in norm_path]
            if len(matched_al) >= min(len(album_kw), 2):
                has_album = True
                score += 50
                reasons.append("Album match in path")

        # 4. Duration delta guard (diff > 25s or > 15% disqualifies)
        has_duration = False
        if criteria.duration_seconds and criteria.duration_seconds > 0 and f.length_seconds and f.length_seconds > 0:
            diff = abs(criteria.duration_seconds - f.length_seconds)
            dur_ratio = diff / criteria.duration_seconds
            if diff <= 5:
                score += 60
                has_duration = True
                reasons.append(f"Duration matched (+-{diff}s)")
            elif diff <= 12:
                score += 35
                has_duration = True
                reasons.append(f"Duration close (+-{diff}s)")
            elif diff <= 20 and dur_ratio <= 0.10:
                score += 10
                reasons.append(f"Duration acceptable (+-{diff}s)")
            elif diff > 25 or dur_ratio > 0.15:
                continue

        # Tier 2 / Tier 3 guardrails against homonym collisions
        if tier == 2 and not (has_album or has_artist or has_collab or has_duration):
            continue
        if tier >= 3 and not (has_artist or has_collab or has_duration):
            continue

        # 5. Audio quality with strict <= 50 MB FLAC preference (prevents vinyl-rip bloat)
        if f.is_lossless:
            if 0 < f.size_bytes <= MAX_PREFERRED_FLAC_BYTES or f.size_bytes == 0:
                score += 120
                reasons.append(f"Compact lossless ({f.extension}, {f.size_mb})")
                if f.bit_depth and f.bit_depth > 16:
                    score += 20
            else:
                score -= 40
                reasons.append(f"Oversized lossless >50MB penalty ({f.size_mb})")
        elif f.bitrate:
            if f.bitrate >= 320:
                score += 60
                reasons.append("320 kbps MP3")
            elif f.bitrate >= 256:
                score += 35
                reasons.append(f"{f.bitrate} kbps")
            elif f.bitrate < 192:
                score -= 30

        # 6. Peer queue & upload speed
        if f.queue_length == 0:
            score += 40
            reasons.append("Zero queue")
        elif f.queue_length and f.queue_length > 10:
            score -= 30

        if f.upload_speed and f.upload_speed > 500_000:
            score += 15

        scored.append(ScoredSoulseekFile(file=f, score=score, match_tier=tier, match_reasons=reasons))

    scored.sort(key=lambda item: item.score, reverse=True)
    return scored
