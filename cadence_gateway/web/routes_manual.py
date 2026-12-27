"""REST surface for the manual Soulseek download queue (Search & Download page)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

logger = logging.getLogger(__name__)


class ManualAddBody(BaseModel):
    artist: str = ""
    title: str
    album: str | None = None
    durationSeconds: int | None = None
    trackId: str | None = None


class ManualRunningBody(BaseModel):
    running: bool


class SelectPeerBody(BaseModel):
    index: int | None = None


class YouTubeFallbackBody(BaseModel):
    videoId: str | None = None


def build_manual_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/cadence/manual-queue")
    async def get_queue(request: Request) -> dict:
        rt = request.app.state.runtime
        return rt.manual_queue.snapshot()

    @router.post("/api/cadence/manual-queue/add")
    async def add_to_queue(body: ManualAddBody, request: Request) -> dict:
        rt = request.app.state.runtime
        try:
            item = rt.manual_queue.add(
                artist=body.artist,
                title=body.title,
                album=body.album,
                duration_seconds=body.durationSeconds,
                track_id=body.trackId,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "item": item}

    @router.delete("/api/cadence/manual-queue/{item_id}")
    async def remove_from_queue(item_id: str, request: Request) -> dict:
        rt = request.app.state.runtime
        removed = await rt.manual_queue.cancel_and_remove(item_id)
        return {"ok": removed}

    @router.post("/api/cadence/manual-queue/{item_id}/retry")
    async def retry_queue_item(item_id: str, request: Request) -> dict:
        rt = request.app.state.runtime
        item = rt.manual_queue.retry(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Queue item not found")
        return {"ok": True, "item": item}

    @router.post("/api/cadence/manual-queue/{item_id}/pause")
    async def pause_queue_item(item_id: str, request: Request) -> dict:
        rt = request.app.state.runtime
        item = await rt.manual_queue.pause_item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Queue item not found")
        return {"ok": True, "item": item}

    @router.post("/api/cadence/manual-queue/{item_id}/resume")
    async def resume_queue_item(item_id: str, request: Request) -> dict:
        rt = request.app.state.runtime
        item = rt.manual_queue.resume_item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Queue item not found")
        return {"ok": True, "item": item}

    @router.get("/api/cadence/youtube/search")
    async def search_youtube_candidates(q: str, request: Request) -> dict:
        rt = request.app.state.runtime
        query = (q or "").strip()
        if not query:
            return {"query": "", "results": []}
        videos = await rt.catalog.providers.query_youtube_videos(query, limit=8)
        return {"query": query, "results": videos}

    @router.post("/api/cadence/manual-queue/{item_id}/youtube")
    async def youtube_fallback_item(
        item_id: str,
        request: Request,
        body: YouTubeFallbackBody | None = None,
    ) -> dict:
        rt = request.app.state.runtime
        vid = body.videoId if body else None
        item = await rt.manual_queue.download_youtube_fallback(
            item_id, rt.streaming.ytdlp, video_id=vid
        )
        if item is None:
            raise HTTPException(status_code=404, detail="Queue item not found")
        return {"ok": True, "item": item}

    @router.post("/api/cadence/manual-queue/{item_id}/peer")
    async def select_peer_item(item_id: str, body: SelectPeerBody, request: Request) -> dict:
        rt = request.app.state.runtime
        item = await rt.manual_queue.select_peer(item_id, body.index)
        if item is None:
            raise HTTPException(status_code=404, detail="Queue item not found")
        return {"ok": True, "item": item}

    @router.post("/api/cadence/manual-queue/{item_id}/clear-logs")
    async def clear_item_logs(item_id: str, request: Request) -> dict:
        rt = request.app.state.runtime
        cleared = rt.manual_queue.clear_logs(item_id)
        return {"ok": True, "cleared": cleared}

    @router.post("/api/cadence/manual-queue/clear")
    async def clear_finished(request: Request) -> dict:
        rt = request.app.state.runtime
        removed = rt.manual_queue.clear_finished()
        return {"ok": True, "removed": removed}

    @router.post("/api/cadence/manual-queue/running")
    async def set_running(body: ManualRunningBody, request: Request) -> dict:
        rt = request.app.state.runtime
        await rt.manual_queue.set_running(body.running)
        return {"ok": True, "running": rt.manual_queue.running}

    return router