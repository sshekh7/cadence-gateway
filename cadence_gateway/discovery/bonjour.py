"""Local network mDNS / Bonjour advertisement for Cadence iOS discovery."""

from __future__ import annotations

import logging
import socket
from typing import Any

import ifaddr
from zeroconf import ServiceInfo
from zeroconf.asyncio import AsyncZeroconf

from cadence_gateway import APP_TYPE, OPENSUBSONIC_VERSION, __version__

logger = logging.getLogger(__name__)


def get_lan_ipv4_addresses() -> list[bytes]:
    """Collect active non-loopback IPv4 addresses packed for mDNS ServiceInfo."""
    packed: list[bytes] = []
    seen: set[str] = set()

    for adapter in ifaddr.get_adapters():
        for ip in adapter.ips:
            if not isinstance(ip.ip, str):
                continue
            addr = ip.ip
            if addr.startswith("127.") or addr.startswith("169.254.") or addr in seen:
                continue
            try:
                packed.append(socket.inet_aton(addr))
                seen.add(addr)
            except OSError:
                continue

    if not packed:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(("192.0.2.1", 80))
                fallback_ip = sock.getsockname()[0]
            if not fallback_ip.startswith("127."):
                packed.append(socket.inet_aton(fallback_ip))
        except OSError:
            pass

    return packed


class BonjourAdvertiser:
    """Publishes _subsonic._tcp and _cadence._tcp mDNS records cleanly."""

    def __init__(self, port: int, *, enabled: bool = True) -> None:
        self.port = port
        self.enabled = enabled
        self.hostname = socket.gethostname() or "CadenceHost"
        self.instance_name = f"Cadence ({self.hostname})"
        self._azc: AsyncZeroconf | None = None
        self._infos: list[ServiceInfo] = []
        self.last_error: str | None = None

    async def start(self) -> None:
        """Register Bonjour service records without crashing if multicast is unavailable."""
        if not self.enabled or self._azc is not None:
            return

        addresses = get_lan_ipv4_addresses()
        if not addresses:
            self.last_error = "No active non-loopback LAN IPv4 interface detected"
            logger.warning("[mDNS] Skipping Bonjour broadcast: %s", self.last_error)
            return

        server_fqdn = f"{self.hostname.split('.')[0]}.local."
        subsonic_info = ServiceInfo(
            "_subsonic._tcp.local.",
            f"{self.instance_name}._subsonic._tcp.local.",
            addresses=addresses,
            port=self.port,
            properties={
                "scheme": "http",
                "path": "/rest",
                "name": APP_TYPE,
                "version": __version__,
                "serverVersion": OPENSUBSONIC_VERSION,
                "auth": "token",
                "openSubsonic": "true",
                "flac": "true",
            },
            server=server_fqdn,
        )
        cadence_info = ServiceInfo(
            "_cadence._tcp.local.",
            f"{self.instance_name}._cadence._tcp.local.",
            addresses=addresses,
            port=self.port,
            properties={
                "scheme": "http",
                "path": "/rest",
                "name": APP_TYPE,
                "version": __version__,
                "api": "rest,json",
                "flac": "true",
            },
            server=server_fqdn,
        )

        try:
            azc = AsyncZeroconf()
            # Guard against known upstream Cython KeyError during third-party mDNS cache expiration
            if hasattr(azc, "zeroconf") and hasattr(azc.zeroconf, "engine"):
                engine = azc.zeroconf.engine
                orig_cleanup = getattr(engine, "_async_cache_cleanup", None)
                if callable(orig_cleanup):
                    def _safe_cache_cleanup() -> None:
                        try:
                            orig_cleanup()
                        except Exception as exc:
                            logger.debug("[mDNS] Suppressed benign zeroconf cache cleanup exception: %s", exc)
                            try:
                                engine._async_schedule_next_cache_cleanup()
                            except Exception:
                                pass
                    engine._async_cache_cleanup = _safe_cache_cleanup

            await azc.async_register_service(subsonic_info)
            await azc.async_register_service(cadence_info)
            self._azc = azc
            self._infos = [subsonic_info, cadence_info]
            self.last_error = None
            logger.info(
                "[mDNS] Broadcasting %s on port %d (%s)",
                self.instance_name,
                self.port,
                ", ".join(socket.inet_ntoa(a) for a in addresses),
            )
        except Exception as exc:  # pragma: no cover - OS socket guard
            self.last_error = str(exc)
            logger.warning("[mDNS] Bonjour startup error: %s", exc)
            await self.stop()

    async def stop(self) -> None:
        """Unregister services and close zeroconf sockets."""
        azc = self._azc
        infos = self._infos
        self._azc = None
        self._infos = []
        if azc is None:
            return
        for info in infos:
            try:
                await azc.async_unregister_service(info)
            except Exception:
                pass
        try:
            await azc.async_close()
        except Exception:
            pass

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "active": self._azc is not None and len(self._infos) > 0,
            "instance": self.instance_name,
            "port": self.port,
            "services": [info.type for info in self._infos],
            "error": self.last_error,
        }
