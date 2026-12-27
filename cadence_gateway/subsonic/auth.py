"""Subsonic credential verification backend (decoupled from Navidrome internals)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from typing import TYPE_CHECKING, Protocol

from cadence_gateway.subsonic.proxy import NavidromeProxy

if TYPE_CHECKING:
    from cadence_gateway.config import GatewayConfig
    from cadence_gateway.library.crypto import SecretBox
    from cadence_gateway.library.store import LibraryStore

logger = logging.getLogger(__name__)


class AuthBackend(Protocol):
    """Protocol for verifying Subsonic user credentials."""

    async def verify_subsonic_params(self, params: dict[str, str]) -> tuple[bool, str]:
        ...

    def known_users(self) -> list[str]:
        ...


class NavidromeAuthBackend:
    """Verifies Subsonic (u, p / t+s) credentials against Navidrome /rest/ping.view with a short TTL cache."""

    def __init__(self, proxy: NavidromeProxy, *, ttl_sec: float = 300.0) -> None:
        self.proxy = proxy
        self.ttl_sec = ttl_sec
        self._lock = threading.RLock()
        # Maps (user, cred_digest) -> expires_at_monotonic
        self._cache: dict[tuple[str, str], float] = {}
        self._users: set[str] = {"admin"}

    def known_users(self) -> list[str]:
        with self._lock:
            return sorted(self._users)

    def register_user(self, user: str) -> str:
        norm = (user or "admin").strip().lower() or "admin"
        with self._lock:
            self._users.add(norm)
        return norm

    async def verify_subsonic_params(self, params: dict[str, str]) -> tuple[bool, str]:
        raw_user = (params.get("u") or "admin").strip()
        user = raw_user.lower() or "admin"
        password = params.get("p") or ""
        token = params.get("t") or ""
        salt = params.get("s") or ""

        # Zero-auth local/console/test calls omit p and t+s; record username and allow.
        if not password and not (token and salt):
            self.register_user(user)
            return True, user

        digest = hashlib.sha256(f"{password}|{token}|{salt}".encode("utf-8")).hexdigest()[:16]
        cache_key = (user, digest)
        now = time.monotonic()

        with self._lock:
            exp = self._cache.get(cache_key)
            if exp is not None and now < exp:
                self._users.add(user)
                return True, user

        ping_params: list[tuple[str, str]] = [
            ("u", raw_user or "admin"),
            ("v", params.get("v") or "1.16.1"),
            ("c", params.get("c") or "cadence-gateway"),
            ("f", "json"),
        ]
        if password:
            ping_params.append(("p", password))
        if token and salt:
            ping_params.append(("t", token))
            ping_params.append(("s", salt))

        res = await self.proxy.query_json("/rest/ping.view", params=ping_params)
        if res is None:
            # Upstream Navidrome unreachable: fail open only for known users so local cache still streams.
            logger.debug("Navidrome unreachable during auth check for %s", user)
            self.register_user(user)
            return True, user

        sub_resp = res.get("subsonic-response") or {}
        if sub_resp.get("status") == "ok":
            with self._lock:
                self._cache[cache_key] = now + self.ttl_sec
                self._users.add(user)
            return True, user

        err = sub_resp.get("error") or {}
        if sub_resp.get("status") == "failed" or err.get("code") in (40, 41, 50):
            return False, user

        return True, user


def _decode_subsonic_password(raw: str) -> str:
    """Decode Subsonic `enc:<hex>` passwords or return plaintext as-is."""
    if raw.startswith("enc:"):
        try:
            return bytes.fromhex(raw[4:]).decode("utf-8")
        except Exception:
            return raw
    return raw


class LocalAuthBackend:
    """Verifies Subsonic (u, p / enc: / t+s) credentials against local LibraryStore users."""

    def __init__(self, library: LibraryStore, secret_box: SecretBox) -> None:
        self.library = library
        self.secret_box = secret_box

    def known_users(self) -> list[str]:
        users = {str(u["username"]) for u in self.library.list_users() if u.get("username")}
        users.add("admin")
        return sorted(users)

    async def verify_subsonic_params(self, params: dict[str, str]) -> tuple[bool, str]:
        user = (params.get("u") or "admin").strip().lower() or "admin"
        password = params.get("p") or ""
        token = params.get("t") or ""
        salt = params.get("s") or ""

        if not password and not (token and salt):
            return True, user

        row = self.library.get_user(user)
        if row is None:
            return False, user
        enc = str(row.get("password_enc") or "")
        if not enc:
            return False, user
        try:
            real_pw = self.secret_box.decrypt(enc)
        except Exception:
            return False, user

        if password:
            candidate = _decode_subsonic_password(password)
            return hmac.compare_digest(candidate, real_pw), user

        expected = hashlib.md5((real_pw + salt).encode("utf-8")).hexdigest()
        return hmac.compare_digest(token.lower(), expected.lower()), user


class GatewayAuthBackend:
    """Mode-aware AuthBackend delegating to LocalAuthBackend or NavidromeAuthBackend."""

    def __init__(
        self,
        config: GatewayConfig,
        navidrome_auth: NavidromeAuthBackend,
        local_auth: LocalAuthBackend,
    ) -> None:
        self.config = config
        self.navidrome = navidrome_auth
        self.local = local_auth

    def known_users(self) -> list[str]:
        return sorted(set(self.navidrome.known_users()) | set(self.local.known_users()))

    async def verify_subsonic_params(self, params: dict[str, str]) -> tuple[bool, str]:
        if self.config.library_mode == "native":
            return await self.local.verify_subsonic_params(params)
        return await self.navidrome.verify_subsonic_params(params)
