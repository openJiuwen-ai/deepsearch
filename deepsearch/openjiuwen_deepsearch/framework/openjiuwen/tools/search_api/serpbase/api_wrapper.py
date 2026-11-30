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
        if not isinstance(raw, dict):
            return []
        items = raw.get("organic")
        if not isinstance(items, list):
            items = raw.get("organic_results")
        if not isinstance(items, list):
            return []
        limit = self.max_web_search_results
        if limit and limit > 0:
            return items[:limit]
        return items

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
        response = requests.post(url, headers=headers, json=params, verify=verify, timeout=30)
        if response.status_code != 200:
            logger.error("Request search failed! Status code: %s", response.status_code)
            response.raise_for_status()
        return self._parsed_results(response.json())

    async def _async_search(
        self,
        headers: dict,
        params: dict,
        url: str,
        verify: Union[str, bool],
    ) -> List[Dict]:
        async with httpx.AsyncClient(verify=verify, timeout=30) as client:
            response = await client.post(url, json=params, headers=headers)
            response.raise_for_status()
            return self._parsed_results(response.json())
