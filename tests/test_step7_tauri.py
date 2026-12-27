"""Micro-Step 7 tests: the Tauri v2 desktop wrapper scaffolding.

These assertions keep the native shell honest without requiring a Rust toolchain
in CI: config schema shape, tray/close-to-tray behavior in main.rs, sidecar
wiring, capability permissions, and bundled icons.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC_TAURI = ROOT / "web-ui" / "src-tauri"


@pytest.fixture(scope="module")
def conf() -> dict:
    return json.loads((SRC_TAURI / "tauri.conf.json").read_text(encoding="utf-8"))


def test_cargo_manifest_declares_tauri_v2_with_tray() -> None:
    manifest = (SRC_TAURI / "Cargo.toml").read_text(encoding="utf-8")
    assert 'tauri = { version = "2"' in manifest
    assert '"tray-icon"' in manifest
    assert "tauri-plugin-shell" in manifest
    assert (SRC_TAURI / "build.rs").is_file()
    assert (SRC_TAURI / "src" / "main.rs").is_file()


def test_app_identity_and_window(conf: dict) -> None:
    assert conf["productName"] == "Cadence"
    assert conf["identifier"] == "app.cadence.console"
    window = conf["app"]["windows"][0]
    assert window["label"] == "main"
    assert window["title"] == "Cadence Console"
    assert window["width"] == 1240
    assert window["height"] == 820
    assert window["minWidth"] == 960
    assert window["minHeight"] == 640
    assert window["titleBarStyle"] == "Overlay"


def test_frontend_dist_points_at_built_spa(conf: dict) -> None:
    dist = (SRC_TAURI / conf["build"]["frontendDist"]).resolve()
    assert dist.is_dir(), f"frontendDist {dist} missing — run npm run build first"
    assert (dist / "index.html").is_file()
    # Single-source-of-truth: the FastAPI-served static dir IS the Tauri bundle.
    assert (dist / "assets").is_dir()


def test_sidecar_external_bin_and_binary_present(conf: dict) -> None:
    external = conf["bundle"]["externalBin"]
    assert external == ["binaries/cadence-gateway"]
    binaries = SRC_TAURI / "binaries"
    assert binaries.is_dir()
    # At least one target-triple-suffixed sidecar exists for this machine.
    import platform

    triple = {
        ("Windows", "AMD64"): "x86_64-pc-windows-msvc",
        ("Darwin", "arm64"): "aarch64-apple-darwin",
        ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    }.get((platform.system(), platform.machine()))
    if triple:
        suffix = f"-{triple}.exe" if platform.system() == "Windows" else f"-{triple}"
        assert (binaries / f"cadence-gateway{suffix}").is_file()


def test_icons_bundled() -> None:
    icons = SRC_TAURI / "icons"
    assert (icons / "icon.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert (icons / "icon.ico").is_file()


def test_capability_allows_sidecar_spawn() -> None:
    cap = json.loads((SRC_TAURI / "capabilities" / "default.json").read_text(encoding="utf-8"))
    perms = json.dumps(cap["permissions"])
    assert "shell:allow-spawn" in perms
    assert "binaries/cadence-gateway" in perms
    assert cap["windows"] == ["main"]


def test_main_rs_implements_tray_close_to_tray_and_sidecar() -> None:
    src = (SRC_TAURI / "src" / "main.rs").read_text(encoding="utf-8")
    # Tray with Open + Quit entries
    assert "Open Cadence Console" in src
    assert "Quit Cadence" in src
    # Close-to-tray instead of exit
    assert "CloseRequested" in src
    assert "prevent_close" in src
    assert "window.hide()" in src
    # Sidecar lifecycle: health probe, spawn, kill on quit
    assert "gateway_healthy" in src
    assert 'sidecar("cadence-gateway")' in src
    assert ".spawn()" in src
    assert "kill_sidecar" in src
    assert "child.kill()" in src