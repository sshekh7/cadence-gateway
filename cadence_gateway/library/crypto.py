"""Zero-dependency authenticated encryption for reversible Subsonic credential storage.

Subsonic token auth (t = md5(password + salt)) requires the server to recover
the plaintext password to verify tokens. SecretBox derives separate encryption
and MAC keys from a local 32-byte master key stored in <data_dir>/.auth_key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
from pathlib import Path

_PREFIX = "v1:"
_NONCE_LEN = 16
_TAG_LEN = 32


class SecretBox:
    """Authenticated stream-cipher box backed by a local key file."""

    def __init__(self, key_file: Path) -> None:
        self.key_file = key_file
        self._lock = threading.RLock()
        self._master: bytes | None = None

    def _load_or_create_key(self) -> bytes:
        with self._lock:
            if self._master is not None:
                return self._master
            if self.key_file.is_file():
                raw = self.key_file.read_text(encoding="utf-8").strip()
                if raw:
                    try:
                        decoded = bytes.fromhex(raw)
                        if len(decoded) == 32:
                            self._master = decoded
                            return decoded
                    except ValueError:
                        pass
            key = secrets.token_bytes(32)
            self.key_file.parent.mkdir(parents=True, exist_ok=True)
            self.key_file.write_text(key.hex(), encoding="utf-8")
            try:
                os.chmod(self.key_file, 0o600)
            except OSError:
                pass
            self._master = key
            return key

    def _keys(self) -> tuple[bytes, bytes]:
        master = self._load_or_create_key()
        enc_key = hashlib.sha256(b"cadence-enc:" + master).digest()
        mac_key = hashlib.sha256(b"cadence-mac:" + master).digest()
        return enc_key, mac_key

    @staticmethod
    def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
        out = bytearray()
        counter = 0
        while len(out) < length:
            block = hmac.new(
                enc_key,
                nonce + counter.to_bytes(4, "big"),
                hashlib.sha256,
            ).digest()
            out.extend(block)
            counter += 1
        return bytes(out[:length])

    def encrypt(self, plaintext: str) -> str:
        data = plaintext.encode("utf-8")
        enc_key, mac_key = self._keys()
        nonce = secrets.token_bytes(_NONCE_LEN)
        stream = self._keystream(enc_key, nonce, len(data))
        cipher = bytes(a ^ b for a, b in zip(data, stream))
        tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
        token = base64.urlsafe_b64encode(nonce + cipher + tag).decode("ascii")
        return f"{_PREFIX}{token}"

    def decrypt(self, token: str) -> str:
        if not token or not token.startswith(_PREFIX):
            raise ValueError("Unsupported encrypted token format")
        raw = base64.urlsafe_b64decode(token[len(_PREFIX) :].encode("ascii"))
        if len(raw) < _NONCE_LEN + _TAG_LEN:
            raise ValueError("Corrupted encrypted token")
        nonce = raw[:_NONCE_LEN]
        tag = raw[-_TAG_LEN:]
        cipher = raw[_NONCE_LEN:-_TAG_LEN]
        enc_key, mac_key = self._keys()
        expected = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise ValueError("Invalid token MAC")
        stream = self._keystream(enc_key, nonce, len(cipher))
        plain = bytes(a ^ b for a, b in zip(cipher, stream))
        return plain.decode("utf-8")
