"""What Cadence Server says about one request: the person's settings and which plugins on the strip may answer."""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RequestConfig:
    settings: dict[str, Any] = field(default_factory=dict)
    disabled: frozenset[str] = frozenset()
    enabled: frozenset[str] = frozenset()

    def allows(self, module_id: str, default_on: bool = True) -> bool:
        """Whether a plugin on the strip may answer this request. The server sends this with every request."""
        if module_id in self.disabled:
            return False
        if module_id in self.enabled:
            return True
        return default_on

    def setting(self, key: str, default: Any = None) -> Any:
        value = self.settings.get(key)
        return default if value is None or value == "" else value


def _decode(raw: str) -> Any:
    text = raw.strip()
    if text.startswith("{"):
        return json.loads(text)
    padded = text + "=" * (-len(text) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))


def parse_config(header: str | None) -> RequestConfig:
    """Read X-Cadence-Config (base64url JSON). A broken header counts as no header, never as an error."""
    if not header:
        return RequestConfig()
    try:
        data = _decode(header)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return RequestConfig()
    if not isinstance(data, dict):
        return RequestConfig()

    def ids(key: str) -> frozenset[str]:
        value = data.get(key)
        return frozenset(str(v) for v in value) if isinstance(value, list) else frozenset()

    settings = {k: v for k, v in data.items() if k not in ("disabledModules", "enabledModules")}
    return RequestConfig(settings=settings, disabled=ids("disabledModules"), enabled=ids("enabledModules"))
