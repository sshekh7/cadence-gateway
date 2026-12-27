"""Master-quality search ranking, track/album normalization, and local+cloud blending."""

from __future__ import annotations

import random
import re
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any

from cadence_gateway.store.metadata import MetadataStore, resolve_genre_name

_YT_NOISE_RE = re.compile(
    r"\s*[\(\[](?:Official\s*)?(?:Music\s*)?(?:Video|Audio|Lyric\s*Video|Visualizer|HD|4K|Remastered|Official\s*Audio)[\)\]]",
    re.I,
)


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def clean_search_text(value: str | None) -> str:
    """Normalize text for fuzzy artist/title comparisons."""
    if not value:
        return ""
    norm = _strip_accents(str(value))
    cleaned = re.sub(r"[^\w\s]+", " ", norm)
    return " ".join(cleaned.split())


def parse_duration_to_seconds(raw: str | None) -> int:
    """Parse 'M:SS' or 'H:MM:SS' duration labels into integer seconds."""
    if not raw or not isinstance(raw, str):
        return 0
    parts = [p.strip() for p in raw.strip().split(":")]
    if not parts or not all(p.isdigit() for p in parts):
        return 0
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total


def upgrade_itunes_artwork(url: str | None, *, size: int = 1400) -> str | None:
    """Rewrite standard 100x100bb iTunes artwork URLs to high resolution."""
    if not url:
        return None
    return re.sub(r"100x100bb\.jpg$", f"{size}x{size}bb.jpg", url)


def clean_youtube_title_parts(raw_title: str, channel: str) -> tuple[str, str]:
    """Extract clean (artist, title) from standard 'Artist - Title (Official Video)' strings."""
    title = (raw_title or "").strip()
    artist = (channel or "YouTube").strip()
    if " - " in title:
        head, tail = title.split(" - ", 1)
        cleaned_tail = _YT_NOISE_RE.sub("", tail).split("|", 1)[0].strip()
        if head.strip() and cleaned_tail:
            return head.strip(), cleaned_tail
    cleaned_title = _YT_NOISE_RE.sub("", title).strip()
    return artist, cleaned_title or title


def _parse_year(date_str: str | None, default: int = 2024) -> int:
    if date_str and len(date_str) >= 4 and date_str[:4].isdigit():
        yr = int(date_str[:4])
        if yr > 1900:
            return yr
    return default


def score_apple_song(
    song: dict[str, Any],
    canonical_query: str,
    dz_track_map: dict[str, dict[str, Any]],
) -> float:
    """Rank official studio masters #1 using Deezer popularity + keyword guards."""
    score = 100.0
    artist_clean = clean_search_text(song.get("artistName"))
    title_clean = clean_search_text(song.get("trackName"))
    clean_query = clean_search_text(canonical_query)
    query_lower = canonical_query.lower()

    exact_key = f"{artist_clean}:::{title_clean}"
    dz_exact = dz_track_map.get(exact_key)
    dz_artist = dz_track_map.get(artist_clean)

    if dz_exact:
        score += round(float(dz_exact.get("rank") or 0) / 10000.0)
    elif dz_artist:
        score += round(float(dz_artist.get("rank") or 0) / 20000.0)

    raw_title = str(song.get("trackName") or "").lower()
    coll_name = str(song.get("collectionName") or "").lower()

    if "remix" not in query_lower and "remix" in raw_title:
        score -= 30.0
    if "live" not in query_lower and "live" in raw_title:
        score -= 25.0
    if any(bad in raw_title for bad in ("karaoke", "instrumental", "tribute", "cover version", "acoustic version", "piano version")):
        if not any(bad in query_lower for bad in ("karaoke", "instrumental", "tribute", "cover", "acoustic", "piano")):
            score -= 60.0
    if "kidz" in artist_clean:
        score -= 80.0

    if "theme" in query_lower or "soundtrack" in query_lower:
        if "soundtrack" in coll_name or "score" in coll_name:
            score += 50.0

    if title_clean and title_clean == clean_query:
        score += 40.0

    return score


