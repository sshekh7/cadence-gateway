from __future__ import annotations

import asyncio
from pathlib import Path

from cadence_gateway.store.clients import ClientRegistry
from cadence_gateway.store.metadata import MetadataStore
from cadence_gateway.subsonic.auth import NavidromeAuthBackend
from cadence_gateway.taste.store import TasteStore


class _FakeProxy:
    def __init__(self, status: str = "ok") -> None:
        self.status = status
        self.calls = 0

    async def query_json(self, path: str, *, params=None, timeout: float = 3.0):
        self.calls += 1
        return {"subsonic-response": {"status": self.status}}


def test_taste_store_multi_user_isolation(tmp_path: Path) -> None:
    store = TasteStore(tmp_path / "taste.db")
    store.open()
    try:
        meta = {"artist": "Daft Punk", "title": "Instant Crush", "album": "RAM", "genre": "Electronic", "duration": 337}
        store.on_scrobble("t1", submission=True, client_key="admin::Cadence", track_meta=meta, user_id="admin")
        store.on_star("t1", is_starred=True, track_meta=meta, user_id="admin")

        store.on_scrobble("t1", submission=False, client_key="alice::Amperfy", track_meta=meta, user_id="alice")
        store.set_track_override("t1", action="ban", user_id="alice")

        admin_stat = store.get_track_stat("t1", user_id="admin")
        alice_stat = store.get_track_stat("t1", user_id="alice")
        assert admin_stat is not None and alice_stat is not None
        assert admin_stat["starred"] == 1
        assert admin_stat["banned"] == 0
        assert alice_stat["starred"] == 0
        assert alice_stat["banned"] == 1

        assert len(store.get_top_tracks(limit=10, user_id="admin")) == 1
        assert len(store.get_top_tracks(limit=10, user_id="alice")) == 0

        assert store.stats_summary(user_id="admin")["events"] >= 1
        assert store.stats_summary(user_id="alice")["events"] >= 1
        assert set(store.list_users()) >= {"admin", "alice"}
    finally:
        store.close()


def test_metadata_user_starred_isolation(tmp_path: Path) -> None:
    meta = MetadataStore(tmp_path / "virtual_metadata.json")
    meta.load()
    meta.get_user_starred("admin")["ext_a"] = {"id": "ext_a", "title": "Track A"}
    meta.get_user_starred("alice")["ext_b"] = {"id": "ext_b", "title": "Track B"}

    assert "ext_a" in meta.starred
    assert "ext_b" not in meta.starred
    assert "ext_b" in meta.get_user_starred("alice")
    assert meta.all_starred_ids() == {"ext_a", "ext_b"}
    assert meta.is_starred_by_any("ext_b") is True


def test_auth_backend_verify_and_cache() -> None:
    ok_proxy = _FakeProxy(status="ok")
    auth = NavidromeAuthBackend(ok_proxy, ttl_sec=60.0)  # type: ignore[arg-type]

    allowed, user = asyncio.run(auth.verify_subsonic_params({"u": "Alice", "p": "secret"}))
    assert allowed is True
    assert user == "alice"
    assert ok_proxy.calls == 1

    # Second call with same credentials hits TTL cache
    allowed2, user2 = asyncio.run(auth.verify_subsonic_params({"u": "Alice", "p": "secret"}))
    assert allowed2 is True
    assert user2 == "alice"
    assert ok_proxy.calls == 1

    bad_proxy = _FakeProxy(status="failed")
    bad_auth = NavidromeAuthBackend(bad_proxy, ttl_sec=60.0)  # type: ignore[arg-type]
    denied, bad_user = asyncio.run(bad_auth.verify_subsonic_params({"u": "Mallory", "p": "wrong"}))
    assert denied is False
    assert bad_user == "mallory"


def test_client_registry_blocking_and_persistence(tmp_path: Path) -> None:
    path = tmp_path / "clients.json"
    reg = ClientRegistry(path)
    entry = reg.record_request(user="Alice", client_name="Amperfy", ip="100.64.0.2", endpoint="/rest/ping.view")
    cid = entry["id"]

    blocked, allow_dl = reg.get_policy("alice", "Amperfy", "100.64.0.2")
    assert (blocked, allow_dl) == (False, True)

    reg.update_state(cid, blocked=True, allow_downloads=False)
    blocked, allow_dl = reg.get_policy("alice", "Amperfy", "100.64.0.2")
    assert (blocked, allow_dl) == (True, False)

    # Reload from disk
    reg2 = ClientRegistry(path)
    blocked2, allow_dl2 = reg2.get_policy("alice", "Amperfy", "100.64.0.2")
    assert (blocked2, allow_dl2) == (True, False)
    assert reg2.remove(cid) is True
    assert reg2.list_clients() == []
