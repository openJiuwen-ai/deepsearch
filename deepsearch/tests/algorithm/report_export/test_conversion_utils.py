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


def test_normalize_headings_preserves_indented_numbered_line() -> None:
    """缩进代码块里的编号行不是标题，tab 与 4 空格缩进都不能被吃掉。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    tab_source = "示例：\n\n\t1.0 版本启动参数\n\n正文。\n"
    assert normalize_headings(tab_source) == tab_source

    space_source = "示例：\n\n    1.0 版本启动参数\n\n正文。\n"
    assert normalize_headings(space_source) == space_source


def test_normalize_headings_preserves_space_then_tab_numbered_line() -> None:
    """1–2 个空格后接 tab 已到第 4 列，属缩进代码块，编号行不能被提升。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    one_space = "示例：\n\n \t1.0 版本启动参数\n\n正文。\n"
    assert normalize_headings(one_space) == one_space

    two_spaces = "示例：\n\n  \t1.0 版本启动参数\n\n正文。\n"
    assert normalize_headings(two_spaces) == two_spaces


def test_normalize_headings_still_normalizes_three_space_indented_heading() -> None:
    """0–3 个空格缩进的 # 标题仍按 CommonMark 归一化，不被误判为代码块。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    source = "示例：\n\n   #   标题\n\n正文。\n"
    assert normalize_headings(source) == "示例：\n\n# 标题\n\n正文。\n"


def test_normalize_headings_tab_indented_fence_is_indented_code() -> None:
    """tab 缩进的 ``~~~`` 是缩进代码块，不开启围栏，后续 # 标题照常归一化。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    source = "示例：\n\n\t~~~\n\n#   标题\n"
    assert normalize_headings(source) == "示例：\n\n\t~~~\n\n# 标题\n"


def test_normalize_headings_still_normalizes_heading_outside_code() -> None:
    """代码块之外的 # 标题仍按原逻辑归一化。"""
    from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
        normalize_headings,
    )

    assert normalize_headings("a\n#   标题\nb\n") == "a\n\n# 标题\n\nb\n"