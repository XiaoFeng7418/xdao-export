"""供浏览器登录和 PDF 渲染共用的 Chrome DevTools Protocol 客户端。

使用标准库实现 WebSocket 握手、帧编解码和会话管理。站点配置由调用方提供。
"""

from __future__ import annotations

import base64
import errno
import hashlib
import itertools
import json
import queue
import secrets
import socket
import struct
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

# 调试端口可能先于目标页面就绪，此时列表中可能只有空白页。
_SITE_WAIT = 8.0
_POLL_INTERVAL = 0.2

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA


class CdpError(Exception):
    """调试接口通信异常。"""


# 兼容早期 browser_login 模块的异常名称。
BrowserLoginError = CdpError


@dataclass(frozen=True)
class Frame:
    """一个 WebSocket 帧。"""

    fin: bool
    opcode: int
    payload: bytes


# ---------------------------------------------------------------- 帧

def _accept_key(key: str) -> str:
    """计算握手响应的 Sec-WebSocket-Accept 值（RFC 6455）。"""
    digest = hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _split_ws_url(ws_url: str) -> tuple[str, int, str]:
    """解析 WebSocket 地址，返回主机、端口和路径。"""
    parts = urllib.parse.urlsplit(ws_url)
    if parts.scheme != "ws" or not parts.hostname:
        raise CdpError(f"调试地址不是合法的 WebSocket 地址：{ws_url}")
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return parts.hostname, parts.port or 80, path


