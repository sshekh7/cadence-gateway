# Cadence Gateway

Unified Python 3.11 OpenSubsonic gateway for Navidrome with in-process `yt-dlp` streaming, priority pre-caching, multi-source catalog enrichment, and an optional Web-UI-managed Soulseek (`slskd`) add-on.

## Quick Start (Isolated `uv` Virtual Environment)

```powershell
uv sync --python 3.11
.venv\Scripts\python.exe -m cadence_gateway --check
```

Or launch directly with:

- Windows: `run.bat`
- macOS / Linux: `./run.sh`

## Runtime Data Layout

Persistent state and caches default to `%APPDATA%\cadence-gateway` on Windows (`~/.local/share/cadence-gateway` on Linux, `~/Library/Application Support/cadence-gateway` on macOS), overridable via `CADENCE_DATA_DIR` or `--data-dir`.

## Linked Services

| Service | Port | How it runs |
| --- | --- | --- |
| Cadence Gateway | 4533 | This repository |
| [Navidrome](https://www.navidrome.org/) | 4534 | Separate binary; started by the gateway when `navidrome.autoStart` is `true` |
| [slskd](https://github.com/slskd/slskd) (Soulseek) | 5030 | Separate binary, optional; run it yourself or set `slskd.autoStart` to `true` |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) | none | Python dependency, runs inside the gateway |

Binaries, credentials, caches and databases are not stored in this repository. To set up a new machine:

1. Install Navidrome and, optionally, slskd.
2. Copy `deploy/navidrome.example.toml` to `navidrome.toml` beside the Navidrome binary and edit the paths.
3. If you run slskd yourself, copy `deploy/slskd.example.yml` to `slskd.yml` in its app directory and add your Soulseek login. With `slskd.autoStart`, the gateway writes its own `slskd.yml` in its data directory instead.
4. Copy `deploy/cadence.example.json` to `cadence.json` in the gateway data directory (see above) and edit the paths and password.
5. Optionally, put a Netscape-format `cookies.txt` for YouTube in the same data directory.
6. Start everything with `run.bat` or `./run.sh`.

See [CADENCE_MASTER_CONTEXT.md](CADENCE_MASTER_CONTEXT.md) for the full architecture.
