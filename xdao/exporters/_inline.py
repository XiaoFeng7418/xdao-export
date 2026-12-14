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
    # 旧串仍可能包含这些历史 HTML 标签，不能因收紧识别而漏进 TXT。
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


class _InlineParser(HTMLParser):
    """按楼解析。嵌套的链接只保留最外层，图片独立成块。"""

    def __init__(self, links: bool) -> None:
        super().__init__(convert_charrefs=True)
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

    def handle_data(self, data: str) -> None:
        self.text.append(data)

    def handle_starttag(self, tag, attrs) -> None:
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

    def handle_startendtag(self, tag, attrs) -> None:
        self.handle_starttag(tag, attrs)
        if tag == "a":
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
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
