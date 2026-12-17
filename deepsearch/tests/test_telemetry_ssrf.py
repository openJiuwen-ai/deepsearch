# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import socket

import pytest
from server import telemetry_event_server as srv


def test_validate_external_http_url_rejects_schemes_and_private_ips(monkeypatch):
    with pytest.raises(ValueError, match="http or https"):
        srv._validate_external_http_url("file:///etc/passwd", "base_url")

    for bad in (
        "http://127.0.0.1:8080/reader",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.1/reader",
        "http://[::1]/reader",
        "http://[::ffff:127.0.0.1]/reader",
        "http://localhost:8000",
        "http://svc.internal/api",
        "http://app.localhost/api",
        "http://printer.local/api",
    ):
        with pytest.raises(ValueError):
            srv._validate_external_http_url(bad, "web_fetch_provider_config.base_url")

    # DNS resolution returning loopback must be rejected (covers nip.io / integer IP bypasses).
    monkeypatch.setattr(
        srv.socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))],
    )
    with pytest.raises(ValueError, match="resolves to non-public IP"):
        srv._validate_external_http_url("http://127.0.0.1.nip.io/reader", "web_fetch_provider_config.base_url")
    with pytest.raises(ValueError, match="resolves to non-public IP"):
        srv._validate_external_http_url("http://2130706433/reader", "web_fetch_provider_config.base_url")

    # Public resolution succeeds.
    monkeypatch.setattr(
        srv.socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    srv._validate_external_http_url("https://r.jina.ai/", "web_fetch_provider_config.base_url")


def test_web_fetch_provider_config_validates_only_explicit_client_base_url(monkeypatch):
    # Operator-configured internal default must NOT be rejected when client omits base_url.
    monkeypatch.setattr(
        srv._AC_CONFIG.web_fetch_provider_config,
        "base_url",
        "http://10.0.0.5:8080/reader",
    )
    fetch_in_default = srv.WebFetchProviderFieldsIn(provider_name="jina")
    assert "base_url" not in fetch_in_default.model_fields_set
    cfg = srv._web_fetch_provider_config_for_agent(fetch_in_default)
    assert cfg["base_url"] == "http://10.0.0.5:8080/reader"

    # Explicit client-supplied internal base_url MUST still be rejected.
    fetch_in_explicit = srv.WebFetchProviderFieldsIn(
        provider_name="jina",
        base_url="http://10.0.0.5:8080/reader",
    )
    assert "base_url" in fetch_in_explicit.model_fields_set
    with pytest.raises(ValueError, match="non-public IP"):
        srv._web_fetch_provider_config_for_agent(fetch_in_explicit)
