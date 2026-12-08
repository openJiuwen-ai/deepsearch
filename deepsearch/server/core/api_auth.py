# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""API 认证与租户归属校验。

此前 deepsearch 服务所有路由均无认证（F-009），未认证调用者可匿名访问
全部接口。这里提供：

1. ``require_api_token``：可配置的 Bearer Token 认证依赖。设置环境变量
   ``API_AUTH_TOKEN`` 后，挂载该依赖的所有 /api/* 路由强制校验
   （支持 ``Authorization: Bearer <token>`` 或 ``X-API-Token`` 头，
   使用恒定时间比较）；未设置时跳过校验。
2. ``validate_bind_security``：启动期安全校验。绑定非回环地址且未配置
   ``API_AUTH_TOKEN`` 时直接拒绝启动（fail closed），避免默认部署将
   无认证服务暴露到非回环网络。
"""
import hmac
import os
from typing import Annotated, Optional

from fastapi import Header, HTTPException, status

API_TOKEN_ENV = "API_AUTH_TOKEN"


def auth_enabled() -> bool:
    """是否已启用 API Token 认证。"""
    return bool(os.getenv(API_TOKEN_ENV, "").strip())


def require_api_token(
    authorization: Annotated[Optional[str], Header(description="Bearer Token")] = None,
    x_api_token: Annotated[Optional[str], Header(description="API Token")] = None,
) -> None:
    """校验 API Token；未配置 ``API_AUTH_TOKEN`` 时放行。

    支持 ``Authorization: Bearer <token>`` 与 ``X-API-Token`` 两种请求头，
    使用恒定时间比较防时序侧信道。
    """
    expected = os.getenv(API_TOKEN_ENV, "").strip()
    if not expected:
        return
    provided = ""
    if authorization and authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip()
    elif x_api_token:
        provided = x_api_token.strip()
    if not provided or not _tokens_equal(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid API token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _tokens_equal(provided: str, expected: str) -> bool:
    """恒定时间比较；先 encode 为 bytes，非 ASCII 输入一律按不匹配处理。

    ``hmac.compare_digest`` 对 str 参数要求两者均为 ASCII，否则抛
    TypeError（表现为 500）。encode 为 bytes 后比较恒安全，任何编码
    异常都按 401 拒绝，不向外泄露差异。
    """
    try:
        return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
    except (UnicodeEncodeError, TypeError):
        return False


def validate_bind_security(host: str) -> None:
    """启动期校验：非回环绑定必须配置 ``API_AUTH_TOKEN``（fail closed）。

    历史默认监听 ``0.0.0.0`` 且未配置 token 时全路由匿名可达，等同修复
    前状态。这里在 uvicorn 启动前拦截该组合。
    """
    if auth_enabled():
        return
    normalized = (host or "").strip().lower()
    loopback = {"", "localhost", "127.0.0.1", "::1", "[::1]"}
    if normalized not in loopback:
        raise RuntimeError(
            "Refusing to bind deepsearch server to a non-loopback address "
            f"({host}) without API authentication. Set API_AUTH_TOKEN "
            "(recommended) or bind HOST to 127.0.0.1/localhost."
        )
