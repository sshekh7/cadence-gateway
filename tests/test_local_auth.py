from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cadence_gateway.app import create_app
from cadence_gateway.config import GatewayConfig, RuntimePaths, save_config
from cadence_gateway.library import LibraryStore, SecretBox
from cadence_gateway.subsonic.auth import LocalAuthBackend


def test_secret_box_round_trip_and_tamper(tmp_path: Path) -> None:
    box = SecretBox(tmp_path / ".auth_key")
    tok = box.encrypt("super-secret-pw")
    assert tok.startswith("v1:")
    assert box.decrypt(tok) == "super-secret-pw"

    # Reload from persisted key file
    box2 = SecretBox(tmp_path / ".auth_key")
    assert box2.decrypt(tok) == "super-secret-pw"

    # Tampered token must fail MAC check
    bad_tok = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
    with pytest.raises(ValueError):
        box2.decrypt(bad_tok)


def test_local_auth_backend_p_enc_and_token(tmp_path: Path) -> None:
    lib = LibraryStore(tmp_path / "library.db")
    lib.open()
    box = SecretBox(tmp_path / ".auth_key")
    try:
        lib.upsert_user("alice", password_enc=box.encrypt("wonderland"), is_admin=False)
        auth = LocalAuthBackend(lib, box)

        # Plaintext p=
        ok, user = asyncio.run(auth.verify_subsonic_params({"u": "Alice", "p": "wonderland"}))
        assert (ok, user) == (True, "alice")

        # Hex-encoded p=enc:...
        hex_pw = "wonderland".encode("utf-8").hex()
        ok_enc, _ = asyncio.run(auth.verify_subsonic_params({"u": "alice", "p": f"enc:{hex_pw}"}))
        assert ok_enc is True

        # Salted MD5 token (t + s)
        salt = "salty123"
        token = hashlib.md5(f"wonderland{salt}".encode("utf-8")).hexdigest()
        ok_tok, _ = asyncio.run(auth.verify_subsonic_params({"u": "alice", "t": token, "s": salt}))
        assert ok_tok is True

        # Wrong token / wrong password / unknown user
        bad_tok, _ = asyncio.run(auth.verify_subsonic_params({"u": "alice", "t": "deadbeef", "s": salt}))
        assert bad_tok is False
        bad_pw, _ = asyncio.run(auth.verify_subsonic_params({"u": "alice", "p": "wrong"}))
        assert bad_pw is False
        unknown, _ = asyncio.run(auth.verify_subsonic_params({"u": "mallory", "p": "wonderland"}))
        assert unknown is False
    finally:
        lib.close()


def test_users_crud_and_native_ping_get_user(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    paths = RuntimePaths(data_dir)
    save_config(paths, GatewayConfig(mdnsEnabled=False, libraryMode="native"))

    app = create_app(data_dir=data_dir, enable_mdns=False)
    with TestClient(app) as client:
        # Create alice
        r = client.post(
            "/api/cadence/users",
            json={"username": "alice", "password": "pw1", "isAdmin": False},
        )
        assert r.status_code == 200
        assert r.json()["account"]["username"] == "alice"
        assert r.json()["account"]["hasPassword"] is True

        # Native ping rejects wrong password with Subsonic Error 40
        bad_ping = client.get("/rest/ping.view?u=alice&p=wrong&v=1.16.1&c=Cadence&f=json")
        assert bad_ping.status_code == 200
        assert bad_ping.json()["subsonic-response"]["status"] == "failed"
        assert bad_ping.json()["subsonic-response"]["error"]["code"] == 40

        # Native ping succeeds with right password
        good_ping = client.get("/rest/ping.view?u=alice&p=pw1&v=1.16.1&c=Cadence&f=json")
        assert good_ping.status_code == 200
        assert good_ping.json()["subsonic-response"]["status"] == "ok"

        # Native getUser returns role info
        gu = client.get("/rest/getUser.view?u=alice&p=pw1&username=alice&v=1.16.1&c=Cadence&f=json")
        assert gu.status_code == 200
        assert gu.json()["subsonic-response"]["user"]["username"] == "alice"
        assert gu.json()["subsonic-response"]["user"]["adminRole"] is False

        # Reset password
        upd = client.patch("/api/cadence/users/alice", json={"password": "pw2"})
        assert upd.status_code == 200
        good_ping2 = client.get("/rest/ping.view?u=alice&p=pw2&v=1.16.1&c=Cadence&f=json")
        assert good_ping2.json()["subsonic-response"]["status"] == "ok"

        # Admin cannot be deleted
        del_admin = client.delete("/api/cadence/users/admin")
        assert del_admin.status_code == 400

        # Delete alice
        del_alice = client.delete("/api/cadence/users/alice")
        assert del_alice.status_code == 200