def register_virtual_track(
    metadata: MetadataStore,
    track_meta: dict[str, Any],
) -> dict[str, Any]:
    """Persist track metadata and index its coverArt URL."""
    track_meta.setdefault("lastSeenAt", int(time.time() * 1000))
    metadata.tracks[str(track_meta["id"])] = track_meta
    cover_url = track_meta.get("coverUrl")
    if cover_url:
        if track_meta.get("coverArt"):
            metadata.cover_url_map[str(track_meta["coverArt"])] = cover_url
        metadata.cover_url_map[str(track_meta["id"])] = cover_url
    metadata.dirty = True
    return track_meta


def register_virtual_album(
    metadata: MetadataStore,
    album_meta: dict[str, Any],
) -> dict[str, Any]:
    """Persist album metadata, normalize genre string, ensure releaseTypes, and index its coverArt URL."""
    album_meta["genre"] = resolve_genre_name(album_meta.get("genre"), "Music")
    album_meta.setdefault("lastSeenAt", int(time.time() * 1000))
    if not album_meta.get("releaseTypes"):
        sc = int(album_meta.get("songCount") or 0)
        if sc == 1:
            album_meta["releaseTypes"] = ["Single"]
        elif 2 <= sc <= 3:
            album_meta["releaseTypes"] = ["EP"]
        else:
            album_meta["releaseTypes"] = ["Album"]
    metadata.albums[str(album_meta["id"])] = album_meta
    cover_url = album_meta.get("coverUrl")
    if cover_url:
        if album_meta.get("coverArt"):
            metadata.cover_url_map[str(album_meta["coverArt"])] = cover_url
        metadata.cover_url_map[str(album_meta["id"])] = cover_url
    metadata.dirty = True
    return album_meta


def apple_song_to_subsonic(
    t: dict[str, Any],
    metadata: MetadataStore,
    *,
    dz_artists: list[dict[str, Any]] | None = None,
    matched_deezer_id: Any = None,
) -> dict[str, Any]:
    """Normalize an iTunes track object into a Swift-compatible Subsonic Child."""
    track_id = f"ext_it_{t['trackId']}"
    album_id = f"ext_it_al_{t.get('collectionId') or t['trackId']}"
    cover_id = f"ext_cov_it_{t.get('collectionId') or t['trackId']}"
    artwork_url = upgrade_itunes_artwork(t.get("artworkUrl100"))

    artist_name = str(t.get("artistName") or "Unknown Artist")
    matched_dz = next(
        (a for a in (dz_artists or []) if str(a.get("name") or "").lower() == artist_name.lower()),
        None,
    )
    artist_id = f"ext_ar_{matched_dz['id']}" if matched_dz else f"ext_ar_{t.get('artistId') or t['trackId']}"

    track_meta: dict[str, Any] = {
        "id": track_id,
        "parent": album_id,
        "isDir": False,
        "title": t.get("trackName") or "Track",
        "album": t.get("collectionName") or "Single",
        "artist": artist_name,
        "track": t.get("trackNumber") or 1,
        "discNumber": t.get("discNumber") or 1,
        "year": _parse_year(t.get("releaseDate")),
        "genre": resolve_genre_name(t.get("primaryGenreName"), "Pop"),
        "coverArt": cover_id,
        "size": 8_500_000,
        "contentType": "audio/mpeg",
        "suffix": "mp3",
        "duration": round((t.get("trackTimeMillis") or 210_000) / 1000),
        "bitRate": 320,
        "albumId": album_id,
        "artistId": artist_id,
        "type": "music",
        "previewUrl": t.get("previewUrl"),
        "coverUrl": artwork_url,
        "source": "apple",
        "appleTrackId": t.get("trackId"),
        "isrc": t.get("isrc"),
        "deezerId": matched_deezer_id,
    }
    register_virtual_track(metadata, track_meta)

    photo_url = (
        (matched_dz.get("picture_xl") or matched_dz.get("picture_big")) if matched_dz else artwork_url
    )
    if artist_name:
        metadata.artists[artist_id] = {
            "id": artist_id,
            "name": artist_name,
            "coverArt": cover_id,
            "artistImageUrl": photo_url,
        }
        if photo_url:
            metadata.cover_url_map[artist_id] = photo_url
            metadata.cover_url_map.setdefault(cover_id, photo_url)
    return track_meta


