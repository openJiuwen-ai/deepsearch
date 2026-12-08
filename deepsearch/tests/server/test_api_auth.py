# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""API Token 认证及非回环绑定校验单测。"""

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import pytest

from server.core.api_auth import (
    API_TOKEN_ENV,
    require_api_token,
    validate_bind_security,
)


def _build_test_app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(require_api_token)])

    @app.post("/api/test/json")
    async def json_endpoint(payload: dict):
        return {"space_id": payload.get("space_id")}

    @app.post("/api/test/spaces/{space_id}/items")
    async def path_endpoint(space_id: str, payload: dict):
        return {"path": space_id, "body": payload.get("space_id")}

    @app.post("/api/test/upload")
    async def upload_endpoint(space_id: str | None = None):
        return {"ok": True}

    return app


def test_require_api_token_enforces_when_configured(monkeypatch):
    monkeypatch.setenv(API_TOKEN_ENV, "secret-token-123")
    client = TestClient(_build_test_app())

    resp = client.post("/api/test/json", json={"space_id": "s1"})
    assert resp.status_code == 401

    resp_ok = client.post(
        "/api/test/json",
        json={"space_id": "s1"},
        headers={"Authorization": "Bearer secret-token-123"},
    )
    assert resp_ok.status_code == 200

    resp_x = client.post(
        "/api/test/json",
        json={"space_id": "s1"},
        headers={"X-API-Token": "secret-token-123"},
    )
    assert resp_x.status_code == 200


def test_validate_bind_security(monkeypatch):
    monkeypatch.delenv(API_TOKEN_ENV, raising=False)
    validate_bind_security("127.0.0.1")
    validate_bind_security("localhost")
    validate_bind_security("::1")
    with pytest.raises(RuntimeError):
        validate_bind_security("0.0.0.0")

    monkeypatch.setenv(API_TOKEN_ENV, "token-xyz")
    validate_bind_security("0.0.0.0")
