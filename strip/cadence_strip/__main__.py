"""Run the strip: `python -m cadence_strip --port 4611`. The API key comes from CADENCE_STRIP_API_KEY."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import uvicorn

from cadence_strip.app import create_app


def default_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "cadence-strip"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "cadence-strip"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "cadence-strip"


def main() -> None:
    parser = argparse.ArgumentParser(description="Cadence Gateway power strip")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4611)
    parser.add_argument("--data-dir", type=Path, default=default_data_dir(), help="Where answers are kept between runs.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_app(api_key=os.environ.get("CADENCE_STRIP_API_KEY", ""), data_dir=args.data_dir)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
