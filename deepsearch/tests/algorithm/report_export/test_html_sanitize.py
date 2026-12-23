# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
"""报告 HTML 导出清理不可信原始 HTML 的回归测试。"""

from __future__ import annotations

from openjiuwen_deepsearch.algorithm.report_export.conversion_utils import (
    render_markdown_html_fragment,
)
from openjiuwen_deepsearch.algorithm.report_export.html_sanitize import (
    sanitize_report_html,
)


def test_sanitize_drops_script_and_embedded_content() -> None:
    source = (
        "<p>前</p><script>document.body.innerHTML='XSS'</script>"
        "<iframe src='https://evil.example'></iframe>"
        "<style>body{display:none}</style><p>后</p>"
    )
    cleaned = sanitize_report_html(source)
    assert "XSS" not in cleaned
    assert "evil.example" not in cleaned
    assert "display:none" not in cleaned
    assert "<p>前</p>" in cleaned
    assert "<p>后</p>" in cleaned


def test_sanitize_strips_event_handler_attributes() -> None:
    source = '<img src=x onerror="alert(1)"><div onclick="steal()" style="text-align: center;">正文</div>'
    cleaned = sanitize_report_html(source)
    assert "onerror" not in cleaned
    assert "onclick" not in cleaned
    assert "alert(1)" not in cleaned
    assert '<img src="x">' in cleaned
    assert 'style="text-align: center;"' in cleaned


def test_sanitize_blocks_dangerous_url_schemes() -> None:
    source = (
        '<a href="javascript:alert(1)">raw</a>'
        '<a href="java&#x09;script:alert(2)">encoded</a>'
        '<a href="vbscript:msgbox(1)">vb</a>'
        '<a href="data:text/html,<script>alert(3)</script>">data</a>'
        '<img src="data:text/html;base64,AAAA">'
    )
    cleaned = sanitize_report_html(source)
    assert "javascript" not in cleaned.lower()
    assert "vbscript" not in cleaned.lower()
    assert "data:text/html" not in cleaned.lower()
    assert "<a>raw</a>" in cleaned


def test_sanitize_keeps_report_markup() -> None:
    source = (
        '<div style="text-align: center;">\n<p><strong>图 1</strong></p>\n</div>'
        '<p><a href="https://example.com/?a=1&amp;b=2">链接</a></p>'
        '<p><a href="#chapter-1">目录</a></p>'
        '<p><a href="infer/inference_7.html">依据</a></p>'
        '<img src="charts/chart_1.png" alt="图">'
        '<img src="data:image/png;base64,AAAA" alt="内嵌图">'
        '<svg class="chart-svg" viewBox="0 0 480 360" role="img">'
        '<title>亿元</title><rect width="100%" height="100%" rx="12"/>'
        "</svg>"
    )
    cleaned = sanitize_report_html(source)
    assert cleaned == source


def test_render_fragment_neutralizes_injected_script() -> None:
    markdown_text = (
        "# 报告\n\n"
        "<script>document.body.innerHTML='XSS_EXECUTED'</script>\n\n"
        '<a href="javascript:alert(document.cookie)">click me</a>\n\n'
        '<img src=x onerror="alert(1)">\n\n'
        "[md link](javascript:alert(2))\n\n"
        '<iframe src="https://evil.example"></iframe>\n'
    )
    fragment = render_markdown_html_fragment(markdown_text)
    lowered = fragment.lower()
    assert "<script" not in lowered
    assert "xss_executed" not in lowered
    assert "onerror" not in lowered
    assert "javascript:" not in lowered
    assert "<iframe" not in lowered


def test_render_fragment_keeps_report_formatting() -> None:
    fragment = render_markdown_html_fragment(
        "公式 $x_1 + y_1$[[1]](https://example.com)\n\n"
        "| 指标 | 数值 |\n| --- | --- |\n| 收入 | 48 |\n\n"
        '<div style="text-align: center;">\n\n**图 1 标题**\n\n</div>\n'
    )
    assert "x_1 + y_1" in fragment
    assert '<sup class="citation">' in fragment
    assert 'target="_blank"' in fragment
    assert '<div class="table-wrap">' in fragment
    assert '<div style="text-align: center;">' in fragment


def test_html_export_removes_injected_script_from_output(tmp_path) -> None:
    from openjiuwen_deepsearch.algorithm.report_export.html_export import (
        ConvertOptions,
        convert_md_to_html,
    )

    source = tmp_path / "report.md"
    target = tmp_path / "report.html"
    source.write_text(
        "# 报告\n\n正文\n\n"
        "<script>document.body.innerHTML='XSS_EXECUTED'</script>\n\n"
        '<img src=x onerror="alert(1)">\n',
        encoding="utf-8",
    )
    convert_md_to_html(source, target, options=ConvertOptions(page_variant="styled"))
    exported = target.read_text(encoding="utf-8")
    assert "XSS_EXECUTED" not in exported
    assert "onerror" not in exported
    # 模板自带的 KaTeX 渲染脚本应保留。
    assert "katex.min.js" in exported


def test_sanitize_preserves_ambiguous_ampersand_in_attribute_values() -> None:
    source = (
        '<a href="https://example.com/?a=1&notify=2&section=3">链接</a>'
        '<img src="img/a.png?x=1&copy=2" alt="A &reg=1">'
    )
    cleaned = sanitize_report_html(source)
    assert 'href="https://example.com/?a=1&amp;notify=2&amp;section=3"' in cleaned
    assert 'src="img/a.png?x=1&amp;copy=2"' in cleaned
    assert 'alt="A &amp;reg=1"' in cleaned


def test_sanitize_drops_svg_smil_animation_tags() -> None:
    source = (
        '<svg><a><animate attributeName="href" values="javascript:alert(1)"/>'
        "<text>x</text></a></svg>"
        '<svg><a><set attributeName="href" to="javascript:alert(2)"/></a></svg>'
        '<svg><animateTransform attributeName="transform" type="rotate"/></svg>'
    )
    cleaned = sanitize_report_html(source)
    assert "javascript" not in cleaned.lower()
    assert "animate" not in cleaned.lower()
    assert "<set" not in cleaned.lower()
