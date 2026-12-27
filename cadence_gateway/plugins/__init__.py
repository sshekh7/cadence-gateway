"""Minimal plugin host for the Cadence Smart Gateway.

Plugins are drop-in Python packages discovered from two roots:

1. ``<repo>/plugins/<name>/``            (bundled with the checkout)
2. ``<data_dir>/plugins/<name>/``        (user-installed, survives upgrades)

Each plugin directory must be a package whose ``plugin.py`` (or ``__init__.py``)
exposes a ``register(context)`` function. The context carries the FastAPI app,
resolved runtime paths, and the loaded gateway config, plus an
``on_runtime_ready(callback)`` hook for wiring into the live gateway once the
lifespan has built the runtime.

Design rules (kept intentionally tiny):

- No entry-point machinery, no versioned API surface yet. A plugin is a folder.
- Plugin load failures are logged and skipped; one bad plugin never bricks boot.
- Plugins attach their own FastAPI routers; they never mutate official modules.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

APP_STATE_KEY = "cadence_plugins"


@dataclass
class PluginContext:
    """Handed to every plugin's ``register()`` during app creation."""

    app: Any
    paths: Any
    config: Any
    plugin_dir: Path
    ready_hooks: list[Callable[[Any], None]] = field(default_factory=list)

    def on_runtime_ready(self, callback: Callable[[Any], None]) -> None:
        """Register a callback invoked with the GatewayRuntime after lifespan setup."""
        self.ready_hooks.append(callback)


@dataclass
class LoadedPlugin:
    name: str
    directory: Path
    register: Callable[[PluginContext], None]
    ready_hooks: list[Callable[[Any], None]] = field(default_factory=list)


def _repo_plugins_root() -> Path:
    """plugins/ directory that ships alongside the cadence_gateway package."""
    return Path(__file__).resolve().parents[2] / "plugins"


def _extra_plugin_roots() -> list[Path]:
    raw = os.environ.get("CADENCE_PLUGIN_DIRS", "")
    if not raw.strip():
        return []
    sep = ";" if os.name == "nt" else ":"
    return [Path(part).expanduser() for part in raw.split(sep) if part.strip()]


def discover_plugin_dirs(data_dir: Path | None = None) -> list[Path]:
    """Return candidate plugin directories, repo root first, de-duplicated."""
    roots: list[Path] = [_repo_plugins_root()]
    if data_dir is not None:
        roots.append(Path(data_dir) / "plugins")
    roots.extend(_extra_plugin_roots())

    seen: set[str] = set()
    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            if not ((child / "plugin.py").is_file() or (child / "__init__.py").is_file()):
                continue
            key = str(child.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            found.append(child)
    return found


def _ensure_parent_namespace() -> None:
    """Register the synthetic 'cadence_plugins' parent package if absent."""
    if "cadence_plugins" in sys.modules:
        return
    import types

    pkg = types.ModuleType("cadence_plugins")
    pkg.__path__ = []  # type: ignore[attr-defined]
    sys.modules["cadence_plugins"] = pkg


def _import_plugin_module(directory: Path) -> Any:
    """Import a plugin package (or bare plugin.py) under a namespaced module name."""
    _ensure_parent_namespace()
    name = directory.name
    mod_name = f"cadence_plugins.{name}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    init_file = directory / "__init__.py"
    entry = init_file if init_file.is_file() else directory / "plugin.py"
    spec = importlib.util.spec_from_file_location(
        mod_name,
        entry,
        submodule_search_locations=[str(directory)] if init_file.is_file() else None,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot build import spec for plugin at {directory}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    if hasattr(module, "register"):
        return module
    # Fall back to the conventional plugin submodule.
    return importlib.import_module(f"{mod_name}.plugin")


def load_plugins(app: Any, paths: Any, config: Any) -> list[LoadedPlugin]:
    """Discover, import, and register every plugin. Never raises for one bad plugin."""
    loaded: list[LoadedPlugin] = []
    for directory in discover_plugin_dirs(getattr(paths, "data_dir", None)):
        try:
            module = _import_plugin_module(directory)
            register = getattr(module, "register", None)
            if not callable(register):
                logger.warning("[PLUGINS] %s has no register(); skipping", directory.name)
                continue
            context = PluginContext(app=app, paths=paths, config=config, plugin_dir=directory)
            register(context)
            entry = LoadedPlugin(
                name=directory.name,
                directory=directory,
                register=register,
                ready_hooks=list(context.ready_hooks),
            )
            loaded.append(entry)
            logger.info("[PLUGINS] Loaded plugin %s from %s", entry.name, directory)
        except Exception as exc:
            logger.warning("[PLUGINS] Failed to load %s: %s", directory, exc)

    existing = getattr(app.state, APP_STATE_KEY, None)
    if isinstance(existing, list):
        existing.extend(loaded)
    else:
        setattr(app.state, APP_STATE_KEY, loaded)
    return loaded


def fire_runtime_plugins(app: Any, runtime: Any) -> None:
    """Invoke every plugin's on_runtime_ready hooks once the gateway runtime exists."""
    loaded = getattr(app.state, APP_STATE_KEY, None) or []
    for entry in loaded:
        for hook in entry.ready_hooks:
            try:
                hook(runtime)
            except Exception as exc:
                logger.warning("[PLUGINS] Runtime hook for %s failed: %s", entry.name, exc)


def plugin_names(app: Any) -> list[str]:
    loaded = getattr(app.state, APP_STATE_KEY, None) or []
    return [entry.name for entry in loaded]