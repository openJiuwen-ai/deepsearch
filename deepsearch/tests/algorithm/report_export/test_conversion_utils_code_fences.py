# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
"""代码围栏内的列表/表格边界规范化回归测试。"""

from __future__ import annotations

from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
    normalize_list_boundaries,
    normalize_orphan_indented_list_items,
    normalize_table_boundaries,
    preprocess_markdown_text,
)


def test_list_boundary_does_not_touch_fenced_code() -> None:
    source = (
        "Example config:\n"
        "```yaml\n"
        "steps:\n"
        "  - run: echo hi\n"
        "  - run: echo bye\n"
        "```\n"
    )
    assert normalize_list_boundaries(source) == source


def test_list_boundary_does_not_touch_tilde_fence() -> None:
    source = "Example:\n~~~python\nx = 1\n- not a list\n~~~\n"
    assert normalize_list_boundaries(source) == source


def test_list_boundary_still_inserts_outside_fence() -> None:
    source = "Intro:\n- item\n"
    assert normalize_list_boundaries(source) == "Intro:\n\n- item\n"


def test_list_boundary_respects_fence_length() -> None:
    source = "Intro:\n````\n```\n- still code\n````\n"
    assert normalize_list_boundaries(source) == source


def test_table_boundary_does_not_touch_tilde_fence() -> None:
    source = "Example:\n~~~\n| a | b |\n|---|---|\n~~~\n"
    assert normalize_table_boundaries(source) == source


def test_table_boundary_does_not_touch_backtick_fence() -> None:
    source = "Example:\n```\nx\n| a | b |\n|---|---|\n```\n"
    assert normalize_table_boundaries(source) == source


def test_table_boundary_still_inserts_outside_fence() -> None:
    source = "Example:\n| a | b |\n|---|---|\n"
    assert normalize_table_boundaries(source) == "Example:\n\n| a | b |\n|---|---|\n"


def test_orphan_indented_list_does_not_dedent_tilde_fence() -> None:
    source = "Example:\n~~~python\nx = 1\n    - item\n    - two\n~~~\n"
    assert normalize_orphan_indented_list_items(source) == source


def test_orphan_indented_list_still_dedents_outside_fence() -> None:
    source = "Example:\n    - orphan item\n"
    assert normalize_orphan_indented_list_items(source) == "Example:\n- orphan item\n"


def test_preprocess_keeps_fenced_code_verbatim() -> None:
    source = (
        "Example config:\n"
        "```yaml\n"
        "steps:\n"
        "  - run: echo hi\n"
        "  - run: echo bye\n"
        "```\n"
    )
    assert "steps:\n\n  - run:" not in preprocess_markdown_text(source)
