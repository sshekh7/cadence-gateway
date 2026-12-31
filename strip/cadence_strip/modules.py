"""The plugins on the strip, in the order the strip tries them. Each shows up in Cadence Server with its own switch."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cadence_strip import __version__


@dataclass(frozen=True)
class Module:
    id: str
    name: str
    description: str
    capabilities: tuple[str, ...]
    default_on: bool = True
    settings: tuple[dict[str, Any], ...] = field(default_factory=tuple)


APPLE = Module(
    id="apple",
    name="Apple Music",
    description="Search, full albums, artists and artwork.",
    capabilities=("catalog", "cover_art"),
    settings=(
        {
            "key": "appleCountry",
            "label": "Apple Music country",
            "type": "select",
            "default": "US",
            "description": "The store whose catalog is searched.",
            "options": [
                {"label": label, "value": code}
                for code, label in (
                    ("US", "United States"),
                    ("GB", "United Kingdom"),
                    ("CA", "Canada"),
                    ("AU", "Australia"),
                    ("IN", "India"),
                    ("DE", "Germany"),
                    ("FR", "France"),
                    ("JP", "Japan"),
                    ("BR", "Brazil"),
                    ("MX", "Mexico"),
                )
            ],
        },
    ),
)

DEEZER = Module(
    id="deezer",
    name="Deezer",
    description="Popular songs first, full albums, discographies, artists' top songs and photos.",
    capabilities=("catalog", "cover_art", "discovery"),
)

YOUTUBE = Module(
    id="youtube",
    name="YouTube Music",
    description="Plays any song, songs like the one playing, suggestions as you type, YouTube results in search and playlists.",
    capabilities=("suggestions", "playlists", "discovery"),
    settings=(
        {
            "key": "youtubePlaylists",
            "label": "YouTube Music playlists",
            "type": "select",
            "default": "featured",
            "description": "Which playlists show in Playlists.",
            "options": [
                {"label": "Featured", "value": "featured"},
                {"label": "Charts", "value": "charts"},
                {"label": "Featured and charts", "value": "both"},
                {"label": "None", "value": "none"},
            ],
        },
        {
            "key": "youtubeResults",
            "label": "YouTube results in search",
            "type": "boolean",
            "default": True,
            "description": "An album of YouTube videos for each search, to listen to any video.",
        },
        {
            "key": "youtubeCountry",
            "label": "YouTube Music country",
            "type": "select",
            "default": "US",
            "description": "Whose charts and playlists are shown.",
            "options": APPLE.settings[0]["options"],
        },
    ),
)

JIOSAAVN = Module(
    id="jiosaavn",
    name="JioSaavn",
    description="Plays songs at 320 kbps when JioSaavn has them, before YouTube.",
    capabilities=("catalog",),
)

# The order the strip tries them in. Deezer leads; Apple adds what Deezer lacks.
MODULES: tuple[Module, ...] = (DEEZER, APPLE, YOUTUBE, JIOSAAVN)
ID_PREFIXES = ["gw_"]


def manifest(statuses: dict[str, tuple[str, str]] | None = None) -> dict[str, Any]:
    """manifest.json. `statuses` maps a module to (status, message) when it isn't simply "ok"."""
    statuses = statuses or {}
    capabilities: list[str] = []
    for m in MODULES:
        capabilities.extend(c for c in m.capabilities if c not in capabilities)
    return {
        "id": "cadence-gateway-bridge",
        "name": "Cadence Gateway",
        "version": __version__,
        "apiVersion": 1,
        "description": "Search and play music from Deezer, Apple Music, YouTube Music and more.",
        "author": "Cadence",
        "capabilities": capabilities,
        "idPrefixes": ID_PREFIXES,
        "settingsSchema": [],
        "modules": [
            {
                "id": m.id,
                "name": m.name,
                "description": m.description,
                "capabilities": list(m.capabilities),
                "enabled": m.default_on,
                "status": statuses.get(m.id, ("ok" if m.default_on else "disabled", ""))[0],
                "statusMessage": statuses.get(m.id, ("", ""))[1],
                "settingsSchema": list(m.settings),
            }
            for m in MODULES
        ],
    }
