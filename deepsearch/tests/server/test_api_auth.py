# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""API Token 认证、多来源 space_id 校验及非回环绑定校验单测。"""

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.requests import Request
import pytest

from server.core.api_auth import (
    ALLOWED_SPACES_ENV,
    API_TOKEN_ENV,
    require_api_token,
    require_authorized_space,
    validate_bind_security,
)


def _build_test_app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(require_api_token), Depends(require_authorized_space)])

    class _SpaceModel(BaseModel):
        space_id: str

    @app.post("/api/test/json")
    async def json_endpoint(payload: dict):
        return {"space_id": payload.get("space_id")}

    @app.post("/api/test/model")
    async def model_endpoint(payload: _SpaceModel):
        return {"space_id": payload.space_id}

    @app.post("/api/test/spaces/{space_id}/items")
    async def path_endpoint(space_id: str, payload: dict):
        return {"path": space_id, "body": payload.get("space_id")}

    @app.post("/api/test/upload")
    async def upload_endpoint(space_id: str | None = None):
        return {"ok": True}

    @app.get("/api/test/empty")
    async def empty_endpoint(space_id: str):
        return {"space_id": space_id}

    return app


def test_require_api_token_enforces_when_configured(monkeypatch):
    monkeypatch.setenv(API_TOKEN_ENV, "secret-token-123")
    monkeypatch.delenv(ALLOWED_SPACES_ENV, raising=False)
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


def test_require_authorized_space_blocks_cross_source_bypass(monkeypatch):
    """F-008：禁止以合法 query space_id 掩护 JSON/form body 中的越权 space_id。"""
    monkeypatch.delenv(API_TOKEN_ENV, raising=False)
    monkeypatch.setenv(ALLOWED_SPACES_ENV, "space_a")
    client = TestClient(_build_test_app())

    # query=space_a（合法）+ JSON body=space_b（越权）必须返回 404
    resp_json = client.post("/api/test/json?space_id=space_a", json={"space_id": "space_b"})
    assert resp_json.status_code == 404

    # 多个同名 query 参数包含越权值必须返回 404
    resp_multi_q = client.post(
        "/api/test/json?space_id=space_a&space_id=space_b",
        json={"space_id": "space_a"},
    )
    assert resp_multi_q.status_code == 404

    # path=space_a + JSON body=space_b 必须返回 404
    resp_path_body = client.post("/api/test/spaces/space_a/items", json={"space_id": "space_b"})
    assert resp_path_body.status_code == 404

    # multipart form：query=space_a + form=space_b 必须返回 404
    resp_form = client.post(
        "/api/test/upload?space_id=space_a",
        data={"space_id": "space_b"},
    )
    assert resp_form.status_code == 404

    # 全部来源一致且在白名单内放行
    resp_ok = client.post("/api/test/json?space_id=space_a", json={"space_id": "space_a"})
    assert resp_ok.status_code == 200


def test_require_authorized_space_conflicting_allowed_spaces_rejected(monkeypatch):
    """即使两个 space_id 都在白名单内，跨来源不一致也拒绝，防止请求语义混淆。"""
    monkeypatch.delenv(API_TOKEN_ENV, raising=False)
    monkeypatch.setenv(ALLOWED_SPACES_ENV, "space_a,space_b")
    client = TestClient(_build_test_app())

    resp = client.post("/api/test/json?space_id=space_a", json={"space_id": "space_b"})
    assert resp.status_code == 404


def test_require_authorized_space_blocks_missing_or_empty_content_type_json(monkeypatch):
    """F-008 回归：缺失或为空的 Content-Type 仍会被 FastAPI 按 JSON 解析，必须同步校验 space_id。"""
    monkeypatch.delenv(API_TOKEN_ENV, raising=False)
    monkeypatch.setenv(ALLOWED_SPACES_ENV, "space_a")
    client = TestClient(_build_test_app())

    # 1. 完全不带 Content-Type 头 + 越权 JSON body -> 404
    resp_no_ct = client.post(
        "/api/test/model",
        content=b'{"space_id":"space_b"}',
    )
    assert resp_no_ct.status_code == 404

    # 2. 空 Content-Type 头 + 越权 JSON body -> 404
    resp_empty_ct = client.post(
        "/api/test/model",
        content=b'{"space_id":"space_b"}',
        headers={"Content-Type": ""},
    )
    assert resp_empty_ct.status_code == 404

    # 3. 空白 Content-Type 头 + 越权 JSON body -> 404
    resp_ws_ct = client.post(
        "/api/test/model",
        content=b'{"space_id":"space_b"}',
        headers={"Content-Type": "   "},
    )
    assert resp_ws_ct.status_code == 404

    # 4. *+json 变体 + 越权 JSON body -> 404
    resp_plus_json = client.post(
        "/api/test/model",
        content=b'{"space_id":"space_b"}',
        headers={"Content-Type": "application/problem+json; charset=utf-8"},
    )
    assert resp_plus_json.status_code == 404

    # 5. 无 Content-Type 头 + 合法白名单 space_id -> 200
    resp_ok = client.post(
        "/api/test/model",
        content=b'{"space_id":"space_a"}',
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json() == {"space_id": "space_a"}

    # 6. 无请求体且无 Content-Type 的 GET 查询请求 -> 正常校验 query 参数并放行/拒绝
    resp_get_ok = client.get("/api/test/empty?space_id=space_a")
    assert resp_get_ok.status_code == 200
    resp_get_deny = client.get("/api/test/empty?space_id=space_b")
    assert resp_get_deny.status_code == 404


def test_non_ascii_and_unparseable_content_type_fails_closed(monkeypatch):
    """吸收 PR 512 加固：非 ASCII（obs-text）或解析异常的 Content-Type 不得冒泡 500，且异常时按 JSON fail-closed 拦截越权。"""
    import asyncio
    from fastapi import HTTPException
    from server.core import api_auth

    async def _make_request(header_value: bytes | None, body: bytes) -> Request:
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        return Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/test/model",
                "root_path": "",
                "query_string": b"",
                "server": ("testserver", 80),
                "client": ("testclient", 123),
                "headers": [(b"content-type", header_value)] if header_value is not None else [],
            },
            receive=receive,
        )

    ids = asyncio.run(
        api_auth._extract_space_ids(
            asyncio.run(_make_request(b"application/js\xf6n", b'{"space_id":"space_b"}'))
        )
    )
    assert isinstance(ids, list)

    # 模拟 Python 3.11 及以下 email.message 对非 ASCII header 抛 UnicodeEncodeError
    class _FailingMessage:
        def __setitem__(self, key, val):
            raise UnicodeEncodeError("ascii", "\xf6", 0, 1, "ordinal not in range(128)")

    monkeypatch.setattr(api_auth.email.message, "Message", _FailingMessage)
    monkeypatch.delenv(API_TOKEN_ENV, raising=False)
    monkeypatch.setenv(ALLOWED_SPACES_ENV, "space_a")

    req = asyncio.run(_make_request(b"application/js\xf6n", b'{"space_id":"space_b"}'))
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(api_auth.require_authorized_space(req))
    assert exc_info.value.status_code == 404


def test_validate_bind_security(monkeypatch):
    monkeypatch.delenv(API_TOKEN_ENV, raising=False)
    validate_bind_security("127.0.0.1")
    validate_bind_security("localhost")
    validate_bind_security("::1")
    with pytest.raises(RuntimeError):
        validate_bind_security("0.0.0.0")

    monkeypatch.setenv(API_TOKEN_ENV, "token-xyz")
    validate_bind_security("0.0.0.0")
