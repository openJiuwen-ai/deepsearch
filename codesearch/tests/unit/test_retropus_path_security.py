"""Security tests for repository path boundary enforcement in Retropus retrieval tools."""

from __future__ import annotations

from types import SimpleNamespace

from openjiuwen_codesearch.algorithm.search_tools.retropus_registry import RetrievalTools
from openjiuwen_codesearch.framework.openjiuwen.agent import _read_span_text, spans_to_hits


def _make_tools(repo_dir):
    tools = object.__new__(RetrievalTools)
    tools.repo_dir = repo_dir
    tools.config = SimpleNamespace(
        max_read_lines=200,
        feat_ban_tests=False,
        feat_delete_snippets=False,
    )
    tools._issue_about_tests = False
    tools._line_count_cache = {}
    tools._seen_spans = set()
    tools._all_spans = []
    tools._new_since_drain = []
    tools._next_span_id = 1
    return tools


def test_read_file_and_add_context_reject_traversal_and_absolute_paths(tmp_path):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    inside = repo_dir / "app.py"
    inside.write_text("line1\nline2\n", encoding="utf-8")

    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")

    tools = _make_tools(repo_dir)

    # Normal in-repo file succeeds
    ok_read = tools.read_file("app.py", 1, 2)
    assert "line1" in ok_read
    ok_add = tools.add_context("app.py", 1, 2)
    assert ok_add.startswith("Recorded context app.py:1-2")

    # Parent traversal is rejected
    bad_rel = "../secret.txt"
    res_read = tools.read_file(bad_rel, 1, 5)
    assert "TOP_SECRET_VALUE" not in res_read
    assert "outside repository" in res_read
    res_add = tools.add_context(bad_rel, 1, 5)
    assert "outside the repository root" in res_add
    assert tools._file_line_count(bad_rel) is None

    # Absolute path outside repo is rejected
    abs_outside = str(outside.resolve())
    res_abs_read = tools.read_file(abs_outside, 1, 5)
    assert "TOP_SECRET_VALUE" not in res_abs_read
    res_abs_add = tools.add_context(abs_outside, 1, 5)
    assert "Recorded context" not in res_abs_add


def test_read_span_text_blocks_traversal_and_reads_valid_span(tmp_path):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "mod.py").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")

    assert _read_span_text(repo_dir, "mod.py", 2, 3) == "beta\ngamma"
    assert _read_span_text(repo_dir, "../secret.txt", 1, 5) == ""
    assert _read_span_text(repo_dir, str(outside.resolve()), 1, 5) == ""

    hits = spans_to_hits(
        [
            {"file": "mod.py", "start": 1, "end": 1},
            {"file": "../secret.txt", "start": 1, "end": 5},
        ],
        repo_dir,
        top_k=5,
    )
    by_path = {h.file_path: h.text for h in hits}
    assert by_path["mod.py"] == "alpha"
    assert by_path["../secret.txt"] == ""
