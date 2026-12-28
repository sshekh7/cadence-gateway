"""High-resolution cover artwork resolver and disk image_cache proxy."""

from __future__ import annotations

import asyncio
import io
import logging
import re
from pathlib import Path

import httpx
from fastapi import Response
from PIL import Image

from cadence_gateway.catalog.providers import CatalogProviders
from cadence_gateway.store.atomic import atomic_write_bytes
from cadence_gateway.store.metadata import MetadataStore

logger = logging.getLogger(__name__)

_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9._-]")
_SIZE_ITUNES_RE = re.compile(r"\d+x\d+bb\.jpg$")

_IMMUTABLE_HEADERS = {
    "Cache-Control": "public, max-age=31536000, immutable",
    "Access-Control-Allow-Origin": "*",
}


def _sniff_image_mime(data: bytes, content_type_hint: str | None = None) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if content_type_hint and content_type_hint.startswith("image/"):
        return content_type_hint.split(";", 1)[0].strip()
    return "image/jpeg"


def fit_cover(data: bytes, size: int | None) -> bytes:
    """Shrink a cover to at most `size` pixels a side. Returns it unchanged if it already fits."""
    if not size or size <= 0:
        return data
    target = max(32, min(size, 2048))
    try:
        with Image.open(io.BytesIO(data)) as image:
            if max(image.size) <= target:
                return data
            image.draft("RGB", (target, target))  # Lets JPEGs decode at a fraction of full size.
            image.thumbnail((target, target), Image.Resampling.LANCZOS, reducing_gap=2.0)
            out = io.BytesIO()
            if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                image.convert("RGBA").save(out, format="PNG", optimize=True)
            else:
                image.convert("RGB").save(out, format="JPEG", quality=86, optimize=True, progressive=True)
            return out.getvalue()
    except Exception as exc:
        logger.debug("Cover could not be resized: %s", exc)
        return data


