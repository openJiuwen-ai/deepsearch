"""Security regression tests for VLMChartGenerator sandbox RCE & file-escape hardening."""

from __future__ import annotations

import json
import subprocess
import sys

from openjiuwen_deepsearch.algorithm.chart_generation.sandbox.sandbox_executor import (
    RESTRICTED_MODULES,
    _WORKER_SCRIPT,
)


def test_worker_script_blocks_posix_spawn_low_level_modules_and_os_open():
    """Verify sandbox blocks posix/nt modules, os.posix_spawn, os.fork, os.open, and io.open."""
    assert "posix" in RESTRICTED_MODULES
    assert "nt" in RESTRICTED_MODULES
    for guard_token in (
        '"posix_spawn"',
        '"posix_spawnp"',
        '"fork"',
        '"open"',
        '"open_code"',
        '"unlink"',
        '"remove"',
        '"symlink"',
        "_io.open = _safe_open",
        "_io.FileIO = _blocked_fileio",
        "os.path.realpath",
        "_low_level_os_mods",
    ):
        assert guard_token in _WORKER_SCRIPT, f"Missing sandbox guard for {guard_token}"


def test_sandbox_runtime_blocks_os_open_io_open_write_and_posix_spawn(tmp_path):
    """Execute the sandbox guard preamble in an isolated subprocess to verify PermissionError."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    outside_read = tmp_path / "secret.txt"
    outside_read.write_text("SECRET_TOKEN_VALUE\n", encoding="utf-8")
    outside_write = tmp_path / "pwned.txt"

    guard_start = _WORKER_SCRIPT.index("_real_write_dirs =")
    guard_end = _WORKER_SCRIPT.index("# Phase 3:")
    guard_code = _WORKER_SCRIPT[guard_start:guard_end]
    symlink_path = work_dir / "escape_link.txt"
    has_symlink = False
    try:
        symlink_path.symlink_to(outside_read)
        has_symlink = True
    except OSError:
        has_symlink = False
    prelude = (
        "import os, io, sys, json, builtins\n"
        f"_work_dir = os.path.abspath({str(work_dir)!r})\n"
        "_write_dirs = [_work_dir]\n"
        "_read_dirs = [_work_dir]\n"
        "_os = os\n"
        "_orig_open = builtins.open\n"
        "_low_level_os_mods = [sys.modules[m] for m in ('posix', 'nt') if m in sys.modules]\n"
    )
    epilogue = (
        "\nresults = {}\n"
        f"try:\n    os.open({str(outside_read)!r}, os.O_RDONLY)\n"
        "    results['os_open'] = 'ALLOWED'\n"
        "except PermissionError:\n    results['os_open'] = 'BLOCKED'\n"
        f"try:\n    io.open({str(outside_read)!r}, 'r')\n"
        "    results['io_open'] = 'ALLOWED'\n"
        "except PermissionError:\n    results['io_open'] = 'BLOCKED'\n"
        f"try:\n    io.FileIO({str(outside_read)!r}, 'r')\n"
        "    results['io_fileio'] = 'ALLOWED'\n"
        "except PermissionError:\n    results['io_fileio'] = 'BLOCKED'\n"
        f"try:\n    io.open_code({str(outside_read)!r})\n"
        "    results['io_open_code'] = 'ALLOWED'\n"
        "except PermissionError:\n    results['io_open_code'] = 'BLOCKED'\n"
        f"try:\n    open({str(outside_write)!r}, 'w')\n"
        "    results['outside_write'] = 'ALLOWED'\n"
        "except PermissionError:\n    results['outside_write'] = 'BLOCKED'\n"
        f"if {has_symlink!r}:\n"
        f"    try:\n        open({str(symlink_path)!r}, 'r')\n"
        "        results['symlink_read'] = 'ALLOWED'\n"
        "    except PermissionError:\n        results['symlink_read'] = 'BLOCKED'\n"
        "if hasattr(os, 'posix_spawn'):\n"
        "    try:\n        os.posix_spawn('/bin/sh', ['sh', '-c', 'id'], {})\n"
        "        results['posix_spawn'] = 'ALLOWED'\n"
        "    except PermissionError:\n        results['posix_spawn'] = 'BLOCKED'\n"
        "print(json.dumps(results))\n"
    )
    script_path = tmp_path / "probe_guard.py"
    script_path.write_text(prelude + guard_code + epilogue, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    res = json.loads(proc.stdout.strip().splitlines()[-1])
    assert res["os_open"] == "BLOCKED"
    assert res["io_open"] == "BLOCKED"
    assert res["io_fileio"] == "BLOCKED"
    assert res["io_open_code"] == "BLOCKED"
    assert res["outside_write"] == "BLOCKED"
    assert not outside_write.exists()
    if has_symlink:
        assert res["symlink_read"] == "BLOCKED"
    if "posix_spawn" in res:
        assert res["posix_spawn"] == "BLOCKED"
