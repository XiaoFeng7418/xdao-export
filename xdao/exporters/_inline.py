"""解析帖子中的行内文字、外链和图片，输出与成品格式无关的片段。"""

from __future__ import annotations

import html
import re
import urllib.parse
from dataclasses import dataclass
from html.parser import HTMLParser

# 只剥离已知 HTML 标签与有明确语法的属性；不能把「a<b 且 b>c」或
# 「<int>」当标签。属性值允许带引号的 >，避免在半个属性处提前结束。
_HTML_TAG_NAMES = (
    "a abbr address area article aside audio b base bdi bdo blockquote body br button "
    "canvas caption center cite code col colgroup data datalist dd del details dfn "
    "dialog div dl dt em embed fieldset figcaption figure font footer form h1 h2 h3 "
    "h4 h5 h6 head header hgroup hr html i iframe img input ins kbd label legend li "
    "link main map mark menu meta meter nav noscript object ol optgroup option output "
    "p picture pre progress q rp rt ruby s samp script search section select slot "
    "small source span strike strong style sub summary sup table tbody td template "
    "textarea tfoot th thead time title tr track tt u ul var video wbr "
    # 旧串中仍可能出现这些已废弃的 HTML 标签。
    "acronym applet basefont bgsound big blink command content dir element frame "
    "frameset image keygen listing marquee menuitem multicol nextid nobr noembed "
    "noframes param plaintext rb rtc shadow spacer xmp"
)
# HTML 允许普通属性也省略值；仅接受标准属性或 data-/aria-，避免把
# 数学表达里的「and b」等任意单词视为一串空属性。
_HTML_EMPTY_ATTRIBUTES = (
    "allowfullscreen async autofocus autoplay checked controls default defer disabled "
    "formnovalidate hidden inert ismap itemscope loop multiple muted nomodule "
    "novalidate open playsinline readonly required reversed selected "
    "accept accept-charset accesskey action align alt as autocomplete bgcolor border "
    "cellpadding cellspacing charset cite class color colspan content contenteditable "
    "crossorigin datetime dir download draggable enctype face for frame height href "
    "hreflang http-equiv id kind label lang language list max maxlength media method "
    "min minlength name pattern placeholder poster preload rel role rowspan sandbox "
    "scope shape size sizes span spellcheck src srcdoc srclang srcset start step style "
    "alink background behavior clear compact direction hspace link longdesc noshade "
    "nowrap rules scrollamount scrolldelay text valign vlink vspace "
    "tabindex target title translate type usemap value width wrap"
)
_HTML_ASSIGNED_ATTRIBUTE = r'''[A-Za-z_:][A-Za-z0-9_.:-]*\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+)'''
_TAG_RE = re.compile(
    r"</?(?P<tag>" + "|".join(_HTML_TAG_NAMES.split()) + r")(?=\s|/?>)"
    r"(?:\s+(?:" + _HTML_ASSIGNED_ATTRIBUTE + "|"
    + "|".join(_HTML_EMPTY_ATTRIBUTES.split())
    + r"|(?:data|aria)-[A-Za-z0-9_.:-]+))*\s*/?>",
    re.IGNORECASE,
)


def external_href(value: str) -> str:
    """仅允许无登录信息的绝对 HTTP(S) 地址，由各输出格式分别转义。"""
    href = value.strip(" ")
    if not href or re.search(r'[\s\x00-\x1f\x7f\\<>"]', href):
        return ""
    try:
        url = urllib.parse.urlsplit(href)
        _ = url.port  # urlsplit 在读取 port 时才校验端口。
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            return ""
    except ValueError:
        return ""
    return href


@dataclass(frozen=True, slots=True)
class InlineImage:
    src: str


@dataclass(frozen=True, slots=True)
class InlineLink:
    text: str
    href: str


InlinePart = str | InlineLink | InlineImage


