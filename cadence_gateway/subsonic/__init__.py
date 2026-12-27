"""OpenSubsonic protocol routers and Navidrome reverse proxy."""

from cadence_gateway.subsonic.playqueue import PlayQueueStore
from cadence_gateway.subsonic.proxy import NavidromeProxy
from cadence_gateway.subsonic.routes_catalog import build_catalog_router
from cadence_gateway.subsonic.routes_library import build_library_router
from cadence_gateway.subsonic.routes_stream import build_stream_router
from cadence_gateway.subsonic.routes_system import build_passthrough_router, build_system_router

__all__ = [
    "NavidromeProxy",
    "PlayQueueStore",
    "build_catalog_router",
    "build_library_router",
    "build_passthrough_router",
    "build_stream_router",
    "build_system_router",
]
