# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CLI --engine / --index-dir wiring (no network / Milvus)."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen_codesearch.cli import main


@pytest.mark.parametrize("index_dir", [None, "", "custom-index"])
def test_cli_sets_retropus_engine_and_index_dir(monkeypatch, tmp_path: Path, index_dir: str | None):
    argv = ["codesearch", "--engine", "retropus"]
    if index_dir is not None:
        argv.extend(["--index-dir", index_dir])
    argv.extend(["index", "--repo", str(tmp_path)])
    monkeypatch.setattr(sys, "argv", argv)

    report = MagicMock(files_total=1, files_new=1, files_reused=0, chunks_inserted=1)
    fake = MagicMock()
    fake.index_repository = AsyncMock(return_value=report)

    with (
        patch("openjiuwen_codesearch.cli.CodeSearchRetriever", return_value=fake) as ctor,
        patch("openjiuwen_codesearch.cli.CodeSearchConfig.from_env") as from_env,
        patch("openjiuwen_codesearch.cli.sys.exit") as exit_cli,
    ):
        cfg = from_env.return_value
        cfg.agent.engine = "graph"
        cfg.retropus.index_dir = "./output/retropus"
        main()

    exit_cli.assert_called_once_with(0)
    assert cfg.agent.engine == "retropus"
    assert cfg.retropus.index_dir == ("./output/retropus" if index_dir is None else index_dir)
    ctor.assert_called_once()
    fake.index_repository.assert_awaited_once()
