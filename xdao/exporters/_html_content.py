"""将外部帖子正文转换为离线 HTML 与 PDF 共用的受限行内标记。"""

from __future__ import annotations

import re
from collections import Counter
from html import escape
from typing import TYPE_CHECKING, Callable

from ._inline import BodyParser, _TAG_RE, external_href
from ._shared import render_reference_html

if TYPE_CHECKING:
    from .html import HtmlBuilder


_INLINE = frozenset({"a", "span", "font", "b", "strong", "i", "em", "s", "del", "u", "sub", "sup"})
# 只允许简单的文字样式。属性名和值都需匹配，不复制原始 style 或其他属性。
_TEXT_STYLES = {
    "color": re.compile(
        r"#[0-9a-f]{3}(?:[0-9a-f]{3})?|red|green|blue|orange|yellow|purple|pink|brown|"
        r"black|white|gr[ae]y|silver|maroon|olive|lime|aqua|teal|navy|fuchsia|cyan|magenta"
    ),
    "font-weight": re.compile(r"normal|bold|[1-9]00"),
    "font-style": re.compile(r"normal|italic|oblique"),
    "text-decoration": re.compile(r"underline|line-through|overline|none"),
}

# 只使用阅读器内置的主题变量，帖子不能自行引用 CSS 变量。
_THEME_COLORS = {
    "green": "var(--post-green)", "#008000": "var(--post-green)",
    "red": "var(--post-red)", "#f00": "var(--post-red)", "#ff0000": "var(--post-red)",
    "#789922": "var(--post-quote)",
}


def _text_style(tag: str, attrs: dict[str, str | None]) -> str:
    if tag == "font":
        # 旧串的引用使用 <font color="…">，颜色值不能引入额外声明。
        declarations = [("color", attrs.get("color") or "")]
    else:
        declarations = []
        for item in (attrs.get("style") or "").split(";"):
            name, _, value = item.partition(":")
            declarations.append((name, value))
    safe: dict[str, str] = {}
    for name, value in declarations:
        name, value = name.strip().lower(), value.strip().lower()
        if name in _TEXT_STYLES and _TEXT_STYLES[name].fullmatch(value):
            safe[name] = _THEME_COLORS.get(value, value) if name == "color" else value
    return "; ".join(f"{name}: {value}" for name, value in safe.items())


def _external_link(value: str) -> str:
    href = external_href(value)
    if not href:
        return ""
    return f'<a href="{escape(href)}" target="_blank" rel="noopener noreferrer">'


class PostRenderer(BodyParser):
    def __init__(
        self, owner: HtmlBuilder, reference_link: Callable[[int], str] | None, *, external_links: bool,
    ) -> None:
        super().__init__()
        self.owner = owner
        self.reference_link = reference_link
        self.external_links = external_links
        self.in_link = False
        self.out: list[str] = []
        # 每个源标签对应一个结束标记。被过滤的标签也要配对，避免提前结束外层格式。
        self.stack: list[tuple[str, str]] = []
        self.depth: Counter[str] = Counter()

    def render(self, content: str) -> str:
        self.feed(content)
        self.close()
        # 缺少结束标签时，在附件图和下一楼之前收口。
        self.out.extend(end for _, end in reversed(self.stack))
        return re.sub(r"(?:\s*<br>\s*){3,}", "<br><br>", "".join(self.out)).strip()

    def start_inline(self, tag, attrs) -> None:
        if tag == "br":
            self.out.append("<br>")
        elif tag == "img":
            url = self.owner.resolve_image_url(dict(attrs).get("src") or "")
            src = self.owner.embed_image(url)
            if src:
                self.out.append(f'<img class="post-img" src="{escape(src)}" alt="图片" loading="lazy">')
        elif tag in _INLINE and _TAG_RE.fullmatch(self.get_starttag_text()):
            self._open_inline(tag, dict(attrs))
        else:
            # HTMLParser 也会把「a<b 且 b>c」当标签。字面片段和未知标签按原文展示。
            self.out.append(escape(self.get_starttag_text()))

    def _open_inline(self, tag: str, attrs: dict[str, str | None]) -> None:
        if tag == "a":
            # B 岛的引用由 handle_data 按实际导出的楼层生成本地锚点。
            href = attrs.get("href") or ""
            start = _external_link(href) if self.external_links and not self.depth[tag] else ""
            if start:
                self.in_link = True
            end = "</a>" if start else ""
        elif tag in ("span", "font"):
            style = _text_style(tag, attrs)
            start = f'<span style="{escape(style)}">' if style else ""
            end = "</span>" if start else ""
        else:
            start, end = f"<{tag}>", f"</{tag}>"
        self.out.append(start)
        self.stack.append((tag, end))
        self.depth[tag] += 1

    def line_break(self) -> None:
        self.out.append("<br>")

    def empty_inline(self, tag, attrs) -> None:
        if tag in ("br", "img"):
            self.handle_starttag(tag, attrs)
        elif tag not in _INLINE:
            self.handle_data(self.get_starttag_text())

    def end_inline(self, tag: str) -> None:
        if tag not in _INLINE:
            if tag not in ("br", "img"):
                self.out.append(escape(f"</{tag}>"))
            return
        if not self.depth[tag]:
            return
        while self.stack:
            source, end = self.stack.pop()
            self.depth[source] -= 1
            if end == "</a>":
                self.in_link = False
            self.out.append(end)
            if source == tag:
                break

    def write_data(self, data: str) -> None:
        # 显式外链中的文字即使形似引用，也不能生成嵌套链接。
        if self.reference_link and not self.in_link and ">>" in data:
            self.out.append(render_reference_html(data, self.reference_link))
        else:
            self.out.append(escape(data))
