"""轻量站点适配：定位输入、分页抓取和统一模型转换。"""

from __future__ import annotations

import re
import urllib.parse

from .base import SiteAdapter, ThreadPage, ThreadRef
from .bog import BogSiteAdapter
from .nmbxd import NmbxdSiteAdapter

__all__ = [
    "SiteAdapter", "ThreadPage", "ThreadRef", "BogSiteAdapter", "NmbxdSiteAdapter",
    "get_site_adapter", "image_request_headers", "parse_thread_number", "resolve_thread_ref",
]

_ADAPTERS = {"xdao": NmbxdSiteAdapter(), "bog": BogSiteAdapter()}
_LEGACY_ID = re.compile(r"(?:^|/t/|/thread/|/id/)(\d{3,})(?![\dA-Za-z]|\.\d)")
_XDAO_SUFFIX = re.compile(r"(?:/(?:page/)?(\d+))?(?:\.html)?/?")
_BOG_PATH = re.compile(r"^/t/(\d+)(?:/(\d+))?/?$")
_XDAO_HOSTS = {"nmbxd1.com", "www.nmbxd1.com", "nmbxd.com", "www.nmbxd.com"}


def get_site_adapter(site: str = "xdao") -> SiteAdapter:
    try:
        return _ADAPTERS[site]
    except KeyError as exc:
        raise ValueError(f"不支持的站点：{site}") from exc


def image_request_headers(url: str) -> dict[str, str]:
    """Ask the owning adapter for any required image request headers."""
    for adapter in _ADAPTERS.values():
        headers = adapter.image_request_headers(url)
        if headers:
            return headers
    return {}


def parse_thread_number(text: str) -> int:
    """串号和页码沿用 Python 默认的 4300 位上限，即使本机关闭了转换限制。"""
    if len(text) > 4300 or not text.isdecimal():
        raise ValueError("无效的串号或页码")
    return int(text)


def resolve_thread_ref(value: str | int | None, site: str = "auto") -> ThreadRef | None:
    """纯数字继续默认 X 岛，B 岛只由明确站点或 bog.ac 地址识别。"""
    if site not in ("auto", "xdao", "bog") or isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        text = str(value).strip()
        if text.isdigit():
            number = parse_thread_number(text)
            return ThreadRef("xdao" if site == "auto" else site, number) if number > 0 else None
        # 省略协议的域名仍需校验，否则 bog.ac/t/789 会被当作 X 岛相对路径。
        prefix, slash, _ = text.partition("/")
        url = urllib.parse.urlsplit("//" + text if slash and "." in prefix else text)
        host = (url.hostname or "").lower()
        if url.scheme and (url.scheme not in ("http", "https") or not host):
            return None
        if host == "bog.ac":
            match = _BOG_PATH.fullmatch(url.path)
            if not match or site == "xdao":
                return None
            number = parse_thread_number(match.group(1))
            page = parse_thread_number(match.group(2) or "1")
            return ThreadRef("bog", number, page) if number > 0 and page > 0 else None
        if site == "bog" or (host and host not in _XDAO_HOSTS):
            return None
        match = _LEGACY_ID.search(url.path)
        if not match:
            return None
        if host or url.path.startswith("/"):
            suffix = _XDAO_SUFFIX.fullmatch(url.path, match.end())
            if not suffix:
                return None
            if suffix.group(1):
                # X 岛从第一页导出，链接中的页码只需验证能否转换。
                parse_thread_number(suffix.group(1))
        number = parse_thread_number(match.group(1))
        return ThreadRef("xdao", number) if number > 0 else None
    except ValueError:  # 网址格式有误，或数字无法转换为整数。
        return None
