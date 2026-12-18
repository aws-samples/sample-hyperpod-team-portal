"""开发机 proxy 资源级授权 (HTTP + WebSocket)。

授权集合与 authorized-keys 一致: 创建者 / 平台超管 / 被创建者分享的人。
ws-admin / 未分享成员 / 已撤销分享者 / 其他 ws 用户 → HTTP 403, WS 关闭 (4403)。
门户 token (Authorization / access_token / dev_proxy_token) 不得转发给开发机。
"""
from __future__ import annotations

import importlib
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

# 先加载 router (api ↔ orchestration 有循环 import, 单独跑本文件时顺序敏感)
r = importlib.import_module("app.modules.devinstance.api.router")
authk = importlib.import_module("app.modules.devinstance.orchestration.authorized_keys")
visibility = importlib.import_module("app.modules.sharing.visibility")

_ID = "11111111-2222-4333-8444-555555555555"
_ROW = {
    "id": _ID,
    "workspace_id": "ws-alpha",
    "creator_user_id": "alice",
    "phase": "Available",
    "app_type": "jupyterlab",
    "k8s_namespace": "ns",
    "k8s_workspace_name": "dev-x",
}

# token → user; is_admin 只给平台超管 (ws-admin carol 不是平台超管)
_USERS: dict[str, dict[str, Any]] = {
    "tok-alice": {"username": "alice", "user_id": "alice", "is_admin": False},
    "tok-carol": {"username": "carol", "user_id": "carol", "is_admin": False},
    "tok-dave": {"username": "dave", "user_id": "dave", "is_admin": False},
    "tok-bob": {"username": "bob", "user_id": "bob", "is_admin": False},
    "tok-mallory": {"username": "mallory", "user_id": "mallory", "is_admin": False},
    "tok-root": {"username": "root", "user_id": "root", "is_admin": True},
}