class ArtworkProxy:
    """Caches remote cover artwork locally in image_cache/ and serves fast responses."""

    def __init__(
        self,
        image_cache_dir: Path,
        http_client: httpx.AsyncClient,
        providers: CatalogProviders,
        metadata: MetadataStore,
    ) -> None:
        self.image_cache_dir = image_cache_dir
        self.http = http_client
        self.providers = providers
        self.metadata = metadata
        self._locks: dict[str, asyncio.Lock] = {}
        self._prime_sem = asyncio.Semaphore(4)

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _cache_path(self, cache_key: str) -> Path:
        safe = _SAFE_KEY_RE.sub("_", cache_key)
        return self.image_cache_dir / f"{safe}.img"

    def _read_cached(self, path: Path, size: int | None) -> bytes | None:
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if not data:
            return None
        # Older versions stored full-size covers under every size.
        fitted = fit_cover(data, size)
        if fitted is not data:
            self._write(path, fitted)
        return fitted

    def _store_resized(self, original: bytes, path: Path, size: int) -> bytes:
        data = fit_cover(original, size)
        self._write(path, data)
        return data

    def _write(self, path: Path, data: bytes) -> None:
        try:
            self.image_cache_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, data)
        except OSError as exc:
            logger.debug("Cover could not be stored at %s: %s", path, exc)

    async def resolve_cover_url(self, cover_id: str) -> str | None:
        """Resolve coverArt ID or entity ID to a remote image URL."""
        if not cover_id:
            return None

        direct = self.metadata.cover_url_map.get(cover_id)
        if direct and direct != "local_yt_logo":
            return direct

        for coll, field in (
            (self.metadata.tracks, "coverUrl"),
            (self.metadata.albums, "coverUrl"),
            (self.metadata.playlists, "coverUrl"),
            (self.metadata.artists, "artistImageUrl"),
        ):
            item = coll.get(cover_id)
            if isinstance(item, dict) and item.get(field):
                url = str(item[field])
                self.metadata.cover_url_map[cover_id] = url
                return url

        if cover_id.startswith("ext_cov_yt_pl_"):
            pl_id = cover_id.replace("ext_cov_yt_pl_", "ext_yt_pl_", 1)
            pl_url = (self.metadata.playlists.get(pl_id) or {}).get("coverUrl")
            if pl_url:
                self.metadata.cover_url_map[cover_id] = pl_url
                return pl_url

        if cover_id.startswith("ext_cov_yt_al_"):
            al_id = cover_id.replace("ext_cov_yt_al_", "ext_yt_al_", 1)
            al_url = (self.metadata.albums.get(al_id) or {}).get("coverUrl")
            if al_url:
                self.metadata.cover_url_map[cover_id] = al_url
                return al_url

        if cover_id.startswith(("ext_cov_ytv_", "ext_ytv_")):
            vid = cover_id.replace("ext_cov_ytv_", "", 1).replace("ext_ytv_", "", 1)
            if vid:
                url = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                self.metadata.cover_url_map[cover_id] = url
                return url

        if cover_id.startswith("ext_cov_it_"):
            raw_id = cover_id.removeprefix("ext_cov_it_")
            url = await self.providers.lookup_itunes_artwork(raw_id)
            if url:
                self.metadata.cover_url_map[cover_id] = url
                return url

        if cover_id.startswith("ext_cov_ar_"):
            raw_id = cover_id.removeprefix("ext_cov_ar_")
            if raw_id.isdigit():
                url = f"https://api.deezer.com/artist/{raw_id}/image?size=xl"
                self.metadata.cover_url_map[cover_id] = url
                return url

        if cover_id.startswith("ext_cov_") and not cover_id.startswith("ext_cov_yt"):
            raw_id = cover_id.removeprefix("ext_cov_")
            if raw_id.isdigit():
                url = f"https://api.deezer.com/album/{raw_id}/image?size=xl"
                self.metadata.cover_url_map[cover_id] = url
                return url

        return None

    async def get_cover_bytes(self, cover_id: str, *, size: int | None = None) -> tuple[bytes, str] | None:
        """Fetch cover image bytes from disk cache or upstream URL, no bigger than `size` if given."""
        # Check built-in YouTube logo cache first for yt_logo IDs
        if cover_id == "ext_cov_yt_logo":
            logo_file = self.image_cache_dir / "youtube_logo.jpg"
            if logo_file.is_file():
                data = await asyncio.to_thread(logo_file.read_bytes)
                return data, "image/jpeg"

        cache_key = f"{cover_id}_{size}" if size else cover_id
        cached_path = self._cache_path(cache_key)
        if (data := await asyncio.to_thread(self._read_cached, cached_path, size)) is not None:
            return data, _sniff_image_mime(data)

        url = await self.resolve_cover_url(cover_id)
        if not url or url == "local_yt_logo":
            return None

        if size and size > 0 and "mzstatic.com" in url:
            capped = min(max(size, 64), 1400)
            url = _SIZE_ITUNES_RE.sub(f"{capped}x{capped}bb.jpg", url)
        elif size and size > 0:
            # One download serves every size.
            original = await self.get_cover_bytes(cover_id)
            if original is None:
                return None
            data = await asyncio.to_thread(self._store_resized, original[0], cached_path, size)
            return data, _sniff_image_mime(data)

        lock = self._lock_for(cache_key)
        async with lock:
            if (data := await asyncio.to_thread(self._read_cached, cached_path, size)) is not None:
                return data, _sniff_image_mime(data)

            try:
                res = await self.http.get(url, timeout=6.0)
                if res.status_code == 200 and res.content:
                    mime = _sniff_image_mime(res.content, res.headers.get("content-type"))
                    if mime.startswith("image/"):
                        self.image_cache_dir.mkdir(parents=True, exist_ok=True)
                        await asyncio.to_thread(atomic_write_bytes, cached_path, res.content)
                        return res.content, mime
            except Exception as exc:
                logger.debug("Cover fetch failed for %s (%s): %s", cover_id, url, exc)
        return None

    async def build_cover_response(self, cover_id: str, *, size: int | None = None) -> Response | None:
        result = await self.get_cover_bytes(cover_id, size=size)
        if result is None:
            return None
        data, mime = result
        return Response(content=data, status_code=200, media_type=mime, headers=_IMMUTABLE_HEADERS)

    async def prime_covers(self, cover_pairs: list[tuple[str, str]]) -> None:
        """Warm top search covers into image_cache concurrently in the background."""
        async def _one(cid: str) -> None:
            async with self._prime_sem:
                await self.get_cover_bytes(cid)

        await asyncio.gather(*(_one(cid) for cid, _ in cover_pairs), return_exceptions=True)
