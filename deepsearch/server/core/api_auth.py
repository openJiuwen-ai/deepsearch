# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""API 认证与租户归属校验。

此前 deepsearch 服务所有路由均无认证（F-009），且 space_id 由请求体提供、
从不与主体比对（F-008），未认证调用者可跨租户列/读/删。这里提供：

1. ``require_api_token``：可配置的 Bearer Token 认证依赖。设置环境变量
   ``API_AUTH_TOKEN`` 后，挂载该依赖的所有 /api/* 路由强制校验
   （支持 ``Authorization: Bearer <token>`` 或 ``X-API-Token`` 头，
   使用恒定时间比较）；未设置时跳过校验。
2. ``require_authorized_space``：租户归属校验依赖。设置
   ``API_AUTH_ALLOWED_SPACES``（逗号分隔白名单）后，请求中的 space_id
   （路径参数、查询参数、JSON 请求体或 multipart 表单字段，任一来源取到
   即校验）必须位于白名单内，越权空间统一按 404 处理，避免跨租户枚举
   与操作；未设置时放行。
3. ``validate_bind_security``：启动期安全校验。绑定非回环地址且未配置
   ``API_AUTH_TOKEN`` 时直接拒绝启动（fail closed），避免默认部署将
   无认证服务暴露到非回环网络。
"""
import hmac
import logging
import os
from email.message import Message
from typing import Annotated, Optional

from fastapi import Header, HTTPException, Request, status

logger = logging.getLogger(__name__)

API_TOKEN_ENV = "API_AUTH_TOKEN"
ALLOWED_SPACES_ENV = "API_AUTH_ALLOWED_SPACES"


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


def _allowed_spaces() -> list[str]:
    raw = os.getenv(ALLOWED_SPACES_ENV, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _collect_str_values(raw) -> list[str]:
    if isinstance(raw, str) and raw:
        return [raw]
    return []


async def _extract_space_ids(request: Request) -> list[str]:
    """收集路径参数、查询参数、JSON 请求体或表单中的全部 space_id。

    不提前返回首个命中项：调用方可能同时在查询串与请求体/表单里提供
    ``space_id``（或传多个同名查询/表单参数），必须全部收集后逐一校验，
    防止以白名单 query 参数掩护越权 body 的跨租户绕过。
    同时按 ``Content-Type`` 分流请求体解析，避免对 multipart 文件上传
    无条件调用 ``request.json()`` 造成整份上传数据在内存中冗余缓冲。

    JSON 判定必须与 FastAPI 的 body 解析行为完全对齐（fastapi/routing.py
    的 get_request_handler）：**缺失 ``Content-Type`` 头（或空值）时
    FastAPI 仍会按 JSON 解析请求体并绑定到 Pydantic 模型**。这里若仅对
    JSON Content-Type 解析 body，无 Content-Type 的 JSON 请求体就会完全
    绕过 space_id 白名单校验（端点照常以越权 space_id 执行，已实测复现）。
    判定复用 ``email.message.Message`` 的 get_content_maintype /
    get_content_subtype 逻辑，与 FastAPI 同源。
    """
    found: list[str] = []

    path_space = request.path_params.get("space_id") if request.path_params else None
    found.extend(_collect_str_values(path_space))

    if request.query_params:
        for val in request.query_params.getlist("space_id"):
            found.extend(_collect_str_values(val))

    content_type_value = request.headers.get("content-type")
    if not content_type_value:
        # 与 FastAPI 对齐：缺失 Content-Type 头时同样按 JSON 尝试解析
        is_json_body = True
    else:
        try:
            parsed = Message()
            parsed["content-type"] = content_type_value
            is_json_body = parsed.get_content_maintype() == "application" and (
                parsed.get_content_subtype() == "json"
                or parsed.get_content_subtype().endswith("+json")
            )
        except ValueError:
            # Starlette 的 header 值经 latin-1 解码，可含 obs-text（0x80-0xFF）
            # 非 ASCII 字节：Python 3.11 及以下 Message.__setitem__ 按 ascii
            # 编码会抛 UnicodeEncodeError（FastAPI 同源解析处将其包装为 400，
            # 依赖内不包装会冒泡成 500）。UnicodeEncodeError 是 ValueError 的
            # 子类，此处单捕 ValueError 即可同时覆盖（避免同类异常重复捕获）。
            # 按 fail-closed 处理：仍按 JSON 尝试解析 body，越权 space_id 照
            # 常被拦；body 非 JSON 时 FastAPI 侧同样解析失败返回 422/400，
            # 语义一致。
            logger.debug("[AUTH] Unparseable Content-Type header: %r", content_type_value)
            is_json_body = True
    if is_json_body:
        try:
            payload = await request.json()
        except ValueError as exc:
            logger.debug("[AUTH] Failed to parse JSON body when extracting space_id: %s", exc)
            payload = None
        if isinstance(payload, dict):
            found.extend(_collect_str_values(payload.get("space_id")))
    elif content_type_value:
        content_type = content_type_value.split(";", 1)[0].strip().lower()
        if content_type in ("multipart/form-data", "application/x-www-form-urlencoded"):
            try:
                form = await request.form()
            except Exception as exc:
                logger.debug("[AUTH] Failed to parse form body when extracting space_id: %s", exc)
                form = None
            if form is not None:
                for val in form.getlist("space_id"):
                    found.extend(_collect_str_values(val))

    return found


async def require_authorized_space(request: Request) -> None:
    """校验请求中出现的所有 space_id 是否属于当前主体。

    配置了 ``API_AUTH_ALLOWED_SPACES`` 白名单后，路径/查询/请求体中任一
    ``space_id`` 不在白名单内，或不同来源提供了不一致的 ``space_id``，
    统一按 404（资源不存在）处理；未配置白名单时放行。
    """
    allowed = _allowed_spaces()
    if not allowed:
        return
    space_ids = await _extract_space_ids(request)
    if not space_ids:
        return
    unauthorized = [sid for sid in space_ids if sid not in allowed]
    if unauthorized or len(set(space_ids)) > 1:
        logger.warning(
            "[AUTH] Rejected request with unauthorized or conflicting space_id(s): %s",
            space_ids,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Resource not found",
        )