def deezer_song_to_subsonic(
    t: dict[str, Any],
    metadata: MetadataStore,
    *,
    album_override: dict[str, Any] | None = None,
    artist_override: str | None = None,
    genre_fallback: str = "Pop",
) -> dict[str, Any]:
    """Normalize a Deezer track object into a Swift-compatible Subsonic Child."""
    raw_album = album_override if album_override is not None else (t.get("album") or {})
    raw_artist = t.get("artist") or {}
    dz_album_id = raw_album.get("id") or t.get("id")
    dz_artist_id = raw_artist.get("id") or (album_override.get("artist", {}) if album_override else {}).get("id") or t["id"]

    track_id = f"ext_dz_{t['id']}"
    album_id = f"ext_al_{dz_album_id}"
    artist_id = f"ext_ar_{dz_artist_id}"
    cover_id = f"ext_cov_{dz_album_id}"
    cover_url = raw_album.get("cover_xl") or raw_album.get("cover_big") or raw_album.get("cover_medium")

    track_meta: dict[str, Any] = {
        "id": track_id,
        "parent": album_id,
        "isDir": False,
        "title": t.get("title") or "Track",
        "album": raw_album.get("title") or "Single",
        "artist": raw_artist.get("name") or artist_override or "Unknown Artist",
        "track": t.get("track_position") or 1,
        "discNumber": t.get("disk_number") or 1,
        "year": _parse_year(raw_album.get("release_date")),
        "genre": resolve_genre_name(raw_album.get("genre_id"), genre_fallback),
        "coverArt": cover_id,
        "size": 8_500_000,
        "contentType": "audio/mpeg",
        "suffix": "mp3",
        "duration": int(t.get("duration") or 210),
        "bitRate": 320,
        "albumId": album_id,
        "artistId": artist_id,
        "type": "music",
        "previewUrl": t.get("preview"),
        "coverUrl": cover_url,
        "source": "deezer",
        "deezerId": t.get("id"),
    }
    return register_virtual_track(metadata, track_meta)


