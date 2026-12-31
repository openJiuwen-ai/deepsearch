# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
"""报告 HTML fragment 安全清理。

报告正文由 LLM 基于检索到的网页内容生成，属于不可信输入；而
``markdown.markdown`` 会把原始 HTML 与 ``javascript:`` 链接原样带入导出结果。
本模块在 HTML/DOCX 导出共用管线中移除脚本、内联事件处理器与危险 URL 协议，
同时保留报告自身依赖的排版标签（居中容器、引用角标、表格、Mermaid SVG 等）。
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser


# 连同内容一起丢弃的标签：这些标签自身可执行脚本或嵌入外部文档。
# SVG SMIL 动画标签可通过 attributeName/to/values 改写 href 等属性来绕过协议过滤，一并丢弃。
_DROP_CONTENT_TAGS = frozenset({
    "script", "style", "iframe", "object", "embed", "applet", "noscript",
    "noframes", "template", "form", "frameset", "frame", "button", "select",
    "textarea", "option",
    "animate", "animatemotion", "animatetransform", "set", "discard",
})
# 仅丢弃标签本身（空元素或文档骨架标签），保留其后的正文内容。
_DROP_VOID_TAGS = frozenset({
    "html", "head", "body", "base", "link", "meta", "input",
})
# 协议可执行的属性：按属性值中的协议白名单过滤。
_URL_ATTRS = frozenset({
    "href", "src", "xlink:href", "poster", "data", "cite", "longdesc",
})
# 直接丢弃的属性：浏览器会以 HTML/URL 方式解析其内容，报告排版不需要。
_DROP_ATTRS = frozenset({
    "srcdoc", "srcset", "imagesrcset", "ping", "formaction", "action",
    "dynsrc", "lowsrc", "background",
})
_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "mailto", "tel"})
_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.\-]*):")
# 去掉空白和控制字符后再判断协议，避免 "java\tscript:" 之类的拆分绕过。
_INVISIBLE_RE = re.compile(r"[\s\x00-\x1f\x7f]+")
_STYLE_DANGEROUS_TOKENS = ("javascript:", "vbscript:", "expression(", "behavior:")
_RAW_TAG_NAME_RE = re.compile(r"<\s*(?P<name>[^\s/>]+)")
# 属性值重序列化时只解码分号终止的字符引用，避免把 `&notify=2` 这类
# 未分号终止的 legacy 实体误当成 `&not` + `ify=2` 改写 URL。
_SEMICOLON_ENTITY_RE = re.compile(r"&(#[0-9]+;|#[xX][0-9a-fA-F]+;|[A-Za-z][A-Za-z0-9]*;)")
_ATTR_RE = re.compile(
    r"""(?P<name>[^\s=/>]+)(?:\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<uq>[^\s"'=<>`]+)))?"""
)


def _normalize_for_check(value: str) -> str:
    """去掉空白与控制字符并转小写，用于协议与样式关键字判断。

    Args:
        value: 待检查的属性值。

    Returns:
        str: 归一化后的属性值。
    """
    return _INVISIBLE_RE.sub("", html.unescape(value)).lower()


def _is_safe_url(value: str, tag: str, attr: str) -> bool:
    """判断属性值是否为安全的链接目标。

    Args:
        value: 属性原始值（可能含 HTML 实体）。
        tag: 小写标签名。
        attr: 小写属性名。

    Returns:
        bool: 相对链接、页内锚点、http(s)/mailto/tel 以及 ``img`` 的
        ``data:image/`` 图片返回 ``True``，其余协议返回 ``False``。
    """
    normalized = _normalize_for_check(value)
    if not normalized or normalized.startswith("#"):
        return True
    scheme_match = _SCHEME_RE.match(normalized)
    if scheme_match is None:
        # 相对路径或协议相对路径（//host/path）。
        return True
    scheme = scheme_match.group(1)
    if scheme in _ALLOWED_URL_SCHEMES:
        return True
    if scheme == "data" and tag == "img" and attr == "src":
        return normalized.startswith("data:image/")
    return False


def _is_safe_style(value: str) -> bool:
    """判断内联样式是否不含脚本执行特征。

    Args:
        value: style 属性原始值。

    Returns:
        bool: 不含 ``javascript:`` / ``expression(`` 等特征时返回 ``True``。
    """
    normalized = _normalize_for_check(value)
    return not any(token in normalized for token in _STYLE_DANGEROUS_TOKENS)


class _ReportHtmlSanitizer(HTMLParser):
    """基于 HTMLParser 的 fragment 清理器，保留原始标签与属性大小写。

    Attributes:
        out: 清理后重新序列化的 HTML 片段。
        _drop_tag: 当前正在整体丢弃内容的标签名。
        _drop_depth: 被丢弃标签的嵌套深度。
    """

    def __init__(self) -> None:
        """初始化清理器状态。"""
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self._drop_tag: str | None = None
        self._drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        """处理开始标签，按标签与属性规则清理。

        Args:
            tag: 小写标签名。
            attrs: HTMLParser 解析出的属性列表（本实现按原始文本重新解析以保留大小写）。
        """
        del attrs
        raw_tag = self.get_starttag_text() or ""
        self._emit_tag(tag, raw_tag, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        """处理自闭合标签。

        Args:
            tag: 小写标签名。
            attrs: HTMLParser 解析出的属性列表。
        """
        del attrs
        raw_tag = self.get_starttag_text() or ""
        self._emit_tag(tag, raw_tag, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        """处理结束标签。

        Args:
            tag: 小写标签名。
        """
        if self._drop_tag is not None:
            if tag == self._drop_tag:
                self._drop_depth -= 1
                if self._drop_depth == 0:
                    self._drop_tag = None
            return
        if tag in _DROP_CONTENT_TAGS or tag in _DROP_VOID_TAGS:
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        """处理文本节点，丢弃被屏蔽标签内部的内容。

        Args:
            data: 原始文本。
        """
        if self._drop_tag is None:
            self.out.append(data)

    def handle_entityref(self, name: str) -> None:
        """原样保留字符实体引用。

        Args:
            name: 实体名。
        """
        if self._drop_tag is None:
            self.out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        """原样保留数字字符引用。

        Args:
            name: 引用编号。
        """
        if self._drop_tag is None:
            self.out.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        """丢弃注释，避免注释边界被用于拼接可执行标签。

        Args:
            data: 注释内容。
        """
        del data

    def handle_decl(self, decl: str) -> None:
        """丢弃文档类型声明（fragment 中不需要）。

        Args:
            decl: 声明内容。
        """
        del decl

    def handle_pi(self, data: str) -> None:
        """丢弃处理指令。

        Args:
            data: 处理指令内容。
        """
        del data

    def unknown_decl(self, data: str) -> None:
        """丢弃未知声明（如 CDATA）。

        Args:
            data: 声明内容。
        """
        del data

    def _emit_tag(self, tag: str, raw_tag: str, *, self_closing: bool) -> None:
        """按白名单重新序列化一个开始/自闭合标签。

        Args:
            tag: 小写标签名。
            raw_tag: 原始标签文本。
            self_closing: 是否为自闭合标签。
        """
        if self._drop_tag is not None:
            if tag == self._drop_tag:
                self._drop_depth += 1
            return
        if tag in _DROP_CONTENT_TAGS:
            if not self_closing:
                self._drop_tag = tag
                self._drop_depth = 1
            return
        if tag in _DROP_VOID_TAGS:
            return

        name_match = _RAW_TAG_NAME_RE.match(raw_tag)
        raw_name = name_match.group("name") if name_match else tag
        attrs_text = raw_tag[name_match.end():] if name_match else ""
        if attrs_text.endswith(">"):
            attrs_text = attrs_text[:-1]
        attrs_text = attrs_text.rstrip()
        # HTML5 中未加引号属性值末尾的 "/" 属于属性值（如 <a href=x/>），
        # 只有空白或引号后的 "/" 才是自闭合标记。
        if attrs_text.endswith("/") and (
            len(attrs_text) == 1 or attrs_text[-2] in " \t\r\n\"'"
        ):
            self_closing = True
            attrs_text = attrs_text[:-1]

        rendered_attrs = self._render_attrs(tag, attrs_text)
        closing = "/>" if self_closing else ">"
        self.out.append(f"<{raw_name}{rendered_attrs}{closing}")

    @staticmethod
    def _render_attrs(tag: str, attrs_text: str) -> str:
        """过滤并重新序列化属性，保留属性名大小写（如 SVG 的 viewBox）。

        Args:
            tag: 小写标签名。
            attrs_text: 原始属性文本。

        Returns:
            str: 以空格开头的属性串（无属性时为空串）。
        """
        parts: list[str] = []
        for match in _ATTR_RE.finditer(attrs_text):
            name = match.group("name")
            lowered = name.lower()
            if lowered.startswith("on") or lowered in _DROP_ATTRS:
                continue
            quoted_value = match.group("dq")
            if quoted_value is None:
                quoted_value = match.group("sq")
            raw_value = quoted_value if quoted_value is not None else (match.group("uq") or "")
            unescaped_value = html.unescape(raw_value)
            if lowered in _URL_ATTRS and not _is_safe_url(unescaped_value, tag, lowered):
                continue
            if lowered == "style" and not _is_safe_style(raw_value):
                continue
            render_value = _SEMICOLON_ENTITY_RE.sub(
                lambda m: html.unescape(m.group(0)), raw_value
            )
            parts.append(f' {name}="{html.escape(render_value, quote=True)}"')
        return "".join(parts)


def sanitize_report_html(html_text: str) -> str:
    """清理报告 HTML 片段中的可执行内容。

    Args:
        html_text: Markdown 转换后的 HTML 片段。

    Returns:
        str: 移除脚本标签、内联事件属性与危险 URL 协议后的 HTML 片段。
    """
    if not html_text:
        return html_text
    parser = _ReportHtmlSanitizer()
    parser.feed(html_text)
    parser.close()
    return "".join(parser.out)
