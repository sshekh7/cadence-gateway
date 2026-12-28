"""Relabels parts of a FLAC file's header as it is streamed, so browsers start and jump around in songs quickly.

Two parts slow Chrome down:

- Cover art. It can't decode the picture, and reads about five megabytes looking for more about it before it
  plays anything.
- The seek table, which usually has one entry for every ten seconds. It goes to the entry before the wanted
  moment and downloads everything in between. Without a table it searches for the exact place, which is faster.

Labeling a part as padding changes one byte and nothing else. Every position and the length stay the same.
"""

from __future__ import annotations

_PADDING = 1
_SEEK_TABLE = 3
_PICTURE = 6
_LAST_BLOCK = 0x80


class HeaderRelabeler:
    """Changes a FLAC file as it passes through, starting from its first byte."""

    def __init__(self, user_agent: str = "") -> None:
        self._hidden = (_PICTURE, _SEEK_TABLE) if "Chrome/" in user_agent else (_PICTURE,)
        self._header = bytearray()
        self._skip = 0
        self._started = False
        self._done = False

    def feed(self, chunk: bytes) -> bytes:
        if self._done or not chunk:
            return chunk
        out = bytearray(chunk)
        at = 0
        while at < len(out) and not self._done:
            if self._skip:
                step = min(self._skip, len(out) - at)
                self._skip -= step
                at += step
                continue
            if self._started and not self._header and out[at] & ~_LAST_BLOCK in self._hidden:
                out[at] = out[at] & _LAST_BLOCK | _PADDING
            self._header.append(out[at])
            at += 1
            if len(self._header) < 4:
                continue
            header, self._header = bytes(self._header), bytearray()
            if not self._started:
                self._started = True
                self._done = header != b"fLaC"
            else:
                self._skip = int.from_bytes(header[1:], "big")
                self._done = bool(header[0] & _LAST_BLOCK)
        return bytes(out)


def starts_flac(path: str, status_code: int, content_type: str, content_range: str) -> bool:
    """Whether a reply is a song being streamed from the first byte of a FLAC file."""
    if not path.lower().removesuffix(".view").endswith("/stream") or "flac" not in content_type.lower():
        return False
    return status_code == 200 or (status_code == 206 and content_range.startswith("bytes 0-"))
