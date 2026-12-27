"""FastAPI application factory and lifespan coordinator for Cadence Gateway."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import Response

logger = logging.getLogger(__name__)

from cadence_gateway import APP_TYPE, OPENSUBSONIC_VERSION, __version__
from cadence_gateway.catalog import CatalogService, PlaylistImporter
from cadence_gateway.config import GatewayConfig, RuntimePaths, load_config
from cadence_gateway.discovery.bonjour import BonjourAdvertiser
from cadence_gateway.precache import PrecacheScheduler
from cadence_gateway.soulseek import (
    AcquisitionWatchdog,
    LibraryIngestor,
    SlskdClient,
    SlskdProcessManager,
)
from cadence_gateway.library import LibraryScanner, LibraryStore, SecretBox
from cadence_gateway.plugins import fire_runtime_plugins, load_plugins, plugin_names
from cadence_gateway.soulseek.manual_queue import ManualDownloadQueue
from cadence_gateway.store.clients import ClientRegistry
from cadence_gateway.store.metadata import AcquisitionQueueStore, MetadataStore
from cadence_gateway.streaming import StreamEngine
from cadence_gateway.taste import TasteStore
from cadence_gateway.subsonic.auth import GatewayAuthBackend, LocalAuthBackend, NavidromeAuthBackend
from cadence_gateway.subsonic.playqueue import PlayQueueStore
from cadence_gateway.subsonic.responses import subsonic_response
from cadence_gateway.subsonic.proxy import NavidromeProxy
from cadence_gateway.subsonic.routes_catalog import build_catalog_router
from cadence_gateway.subsonic.routes_library import build_library_router
from cadence_gateway.subsonic.routes_stream import build_stream_router
from cadence_gateway.subsonic.routes_system import build_passthrough_router, build_system_router
from cadence_gateway.web import LogBufferHandler, NavidromeProcessManager, build_web_router
from cadence_gateway.web.routes_clients import build_clients_router
from cadence_gateway.web.routes_collection import build_collection_router
from cadence_gateway.web.routes_manual import build_manual_router
from cadence_gateway.web.routes_songlib import build_songlib_router


@dataclass
class GatewayRuntime:
    """Shared in-process state created during FastAPI lifespan."""

    paths: RuntimePaths
    config: GatewayConfig
    metadata: MetadataStore
    acquisition_queue: AcquisitionQueueStore
    play_queue: PlayQueueStore
    proxy: NavidromeProxy
    bonjour: BonjourAdvertiser
    streaming: StreamEngine
    precache: PrecacheScheduler
    catalog: CatalogService
    importer: PlaylistImporter
    slskd_client: SlskdClient
    slskd_manager: SlskdProcessManager
    navidrome_manager: NavidromeProcessManager
    ingestor: LibraryIngestor
    watchdog: AcquisitionWatchdog
    manual_queue: ManualDownloadQueue
    log_buffer: LogBufferHandler
    taste: TasteStore
    library: LibraryStore
    scanner: LibraryScanner
    secret_box: SecretBox
    clients: ClientRegistry
    auth: GatewayAuthBackend
    bg_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    local_meta_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_prune_stats: dict[str, int] = field(default_factory=lambda: {"tracks": 0, "albums": 0, "artists": 0})


async def _maintenance_loop(runtime: GatewayRuntime, flush_interval: float = 3.0) -> None:
    """Periodically flush dirty metadata and run 30-day catalog cleanup."""
    last_prune_at = time.monotonic()
    prune_interval_sec = 6 * 3600.0

    while True:
        await asyncio.sleep(flush_interval)
        now = time.monotonic()
        if now - last_prune_at >= prune_interval_sec:
            runtime.last_prune_stats = runtime.metadata.prune_expired(
                ttl_days=runtime.config.metadata_ttl_days,
                audio_cache_dir=runtime.paths.audio_cache_dir,
                head_cache_dir=runtime.paths.head_cache_dir,
            )
            last_prune_at = now
        if runtime.metadata.dirty:
            await runtime.metadata.flush()
        runtime.clients.flush()


def create_app(
    data_dir: Path | None = None,
    *,
    listen_port: int | None = None,
    enable_mdns: bool = True,
    enable_dashboard_port_3000: bool = False,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    paths = RuntimePaths(data_dir)
    config = load_config(paths)
    effective_port = listen_port or config.listen_port

    metadata = MetadataStore(paths.metadata_file)
    acquisition_queue = AcquisitionQueueStore(paths.acquisition_queue_file)
    play_queue = PlayQueueStore(paths.data_dir / "play_queue.json")
    taste = TasteStore(paths.data_dir / "taste.db")
    library = LibraryStore(paths.library_db)
    clients = ClientRegistry(paths.data_dir / "clients.json")

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        prev_handler = loop.get_exception_handler()

        def _custom_exception_handler(current_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
            exc = context.get("exception")
            if (
                isinstance(exc, KeyError)
                and ("zeroconf" in str(context.get("message", "")).lower() or "_async_cache_cleanup" in str(context.get("handle", "")))
            ):
                logger.debug("Filtered benign zeroconf cache cleanup KeyError: %s", exc)
                return
            if prev_handler:
                prev_handler(current_loop, context)
            else:
                current_loop.default_exception_handler(context)

        loop.set_exception_handler(_custom_exception_handler)

        paths.ensure_dirs()
        metadata.load()
        acquisition_queue.load()
        play_queue.load()
        taste.open()
        library.open()

        prune_stats = metadata.prune_expired(
            ttl_days=config.metadata_ttl_days,
            audio_cache_dir=paths.audio_cache_dir,
            head_cache_dir=paths.head_cache_dir,
        )

        proxy = NavidromeProxy(config.navidrome_url)
        secret_box = SecretBox(paths.data_dir / ".auth_key")
        auth = GatewayAuthBackend(
            config,
            NavidromeAuthBackend(proxy),
            LocalAuthBackend(library, secret_box),
        )
        bonjour = BonjourAdvertiser(
            effective_port,
            enabled=enable_mdns and config.mdns_enabled,
        )
        streaming = StreamEngine(paths, config, metadata)
        precache = PrecacheScheduler(config, metadata, play_queue, streaming)
        catalog = CatalogService(
            image_cache_dir=paths.image_cache_dir,
            cookies_file=paths.cookies_file,
            metadata=metadata,
            debounce_ms=config.search_debounce_ms,
        )
        importer = PlaylistImporter()
        slskd_client = SlskdClient(config.slskd)
        slskd_manager = SlskdProcessManager(paths, config, slskd_client)
        fallback_dirs = [d for d in [*config.music_dirs, config.slskd.library_dir] if d]
        scanner = LibraryScanner(library, fallback_dirs=fallback_dirs)
        ingestor = LibraryIngestor(
            config,
            metadata,
            proxy,
            artwork=catalog.artwork,
            streaming=streaming,
            scanner=scanner,
        )
        watchdog = AcquisitionWatchdog(
            config,
            metadata,
            acquisition_queue,
            slskd_client,
            ingestor,
            streaming=streaming,
        )
        manual_queue = ManualDownloadQueue(paths, config, slskd_client, ingestor)
        navidrome_manager = NavidromeProcessManager(paths, config, proxy)
        log_buffer = LogBufferHandler(maxlen=400)
        pkg_logger = logging.getLogger("cadence_gateway")
        if pkg_logger.level == logging.NOTSET:
            pkg_logger.setLevel(logging.INFO)
        pkg_logger.addHandler(log_buffer)

        runtime = GatewayRuntime(
            paths=paths,
            config=config,
            metadata=metadata,
            acquisition_queue=acquisition_queue,
            play_queue=play_queue,
            proxy=proxy,
            bonjour=bonjour,
            streaming=streaming,
            precache=precache,
            catalog=catalog,
            importer=importer,
            slskd_client=slskd_client,
            slskd_manager=slskd_manager,
            navidrome_manager=navidrome_manager,
            ingestor=ingestor,
            watchdog=watchdog,
            manual_queue=manual_queue,
            log_buffer=log_buffer,
            taste=taste,
            library=library,
            scanner=scanner,
            secret_box=secret_box,
            clients=clients,
            auth=auth,
            last_prune_stats=prune_stats,
        )
        app.state.runtime = runtime
        manual_queue.start()

        try:
            fire_runtime_plugins(app, runtime)
        except Exception as exc:
            logger.warning("Plugin runtime wiring failed: %s", exc)

        if config.navidrome.auto_start:
            try:
                await navidrome_manager.start_process()
            except Exception as exc:
                logger.warning("Navidrome auto-start skipped: %s", exc)
        await bonjour.start()
        await precache.start()
        if config.slskd.enabled:
            if config.slskd.auto_start:
                try:
                    await slskd_manager.start_process()
                except Exception as exc:
                    logger.warning("slskd auto-start skipped: %s", exc)
            await watchdog.backfill_all(retry_failed=False)
        watchdog.start()
        logger.info("Cadence Gateway v%s ready", __version__)

        dashboard_task: asyncio.Task[Any] | None = None
        if enable_dashboard_port_3000:
            def _is_port_free(check_port: int) -> bool:
                import socket
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    try:
                        sock.bind(("0.0.0.0", check_port))
                        return True
                    except OSError:
                        return False

            async def _run_dashboard_server() -> None:
                if not _is_port_free(3000):
                    logger.info("Port 3000 already bound; skipping secondary dashboard listener")
                    return
                try:
                    import uvicorn
                    dash_cfg = uvicorn.Config(
                        app,
                        host="0.0.0.0",
                        port=3000,
                        log_level="warning",
                        access_log=False,
                        lifespan="off",
                    )
                    dash_server = uvicorn.Server(dash_cfg)
                    await dash_server.serve()
                except BaseException as exc:
                    logger.debug("Port 3000 auxiliary dashboard exited: %s", exc)

            dashboard_task = asyncio.create_task(_run_dashboard_server())

        maint_task = asyncio.create_task(_maintenance_loop(runtime))
        try:
            yield
        finally:
            if dashboard_task:
                dashboard_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dashboard_task
            maint_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await maint_task
            for bg_task in list(runtime.bg_tasks):
                bg_task.cancel()
            for bg_task in list(runtime.bg_tasks):
                with contextlib.suppress(asyncio.CancelledError):
                    await bg_task
            await watchdog.stop()
            await manual_queue.stop()
            await slskd_manager.stop_process()
            await slskd_client.close()
            await precache.stop()
            await bonjour.stop()
            await navidrome_manager.stop_process()
            await catalog.close()
            await streaming.close()
            await proxy.close()
            if metadata.dirty:
                await metadata.flush()
            taste.close()
            library.close()
            pkg_logger.removeHandler(log_buffer)
            loop.set_exception_handler(prev_handler)

    app = FastAPI(
        title="Cadence Gateway",
        version=__version__,
        lifespan=lifespan,
    )

    try:
        load_plugins(app, paths, config)
    except Exception as exc:
        logger.warning("Plugin discovery pass failed: %s", exc)

    @app.get("/health")
    async def health() -> dict:
        rt: GatewayRuntime = app.state.runtime
        return {
            "status": "ok",
            "type": APP_TYPE,
            "serverVersion": __version__,
            "openSubsonicVersion": OPENSUBSONIC_VERSION,
            "dataDir": str(rt.paths.data_dir),
            "navidromeUrl": rt.config.navidrome_url,
            "slskdEnabled": rt.config.slskd.enabled,
            "metadata": rt.metadata.stats(),
            "bonjour": rt.bonjour.status(),
            "plugins": plugin_names(app),
        }

    @app.get("/api/cadence/status")
    async def cadence_status() -> dict:
        rt: GatewayRuntime = app.state.runtime
        nav_ok, slskd_status = await asyncio.gather(
            rt.proxy.is_reachable(),
            rt.slskd_manager.status_snapshot(),
        )
        return {
            "status": "online",
            "type": APP_TYPE,
            "serverVersion": __version__,
            "navidromeUrl": rt.config.navidrome_url,
            "navidromeReachable": nav_ok,
            "bonjour": rt.bonjour.status(),
            "metadata": rt.metadata.stats(),
            "streaming": rt.streaming.status_snapshot(),
            "precache": rt.precache.status_snapshot(),
            "taste": rt.taste.stats_summary(),
            "feed": {"blendCloudAlbums": rt.config.feed.blend_cloud_albums},
            "soulseek": {
                **slskd_status,
                "watchdog": rt.watchdog.status_snapshot(),
            },
            "metadataTtlDays": rt.config.metadata_ttl_days,
            "lastPruned": rt.last_prune_stats,
        }

    @app.post("/api/cadence/precache/clear")
    async def cadence_precache_clear() -> dict:
        rt: GatewayRuntime = app.state.runtime
        return await rt.precache.clear()

    @app.post("/api/cadence/backfill")
    async def cadence_backfill() -> dict:
        rt: GatewayRuntime = app.state.runtime
        return await rt.watchdog.backfill_all(retry_failed=True)

    @app.middleware("http")
    async def client_gatekeeper(request: Request, call_next: Any) -> Response:
        path = request.url.path
        rt: GatewayRuntime | None = getattr(app.state, "runtime", None)
        if path.startswith("/rest/") and request.method == "OPTIONS":
            return Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, POST, HEAD, OPTIONS",
                    "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers", "*"),
                    "Access-Control-Max-Age": "86400",
                },
            )
        if rt is not None and path.startswith("/rest/"):
            qp = request.query_params
            qp_dict = dict(qp)
            ok, user = await rt.auth.verify_subsonic_params(qp_dict)
            fmt = qp.get("f")
            callback = qp.get("callback")
            if not ok:
                return subsonic_response(
                    status="failed",
                    error={"code": 40, "message": "Wrong username or password"},
                    fmt=fmt,
                    callback=callback,
                )
            request.state.subsonic_user = user
            client_name = (qp.get("c") or "Subsonic Client").strip() or "Subsonic Client"
            ip = request.client.host if request.client else "unknown"

            blocked, allow_downloads = rt.clients.get_policy(user, client_name, ip)
            if blocked:
                return subsonic_response(
                    status="failed",
                    error={"code": 50, "message": "Client access paused by administrator"},
                    fmt=fmt,
                    callback=callback,
                )
            if path.endswith(("/download", "/download.view")) and not allow_downloads:
                return subsonic_response(
                    status="failed",
                    error={"code": 50, "message": "Downloads disabled for this client"},
                    fmt=fmt,
                    callback=callback,
                )

            track_info: dict[str, Any] | None = None
            if path.endswith(("/stream", "/stream.view", "/scrobble", "/scrobble.view")):
                tid = (qp.get("id") or "").strip()
                if tid:
                    meta = rt.metadata.tracks.get(tid) or rt.local_meta_cache.get(tid)
                    if isinstance(meta, dict):
                        track_info = {
                            "trackId": tid,
                            "title": str(meta.get("title") or tid),
                            "artist": str(meta.get("artist") or ""),
                        }

            has_client_param = bool((qp.get("c") or "").strip())
            is_asset_fetch = path.endswith(
                ("/getCoverArt", "/getCoverArt.view", "/getAvatar", "/getAvatar.view")
            )
            if has_client_param or not is_asset_fetch:
                rt.clients.record_request(
                    user=user,
                    client_name=client_name,
                    ip=ip,
                    endpoint=path,
                    user_agent=request.headers.get("user-agent", ""),
                    current_track=track_info,
                )

        return await call_next(request)

    # Mount dedicated routers BEFORE the catch-all Navidrome passthrough router.
    app.include_router(build_web_router())
    app.include_router(build_clients_router())
    app.include_router(build_manual_router())
    app.include_router(build_songlib_router())
    app.include_router(build_collection_router())
    app.include_router(build_system_router())
    app.include_router(build_stream_router())
    app.include_router(build_library_router())
    app.include_router(build_catalog_router())
    app.include_router(build_passthrough_router())
    return app
