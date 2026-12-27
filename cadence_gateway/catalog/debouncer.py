"""Search debounce coordinator providing asymmetric 350ms keystroke hold, suggestion bypass, and in-flight cancellation."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DebounceDecision:
    """Outcome of debouncer evaluation for an incoming search query."""

    should_skip_cloud: bool
    is_fast_path: bool
    reason: str


class SearchDebounceCoordinator:
    """Manages search-as-you-type debouncing across multiple connected clients."""

    def __init__(self, debounce_ms: int = 350, suggestion_ttl_sec: float = 30.0) -> None:
        self.debounce_sec = max(0.0, debounce_ms / 1000.0)
        self.suggestion_ttl_sec = suggestion_ttl_sec
        # Maps query_lower -> expires_at (monotonic)
        self._recent_suggestions: dict[str, float] = {}
        # Maps client_key -> { "query": str, "cancel_event": asyncio.Event, "ts": float }
        self._active_sessions: dict[str, dict[str, Any]] = {}
        # Maps client_key -> last_completed_query
        self._last_completed: dict[str, str] = {}

    def record_suggestions(self, suggestions: list[str]) -> None:
        """Register autocomplete suggestions served to clients to enable 0ms fast-paths when clicked."""
        now = time.monotonic()
        # Clean up stale suggestions periodically
        if len(self._recent_suggestions) > 100:
            self._recent_suggestions = {
                k: exp for k, exp in self._recent_suggestions.items() if exp > now
            }

        exp = now + self.suggestion_ttl_sec
        for s in suggestions:
            clean = s.strip().lower()
            if clean:
                self._recent_suggestions[clean] = exp

    def is_recent_suggestion(self, query: str) -> bool:
        """Check if query matches a recently served autocomplete suggestion."""
        now = time.monotonic()
        clean = query.strip().lower()
        exp = self._recent_suggestions.get(clean)
        return exp is not None and exp > now

    async def evaluate(self, client_key: str, query: str) -> DebounceDecision:
        """Evaluate incoming query: cancel previous pending search, check fast-paths, or wait debounce window."""
        clean = query.strip()
        clean_lower = clean.lower()

        # Rule 1: Very short queries (< 3 chars) skip cloud APIs to prevent API spam on 'i', 'in', etc.
        if len(clean) < 3:
            self._supersede_previous(client_key)
            return DebounceDecision(
                should_skip_cloud=True,
                is_fast_path=True,
                reason="short_query_len_under_3",
            )

        # Rule 2: Fast-path for explicit suggestion clicks
        if self.is_recent_suggestion(clean_lower):
            self._supersede_previous(client_key)
            self._last_completed[client_key] = clean_lower
            return DebounceDecision(
                should_skip_cloud=False,
                is_fast_path=True,
                reason="matched_recent_suggestion",
            )

        # Rule 3: Fast-path for re-submitted / duplicate query (e.g. user pressed Enter / Search button)
        last_done = self._last_completed.get(client_key)
        if last_done == clean_lower:
            self._supersede_previous(client_key)
            return DebounceDecision(
                should_skip_cloud=False,
                is_fast_path=True,
                reason="resubmitted_query_enter_key",
            )

        # Rule 4: Freehand typing sequence - cancel previous pending keystroke and wait debounce window
        cancel_event = asyncio.Event()
        self._supersede_previous(client_key)

        session = {
            "query": clean_lower,
            "cancel_event": cancel_event,
            "ts": time.monotonic(),
        }
        self._active_sessions[client_key] = session

        try:
            if self.debounce_sec > 0:
                await asyncio.wait_for(cancel_event.wait(), timeout=self.debounce_sec)
                # If cancel_event was set before timeout, another keystroke arrived!
                logger.debug("Search query '%s' superseded by newer keystroke from %s", clean, client_key)
                return DebounceDecision(
                    should_skip_cloud=True,
                    is_fast_path=False,
                    reason="superseded_by_newer_keystroke",
                )
        except asyncio.TimeoutError:
            # Debounce window elapsed without any new keystroke: user stopped typing!
            pass
        finally:
            curr = self._active_sessions.get(client_key)
            if curr and curr.get("query") == clean_lower:
                self._active_sessions.pop(client_key, None)

        self._last_completed[client_key] = clean_lower
        return DebounceDecision(
            should_skip_cloud=False,
            is_fast_path=False,
            reason="debounce_window_elapsed",
        )

    def _supersede_previous(self, client_key: str) -> None:
        """Signal and remove any in-progress pending session for this client."""
        prev = self._active_sessions.pop(client_key, None)
        if prev:
            event: asyncio.Event = prev.get("cancel_event")
            if event and not event.is_set():
                event.set()
