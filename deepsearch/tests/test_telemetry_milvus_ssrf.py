# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests verifying telemetry_event_server rejects SSRF targets in Milvus retrieve config."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

_DEEPSEARCH_ROOT = Path(__file__).resolve().parents[1]
if str(_DEEPSEARCH_ROOT) not in sys.path:
    sys.path.insert(0, str(_DEEPSEARCH_ROOT))


def _load_server_module():
    stub_main = SimpleNamespace(run_jiuwen_workflow=lambda *a, **kw: None)
    extra_mods = {"main": stub_main}
    try:
        import aiolimiter  # noqa: F401
    except ModuleNotFoundError:
        extra_mods["aiolimiter"] = SimpleNamespace(AsyncLimiter=object)
    with patch.dict(sys.modules, extra_mods):
        spec = importlib.util.spec_from_file_location(
            "telemetry_event_server_testmod",
            _DEEPSEARCH_ROOT / "server" / "telemetry_event_server.py",
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod


server_mod = _load_server_module()


def _base_retrieve_payload(**milvus_overrides):
    milvus = {
        "milvus_host": "localhost",
        "milvus_port": 19530,
        "embedder_api_key": "sk-test",
        "embedder_base_url": "https://api.example.com/v1/embeddings",
    }
    milvus.update(milvus_overrides)
    return {
        "query": "test query",
        "tool_map": "retrieve",
        "llm": {
            "model_name": "gpt-4o-mini",
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-llm-test",
        },
        "milvus": milvus,
    }


@pytest.mark.parametrize(
    "bad_host",
    [
        "127.0.0.1",
        "169.254.169.254",
        "10.0.0.5",
        "192.168.1.10",
        "::1",
        "http://127.0.0.1:8080/evil",
    ],
)
def test_retrieve_rejects_private_or_malformed_milvus_host(bad_host: str) -> None:
    payload = _base_retrieve_payload(milvus_host=bad_host)
    with pytest.raises((ValidationError, ValueError)):
        server_mod.CreateSearchRunRequest.model_validate(payload)


def test_retrieve_rejects_localhost_port_probing() -> None:
    payload = _base_retrieve_payload(milvus_host="localhost", milvus_port=6379)
    with pytest.raises((ValidationError, ValueError)):
        server_mod.CreateSearchRunRequest.model_validate(payload)


@pytest.mark.parametrize(
    "bad_embedder_url",
    [
        "http://127.0.0.1:8080/internal",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ],
)
def test_retrieve_rejects_private_embedder_base_url(bad_embedder_url: str) -> None:
    payload = _base_retrieve_payload(embedder_base_url=bad_embedder_url)
    with pytest.raises((ValidationError, ValueError)):
        server_mod.CreateSearchRunRequest.model_validate(payload)


def test_retrieve_allows_server_default_milvus_and_public_embedder() -> None:
    fake_addr = [(2, 1, 6, "", ("93.184.216.34", 443))]
    with patch("socket.getaddrinfo", return_value=fake_addr):
        req = server_mod.CreateSearchRunRequest.model_validate(_base_retrieve_payload())
    assert req.milvus.milvus_host == "localhost"
    assert req.milvus.milvus_port == 19530
