"""yt_turbo plugin entrypoint.

Registers the /api/turbo router on the gateway app and wires the resolver into
the live runtime (for audio_cache reuse and diagnostics) once it exists.
"""

from __future__ import annotations

import logging

from cadence_gateway.plugins import PluginContext

from .routes import build_turbo_router
from .turbo import TurboResolver

logger = logging.getLogger(__name__)

PLUGIN_NAME = "yt_turbo"
PLUGIN_VERSION = "1.0.0"


def register(ctx: PluginContext) -> None:
    """Plugin registration hook called by the gateway plugin host."""
    resolver = TurboResolver(ctx.paths, ctx.config)
    router = build_turbo_router(resolver, lambda: getattr(ctx.app.state, "runtime", None))
    ctx.app.include_router(router)
    ctx.on_runtime_ready(lambda runtime: resolver.attach_runtime(runtime))
    logger.info("[yt_turbo] v%s registered; routes at /api/turbo/*", PLUGIN_VERSION)