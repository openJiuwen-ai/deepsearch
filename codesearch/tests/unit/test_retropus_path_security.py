"""Security tests for repository path boundary enforcement in Retropus retrieval tools."""

from __future__ import annotations

from types import SimpleNamespace

from openjiuwen_codesearch.algorithm.search_tools.retropus_registry import RetrievalTools
from openjiuwen_codesearch.framework.openjiuwen.agent import spans_to_hits


def _make_tools(repo_dir):
    tools = object.__new__(RetrievalTools)
    tools.repo_dir = repo_dir
    tools.config = SimpleNamespace(
        max_read_lines=200,
        feat_ban_tests=False,
        feat_delete_snippets=False,
        feat_second_file_probe=False,
    )
    attrs = {
        "_issue_about_tests": False,
        "_line_count_cache": {},
        "_seen_spans": set(),
        "_all_spans": [],
        "_new_since_drain": [],
        "_next_span_id": 1,
    }
    for key, val in attrs.items():
        setattr(tools, key, val)
    return tools


def test_read_file_and_add_context_reject_traversal_and_absolute_paths(tmp_path):
    """Verify read_file and add_context reject parent traversal and absolute paths."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    inside = repo_dir / "app.py"
    inside.write_text("line1\nline2\n", encoding="utf-8")

    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")

    tools = _make_tools(repo_dir)

    ok_read = tools.read_file("app.py", 1, 2)
    assert "line1" in ok_read
    ok_add = tools.add_context("app.py", 1, 2)
    assert ok_add.startswith("Recorded context app.py:1-2")

    bad_rel = "../secret.txt"
    res_read = tools.read_file(bad_rel, 1, 5)
    assert "TOP_SECRET_VALUE" not in res_read
    assert "outside repository" in res_read
    res_add = tools.add_context(bad_rel, 1, 5)
    assert "outside the repository root" in res_add

    abs_outside = str(outside.resolve())
    res_abs_read = tools.read_file(abs_outside, 1, 5)
    assert "TOP_SECRET_VALUE" not in res_abs_read
    res_abs_add = tools.add_context(abs_outside, 1, 5)
    assert "Recorded context" not in res_abs_add


def test_spans_to_hits_blocks_traversal_and_reads_valid_span(tmp_path):
    """Verify spans_to_hits returns empty text for paths outside repo_dir."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "mod.py").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")

    hits = spans_to_hits(
        [
            {"file": "mod.py", "start": 2, "end": 3},
            {"file": "../secret.txt", "start": 1, "end": 5},
            {"file": str(outside.resolve()), "start": 1, "end": 5},
        ],
        repo_dir,
        top_k=5,
    )
    by_path = {h.file_path: h.text for h in hits}
    assert by_path["mod.py"] == "beta\ngamma"
    assert by_path["../secret.txt"] == ""
    assert by_path[str(outside.resolve())] == ""


def test_graph_expand_tools_reject_traversal_existence_probe(tmp_path):
    """Verify expand_file_defs and expand_imports reject out-of-repo paths."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    outside = tmp_path / "secret.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")

    tools = _make_tools(repo_dir)
    res_defs = tools.expand_file_defs("../secret.py")
    assert "outside repository" in res_defs

    def _fail_neighbors(*_args, **_kwargs):
        raise AssertionError("neighbors must not be queried for out-of-repo paths")

    fake_index = SimpleNamespace(known_files=set(), neighbors=_fail_neighbors)
    setattr(tools, "_import_index", fake_index)
    res_imports = tools.expand_imports(path="../secret.py")
    assert "No in-repo import neighbors found" in res_imports
