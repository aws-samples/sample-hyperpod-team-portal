"""回归: 浏览器 JupyterLab/Code Editor 代理与遗留 ssm-init 接口已删除 (VDP H1-4230574 跟进).

- 不再有 /dev-instances/{id}/proxy/* 与 /dev-instances/{id}/ssm-init 路由
- /proxy/ 路径不再接受 ?access_token= query / dev_proxy_token cookie 鉴权
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.auth_middleware import AuthMiddleware
from app.core.config import Settings
from app.modules.devinstance.api.router import router


def _paths() -> set[str]:
    return {getattr(r, "path", "") for r in router.routes}


def test_proxy_routes_removed():
    assert not any("/proxy/" in p for p in _paths())


def test_ssm_init_route_removed():
    assert not any(p.endswith("/ssm-init") for p in _paths())


def test_query_token_setting_removed():
    assert "enable_dev_proxy_query_token" not in Settings.model_fields
    assert "dev_proxy_local_target" not in Settings.model_fields


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    calls: list[str] = []

    def _fake_verify(token: str, settings: object) -> dict[str, str]:
        calls.append(token)
        return {"sub": "u"}

    monkeypatch.setattr("app.core.cognito_jwt.verify_cognito_id_token", _fake_verify)
    app = FastAPI()
    app.add_middleware(AuthMiddleware)

    @app.get("/api/v1/dev-instances/{id}/proxy/{path:path}")
    def _proxy(id: str, path: str) -> dict[str, str]:  # noqa: A002
        return {"ok": "reached"}

    @app.get("/api/v1/logs/stream")
    def _logs() -> dict[str, str]:
        return {"ok": "reached"}

    c = TestClient(app)
    c.calls = calls  # type: ignore[attr-defined]
    return c


def test_proxy_path_rejects_query_token(client: TestClient):
    r = client.get("/api/v1/dev-instances/x/proxy/lab?access_token=tok")
    assert r.status_code == 401
    assert client.calls == []  # type: ignore[attr-defined]


def test_proxy_path_rejects_cookie_token(client: TestClient):
    client.cookies.set("dev_proxy_token", "tok")
    r = client.get("/api/v1/dev-instances/x/proxy/lab")
    assert r.status_code == 401
    assert client.calls == []  # type: ignore[attr-defined]


def test_logs_stream_still_accepts_query_token(client: TestClient):
    r = client.get("/api/v1/logs/stream?access_token=tok")
    assert r.status_code == 200
    assert client.calls == ["tok"]  # type: ignore[attr-defined]
