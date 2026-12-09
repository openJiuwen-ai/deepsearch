# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""API Token 认证、多来源 space_id 校验及非回环绑定校验单测。"""

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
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


def test_missing_content_type_json_body_still_checked(monkeypatch):
    """无 Content-Type 头（或空值）+ JSON body 必须仍走 space_id 白名单校验。

    FastAPI 对缺失 Content-Type 的请求仍会 request.json() 解析 body 并
    绑定 Pydantic 模型；校验依赖若仅在 JSON Content-Type 下解析 body，
    无 Content-Type 的 JSON 请求体将完全绕过白名单（端点以越权 space_id
    正常执行）。JSON 判定须与 FastAPI 的 body 解析判定同源对齐。
    """
    monkeypatch.delenv(API_TOKEN_ENV, raising=False)
    monkeypatch.setenv(ALLOWED_SPACES_ENV, "space_a")
    client = TestClient(_build_test_app())

    # 缺失 Content-Type 头 + 越权 JSON body → 404
    resp_no_ct = client.post("/api/test/json", content='{"space_id":"space_b"}')
    assert resp_no_ct.status_code == 404

    # Content-Type 空值 + 越权 JSON body → 404
    resp_empty_ct = client.post(
        "/api/test/json",
        content='{"space_id":"space_b"}',
        headers={"Content-Type": ""},
    )
    assert resp_empty_ct.status_code == 404

    # 对照：缺失 Content-Type + 白名单内 body 正常放行
    resp_ok = client.post("/api/test/json", content='{"space_id":"space_a"}')
    assert resp_ok.status_code == 200

    # 对照：缺失 Content-Type + JSON body 越权值同时出现在 query（掩护）→ 404
    resp_shadowed = client.post(
        "/api/test/json?space_id=space_a",
        content='{"space_id":"space_b"}',
    )
    assert resp_shadowed.status_code == 404


def test_non_ascii_content_type_does_not_raise():
    """含非 ASCII 字节（obs-text）的 Content-Type 不得抛异常（500），语义可预期。

    Starlette 的 header 值经 latin-1 解码可含 0x80-0xFF 字节。Python 3.12+
    的 email.message 对非 ASCII header 值不再抛 UnicodeEncodeError（走
    backslashreplace），get_content_subtype 返回原值、不匹配 JSON → 正常
    判定为非 JSON body；Python 3.11 及以下按 ascii 编码会抛
    UnicodeEncodeError——实现中以 try/except (UnicodeError, ValueError)
    fail-closed（仍按 JSON 尝试解析 body，越权 space_id 照常被拦），两种
    版本行为均不抛异常、不产生 500。直接构造 ASGI scope 测试（httpx 客户
    端侧会先拒绝非 ASCII header 值，无法经由 TestClient 构造该场景）。
    """
    import asyncio

    from server.core.api_auth import _extract_space_ids

    async def _extract(header_value: bytes, body: bytes) -> list:
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        request = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/test/json",
                "root_path": "",
                "query_string": b"",
                "server": ("testserver", 80),
                "client": ("testclient", 123),
                "headers": [(b"content-type", header_value)] if header_value else [],
            },
            receive=receive,
        )
        return await _extract_space_ids(request)

    # 非 ASCII（latin-1 obs-text）Content-Type：不抛异常（修复前 Python 3.11
    # 及以下会 UnicodeEncodeError 冒泡成 500）
    ids = asyncio.run(_extract(b"application/js\xf6n", b'{"space_id":"space_b"}'))
    assert isinstance(ids, list)

    # 缺失 Content-Type + 越权 JSON body（既有对齐行为复核）
    ids_missing = asyncio.run(_extract(None, b'{"space_id":"space_b"}'))
    assert ids_missing == ["space_b"]


def test_validate_bind_security(monkeypatch):
    monkeypatch.delenv(API_TOKEN_ENV, raising=False)
    validate_bind_security("127.0.0.1")
    validate_bind_security("localhost")
    validate_bind_security("::1")
    with pytest.raises(RuntimeError):
        validate_bind_security("0.0.0.0")

    monkeypatch.setenv(API_TOKEN_ENV, "token-xyz")
    validate_bind_security("0.0.0.0")
