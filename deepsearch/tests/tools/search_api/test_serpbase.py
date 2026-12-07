import logging
import os

os.environ["LLM_SSL_VERIFY"] = "false"
os.environ["TOOL_SSL_VERIFY"] = "false"

from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import requests
from pydantic import SecretStr, ValidationError

from openjiuwen_deepsearch.config.config import WebSearchEngineConfig
from openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.scholarly_search.common import (
    RETRYABLE_HTTP_STATUSES,
    http_status_code,
)
from openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper import (
    DEFAULT_SERPABASE_SEARCH_URL,
    SERPBASE_CLIENT_TIMEOUT_SECONDS,
    SerpbaseSearchAPIWrapper,
)
from openjiuwen_deepsearch.framework.openjiuwen.tools.web_search import run_web_search, search_engine_mapping
from openjiuwen_deepsearch.utils.constants_utils.search_engine_constants import SearchEngine
from openjiuwen_deepsearch.utils.rate_limiter_utils.qps_limiter import qps_rate_limiter

SERPBASE_LOGGER = "openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper"

# Documented business codes. Retryable ones are mapped onto the HTTP statuses
# run_web_search already treats as transient.
_BUSINESS_CASES = [
    (1000, 400, False),
    (1001, 400, False),
    (1003, 400, False),
    (1004, 400, False),
    (1020, 400, False),
    (1029, 429, True),
    (1500, 500, True),
    (1502, 502, True),
    (1503, 503, True),
    (1504, 504, True),
]


def _error_payload(status: int) -> dict:
    return {
        "status": status,
        "error": "unauthorized" if status == 1001 else "failed",
        "request_id": f"req-{status}",
    }


def _mock_response(payload: dict, status_code: int = 200) -> Mock:
    response = Mock()
    response.status_code = status_code
    response.raise_for_status.return_value = None
    response.json.return_value = payload
    return response


