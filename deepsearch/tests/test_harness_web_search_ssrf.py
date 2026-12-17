"""Regression tests for SSRF protection on prefetched search-result URLs in HarnessWebSearchAPIWrapper."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

_DEEPSEARCH_ROOT = Path(__file__).resolve().parents[1]
_WRAPPER_PATH = (
    _DEEPSEARCH_ROOT
    / "openjiuwen_deepsearch"
    / "framework"
    / "openjiuwen"
    / "tools"
    / "search_api"
    / "harness_web_search"
    / "api_wrapper.py"
)


def _load_api_wrapper():
    try:
        from openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.harness_web_search import (
            api_wrapper as mod,
        )
        return mod
    except ModuleNotFoundError:
        # Lightweight fallback when optional runtime deps (e.g. aiolimiter) are absent locally
        if str(_DEEPSEARCH_ROOT) not in sys.path:
            sys.path.insert(0, str(_DEEPSEARCH_ROOT))
        stub_web = types.ModuleType("openjiuwen.harness.tools.web")
        stub_web.WebFetchWebpageTool = type("WebFetchWebpageTool", (), {})
        stub_web.WebPaidSearchTool = type("WebPaidSearchTool", (), {})
        stub_web._http = types.SimpleNamespace()
        sys.modules.setdefault("openjiuwen.harness", types.ModuleType("openjiuwen.harness"))
        sys.modules.setdefault("openjiuwen.harness.tools", types.ModuleType("openjiuwen.harness.tools"))
        sys.modules.setdefault("openjiuwen.harness.tools.web", stub_web)
        spec = importlib.util.spec_from_file_location("_test_harness_api_wrapper", _WRAPPER_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


_API_WRAPPER = _load_api_wrapper()
HarnessWebSearchAPIWrapper = _API_WRAPPER.HarnessWebSearchAPIWrapper
WebFetchWebpageAdapter = _API_WRAPPER.WebFetchWebpageAdapter


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:8080/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "file:///etc/passwd",
    ],
)
def test_fetch_url_blocks_ssrf_targets_before_network_call(blocked_url: str):
    wrapper = HarnessWebSearchAPIWrapper(provider="bocha", fetch_webpage=True)
    with patch.object(WebFetchWebpageAdapter, "fetch_webpage_sync") as mock_fetch:
        result = wrapper._fetch_url(blocked_url)
    assert result == {}
    mock_fetch.assert_not_called()


def test_fetch_url_allows_validated_public_url():
    wrapper = HarnessWebSearchAPIWrapper(provider="bocha", fetch_webpage=True)
    with (
        patch.object(_API_WRAPPER, "validate_search_result_url") as mock_validate,
        patch.object(
            WebFetchWebpageAdapter,
            "fetch_webpage_sync",
            return_value={"title": "Public", "content": "Hello"},
        ) as mock_fetch,
    ):
        result = wrapper._fetch_url("https://example.com/article")
    mock_validate.assert_called_once_with("https://example.com/article")
    mock_fetch.assert_called_once()
    assert result == {"title": "Public", "content": "Hello"}


def test_local_search_service_opt_in_does_not_apply_to_provider_results(monkeypatch):
    monkeypatch.setenv("SEARCH_SERVICE_ALLOW_UNSAFE_URL", "1")
    local_service_url = "http://127.0.0.1:8080"
    wrapper = HarnessWebSearchAPIWrapper(provider="bocha", search_url=local_service_url)
    assert wrapper._configured_search_url == local_service_url

    with patch.object(WebFetchWebpageAdapter, "fetch_webpage_sync") as mock_fetch:
        assert wrapper._fetch_url(local_service_url) == {}
    mock_fetch.assert_not_called()
