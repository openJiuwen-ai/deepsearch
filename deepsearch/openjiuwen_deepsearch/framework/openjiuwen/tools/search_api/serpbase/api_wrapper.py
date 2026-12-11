# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import logging
from functools import cached_property
from typing import Any, Dict, List, Optional, Union

import httpx
import requests
from pydantic import BaseModel, ConfigDict, SecretStr

from openjiuwen.core.common.security.ssl_utils import SslUtils
from openjiuwen_deepsearch.utils.common_utils.url_utils import validate_search_service_url

logger = logging.getLogger(__name__)

DEFAULT_SERPABASE_SEARCH_URL = "https://api.serpbase.dev"
DEFAULT_SERPABASE_SEARCH_PATH = "/google/search"
# SerpBase returns within 30s and asks clients to wait 60s, so a slow query
# is not cut off and then retried as a transport timeout.
SERPBASE_CLIENT_TIMEOUT_SECONDS = 60
# These business codes are documented as safe to retry, but the HTTP status
# stays 200. run_web_search only retries 429/500/502/503/504, so map onto that set.
_RETRYABLE_BUSINESS_STATUS_TO_HTTP = {
    1029: 429,
    1500: 500,
    1502: 502,
    1503: 503,
    1504: 504,
}
_NON_RETRYABLE_HTTP_STATUS = 400


class SerpbaseSearchAPIWrapper(BaseModel):
    """Wrapper for the SerpBase Google Search API."""

    search_api_key: bytearray = None
    search_url: SecretStr = None
    max_web_search_results: int = 5
    extension: Optional[dict] = None

    gl: str = "us"
    hl: str = "en"

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="allow")

    def model_post_init(self, __context: Any) -> None:
        ext = self.extension
        if ext:
            if "gl" in ext:
                self.gl = ext["gl"]
            if "hl" in ext:
                self.hl = ext["hl"]
        # Resolve the endpoint early so the async path does not do it on first use.
        _ = self._resolved_search_url

    def results(self, query: str) -> List[Dict]:
        return self._execute_search_request(query, is_async=False)

    async def aresults(self, query: str) -> List[Dict]:
        return await self._execute_search_request(query, is_async=True)

    def _api_key(self) -> str:
        if not self.search_api_key:
            return ""
        if isinstance(self.search_api_key, (bytes, bytearray)):
            return self.search_api_key.decode("utf-8")
        return str(self.search_api_key)

    def _prepare_search_request_data(self, search_term: str) -> tuple[dict, dict, str, Union[str, bool]]:
        headers = {
            "X-API-Key": self._api_key(),
            "Content-Type": "application/json",
        }
        params: Dict[str, Any] = {
            "q": search_term,
            "gl": self.gl,
            "hl": self.hl,
        }
        ssl_verify, ssl_cert = SslUtils.get_ssl_config(
            "TOOL_SSL_VERIFY", "TOOL_SSL_CERT", ["false"]
        )
        verify = ssl_cert if ssl_verify else False
        return headers, params, self._resolved_search_url, verify

    def _parsed_results(self, raw: Any) -> List[Dict]:
        items = None
        if isinstance(raw, dict):
            organic = raw.get("organic")
            if isinstance(organic, list):
                items = organic
            else:
                alias = raw.get("organic_results")
                if isinstance(alias, list):
                    items = alias
        if items is None:
            request_id = ""
            if isinstance(raw, dict):
                request_id = _text_field(raw, "request_id")
            logger.warning(
                "SerpBase response has no organic list: request_id=%s",
                request_id,
            )
            return []
        limit = self.max_web_search_results
        if limit and limit > 0:
            return items[:limit]
        return items

    def _reject_business_failure(self, payload: Any, url: str, is_async: bool) -> None:
        """Raise when the body status is present and not 0.

        SerpBase reports auth, quota, rate-limit, and upstream failures with
        HTTP 200. The status field is what distinguishes them.
        """
        failure = _business_failure(payload)
        if failure is None:
            return
        status, error, request_id = failure
        logger.error(
            "SerpBase search failed: status=%s error=%s request_id=%s",
            status,
            error,
            request_id,
        )
        message = (
            f"SerpBase search failed: status={status} error={error} request_id={request_id}"
        )
        http_status = _http_status_for_business_code(payload.get("status"))
        if is_async:
            request = httpx.Request("POST", url)
            response = httpx.Response(http_status, request=request)
            raise httpx.HTTPStatusError(message, request=request, response=response)
        response = requests.Response()
        response.status_code = http_status
        response.url = url
        response.reason = "SerpBase error"
        raise requests.HTTPError(message, response=response)

    @cached_property
    def _resolved_search_url(self) -> str:
        if self.search_url is None:
            configured = ""
        elif hasattr(self.search_url, "get_secret_value"):
            configured = self.search_url.get_secret_value()
        else:
            configured = str(self.search_url)
        configured = (configured or "").strip().rstrip("/")
        if not configured:
            return DEFAULT_SERPABASE_SEARCH_URL + DEFAULT_SERPABASE_SEARCH_PATH
        validate_search_service_url(configured)
        if configured.endswith(DEFAULT_SERPABASE_SEARCH_PATH):
            return configured
        return configured + DEFAULT_SERPABASE_SEARCH_PATH

    def _execute_search_request(self, search_term: str, is_async: bool = False) -> Any:
        headers, params, url, verify = self._prepare_search_request_data(search_term)
        if is_async:
            return self._async_search(headers, params, url, verify)
        return self._sync_search(headers, params, url, verify)

    def _sync_search(
        self,
        headers: dict,
        params: dict,
        url: str,
        verify: Union[str, bool],
    ) -> List[Dict]:
        response = requests.post(
            url, headers=headers, json=params, verify=verify, timeout=SERPBASE_CLIENT_TIMEOUT_SECONDS,
        )
        if response.status_code != 200:
            logger.error("Request search failed! Status code: %s", response.status_code)
            response.raise_for_status()
        payload = response.json()
        self._reject_business_failure(payload, url, is_async=False)
        return self._parsed_results(payload)

    async def _async_search(
        self,
        headers: dict,
        params: dict,
        url: str,
        verify: Union[str, bool],
    ) -> List[Dict]:
        async with httpx.AsyncClient(verify=verify, timeout=SERPBASE_CLIENT_TIMEOUT_SECONDS) as client:
            response = await client.post(url, json=params, headers=headers)
            response.raise_for_status()
            payload = response.json()
            self._reject_business_failure(payload, url, is_async=True)
            return self._parsed_results(payload)


def _text_field(payload: dict, key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _business_failure(payload: Any) -> Optional[tuple[str, str, str]]:
    """Return logged status/error/request_id when status is present and not 0."""
    if not isinstance(payload, dict) or "status" not in payload:
        return None
    status = payload.get("status")
    if status == 0:
        return None
    if isinstance(status, bool):
        logged_status = "invalid"
    elif isinstance(status, int):
        logged_status = str(status)
    elif isinstance(status, float) and status.is_integer():
        logged_status = str(int(status))
    else:
        logged_status = "invalid"
    return logged_status, _text_field(payload, "error"), _text_field(payload, "request_id")


def _http_status_for_business_code(status: Any) -> int:
    code = None
    if isinstance(status, bool):
        code = None
    elif isinstance(status, int):
        code = status
    elif isinstance(status, float) and status.is_integer():
        code = int(status)
    return _RETRYABLE_BUSINESS_STATUS_TO_HTTP.get(code, _NON_RETRYABLE_HTTP_STATUS)