def build_frame(
    payload: bytes,
    opcode: int = OPCODE_TEXT,
    mask: bytes | None = None,
    fin: bool = True,
) -> bytes:
    """构造带掩码的 WebSocket 客户端帧。测试可指定固定掩码。"""
    if mask is None:
        mask = secrets.token_bytes(4)
    if len(mask) != 4:
        raise CdpError("WebSocket 掩码必须是 4 字节。")
    header = bytearray([(0x80 if fin else 0x00) | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 1 << 16:
        header.append(0x80 | 126)
        header += struct.pack(">H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", length)
    header += mask
    return bytes(header) + bytes(
        byte ^ mask[index % 4] for index, byte in enumerate(payload)
    )


def read_frame(read_exact: Callable[[int], bytes]) -> Frame:
    """读取并解析一帧。read_exact 必须返回指定长度的数据或抛出异常。"""
    first, second = read_exact(2)
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    if length == 126:
        (length,) = struct.unpack(">H", read_exact(2))
    elif length == 127:
        (length,) = struct.unpack(">Q", read_exact(8))
    mask = read_exact(4) if masked else b""
    payload = read_exact(length) if length else b""
    if masked:
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return Frame(fin=fin, opcode=opcode, payload=payload)


class _FrameReader:
    """从字节流读取帧，优先消费握手阶段已读入的剩余数据。"""

    def __init__(self, sock: socket.socket, initial: bytes = b"") -> None:
        self._sock = sock
        self._buffer = bytearray(initial)

    def read_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise CdpError("调试连接被浏览器关闭了。")
            self._buffer += chunk
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    def read_frame(self) -> Frame:
        return read_frame(self.read_exact)


# ---------------------------------------------------------------- HTTP 与握手

def _http_json_once(url: str, timeout: float = 5.0) -> object:
    """请求一次调试接口并解析 JSON，重试策略由调用方决定。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:
        raise CdpError(f"读取浏览器的调试接口失败：{exc}") from exc


#: 端口文件可能早于调试服务就绪，预留连接重试时间（秒）。
_DEVTOOLS_READ_BUDGET = 8.0
_DEVTOOLS_RETRY_WAIT = 0.1

#: 可重试的连接错误。
_RETRY_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, name, None)
        for name in ("ECONNREFUSED", "ECONNRESET", "ETIMEDOUT", "ENETUNREACH", "EHOSTUNREACH")
    )
    if code is not None
)


def _retryable_read_failure(exc: BaseException) -> bool:
    """沿异常链检查可重试的连接错误，兼容仅在消息中标明超时的异常。"""
    win_codes = {10060, 10061, 10065, 10054}
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "winerror", None) in win_codes:
            return True
        if getattr(current, "errno", None) in _RETRY_ERRNOS:
            return True
        if isinstance(current, TimeoutError):
            return True
        text = str(current).lower()
        if "timed out" in text:
            return True
        pending.extend((current.__cause__, current.__context__))
    return False


def _http_json(
    url: str,
    timeout: float = 5.0,
    *,
    hint: Callable[[], str] | None = None,
    budget: float = _DEVTOOLS_READ_BUDGET,
) -> object:
    """在给定时间内重试临时连接错误，逐步延长间隔。

    timeout 限制单次请求，budget 限制后续重试。hint 返回失败原因时立即停止。
    """
    deadline = time.monotonic() + max(0.0, budget)
    wait = _DEVTOOLS_RETRY_WAIT
    while True:
        try:
            return _http_json_once(url, timeout)
        except CdpError as exc:
            if not _retryable_read_failure(exc):
                raise
            if hint is not None:
                reason = hint()
                if reason:
                    raise CdpError(reason) from exc
            if time.monotonic() + wait > deadline:
                raise
            time.sleep(wait)
            wait = min(wait * 1.5, 0.5)


# 保留原有私有名称供旧代码使用。
http_json = _http_json


def _ws_handshake(sock: socket.socket, ws_url: str, timeout: float = 10.0) -> bytes:
    """完成 WebSocket 握手，返回响应头之后可能已读入的帧数据。"""
    host, port, path = _split_ws_url(ws_url)
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.settimeout(timeout)
    sock.sendall(request.encode("ascii"))

    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = sock.recv(4096)
        if not chunk:
            raise CdpError("和浏览器建立调试连接时被对方关闭了。")
        buffer += chunk
    head, _, leftover = buffer.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    if "101" not in lines[0]:
        raise CdpError(f"调试地址拒绝了 WebSocket 升级：{lines[0].strip()}")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        fields[name.strip().lower()] = value.strip()
    if fields.get("sec-websocket-accept") != _accept_key(key):
        raise CdpError("调试地址的 WebSocket 应答校验失败，可能不是 CDP 端口。")
    return leftover


# ---------------------------------------------------------------- 选页面标签

def _context_ids_of(raw: object) -> list[str]:
    """提取有效的浏览器上下文标识。"""
    if not isinstance(raw, list):
        return []
    return [item for item in (str(value) for value in raw) if item]


def _context_ids_of_targets(raw: object) -> list[str]:
    """提取目标列表中的上下文标识，跳过缺失或无效的条目。"""
    if not isinstance(raw, list):
        return []
    ids: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        context = str(item.get("browserContextId") or "")
        if context:
            ids.append(context)
    return ids


def pick_page(pages: list[dict]) -> dict:
    """优先选择普通页面，只有内部页面或空白页时返回首项。"""
    for page in pages:
        if not page.get("url", "").startswith(
            ("edge://", "chrome://", "devtools://", "about:blank")
        ):
            return page
    if pages:
        return pages[0]
    raise CdpError("浏览器里没有可用的页面标签。")


def pick_site_page(pages: list[dict], url_prefixes: list[str] | None = None) -> dict | None:
    """优先选择地址前缀匹配的页面，其次选择普通页面，均无匹配时返回 None。"""
    prefixes = [prefix for prefix in (url_prefixes or []) if prefix]
    for page in pages:
        url = str(page.get("url", ""))
        if any(url.startswith(prefix) for prefix in prefixes):
            return page
    for page in pages:
        url = str(page.get("url", ""))
        if url.startswith(("edge://", "chrome://", "devtools://")):
            continue
        if url in ("", "about:blank"):
            continue
        return page
    return None


def _describe_exception(details: object) -> str:
    """从 Runtime.evaluate 的异常详情中提取错误说明。"""
    if not isinstance(details, dict):
        return str(details)
    exception = details.get("exception")
    if isinstance(exception, dict):
        for key in ("description", "value"):
            text = exception.get(key)
            if text:
                return str(text)
    return str(details.get("text") or details)


class CDPSession:
    """管理单个 CDP 会话。读取线程按消息编号分发响应，调用方通过 call 等待对应结果。"""

    def __init__(
        self,
        ws_url: str,
        timeout: float = 15.0,
        site_urls: list[str] | None = None,
        http_json: Callable[..., object] | None = None,
        failure_hint: Callable[[], str] | None = None,
        browser_level: bool = False,
    ) -> None:
        self._ws_url = ws_url
        self._timeout = timeout
        # 上下文查询需要浏览器端点，页面操作默认使用页面端点。
        self._browser_level = bool(browser_level)
        # 站点地址前缀可选，PDF 渲染使用本地页面。
        self._site_urls = [url for url in (site_urls or []) if url]
        # 调用方可替换页面列表的读取函数。
        self._http_json = http_json or _http_json
        # 浏览器提前退出时，调用方可提供原因并终止重试。
        self._failure_hint = failure_hint
        self._sock: socket.socket | None = None
        self._frames: _FrameReader | None = None
        self._reader: threading.Thread | None = None
        self._waiters: dict[int, queue.Queue[dict | None]] = {}
        self._ids = itertools.count(1)
        self._state_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._failure = ""

    # ---------- 连接管理 ----------

    def page_ws_url(self) -> str:
        """从当前页面列表选择调试地址，不等待新标签出现。"""
        pages = self._page_targets()
        if not pages:
            raise CdpError("浏览器里没有可用的页面标签，读不到登录状态。")
        return str(self._pick(pages)["webSocketDebuggerUrl"])

    def _pick(self, pages: list[dict]) -> dict:
        site = pick_site_page(pages, self._site_urls)
        return site if site is not None else pick_page(pages)

    def _page_targets(self) -> list[dict]:
        """返回当前可连接的页面标签，允许调用方提供调试接口的读取函数。"""
        reader: Callable[..., object] = self._http_json
        try:
            if self._failure_hint is not None:
                targets = reader(self._list_url(), self._timeout, hint=self._failure_hint)
            else:
                targets = reader(self._list_url(), self._timeout)
        except TypeError:
            # 兼容不接受 hint 参数的读取函数。
            targets = reader(self._list_url(), self._timeout)
        return [
            target
            for target in (targets if isinstance(targets, list) else [])
            if isinstance(target, dict)
            and target.get("type") == "page"
            and target.get("webSocketDebuggerUrl")
        ]

    def list_page_targets(self) -> list[dict]:
        """列出当前可连接的页面标签，供诊断使用。"""
        return self._page_targets()

    def _resolve_page_url(self) -> str:
        """等待可用页面出现。超时时返回先前记录的备用地址，无可用页面时抛出异常。"""
        deadline = time.monotonic() + min(_SITE_WAIT, self._timeout)
        fallback: str | None = None
        while True:
            pages = self._page_targets()
            if pages:
                site = pick_site_page(pages, self._site_urls)
                if site is not None:
                    return str(site["webSocketDebuggerUrl"])
                if fallback is None:
                    fallback = str(pick_page(pages)["webSocketDebuggerUrl"])
            if time.monotonic() >= deadline:
                if fallback is not None:
                    return fallback
                raise CdpError("浏览器里没有可用的页面标签，读不到登录状态。")
            time.sleep(_POLL_INTERVAL)

    def _list_url(self) -> str:
        """将初始地址转换为页面列表接口的 HTTP 地址。"""
        parts = urllib.parse.urlsplit(self._ws_url)
        if parts.scheme in ("http", "https"):
            if not parts.hostname:
                raise CdpError(f"调试接口地址不合法：{self._ws_url}")
            path = parts.path if parts.path not in ("", "/") else "/json/list"
            return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))
        host, port, _ = _split_ws_url(self._ws_url)
        return f"http://{host}:{port}/json/list"

    def connect(self) -> None:
        """连接调试接口并启动读取线程。

        默认使用页面端点，收到浏览器端点或 HTTP 地址时先解析页面地址。
        浏览器级会话直接使用指定的 WebSocket 地址。
        """
        if self._sock is not None:
            return
        url = self._ws_url
        if self._browser_level:
            # 上下文查询必须保留浏览器端点。
            self._attach(url)
            return
        if urllib.parse.urlsplit(url).scheme != "ws":
            url = self._resolve_page_url()
        elif _split_ws_url(url)[2].startswith("/devtools/browser"):
            url = self._resolve_page_url()
        self._attach(url)

    def _attach(self, url: str) -> None:
        """连接指定的 WebSocket 端点并初始化读取线程。"""
        host, port, _ = _split_ws_url(url)
        try:
            sock = socket.create_connection((host, port), timeout=self._timeout)
        except OSError as exc:
            raise CdpError(f"连不上浏览器的调试端口（{host}:{port}）：{exc}") from exc
        try:
            leftover = _ws_handshake(sock, url, self._timeout)
        except OSError as exc:
            sock.close()
            raise CdpError(f"和浏览器的调试连接握手失败：{exc}") from exc
        except CdpError:
            sock.close()
            raise
        # 空闲等待不限时，由 close 中断阻塞读取。
        sock.settimeout(None)
        # 切换页面或重新连接后清除上次连接的错误。
        with self._state_lock:
            self._failure = ""
        self._sock = sock
        self._ws_url = url
        self._frames = _FrameReader(sock, leftover)
        self._reader = threading.Thread(target=self._read_loop, name="cdp-reader", daemon=True)
        self._reader.start()

    def retarget(self) -> bool:
        """必要时重新连接页面，返回是否已建立新连接。

        保持有效的站内页面连接。当前为登录页时，优先切换至已打开的其他站内页面。
        仅在旧连接失效时允许选择普通页面作为备用。浏览器级会话不切换页面。
        """
        if self._browser_level:
            return False
        pages = self._page_targets()
        if not pages:
            raise CdpError("浏览器里没有可用的页面标签，读不到登录状态。")
        # 此处严格按前缀匹配，防止普通页面被误判为站内页面。
        prefixes = tuple(self._site_urls or ())
        site_pages = [
            page for page in pages if str(page.get("url", "")).startswith(prefixes)
        ]
        alive = self._sock is not None and not self._failure
        current_page = next(
            (
                page
                for page in site_pages
                if str(page.get("webSocketDebuggerUrl")) == str(self._ws_url)
            ),
            None,
        ) if alive else None
        # 同一站点有多个页面时优先选择非登录页。
        prefer = [
            page
            for page in site_pages
            if "login" not in str(page.get("url", "")).lower()
        ]
        if current_page is not None and (
            "login" not in str(current_page.get("url", "")).lower() or not prefer
        ):
            return False
        site = (prefer or site_pages)[0] if (prefer or site_pages) else None
        candidate = str((site if site is not None else pick_page(pages))["webSocketDebuggerUrl"])
        if alive and (candidate == self._ws_url or site is None):
            return False
        self.close()
        self._attach(candidate)
        return True

    def close(self) -> None:
        """释放连接资源，忽略关闭错误。"""
        self._fail("调试连接已关闭。")
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                with self._send_lock:
                    sock.sendall(build_frame(b"", OPCODE_CLOSE))
            except (OSError, CdpError):
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        reader, self._reader = self._reader, None
        if reader is not None and reader.is_alive():
            reader.join(timeout=2.0)

    def __enter__(self) -> "CDPSession":
        """进入上下文时建立连接。"""
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        self.close()
        return False

    # ---------- 收帧 ----------

    def _fail(self, reason: str) -> None:
        """记录连接失败原因，向所有等待响应的调用方发送结束标记。"""
        with self._state_lock:
            self._failure = reason
            waiters = list(self._waiters.values())
            self._waiters.clear()
        for waiter in waiters:
            waiter.put(None)

    def _read_loop(self) -> None:
        message: bytearray | None = None
        try:
            while True:
                frame = self._must_read_frame()
                if frame.opcode == OPCODE_CLOSE:
                    raise CdpError("浏览器关闭了调试连接。")
                if frame.opcode == OPCODE_PING:
                    self._send(build_frame(frame.payload, OPCODE_PONG))
                    continue
                if frame.opcode == OPCODE_PONG:
                    continue
                if frame.opcode in (OPCODE_TEXT, OPCODE_BINARY):
                    message = bytearray(frame.payload)
                elif frame.opcode == OPCODE_CONTINUATION:
                    if message is None:
                        continue  # 缺少起始帧，忽略该分片。
                    message += frame.payload
                else:
                    continue
                if frame.fin and message is not None:
                    self._dispatch(bytes(message))
                    message = None
        except (OSError, CdpError) as exc:
            self._fail(str(exc) or "调试连接中断了。")
        except Exception as exc:  # noqa: BLE001  读取线程需通知所有等待方
            self._fail(f"读取调试连接时出错：{exc}")

    def _must_read_frame(self) -> Frame:
        frames = self._frames
        if frames is None:
            raise CdpError("调试连接还没建立。")
        return frames.read_frame()

    def _dispatch(self, data: bytes) -> None:
        """按消息编号分发响应，忽略无编号的事件通知。"""
        try:
            message = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        message_id = message.get("id")
        if not isinstance(message_id, int):
            return
        with self._state_lock:
            waiter = self._waiters.pop(message_id, None)
        if waiter is not None:
            waiter.put(message)

    def _send(self, raw: bytes) -> None:
        sock = self._sock
        if sock is None:
            raise CdpError("调试连接还没建立，发不出命令。")
        with self._send_lock:
            try:
                sock.sendall(raw)
            except OSError as exc:
                raise CdpError(f"向浏览器发送命令失败：{exc}") from exc

    # ---------- 命令 ----------

    def call(
        self, method: str, params: dict | None = None, timeout: float = 15.0
    ) -> dict:
        """发送 CDP 命令并等待响应，返回 result 字典。超时仅适用于当前调用。"""
        self.connect()
        if self._failure:
            raise CdpError(self._failure)
        waiter: queue.Queue[dict | None] = queue.Queue(maxsize=1)
        with self._state_lock:
            message_id = next(self._ids)
            self._waiters[message_id] = waiter
        payload: dict = {"id": message_id, "method": method}
        if params:
            payload["params"] = params
        try:
            self._send(build_frame(json.dumps(payload).encode("utf-8")))
        except BaseException:
            with self._state_lock:
                self._waiters.pop(message_id, None)
            raise
        try:
            response = waiter.get(timeout=timeout)
        except queue.Empty:
            with self._state_lock:
                self._waiters.pop(message_id, None)
            raise CdpError(f"等浏览器返回 {method} 超时（{timeout:g} 秒）。") from None
        if response is None:
            raise CdpError(self._failure or "调试连接已断开。")
        error = response.get("error")
        if error:
            detail = error.get("message") if isinstance(error, dict) else error
            raise CdpError(f"浏览器拒绝了 {method}：{detail}")
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    def read_cookies(self, urls: list[str] | None = None) -> list[dict]:
        """读取适用于指定地址的 Cookie，不切换或刷新当前页面。"""
        targets = urls if urls else (self._site_urls[:1] or ["about:blank"])
        result = self.call("Network.getCookies", {"urls": targets})
        cookies = result.get("cookies")
        if not isinstance(cookies, list):
            return []
        return [cookie for cookie in cookies if isinstance(cookie, dict)]

    def browser_context_ids(self) -> list[str]:
        """合并两种查询返回的上下文标识，按首次出现顺序去重。

        任一查询成功即可使用其结果，二者均失败时抛出首个异常。
        """
        ids: list[str] = []
        first_error: BaseException | None = None
        worked = False
        try:
            result = self.call("Target.getBrowserContexts", {})
            worked = True
        except Exception as exc:  # noqa: BLE001  继续查询目标列表
            result = {}
            first_error = exc
        ids.extend(_context_ids_of(result.get("browserContextIds")))
        try:
            targets = self.call("Target.getTargets", {})
            worked = True
        except Exception as exc:  # noqa: BLE001  两次查询均失败时抛出首个异常
            targets = {}
            if first_error is None:
                first_error = exc
        ids.extend(_context_ids_of_targets(targets.get("targetInfos")))
        if not worked and first_error is not None:
            raise first_error
        seen: set[str] = set()
        unique: list[str] = []
        for item in ids:
            if item in seen:
                continue
            seen.add(item)
            unique.append(item)
        return unique

    def read_storage_cookies(self, browser_context_id: str = "") -> list[dict]:
        """读取指定上下文的存储记录。省略上下文标识时使用默认上下文。"""
        params: dict[str, object] = {}
        if browser_context_id:
            params["browserContextId"] = browser_context_id
        result = self.call("Storage.getCookies", params)
        cookies = result.get("cookies")
        if not isinstance(cookies, list):
            return []
        return [cookie for cookie in cookies if isinstance(cookie, dict)]

    def read_all_cookies(self) -> list[dict]:
        """合并两种接口返回的 Cookie 列表，兼容不同 Chromium 版本。

        去重时保留分区键，避免合并不同分区的同名记录。仅在两个接口均失败时抛出异常。
        """
        merged: list[dict] = []
        seen: set[tuple[str, str, str, str]] = set()
        first_error: Exception | None = None
        succeeded = False
        for method in ("Network.getAllCookies", "Storage.getCookies"):
            try:
                if method == "Storage.getCookies":
                    found = self.read_storage_cookies()
                else:
                    result = self.call(method)
                    cookies = result.get("cookies")
                    found = (
                        [cookie for cookie in cookies if isinstance(cookie, dict)]
                        if isinstance(cookies, list)
                        else []
                    )
                succeeded = True
            except Exception as exc:  # noqa: BLE001  保留另一接口的可用结果
                if first_error is None:
                    first_error = exc
                continue
            for cookie in found:
                key = (
                    str(cookie.get("name")),
                    str(cookie.get("domain")),
                    str(cookie.get("path")),
                    json.dumps(cookie.get("partitionKey") or "", sort_keys=True),
                )
                if key in seen:
                    continue
                seen.add(key)
                merged.append(cookie)
        if not succeeded and first_error is not None:
            raise first_error
        return merged

    def evaluate(self, expression: str, await_promise: bool = False) -> str:
        """在当前页面中求值并返回字符串。await_promise 为真时等待异步结果。"""
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
            },
        )
        if result.get("exceptionDetails"):
            raise CdpError(
                f"页面脚本执行出错：{_describe_exception(result['exceptionDetails'])}"
            )
        remote = result.get("result")
        value = remote.get("value") if isinstance(remote, dict) else None
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)

    def current_url(self) -> str:
        """当前页面地址，界面层用它判断用户是否还停在登录页。"""
        return self.evaluate("location.href")
