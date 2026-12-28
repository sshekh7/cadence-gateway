"""CLI entrypoint for launching or validating Cadence Gateway."""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from cadence_gateway import APP_TYPE, __version__
from cadence_gateway.app import create_app
from cadence_gateway.config import RuntimePaths, load_config
from cadence_gateway.store.metadata import AcquisitionQueueStore, MetadataStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cadence-gateway",
        description="Cadence Gateway OpenSubsonic proxy and streaming backend.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override persistent data directory (defaults to OS AppData / XDG dir).",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=None,
        help="Override listen host from cadence.json.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override listen port from cadence.json.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate configuration and stores, print summary, and exit without starting server.",
    )
    parser.add_argument(
        "--no-mdns",
        action="store_true",
        help="Disable LAN Bonjour / mDNS advertisement.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = RuntimePaths(args.data_dir)
    config = load_config(paths)
    port = args.port or config.listen_port

    if args.check:
        metadata = MetadataStore(paths.metadata_file)
        metadata.load()
        queue = AcquisitionQueueStore(paths.acquisition_queue_file)
        queue.load()
        stats = metadata.stats()
        print(
            f"{APP_TYPE} v{__version__} check OK | "
            f"data_dir={paths.data_dir} | "
            f"listen={args.host or config.listen_host}:{port} | "
            f"tracks={stats['tracks']} albums={stats['albums']} starred={stats['starred']}"
        )
        return 0

    app = create_app(
        data_dir=paths.data_dir,
        listen_port=port,
        enable_mdns=not args.no_mdns,
        enable_dashboard_port_3000=True,
    )
    uvicorn.run(
        app,
        host=args.host or config.listen_host,
        port=port,
        log_level="info",
        # Apps pause between requests. Reopening a connection costs a round trip each time.
        timeout_keep_alive=75,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