def build_blended_search_results(
    *,
    canonical_query: str,
    local_songs: list[dict[str, Any]],
    local_albums: list[dict[str, Any]],
    local_artists: list[dict[str, Any]],
    apple_songs: list[dict[str, Any]],
    apple_albums: list[dict[str, Any]],
    dz_tracks: list[dict[str, Any]],
    dz_albums: list[dict[str, Any]],
    dz_artists: list[dict[str, Any]],
    yt_videos: list[dict[str, Any]],
    direct_track: dict[str, Any] | None,
    metadata: MetadataStore,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str]]]:
    """Blend local Navidrome results with Apple, Deezer, and YouTube catalog entries."""
    dz_track_map: dict[str, dict[str, Any]] = {}
    for t in dz_tracks:
        artist_name = (t.get("artist") or {}).get("name")
        exact_key = f"{clean_search_text(artist_name)}:::{clean_search_text(t.get('title'))}"
        if exact_key not in dz_track_map:
            dz_track_map[exact_key] = t
        art_key = clean_search_text(artist_name)
        if art_key and (art_key not in dz_track_map or (dz_track_map[art_key].get("rank") or 0) < (t.get("rank") or 0)):
            dz_track_map[art_key] = t

    synthetic_songs: list[dict[str, Any]] = []
    synthetic_albums: list[dict[str, Any]] = []

    if apple_songs:
        scored = [
            (
                score_apple_song(song, canonical_query, dz_track_map),
                song,
                dz_track_map.get(
                    f"{clean_search_text(song.get('artistName'))}:::{clean_search_text(song.get('trackName'))}"
                ),
            )
            for song in apple_songs
            if song.get("trackId")
        ]
        scored.sort(key=lambda item: item[0], reverse=True)
        for _, t, dz_match in scored:
            synthetic_songs.append(
                apple_song_to_subsonic(
                    t,
                    metadata,
                    dz_artists=dz_artists,
                    matched_deezer_id=dz_match.get("id") if dz_match else None,
                )
            )

        for al in apple_albums:
            coll_id = al.get("collectionId")
            if not coll_id:
                continue
            album_id = f"ext_it_al_{coll_id}"
            cover_id = f"ext_cov_it_{coll_id}"
            artist_name = str(al.get("artistName") or "Unknown Artist")
            matched_dz = next(
                (a for a in dz_artists if str(a.get("name") or "").lower() == artist_name.lower()),
                None,
            )
            artist_id = f"ext_ar_{matched_dz['id']}" if matched_dz else f"ext_ar_{al.get('artistId') or coll_id}"
            synthetic_albums.append(
                register_virtual_album(
                    metadata,
                    {
                        "id": album_id,
                        "name": al.get("collectionName") or "Album",
                        "title": al.get("collectionName") or "Album",
                        "artist": artist_name,
                        "artistId": artist_id,
                        "coverArt": cover_id,
                        "songCount": al.get("trackCount") or 1,
                        "duration": 1800,
                        "year": _parse_year(al.get("releaseDate")),
                        "genre": al.get("primaryGenreName") or "Music",
                        "coverUrl": upgrade_itunes_artwork(al.get("artworkUrl100")),
                        "source": "apple",
                        "appleCollectionId": coll_id,
                    },
                )
            )
    else:
        for t in dz_tracks:
            if t.get("id"):
                synthetic_songs.append(deezer_song_to_subsonic(t, metadata))
        for al in dz_albums:
            al_id = al.get("id")
            if not al_id:
                continue
            album_id = f"ext_al_{al_id}"
            cover_id = f"ext_cov_{al_id}"
            synthetic_albums.append(
                register_virtual_album(
                    metadata,
                    {
                        "id": album_id,
                        "name": al.get("title") or "Album",
                        "title": al.get("title") or "Album",
                        "artist": (al.get("artist") or {}).get("name") or "Unknown Artist",
                        "artistId": f"ext_ar_{(al.get('artist') or {}).get('id') or al_id}",
                        "coverArt": cover_id,
                        "songCount": al.get("nb_tracks") or 1,
                        "duration": 1800,
                        "year": _parse_year(al.get("release_date")),
                        "genre": resolve_genre_name(al.get("genre_id"), "Music"),
                        "coverUrl": al.get("cover_xl") or al.get("cover_big"),
                        "source": "deezer",
                    },
                )
            )

    synthetic_artists: list[dict[str, Any]] = []
    for ar in dz_artists:
        ar_id = ar.get("id")
        if not ar_id:
            continue
        ext_ar_id = f"ext_ar_{ar_id}"
        cov_ar_id = f"ext_cov_ar_{ar_id}"
        photo = ar.get("picture_xl") or ar.get("picture_big") or ar.get("picture_medium") or ar.get("picture")
        artist_meta = {
            "id": ext_ar_id,
            "name": ar.get("name") or "Artist",
            "coverArt": cov_ar_id,
            "artistImageUrl": photo,
        }
        metadata.artists[ext_ar_id] = artist_meta
        if photo:
            metadata.artists[cov_ar_id] = {"id": cov_ar_id, "artistImageUrl": photo, "coverUrl": photo}
            metadata.cover_url_map[cov_ar_id] = photo
            metadata.cover_url_map[ext_ar_id] = photo
        synthetic_artists.append(artist_meta)

    enriched_local_artists: list[dict[str, Any]] = []
    for la in local_artists:
        cover_art = la.get("coverArt")
        artist_img = la.get("artistImageUrl")
        stored = metadata.artists.get(str(la.get("id")))
        if not cover_art and isinstance(stored, dict) and stored.get("coverArt"):
            cover_art = stored["coverArt"]
            artist_img = stored.get("artistImageUrl") or artist_img
        if not cover_art and synthetic_artists:
            ln = str(la.get("name") or "").lower()
            match = next(
                (
                    sa
                    for sa in synthetic_artists
                    if str(sa.get("name") or "").lower() == ln
                    or ln in str(sa.get("name") or "").lower()
                    or str(sa.get("name") or "").lower() in ln
                ),
                synthetic_artists[0],
            )
            if match.get("coverArt"):
                cover_art = match["coverArt"]
                artist_img = match.get("artistImageUrl") or artist_img
        enriched_local_artists.append({**la, "coverArt": cover_art, "artistImageUrl": artist_img})

    # Construct Virtual Album #1 for YouTube video results
    yt_album: dict[str, Any] | None = None
    now_year = datetime.now(timezone.utc).year
    if yt_videos:
        raw_hex = canonical_query.lower().encode("utf-8").hex()
        yt_album_id = f"ext_yt_al_{raw_hex}"
        album_tracks: list[str] = []
        for idx, v in enumerate(yt_videos):
            vid = v["videoId"]
            song_id = f"ext_ytv_{vid}"
            cov_id = f"ext_cov_ytv_{vid}"
            s_artist, s_title = clean_youtube_title_parts(v.get("title") or "Track", v.get("channel") or "YouTube")
            dur = int(v.get("durSec") or 200)
            song_meta = {
                "id": song_id,
                "parent": yt_album_id,
                "isDir": False,
                "title": s_title,
                "album": "YouTube",
                "albumId": yt_album_id,
                "artist": s_artist,
                "artistId": f"ext_yt_ar_{v.get('channelId') or 'hub'}",
                "track": idx + 1,
                "discNumber": 1,
                "year": now_year,
                "genre": "YouTube",
                "coverArt": cov_id,
                "coverUrl": v.get("thumb"),
                "size": round(dur * 16000),
                "contentType": "audio/mp4",
                "suffix": "m4a",
                "duration": dur,
                "bitRate": 160,
                "type": "music",
                "videoId": vid,
                "source": "youtube_video",
            }
            register_virtual_track(metadata, song_meta)
            album_tracks.append(song_id)

        yt_album = register_virtual_album(
            metadata,
            {
                "id": yt_album_id,
                "name": "YouTube",
                "title": "YouTube",
                "artist": "YouTube Video Results",
                "artistId": "ext_yt_ar_hub",
                "coverArt": "ext_cov_yt_logo",
                "songCount": len(album_tracks),
                "duration": sum(int(v.get("durSec") or 0) for v in yt_videos),
                "year": now_year,
                "genre": "YouTube",
                "source": "youtube_video",
                "tracks": album_tracks,
            },
        )

    if direct_track is not None:
        if yt_album is not None:
            if direct_track["id"] not in yt_album["tracks"]:
                yt_album["tracks"].insert(0, direct_track["id"])
                yt_album["songCount"] = len(yt_album["tracks"])
        else:
            yt_album = register_virtual_album(
                metadata,
                {
                    "id": "ext_yt_al_hub",
                    "name": "YouTube",
                    "title": "YouTube",
                    "artist": direct_track.get("artist") or "YouTube",
                    "artistId": direct_track.get("artistId") or "ext_yt_ar_hub",
                    "coverArt": "ext_cov_yt_logo",
                    "songCount": 1,
                    "duration": direct_track.get("duration") or 200,
                    "year": now_year,
                    "genre": "YouTube",
                    "source": "youtube_video",
                    "tracks": [direct_track["id"]],
                },
            )

    local_keys = {f"{s.get('artist', '')}:::{s.get('title', '')}".lower() for s in local_songs}
    filtered_synthetic = [
        s
        for s in synthetic_songs
        if f"{s.get('artist', '')}:::{s.get('title', '')}".lower() not in local_keys
    ]

    if direct_track is not None:
        did = direct_track["id"]
        combined_songs = [
            direct_track,
            *[s for s in local_songs if s.get("id") != did],
            *[s for s in filtered_synthetic if s.get("id") != did],
        ]
    else:
        combined_songs = [*local_songs, *filtered_synthetic]

    combined_albums = [yt_album, *local_albums, *synthetic_albums] if yt_album else [*local_albums, *synthetic_albums]
    combined_artists = [*enriched_local_artists, *synthetic_artists]

    distinct_covers: dict[str, str] = {}
    for item in (*synthetic_songs, *synthetic_albums):
        cid, curl = item.get("coverArt"), item.get("coverUrl")
        if cid and curl and cid not in distinct_covers:
            distinct_covers[str(cid)] = str(curl)
    for ar in synthetic_artists:
        cid, curl = ar.get("coverArt"), ar.get("artistImageUrl")
        if cid and curl and cid not in distinct_covers:
            distinct_covers[str(cid)] = str(curl)

    metadata.dirty = True
    return combined_songs, combined_albums, combined_artists, list(distinct_covers.items())[:12]