@pytest.fixture
def env(monkeypatch):
    state: dict[str, Any] = {"shares": {}, "upstream": []}

    async def fake_user_from_token(token, *, allow_api_token=True):
        if token not in _USERS:
            raise HTTPException(401, "invalid")
        return _USERS[token]

    async def fake_get(db, id_):
        return dict(_ROW) if id_ == _ID else None

    async def fake_shared(ws_id, username, res_type):
        return state["shares"].get((ws_id, username, res_type), set())

    async def fake_target(k8s, row, path):
        return f"http://upstream.local/{path}"

    def handler(req: httpx.Request) -> httpx.Response:
        state["upstream"].append(req)
        return httpx.Response(200, json={"ok": True})

    real_client = httpx.AsyncClient

    def fake_async_client(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real_client(*a, **kw)

    monkeypatch.setattr(r, "user_from_token", fake_user_from_token)
    monkeypatch.setattr(r.crud, "get", fake_get)
    monkeypatch.setattr(visibility, "shared_res_ids", fake_shared)
    monkeypatch.setattr(r, "_resolve_proxy_target", fake_target)
    monkeypatch.setattr(r.httpx, "AsyncClient", fake_async_client)

    app = FastAPI()
    app.include_router(r.router, prefix="/api/v1")
    app.dependency_overrides[r.get_k8s_client] = lambda: object()
    state["client"] = TestClient(app)
    return state


def _url(path: str = "api/kernels") -> str:
    return f"/api/v1/dev-instances/{_ID}/proxy/{path}"


def _bearer(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


# ---------- HTTP ----------

@pytest.mark.parametrize("tok", ["tok-alice", "tok-root"])
def test_http_owner_and_platform_admin_allowed(env, tok):
    resp = env["client"].post(_url(), headers=_bearer(tok))
    assert resp.status_code == 200


@pytest.mark.parametrize("tok", ["tok-carol", "tok-dave", "tok-mallory"])
def test_http_ws_admin_unshared_and_other_ws_denied(env, tok):
    resp = env["client"].post(_url(), headers=_bearer(tok))
    assert resp.status_code == 403
    assert env["upstream"] == []  # 根本没转发


def test_http_share_then_revoke(env):
    env["shares"][("ws-alpha", "bob", "dev")] = {_ID}
    assert env["client"].post(_url(), headers=_bearer("tok-bob")).status_code == 200
    env["shares"].clear()  # 撤销分享
    assert env["client"].post(_url(), headers=_bearer("tok-bob")).status_code == 403


def test_http_query_and_cookie_token_are_authorized(env):
    c = env["client"]
    assert c.get(_url("lab") + "?access_token=tok-mallory").status_code == 403
    c.cookies.set("dev_proxy_token", "tok-mallory")
    assert c.get(_url("lab")).status_code == 403
    c.cookies.set("dev_proxy_token", "tok-alice")
    assert c.get(_url("lab")).status_code == 200


def test_http_no_or_bad_token_401(env):
    assert env["client"].get(_url()).status_code == 401
    assert env["client"].get(_url(), headers=_bearer("nope")).status_code == 401


def test_http_unknown_instance_404(env):
    resp = env["client"].get(
        "/api/v1/dev-instances/nope/proxy/lab", headers=_bearer("tok-alice")
    )
    assert resp.status_code == 404


def test_http_portal_token_not_forwarded(env):
    c = env["client"]
    c.cookies.set("dev_proxy_token", "tok-alice")
    c.cookies.set("_xsrf", "x1")
    resp = c.get(
        _url("lab") + "?access_token=tok-alice&foo=bar",
        headers=_bearer("tok-alice"),
    )
    assert resp.status_code == 200
    up = env["upstream"][-1]
    assert "authorization" not in up.headers
    assert "access_token" not in str(up.url)
    assert "foo=bar" in str(up.url)
    cookie = up.headers.get("cookie", "")
    assert "dev_proxy_token" not in cookie
    assert "_xsrf=x1" in cookie


def test_cookie_only_set_after_authorization(env):
    resp = env["client"].get(_url("lab") + "?access_token=tok-mallory")
    assert resp.status_code == 403
    assert "dev_proxy_token" not in resp.headers.get("set-cookie", "")


# ---------- WebSocket ----------

def _ws_close_code(client: TestClient, url: str) -> int:
    with pytest.raises(WebSocketDisconnect) as ei, client.websocket_connect(url) as ws:
        ws.receive_text()
    return ei.value.code


@pytest.mark.parametrize("tok", ["tok-carol", "tok-dave", "tok-mallory"])
def test_ws_denied(env, tok):
    code = _ws_close_code(env["client"], _url("api/kernels/k/channels") + f"?access_token={tok}")
    assert code == 4403


def test_ws_denied_via_cookie(env):
    env["client"].cookies.set("dev_proxy_token", "tok-carol")
    assert _ws_close_code(env["client"], _url("api/kernels/k/channels")) == 4403


def test_ws_no_token_4401(env):
    assert _ws_close_code(env["client"], _url("api/kernels/k/channels")) == 4401


def test_ws_owner_accepted_and_token_stripped(env, monkeypatch):
    import websockets

    seen: dict[str, str] = {}

    def fake_connect(url, **kw):
        seen["url"] = url
        raise OSError("no upstream in test")

    monkeypatch.setattr(websockets, "connect", fake_connect)
    with env["client"].websocket_connect(
        _url("api/kernels/k/channels") + "?access_token=tok-alice&session_id=s1"
    ):
        pass  # 握手被 accept 即通过授权
    assert "access_token" not in seen["url"]
    assert "session_id=s1" in seen["url"]


# ---------- 闸本身 ----------

@pytest.mark.asyncio
async def test_gate_rejects_none_user():
    with pytest.raises(HTTPException) as ei:
        await authk.assert_can_open_dev_instance(dict(_ROW), None)
    assert ei.value.status_code == 401


def test_strip_query():
    assert r._strip_portal_token_from_query("access_token=a&x=1") == "x=1"
    assert r._strip_portal_token_from_query("") == ""
