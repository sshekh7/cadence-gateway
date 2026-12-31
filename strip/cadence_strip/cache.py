"""Caches. Answers are kept in memory, and optionally on disk so they outlive a restart. Identical lookups that
arrive together share one request."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class DiskStore:
    """A small SQLite table of JSON answers with an expiry time. Any trouble with the file just means a miss."""

    def __init__(self, path: Path, max_rows: int = 50_000) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS answers (key TEXT PRIMARY KEY, expires REAL, value TEXT)")
        self._max = max_rows
        self._writes = 0
        self._db.execute("DELETE FROM answers WHERE expires < ?", (time.time(),))

    def get(self, key: str) -> tuple[bool, Any]:
        try:
            row = self._db.execute("SELECT expires, value FROM answers WHERE key = ?", (key,)).fetchone()
        except sqlite3.Error as exc:
            logger.info("[cache] read failed: %s", exc)
            return False, None
        if row is None or row[0] < time.time():
            return False, None
        try:
            return True, json.loads(row[1])
        except ValueError:
            return False, None

    def set(self, key: str, value: Any, ttl: float) -> None:
        try:
            self._db.execute(
                "INSERT OR REPLACE INTO answers (key, expires, value) VALUES (?, ?, ?)",
                (key, time.time() + ttl, json.dumps(value, separators=(",", ":"))),
            )
            self._writes += 1
            if self._writes % 500 == 0:
                self._db.execute(
                    "DELETE FROM answers WHERE key IN (SELECT key FROM answers ORDER BY expires LIMIT "
                    "max(0, (SELECT count(*) FROM answers) - ?))",
                    (self._max,),
                )
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.info("[cache] write failed: %s", exc)

    def close(self) -> None:
        self._db.close()


class TtlCache:
    def __init__(self, max_items: int = 2000, disk: DiskStore | None = None) -> None:
        self._items: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._running: dict[str, asyncio.Future[Any]] = {}
        self._max = max_items
        self._disk = disk

    def get(self, key: str) -> tuple[bool, Any]:
        hit = self._items.get(key)
        if hit is not None:
            expires, value = hit
            if expires >= time.monotonic():
                self._items.move_to_end(key)
                return True, value
            self._items.pop(key, None)
        if self._disk is not None:
            found, value = self._disk.get(key)
            if found:
                self._remember(key, value, 600.0)
                return True, value
        return False, None

    def _remember(self, key: str, value: Any, ttl: float) -> None:
        self._items[key] = (time.monotonic() + ttl, value)
        self._items.move_to_end(key)
        while len(self._items) > self._max:
            self._items.popitem(last=False)

    def set(self, key: str, value: Any, ttl: float, *, disk: bool = True) -> None:
        self._remember(key, value, ttl)
        if disk and self._disk is not None:
            self._disk.set(key, value, ttl)

    async def get_or_fetch(
        self,
        key: str,
        fetch: Callable[[], Awaitable[Any]],
        ttl: float,
        *,
        empty_ttl: float | None = None,
    ) -> Any:
        """Return a cached value, or fetch it once even when several requests ask at the same moment.

        Empty answers are kept only for `empty_ttl` seconds, and only in memory, so a miss is soon tried again.
        """
        hit, value = self.get(key)
        if hit:
            return value
        running = self._running.get(key)
        if running is not None:
            return await asyncio.shield(running)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._running[key] = future
        try:
            value = await fetch()
        except BaseException as exc:
            future.set_exception(exc)
            future.exception()  # Marks it as seen when nobody else was waiting.
            raise
        finally:
            self._running.pop(key, None)
        future.set_result(value)
        if value:
            self.set(key, value, ttl)
        elif empty_ttl:
            self.set(key, value, empty_ttl, disk=False)
        return value
