"""Unified lifecycle wrapper for cloud catalog providers, artwork proxy, and lyrics."""

from __future__ import annotations

from pathlib import Path

import httpx

from cadence_gateway.catalog.artwork import ArtworkProxy
from cadence_gateway.catalog.debouncer import SearchDebounceCoordinator
from cadence_gateway.catalog.lyrics import LyricsClient
from cadence_gateway.catalog.providers import CatalogProviders
from cadence_gateway.store.metadata import MetadataStore


class CatalogService:
    """Owns pooled HTTP client and coordinates providers, artwork, lyrics, and search debouncing."""

    def __init__(
        self,
        *,
        image_cache_dir: Path,
        cookies_file: Path | None,
        metadata: MetadataStore,
        debounce_ms: int = 350,
    ) -> None:
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=4.0, read=6.0, write=4.0, pool=8.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=12),
        )
        self.providers = CatalogProviders(self._http, cookies_file=cookies_file)
        self.artwork = ArtworkProxy(image_cache_dir, self._http, self.providers, metadata)
        self.lyrics = LyricsClient(self._http)
        self.debouncer = SearchDebounceCoordinator(debounce_ms=debounce_ms)

    async def close(self) -> None:
        await self._http.aclose()