def score_local_track(
    track: dict[str, Any],
    starred_song_ids: set[str],
    starred_artist_names: set[str],
    *,
    now_epoch: float | None = None,
) -> float:
    """Calculate affinity score for a local library song based on favorites, plays, ratings, and freshness."""
    score = 50.0
    tid = str(track.get("id") or "")
    raw_artist = clean_search_text(track.get("artist"))

    # 1. Favorited / Starred Signal (+40.0)
    if tid in starred_song_ids or track.get("starred"):
        score += 40.0

    # 2. Artist Affinity (+15.0)
    if raw_artist and raw_artist in starred_artist_names:
        score += 15.0

    # 3. Play Count Curve (+0.0 to +20.0)
    try:
        play_count = int(track.get("playCount") or 0)
    except (ValueError, TypeError):
        play_count = 0
    score += min(20.0, play_count * 2.5)

    # 4. User Rating Signal (-20.0 to +20.0)
    try:
        user_rating = int(track.get("userRating") or 0)
    except (ValueError, TypeError):
        user_rating = 0
    if user_rating > 0:
        score += (user_rating - 3) * 10.0

    # 5. Duration Hygiene
    try:
        dur = int(track.get("duration") or 0)
    except (ValueError, TypeError):
        dur = 0
    if dur > 0:
        if dur < 45:
            score -= 40.0  # Spoken skits, intro tracks, interludes
        elif dur > 900:
            score -= 30.0  # Long DJ sets, podcasts
        elif 120 <= dur <= 360:
            score += 5.0   # Prime standard radio track length

    # 6. Recency Fatigue Penalty (-25.0)
    played_val = track.get("played")
    if played_val and now_epoch is not None:
        played_ts: float | None = None
        if isinstance(played_val, (int, float)):
            played_ts = float(played_val) / 1000.0 if played_val > 1e11 else float(played_val)
        elif isinstance(played_val, str):
            try:
                dt = datetime.fromisoformat(played_val.replace("Z", "+00:00"))
                played_ts = dt.timestamp()
            except Exception:
                pass
        if played_ts and (now_epoch - played_ts) < (3 * 3600):
            score -= 25.0

    # 7. Controlled Jitter (±8.0 points) for shuffle freshness across sessions
    score += random.uniform(-8.0, 8.0)

    return score


