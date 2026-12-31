"""Search-as-you-type without spending a request on every key, after the gateway's SearchDebounceCoordinator.

- Queries under two characters never go online.
- A query typed shortly after a related one ("kend" then "kendr") waits a moment. If another key arrives in that
  moment, the earlier search is dropped, so a word typed quickly costs one search, not one per letter.
- The first search of a run, and searches that aren't part of typing (the server completing an album, a tapped
  suggestion, Enter pressed again), go at once.
"""

from __future__ import annotations

import asyncio
import time

from cadence_strip.ranking import fold

_TYPING_GAP = 1.5  # Seconds between keys that still count as one run of typing.


class TypingGate:
    def __init__(self, hold: float = 0.3, clock=time.monotonic) -> None:
        self.hold = hold
        self._clock = clock
        self._last: tuple[str, float] | None = None
        self._waiting: dict[str, asyncio.Event] = {}
        self._suggested: dict[str, float] = {}

    def suggested(self, suggestions: list[str]) -> None:
        """Suggestions just shown; tapping one should search at once."""
        now = self._clock()
        self._suggested = {k: t for k, t in self._suggested.items() if now - t < 60} | {
            fold(s).strip(): now for s in suggestions if s.strip()
        }

    async def admit(self, query: str) -> bool:
        """Whether this search should go online. False means a newer key has replaced it."""
        q = " ".join(fold(query).split())
        if len(q) < 2:
            return False
        now = self._clock()
        last = self._last
        self._last = (q, now)
        typing = last is not None and now - last[1] < _TYPING_GAP and q != last[0] and _related(q, last[0])
        for other, event in list(self._waiting.items()):
            if other != q and _related(q, other):
                event.set()  # The person kept typing; that search is no longer wanted.
        if not typing or q in self._suggested or self.hold <= 0:
            return True
        event = self._waiting.setdefault(q, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout=self.hold)
            return False
        except asyncio.TimeoutError:
            return True
        finally:
            if self._waiting.get(q) is event:
                self._waiting.pop(q, None)


def _related(a: str, b: str) -> bool:
    return a.startswith(b) or b.startswith(a)
