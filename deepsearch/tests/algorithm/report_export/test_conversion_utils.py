# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
"""测试报告导出前标题归一化对各类代码块的保护。"""

from __future__ import annotations


def test_normalize_headings_preserves_tilde_fenced_code_block() -> None:
    """``~~~`` 围栏与 `` ``` `` 等价，shebang/预处理行不应被改写或插入空行。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    shell_source = "运行方式：\n\n~~~bash\n#!/bin/bash\nset -e\necho ok\n~~~\n"
    assert normalize_headings(shell_source) == shell_source

    c_source = "输入：\n\n~~~c\n#include <stdio.h>\nint main(void) { return 0; }\n~~~\n"
    assert normalize_headings(c_source) == c_source


def test_normalize_headings_preserves_backtick_fenced_code_block() -> None:
    """`` ``` `` 围栏内的 # 行保持原样，作为回归保护。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    source = '示例：\n\n```python\n# 注释\nprint("x")\n```\n'
    assert normalize_headings(source) == source


def test_normalize_headings_preserves_indented_code_comment() -> None:
    """4 空格缩进代码块内的 # 注释不是标题，缩进与空行都应保持原样。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    source = '示例：\n\n    # 缩进代码块里的注释\n    print("x")\n\n正文。\n'
    assert normalize_headings(source) == source


def test_normalize_headings_preserves_tab_indented_code_block() -> None:
    """tab 缩进的代码块同样不属于标题，块内 # 行原样保留。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    source = "示例：\n\n\t# comment\n\tprint(1)\n\n正文。\n"
    assert normalize_headings(source) == source


def test_normalize_headings_tilde_fence_ignores_backtick_lines() -> None:
    """``~~~`` 围栏内出现的 `` ``` `` 行不会提前闭合围栏。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    source = "示例：\n\n~~~\n```\n# 注释\n~~~\n\n# 标题\n"
    assert normalize_headings(source) == source


def test_normalize_headings_still_normalizes_heading_outside_code() -> None:
    """代码块之外的 # 标题仍按原逻辑归一化。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    assert normalize_headings("a\n#   标题\nb\n") == "a\n\n# 标题\n\nb\n"