_BLOCK_TAGS = frozenset({'p', 'div', 'ul', 'ol', 'li', 'blockquote', 'hr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'})
_BLOCK_START = re.compile(r'</?(?:' + '|'.join(sorted(_BLOCK_TAGS)) + r')(?=[\s/>])', re.IGNORECASE)
_BODY_START = re.compile(r'<code(?=[\s>])|' + _BLOCK_START.pattern, re.IGNORECASE)
# 未转义的行内示例需要明确提示，避免把「看图：」之后的真实图片容器当作代码。
_EXAMPLE_PREFIX = re.compile(r'(?:[「“『\x60]|(?:示例|写法|代码|例如|例子|比如|example|code|html)[：:])\Z', re.IGNORECASE)


class BodyParser(HTMLParser):
    """只把块边界转换为换行和列表标记，不复制外部块标签或属性。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._pending_breaks = 0
        self._breaks = 2  # 首个块前不加空行
        self._lists: list[int | None] = []
        self._example_prefix = False
        self._literal: list[str] = []
        self._line_end = ""
        self._marker = ""

    def _flush_line_end(self) -> None:
        if self._line_end:
            self.write_data(self._line_end)
            self._line_end = ""

    def _flush_boundary(self) -> None:
        self._flush_line_end()
        # 相邻的闭标签和开标签只分隔一次；显式 br 已给出的行距不再重复。
        while self._breaks < self._pending_breaks:
            self.line_break()
            self._breaks += 1
        self._pending_breaks = 0
        if self._marker:
            self.write_data(self._marker)
            self._marker = ""
            self._breaks = 0

    @staticmethod
    def _ordinal(attrs, key: str, default: int) -> int:
        value = (dict(attrs).get(key) or "").strip()
        return int(value) if re.fullmatch(r"[+-]?[0-9]{1,9}", value) else default

    def _block(self, tag: str, attrs=None) -> None:
        self._line_end = ""
        self._example_prefix = False
        closing = attrs is None
        if closing or tag == 'li':
            self._marker = ""
        if not self._marker:
            self._pending_breaks = max(self._pending_breaks, 2 if tag == 'p' else 1)
        if tag in ('ul', 'ol'):
            if not closing:
                self._lists.append(self._ordinal(attrs, 'start', 1) if tag == 'ol' else None)
            elif self._lists:
                self._lists.pop()
        elif tag == 'li' and not closing:
            index = self._lists[-1] if self._lists else None
            if index is not None:
                index = self._ordinal(attrs, 'value', index)
                self._lists[-1] = index + 1
            # 等到首段文字或行内标签出现再写，避免列表符号和嵌套段落分居两行。
            self._marker = '• ' if index is None else f'{index}. '

    def _example_div(self, tag, attrs) -> bool:
        return tag == 'div' and self._example_prefix and any(k in ('class', 'id') for k, _ in attrs)

    def handle_starttag(self, tag, attrs) -> None:
        if self._literal:
            if tag == self._literal[-1]:
                self._literal.append(tag)
            self.handle_data(self.get_starttag_text())
            return
        if tag in _BLOCK_TAGS and _TAG_RE.fullmatch(self.get_starttag_text()):
            # 保留「写法：<div class=...>」形式的行内示例；正文中的普通容器仍分行。
            if self._example_div(tag, attrs):
                self._literal.append(tag)
                self.handle_data(self.get_starttag_text())
            else:
                self._block(tag, attrs)
            return
        if tag == 'br' and self._pending_breaks == 2:
            # 空段落中的 br 已占一行，不再叠加两次换行。
            self._pending_breaks = 1
        self._flush_boundary()
        self._example_prefix = False
        if tag == 'br':
            self._breaks += 1
        elif tag == 'img':
            self._breaks = 0
        elif tag == 'code' and _TAG_RE.fullmatch(self.get_starttag_text()):
            # 代码内的标签只作文字，不产生段落、外链或待下载的图片。
            self._literal.append(tag)
        self.start_inline(tag, attrs)

    def handle_startendtag(self, tag, attrs) -> None:
        if self._literal or self._example_div(tag, attrs):
            self.handle_data(self.get_starttag_text())
        elif tag == 'code':
            self._flush_boundary()
            self.start_inline(tag, attrs)
        elif tag in _BLOCK_TAGS:
            # 空列表也要立即出栈，否则会更改后续项目的编号。
            super().handle_startendtag(tag, attrs)
        else:
            self.empty_inline(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if self._literal:
            if tag == self._literal[-1]:
                self._literal.pop()
            if tag == 'code' and not self._literal:
                self._flush_line_end()
                self.end_inline(tag)
                return
            self.handle_data(f"</{tag}>")
        elif tag in _BLOCK_TAGS:
            self._block(tag)
        else:
            self._flush_line_end()
            self.end_inline(tag)

    def handle_data(self, data: str) -> None:
        if self._pending_breaks:
            data = data.lstrip(' \t\r\n')  # 只去掉块间的源码缩进，不吞中文全角空格
            if not data:
                return
        self._flush_boundary()
        tail = data.rstrip(' \t')
        self._example_prefix = bool(_EXAMPLE_PREFIX.search(tail[-12:]))
        if self._breaks and data.strip(' \t\r\n'):
            self._breaks = 0
        # 暂存末尾的源码换行。遇块边界时合并，遇行内内容则原样写回。
        if tail.endswith(("\n", "\r")):
            text = data.rstrip(" \t\r\n")
            self._line_end = data[len(text):]
            data = text
        if data:
            self.write_data(data)

    def close(self) -> None:
        super().close()
        self._flush_line_end()

    def empty_inline(self, tag, attrs) -> None:
        self.handle_starttag(tag, attrs)
        if tag == "a":
            self.handle_endtag(tag)

    def line_break(self) -> None:
        raise NotImplementedError

    def write_data(self, data: str) -> None:
        raise NotImplementedError

    def start_inline(self, tag, attrs) -> None:
        raise NotImplementedError

    def end_inline(self, tag: str) -> None:
        raise NotImplementedError


class _InlineParser(BodyParser):
    """按楼解析。嵌套的链接只保留最外层，图片独立成块。"""

    def __init__(self, links: bool) -> None:
        super().__init__()
        self.links = links
        self.parts: list[InlinePart] = []
        self.text: list[str] = []
        self.depth = 0
        self.href = ""

    def flush(self) -> None:
        if self.text:
            text = "".join(self.text)
            self.parts.append(InlineLink(text, self.href) if self.href and text.strip() else text)
            self.text.clear()

    def write_data(self, data: str) -> None:
        self.text.append(data)

    def start_inline(self, tag, attrs) -> None:
        raw = self.get_starttag_text()
        if tag == "img":
            src = dict(attrs).get("src")
            if src:
                self.flush()
                self.parts.append(InlineImage(src))
        elif not _TAG_RE.fullmatch(raw):
            # HTMLParser 也会把「a<b 且 b>c」中的比较表达式认作标签。
            self.handle_data(html.unescape(raw))
        elif tag == "br":
            self.text.append("\n")
        elif tag == "a" and self.links:
            if not self.depth:
                self.flush()
                self.href = external_href(dict(attrs).get("href") or "")
            self.depth += 1

    def line_break(self) -> None:
        self.text.append("\n")

    def end_inline(self, tag: str) -> None:
        if tag == "br":
            self.text.append("\n")
        elif not _TAG_RE.fullmatch(f"</{tag}>"):
            self.handle_data(f"</{tag}>")
        elif tag == "a" and self.depth:
            self.depth -= 1
            if not self.depth:
                self.flush()
                self.href = ""


def inline_parts(content: str, *, links: bool = True) -> list[InlinePart]:
    """只识别原始标签。转义后的示例文字不会再被当作链接或图片解析。"""
    if "<" not in content:
        return [html.unescape(content)]
    parser = _InlineParser(links)
    parser.feed(content)
    parser.close()
    parser.flush()
    return parser.parts
