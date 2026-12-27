"""In-process Python yt_dlp extractor and HLS fallback downloader."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
import yt_dlp

logger = logging.getLogger(__name__)

_YT_AUTH_COOKIE_NAMES = frozenset({
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "LOGIN_INFO",
})


def has_authenticated_youtube_cookies(cookies_file: Path | None) -> bool:
    """Return True only when Netscape cookies.txt contains real unexpired YouTube login cookies."""
    if not cookies_file or not cookies_file.is_file():
        return False
    now = time.time()
    try:
        raw = cookies_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split("\t")
        if len(parts) < 7:
            continue
        domain, _, _, _, expiry_s, name, value = parts[:7]
        if "youtube.com" not in domain.lower():
            continue
        if name not in _YT_AUTH_COOKIE_NAMES or not value:
            continue
        if expiry_s.isdigit():
            exp = int(expiry_s)
            if exp > 0 and exp <= now:
                continue
        return True
    return False

_RATE_LIMIT_PATTERNS = ("429", "too many requests", "sign in to confirm", "bot", "rate limit")
_PAREN_NOISE_RE = re.compile(
    r"\s*[\(\[]\s*(?:(?:\d{4}|\d+(?:st|nd|rd|th))\s+)?"
    r"(?:remaster(?:ed)?|mix|deluxe|official(?:\s+(?:music\s+)?(?:video|audio))?|lyric(?:s)?|"
    r"visualizer|hq|hd|audio)[^)\]]*[\)\]]",
    re.I,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9 ]+")
_BAD_VERSION_TOKENS = (
    "karaoke",
    "instrumental",
    "tribute",
    "cover",
    "slowed",
    "reverb",
    "nightcore",
    "8d audio",
    "tutorial",
    "lesson",
    "reaction",
    "piano version",
    "guitar cover",
    "drum cover",
    "bass cover",
    "lyrics video",
    "full album",
)
_ALT_VERSION_TOKENS = ("live", "concert", "acoustic", "remix", "sped up", "documentary")


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _norm_yt_text(text: str | None) -> str:
    cleaned = _PAREN_NOISE_RE.sub("", text or "")
    norm = _strip_accents(cleaned)
    cleaned = re.sub(r"[^\w\s]+", " ", norm)
    return " ".join(cleaned.split())


def score_yt_candidate(
    target_artist: str | None,
    target_title: str | None,
    target_duration_sec: int | None,
    entry: dict[str, Any],
    target_album: str | None = None,
    rejected_video_ids: set[str] | list[str] | None = None,
) -> float:
    """Score a flat ytsearch candidate; strictly reject duration mismatches and medleys."""
    cand_id = str(entry.get("id") or "")
    if rejected_video_ids and cand_id in rejected_video_ids:
        return -500.0

    raw_title = str(entry.get("title") or "")
    raw_channel = str(entry.get("channel") or entry.get("uploader") or "")
    c_title = _norm_yt_text(raw_title)
    c_channel = _norm_yt_text(raw_channel)
    t_title = _norm_yt_text(target_title)
    t_artist = _norm_yt_text(target_artist)

    if not c_title or not t_title:
        return -200.0

    # Strict duration guard matching JioSaavn/Soulseek rules (prevents medleys & documentaries).
    raw_dur = entry.get("duration")
    try:
        c_dur = int(float(raw_dur)) if raw_dur is not None else 0
    except (TypeError, ValueError):
        c_dur = 0

    score = 0.0
    if target_duration_sec and target_duration_sec > 0 and c_dur > 0:
        diff = abs(c_dur - target_duration_sec)
        max_tol = (
            min(15.0, max(5.0, target_duration_sec * 0.18))
            if target_duration_sec < 90
            else max(18.0, min(35.0, target_duration_sec * 0.15))
        )
        if diff <= 3:
            score += 65.0
        elif diff <= 10:
            score += 45.0
        elif diff <= max_tol:
            score += 15.0
        else:
            return -200.0

    raw_lower = raw_title.lower()
    target_lower = (target_title or "").lower()

    # Medley/mashup separator check ("Golden Slumbers / Carry That Weight / The End")
    for sep in ("/", "|"):
        if sep in raw_title and sep not in (target_title or ""):
            score -= 65.0
            break

    for tok in _BAD_VERSION_TOKENS:
        if tok in raw_lower and tok not in target_lower:
            score -= 80.0

    for tok in _ALT_VERSION_TOKENS:
        if re.search(rf"\b{re.escape(tok)}\b", raw_lower) and tok not in target_lower:
            score -= 45.0

    if c_title == t_title:
        score += 55.0
    elif t_title in c_title:
        score += 38.0
    else:
        t_words = set(t_title.split())
        c_words = set(c_title.split())
        overlap = len(t_words & c_words) / max(len(t_words), 1)
        if overlap < 0.6:
            return -150.0
        score += overlap * 35.0

    if t_artist:
        combined = f"{c_channel} {c_title}"
        if f"{t_artist} topic" in c_channel or t_artist == c_channel:
            score += 45.0
        elif t_artist in combined:
            score += 32.0
        else:
            a_words = [w for w in t_artist.split() if len(w) > 1]
            if a_words:
                matched = sum(1 for w in a_words if w in combined)
                if matched / len(a_words) < 0.5:
                    score -= 30.0
                else:
                    score += 18.0

    if target_album:
        t_alb = _norm_yt_text(target_album)
        if t_alb and (t_alb in c_title or t_alb in c_channel):
            score += 35.0

    if "official audio" in raw_lower:
        score += 15.0
    elif raw_channel.lower().endswith("- topic"):
        score += 20.0

    return score


def _extract_expire_epoch(url: str) -> float | None:
    try:
        qs = parse_qs(urlparse(url).query)
        exp = qs.get("expire", [None])[0]
        if exp and exp.isdigit():
            return float(exp)
    except Exception:
        pass
    return None


def _pick_best_audio_format(info: dict[str, Any]) -> dict[str, Any]:
    """Select progressive M4A/MP4 audio first (best AVPlayer compatibility), falling back cleanly."""
    if info.get("url") and (info.get("acodec") not in (None, "none") or info.get("vcodec") == "none"):
        # Direct format dict returned by yt-dlp; inspect formats list if richer options exist.
        formats = info.get("formats") or []
    else:
        formats = info.get("formats") or []

    audio_only = [
        f
        for f in formats
        if isinstance(f, dict)
        and f.get("url")
        and f.get("acodec") not in (None, "none")
        and f.get("vcodec") in (None, "none")
    ]
    if audio_only:
        def _rank(fmt: dict[str, Any]) -> tuple[int, int, float]:
            proto = str(fmt.get("protocol") or "")
            is_https = 1 if proto in ("https", "http") else 0
            ext_score = {"m4a": 3, "mp4": 3, "webm": 2, "opus": 2}.get(str(fmt.get("ext") or ""), 1)
            abr = float(fmt.get("abr") or fmt.get("tbr") or 0)
            return (is_https, ext_score, abr)

        audio_only.sort(key=_rank, reverse=True)
        return audio_only[0]

    requested = info.get("requested_downloads") or []
    if requested and isinstance(requested[0], dict) and requested[0].get("url"):
        return requested[0]

    return info


def _pick_best_hls_audio_format(info: dict[str, Any]) -> dict[str, Any] | None:
    """Select the highest-bitrate audio-only HLS (m3u8) format as a resilient fallback."""
    formats = info.get("formats") or []
    hls_candidates: list[dict[str, Any]] = []
    for f in formats:
        if not isinstance(f, dict) or not f.get("url"):
            continue
        proto = str(f.get("protocol") or "").lower()
        if "m3u8" not in proto:
            continue
        if f.get("vcodec") not in (None, "none"):
            continue
        # On yt-dlp visionos responses formats 233/234 often report acodec=None with ext=mp4.
        acodec = f.get("acodec")
        if acodec == "none":
            continue
        hls_candidates.append(f)

    if not hls_candidates:
        return None

    def _hls_rank(fmt: dict[str, Any]) -> tuple[int, float, int]:
        fid = str(fmt.get("format_id") or "")
        # Prefer 234 (high ~129k AAC) over 233 (low ~49k AAC) when bitrate metadata is omitted.
        fid_pref = 2 if fid == "234" else (1 if fid == "233" else 0)
        abr = float(fmt.get("abr") or fmt.get("tbr") or 0)
        has_acodec = 1 if fmt.get("acodec") not in (None, "none") else 0
        return (fid_pref, abr, has_acodec)

    hls_candidates.sort(key=_hls_rank, reverse=True)
    return hls_candidates[0]


@dataclass
class ExtractedYtStream:
    """Extracted stream metadata produced in-process without spawning yt-dlp.exe."""

    video_id: str
    url: str
    http_headers: dict[str, str]
    content_length: int | None
    content_type: str
    suffix: str
    protocol: str
    duration_sec: int | None
    title: str
    expires_at: float
    extract_ms: float
    hls_url: str | None = None
    hls_headers: dict[str, str] | None = None


class YtDlpEngine:
    """Persistent in-process yt_dlp wrapper with URL cache and 429 cooldown state."""

    def __init__(self, cookies_file: Path | None = None) -> None:
        self.cookies_file = cookies_file
        self._url_cache: dict[str, ExtractedYtStream] = {}
        self._cooldown_until: float = 0.0
        self.last_error: str | None = None
        self.last_extract_ms: float = 0.0
        self._cookies_auth_cached: tuple[float, int, bool] | None = None

    @property
    def cookies_authenticated(self) -> bool:
        """Check whether cookies.txt carries valid logged-in YouTube cookies (mtime-cached)."""
        if not self.cookies_file or not self.cookies_file.is_file():
            self._cookies_auth_cached = None
            return False
        try:
            st = self.cookies_file.stat()
        except OSError:
            return False
        if (
            self._cookies_auth_cached is not None
            and self._cookies_auth_cached[0] == st.st_mtime
            and self._cookies_auth_cached[1] == st.st_size
        ):
            return self._cookies_auth_cached[2]
        result = has_authenticated_youtube_cookies(self.cookies_file)
        self._cookies_auth_cached = (st.st_mtime, st.st_size, result)
        return result

    @property
    def in_cooldown(self) -> bool:
        return time.time() < self._cooldown_until

    def cooldown_remaining_sec(self) -> int:
        return max(0, int(self._cooldown_until - time.time()))

    def invalidate(self, key: str) -> None:
        self._url_cache.pop(key, None)

    @contextlib.contextmanager
    def _cookiefile_copy(self, *, allow_cookies: bool):
        """Yield a temporary read-only-safe copy of cookies.txt only when authenticated."""
        if not allow_cookies or not self.cookies_authenticated or not self.cookies_file:
            yield None
            return
        tmp_path: Path | None = None
        try:
            fd, name = tempfile.mkstemp(prefix="cadence_cookies_", suffix=".txt")
            tmp_path = Path(name)
            with open(fd, "wb") as dst, open(self.cookies_file, "rb") as src:
                shutil.copyfileobj(src, dst)
            yield str(tmp_path)
        except OSError:
            yield None
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

    def _base_opts(self, *, cookiefile_path: str | None = None, fmt: str | None = None) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": fmt or "bestaudio[ext=m4a]/bestaudio[ext=mp4]/bestaudio/best",
            "socket_timeout": 10,
            "retries": 2,
            "extract_flat": False,
        }
        if cookiefile_path:
            opts["cookiefile"] = cookiefile_path
        return opts

    def _maybe_trigger_cooldown(self, message: str) -> None:
        lower = message.lower()
        if any(pat in lower for pat in _RATE_LIMIT_PATTERNS):
            self._cooldown_until = time.time() + 120.0
            logger.warning("[YTDLP] Rate-limit/bot signal detected; pre-warm cooldown for 120s")

    def _extract_sync(self, target: str, *, allow_cookies: bool = True) -> ExtractedYtStream:
        t0 = time.perf_counter()
        with self._cookiefile_copy(allow_cookies=allow_cookies) as cookie_copy:
            with yt_dlp.YoutubeDL(self._base_opts(cookiefile_path=cookie_copy)) as ydl:
                info = ydl.extract_info(target, download=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.last_extract_ms = round(elapsed_ms, 1)

        if isinstance(info, dict) and "entries" in info:
            entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
            if not entries:
                raise RuntimeError(f"No YouTube entries found for {target}")
            info = entries[0]

        if not isinstance(info, dict):
            raise RuntimeError(f"Unexpected yt_dlp info result for {target}")

        hls_fmt = _pick_best_hls_audio_format(info)
        hls_url = str(hls_fmt["url"]) if hls_fmt and hls_fmt.get("url") else None
        hls_headers: dict[str, str] | None = None
        if hls_fmt:
            hls_headers = dict(hls_fmt.get("http_headers") or info.get("http_headers") or {})
            hls_headers.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)")

        fmt = _pick_best_audio_format(info)
        url = str(fmt.get("url") or info.get("url") or "")
        if not url and hls_url and hls_fmt is not None:
            fmt = hls_fmt
            url = hls_url
        if not url:
            raise RuntimeError("No stream URL returned by yt_dlp")

        ext = str(fmt.get("ext") or info.get("ext") or "m4a").lower()
        suffix = ".m4a" if ext in ("m4a", "mp4") else (".opus" if ext == "webm" and fmt.get("acodec") == "opus" else f".{ext}")
        mime = "audio/mp4" if suffix == ".m4a" else ("audio/ogg; codecs=opus" if suffix == ".opus" else "audio/webm")
        proto = str(fmt.get("protocol") or info.get("protocol") or "https").lower()

        raw_len = fmt.get("filesize") or fmt.get("filesize_approx") or info.get("filesize")
        content_len = int(raw_len) if raw_len else None

        exp = _extract_expire_epoch(url)
        expires_at = (exp - 300.0) if exp else (time.time() + 3600.0)

        headers = dict(fmt.get("http_headers") or info.get("http_headers") or {})
        headers.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)")

        raw_dur = info.get("duration")
        dur = int(raw_dur) if raw_dur else None

        return ExtractedYtStream(
            video_id=str(info.get("id") or ""),
            url=url,
            http_headers=headers,
            content_length=content_len,
            content_type=mime,
            suffix=suffix,
            protocol=proto,
            duration_sec=dur,
            title=str(info.get("title") or "YouTube Audio"),
            expires_at=expires_at,
            extract_ms=self.last_extract_ms,
            hls_url=hls_url,
            hls_headers=hls_headers,
        )

    def _search_candidates_sync(self, search_target: str) -> list[dict[str, Any]]:
        opts = {**self._base_opts(), "extract_flat": "in_playlist"}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(search_target, download=False)
        if not isinstance(info, dict):
            return []
        return [e for e in (info.get("entries") or []) if isinstance(e, dict) and e.get("id")]

    async def extract(
        self,
        *,
        video_id: str | None = None,
        artist: str | None = None,
        title: str | None = None,
        duration_sec: int | None = None,
        album: str | None = None,
        rejected_video_ids: set[str] | list[str] | None = None,
    ) -> ExtractedYtStream | None:
        """Resolve progressive/HLS YouTube audio stream metadata in-process."""
        if video_id:
            cache_key = f"vid:{video_id}"
        else:
            q = " ".join(p for p in ((artist or "").strip(), (title or "").strip()) if p)
            q_clean = re.sub(r"\s+", " ", q).strip()
            if not q_clean:
                return None
            rej_key = ",".join(sorted(rejected_video_ids or []))
            cache_key = f"q:{q_clean.lower()}:{album.lower() if album else ''}:{duration_sec or 0}:{rej_key}"

        cached = self._url_cache.get(cache_key)
        if cached and cached.expires_at > time.time():
            return cached

        target: str
        t_search_start = time.perf_counter()
        if video_id:
            target = f"https://www.youtube.com/watch?v={video_id}"
        else:
            winner_id: str | None = None
            best_score = -1.0
            queries = [f"ytsearch5:{q_clean} audio", f"ytsearch5:{q_clean}"]
            if album and len(album) <= 25 and not any(k in album.lower() for k in ("single", "ep")):
                queries.insert(0, f"ytsearch5:{q_clean} {album} audio")

            for idx, q_spec in enumerate(queries):
                try:
                    entries = await asyncio.to_thread(self._search_candidates_sync, q_spec)
                except Exception as exc:
                    msg = str(exc)
                    self.last_error = msg
                    self._maybe_trigger_cooldown(msg)
                    logger.warning("[YTDLP] Search failed for %r: %s", q_spec, msg)
                    continue

                for entry in entries:
                    sc = score_yt_candidate(
                        artist,
                        title,
                        duration_sec,
                        entry,
                        target_album=album,
                        rejected_video_ids=rejected_video_ids,
                    )
                    if sc > best_score:
                        best_score = sc
                        winner_id = str(entry["id"])

                # Stop early if the search produced a confident duration-verified hit
                if winner_id and best_score >= (50.0 if duration_sec else 30.0):
                    break

            if not winner_id or best_score < 0:
                logger.warning(
                    "[YTDLP] No YouTube candidate passed relevance/duration guard for %r (%ss)",
                    q_clean,
                    duration_sec or "?",
                )
                return None

            target = f"https://www.youtube.com/watch?v={winner_id}"

        try:
            extracted = await asyncio.to_thread(self._extract_sync, target)
            if not video_id and duration_sec and duration_sec > 0 and extracted.duration_sec:
                max_tol = (
                    min(18.0, max(6.0, duration_sec * 0.20))
                    if duration_sec < 90
                    else max(22.0, min(40.0, duration_sec * 0.15))
                )
                if abs(extracted.duration_sec - duration_sec) > max_tol:
                    logger.warning(
                        "[YTDLP] Rejecting %s duration=%ss vs expected=%ss for %r",
                        extracted.video_id,
                        extracted.duration_sec,
                        duration_sec,
                        target,
                    )
                    return None
            extracted.extract_ms = round((time.perf_counter() - t_search_start) * 1000.0, 1)
            self.last_extract_ms = extracted.extract_ms
            self.last_error = None
            self._url_cache[cache_key] = extracted
            if extracted.video_id:
                self._url_cache[f"vid:{extracted.video_id}"] = extracted
            return extracted
        except Exception as exc:
            msg = str(exc)
            self.last_error = msg
            self._maybe_trigger_cooldown(msg)
            logger.warning("[YTDLP] Extract failed for %r: %s", target, msg)
            return None

    def _download_sync(self, video_id: str, dest_template: Path) -> Path:
        url = f"https://www.youtube.com/watch?v={video_id}"
        attempts: list[dict[str, Any]] = [
            {"format": "234/233/bestaudio[protocol^=m3u8]/bestaudio[ext=m4a]/bestaudio/best"},
            {},
            {"extractor_args": {"youtube": {"player_client": ["android_vr", "tv_embedded", "ios"]}}},
        ]
        last_exc: Exception | None = None
        with self._cookiefile_copy(allow_cookies=True) as cookie_copy:
            for extra in attempts:
                opts = {
                    **self._base_opts(cookiefile_path=cookie_copy, fmt=extra.get("format")),
                    **{k: v for k, v in extra.items() if k != "format"},
                    "outtmpl": str(dest_template),
                    "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}],
                }
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        ydl.download([url])
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    msg = str(exc).lower()
                    if "403" not in msg and "forbidden" not in msg and "not available" not in msg:
                        raise
        if last_exc is not None:
            raise last_exc
        expected = dest_template.with_suffix(".m4a")
        if expected.is_file():
            return expected
        for sibling in dest_template.parent.glob(f"{dest_template.stem}.*"):
            if sibling.is_file() and sibling.stat().st_size > 0:
                return sibling
        raise RuntimeError(f"yt_dlp completed but produced no output file for {video_id}")

    async def download_hls_fast(
        self,
        client: httpx.AsyncClient,
        hls_url: str,
        hls_headers: dict[str, str] | None,
        temp_stem: Path,
        *,
        concurrency: int = 8,
    ) -> Path:
        """Download TS/ADTS HLS audio segments in parallel and remux losslessly to faststart M4A."""
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise RuntimeError("ffmpeg not found on PATH for fast HLS remux")

        hdrs = dict(hls_headers or {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        manifest_res = await client.get(hls_url, headers=hdrs, timeout=12.0)
        manifest_res.raise_for_status()
        manifest_text = manifest_res.text

        if "#EXT-X-KEY" in manifest_text or "#EXT-X-MAP" in manifest_text:
            raise RuntimeError("HLS playlist uses encryption or init map; falling back to yt_dlp")

        raw_lines = [line.strip() for line in manifest_text.splitlines() if line.strip() and not line.startswith("#")]
        if not raw_lines:
            raise RuntimeError("HLS playlist contains zero media segments")

        # Handle master playlists that point to a single variant playlist.
        if len(raw_lines) == 1 and ".m3u8" in raw_lines[0]:
            variant_url = urljoin(hls_url, raw_lines[0])
            variant_res = await client.get(variant_url, headers=hdrs, timeout=12.0)
            variant_res.raise_for_status()
            manifest_text = variant_res.text
            if "#EXT-X-KEY" in manifest_text or "#EXT-X-MAP" in manifest_text:
                raise RuntimeError("HLS variant uses encryption or init map; falling back to yt_dlp")
            raw_lines = [line.strip() for line in manifest_text.splitlines() if line.strip() and not line.startswith("#")]
            hls_url = variant_url

        seg_urls = [urljoin(hls_url, line) for line in raw_lines]
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _fetch_seg(idx: int, seg_url: str) -> tuple[int, bytes]:
            last_err: Exception | None = None
            async with sem:
                for attempt in range(3):
                    try:
                        resp = await client.get(seg_url, headers=hdrs, timeout=15.0)
                        resp.raise_for_status()
                        return idx, resp.content
                    except Exception as exc:
                        last_err = exc
                        if attempt < 2:
                            await asyncio.sleep(0.15 * (attempt + 1))
                assert last_err is not None
                raise last_err

        parts = await asyncio.gather(*(_fetch_seg(i, u) for i, u in enumerate(seg_urls)))
        parts.sort(key=lambda item: item[0])

        temp_stem.parent.mkdir(parents=True, exist_ok=True)
        ts_path = temp_stem.with_suffix(".ts")
        m4a_path = temp_stem.with_suffix(".m4a")
        try:
            def _write_ts() -> None:
                with open(ts_path, "wb") as handle:
                    for _, data in parts:
                        handle.write(data)

            await asyncio.to_thread(_write_ts)

            proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(ts_path),
                "-vn",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                str(m4a_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
            if proc.returncode != 0 or not m4a_path.is_file() or m4a_path.stat().st_size == 0:
                err_txt = (stderr or b"").decode("utf-8", errors="ignore").strip()
                raise RuntimeError(f"ffmpeg remux failed (rc={proc.returncode}): {err_txt}")
            return m4a_path
        except Exception:
            with contextlib.suppress(OSError):
                if m4a_path.exists():
                    m4a_path.unlink()
            raise
        finally:
            with contextlib.suppress(OSError):
                if ts_path.exists():
                    ts_path.unlink()

    async def download_hls_fallback(self, video_id: str, temp_stem: Path) -> Path:
        """Download & remux non-progressive HLS/SABR streams directly in-process."""
        return await asyncio.to_thread(self._download_sync, video_id, temp_stem)

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "version": getattr(yt_dlp.version, "__version__", "unknown"),
            "cookiesAuthenticated": self.cookies_authenticated,
        }