class TestSerpbaseSearchAPIWrapper:

    def setup_method(self):
        self.wrapper = SerpbaseSearchAPIWrapper(
            search_api_key=bytearray(b"test-api-key-123"),
            search_url=SecretStr("https://api.serpbase.dev"),
            max_web_search_results=5,
        )

    def test_init_and_registration(self):
        assert self.wrapper.gl == "us"
        assert self.wrapper.hl == "en"
        assert SearchEngine.SERPBASE.value == "serpbase"
        assert search_engine_mapping[SearchEngine.SERPBASE.value] is SerpbaseSearchAPIWrapper
        cfg = WebSearchEngineConfig(search_engine_name="serpbase")
        assert cfg.search_engine_name == "serpbase"
        with pytest.raises(ValidationError):
            WebSearchEngineConfig(search_engine_name="not-an-engine")

    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.requests.post")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    def test_results_success_passes_gl_hl_and_slices(self, mock_ssl_config, mock_post):
        mock_ssl_config.return_value = (True, "/path/to/cert")
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "status": 0,
            "organic": [
                {"title": "One", "link": "http://a.example", "snippet": "a", "position": 1, "rank": 1},
                {"title": "Two", "link": "http://b.example", "snippet": "b", "position": 2, "rank": 2},
                {"title": "Three", "link": "http://c.example", "snippet": "c", "position": 3, "rank": 3},
            ]
        }
        mock_post.return_value = mock_response

        wrapper = SerpbaseSearchAPIWrapper(
            search_api_key=bytearray(b"test-api-key-123"),
            search_url=SecretStr("https://api.serpbase.dev"),
            max_web_search_results=2,
            extension={"gl": "cn", "hl": "zh-cn"},
        )
        result = wrapper.results("coffee shops")

        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        assert args[0] == "https://api.serpbase.dev/google/search"
        assert kwargs["headers"]["X-API-Key"] == "test-api-key-123"
        assert kwargs["headers"]["Content-Type"] == "application/json"
        assert kwargs["json"] == {"q": "coffee shops", "gl": "cn", "hl": "zh-cn"}
        assert "num" not in kwargs["json"]
        assert kwargs["verify"] == "/path/to/cert"
        assert kwargs["timeout"] == 60
        assert SERPBASE_CLIENT_TIMEOUT_SECONDS == 60
        assert [item["title"] for item in result] == ["One", "Two"]

    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.requests.post")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    def test_uses_default_url_when_empty(self, mock_ssl_config, mock_post):
        mock_ssl_config.return_value = (False, None)
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"organic": []}
        mock_post.return_value = mock_response

        wrapper = SerpbaseSearchAPIWrapper(
            search_api_key=bytearray(b"test-api-key-123"),
            search_url="",
            max_web_search_results=3,
        )
        wrapper.results("test query")
        args, kwargs = mock_post.call_args
        assert args[0] == DEFAULT_SERPABASE_SEARCH_URL + "/google/search"
        assert kwargs["timeout"] == 60

    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.requests.post")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    def test_accepts_full_endpoint_and_organic_results_alias(self, mock_ssl_config, mock_post, caplog):
        mock_ssl_config.return_value = (False, None)
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "status": 0,
            "organic_results": [{"title": "Alt", "link": "http://alt.example", "snippet": "x", "position": 1}]
        }
        mock_post.return_value = mock_response
        caplog.set_level(logging.WARNING, logger=SERPBASE_LOGGER)

        wrapper = SerpbaseSearchAPIWrapper(
            search_api_key=bytearray(b"key"),
            search_url=SecretStr("https://api.serpbase.dev/google/search"),
            max_web_search_results=5,
        )
        result = wrapper.results("q")
        args, _ = mock_post.call_args
        assert args[0] == "https://api.serpbase.dev/google/search"
        assert result[0]["title"] == "Alt"
        assert not [
            record for record in caplog.records
            if record.name == SERPBASE_LOGGER and record.levelno >= logging.WARNING
        ]

    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.requests.post")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    def test_http_error_is_raised(self, mock_ssl_config, mock_post):
        mock_ssl_config.return_value = (False, None)
        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.raise_for_status.side_effect = requests.HTTPError("403")
        mock_post.return_value = mock_response

        with pytest.raises(requests.HTTPError):
            self.wrapper.results("test query")

    @pytest.mark.asyncio
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.httpx.AsyncClient")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    async def test_aresults_success(self, mock_ssl_config, mock_client_cls):
        mock_ssl_config.return_value = (False, None)
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "organic": [{"title": "Async", "link": "http://async.example", "snippet": "s", "rank": 1}]
        }
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client_cls.return_value = mock_client

        result = await self.wrapper.aresults("async query")
        mock_client.post.assert_called_once()
        _, kwargs = mock_client.post.call_args
        assert kwargs["json"]["q"] == "async query"
        assert result[0]["title"] == "Async"
        _, client_kwargs = mock_client_cls.call_args
        assert client_kwargs["timeout"] == 60

    @pytest.mark.parametrize(("status", "http_status", "retryable"), _BUSINESS_CASES)
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.requests.post")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    def test_http_200_business_status_is_raised(self, mock_ssl_config, mock_post, status, http_status, retryable):
        mock_ssl_config.return_value = (False, None)
        mock_post.return_value = _mock_response(_error_payload(status))

        with pytest.raises(requests.HTTPError) as exc_info:
            self.wrapper.results("coffee shops")

        assert http_status_code(exc_info.value) == http_status
        assert (http_status_code(exc_info.value) in RETRYABLE_HTTP_STATUSES) is retryable
        message = str(exc_info.value)
        assert f"status={status}" in message
        assert f"request_id=req-{status}" in message
        assert "test-api-key-123" not in message
        assert "coffee shops" not in message

    @pytest.mark.parametrize(("status", "http_status", "retryable"), _BUSINESS_CASES)
    @pytest.mark.asyncio
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.httpx.AsyncClient")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    async def test_async_http_200_business_status_is_raised(
        self, mock_ssl_config, mock_client_cls, status, http_status, retryable,
    ):
        mock_ssl_config.return_value = (False, None)
        mock_response = _mock_response(_error_payload(status))
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client_cls.return_value = mock_client

        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await self.wrapper.aresults("coffee shops")

        assert http_status_code(exc_info.value) == http_status
        assert (http_status_code(exc_info.value) in RETRYABLE_HTTP_STATUSES) is retryable
        _, client_kwargs = mock_client_cls.call_args
        assert client_kwargs["timeout"] == 60

    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.requests.post")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    def test_business_error_log_omits_key_and_query(self, mock_ssl_config, mock_post, caplog):
        mock_ssl_config.return_value = (False, None)
        mock_post.return_value = _mock_response({
            "status": 1001,
            "error": "unauthorized",
            "request_id": "req-auth",
        })
        caplog.set_level(logging.ERROR, logger=SERPBASE_LOGGER)

        with pytest.raises(requests.HTTPError):
            self.wrapper.results("plaintext-query-should-not-leak")

        messages = [record.getMessage() for record in caplog.records if record.name == SERPBASE_LOGGER]
        assert messages
        text = "\n".join(messages)
        assert "status=1001" in text
        assert "error=unauthorized" in text
        assert "request_id=req-auth" in text
        assert "test-api-key-123" not in text
        assert "plaintext-query-should-not-leak" not in text

    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.requests.post")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    def test_missing_organic_warns_once(self, mock_ssl_config, mock_post, caplog):
        mock_ssl_config.return_value = (False, None)
        mock_post.return_value = _mock_response({
            "status": 0,
            "request_id": "req-shape",
            "credits_charged": 1,
        })
        caplog.set_level(logging.WARNING, logger=SERPBASE_LOGGER)

        result = self.wrapper.results("coffee shops")

        assert result == []
        warnings = [
            record for record in caplog.records
            if record.name == SERPBASE_LOGGER and record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert "organic" in warnings[0].getMessage()
        assert "req-shape" in warnings[0].getMessage()

    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.requests.post")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    def test_empty_organic_list_is_not_a_structure_warning(self, mock_ssl_config, mock_post, caplog):
        mock_ssl_config.return_value = (False, None)
        mock_post.return_value = _mock_response({
            "status": 0,
            "request_id": "req-empty",
            "organic": [],
        })
        caplog.set_level(logging.WARNING, logger=SERPBASE_LOGGER)

        result = self.wrapper.results("coffee shops")

        assert result == []
        assert not [
            record for record in caplog.records
            if record.name == SERPBASE_LOGGER and record.levelno >= logging.WARNING
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "retryable"), [(1029, True), (1001, False), (1504, True), (1020, False)])
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.httpx.AsyncClient")
    @patch("openjiuwen_deepsearch.framework.openjiuwen.tools.search_api.serpbase.api_wrapper.SslUtils.get_ssl_config")
    async def test_run_web_search_classifies_business_status(
        self, mock_ssl_config, mock_client_cls, status, retryable,
    ):
        mock_ssl_config.return_value = (False, None)
        mock_client = AsyncMock()
        mock_client.post.return_value = _mock_response(_error_payload(status))
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client_cls.return_value = mock_client

        with patch(
            "openjiuwen_deepsearch.framework.openjiuwen.tools.web_search.web_search_context"
        ) as mock_ctx, patch.object(qps_rate_limiter, "acquire", new=AsyncMock()):
            mock_ctx.get.return_value = {"serpbase": self.wrapper}
            result = await run_web_search("plaintext-query-should-not-leak", "serpbase")

        assert result["search_results"] == []
        assert result["retryable"] is retryable
        assert result["error"]
        assert "plaintext-query-should-not-leak" not in result["error"]
        assert "test-api-key-123" not in result["error"]
