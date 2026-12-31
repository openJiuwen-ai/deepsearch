# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""验证搜索 CLI 在初始化检索器前校验结果条数。"""

import sys
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen_codesearch.cli import main


@pytest.mark.parametrize("top_k", ["-1", "0"])
def test_search_rejects_nonpositive_top_k(monkeypatch, capsys, top_k):
    """无效的结果上限不进入搜索用例。"""
    monkeypatch.setattr(sys, "argv", ["codesearch", "search", "--query", "demo", "--top-k", top_k])
    run_command = AsyncMock(return_value=0)
    with (
        patch("openjiuwen_codesearch.cli._run", run_command),
        patch("openjiuwen_codesearch.cli.sys.exit", side_effect=RuntimeError("CLI exited")) as exit_cli,
        pytest.raises(RuntimeError, match="CLI exited"),
    ):
        main()

    exit_cli.assert_called_once_with(2)
    assert "argument --top-k: must be a positive integer" in capsys.readouterr().err
    run_command.assert_not_called()


@pytest.mark.parametrize(("top_k_args", "expected"), [((), 20), (("--top-k", "1"), 1)])
def test_search_passes_valid_top_k(monkeypatch, top_k_args, expected):
    """默认值和最小有效值都会传入搜索用例。"""
    monkeypatch.setattr(sys, "argv", ["codesearch", "search", "--query", "demo", *top_k_args])
    with (
        patch("openjiuwen_codesearch.cli._run", new_callable=AsyncMock, return_value=0) as run_command,
        patch("openjiuwen_codesearch.cli.sys.exit") as exit_cli,
    ):
        main()

    run_command.assert_awaited_once()
    assert run_command.await_args.args[0].top_k == expected
    exit_cli.assert_called_once_with(0)
