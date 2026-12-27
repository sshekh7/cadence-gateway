"""Embedded FastAPI Web UI, live SSE log buffer, dependency probes, and diagnostics."""

from cadence_gateway.web.logs import LogBufferHandler
from cadence_gateway.web.routes import NavidromeProcessManager, build_web_router

__all__ = [
    "LogBufferHandler",
    "NavidromeProcessManager",
    "build_web_router",
]
