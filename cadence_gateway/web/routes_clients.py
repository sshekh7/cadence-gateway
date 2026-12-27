"""REST surface for connected OpenSubsonic client visibility and access controls."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel


class ClientStateBody(BaseModel):
    blocked: bool | None = None
    allowDownloads: bool | None = None


class CreateUserBody(BaseModel):
    username: str
    password: str
    name: str | None = None
    isAdmin: bool = False


class UpdateUserBody(BaseModel):
    password: str | None = None
    name: str | None = None
    isAdmin: bool | None = None


def build_clients_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/cadence/users")
    async def list_users(request: Request) -> dict:
        rt = request.app.state.runtime
        users: set[str] = {"admin"}
        users.update(rt.auth.known_users())
        users.update(rt.taste.list_users())
        for c in rt.clients.list_clients():
            u = str(c.get("user") or "").strip().lower()
            if u:
                users.add(u)
        return {"users": sorted(users), "accounts": rt.library.list_users()}

    @router.post("/api/cadence/users")
    async def create_user(body: CreateUserBody, request: Request) -> dict:
        rt = request.app.state.runtime
        uname = (body.username or "").strip().lower()
        if not uname or not all(ch.isalnum() or ch in ("_", "-", ".") for ch in uname):
            raise HTTPException(
                status_code=400,
                detail="Username must be alphanumeric (a-z, 0-9, _, -, .)",
            )
        if not body.password:
            raise HTTPException(status_code=400, detail="Password is required")
        enc = rt.secret_box.encrypt(body.password)
        account = rt.library.upsert_user(
            uname,
            name=body.name or uname,
            password_enc=enc,
            is_admin=body.isAdmin,
        )
        return {"ok": True, "account": account}

    @router.patch("/api/cadence/users/{username}")
    async def update_user(username: str, body: UpdateUserBody, request: Request) -> dict:
        rt = request.app.state.runtime
        uname = (username or "").strip().lower()
        if rt.library.get_user(uname) is None:
            raise HTTPException(status_code=404, detail="User not found")
        enc = rt.secret_box.encrypt(body.password) if body.password else None
        account = rt.library.upsert_user(
            uname,
            name=body.name,
            password_enc=enc,
            is_admin=body.isAdmin,
        )
        return {"ok": True, "account": account}

    @router.delete("/api/cadence/users/{username}")
    async def delete_user(username: str, request: Request) -> dict:
        rt = request.app.state.runtime
        uname = (username or "").strip().lower()
        if uname == "admin":
            raise HTTPException(status_code=400, detail="Cannot delete admin account")
        removed = rt.library.delete_user(uname)
        if not removed:
            raise HTTPException(status_code=404, detail="User not found")
        return {"ok": True}

    @router.get("/api/cadence/clients")
    async def list_clients(request: Request) -> dict:
        rt = request.app.state.runtime
        return {"clients": rt.clients.list_clients()}

    @router.post("/api/cadence/clients/{client_id}/state")
    async def set_client_state(
        client_id: str, body: ClientStateBody, request: Request
    ) -> dict:
        rt = request.app.state.runtime
        entry = rt.clients.update_state(
            client_id,
            blocked=body.blocked,
            allow_downloads=body.allowDownloads,
        )
        if entry is None:
            raise HTTPException(status_code=404, detail="Client not found")
        return {"ok": True, "client": entry}

    @router.delete("/api/cadence/clients/{client_id}")
    async def delete_client(client_id: str, request: Request) -> dict:
        rt = request.app.state.runtime
        removed = rt.clients.remove(client_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Client not found")
        return {"ok": True}

    return router
