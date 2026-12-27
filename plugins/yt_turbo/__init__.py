"""yt_turbo: universal fast streaming plugin for the Cadence Smart Gateway."""

from .plugin import PLUGIN_NAME, PLUGIN_VERSION, register
from .turbo import TurboResolution, TurboResolver

__all__ = ["PLUGIN_NAME", "PLUGIN_VERSION", "TurboResolution", "TurboResolver", "register"]