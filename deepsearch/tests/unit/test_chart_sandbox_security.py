"""Security regression tests for VLMChartGenerator sandbox RCE & file-escape hardening."""

from __future__ import annotations

import os
import sys

from openjiuwen_deepsearch.algorithm.chart_generation.sandbox.sandbox_executor import (
    _WORKER_SCRIPT,
)


def test_worker_script_blocks_posix_spawn_and_os_open():
    """Verify the sandbox worker script blocks os.posix_spawn, os.fork, os.open, and io.open."""
    for dangerous in (
        '"posix_spawn"',
        '"posix_spawnp"',
        '"fork"',
        '"open"',
        '"unlink"',
        '"remove"',
        '"symlink"',
        "_io.open = _safe_open",
        "os.path.realpath",
    ):
        assert dangerous in _WORKER_SCRIPT, f"Missing sandbox guard for {dangerous}"


def test_sandbox_runtime_blocks_os_open_and_posix_spawn(tmp_path):
    """Execute the sandbox guard preamble in an isolated subprocess to verify PermissionError."""
    import subprocess

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET_TOKEN_VALUE\n", encoding="utf-8")

    guard_start = _WORKER_SCRIPT.index("def _safe_open(")
    guard_end = _WORKER_SCRIPT.index("# Phase 3:")
    guard_code = _WORKER_SCRIPT[guard_start:guard_end]
    prelude = (
        "import os, sys, json, builtins, tempfile\n"
        f"_work_dir = os.path.abspath({str(work_dir)!r})\n"
        "_write_dirs = [_work_dir, os.path.abspath(tempfile.gettempdir())]\n"
        "_read_dirs = list(_write_dirs)\n"
        "_os = os\n"
        "_orig_open = builtins.open\n"
    )
    epilogue = (
        "\nresults = {}\n"
        f"try:\n    os.open({str(outside)!r}, os.O_RDONLY)\n    results['os_open'] = 'ALLOWED'\n"
        "except PermissionError:\n    results['os_open'] = 'BLOCKED'\n"
        "if hasattr(os, 'posix_spawn'):\n"
        "    try:\n        os.posix_spawn('/bin/sh', ['sh', '-c', 'id'], {})\n"
        "        results['posix_spawn'] = 'ALLOWED'\n"
        "    except PermissionError:\n        results['posix_spawn'] = 'BLOCKED'\n"
        "print(json.dumps(results))\n"
    )
    full_script = prelude + guard_code + epilogue
    script_path = tmp_path / "probe_guard.py"
    script_path.write_text(full_script, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    import json

    res = json.loads(proc.stdout.strip().splitlines()[-1])
    assert res["os_open"] == "BLOCKED"
    if "posix_spawn" in res:
        assert res["posix_spawn"] == "BLOCKED"
