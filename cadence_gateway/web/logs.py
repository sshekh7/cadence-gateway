"""In-memory ring buffer logging handler with real-time asyncio SSE subscribers."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from typing import Any


class LogBufferHandler(logging.Handler):
    """Thread-safe circular log buffer feeding /api/cadence/logs and SSE stream."""

    def __init__(self, maxlen: int = 400) -> None:
        super().__init__(level=logging.INFO)
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._seq = 0
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()

        with self._lock:
            self._seq += 1
            entry = {
                "id": self._seq,
                "ts": int(record.created * 1000) if record.created else int(time.time() * 1000),
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            self._entries.append(entry)
            subs = list(self._subscribers)

        for loop, queue in subs:
            if not loop.is_closed():
                loop.call_soon_threadsafe(self._enqueue_drop_oldest, queue, entry)

    @staticmethod
    def _enqueue_drop_oldest(queue: asyncio.Queue[dict[str, Any]], entry: dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(entry)
        except asyncio.QueueFull:
            pass

    def recent(self, limit: int = 150) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 500))
        with self._lock:
            items = list(self._entries)
        return items[-capped:]

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        with self._lock:
            self._subscribers.add((loop, queue))
        return loop, queue

    def unsubscribe(self, token: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]) -> None:
        with self._lock:
            self._subscribers.discard(token)
