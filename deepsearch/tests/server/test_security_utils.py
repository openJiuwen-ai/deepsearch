# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
"""SecurityUtils API key encrypt/decrypt round-trip tests."""
import base64

import pytest

from server.core.manager.model_manager.utils.security_utils import SecurityUtils


@pytest.mark.parametrize(
    "api_key",
    [
        "sk-abc123",
        "0123456789abcdef" * 4,
        base64.b64encode(b"plain-key-" * 6).decode("ascii"),
    ],
)
def test_roundtrip_without_master_key(monkeypatch, api_key):
    """No master key: encrypt stores plaintext, decrypt must return it unchanged."""
    monkeypatch.delenv("SERVER_AES_MASTER_KEY_ENV", raising=False)
    monkeypatch.delenv("SERVER_AES_MASTER_KEY", raising=False)
    monkeypatch.setenv("SERVICE_MODE", "product")

    security_utils = SecurityUtils(master_key=None)
    assert security_utils.master_key is None

    stored = security_utils.encrypt_api_key(api_key)
    assert stored == api_key
    assert security_utils.decrypt_api_key(stored) == api_key


def test_roundtrip_with_master_key_and_wrong_key_rejected():
    security_utils = SecurityUtils(master_key=b"k" * 32)
    api_key = "sk-live-0123456789abcdef"

    stored = security_utils.encrypt_api_key(api_key)
    assert stored != api_key
    assert security_utils.decrypt_api_key(stored) == api_key

    other = SecurityUtils(master_key=b"z" * 32)
    with pytest.raises(ValueError, match="Failed to retrieve API key"):
        other.decrypt_api_key(stored)
