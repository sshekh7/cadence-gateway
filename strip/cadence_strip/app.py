"""The strip's web service, speaking Cadence Server's plugin protocol (HTTP Extensions v1)."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from cadence_strip import __version__, modules, playback, ranking
from cadence_strip.cache import DiskStore, TtlCache
from cadence_strip.request_config import RequestConfig, parse_config
from cadence_strip.sources import apple, deezer, youtube
from cadence_strip.sources.apple import AppleBusy, AppleMusic
from cadence_strip.sources.deezer import Deezer, DeezerBusy
from cadence_strip.sources.saavn import JioSaavn, SaavnBusy, SaavnCopy
from cadence_strip.sources.youtube import YouTubeBusy, YouTubeMusic, YouTubePlaylists, YouTubeVideos
from cadence_strip.sources.ytaudio import YouTubeAudio, YouTubeAudioError
from cadence_strip.typing_gate import TypingGate

logger = logging.getLogger(__name__)

_COUNTRY = re.compile(r"^[A-Za-z]{2}$")
_IMAGE_CACHE_ITEMS = 300
_BUSY = (AppleBusy, DeezerBusy, YouTubeBusy, SaavnBusy)
_RADIO_BUDGET = 1.2  # Seconds a radio waits for its songs' Deezer copies: the app gives up after 3.5.
_PICKED_ITEMS = 500  # Songs whose source was just chosen: the player's next range requests skip the lookups.
_MATCH_BUDGET = 3.0  # Seconds a playlist waits for its songs' Deezer copies; the rest are matched in the background.
_MATCH_AT_ONCE = 6
_MATCH_KEY = "ytm3:"  # The number changes whenever matching improves, so old misses are tried again.
_DAY = 24 * 3600.0
_FEW_RELEASES = 3  # A Deezer artist page with fewer releases than this gets Apple's too.


@dataclass
class Strip:
    """Everything the requests share: one connection pool, the caches and the sources."""

    api_key: str = ""
    data_dir: Path | None = None
    typing_hold: float = 0.3
    client: httpx.AsyncClient | None = None
    disk: DiskStore | None = None
    apple: AppleMusic | None = None
    deezer: Deezer | None = None
    youtube: YouTubeMusic | None = None
    playlists: YouTubePlaylists | None = None
    videos: YouTubeVideos | None = None
    saavn: JioSaavn | None = None
    audio: YouTubeAudio | None = None
    media: httpx.AsyncClient | None = None  # Audio downloads, kept apart so they never hold up searches.
    picked: OrderedDict[str, tuple[str, Any]] = field(default_factory=OrderedDict)
    cache: TtlCache | None = None
    background: set[asyncio.Task[Any]] = field(default_factory=set)
    warming: bool = False
    opening: int = 0  # Playlists someone is opening right now; the warm-up waits for them.
    matching: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(_MATCH_AT_ONCE))
    warming_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    gate: TypingGate = field(default_factory=TypingGate)
    images: OrderedDict[str, tuple[bytes, str]] = field(default_factory=OrderedDict)

    async def start(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=8.0, write=8.0, pool=5.0),
            headers={"User-Agent": f"CadenceGateway/{__version__}"},
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
            transport=transport,
        )
        if self.data_dir is not None:
            try:
                self.disk = DiskStore(self.data_dir / "answers.db")
            except Exception as exc:  # A broken cache file must not stop the strip.
                logger.warning("[strip] disk cache unavailable: %s", exc)
        cache = TtlCache(max_items=5000, disk=self.disk)
        self.apple = AppleMusic(self.client, cache)
        self.deezer = Deezer(self.client, cache)
        self.youtube = YouTubeMusic(self.client, cache)
        self.playlists = YouTubePlaylists(self.youtube)
        self.videos = YouTubeVideos(self.youtube)
        self.saavn = JioSaavn(self.client, cache)
        self.audio = YouTubeAudio(self.youtube, cache)
        self.media = httpx.AsyncClient(
            follow_redirects=True,
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=10),
            transport=transport,
        )
        self.cache = cache
        self.gate = TypingGate(hold=self.typing_hold)

    async def stop(self) -> None:
        for task in list(self.background):
            task.cancel()
        if self.client is not None:
            await self.client.aclose()
        if self.media is not None:
            await self.media.aclose()
        if self.disk is not None:
            self.disk.close()

    def statuses(self) -> dict[str, tuple[str, str]]:
        out: dict[str, tuple[str, str]] = {}
        if self.apple is not None and self.apple.busy:
            out["apple"] = ("error", "Apple Music is busy. Trying again in a minute.")
        if self.deezer is not None and self.deezer.busy:
            out["deezer"] = ("error", "Deezer is busy. Trying again shortly.")
        if self.audio is not None and self.audio.busy:
            out["youtube"] = ("error", "YouTube is asking us to slow down. Songs play again in a couple of minutes.")
        if self.youtube is not None and self.youtube.busy:
            out["youtube"] = ("error", "YouTube Music is busy. Trying again shortly.")
        return out

    def owner(self, item_id: str) -> tuple[str, str]:
        """Which plugin on the strip an ID belongs to, and what it is."""
        if kind := apple.kind_of(item_id):
            return "apple", kind
        if kind := deezer.kind_of(item_id):
            return "deezer", kind
        if kind := youtube.kind_of(item_id):
            return "youtube", kind
        return "", ""


def _public(item: dict[str, Any]) -> dict[str, Any]:
    """Drop the strip's own bookkeeping (keys starting with "_"), all the way down."""
    out: dict[str, Any] = {}
    for k, v in item.items():
        if k.startswith("_"):
            continue
        if isinstance(v, list):
            out[k] = [_public(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    return out


def _country(cfg: RequestConfig) -> str:
    value = str(cfg.setting("appleCountry", "US"))
    return value.upper() if _COUNTRY.match(value) else "US"


def _quietly(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()  # Looked at, so asyncio doesn't warn about it.


def _same_length(a: Any, b: Any) -> bool:
    """Two copies of a song last the same, give or take a few seconds (a music video's intro is longer)."""
    a, b = int(a or 0), int(b or 0)
    return bool(a and b) and abs(a - b) <= max(5, 0.04 * max(a, b))


def _youtube_country(cfg: RequestConfig) -> str:
    value = str(cfg.setting("youtubeCountry", "US"))
    return value.upper() if _COUNTRY.match(value) else "US"


def create_app(
    api_key: str = "",
    *,
    data_dir: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    typing_hold: float = 0.3,
) -> FastAPI:
    strip = Strip(api_key=api_key, data_dir=data_dir, typing_hold=typing_hold)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await strip.start(transport)
        try:
            yield
        finally:
            await strip.stop()

    app = FastAPI(title="Cadence Gateway", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.strip = strip

    def authorized(authorization: str | None = Header(default=None)) -> None:
        if not strip.api_key:
            return
        token = (authorization or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token.encode(), strip.api_key.encode()):
            raise HTTPException(status_code=401, detail="Invalid or missing Bearer token.")

    def config(x_cadence_config: str | None = Header(default=None)) -> RequestConfig:
        return parse_config(x_cadence_config)

    @app.exception_handler(HTTPException)
    async def _errors(_: Request, exc: HTTPException) -> JSONResponse:
        codes = {401: "unauthorized", 404: "not_found", 502: "upstream_failed"}
        return JSONResponse(
            {"error": codes.get(exc.status_code, "error"), "message": str(exc.detail)}, status_code=exc.status_code
        )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "modules": {k: v[0] for k, v in strip.statuses().items()}}

    @app.get("/manifest.json", dependencies=[Depends(authorized)])
    async def manifest() -> dict[str, Any]:
        return modules.manifest(strip.statuses())

    # -- search -----------------------------------------------------------------------------------------------------

    @app.get("/catalog/search", dependencies=[Depends(authorized)])
    async def search(
        q: str = Query(default=""),
        type: str = Query(default="all"),
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0, le=500),
        cfg: RequestConfig = Depends(config),
    ) -> Response:
        query = q.strip()
        use_deezer = cfg.allows("deezer") and strip.deezer is not None
        use_apple = cfg.allows("apple") and strip.apple is not None
        # An album of YouTube's video results, for listening to any video. Nothing is fetched until it's opened.
        card = [youtube.results_card(query)] if (
            query and cfg.allows("youtube") and bool(cfg.setting("youtubeResults", True)) and type in ("all", "album") and offset == 0
        ) else []
        if not query or not (use_deezer or use_apple) or not await strip.gate.admit(query):
            if card and query and len(" ".join(query.split())) >= 2 and not (use_deezer or use_apple):
                return JSONResponse({"artists": [], "albums": card, "tracks": []})
            return Response(status_code=204)

        async def from_deezer() -> dict[str, list[dict[str, Any]]]:
            assert strip.deezer is not None
            return await strip.deezer.search(query, limit=limit, offset=offset)

        async def from_apple() -> dict[str, list[dict[str, Any]]]:
            assert strip.apple is not None
            return await strip.apple.search(
                query,
                country=_country(cfg),
                limit=limit,
                offset=offset,
                typed_artist=lambda tracks, albums: ranking.typed_artist_found(query, tracks, albums),
            )

        jobs = [job for on, job in ((use_deezer, from_deezer), (use_apple, from_apple)) if on]  # The strip's order.
        answers = await asyncio.gather(*(job() for job in jobs), return_exceptions=True)
        parts = [a for a in answers if isinstance(a, dict)]
        failures = [a for a in answers if isinstance(a, BaseException) and not isinstance(a, _BUSY)]
        if not parts:
            if card:
                return JSONResponse({"artists": [], "albums": card, "tracks": []})  # YouTube may still have it.
            if failures:
                raise HTTPException(status_code=502, detail=f"No music service answered: {failures[0]}")
            return Response(status_code=204)
        blended = ranking.blend(query, parts)
        wanted = {"all": ("tracks", "albums", "artists"), "track": ("tracks",), "album": ("albums",), "artist": ("artists",)}
        body: dict[str, list[dict[str, Any]]] = {"artists": [], "albums": [], "tracks": []}
        for key in wanted.get(type, wanted["all"]):
            body[key] = [_public(x) for x in blended[key][offset : offset + limit]]
        if card:
            # After the best album, so even a two-album preview shows it.
            body["albums"] = [*body["albums"][:1], *card, *body["albums"][1:]][:limit]
        return JSONResponse(body)

    # -- suggestions ------------------------------------------------------------------------------------------------

    @app.get("/catalog/suggestions", dependencies=[Depends(authorized)])
    async def suggestions(
        q: str = Query(default=""),
        limit: int = Query(default=10, ge=1, le=20),
        cfg: RequestConfig = Depends(config),
    ) -> Response:
        query = q.strip()
        if not query or not cfg.allows("youtube") or strip.youtube is None:
            return Response(status_code=204)
        try:
            found = await strip.youtube.suggestions(query, limit=limit)
        except (*_BUSY, httpx.HTTPError, ValueError) as exc:
            # A suggestion is a nicety: a slow or failed one is a quiet miss, never a failure the server counts.
            logger.info("[strip] suggestions missed for %r: %s", query, exc)
            return Response(status_code=204)
        if not found:
            return Response(status_code=204)
        strip.gate.suggested(found)  # Tapping one of these searches at once.
        return JSONResponse({"suggestions": found})

    # -- playlists --------------------------------------------------------------------------------------------------

    @app.get("/playlists", dependencies=[Depends(authorized)])
    async def playlists(cfg: RequestConfig = Depends(config)) -> Response:
        show = str(cfg.setting("youtubePlaylists", "featured"))
        if not cfg.allows("youtube") or strip.playlists is None or show not in ("featured", "charts", "both"):
            return Response(status_code=204)
        try:
            found = await strip.playlists.listed(show=show, country=_youtube_country(cfg))
        except (*_BUSY, httpx.HTTPError, ValueError) as exc:
            logger.info("[strip] playlists missed: %s", exc)
            return Response(status_code=204)
        if found and not strip.warming and cfg.allows("deezer"):
            _in_background(_warm([p["id"] for p in found], cfg))
        return JSONResponse({"playlists": [_public(p) for p in found]})

    def _in_background(work: Any) -> None:
        task = asyncio.ensure_future(work)
        strip.background.add(task)
        task.add_done_callback(strip.background.discard)

    async def _warm(ids: list[str], cfg: RequestConfig) -> None:
        """Someone looking at the list will likely open one: match their songs now, with Deezer's spare capacity,
        so the playlist opens with every song's album and artist."""
        strip.warming = True
        try:
            for pid in ids:
                assert strip.playlists is not None
                try:
                    found = await strip.playlists.playlist(pid, country=_youtube_country(cfg))
                except (*_BUSY, httpx.HTTPError, ValueError):
                    continue
                if found:
                    await _songs_of(found.get("_songs") or [], cfg, budget=None, waiting=True)
        finally:
            strip.warming = False

    @app.get("/playlists/{playlist_id:path}", dependencies=[Depends(authorized)])
    async def playlist(playlist_id: str, cfg: RequestConfig = Depends(config)) -> Response:
        if youtube.kind_of(playlist_id) != "playlist" or not cfg.allows("youtube") or strip.playlists is None:
            raise HTTPException(status_code=404, detail="Not found.")
        try:
            found = await strip.playlists.playlist(playlist_id, country=_youtube_country(cfg))
        except _BUSY:
            return Response(status_code=204)
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=f"YouTube Music didn't answer: {exc}") from exc
        if not found:
            raise HTTPException(status_code=404, detail="Not found.")
        strip.opening += 1
        try:
            tracks = await _songs_of(found.get("_songs") or [], cfg)
        finally:
            strip.opening -= 1
        body = {**_public(found), "tracks": tracks, "songCount": len(tracks), "duration": sum(t.get("duration") or 0 for t in tracks)}
        return JSONResponse(body)

    async def _songs_of(
        rows: list[dict[str, Any]], cfg: RequestConfig, *, budget: float | None = -1.0, waiting: bool = False
    ) -> list[dict[str, Any]]:
        """Each YouTube song as its Deezer copy where one exists, so its album and artist open like any other song.
        Songs not matched within a few seconds are shown as YouTube songs now and matched for next time."""
        cache = strip.cache
        assert cache is not None
        for row in rows:
            cache.set(f"ytrow:{row['video']}", row, 7 * _DAY)
        use_deezer = cfg.allows("deezer") and strip.deezer is not None

        async def match(row: dict[str, Any]) -> dict[str, Any] | None:
            while waiting and strip.opening:
                await asyncio.sleep(0.25)  # Someone is opening a playlist: theirs goes first.
            async with strip.warming_slots if waiting else strip.matching:  # Separate, so neither holds up the other.
                return await _match(row, warm_up=waiting)

        matched: dict[str, dict[str, Any] | None] = {}
        if use_deezer:
            todo: list[dict[str, Any]] = []
            for row in rows:
                hit, known = cache.get(f"{_MATCH_KEY}{row['video']}")
                if hit:
                    matched[row["video"]] = known or None  # Already known: no queue, no wait.
                else:
                    todo.append(row)
            jobs = {row["video"]: asyncio.ensure_future(match(row)) for row in todo}
            if jobs:
                await asyncio.wait(jobs.values(), timeout=_MATCH_BUDGET if budget == -1.0 else budget)
            left: list[dict[str, Any]] = []
            for row in todo:
                job = jobs[row["video"]]
                if job.done():
                    matched[row["video"]] = None if job.cancelled() or job.exception() else job.result()
                else:
                    job.cancel()
                    left.append(row)
            if left and not waiting:
                # The person has their playlist; the rest are matched by the warm-up, behind anyone opening another.
                _in_background(_songs_of(left, cfg, budget=None, waiting=True))
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            track = matched.get(row["video"])
            item = _public(track) if track else youtube.video_track(row)
            if item["id"] not in seen:  # A playlist can list one song twice.
                seen.add(item["id"])
                out.append(item)
        return out

    async def _match(row: dict[str, Any], *, warm_up: bool = False) -> dict[str, Any] | None:
        """The Deezer copy of a YouTube song, remembered for a month (a miss for three days)."""
        cache = strip.cache
        assert cache is not None and strip.deezer is not None
        key = f"{_MATCH_KEY}{row['video']}"
        hit, known = cache.get(key)
        if hit:
            return known or None
        try:
            # A person waiting gets most of Deezer's capacity; the warm-up leaves plenty for searches.
            found = await strip.deezer.find_track(row["artist"], row["title"], spare=15 if warm_up else 4)
        except (DeezerBusy, httpx.HTTPError, ValueError):
            return None  # Not remembered: tried again next time.
        cache.set(key, found or {}, (30 if found else 3) * _DAY)
        if found and _same_length(row.get("duration"), found.get("duration")):
            # Playback can use this exact video, unless it is a music video with an intro or an ending.
            cache.set(f"ytv:{found['id']}", row["video"], 30 * _DAY)
        return found

    async def _youtube_item(item_id: str, kind: str, cfg: RequestConfig) -> Response:
        """A song from a YouTube playlist, or its album or artist, found by name when first opened. Or the album of
        YouTube's results for a search."""
        assert strip.cache is not None
        if kind == "results":
            assert strip.videos is not None
            try:
                found = await strip.videos.results(item_id, country=_youtube_country(cfg))
            except _BUSY:
                return Response(status_code=204)
            except (httpx.HTTPError, ValueError) as exc:
                raise HTTPException(status_code=502, detail=f"YouTube didn't answer: {exc}") from exc
            if not found:
                raise HTTPException(status_code=404, detail="Not found.")
            songs = found.pop("_songs")
            for row in songs:
                strip.cache.set(f"ytrow:{row['video']}", row, 7 * _DAY)
            tracks = [youtube.video_track(r) for r in songs]
            return JSONResponse({**found, "tracks": tracks, "songCount": len(tracks), "duration": sum(t["duration"] for t in tracks)})
        _, row = strip.cache.get(f"ytrow:{youtube.video_of(item_id)}")
        if not isinstance(row, dict):
            raise HTTPException(status_code=404, detail="Not found.")
        if kind == "track":
            return JSONResponse(youtube.video_track(row))
        if not cfg.allows("deezer") or strip.deezer is None:
            raise HTTPException(status_code=404, detail="Not found.")
        try:
            if kind == "album":
                song = await _match(row)
                found = await strip.deezer.album(song["albumId"]) if song and song.get("albumId") else None
            else:
                lead = re.split(r",| & ", row["artist"])[0].strip()
                found = await strip.deezer.artist_named(lead)
                if found and len(found.get("albums") or []) < _FEW_RELEASES:
                    found = await _fill_from_apple(found, cfg)
                if found:
                    found["albums"] = ranking.dedupe(found.get("albums") or [], "album")
                    found["albumCount"] = len(found["albums"])
        except _BUSY:
            return Response(status_code=204)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Deezer didn't answer: {exc}") from exc
        if not found:
            raise HTTPException(status_code=404, detail="Not found.")
        return JSONResponse(_public(found))

    # -- items ------------------------------------------------------------------------------------------------------

    @app.get("/catalog/items/{item_id:path}", dependencies=[Depends(authorized)])
    async def item(item_id: str, cfg: RequestConfig = Depends(config)) -> Response:
        source, kind = strip.owner(item_id)
        if not source or not cfg.allows(source):
            raise HTTPException(status_code=404, detail="Not found.")
        if source == "youtube":
            return await _youtube_item(item_id, kind, cfg)
        try:
            if source == "apple":
                assert strip.apple is not None
                country = _country(cfg)
                fetch = {"album": strip.apple.album, "artist": strip.apple.artist, "track": strip.apple.track}[kind]
                found = await fetch(item_id, country=country)
            else:
                assert strip.deezer is not None
                found = await {"album": strip.deezer.album, "artist": strip.deezer.artist, "track": strip.deezer.track}[
                    kind
                ](item_id)
        except _BUSY:
            return Response(status_code=204)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"The music service didn't answer: {exc}") from exc
        if not found:
            raise HTTPException(status_code=404, detail="Not found.")
        if kind == "artist" and source == "deezer" and len(found.get("albums") or []) < _FEW_RELEASES:
            found = await _fill_from_apple(found, cfg)
        if kind == "artist":
            found["albums"] = ranking.dedupe(found.get("albums") or [], "album")
            found["albumCount"] = len(found["albums"])
        return JSONResponse(_public(found))

    async def _fill_from_apple(found: dict[str, Any], cfg: RequestConfig) -> dict[str, Any]:
        """Deezer files some artists' work under other names (Bollywood composers, for one), leaving their page
        nearly empty. Apple's releases for the same name fill it."""
        if not cfg.allows("apple") or strip.apple is None:
            return found
        try:
            other = await strip.apple.artist_named(found.get("name") or "", country=_country(cfg))
        except (*_BUSY, httpx.HTTPError):
            return found
        if other and other.get("albums"):
            found = {**found, "albums": [*(found.get("albums") or []), *other["albums"]]}
        return found

    # -- artwork ----------------------------------------------------------------------------------------------------

    @app.get("/cover/{item_id:path}", dependencies=[Depends(authorized)])
    async def cover(
        item_id: str, size: int = Query(default=600, ge=16, le=3000), cfg: RequestConfig = Depends(config)
    ) -> Response:
        source, kind = strip.owner(item_id)
        if not source or not cfg.allows(source) or strip.client is None:
            return Response(status_code=404)
        try:
            if source == "youtube" and kind == "results":
                assert strip.videos is not None
                found = await strip.videos.results(item_id, country=_youtube_country(cfg))
                url = found["_songs"][0]["cover"] if found and found.get("_songs") else None
            elif source == "youtube":
                assert strip.playlists is not None
                url = strip.playlists.cover_url(item_id, size)
            elif source == "apple":
                assert strip.apple is not None
                found = await strip.apple.artwork_url(item_id, country=_country(cfg))
                url = apple.sized_artwork(found, size, square_crop=kind == "artist") if found else None
            else:
                assert strip.deezer is not None
                url = await strip.deezer.artwork_url(item_id, size)
        except (*_BUSY, httpx.HTTPError):
            return Response(status_code=404)
        if not url:
            return Response(status_code=404)
        cached = strip.images.get(url)
        if cached is None:
            try:
                res = await strip.client.get(url)
            except httpx.HTTPError:
                return Response(status_code=404)
            ctype = (res.headers.get("content-type") or "").split(";")[0].strip()
            if res.status_code != 200 or not ctype.startswith("image/"):
                return Response(status_code=404)
            cached = (res.content, ctype)
            strip.images[url] = cached
            while len(strip.images) > _IMAGE_CACHE_ITEMS:
                strip.images.popitem(last=False)
        strip.images.move_to_end(url)
        return Response(cached[0], media_type=cached[1], headers={"Cache-Control": "public, max-age=604800"})

    # -- radio ------------------------------------------------------------------------------------------------------

    @app.get("/catalog/similar", dependencies=[Depends(authorized)])
    async def similar(
        id: str = "", title: str = "", artist: str = "", duration: int = 0,
        limit: int = Query(default=25, ge=1, le=50), cfg: RequestConfig = Depends(config),
    ) -> Response:
        """Songs like this one, from YouTube Music's radio for it. Each is its Deezer copy where one is found in time,
        so it opens and plays like any other song; the rest are matched in the background for next time."""
        if not cfg.allows("youtube") or strip.audio is None:
            return Response(status_code=204)
        try:
            video = await asyncio.wait_for(_seed_video(id, title, artist, duration, cfg), 3.0)
            rows = await asyncio.wait_for(strip.audio.radio(video), 3.0) if video else []
        except (*_BUSY, httpx.HTTPError, ValueError, asyncio.TimeoutError) as exc:
            logger.info("[radio] no radio for %r by %r: %s", title or id, artist, exc)
            return Response(status_code=204)
        seed = ranking.song_key({"title": title, "artist": artist}) if title else ""
        rows = [r for r in rows if r["video"] != video and (not seed or ranking.song_key(r) != seed)]
        if not rows:
            return Response(status_code=204)
        tracks = await _songs_of(rows[: limit + 5], cfg, budget=_RADIO_BUDGET)
        tracks = [t for t in tracks if t["id"] != id][:limit]
        return JSONResponse({"tracks": tracks})

    async def _seed_video(item_id: str, title: str, artist: str, duration: int, cfg: RequestConfig) -> str:
        """The YouTube video of the song the radio starts from: a library song by its name, a catalog one by its ID."""
        source, kind = strip.owner(item_id) if item_id else ("", "")
        if source == "youtube" and kind == "track":
            assert strip.audio is not None and strip.cache is not None
            video = youtube.video_of(item_id)
            _, row = strip.cache.get(f"ytrow:{video}")
            if row and not str(row.get("albumId") or "").startswith(youtube.RESULTS):
                return video  # A song from a YouTube Music playlist.
            # A video from YouTube's results: its radio is music only if it is a song's video.
            row = row or {"title": title, "artist": artist}
            return await strip.audio.song_of_video(video, title=str(row.get("title") or ""), channel=str(row.get("artist") or ""))
        if source and kind == "track" and cfg.allows(source) and not (title and artist):
            meta = await _song_info(item_id, source, cfg)
            if meta:
                title, artist, duration = meta["title"], meta.get("_credits") or meta["artist"], int(meta.get("duration") or 0)
        if not (title and artist):
            return ""
        if source and kind == "track":
            return await _youtube_video(item_id, title, artist, duration)
        assert strip.audio is not None
        return await strip.audio.find_song(title=title, artist=artist, duration=duration)

    @app.get("/catalog/top-tracks", dependencies=[Depends(authorized)])
    async def top_tracks(
        artist: str = "", id: str = "", limit: int = Query(default=10, ge=1, le=50), cfg: RequestConfig = Depends(config)
    ) -> Response:
        """An artist's most played songs, from Deezer."""
        if not cfg.allows("deezer") or strip.deezer is None:
            return Response(status_code=204)
        try:
            artist_id = id if deezer.kind_of(id) == "artist" else ""
            if not artist_id and artist:
                artist_id = await strip.deezer.artist_id_named(artist)
            tracks = await strip.deezer.top_tracks(artist_id, limit) if artist_id else []
        except (*_BUSY, httpx.HTTPError, ValueError) as exc:
            logger.info("[radio] no top songs for %r: %s", artist or id, exc)
            return Response(status_code=204)
        if not tracks:
            return Response(status_code=204)
        return JSONResponse({"tracks": [_public(t) for t in tracks]})

    # -- playback ---------------------------------------------------------------------------------------------------

    @app.api_route("/stream/{item_id:path}", methods=["GET", "HEAD"], dependencies=[Depends(authorized)])
    async def stream(item_id: str, request: Request, cfg: RequestConfig = Depends(config)) -> Response:
        """A song's audio. JioSaavn's 320 kbps copy when it has this very song; YouTube's (about 128 kbps) otherwise.
        A YouTube video (from YouTube results or a playlist) plays that exact video."""
        source, kind = strip.owner(item_id)
        if kind != "track" or not cfg.allows(source):
            return Response(status_code=404)
        assert strip.media is not None
        range_header = request.headers.get("range", "")
        tried: set[str] = set()
        while True:
            try:
                choice = await _pick(item_id, source, cfg, skip=tried)
            except _BUSY:
                return Response(status_code=502, content=b"The music services are busy.")
            except (httpx.HTTPError, YouTubeAudioError) as exc:
                logger.info("[play] %s: %s", item_id, exc)
                choice = None
            if choice is None:
                strip.picked.pop(item_id, None)
                return Response(status_code=404) if not tried else Response(status_code=502, content=b"No source played.")
            name, src, refresh = choice
            try:
                res = await playback.serve(strip.media, src, range_header=range_header, method=request.method, refresh=refresh)
            except (httpx.HTTPError, YouTubeAudioError, *_BUSY) as exc:
                logger.info("[play] %s from %s failed: %s", item_id, name, exc)
                res = None
            if res is not None:
                return res
            tried.add(name)  # That source refused it: try the next one.
            strip.picked.pop(item_id, None)

    async def _pick(
        item_id: str, source: str, cfg: RequestConfig, *, skip: set[str]
    ) -> tuple[str, playback.Source, playback.Refresh | None] | None:
        assert strip.saavn is not None and strip.audio is not None and strip.cache is not None
        known = strip.picked.get(item_id)
        if known and known[0] not in skip and cfg.allows(known[0]):
            strip.picked.move_to_end(item_id)
            return await _source_for(item_id, *known)
        if source == "youtube":  # This exact video.
            video = youtube.video_of(item_id)
            return await _remember(item_id, "youtube", video) if video and "youtube" not in skip else None
        meta = await _song_info(item_id, source, cfg)
        if not meta:
            return None
        title, artist, length = meta["title"], meta.get("_credits") or meta["artist"], int(meta.get("duration") or 0)
        use_saavn = cfg.allows("jiosaavn") and "jiosaavn" not in skip
        use_youtube = cfg.allows("youtube") and "youtube" not in skip
        video_task: asyncio.Task[str] | None = None
        if use_youtube:  # Looked up alongside JioSaavn, so a song JioSaavn lacks starts sooner.
            video_task = asyncio.create_task(_youtube_video(item_id, title, artist, length))
        try:
            if use_saavn:
                try:
                    copy = await asyncio.wait_for(strip.saavn.find(title=title, artist=artist, duration=length), 5.0)
                except (asyncio.TimeoutError, SaavnBusy, httpx.HTTPError, ValueError) as exc:
                    logger.info("[play] JioSaavn lookup failed for %s: %s", item_id, exc)
                    copy = None
                if copy:
                    return await _remember(item_id, "jiosaavn", copy)
            if video_task is not None:
                video = await video_task
                if video:
                    return await _remember(item_id, "youtube", video)
        finally:
            if video_task is not None and not video_task.done():
                video_task.add_done_callback(_quietly)  # Its answer is cached for next time.
        return None

    async def _youtube_video(item_id: str, title: str, artist: str, length: int) -> str:
        assert strip.audio is not None and strip.cache is not None
        _, video = strip.cache.get(f"ytv:{item_id}")  # The video a YouTube playlist matched to this song.
        _, row = strip.cache.get(f"ytrow:{video}") if video else (False, None)
        if video and _same_length((row or {}).get("duration"), length):
            return str(video)
        # No saved video, or a music video longer than the song (saved before lengths were checked).
        return await strip.audio.find_song(title=title, artist=artist, duration=length)

    async def _song_info(item_id: str, source: str, cfg: RequestConfig) -> dict[str, Any] | None:
        if source == "apple":
            assert strip.apple is not None
            return await strip.apple.track(item_id, country=_country(cfg))
        assert strip.deezer is not None
        return await strip.deezer.track(item_id)

    async def _remember(item_id: str, name: str, what: Any) -> tuple[str, playback.Source, playback.Refresh | None]:
        strip.picked[item_id] = (name, what)
        while len(strip.picked) > _PICKED_ITEMS:
            strip.picked.popitem(last=False)
        logger.info("[play] %s from %s", item_id, f"JioSaavn {what.bitrate} kbps" if name == "jiosaavn" else f"YouTube {what}")
        return await _source_for(item_id, name, what)

    async def _source_for(item_id: str, name: str, what: Any) -> tuple[str, playback.Source, playback.Refresh | None]:
        assert strip.audio is not None
        if name == "jiosaavn":
            copy: SaavnCopy = what
            return name, playback.Source(url=copy.url, headers={"User-Agent": "Mozilla/5.0"}, name=name), None
        video: str = what
        audio = strip.audio

        async def fresh() -> playback.Source:
            found = await audio.audio(video, fresh=True)
            return playback.Source(url=found.url, headers=found.headers, sliced=True, name=name)

        found = await audio.audio(video)
        return name, playback.Source(url=found.url, headers=found.headers, sliced=True, name=name), fresh

    return app
