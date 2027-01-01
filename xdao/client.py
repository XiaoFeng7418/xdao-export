"""X 岛客户端，处理登录、分页取串和图片下载。"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Iterable


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

# 限制单张图片解压前的响应大小。
MAX_IMAGE_BYTES = 24 * 1024 * 1024

GZIP_MAGIC = b"\x1f\x8b"


def _decompress(data: bytes, encoding: str = "") -> bytes:
    """解压 gzip 或 deflate 响应。编码未知或解压失败时返回原始字节。"""
    if not data:
        return data
    kind = (encoding or "").strip().lower()
    try:
        # 响应头可能误标编码，优先检查 gzip 文件头。
        if data[:2] == GZIP_MAGIC:
            return gzip.decompress(data)
        if kind == "gzip":
            return gzip.decompress(data)
        if kind == "deflate":
            try:
                return zlib.decompress(data)
            except zlib.error:
                # 兼容不带 zlib 头的原始 deflate 数据。
                return zlib.decompress(data, -zlib.MAX_WBITS)
    except (OSError, EOFError, zlib.error):
        return data
    return data


def _decode_response_body(data: bytes, content_type: str = "") -> bytes:
    """根据文件头或 Content-Type 识别 gzip 响应，解压失败时返回原始字节。

    验证码接口可能返回 gzip 压缩的 PNG，只标注 image/png，缺少 Content-Encoding。
    """
    if not data:
        return data
    if data[:2] != GZIP_MAGIC and "gzip" not in (content_type or "").lower():
        return data
    try:
        return gzip.decompress(data)
    except (OSError, EOFError, zlib.error):
        return data


class XdaoError(Exception):
    """X 岛访问错误。"""


def reply_count(payload) -> int:
    """读取非负整数 ReplyCount，兼容数字字符串。字段缺失或无法解析时返回 0。"""
    if not isinstance(payload, dict):
        return 0
    try:
        return max(0, int(payload.get("ReplyCount") or 0))
    except (TypeError, ValueError):
        return 0


class LoginError(XdaoError):
    """登录相关错误。"""


@dataclass
class LoginForm:
    """登录页需要的信息。"""

    captcha_bytes: bytes
    hash_value: str
    login_url: str


@dataclass(frozen=True)
class PostImage:
    """附件图片，url 为完整下载地址。"""

    url: str
    ext: str = ""


@dataclass
class Post:
    """一条发言。"""

    id: int
    user_hash: str
    name: str
    title: str
    content: str
    now: str
    img: str
    ext: str
    admin: int
    sage: int = 0
    is_po: bool = False
    # 缓存和去重使用的来源页码。
    page: int = 1
    # 保留 img 和 ext，兼容只处理单张图片的调用方。
    images: list[PostImage] = field(default_factory=list)
    emoji: str = ""


class XdaoClient:
    """管理单个会话的请求、限速和缓存配置。"""

    SITE = "https://www.nmbxd1.com"
    # 按顺序尝试连接各接口。
    API_BASES = [
        "https://www.nmbxd1.com/Api",
        "https://api.nmb.best/api",
    ]

    def __init__(
        self,
        timeout: float = 20.0,
        retries: int = 2,
        proxy: str | None = None,
        throttle: float = 0.08,
        user_agent: str | None = None,
    ) -> None:
        """配置网络请求。timeout 为单次请求超时秒数，retries 为失败后的重试次数。

        throttle 指定请求之间的最小间隔（秒）。proxy 留空时读取环境变量。
        user_agent 默认使用 USER_AGENT。使用浏览器登录时可指定浏览器的 User-Agent。
        """
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self._throttle_interval = max(0.0, float(throttle))
        self.user_agent = (user_agent or "").strip() or None

        handlers: list[urllib.request.BaseHandler] = []
        self.proxy = (proxy or "").strip() or self._proxy_from_env()
        # 显式传入空字典，避免 urllib 自动继承系统代理。
        proxy_map = {"http": self.proxy, "https": self.proxy} if self.proxy else {}
        handlers.append(urllib.request.ProxyHandler(proxy_map))

        self._jar = CookieJar()
        handlers.append(urllib.request.HTTPCookieProcessor(self._jar))
        self._opener = urllib.request.build_opener(*handlers)

        self._api_base: str | None = None
        self.cdn_path = "https://image.nmb.best/"
        self._last_request_at = 0.0
        # 并发取页时，检查间隔、等待和更新时间戳必须在同一把锁内完成。
        self._throttle_lock = threading.Lock()
        self.last_page_count = 1
        self.last_page_index = 1
        # 设置目录后可跨次导出复用图片。
        self.image_cache_dir: Path | None = None
        # 以小写键保留响应头，供验证码解码使用。
        self._last_response_headers: dict[str, str] = {}

    @staticmethod
    def _proxy_from_env() -> str:
        """优先读取 HTTPS 代理，兼容大小写环境变量名。"""
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            value = os.environ.get(key)
            if value:
                return value.strip()
        return ""

    def apply_config(self, settings) -> None:
        """从 AppSettings 应用网络相关配置（超时、重试、代理、限速）。"""
        self.timeout = float(getattr(settings, "timeout", self.timeout) or self.timeout)
        self.retries = max(0, int(getattr(settings, "retries", self.retries) or 0))
        self._throttle_interval = max(
            0.0, float(getattr(settings, "throttle", self._throttle_interval) or 0.0)
        )
        # 比较实际生效的代理，避免配置留空时反复重建连接。
        proxy = (getattr(settings, "proxy", "") or "").strip() or self._proxy_from_env()
        if proxy != (self.proxy or ""):
            self.proxy = proxy
            handlers: list[urllib.request.BaseHandler] = []
            if self.proxy:
                handlers.append(
                    urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})
                )
            else:
                handlers.append(urllib.request.ProxyHandler({}))
            handlers.append(urllib.request.HTTPCookieProcessor(self._jar))
            self._opener = urllib.request.build_opener(*handlers)

    def _request(
        self,
        url: str,
        data: bytes | None = None,
        headers: dict | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
    ) -> bytes:
        """返回响应体。max_bytes 限制解压前的字节数。

        超时、连接错误、HTTP 429 和 5xx 可重试，其他 HTTP 错误直接抛出。
        """
        merged_headers = {
            "User-Agent": self.user_agent or USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
            "Cache-Control": "no-cache",
        }
        if headers:
            merged_headers.update(headers)

        effective_timeout = float(timeout if timeout is not None else self.timeout)
        attempts = self.retries if retries is None else max(0, int(retries))
        last_error: Exception | None = None

        for attempt in range(attempts + 1):
            req = urllib.request.Request(url, data=data)
            for key, value in merged_headers.items():
                req.add_header(key, value)
            try:
                self._throttle()
                with self._opener.open(req, timeout=effective_timeout) as resp:
                    self._last_response_headers = {
                        str(key).lower(): str(value)
                        for key, value in resp.headers.items()
                    }
                    if max_bytes:
                        raw = resp.read(max_bytes + 1)
                        if len(raw) > max_bytes:
                            raise XdaoError(
                                f"响应内容超过 {max_bytes // 1024} KB 上限：{url}"
                            )
                    else:
                        raw = resp.read()
                    if resp.headers.get("Content-Encoding"):
                        raw = _decompress(
                            raw, str(resp.headers.get("Content-Encoding") or "")
                        )
                    return raw
            except urllib.error.HTTPError as exc:
                retryable = exc.code == 429 or 500 <= exc.code < 600
                if not retryable or attempt >= attempts:
                    detail = ""
                    try:
                        detail = exc.read().decode("utf-8", "replace")[:300]
                    except Exception:
                        pass
                    if exc.code == 429:
                        raise XdaoError(
                            "请求过于频繁，已被服务器限流（429）。请稍后重试，"
                            "或在设置里把「请求间隔」调大。"
                        ) from exc
                    raise XdaoError(f"请求失败 {exc.code}: {url}\n{detail}") from exc
                last_error = exc
                self._backoff(attempt, retry_after=exc.headers.get("Retry-After"))
            except TimeoutError as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                self._backoff(attempt)
            except urllib.error.URLError as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                self._backoff(attempt)
            except OSError as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                self._backoff(attempt)

        if isinstance(last_error, TimeoutError):
            raise XdaoError(f"请求超时（{effective_timeout:.0f} 秒）：{url}") from last_error
        raise XdaoError(f"网络错误：{last_error or '未知原因'}（{url}）") from last_error

    @staticmethod
    def jump_page_url(html: str) -> str:
        """提取「跳转提示」页的目标地址，缺失时返回空串。

        ThinkPHP 的提示页返回 HTTP 200，依靠脚本跳转。urllib 不执行脚本，
        需单独识别提示页，避免把权限错误当成空列表。
        """
        if not html or "<html" not in html.lower():
            return ""
        if "跳转提示" not in html and 'id="href"' not in html:
            return ""
        match = re.search(
            r'<a[^>]*id="href"[^>]*href="([^"]*)"', html
        ) or re.search(r'<a[^>]*href="([^"]*)"[^>]*id="href"', html)
        return match.group(1).strip() if match else ""

    @staticmethod
    def jump_page_message(html: str) -> str:
        """提取跳转页的成功或错误提示，缺失时返回空串。"""
        match = re.search(
            r'class="(?:error|success)"[^>]*>(.*?)</p>', html, flags=re.S
        )
        if not match:
            return ""
        import html as _html

        return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", match.group(1))).split())

    def _request_following_jumps(
        self, url: str, max_jumps: int = 2, **kwargs
    ) -> tuple[bytes, str]:
        """在当前会话中跟随最多 max_jumps 次页面跳转，返回响应体和最后请求的地址。"""
        raw = self._request(url, **kwargs)
        final = url
        for _ in range(max_jumps):
            target = self.jump_page_url(raw.decode("utf-8", "replace"))
            if not target:
                break
            if target.startswith("/"):
                target = self.SITE + target
            if target == final:
                break
            final = target
            raw = self._request(target, **kwargs)
        return raw, final

    @staticmethod
    def _backoff(attempt: int, retry_after: str | None = None) -> None:
        """优先按 Retry-After 指定的秒数等待，最多 30 秒。否则使用指数退避。"""
        if retry_after:
            try:
                time.sleep(min(30.0, max(0.0, float(retry_after))))
                return
            except (TypeError, ValueError):
                pass
        time.sleep(min(8.0, 0.8 * (2**attempt)))

    def _throttle(self) -> None:
        """在同一客户端的请求线程之间共享最小请求间隔。"""
        if self._throttle_interval <= 0:
            return
        with self._throttle_lock:
            # Windows 上部分 Python 版本的 monotonic 分辨率约为 16 ms，可能低估等待时间。
            elapsed = time.perf_counter() - self._last_request_at
            if elapsed < self._throttle_interval:
                time.sleep(self._throttle_interval - elapsed)
            self._last_request_at = time.perf_counter()

    def _resolve_api_base(self) -> str:
        """缓存可用的接口前缀，避免每次翻页都请求 getCDNPath。"""
        if self._api_base:
            return self._api_base

        candidates = list(self.API_BASES)
        last_error: Exception | None = None
        for base in candidates:
            try:
                self._request(f"{base}/getCDNPath", timeout=10)
                self._api_base = base
                return base
            except XdaoError as exc:
                last_error = exc
        self._api_base = None
        raise XdaoError(f"无法连接 X 岛接口：{last_error}")

    def _api_get_json(self, path: str, params: dict) -> dict | list:
        """请求接口并解析 JSON。请求或解析失败后重新探测可用前缀。"""
        last_error: Exception | None = None
        for attempt in range(len(self.API_BASES)):
            base = self._resolve_api_base()
            query = urllib.parse.urlencode(params)
            try:
                raw = self._request(f"{base}/{path}?{query}")
                return json.loads(raw.decode("utf-8"))
            except XdaoError as exc:
                last_error = exc
            except (UnicodeDecodeError, json.JSONDecodeError):
                # 接口出错时可能返回 HTML 页面。
                last_error = XdaoError(f"接口返回了非 JSON 内容：{base}/{path}")
            if self._api_base == base:
                self._api_base = None
            if attempt == len(self.API_BASES) - 1:
                break
        raise last_error if isinstance(last_error, XdaoError) else XdaoError(str(last_error))

    def update_cdn_path(self) -> str:
        data = self._api_get_json("getCDNPath", {})
        if isinstance(data, list) and data:
            self.cdn_path = data[0].get("url", self.cdn_path)
        return self.cdn_path

    def image_url(self, img: str, ext: str, thumb: bool = False) -> str:
        prefix = self.cdn_path
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        kind = "thumb" if thumb else "image"
        return f"{prefix}{kind}/{img}{ext}"

    def set_userhash(self, userhash: str) -> None:
        """替换主站和 API 的 userhash，避免同一请求同时携带新旧值。"""
        from http.cookiejar import Cookie

        value = userhash.strip()
        self._drop_cookies_named("userhash")
        # CookieJar 会同时匹配带点和不带点的域名，每个站点只登记一次。
        for domain in (".nmbxd1.com", ".api.nmb.best"):
            cookie = Cookie(
                version=0,
                name="userhash",
                value=value,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=True,
                domain_initial_dot=domain.startswith("."),
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
            self._jar.set_cookie(cookie)

    def import_userhash(self, userhash: str) -> str:
        """设置并返回去除首尾空白的 userhash。由调用方决定是否保存到配置。"""
        value = (userhash or "").strip()
        self.set_userhash(value)
        return value

    def _drop_cookies_named(self, name: str) -> None:
        """清除所有域名和路径下的同名 Cookie。"""
        for cookie in list(self._jar):
            if cookie.name == name:
                try:
                    self._jar.clear(cookie.domain, cookie.path, cookie.name)
                except KeyError:  # pragma: no cover - 已清除
                    pass

    def import_cookies(self, cookies: Iterable[dict]) -> int:
        """导入浏览器 Cookie 并返回写入条数。仅有账号会话时需另行调用 apply_cookie。

        接受 CDP Network.getCookies 返回的字典，读取 name、value、domain、path、
        secure 和 expires。跳过名称或值为空的记录。每个名称只清除一次旧值，
        以保留本批次不同域名和路径下的同名 Cookie。
        """
        from http.cookiejar import Cookie

        count = 0
        swept: set[str] = set()
        for item in cookies or ():
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "")
            if not name or not value:
                continue
            if name not in swept:
                swept.add(name)
                self._drop_cookies_named(name)
            domain = str(item.get("domain") or "").strip() or ".nmbxd1.com"
            path = str(item.get("path") or "").strip() or "/"
            expires: int | None = None
            try:
                raw_expires = float(item.get("expires"))  # CDP 以秒计，会话 Cookie 为 -1。
            except (TypeError, ValueError):
                raw_expires = 0.0
            if raw_expires > 0:
                expires = int(raw_expires)
            self._jar.set_cookie(
                Cookie(
                    version=0,
                    name=name,
                    value=value,
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=True,
                    domain_initial_dot=domain.startswith("."),
                    path=path,
                    path_specified=True,
                    secure=bool(item.get("secure")),
                    expires=expires,
                    discard=expires is None,
                    comment=None,
                    comment_url=None,
                    rest={},
                    rfc2109=False,
                )
            )
            count += 1
        return count

    def fetch_login_form(self) -> LoginForm:
        login_url = f"{self.SITE}/Member/User/Index/login.html"
        raw, login_url = self._request_following_jumps(login_url)
        html = raw.decode("utf-8", "replace")

        import re

        hash_match = re.search(r'name="__hash__"[^>]*value="([^"]*)"', html)
        hash_value = hash_match.group(1) if hash_match else ""
        if not hash_value:
            # 部分模板把 CSRF 值放在 <meta name="__hash__"> 里。
            meta_match = re.search(r'name="__hash__"[^>]*content="([^"]+)"', html)
            if meta_match:
                hash_value = meta_match.group(1)
        captcha_raw = self._request(f"{self.SITE}/Member/User/Index/verify.html")
        captcha_bytes = _decode_response_body(
            captcha_raw, self._last_response_headers.get("content-type", "")
        )
        return LoginForm(captcha_bytes=captcha_bytes, hash_value=hash_value, login_url=login_url)

    def login(self, email: str, password: str, verify: str, hash_value: str = "") -> str:
        """提交登录，成功后返回 userhash。"""
        login_url = f"{self.SITE}/Member/User/Index/login.html"
        payload = urllib.parse.urlencode(
            {
                "email": email,
                "password": password,
                "verify": verify,
                "__hash__": hash_value,
            }
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": login_url,
        }
        raw = self._request(login_url, data=payload, headers=headers, timeout=15)
        text = raw.decode("utf-8", "replace")

        import re
        import html as _html

        plain = _html.unescape(re.sub(r"<[^>]+>", " ", text))
        plain = " ".join(plain.split())

        if "验证码" in plain and ("错" in plain or "不正确" in plain):
            raise LoginError("验证码错误，请点击验证码图片刷新后重试。")
        if "密码" in plain and ("错" in plain or "不正确" in plain):
            raise LoginError("密码错误，请重新输入。")
        if ("账号" in plain or "用户" in plain) and ("错" in plain or "不存在" in plain or "失败" in plain):
            raise LoginError("账号不存在或登录失败。")

        # 登录失败时，跳转提示可能不含账号、密码或验证码等关键词。
        jump_message = self.jump_page_message(text)
        jump_target = self.jump_page_url(text)
        if jump_message and "login" in jump_target:
            raise LoginError(
                f"登录没有通过，X 岛返回：{jump_message}（已回到登录页）。"
                "常见原因是账号或密码不对，也可能是验证码过期——请刷新验证码后重试。"
            )

        try:
            return self.apply_cookie()
        except XdaoError as exc:
            raise LoginError(str(exc)) from exc

    def apply_cookie(self) -> str:
        """应用列表中的第一块饼干并返回 userhash。

        账号登录仅建立用户系统会话（memberUserspapapa）。主站使用的 userhash
        需在应用饼干后从导出页或主站 Cookie 读取。
        """
        index_url = f"{self.SITE}/Member/User/Cookie/index.html"
        html, final_url = self._request_following_jumps(index_url)
        html = html.decode("utf-8", "replace")

        import re

        # 优先从切换或导出链接提取 ID。
        ids = re.findall(r"Cookie/(?:switchTo|export)/id/([^/\s\"'<]+)", html)
        if not ids:
            # 部分模板只在第二列显示 ID。
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.S)
            for row in rows:
                cells = re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)
                if len(cells) >= 2:
                    candidate = re.sub(r"<[^>]+>", "", cells[1]).strip()
                    if candidate:
                        ids.append(candidate)
        if not ids:
            # 登录页或权限提示页也没有饼干记录，需与空列表区分。
            if "login" in final_url:
                message = self.jump_page_message(html)
                detail = f"X 岛返回：{message}。" if message else "X 岛把请求弹回了登录页。"
                raise LoginError(
                    f"登录后没能进入用户系统（{detail}）"
                    "请重新登录：确认密码正确、验证码是刚刷新出来的那一张。"
                )
            message = self.jump_page_message(html)
            if message:
                raise LoginError(
                    f"登录后没能读取饼干列表（X 岛返回：{message}）。"
                    "请确认该账号能打开用户系统的「饼干」页。"
                )
            raise XdaoError(
                "已登录，但这个账号的饼干列表是空的。请先在浏览器里打开 X 岛用户系统 "
                "→「饼干」→ 领取并应用一块饼干，再回到程序重新登录；"
                "也可以直接用登录窗口里的「用浏览器登录」。"
            )

        cookie_id = ids[0]
        # 列表链接可能已带 .htm 或 .html，拼接地址前先去掉后缀。
        cookie_id = re.sub(r"\.html?$", "", cookie_id, flags=re.IGNORECASE)
        self._request_following_jumps(
            f"{self.SITE}/Member/User/Cookie/switchTo/id/{cookie_id}.html"
        )

        export_html = self._request(
            f"{self.SITE}/Member/User/Cookie/export/id/{cookie_id}.html"
        ).decode("utf-8", "replace")
        userhash = self._extract_userhash_from_export(export_html)
        if not userhash:
            # 切换饼干后，主站可能已经设置了 userhash Cookie。
            for cookie in self._jar:
                if cookie.name == "userhash" and cookie.value:
                    userhash = cookie.value
                    break
        if not userhash:
            raise XdaoError(
                "应用饼干成功，但没能从这个账号里读到 userhash。"
                "可以点登录窗口的「用浏览器登录」让它自己取一次，"
                "或把浏览器里的 cookie 整段粘贴到「直接粘贴饼干登录」里。"
            )
        self.set_userhash(userhash)
        return userhash

    @staticmethod
    def _extract_userhash_from_export(text: str) -> str | None:
        import json
        import re

        try:
            data = json.loads(text)
            cookie = data.get("cookie") if isinstance(data, dict) else None
            if cookie:
                return cookie
        except Exception:
            pass
        match = re.search(r"userhash=([^;\"'\s]+)", text)
        if match:
            return match.group(1)
        match = re.search(r"\"cookie\"\s*:\s*\"([^\"]+)\"", text)
        if match:
            return match.group(1)
        return None

    def fetch_thread_page(self, thread_id: int, page: int = 1) -> dict:
        payload = self._api_get_json("thread", {"id": thread_id, "page": page})
        self.last_page_count = self._extract_page_count(payload)
        self.last_page_index = page
        return payload

    @staticmethod
    def _extract_page_count(payload) -> int:
        """优先读取接口的总页数，缺失时按每页 19 条回复估算，至少返回 1。"""
        if not isinstance(payload, dict):
            return 1
        for key in ("PageCount", "page_count", "TotalPage", "total_page", "pages"):
            try:
                value = int(payload.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return max(1, reply_count(payload) // 19 + 1)

    def parse_thread_page(self, payload: dict, page: int | None = None) -> dict:
        """解析一页主帖和回复。page 默认取最近一次请求的页号，读取缓存时需显式传入。"""
        current_page = int(page or self.last_page_index or 1)
        replies = payload.get("Replies") or []
        po_hash = payload.get("user_hash")
        posts: list[Post] = []

        main = Post(
            id=int(payload.get("id") or 0),
            user_hash=payload.get("user_hash") or "",
            name=payload.get("name") or "无名氏",
            title=payload.get("title") or "无标题",
            content=payload.get("content") or "",
            now=payload.get("now") or "",
            img=payload.get("img") or "",
            ext=payload.get("ext") or "",
            admin=int(payload.get("admin") or 0),
            sage=int(payload.get("sage") or 0),
            is_po=True,
            page=current_page,
        )
        posts.append(main)

        for item in replies:
            # 排除系统提示帖。
            if str(item.get("id")) == "9999999" or item.get("user_hash") == "Tips":
                continue
            posts.append(
                Post(
                    id=int(item.get("id") or 0),
                    user_hash=item.get("user_hash") or "",
                    name=item.get("name") or "无名氏",
                    title=item.get("title") or "",
                    content=item.get("content") or "",
                    now=item.get("now") or "",
                    img=item.get("img") or "",
                    ext=item.get("ext") or "",
                    admin=int(item.get("admin") or 0),
                    sage=int(item.get("sage") or 0),
                    is_po=False,
                    page=current_page,
                )
            )
        return {
            "id": int(payload.get("id") or 0),
            "fid": payload.get("fid"),
            "ReplyCount": payload.get("ReplyCount"),
            "title": main.title,
            "po_hash": po_hash,
            "posts": posts,
            "has_more": len(replies) > 0,
        }

    def download_image(self, url: str, use_cache: bool = True) -> bytes:
        """返回图片字节。启用缓存时优先读取 image_cache_dir 下按 URL 的 SHA-1 命名的文件。"""
        path = self._cache_path(url) if use_cache else None
        if path is not None and path.exists():
            try:
                return path.read_bytes()
            except OSError:
                pass  # 缓存无法读取时重新下载。

        request_options = {
            "timeout": max(30.0, self.timeout),
            "max_bytes": MAX_IMAGE_BYTES,
        }
        from .sites import image_request_headers

        headers = image_request_headers(url)
        if headers:
            request_options["headers"] = headers
        data = self._request(url, **request_options)

        if path is not None:
            # 同一图片可能被多个楼层引用。各线程独立写入临时文件，完成后再替换缓存。
            tmp = path.with_suffix(path.suffix + f".{threading.get_ident()}.part")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(data)
                tmp.replace(path)
            except OSError:
                # Windows 下并发替换同一文件可能失败。只清理本线程的临时文件，仍返回下载结果。
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return data

    def _cache_path(self, url: str) -> Path | None:
        if self.image_cache_dir is None or not url or url.startswith("data:"):
            return None
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        # 后缀仅用于命名，实际图片格式由调用方按文件头判断。
        suffix = ".img"
        match = re.search(r"\.(jpg|jpeg|png|gif|webp|bmp)(?:\?|$)", url.lower())
        if match:
            suffix = "." + ("jpg" if match.group(1) == "jpeg" else match.group(1))
        return Path(self.image_cache_dir) / f"{digest[:2]}" / f"{digest}{suffix}"