_TITLE_CLEAN_RE = re.compile(
    r"\s*[\(\[][^\)\]]*(?:feat\.|featuring|remix|acoustic|live|edit|version|deluxe|extended)[^\)\]]*[\)\]]|\s*-\s*.*?(?:feat\.|featuring|remix|acoustic|live|edit|version).*$",
    re.I,
)


def clean_title_base(title: str | None) -> str:
    """Normalize song title by stripping remix/feat/acoustic noise for version deduplication."""
    if not title:
        return ""
    stripped = _TITLE_CLEAN_RE.sub("", str(title))
    return clean_search_text(stripped)


def filter_diverse_tracks(
    tracks: list[dict[str, Any]],
    *,
    max_per_artist: int = 2,
    seed_artist: str | None = None,
    max_seed_artist: int | None = None,
    exclude_titles: set[str] | None = None,
    dedupe_versions: bool = True,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Deduplicate tracks, suppress redundant remix variants, and enforce strict artist diversity."""
    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    seen_title_bases: set[str] = set()
    artist_counts: dict[str, int] = {}
    selected: list[dict[str, Any]] = []

    norm_seed_artist = clean_search_text(seed_artist) if seed_artist else ""
    effective_max_seed = max_seed_artist if max_seed_artist is not None else max_per_artist
    norm_exclude_titles = {clean_title_base(t) for t in (exclude_titles or set()) if t}

    for t in tracks:
        tid = str(t.get("id") or "")
        if tid and tid in seen_ids:
            continue

        raw_art = t.get("artist")
        raw_tit = t.get("title")
        clean_art = clean_search_text(raw_art)
        clean_tit = clean_search_text(raw_tit)
        base_tit = clean_title_base(raw_tit)

        # 1. Exclude forbidden titles (e.g. the song currently playing)
        if base_tit and base_tit in norm_exclude_titles:
            continue

        # 2. Deduplicate exact artist:::title
        key = f"{clean_art}:::{clean_tit}"
        if key in seen_keys and clean_art and clean_tit:
            continue

        # 3. Deduplicate versions (e.g. Save Your Tears vs Save Your Tears (Remix))
        version_key = f"{clean_art}:::{base_tit}"
        if dedupe_versions and version_key in seen_title_bases and clean_art and base_tit:
            continue

        # 4. Enforce artist caps: seed artist vs other artists
        art_count = artist_counts.get(clean_art, 0)
        is_seed = bool(
            norm_seed_artist and (
                clean_art == norm_seed_artist
                or norm_seed_artist in clean_art
                or clean_art in norm_seed_artist
            )
        )
        allowed_count = effective_max_seed if is_seed else max_per_artist

        if art_count >= allowed_count and clean_art:
            continue

        if tid:
            seen_ids.add(tid)
        if clean_art and clean_tit:
            seen_keys.add(key)
        if clean_art and base_tit:
            seen_title_bases.add(version_key)
        artist_counts[clean_art] = art_count + 1
        selected.append(t)

        if limit is not None and len(selected) >= limit:
            break

    return selected


def interleave_tracks(
    primary: list[dict[str, Any]],
    secondary: list[dict[str, Any]],
    *,
    target_size: int,
) -> list[dict[str, Any]]:
    """Smoothly interleave secondary (discovery) tracks into primary (local) tracks."""
    if not secondary:
        return primary[:target_size]
    if not primary:
        return secondary[:target_size]

    total_avail = len(primary) + len(secondary)
    total_slots = min(target_size, total_avail)

    sec_count = min(len(secondary), max(1, round(total_slots * 0.3)))
    prim_count = total_slots - sec_count
    step = max(2, round(prim_count / max(1, sec_count)))

    result: list[dict[str, Any]] = []
    p_idx = 0
    s_idx = 0

    for i in range(total_slots):
        if (i + 1) % (step + 1) == 0 and s_idx < len(secondary) and len(result) < target_size:
            result.append(secondary[s_idx])
            s_idx += 1
        elif p_idx < len(primary) and len(result) < target_size:
            result.append(primary[p_idx])
            p_idx += 1
        elif s_idx < len(secondary) and len(result) < target_size:
            result.append(secondary[s_idx])
            s_idx += 1

    while len(result) < target_size and p_idx < len(primary):
        result.append(primary[p_idx])
        p_idx += 1

    return result[:target_size]
