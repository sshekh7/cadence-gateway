"""Atomic file and JSON persistence helpers."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any


def atomic_write_bytes(target: Path, data: bytes, create_backup: bool = False) -> None:
    """Write bytes to a sibling temp file, fsync, and atomically replace target."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")

    if create_backup and target.exists() and target.stat().st_size > 0:
        backup_path = target.with_name(f"{target.name}.bak")
        shutil.copy2(target, backup_path)

    try:
        with open(tmp_path, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

        # Windows search/AV indexers can briefly lock newly closed files.
        for attempt in range(4):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.015 * (attempt + 1))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def atomic_write_json(
    target: Path,
    payload: Any,
    *,
    indent: int | None = 2,
    create_backup: bool = False,
) -> None:
    """Serialize payload as UTF-8 JSON and atomically replace target on disk."""
    encoded = json.dumps(payload, indent=indent, ensure_ascii=False).encode("utf-8")
    atomic_write_bytes(target, encoded, create_backup=create_backup)


def read_json_safe(
    target: Path,
    default_factory: Any,
    *,
    fallback_to_backup: bool = True,
) -> tuple[Any, bool]:
    """Load JSON safely, falling back to .bak if primary is missing or corrupted.

    Returns (data, recovered_from_backup).
    """
    candidates = [target]
    if fallback_to_backup:
        candidates.append(target.with_name(f"{target.name}.bak"))

    for index, candidate in enumerate(candidates):
        if not candidate.exists():
            continue
        try:
            if candidate.stat().st_size == 0:
                continue
            with open(candidate, "r", encoding="utf-8") as handle:
                return json.load(handle), index > 0
        except (OSError, json.JSONDecodeError):
            continue

    return default_factory(), False
