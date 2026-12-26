"""浏览器登录模块测试，默认离线运行。

使用 socket.socketpair() 模拟双向通信，独立构造和解析帧，检查握手后剩余数据的处理。
测试产物由 artifacts_dir 隔离。仅在显式设置 XDAO_BROWSER_TEST=1 且 Chrome 或 Edge
可用时，集成用例才启动浏览器。
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import errno
import hashlib
import inspect
import json
import os
import queue
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

import pytest

from xdao import browser_login as bl
from xdao import cdp as cdp

# 在自动夹具替换依赖前保存原实现，供探测逻辑的专项测试使用。
_REAL_LIVE_BROWSER_DIRS = bl.live_browser_dirs

# 握手常量独立定义，避免与实现共享相同的错误。
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# 测试工具


def _touch(root: Path, relative: str) -> Path:
    """在隔离目录创建占位文件，仅用于检查浏览器路径。"""
    path = root / Path(relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ")
    return path


def _no_browsers_env(root: Path) -> dict[str, str]:
    """显式清空安装路径，避免测试依赖本机环境。"""
    return {
        "PROGRAMFILES": str(root / "nope"),
        "PROGRAMFILES(X86)": "",
        "LOCALAPPDATA": "",
    }


@contextlib.contextmanager
def _socket_pair() -> Iterator[tuple[socket.socket, socket.socket]]:
    left, right = socket.socketpair()
    try:
        yield left, right
    finally:
        left.close()
        right.close()


def _exact_reader(sock: socket.socket) -> Callable[[int], bytes]:
    """返回从套接字读取指定字节数的函数，供帧解析器调用。"""

    def read_exact(count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = sock.recv(count - len(data))
            if not chunk:
                raise AssertionError("对端提前关闭了连接")
            data += chunk
        return data

    return read_exact


def _manual_frame(
    payload: bytes,
    mask: bytes = b"\x11\x22\x33\x44",
    opcode: int = 0x1,
    fin: bool = True,
) -> bytes:
    """独立构造测试帧。服务端发送的帧使用空掩码参数。"""
    header = bytearray([(0x80 if fin else 0x00) | opcode])
    length = len(payload)
    if length < 126:
        header.append((0x80 if mask else 0x00) | length)
    elif length < 1 << 16:
        header.append((0x80 if mask else 0x00) | 126)
        header += struct.pack(">H", length)
    else:
        header.append((0x80 if mask else 0x00) | 127)
        header += struct.pack(">Q", length)
    if mask:
        header += mask
        return bytes(header) + bytes(
            byte ^ mask[index % 4] for index, byte in enumerate(payload)
        )
    return bytes(header) + payload


def _manual_split(raw: bytes) -> tuple[bool, int, bytes, bytes]:
    """独立解析帧，返回结束标志、操作码、掩码和解码后的载荷。"""
    fin = bool(raw[0] & 0x80)
    opcode = raw[0] & 0x0F
    masked = bool(raw[1] & 0x80)
    length = raw[1] & 0x7F
    position = 2
    if length == 126:
        (length,) = struct.unpack(">H", raw[position : position + 2])
        position += 2
    elif length == 127:
        (length,) = struct.unpack(">Q", raw[position : position + 8])
        position += 8
    mask = raw[position : position + 4] if masked else b""
    position += 4 if masked else 0
    body = raw[position : position + length]
    if masked:
        body = bytes(byte ^ mask[index % 4] for index, byte in enumerate(body))
    return fin, opcode, mask, body


def _accept_key(key: str) -> str:
    digest = hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _switching_protocols(request: str, extra: bytes = b"", accept: str | None = None) -> bytes:
    """根据请求头构造 101 响应，附加数据与响应一同发送。"""
    key = _header_value(request, "sec-websocket-key")
    value = _accept_key(key) if accept is None else accept
    return (
        b"HTTP/1.1 101 Switching Protocols\r\n"
        b"Upgrade: websocket\r\n"
        b"Connection: Upgrade\r\n"
        b"Sec-WebSocket-Accept: " + value.encode("ascii") + b"\r\n\r\n" + extra
    )


def _serve_handshake(
    server: socket.socket, respond: Callable[[str], bytes]
) -> list[str]:
    """模拟服务端处理一次握手。收到的请求头由后台线程写入，读取结束后再检查。"""

    def run() -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = server.recv(4096)
            if not chunk:
                return
            data += chunk
        head, _, _ = data.partition(b"\r\n\r\n")
        request = head.decode("latin-1")
        requests.append(request)
        server.sendall(respond(request))

    requests: list[str] = []
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return requests


def _header_value(head: str, name: str) -> str:
    for line in head.split("\r\n"):
        key, _, value = line.partition(":")
        if key.strip().lower() == name.lower():
            return value.strip()
    return ""


# 浏览器查找


def test_known_paths_lists_edge_then_chrome_then_chromium_then_brave(
    artifacts_dir: Path,
) -> None:
    x86 = artifacts_dir / "x86"
    pf = artifacts_dir / "pf"
    edge = _touch(x86, r"Microsoft\Edge\Application\msedge.exe")
    chrome = _touch(pf, r"Google\Chrome\Application\chrome.exe")
    chromium = _touch(pf, r"Chromium\Application\chrome.exe")
    brave = _touch(pf, r"BraveSoftware\Brave-Browser\Application\brave.exe")
    env = {
        "PROGRAMFILES(X86)": str(x86),
        "PROGRAMFILES": str(pf),
        "LOCALAPPDATA": str(artifacts_dir / "local"),
    }
    found = bl.known_paths(env)
    assert [info.name for info in found] == ["Edge", "Chrome", "Chromium", "Brave"]
    assert [info.path for info in found] == [
        str(edge),
        str(chrome),
        str(chromium),
        str(brave),
    ]


def test_known_paths_skips_paths_that_are_not_files(artifacts_dir: Path) -> None:
    empty = artifacts_dir / "empty"
    (empty / r"Microsoft\Edge\Application").mkdir(parents=True, exist_ok=True)
    env = _no_browsers_env(artifacts_dir)
    env["PROGRAMFILES(X86)"] = str(empty)
    assert bl.known_paths(env) == []


def test_known_paths_treats_empty_env_value_as_absent(artifacts_dir: Path) -> None:
    """显式空串表示变量缺失，禁止回退到真实环境。"""
    env = {
        "PROGRAMFILES": "",
        "PROGRAMFILES(X86)": "",
        "LOCALAPPDATA": "",
    }
    assert bl.known_paths(env) == []


def test_known_paths_falls_back_to_the_real_environment(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pf = artifacts_dir / "pf"
    edge = _touch(pf, r"Microsoft\Edge\Application\msedge.exe")
    monkeypatch.setenv("PROGRAMFILES", str(pf))
    monkeypatch.setenv("PROGRAMFILES(X86)", "")
    monkeypatch.setenv("LOCALAPPDATA", "")
    assert [info.path for info in bl.known_paths()] == [str(edge)]


@pytest.mark.parametrize(
    "relative,expected",
    [
        (r"Custom\msedge.exe", "Edge"),
        (r"Custom\chrome.exe", "Chrome"),
        (r"Custom\brave.exe", "Brave"),
        (r"Chromium\Application\chrome.exe", "Chromium"),
        (r"Custom\mybrowser.exe", "mybrowser"),
    ],
)
def test_find_browser_uses_the_explicit_path(
    artifacts_dir: Path, relative: str, expected: str
) -> None:
    exe = _touch(artifacts_dir, relative)
    info = bl.find_browser(explicit=str(exe), env=_no_browsers_env(artifacts_dir))
    assert info is not None
    assert (info.name, info.path) == (expected, str(exe))


def test_find_browser_falls_back_when_the_explicit_path_is_missing(
    artifacts_dir: Path,
) -> None:
    """手动指定的路径无效时恢复自动查找。"""
    pf = artifacts_dir / "pf"
    edge = _touch(pf, r"Microsoft\Edge\Application\msedge.exe")
    env = _no_browsers_env(artifacts_dir)
    env["PROGRAMFILES"] = str(pf)
    info = bl.find_browser(explicit=str(artifacts_dir / "没有这个.exe"), env=env)
    assert info is not None
    assert info.path == str(edge)


@pytest.mark.parametrize(
    "path,expected",
    [
        # 不同系统的路径分隔符不同，在 Linux 上也应正确提取 Windows 文件名。
        (r"C:\Program Files\Microsoft\Edge\Application\msedge.exe", "Edge"),
        (r"C:\Users\me\AppData\Local\Google\Chrome\Application\chrome.exe", "Chrome"),
        (r"C:\x\Chromium\Application\chrome.exe", "Chromium"),
        (r"C:\x\brave.exe", "Brave"),
        (r"C:\x\Custom\mybrowser.exe", "mybrowser"),
        ("/usr/bin/chromium-browser", "Chromium"),
        ("/usr/bin/my-browser", "my-browser"),
        ("", "Chromium"),
    ],
)
def test_guess_name_ignores_the_host_separator(path: str, expected: str) -> None:
    assert bl._guess_name(Path(path)) == expected


def test_find_browser_returns_none_when_nothing_is_installed(
    artifacts_dir: Path,
) -> None:
    assert bl.find_browser(env=_no_browsers_env(artifacts_dir)) is None


# 默认浏览器优先级


class _FakeRegistry:
    """模拟所需的 winreg 接口和注册表根键，避免依赖系统平台或更改用户默认浏览器。"""

    HKEY_CURRENT_USER = "HKCU"
    HKEY_LOCAL_MACHINE = "HKLM"

    def __init__(self, keys: dict[tuple[str, str], dict[str, object]]) -> None:
        self.keys = keys

    def OpenKey(self, hive: str, path: str):  # noqa: N802
        if (hive, path) not in self.keys:
            raise FileNotFoundError(2, "系统找不到指定的文件。", path)
        return _FakeKey(self, hive, path)

    def QueryValueEx(self, key, name: str) -> tuple[object, int]:  # noqa: N802
        values = self.keys[(key.hive, key.path)]
        if name not in values:
            raise FileNotFoundError(2, "系统找不到指定的文件。", name)
        return values[name], 1


class _FakeKey:
    def __init__(self, registry: _FakeRegistry, hive: str, path: str) -> None:
        self.registry = registry
        self.hive = hive
        self.path = path

    def __enter__(self) -> "_FakeKey":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


def _fake_registry(monkeypatch: pytest.MonkeyPatch, keys: dict) -> None:
    fake = _FakeRegistry(keys)
    monkeypatch.setattr(bl, "_REGISTRY_OPENER", lambda: fake)


@pytest.mark.parametrize(
    "command,expected",
    [
        (
            '"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe" --single-argument %1',
            "Edge",
        ),
        # 模拟 Chrome 注册表命令行。
        (
            '"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --single-argument %1',
            "Chrome",
        ),
        (r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe", "Brave"),
        # 无法识别时保留固定候选顺序。
        ('"C:\\Program Files\\Mozilla Firefox\\firefox.exe" -osint -url "%1"', ""),
        ("", ""),
    ],
)
def test_name_of_executable_only_recognises_chromium_family(
    command: str, expected: str
) -> None:
    assert bl._name_of_executable(command) == expected


def test_windows_default_exe_reads_the_user_choice_and_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_registry(
        monkeypatch,
        {
            (_FakeRegistry.HKEY_CURRENT_USER, bl._DEFAULT_BROWSER_KEY): {
                "ProgId": "ChromeHTML"
            },
            (
                _FakeRegistry.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Classes\ChromeHTML\shell\open\command",
            ): {"": '"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --single-argument %1'},
        },
    )
    assert bl._windows_default_exe() == r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    assert bl._default_browser_label() == "Chrome"


def test_windows_default_exe_ignores_a_broken_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """注册表项缺失或不可读时按未设置默认浏览器处理。"""
    _fake_registry(monkeypatch, {})
    assert bl._windows_default_exe() == ""
    assert bl._default_browser_label() == ""


def test_windows_default_exe_gives_up_when_the_prog_id_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_registry(
        monkeypatch,
        {
            (_FakeRegistry.HKEY_CURRENT_USER, bl._DEFAULT_BROWSER_KEY): {
                "ProgId": "FirefoxURL-308046B0AF4A39CB"
            }
        },
    )
    assert bl._default_browser_label() == ""


def test_find_browser_prefers_the_windows_default_browser(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """系统默认浏览器为 Chrome 时优先尝试 Chrome。"""
    pf = artifacts_dir / "pf"
    edge = _touch(pf, r"Microsoft\Edge\Application\msedge.exe")
    chrome = _touch(pf, r"Google\Chrome\Application\chrome.exe")
    env = _no_browsers_env(artifacts_dir)
    env["PROGRAMFILES"] = str(pf)
    _fake_registry(
        monkeypatch,
        {
            (_FakeRegistry.HKEY_CURRENT_USER, bl._DEFAULT_BROWSER_KEY): {
                "ProgId": "ChromeHTML"
            },
            (
                _FakeRegistry.HKEY_CURRENT_USER,
                r"SOFTWARE\Classes\ChromeHTML\shell\open\command",
            ): {"": f'"{chrome}" --single-argument %1'},
        },
    )
    assert [info.name for info in bl.ordered_browsers(env)] == ["Chrome", "Edge"]
    chosen = bl.find_browser(env=env)
    assert chosen is not None
    assert (chosen.name, chosen.path) == ("Chrome", str(chrome))
    # 未识别默认浏览器时保留 Edge 优先的顺序。
    _fake_registry(monkeypatch, {})
    assert [info.name for info in bl.ordered_browsers(env)] == ["Edge", "Chrome"]
    assert bl.find_browser(env=env).path == str(edge)  # type: ignore[union-attr]


def test_browser_candidates_puts_the_current_one_first_and_dedupes(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重试优先使用上次的浏览器，候选项去重。"""
    pf = artifacts_dir / "pf"
    edge = _touch(pf, r"Microsoft\Edge\Application\msedge.exe")
    chrome = _touch(pf, r"Google\Chrome\Application\chrome.exe")
    env = _no_browsers_env(artifacts_dir)
    env["PROGRAMFILES"] = str(pf)
    # 隔离本机默认浏览器配置，验证固定候选顺序。
    _fake_registry(monkeypatch, {})
    current = bl.BrowserInfo(name="Chrome", path=str(chrome))
    got = bl.browser_candidates(current, env=env)
    assert [info.path for info in got] == [str(chrome), str(edge)]
    # 手动路径即使不在候选表中也应排在首位。
    custom = _touch(artifacts_dir, r"Custom\msedge.exe")
    got = bl.browser_candidates(bl.BrowserInfo(name="Edge", path=str(custom)), env=env)
    assert [info.path for info in got] == [str(custom), str(edge), str(chrome)]
    assert bl.browser_candidates(None, env=env)[0].path == str(edge)


# 启动参数


def test_user_data_dir_lives_under_the_config_dir() -> None:
    assert bl.user_data_dir(Path("cfg")) == Path("cfg") / bl.USER_DATA_DIR_NAME
    assert bl.USER_DATA_DIR_NAME == "browser-profile"


def test_build_args_has_the_required_flags() -> None:
    info = bl.BrowserInfo(name="Edge", path=r"C:\somewhere\msedge.exe")
    args = bl.build_args(info, Path("profile"))
    assert args[0] == info.path
    assert "--remote-debugging-port=0" in args
    assert f"--user-data-dir={Path('profile')}" in args
    assert "--no-first-run" in args
    assert "--no-default-browser-check" in args
    assert f"--disable-features={bl._DISABLE_FEATURES}" in args
    # 独立窗口应禁用 Edge 隐式登录和云同步，避免导入 Windows 账号及自动填充数据。
    assert "--disable-sync" in args
    assert "msImplicitSignin" in " ".join(args)
    assert "Translate" in " ".join(args)
    assert args[-1] == bl.LOGIN_URL
    # 不能使用会丢弃登录状态的参数。
    for forbidden in ("headless", "guest", "incognito"):
        assert not any(forbidden in arg for arg in args), forbidden


def test_build_args_adds_proxy_only_when_asked() -> None:
    info = bl.BrowserInfo(name="Chrome", path=r"C:\somewhere\chrome.exe")
    plain = bl.build_args(info, Path("p"))
    assert not any(arg.startswith("--proxy-server") for arg in plain)
    proxied = bl.build_args(info, Path("p"), "http://127.0.0.1:7890")
    assert "--proxy-server=http://127.0.0.1:7890" in proxied
    assert proxied[-1] == bl.LOGIN_URL


def test_build_args_carries_the_frozen_launch_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证打包环境下 build_args 会采用 browser_flags 提供的启动参数。开关取值由专门测试覆盖。"""
    info = bl.BrowserInfo(name="Edge", path=r"C:\somewhere\msedge.exe")
    monkeypatch.setattr(bl, "launch_flags", lambda: ["--no-sandbox"])
    args = bl.build_args(info, Path("p"))
    assert "--no-sandbox" in args
    # 启动参数必须放在网址之前，以免被解释为网址。
    assert args.index("--no-sandbox") < args.index(bl.LOGIN_URL)
    assert args[-1] == bl.LOGIN_URL


def test_build_args_stays_clean_when_flags_are_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """源码运行时不附加打包参数或空字符串。"""
    info = bl.BrowserInfo(name="Edge", path=r"C:\somewhere\msedge.exe")
    monkeypatch.setattr(bl, "launch_flags", lambda: [])
    args = bl.build_args(info, Path("p"))
    assert "--no-sandbox" not in args
    assert args[-1] == bl.LOGIN_URL
    assert args[-2] == f"--disable-features={bl._DISABLE_FEATURES}"


# 端口文件


@pytest.mark.parametrize(
    "text",
    [
        "9222\n/devtools/browser/6f2a-1c\n",
        "  9222  \n/devtools/browser/x\n",
        "9222",
        "9222\r\n/devtools/browser/x\r\n",
    ],
)
def test_parse_devtools_port_accepts_the_first_line(text: str) -> None:
    assert bl.parse_devtools_port(text) == 9222


@pytest.mark.parametrize(
    "text",
    ["", "\n \n", "oops\n/devtools/browser/x\n", "0\n", "-1\n", "70000\n", "9222.5\n"],
)
def test_parse_devtools_port_rejects_junk(text: str) -> None:
    with pytest.raises(bl.BrowserLoginError):
        bl.parse_devtools_port(text)


# WebSocket 帧


def test_read_frame_parses_a_masked_text_frame() -> None:
    payload = "你好，X 岛".encode("utf-8")
    with _socket_pair() as (left, right):
        right.sendall(_manual_frame(payload, mask=b"\x01\x02\x03\x04"))
        frame = bl.read_frame(_exact_reader(left))
    assert frame.fin is True
    assert frame.opcode == bl.OPCODE_TEXT
    assert frame.payload == payload


def test_read_frame_parses_an_unmasked_server_frame() -> None:
    with _socket_pair() as (left, right):
        right.sendall(_manual_frame(b"pong", mask=b"", opcode=bl.OPCODE_PONG))
        frame = bl.read_frame(_exact_reader(left))
    assert (frame.opcode, frame.payload) == (bl.OPCODE_PONG, b"pong")


def test_read_frame_reassembles_a_frame_split_across_reads() -> None:
    """网络传输可能拆分帧，必须读满后再解析。"""
    payload = b"split-me"
    raw = _manual_frame(payload)
    source = iter(raw)

    def one_byte_at_a_time(count: int) -> bytes:
        return bytes(next(source) for _ in range(count))

    frame = bl.read_frame(one_byte_at_a_time)
    assert (frame.opcode, frame.payload) == (bl.OPCODE_TEXT, payload)


@pytest.mark.parametrize("size", [0, 1, 125, 126, 65535, 65536, 70000])
def test_read_frame_handles_every_length_form(size: int) -> None:
    payload = bytes(index % 251 for index in range(size))
    with _socket_pair() as (left, right):
        right.sendall(_manual_frame(payload))
        frame = bl.read_frame(_exact_reader(left))
    assert frame.payload == payload


@pytest.mark.parametrize("size", [0, 1, 125, 126, 65535, 65536, 70000])
def test_build_frame_round_trips_through_a_hand_written_parser(size: int) -> None:
    """独立解析实现发出的帧。"""
    payload = bytes(index % 251 for index in range(size))
    fin, opcode, mask, body = _manual_split(bl.build_frame(payload, mask=b"\xaa\xbb\xcc\xdd"))
    assert fin is True
    assert opcode == bl.OPCODE_TEXT
    assert mask == b"\xaa\xbb\xcc\xdd"
    assert body == payload


def test_build_frame_masks_the_payload_by_default() -> None:
    raw = bl.build_frame(b"hello")
    fin, opcode, mask, body = _manual_split(raw)
    assert (fin, opcode) == (True, bl.OPCODE_TEXT)
    assert len(mask) == 4
    assert body == b"hello"


def test_build_frame_rejects_a_bad_mask() -> None:
    with pytest.raises(bl.BrowserLoginError):
        bl.build_frame(b"hello", mask=b"\x00\x00\x00")


def test_build_frame_can_mark_a_non_final_frame() -> None:
    fin, opcode, _, _ = _manual_split(bl.build_frame(b"part", fin=False))
    assert fin is False
    assert opcode == bl.OPCODE_TEXT


# 握手


def test_accept_key_matches_the_rfc6455_example() -> None:
    assert bl._accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_ws_handshake_sends_a_valid_request_and_keeps_leftover() -> None:
    with _socket_pair() as (client, server):
        # 首帧与 101 响应合并发送，验证剩余数据被保留。握手校验值需根据客户端随机请求生成。
        requests = _serve_handshake(
            server,
            lambda request: _switching_protocols(
                request, extra=_manual_frame(b"hi", mask=b"", opcode=1)
            ),
        )
        leftover = bl._ws_handshake(client, "ws://127.0.0.1:9222/devtools/page/ABC", 5.0)
        frame = bl._FrameReader(client, leftover).read_frame()
    assert requests, "假服务端没收到握手请求"
    request_head = requests[0]
    assert request_head.startswith("GET /devtools/page/ABC HTTP/1.1")
    assert "Host: 127.0.0.1:9222" in request_head
    assert "Upgrade: websocket" in request_head
    assert "Sec-WebSocket-Version: 13" in request_head
    assert _header_value(request_head, "sec-websocket-key")
    assert (frame.opcode, frame.payload) == (bl.OPCODE_TEXT, b"hi")


def test_ws_handshake_rejects_a_non_switching_response() -> None:
    with _socket_pair() as (client, server):
        _serve_handshake(
            server, lambda request: b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"
        )
        with pytest.raises(bl.BrowserLoginError):
            bl._ws_handshake(client, "ws://127.0.0.1:9222/devtools/page/ABC", 5.0)


def test_ws_handshake_rejects_a_wrong_accept_key() -> None:
    """握手校验失败时必须终止连接。"""
    with _socket_pair() as (client, server):
        _serve_handshake(
            server,
            lambda request: _switching_protocols(request, accept="bm90LXRoZS1yaWdodC1rZXk="),
        )
        with pytest.raises(bl.BrowserLoginError):
            bl._ws_handshake(client, "ws://127.0.0.1:9222/devtools/page/ABC", 5.0)


def test_split_ws_url_rejects_a_non_websocket_address() -> None:
    with pytest.raises(bl.BrowserLoginError):
        bl._split_ws_url("http://127.0.0.1:9222/json/list")


@pytest.mark.parametrize(
    "given,expected_list_url",
    [
        ("http://127.0.0.1:9222/json/list", "http://127.0.0.1:9222/json/list"),
        ("http://127.0.0.1:9222/", "http://127.0.0.1:9222/json/list"),
        ("http://127.0.0.1:9222", "http://127.0.0.1:9222/json/list"),
        ("ws://127.0.0.1:9222/devtools/browser/abc", "http://127.0.0.1:9222/json/list"),
        ("ws://127.0.0.1:9222/devtools/page/ABC", "http://127.0.0.1:9222/json/list"),
    ],
)
def test_cdp_session_accepts_both_ws_and_http_addresses(
    monkeypatch: pytest.MonkeyPatch, given: str, expected_list_url: str
) -> None:
    """兼容界面传入的本地页面列表 HTTP 地址。"""
    seen: list[str] = []

    def fake_list(url: str, timeout: float = 5.0) -> object:
        seen.append(url)
        return [
            {"type": "browser", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/x"},
            {"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/XYZ"},
        ]

    monkeypatch.setattr(bl, "_http_json", fake_list)
    session = bl._new_session(given)
    assert session.page_ws_url() == "ws://127.0.0.1:9222/devtools/page/XYZ"
    assert seen == [expected_list_url]


def test_cdp_session_reports_a_browser_without_page_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bl, "_http_json", lambda url, timeout=5.0: [{"type": "browser"}])
    with pytest.raises(bl.BrowserLoginError):
        bl._new_session("http://127.0.0.1:9222/json/list").page_ws_url()


def test_page_ws_url_prefers_our_site_over_browser_dialogs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """浏览器内部页面可能先于登录页出现，连接时应优先选择站内页面，确保请求的同源上下文正确。"""
    monkeypatch.setattr(
        bl,
        "_http_json",
        lambda url, timeout=5.0: [
            {
                "type": "page",
                "url": "edge://sync-confirmation-dialog/",
                "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/DIALOG",
            },
            {
                "type": "page",
                "url": "about:blank",
                "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/BLANK",
            },
            {
                "type": "page",
                "url": bl.LOGIN_URL,
                "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/SITE",
            },
            {"type": "browser", "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/browser/x"},
        ],
    )
    session = bl._new_session("http://127.0.0.1:9222/json/list")
    assert session.page_ws_url().endswith("/devtools/page/SITE")


def test_page_ws_url_prefers_a_real_web_page_over_a_blank_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        bl,
        "_http_json",
        lambda url, timeout=5.0: [
            {
                "type": "page",
                "url": "about:blank",
                "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/BLANK",
            },
            {
                "type": "page",
                "url": "https://example.com/",
                "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/OTHER",
            },
        ],
    )
    session = bl._new_session("http://127.0.0.1:9222/json/list")
    assert session.page_ws_url().endswith("/devtools/page/OTHER")


def test_page_ws_url_falls_back_to_a_blank_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅有空白标签时仍返回地址，由 ensure_login_page 负责导航。"""
    monkeypatch.setattr(
        bl,
        "_http_json",
        lambda url, timeout=5.0: [
            {
                "type": "page",
                "url": "about:blank",
                "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/BLANK",
            }
        ],
    )
    session = bl._new_session("http://127.0.0.1:9222/json/list")
    assert session.page_ws_url().endswith("/devtools/page/BLANK")


def test_resolve_page_url_waits_for_the_site_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """端口文件可能先于站内标签就绪，连接时应在限定时间内等待站内页面。"""
    dialog = {
        "type": "page",
        "url": "edge://sync-confirmation-dialog/",
        "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/DIALOG",
    }
    site = {
        "type": "page",
        "url": bl.LOGIN_URL,
        "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/SITE",
    }
    rounds = [[dialog], [dialog, site]]
    reads: list[int] = []

    def fake_list(url: str, timeout: float = 5.0) -> object:
        reads.append(1)
        return rounds[min(len(reads) - 1, 1)]

    monkeypatch.setattr(bl, "_http_json", fake_list)
    session = bl._new_session("http://127.0.0.1:9222/json/list", timeout=5.0)
    assert session._resolve_page_url().endswith("/devtools/page/SITE")
    assert len(reads) == 2


def test_resolve_page_url_gives_up_and_uses_what_is_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待超时后仍应返回可用连接。"""
    monkeypatch.setattr(
        bl,
        "_http_json",
        lambda url, timeout=5.0: [
            {
                "type": "page",
                "url": "about:blank",
                "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/BLANK",
            }
        ],
    )
    session = bl._new_session("http://127.0.0.1:9222/json/list", timeout=0.3)
    assert session._resolve_page_url().endswith("/devtools/page/BLANK")


# 轮询时重新选择标签页

_STALE_TAB = {
    "type": "page",
    "url": "about:blank",
    "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/STALE",
}
_SITE_TAB = {
    "type": "page",
    "url": bl.LOGIN_URL,
    "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/SITE",
}
# 模拟登录后显示列表的第二个站内标签。
_COOKIE_TAB = {
    "type": "page",
    "url": bl.COOKIE_SITE + "/Member/User/Cookie/index.html",
    "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/COOKIE",
}


def _retarget_session(
    monkeypatch: pytest.MonkeyPatch,
    pages: list[dict],
    *,
    attached_ws: str,
    alive: bool = True,
) -> tuple[object, list[str]]:
    """返回已连接的模拟会话及后续连接地址记录。"""
    monkeypatch.setattr(bl, "_http_json", lambda url, timeout=5.0: pages)
    session = bl._new_session("http://127.0.0.1:9222/json/list")
    session._ws_url = attached_ws  # type: ignore[attr-defined]
    session._sock = object() if alive else None  # type: ignore[attr-defined]
    if not alive:
        session._failure = "调试连接已关闭。"  # type: ignore[attr-defined]
    attached: list[str] = []
    monkeypatch.setattr(session, "_attach", attached.append)
    monkeypatch.setattr(session, "close", lambda: None)
    return session, attached


def test_retarget_moves_onto_the_site_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    """原标签关闭后，应连接新开的站内标签。"""
    session, attached = _retarget_session(
        monkeypatch, [_STALE_TAB, _SITE_TAB], attached_ws=_STALE_TAB["webSocketDebuggerUrl"]
    )
    assert session.retarget() is True
    assert attached == [_SITE_TAB["webSocketDebuggerUrl"]]


def test_retarget_leaves_a_correct_attachment_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已连接目标页面时保留现有连接。"""
    session, attached = _retarget_session(
        monkeypatch, [_STALE_TAB, _SITE_TAB], attached_ws=_SITE_TAB["webSocketDebuggerUrl"]
    )
    assert session.retarget() is False
    assert attached == []


def test_retarget_does_not_chase_the_user_off_their_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """站点标签尚未出现且连接有效时保留当前页面。"""
    other = {
        "type": "page",
        "url": "https://example.com/",
        "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/OTHER",
    }
    session, attached = _retarget_session(
        monkeypatch, [other], attached_ws=_STALE_TAB["webSocketDebuggerUrl"]
    )
    assert session.retarget() is False
    assert attached == []


def test_retarget_revives_a_dead_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """连接断开后，若无站内标签则恢复到第一个可用页面。"""
    session, attached = _retarget_session(
        monkeypatch,
        [_STALE_TAB],
        attached_ws=_STALE_TAB["webSocketDebuggerUrl"],
        alive=False,
    )
    assert session.retarget() is True
    assert attached == [_STALE_TAB["webSocketDebuggerUrl"]]


def test_retarget_reports_no_tabs_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """无可用标签时抛出异常，由界面决定是否继续重试。"""
    monkeypatch.setattr(bl, "_http_json", lambda url, timeout=5.0: [])
    session = bl._new_session("http://127.0.0.1:9222/json/list")
    with pytest.raises(cdp.CdpError, match="没有可用的页面标签"):
        session.retarget()


def test_retarget_settles_on_a_live_non_login_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    """多个站内标签的排列顺序可能变化，当前已连接列表页时不应切回旧登录页。"""
    session, attached = _retarget_session(
        monkeypatch,
        [_SITE_TAB, _COOKIE_TAB],
        attached_ws=_COOKIE_TAB["webSocketDebuggerUrl"],
    )
    assert session.retarget() is False
    assert attached == [], "挂着的就是活着的非登录站点页：一克也不动"


def test_retarget_steps_off_a_zombie_login_page_onto_the_live_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """从登录页切换到已打开的其他站内页面后，后续轮询应保持连接。"""
    session, attached = _retarget_session(
        monkeypatch,
        [_SITE_TAB, _COOKIE_TAB],
        attached_ws=_SITE_TAB["webSocketDebuggerUrl"],
    )
    assert session.retarget() is True
    assert attached == [_COOKIE_TAB["webSocketDebuggerUrl"]]


def test_list_page_targets_only_keeps_attachable_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """页面诊断仅列出有调试地址的页面标签。"""
    pages = [
        _STALE_TAB,
        {
            "type": "extension-host",
            "url": "chrome-extension://abc/",
            "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/EH",
        },
        {
            "type": "page",
            "url": "https://example.com/x",
            "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/PLAIN",
        },
        {"type": "page", "url": "https://example.com/y"},  # 缺少调试地址。
    ]
    monkeypatch.setattr(bl, "_http_json", lambda url, timeout=5.0: pages)
    session = bl._new_session("http://127.0.0.1:9222/json/list")
    got = session.list_page_targets()
    assert [str(p.get("url")) for p in got] == ["about:blank", "https://example.com/x"]


class _FakePageSession:
    """仅模拟导航决策依赖的 current_url 和 call 方法。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self.calls: list[tuple[str, dict]] = []

    def current_url(self) -> str:
        return self.url

    def call(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        self.calls.append((method, params or {}))
        return {}


def test_ensure_login_page_navigates_only_when_needed() -> None:
    blank = _FakePageSession("about:blank")
    assert bl.ensure_login_page(blank) is True  # type: ignore[arg-type]
    assert blank.calls == [("Page.navigate", {"url": bl.LOGIN_URL})]

    dialog = _FakePageSession("edge://sync-confirmation-dialog/")
    assert bl.ensure_login_page(dialog) is True  # type: ignore[arg-type]
    assert dialog.calls == [("Page.navigate", {"url": bl.LOGIN_URL})]

    on_site = _FakePageSession(bl.LOGIN_URL)
    assert bl.ensure_login_page(on_site) is False  # type: ignore[arg-type]
    assert on_site.calls == []


def test_ensure_login_page_passes_a_real_failure_on() -> None:
    """会话异常应传递给界面层，以便显示失败原因。"""

    class Broken:
        def current_url(self) -> str:
            raise bl.BrowserLoginError("连接断了")

        def call(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
            raise bl.BrowserLoginError("连接断了")

    with pytest.raises(bl.BrowserLoginError):
        bl.ensure_login_page(Broken())  # type: ignore[arg-type]


def test_cdp_session_rejects_an_address_that_is_neither_ws_nor_http() -> None:
    with pytest.raises(bl.BrowserLoginError):
        bl._new_session("ftp://127.0.0.1:9222/x").page_ws_url()


def test_cdp_session_connect_resolves_an_http_address_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """收到 HTTP 地址时先查询页面列表，避免将其用作 WebSocket 地址。"""
    calls: list[str] = []

    def fake_list(url: str, timeout: float = 5.0) -> object:
        calls.append(url)
        return [
            {
                "type": "page",
                "url": bl.LOGIN_URL,
                "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/DEAD",
            }
        ]

    monkeypatch.setattr(bl, "_http_json", fake_list)
    session = bl._new_session("http://127.0.0.1:9222/json/list", timeout=2.0)
    with pytest.raises(bl.BrowserLoginError):
        session.connect()
    assert calls == ["http://127.0.0.1:9222/json/list"]


def test_browser_level_session_keeps_the_browser_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """浏览器级连接必须保留原始端点，切换到页面级连接会使浏览器级命令不可用。"""
    attached: list[str] = []

    def fake_attach(self: object, url: str) -> None:
        attached.append(url)

    def refuse(self: object) -> str:
        raise AssertionError("browser_level=True 时不该去挑页面标签")

    monkeypatch.setattr(bl.CDPSession, "_attach", fake_attach)
    monkeypatch.setattr(bl.CDPSession, "_resolve_page_url", refuse)
    ws = "ws://127.0.0.1:1/devtools/browser/XY"
    session = bl.CDPSession(ws, timeout=2.0, browser_level=True)
    session.connect()
    assert attached == [ws]
    # 重新选择标签时保持浏览器级连接。
    assert session.retarget() is False
    # 默认连接选择页面标签，以支持页面脚本求值。
    plain = bl.CDPSession(ws, timeout=2.0)
    assert plain._browser_level is False


# 调试服务启动延迟

#: 端口文件可能先于调试服务就绪。按平台构造拒绝连接错误，避免在 POSIX 上使用 Windows 错误码。
if os.name == "nt":  # pragma: no cover
    _REFUSED: OSError = OSError(10061, "由于目标计算机积极拒绝，无法连接。")
else:  # pragma: no cover
    _REFUSED = ConnectionRefusedError(
        errno.ECONNREFUSED, "由于目标计算机积极拒绝，无法连接。"
    )
    _REFUSED.winerror = 10061  # type: ignore[attr-defined]


def _refuse_then_succeed(monkeypatch: pytest.MonkeyPatch, failures: int) -> list[float]:
    """模拟指定次数的连接拒绝，保持实际异常包装方式，随后返回页面列表。"""
    moments: list[float] = []

    def fake_once(url: str, timeout: float = 5.0) -> object:
        moments.append(time.monotonic())
        if len(moments) <= failures:
            raise bl.CdpError(f"读取浏览器的调试接口失败：{_REFUSED}") from _REFUSED
        return [{"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/x"}]

    # 函数在 cdp 模块内解析依赖，应替换定义模块中的名称。
    monkeypatch.setattr(cdp, "_http_json_once", fake_once)
    return moments


def test_http_json_retries_the_window_between_the_port_file_and_a_live_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端口文件出现后调试服务可能尚未就绪，应允许短暂重试。"""
    moments = _refuse_then_succeed(monkeypatch, failures=3)
    started = time.monotonic()
    targets = bl._http_json("http://127.0.0.1:9222/json/list", budget=3.0)
    elapsed = time.monotonic() - started
    assert isinstance(targets, list) and targets
    assert len(moments) == 4, "没有重试"
    assert elapsed < 1.0, f"该在毫秒级等到，实际花了 {elapsed:.2f}s"


def test_http_json_gives_up_when_the_budget_runs_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重试时间耗尽时抛出原始异常。"""
    moments = _refuse_then_succeed(monkeypatch, failures=10_000)
    started = time.monotonic()
    with pytest.raises(bl.CdpError):
        bl._http_json("http://127.0.0.1:9222/json/list", budget=0.4)
    elapsed = time.monotonic() - started
    # 下一次等待会超时时应提前结束，只检查确实等待且未超过时限。
    assert 0.1 <= elapsed < 1.0, f"预算没起作用：{elapsed:.2f}s"
    assert len(moments) >= 2


def test_http_json_stops_early_when_the_hint_has_something_to_say(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """进程退出后按回调提示立即报告错误。"""
    _refuse_then_succeed(monkeypatch, failures=10_000)
    started = time.monotonic()
    with pytest.raises(bl.CdpError) as caught:
        bl._http_json(
            "http://127.0.0.1:9222/json/list",
            budget=5.0,
            hint=lambda: "浏览器刚起来就退出了",
        )
    assert "刚起来就退出了" in str(caught.value)
    assert time.monotonic() - started < 1.0


def test_http_json_does_not_retry_a_failure_that_waiting_cannot_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无法通过重试恢复的错误应立即抛出。"""
    calls: list[str] = []

    def fake_once(url: str, timeout: float = 5.0) -> object:
        calls.append(url)
        raise bl.CdpError("读取浏览器的调试接口失败：404 Not Found")

    monkeypatch.setattr(cdp, "_http_json_once", fake_once)
    started = time.monotonic()
    with pytest.raises(bl.CdpError):
        bl._http_json("http://127.0.0.1:9222/json/list", budget=5.0)
    assert calls == ["http://127.0.0.1:9222/json/list"]
    assert time.monotonic() - started < 0.5


def test_retryable_read_failure_looks_at_both_the_windows_code_and_errno(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同时支持 Windows 的 winerror 和 POSIX 的 errno。清空 errno 集合，单独验证 winerror 分支。"""
    refused = _win_error(10061, "由于目标计算机积极拒绝，无法连接。")
    assert cdp._retryable_read_failure(refused)
    assert cdp._retryable_read_failure(ConnectionRefusedError(errno.ECONNREFUSED, "连接被拒"))
    assert not cdp._retryable_read_failure(_win_error(2, "找不到文件"))

    monkeypatch.setattr(cdp, "_RETRY_ERRNOS", frozenset())
    assert cdp._retryable_read_failure(refused), "只认 errno 的话，Linux 上这条会漏"


# 页面脚本异常的提示文本


def test_describe_exception_prefers_the_javascript_description() -> None:
    """浏览器通常通过 exception.description 提供包含脚本调用栈的错误信息。"""
    details = {
        "exception": {"description": "TypeError: 读不到 title", "value": "坏值"},
        "text": "Uncaught",
    }

    assert cdp._describe_exception(details) == "TypeError: 读不到 title"


def test_describe_exception_falls_back_to_the_thrown_value() -> None:
    """抛出字符串时可能仅有 value 字段。"""
    assert cdp._describe_exception({"exception": {"value": "boom"}}) == "boom"
    # 值为 0 时沿用当前回退行为，返回完整异常详情。
    assert cdp._describe_exception({"exception": {"value": 0}}) == str(
        {"exception": {"value": 0}}
    )


def test_describe_exception_falls_back_to_the_protocol_text() -> None:
    """没有 exception 时使用报文中的 text。"""
    assert cdp._describe_exception({"text": "执行被中断"}) == "执行被中断"


def test_describe_exception_handles_shapes_it_cannot_parse() -> None:
    """缺失字段或意外类型不应触发新的异常。"""
    assert cdp._describe_exception("直接就是字符串") == "直接就是字符串"
    assert cdp._describe_exception(None) == "None"
    assert cdp._describe_exception({}) == "{}"


def test_session_passes_the_hint_through_to_the_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """创建会话时解析当前模块的读取函数，并将界面提供的进程状态回调传入。"""
    seen: list[object] = []

    def reader(url: str, timeout: float = 5.0, hint=None) -> object:
        seen.append(hint)
        return [{"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/x"}]

    monkeypatch.setattr(bl, "_http_json", reader)
    session = bl._new_session(
        "http://127.0.0.1:9222/json/list", failure_hint=lambda: "dead"
    )
    assert session.page_ws_url() == "ws://127.0.0.1:1/devtools/page/x"
    assert len(seen) == 1 and callable(seen[0]), "hint 没传到读接口"
    assert seen[0]() == "dead"


def test_page_targets_still_works_with_a_reader_that_does_not_take_a_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """兼容仅接收 url 和 timeout 的旧调用方。"""
    calls: list[tuple[str, float]] = []

    def two_arg_reader(url: str, timeout: float) -> object:
        calls.append((url, timeout))
        return [{"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/x"}]

    monkeypatch.setattr(bl, "_http_json", two_arg_reader)
    session = bl._new_session(
        "http://127.0.0.1:9222/json/list", timeout=2.0, failure_hint=lambda: "x"
    )
    assert session.page_ws_url() == "ws://127.0.0.1:1/devtools/page/x"
    assert calls == [("http://127.0.0.1:9222/json/list", 2.0)]


# 会话收帧


def test_frame_reader_keeps_the_leftover_bytes() -> None:
    with _socket_pair() as (left, right):
        right.sendall(_manual_frame(b"one") + _manual_frame(b"two"))
        reader = bl._FrameReader(left, _manual_frame(b"zero"))
        assert reader.read_frame().payload == b"zero"
        assert reader.read_frame().payload == b"one"
        assert reader.read_frame().payload == b"two"


def test_session_demuxes_replies_by_id() -> None:
    """直接检查按报文编号分发的行为，避免套接字影响。"""
    session = bl._new_session("ws://127.0.0.1:9222/devtools/browser/x")
    waiter: queue.Queue[dict | None] = queue.Queue(maxsize=1)
    session._waiters[7] = waiter
    session._dispatch(json.dumps({"id": 7, "result": {"ok": 1}}).encode("utf-8"))
    assert waiter.get_nowait() == {"id": 7, "result": {"ok": 1}}
    assert session._waiters == {}, "应答取走后不该留下残渣"
    # 忽略没有编号且未订阅的事件，避免误发给请求等待方。
    session._dispatch(b'{"method": "Network.loadingFinished", "params": {}}')
    session._dispatch(b"not json at all")
    session._dispatch(b'["not", "an", "object"]')
    assert session._waiters == {}


def test_session_close_is_safe_before_connect() -> None:
    session = bl._new_session("ws://127.0.0.1:9222/devtools/browser/x")
    session.close()
    session.close()
    with pytest.raises(bl.BrowserLoginError):
        session.evaluate("location.href")


def test_login_browser_devtools_http_returns_a_full_url() -> None:
    """返回完整 HTTP 地址，供界面查询页面列表。"""
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), Path("profile"))
    browser.port = 9222
    assert browser.devtools_http("/json/list") == "http://127.0.0.1:9222/json/list"
    assert browser.devtools_http("json/version") == "http://127.0.0.1:9222/json/version"


def test_login_browser_tolerates_being_stopped_before_start() -> None:
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), Path("profile"))
    browser.stop()
    browser.stop()
    with pytest.raises(bl.BrowserLoginError):
        browser.devtools_http("/json/list")


def test_start_reuses_a_window_the_program_left_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """上次由程序启动的窗口仍可用时应优先复用，避免创建独立的新会话。"""
    live = tmp_path / "xdao-export-browser-profile-4321-1727000000123-0"
    live.mkdir()
    (live / "DevToolsActivePort").write_text("9333\n/devtools/browser/guid-old\n", encoding="utf-8")
    monkeypatch.setattr(bl, "live_browser_dirs", lambda profile: [live])
    popped: list = []
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: popped.append(args))
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile", timeout=5.0)
    result = browser.start()
    assert popped == [], "还开着的窗口，绝不能再开一扇"
    assert result.process is None
    assert result.port == 9333
    assert result.browser_ws_url == "ws://127.0.0.1:9333/devtools/browser/guid-old"
    assert "已连接原有登录窗口" in result.profile_note
    # 诊断应指明复用的窗口，并保留实际使用的资料目录。
    assert f"已复用「{live.name}」" in result.census_note
    assert "发现 1 个登录窗口" in result.census_note
    assert result.used_profile == live


def test_census_note_says_a_plain_new_window_was_all_there_was(tmp_path: Path) -> None:
    """未发现可用窗口与发现窗口后连接失败需分别报告。"""
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile")
    assert browser._try_attach_live() is None
    assert browser.census_note == "开窗前普查：未发现可连接的登录窗口。"
    assert browser.used_profile == tmp_path / "profile"


def test_census_note_records_windows_it_could_not_attach(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """发现窗口但均无法连接时，报告数量和新开窗口的决定。"""
    dead = tmp_path / "xdao-export-browser-profile-9-9-0"
    dead.mkdir()  # 缺少端口文件，无法复用。
    monkeypatch.setattr(bl, "live_browser_dirs", lambda profile: [dead])
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile")
    assert browser._try_attach_live() is None
    assert "发现 1 个登录窗口" in browser.census_note
    assert "连接失败，将打开新窗口" in browser.census_note


def test_stop_leaves_a_reused_window_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """关闭复用的窗口后，保留原有资料目录和端口文件。"""
    live = tmp_path / "xdao-export-browser-profile-1-2-0"
    live.mkdir()
    (live / "DevToolsActivePort").write_text("9444\n/devtools/browser/guid-b\n", encoding="utf-8")
    monkeypatch.setattr(bl, "live_browser_dirs", lambda profile: [live])
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile", timeout=5.0)
    browser.start()
    browser.stop()
    assert live.exists()
    assert (live / "DevToolsActivePort").exists()


def _live_dir(root: Path, name: str, port: int) -> Path:
    """用端口文件模拟已有窗口，实际探测由测试替身处理。"""
    live = root / name
    live.mkdir()
    (live / "DevToolsActivePort").write_text(
        f"{port}\n/devtools/browser/{name}\n", encoding="utf-8"
    )
    return live


def test_reuse_prefers_the_window_whose_jar_has_a_userhash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存在多个窗口时优先复用已有登录状态的窗口，不能仅依据启动顺序。"""
    first = _live_dir(tmp_path, "xdao-export-browser-profile-1-1-0", 9333)
    second = _live_dir(tmp_path, "xdao-export-browser-profile-2-2-0", 9444)
    monkeypatch.setattr(bl, "live_browser_dirs", lambda profile: [first, second])
    asked: list[str] = []

    def fake_probe(ws_url: str, timeout: float = 0.0) -> str:
        asked.append(ws_url)
        return "f0e1d2c3b4a5" if ws_url.endswith(f"/devtools/browser/{second.name}") else ""

    monkeypatch.setattr(bl, "window_userhash", fake_probe)
    browser = bl.LoginBrowser(
        bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile", timeout=5.0
    )
    result = browser._try_attach_live()
    assert result is not None
    assert asked == [
        f"ws://127.0.0.1:9333/devtools/browser/{first.name}",
        f"ws://127.0.0.1:9444/devtools/browser/{second.name}",
    ], "两扇都得问一遍才知道谁的罐里有东西"
    assert result.used_profile == second, "罐里有 userhash 的那扇优先"
    assert result.port == 9444
    assert "其中 1 个窗口有登录记录" in result.census_note
    assert "发现 2 个登录窗口" in result.census_note
    assert f"已复用「{second.name}」" in result.census_note


def test_reuse_keeps_the_candidate_order_when_no_jar_has_a_userhash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """所有候选窗口都没有登录记录时，保留原有顺序。"""
    first = _live_dir(tmp_path, "xdao-export-browser-profile-3-3-0", 9555)
    second = _live_dir(tmp_path, "xdao-export-browser-profile-4-4-0", 9666)
    monkeypatch.setattr(bl, "live_browser_dirs", lambda profile: [first, second])
    monkeypatch.setattr(bl, "window_userhash", lambda ws_url, timeout=0.0: "")
    browser = bl.LoginBrowser(
        bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile", timeout=5.0
    )
    result = browser._try_attach_live()
    assert result is not None and result.used_profile == first
    assert "登录记录" not in result.census_note
    assert f"已复用「{first.name}」" in result.census_note


def test_reuse_does_not_ask_about_the_jar_when_only_one_window_is_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仅有一个候选窗口时跳过额外的登录状态检查。"""
    only = _live_dir(tmp_path, "xdao-export-browser-profile-5-5-0", 9777)
    monkeypatch.setattr(bl, "live_browser_dirs", lambda profile: [only])

    def boom(ws_url: str, timeout: float = 0.0) -> str:
        raise AssertionError("只有一扇窗就别去问罐了")

    monkeypatch.setattr(bl, "window_userhash", boom)
    browser = bl.LoginBrowser(
        bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile", timeout=5.0
    )
    result = browser._try_attach_live()
    assert result is not None and result.used_profile == only
    assert result.port == 9777


def test_window_userhash_returns_empty_when_the_window_cannot_be_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口查询失败时返回空字符串。"""

    class _AliveButMute:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def connect(self) -> None:
            raise bl.CdpError("连不上")

        def close(self) -> None:  # pragma: no cover
            raise AssertionError("没连上就不该去关它")

    monkeypatch.setattr(bl, "CDPSession", _AliveButMute)
    assert bl.window_userhash("ws://127.0.0.1:1/devtools/browser/x") == ""


class _JarWindow:
    """按地址模拟窗口会话，同时提供默认和额外浏览器上下文的测试结果。"""

    jars: dict[str, list[dict]] = {}
    mute: set[str] = set()
    # 浏览器级检查的模拟结果。
    default_jar: list[dict] = []
    contexts: list[str] = []
    context_jars: dict[str, list[dict]] = {}
    no_contexts: bool = False  # 模拟页面级连接不支持上下文查询。
    # 记录构造参数，验证浏览器级连接不会自动切换到页面标签。
    opened: list[dict] = []

    def __init__(self, ws_url: str, **kwargs: object) -> None:
        self.ws_url = ws_url
        type(self).opened.append({"ws_url": ws_url, **kwargs})
        self.closed = False

    def connect(self) -> None:
        if self.ws_url in type(self).mute:
            raise bl.CdpError("连不上")

    def read_all_cookies(self) -> list[dict]:
        return [dict(item) for item in type(self).jars.get(self.ws_url, [])]

    def browser_context_ids(self) -> list[str]:
        if type(self).no_contexts:
            raise bl.CdpError("只有浏览器级连接才问得到上下文")
        return list(type(self).contexts)

    def read_storage_cookies(self, browser_context_id: str = "") -> list[dict]:
        if browser_context_id:
            return [
                dict(item)
                for item in type(self).context_jars.get(browser_context_id, [])
            ]
        return [dict(item) for item in type(self).default_jar]

    def close(self) -> None:
        self.closed = True


def _live_window(
    tmp_path: Path, name: str, port: int, ws_path: str = "/devtools/page/AB"
) -> Path:
    """创建带端口文件的临时资料目录。"""
    window = tmp_path / name
    window.mkdir(parents=True, exist_ok=True)
    (window / "DevToolsActivePort").write_text(f"{port}\n{ws_path}\n", encoding="utf-8")
    return window


def _site_cookies(*names: str) -> list[dict]:
    """按给定名称构造站点测试条目。"""
    return [
        {"name": name, "value": f"v-{name}", "domain": ".nmbxd1.com", "path": "/"}
        for name in names
    ]


def test_window_jar_keeps_only_the_site_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逐窗检查也应过滤其他域的条目。"""
    ws = "ws://127.0.0.1:7001/devtools/page/AB"
    _JarWindow.mute = set()
    _JarWindow.opened = []
    _JarWindow.jars = {
        ws: _site_cookies("PHPSESSID")
        + [{"name": "cookie", "value": "x", "domain": ".example.com", "path": "/"}]
    }
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    assert [item["name"] for item in bl.window_jar(ws)] == ["PHPSESSID"]
    # 单窗口检查使用页面级连接，浏览器级连接仅用于跨上下文查询。
    assert [item.get("browser_level") for item in _JarWindow.opened] == [False]


def test_window_jar_returns_empty_when_the_window_cannot_be_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连接失败时返回空列表。"""
    ws = "ws://127.0.0.1:7002/devtools/page/AB"
    _JarWindow.mute = {ws}
    _JarWindow.jars = {ws: _site_cookies("PHPSESSID")}
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    assert bl.window_jar(ws) == []


def test_live_window_jars_skips_the_window_we_are_already_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跳过当前窗口，避免重复查询。"""
    profile = tmp_path / "browser-profile"
    first = _live_window(tmp_path, "browser-profile", 7001)
    second = _live_window(tmp_path, "browser-profile-8-9", 7002)
    _JarWindow.mute = set()
    _JarWindow.jars = {
        "ws://127.0.0.1:7001/devtools/page/AB": _site_cookies("PHPSESSID"),
        "ws://127.0.0.1:7002/devtools/page/AB": _site_cookies("PHPSESSID", "userhash"),
    }
    monkeypatch.setattr(bl, "live_browser_dirs", lambda wanted: [first, second])
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    found = bl.live_window_jars(profile, skip_port=7001)
    assert [(name, port) for name, port, _jar in found] == [("browser-profile-8-9", 7002)]


def test_userhash_across_windows_finds_the_cookie_in_another_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """当前窗口仅有匿名状态时，验证其他窗口的结果与诊断摘要一致。"""
    profile = tmp_path / "browser-profile"
    other = _live_window(tmp_path, "browser-profile-8-9", 7002)
    _JarWindow.mute = set()
    _JarWindow.jars = {
        "ws://127.0.0.1:7002/devtools/page/AB": _site_cookies("PHPSESSID")
        + [
            {
                "name": "userhash",
                "value": "D-9691%04%02abc",
                "domain": ".nmbxd1.com",
                "path": "/",
            }
        ]
    }
    monkeypatch.setattr(bl, "live_browser_dirs", lambda wanted: [other])
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    value, notes = bl.userhash_across_windows(profile, skip_port=7001)
    assert value == "D-9691%04%02abc"
    assert notes == [
        "端口7002 browser-profile-8-9：PHPSESSID、userhash（userhash 在这一扇）"
    ]


def test_userhash_across_windows_keeps_going_when_one_window_is_mute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单个窗口不可用时保留其他窗口的结果，失败项标为空。"""
    profile = tmp_path / "browser-profile"
    mute = _live_window(tmp_path, "browser-profile-8-9", 7002)
    good = _live_window(tmp_path, "browser-profile-8-10", 7003)
    _JarWindow.mute = {"ws://127.0.0.1:7002/devtools/page/AB"}
    _JarWindow.jars = {
        "ws://127.0.0.1:7003/devtools/page/AB": [
            {
                "name": "userhash",
                "value": "D-9691%04%02abc",
                "domain": ".nmbxd1.com",
                "path": "/",
            }
        ]
    }
    monkeypatch.setattr(bl, "live_browser_dirs", lambda wanted: [mute, good])
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    value, notes = bl.userhash_across_windows(profile)
    assert value == "D-9691%04%02abc"
    assert notes == [
        "端口7002 browser-profile-8-9：空",
        "端口7003 browser-profile-8-10：userhash（userhash 在这一扇）",
    ]


def test_userhash_across_windows_stays_quiet_when_the_census_blows_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """窗口枚举失败时返回空结果，不向界面抛出异常。"""

    def boom(_profile: Path) -> list[Path]:
        raise bl.CdpError("普查炸了")

    monkeypatch.setattr(bl, "live_browser_dirs", boom)
    assert bl.userhash_across_windows(tmp_path / "browser-profile") == ("", [])


def test_browser_level_jars_reads_the_default_and_every_extra_jar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """浏览器级检查覆盖默认和额外上下文，验证各上下文相互隔离。"""
    ws = "ws://127.0.0.1:53051/devtools/browser/XY"
    _JarWindow.mute = set()
    _JarWindow.no_contexts = False
    _JarWindow.opened = []
    _JarWindow.default_jar = _site_cookies("PHPSESSID")
    _JarWindow.contexts = ["3f2a1b77"]
    _JarWindow.context_jars = {"3f2a1b77": _site_cookies("userhash")}
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    jars = bl.browser_level_jars(ws)
    assert [(label, [item["name"] for item in jar]) for label, jar in jars] == [
        ("默认", ["PHPSESSID"]),
        ("上下文3f2a1b", ["userhash"]),
    ]
    # 浏览器级命令依赖原始端点，不能自动切换到页面级连接。
    assert [item.get("browser_level") for item in _JarWindow.opened] == [True]


def test_browser_level_jars_finds_the_browser_endpoint_from_a_page_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """调用方可能传入页面地址，需转换为浏览器级端点。"""
    asked: list[str] = []

    def fake_version(url: str, timeout: float = 5.0) -> object:
        asked.append(url)
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:53051/devtools/browser/REAL"}

    _JarWindow.mute = set()
    _JarWindow.no_contexts = False
    _JarWindow.opened = []
    _JarWindow.default_jar = _site_cookies("PHPSESSID")
    _JarWindow.contexts = ["3f2a1b77"]
    _JarWindow.context_jars = {"3f2a1b77": _site_cookies("userhash")}
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    monkeypatch.setattr(bl, "_probe_http_json", fake_version)

    jars = bl.browser_level_jars("ws://127.0.0.1:53051/devtools/page/AB")
    assert asked == ["http://127.0.0.1:53051/json/version"]
    assert [label for label, _jar in jars] == ["默认", "上下文3f2a1b"]
    assert [(item.get("ws_url"), item.get("browser_level")) for item in _JarWindow.opened] == [
        ("ws://127.0.0.1:53051/devtools/browser/REAL", True)
    ]


def test_browser_level_jars_gives_up_when_the_endpoint_cannot_be_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无法解析浏览器端点时返回空列表。"""

    def refuse(url: str, timeout: float = 5.0) -> object:
        raise bl.CdpError("端口不答话")

    _JarWindow.opened = []
    _JarWindow.default_jar = _site_cookies("PHPSESSID")
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    monkeypatch.setattr(bl, "_probe_http_json", refuse)
    assert bl.browser_level_jars("ws://127.0.0.1:53051/devtools/page/AB") == []
    assert _JarWindow.opened == []


def test_browser_level_jars_gives_up_when_no_context_list_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不支持上下文查询时只返回默认上下文的结果。"""
    ws = "ws://127.0.0.1:53051/devtools/browser/XY"
    _JarWindow.mute = set()
    _JarWindow.no_contexts = True
    _JarWindow.default_jar = _site_cookies("PHPSESSID")
    _JarWindow.contexts = ["3f2a1b77"]
    _JarWindow.context_jars = {"3f2a1b77": _site_cookies("userhash")}
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    jars = bl.browser_level_jars(ws)
    assert [label for label, _jar in jars] == ["默认"]
    # 空地址无需连接。
    assert bl.browser_level_jars("") == []


def test_userhash_across_contexts_names_only_the_extra_jars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上下文摘要仅列出默认上下文之外的结果。"""
    ws = "ws://127.0.0.1:53051/devtools/browser/XY"
    _JarWindow.mute = set()
    _JarWindow.no_contexts = False
    _JarWindow.default_jar = _site_cookies("PHPSESSID")
    _JarWindow.contexts = ["3f2a1b77", "9c0d5e11"]
    _JarWindow.context_jars = {
        "3f2a1b77": _site_cookies("PHPSESSID", "userhash"),
        "9c0d5e11": [],
    }
    monkeypatch.setattr(bl, "CDPSession", _JarWindow)
    value, notes = bl.userhash_across_contexts(ws)
    assert value == "v-userhash"
    assert notes == [
        "上下文3f2a1b：PHPSESSID、userhash（userhash 在这一份里）",
        "上下文9c0d5e：空",
    ]
    # 没有额外上下文时摘要应为空。
    _JarWindow.contexts = []
    assert bl.userhash_across_contexts(ws) == ("", [])


def test_jar_forensics_names_the_other_jars() -> None:
    """仅在存在额外上下文时添加对应的诊断字段。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    line = bl.jar_forensics(
        session,  # type: ignore[arg-type]
        jar_tag="browser-profile",
        contexts_tag="上下文3f2a1b：PHPSESSID、userhash（userhash 在这一份里）",
    )
    assert "｜别路=上下文3f2a1b：PHPSESSID、userhash（userhash 在这一份里）" in line
    without = bl.jar_forensics(session, jar_tag="browser-profile")  # type: ignore[arg-type]
    assert "别路=" not in without
    long_tag = "上下文3f2a1b：" + "名" * 400
    assert len(bl.jar_forensics(session, contexts_tag=long_tag)) < 1000  # type: ignore[arg-type]


@pytest.fixture
def isolated_jar_dump(monkeypatch: pytest.MonkeyPatch, artifacts_dir: Path) -> Path:
    """诊断测试只接触虚构数据和该用例的临时目录。"""
    monkeypatch.setattr(tempfile, "tempdir", str(artifacts_dir))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(artifacts_dir))
    monkeypatch.setattr(bl, "browser_level_jars", lambda *a, **kw: [])
    monkeypatch.setattr(bl, "browser_page_targets", lambda *a, **kw: [])
    return artifacts_dir


def test_jar_dump_only_counts_results(
    isolated_jar_dump: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"name": "fake-name", "value": "fake-value", "domain": "sample.invalid"}
    groups = [("fake-context", [row]), ("fake-other", [])]
    monkeypatch.setattr(bl, "browser_level_jars", lambda *a, **kw: groups)
    session = _ScriptedSession(cookies=[row], url="https://sample.invalid/private")
    session.all_cookies = [row, {"name": "fake-other"}]
    session.document_cookie = "fake-name=fake-value"
    data = bl.jar_dump(
        session,  # type: ignore[arg-type]
        page_urls=[session.url],
        browser_ws_url="ws://sample.invalid/fake-browser",
        profile_path="C:/fake/profile",
    )
    expected = {
        "按地址读": {"状态": "完成", "条目数": 1},
        "整罐读": {"状态": "完成", "条目数": 2},
        "页面JS": {"状态": "完成"},
        "浏览器级": {"状态": "完成", "条目数": 2},
        "目标": {"状态": "完成", "条目数": 0},
    }
    assert data == expected
    path = bl.write_jar_dump(data, stamp="fake-window")
    assert path.parent == isolated_jar_dump
    assert json.loads(path.read_text(encoding="utf-8")) == expected


def test_jar_dump_says_which_read_path_failed(isolated_jar_dump: Path) -> None:
    session = _ScriptedSession(cookies=[{"name": "fake"}], url="https://sample.invalid")
    session.read_all_error = bl.CdpError("fake private error")
    data = bl.jar_dump(session, page_urls=[session.url])  # type: ignore[arg-type]
    assert data["整罐读"] == {"状态": "出错"}
    assert data["按地址读"] == {"状态": "完成", "条目数": 1}
    assert data["浏览器级"] == data["目标"] == {"状态": "未执行"}


def test_jar_dump_does_not_count_characters_or_disclose_errors(
    isolated_jar_dump: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_error(*args: object, **kwargs: object) -> None:
        raise RuntimeError("fake private detail")

    monkeypatch.setattr(bl, "browser_level_jars", lambda *a, **kw: "fake private detail")
    monkeypatch.setattr(bl, "browser_page_targets", raise_error)
    data = bl.jar_dump(
        _ScriptedSession(),  # type: ignore[arg-type]
        browser_ws_url="ws://sample.invalid/fake-browser",
    )
    assert data["浏览器级"] == data["目标"] == {"状态": "出错"}


def test_write_jar_dump_rejects_legacy_values_and_uses_unique_names(isolated_jar_dump: Path) -> None:
    legacy = {
        "时间": "fake-time",
        "页面地址": ["https://sample.invalid/private"],
        "按地址读": [{"name": "fake-name", "value": "fake-value"}],
        "整罐读": "出错（FakeError）：private detail",
        "页面JS": "fake-name=fake-value",
        "浏览器级": [{"罐": "fake-context"}],
        "罐路径": "C:/fake/profile",
        "目标": [{"目标": "fake-id"}],
    }
    first = bl.write_jar_dump(legacy, stamp="../fake-window")
    second = bl.write_jar_dump({}, stamp="../fake-window")
    assert first != second
    for path in (first, second):
        assert path.parent == isolated_jar_dump
        assert path.name.startswith("xdao-登录诊断-") and path.suffix == ".json"
        assert "fake-window" not in path.name
        assert json.loads(path.read_text(encoding="utf-8")) == {
            key: {"状态": "未执行"} for key in ("按地址读", "整罐读", "页面JS", "浏览器级", "目标")
        }


@pytest.mark.parametrize("invalid_count", [True, -1, 2**63, 1.25, "fake count", ["fake"]])
def test_write_jar_dump_filters_untrusted_summary_fields(
    isolated_jar_dump: Path, invalid_count: object,
) -> None:
    class _Private:
        def __str__(self) -> str:
            raise AssertionError("诊断输出不应转换未知值")

    data = {
        "按地址读": {"状态": "完成", "条目数": invalid_count, "额外": _Private()},
        "整罐读": {"状态": "出错", "条目数": 50, "错误": "fake private error"},
        "页面JS": {"状态": "完成", "条目数": 1000},
        "浏览器级": {"状态": "fake status", "条目数": 3},
        "目标": {"状态": "完成", "条目数": 2, "目标": "fake-id"},
        "未知": _Private(),
    }
    path = bl.write_jar_dump(data, stamp="fake-window")
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "按地址读": {"状态": "完成"},
        "整罐读": {"状态": "出错"},
        "页面JS": {"状态": "完成"},
        "浏览器级": {"状态": "未执行"},
        "目标": {"状态": "完成", "条目数": 2},
    }


class _ContextSession:
    """分别模拟两种上下文查询，允许其中任意一种抛出异常。"""

    def __init__(self, contexts: object, targets: object) -> None:
        self._answers = {
            "Target.getBrowserContexts": contexts,
            "Target.getTargets": targets,
        }
        self.asked: list[str] = []

    def call(self, method: str, params: object = None) -> object:
        self.asked.append(method)
        answer = self._answers.get(method)
        if isinstance(answer, BaseException):
            raise answer
        return {} if answer is None else answer


def test_browser_context_ids_reads_the_ids_off_the_targets_too() -> None:
    """部分上下文仅在页面目标中可见，应合并两种查询的结果。"""
    session = _ContextSession(
        {"browserContextIds": ["", "3f2a1b77"]},
        {
            "targetInfos": [
                {"type": "page", "browserContextId": "2199AF8D"},
                {"type": "page"},  # 默认上下文没有该字段。
                "不是字典",
                {"type": "page", "browserContextId": "3f2a1b77"},  # 与前一查询重复。
            ]
        },
    )
    assert bl.CDPSession.browser_context_ids(session) == ["3f2a1b77", "2199AF8D"]  # type: ignore[arg-type]
    assert session.asked == ["Target.getBrowserContexts", "Target.getTargets"]


def test_browser_context_ids_survives_one_failing_question() -> None:
    """旧浏览器可能只支持一种查询，仅在两种查询均失败时报告异常。"""
    only_targets = _ContextSession(
        bl.CdpError("页面级连接问不了这一句"),
        {"targetInfos": [{"type": "page", "browserContextId": "2199AF8D"}]},
    )
    assert bl.CDPSession.browser_context_ids(only_targets) == ["2199AF8D"]  # type: ignore[arg-type]
    only_contexts = _ContextSession(
        {"browserContextIds": ["3f2a1b77"]}, bl.CdpError("老浏览器不认这一句")
    )
    assert bl.CDPSession.browser_context_ids(only_contexts) == ["3f2a1b77"]  # type: ignore[arg-type]
    both = _ContextSession(bl.CdpError("第一句挂了"), bl.CdpError("第二句也挂了"))
    with pytest.raises(bl.CdpError, match="第一句挂了"):
        bl.CDPSession.browser_context_ids(both)  # type: ignore[arg-type]


def _page_target_session(infos: object) -> object:
    class _PageSession:
        def call(self, method: str, params: object = None) -> object:
            assert method == "Target.getTargets", method
            return {"targetInfos": infos}

    return _PageSession()


def test_browser_page_targets_lists_the_pages_and_their_jars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仅保留页面目标及所属上下文和调试地址，以区分不同页面的登录状态。"""
    opened: list[dict] = []
    infos = [
        {
            "type": "page",
            "url": "https://www.nmbxd1.com/Member/User/Index/index.html",
            "browserContextId": "3f2a1b77ab",
            "targetId": "T1",
            "webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/page/T1",
        },
        {"type": "page", "url": "https://www.nmbxd1.com/Member/User/Index/login.html"},
        {"type": "service_worker", "url": "https://x/", "browserContextId": "3f2a1b77ab"},
        "不是字典",
    ]

    def fake_open(ws_url: str, timeout: float, **kwargs: object) -> object:
        opened.append({"ws_url": ws_url, **kwargs})
        return _page_target_session(infos)

    monkeypatch.setattr(bl, "_open_window_session", fake_open)
    monkeypatch.setattr(bl, "_close_window_session", lambda session: None)
    rows = bl.browser_page_targets("ws://127.0.0.1:53051/devtools/browser/XY")
    assert [
        (row["url"], row["context"], row["targetId"]) for row in rows
    ] == [
        ("https://www.nmbxd1.com/Member/User/Index/index.html", "3f2a1b77ab", "T1"),
        ("https://www.nmbxd1.com/Member/User/Index/login.html", "", ""),
    ]
    # 页面级连接不支持查询完整目标列表。
    assert [(item["ws_url"], item.get("browser_level")) for item in opened] == [
        ("ws://127.0.0.1:53051/devtools/browser/XY", True)
    ]
    monkeypatch.setattr(
        bl,
        "_probe_http_json",
        lambda url, timeout=5.0: {"webSocketDebuggerUrl": "ws://127.0.0.1:53051/devtools/browser/REAL"},
    )
    opened.clear()
    assert bl.browser_page_targets("ws://127.0.0.1:53051/devtools/page/AB")
    assert [(item["ws_url"], item.get("browser_level")) for item in opened] == [
        ("ws://127.0.0.1:53051/devtools/browser/REAL", True)
    ]


def test_browser_page_targets_gives_up_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    """空地址、端点转换失败或命令被拒时均返回空列表。"""
    assert bl.browser_page_targets("") == []
    monkeypatch.setattr(
        bl, "_probe_http_json", lambda url, timeout=5.0: (_ for _ in ()).throw(bl.CdpError("哑"))
    )
    assert bl.browser_page_targets("ws://127.0.0.1:53051/devtools/page/AB") == []

    class _Refusing:
        def call(self, method: str, params: object = None) -> object:
            raise bl.CdpError("这一句被拒了")

    monkeypatch.setattr(bl, "_open_window_session", lambda *a, **k: _Refusing())
    monkeypatch.setattr(bl, "_close_window_session", lambda session: None)
    assert bl.browser_page_targets("ws://127.0.0.1:53051/devtools/browser/XY") == []


def test_describe_page_targets_names_each_window_and_its_jar() -> None:
    """窗口摘要包含序号和上下文缩写，缩写应与其他诊断字段一致。"""
    notes = bl.describe_page_targets(
        [
            {"url": "https://www.nmbxd1.com/Member/User/Index/index.html", "context": ""},
            {"url": "", "context": "3f2a1b77ab"},
            {"url": "https://a/" + "长" * 200, "context": "3f2a1b77ab"},
            "不是字典",
        ]
    )
    assert notes[0] == "第1扇（默认）https://www.nmbxd1.com/Member/User/Index/index.html"
    assert notes[1] == "第2扇（上下文3f2a1b）空"
    assert len(notes) == 3 and len(notes[2]) < 80
    assert bl.describe_page_targets([]) == []


def test_jar_forensics_names_the_windows_and_the_jar_path() -> None:
    """仅在提供了窗口或资料目录信息时写入对应字段。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    line = bl.jar_forensics(
        session,  # type: ignore[arg-type]
        jar_tag="browser-profile",
        pages_tag="第1扇（默认）https://…",
        jar_path="C:\\Temp\\xdao-export-browser-profile-9-9-0",
    )
    assert "｜窗口=第1扇（默认）https://…" in line
    assert "｜罐路径=C:\\Temp\\xdao-export-browser-profile-9-9-0" in line
    without = bl.jar_forensics(session, jar_tag="browser-profile")  # type: ignore[arg-type]
    assert "窗口=" not in without and "罐路径=" not in without
    long_tag = "第1扇（默认）" + "网" * 500
    assert len(bl.jar_forensics(session, pages_tag=long_tag)) < 1000  # type: ignore[arg-type]


def test_jar_dump_counts_targets_without_identifiers(
    isolated_jar_dump: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [{"targetId": "fake-target", "url": "https://sample.invalid", "context": "fake-context"}]
    monkeypatch.setattr(bl, "browser_page_targets", lambda *a, **kw: rows)
    data = bl.jar_dump(
        _ScriptedSession(),  # type: ignore[arg-type]
        browser_ws_url="ws://sample.invalid/fake-browser",
        profile_path="C:/fake/profile",
    )
    assert data["按地址读"] == {"状态": "未执行"}
    assert data["目标"] == {"状态": "完成", "条目数": 1}
    assert "罐路径" not in data and "页面地址" not in data
    assert "fake" not in json.dumps(data)


def test_program_profile_lines_only_name_our_own_dirs(tmp_path: Path) -> None:
    """进程检查只接受本程序管理的两类资料目录，避免影响其他浏览器实例。"""
    profile = tmp_path / "browser-profile"
    own = str(profile)
    alt = str(tmp_path / "browser-profile-4321-1727000000")
    new = str(profile / "_new")
    temp = str(Path(tempfile.gettempdir()) / "xdao-export-browser-profile-9-9-0")
    stranger = "C:\\Users\\me\\AppData\\Local\\Google\\Chrome\\User Data"
    other_parent = str(tmp_path.parent / "browser-profile")
    text = "\n".join(
        [
            f"111\tmsedge.exe --user-data-dir={own}",
            f'222\tchrome.exe --user-data-dir="{alt}"',
            f"333\tmsedge.exe --user-data-dir={new} --x=1",
            f"444\tmsedge.exe --user-data-dir={temp}",
            f"555\tmsedge.exe --user-data-dir={stranger}",
            f"666\tapp.exe --user-data-dir={other_parent}",
            f"777\tmsedge.exe --user-data-dir={own}",
            "888\tmsedge.exe --no-profile-flag-at-all",
        ]
    )
    found = bl._parse_program_profile_lines(text, profile)
    # 按原顺序去重，排除用户浏览器和非本程序目录。
    assert [str(p) for p in found] == [own, alt, new, temp], found


def test_process_side_census_adopts_a_live_window_the_port_census_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端口文件缺失时，进程检查可补充名称含进程号和时间戳的可用窗口。"""
    live = tmp_path / "browser-profile-4321-1727000000"
    live.mkdir()
    (live / "DevToolsActivePort").write_text("9666\n/devtools/browser/guid-p\n", encoding="utf-8")
    monkeypatch.setattr(bl, "program_profile_dirs", lambda profile: [live])
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: True)
    killed: list = []
    monkeypatch.setattr(bl, "_kill_processes_using_profile", lambda path: killed.append(path))
    browser = bl.LoginBrowser(
        bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile", timeout=5.0
    )
    result = browser._try_attach_live()
    assert result is not None and result.used_profile == live
    assert result.port == 9666
    assert killed == [], "端口还在答话的窗不是僵尸，不许收"
    assert f"已复用「{live.name}」" in result.census_note
    assert "发现 1 个登录窗口" in result.census_note


def test_process_side_census_reaps_zombie_windows_before_opening_a_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """调试端口失联时清理对应程序窗口，记录处理结果后重新启动。"""
    zombie = tmp_path / "browser-profile-9-9"
    zombie.mkdir()  # 省略端口文件以模拟目录未占用。
    monkeypatch.setattr(bl, "program_profile_dirs", lambda profile: [zombie])
    killed: list = []
    monkeypatch.setattr(bl, "_kill_processes_using_profile", lambda path: killed.append(path))
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile")
    assert browser._try_attach_live() is None
    assert killed == [zombie], "清理端口失联的浏览器进程，避免遗留窗口。"
    assert "1 个旧窗口的调试端口无响应" in browser.census_note
    assert zombie.name in browser.census_note and "已请求关闭" in browser.census_note
    assert "未发现可连接的登录窗口" in browser.census_note


def test_live_browser_dirs_lists_only_live_windows_newest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仅列出端口可用的窗口，按端口文件修改时间倒序排列。"""
    root = tmp_path / "temp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(root))
    dirs = {}
    for name, age in (("old", 100.0), ("new", 10.0), ("dead", 5.0)):
        d = root / f"xdao-export-browser-profile-{name}"
        d.mkdir()
        port_file = d / "DevToolsActivePort"
        port_file.write_text("9000\n/devtools/browser/x\n", encoding="utf-8")
        stamp = time.time() - age
        os.utime(port_file, (stamp, stamp))
        dirs[name] = d
    unrelated = root / "unrelated-dir"
    unrelated.mkdir()
    monkeypatch.setattr(bl, "_profile_in_use", lambda p: p != dirs["dead"])
    monkeypatch.setattr(bl, "live_browser_dirs", _REAL_LIVE_BROWSER_DIRS)
    got = bl.live_browser_dirs(tmp_path / "profile")
    assert got == [dirs["new"], dirs["old"]]
    assert unrelated not in got


def test_stale_window_dirs_names_the_mute_ones_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仅列出有端口文件但端口无响应的程序目录，按端口文件修改时间倒序排列。"""
    root = tmp_path / "temp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(root))
    dirs = {}
    for name, age in (("mute-old", 100.0), ("mute-new", 10.0), ("alive", 5.0), ("noport", 1.0)):
        d = root / f"xdao-export-browser-profile-{name}"
        d.mkdir()
        if name != "noport":
            port_file = d / "DevToolsActivePort"
            port_file.write_text("9000\n/devtools/browser/x\n", encoding="utf-8")
            stamp = time.time() - age
            os.utime(port_file, (stamp, stamp))
        dirs[name] = d
    unrelated = root / "unrelated-dir"
    unrelated.mkdir()
    (unrelated / "DevToolsActivePort").write_text("9000\n", encoding="utf-8")
    monkeypatch.setattr(bl, "_profile_in_use", lambda p: p == dirs["alive"])
    monkeypatch.setattr(bl, "live_browser_dirs", _REAL_LIVE_BROWSER_DIRS)
    got = bl.stale_window_dirs(tmp_path / "profile")
    assert got == [dirs["mute-new"].name, dirs["mute-old"].name]
    assert dirs["alive"].name not in got and dirs["noport"].name not in got
    assert all(str(root) not in name for name in got), "只报目录名，不报盘上路径"


def test_profile_process_pids_counts_holders_of_the_jar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只读统计使用指定资料目录的浏览器进程，便于区分多个实例共用目录的情况。"""
    profile = tmp_path / "browser-profile"
    profile.mkdir()
    lines = "\n".join(
        [
            f"1111\t\"msedge.exe\" --user-data-dir=\"{profile}\" --remote-debugging-port=0",
            f"2222\t\"msedge.exe\" --user-data-dir=\"{profile}\" --remote-debugging-port=0",
            # 其他浏览器路径使用占位符，避免暴露本机用户名。
            "3333\t\"chrome.exe\" --user-data-dir=\"C:\\Users\\你\\AppData\\Local\\Google\\Chrome\\User Data\"",
            f"4444\t\"msedge.exe\" --user-data-dir=\"{profile}\\browser-profile-8-9\"",
            "",
        ]
    )
    assert bl._parse_profile_process_pids(lines, profile) == [1111, 2222]
    assert bl._parse_profile_process_pids("表头\t没有命令行\n", profile) == []
    spawned: list = []
    monkeypatch.setattr(bl, "_PROCESS_CENSUS", False)
    monkeypatch.setattr(bl.subprocess, "run", lambda *a, **k: spawned.append(a))
    assert bl.profile_process_pids(profile) == []
    assert spawned == [], "普查关掉时不许真起一个 powershell"

    class _Done:
        stdout = lines

    monkeypatch.setattr(bl, "_PROCESS_CENSUS", True)
    monkeypatch.setattr(bl.subprocess, "run", lambda *a, **k: _Done())
    assert bl.profile_process_pids(profile) == [1111, 2222]


def test_watch_banner_script_carries_the_identity_line() -> None:
    """横幅提示在当前窗口登录，并保留站内显示、幂等更新和关闭操作。"""
    script = bl.build_watch_banner_script()
    assert bl.WATCH_BANNER_ID in script
    assert 'const text = "X 岛串导出 · 请在此窗口登录。登录后会自动返回导出工具。"' in script
    assert "窗口号" not in script, "没有窗口号时应省略标签"
    assert "nmbxd1" in script, "站外的页面不该出现横幅"
    assert "getElementById" in script, "重复注入时应识别已有横幅"
    assert "label.textContent = text" in script, "已有横幅应更新为最新状态文案。"
    # 横幅固定在窗口底部，仅关闭按钮接收点击。
    assert "bottom:0" in script and "top:0;" not in script, "横幅应避开页面顶部操作区"
    assert "pointer-events:auto" in script, "关闭按钮应能接收点击"
    assert "'aria-label', '隐藏登录提示'" in script
    assert "bar.hidden = true" in script, "同一页重复检查时应保留隐藏状态"
    assert script.index("label.textContent !== text") < script.index("existing.hidden = false")
    assert "bar.remove()" not in script, "直接移除会导致轮询时重新创建横幅"


def test_watch_banner_script_carries_the_window_stamp() -> None:
    """横幅显示窗口号和可选端口，供用户与界面提示核对。"""
    script = bl.build_watch_banner_script("3F7A")
    assert "【窗口号 3F7A】" in script
    assert "【窗口号 】" not in script
    assert "端口" not in script, "没传端口就不许写端口"
    with_port = bl.build_watch_banner_script("3F7A", 53051)
    assert "【窗口号 3F7A · 端口53051】" in with_port


def test_remove_watch_banner_script_takes_the_bar_off() -> None:
    """移除横幅应兼容元素缺失和脚本异常。"""
    script = bl.build_remove_watch_banner_script()
    assert bl.WATCH_BANNER_ID in script
    assert "remove()" in script
    assert "'absent'" in script and "'removed'" in script

    class _Session:
        def evaluate(self, expression: str, await_promise: bool = False) -> str:
            assert bl.WATCH_BANNER_ID in expression
            return "removed"

    assert bl.remove_watch_banner(_Session()) == "removed"  # type: ignore[arg-type]

    class _Broken:
        def evaluate(self, expression: str, await_promise: bool = False) -> str:
            raise bl.CdpError("标签没了")

    assert bl.remove_watch_banner(_Broken()) == ""  # type: ignore[arg-type]


def test_ensure_watch_banner_passes_the_stamp_into_the_page() -> None:
    """横幅脚本使用传入的窗口编号和端口，脚本执行失败时仍可继续登录。"""
    seen: list[str] = []

    class _Session:
        def evaluate(self, expression: str, await_promise: bool = False) -> str:
            seen.append(expression)
            return "added"

    assert bl.ensure_watch_banner(_Session(), "AB12", 53051) == "added"  # type: ignore[arg-type]
    assert "AB12" in seen[0]
    assert "端口53051" in seen[0]


def test_ensure_watch_banner_swallows_every_failure() -> None:
    """应尝试显示登录横幅，失败时仍继续登录。"""
    calls: list[str] = []

    class _Session:
        def evaluate(self, expression: str, await_promise: bool = False) -> str:
            calls.append(expression)
            raise bl.CdpError("目标没了")

    assert bl.ensure_watch_banner(_Session()) == ""  # type: ignore[arg-type]
    assert calls, "至少真试过一次，坏在注入里面也要咽下"


def test_ensure_watch_banner_reports_what_the_page_said() -> None:
    class _Session:
        def evaluate(self, expression: str, await_promise: bool = False) -> str:
            return "present"

    assert bl.ensure_watch_banner(_Session()) == "present"  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _no_reuse_of_live_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认禁用真实窗口和进程探测，避免访问本机临时目录或启动 PowerShell。

    窗口复用测试在用例内替换探测结果，确保启动行为与本机现有窗口无关。
    """
    monkeypatch.setattr(bl, "live_browser_dirs", lambda profile: [])
    monkeypatch.setattr(bl, "program_profile_dirs", lambda profile: [])


def test_start_reports_a_browser_that_cannot_run(artifacts_dir: Path) -> None:
    """路径不存在时返回可直接显示的错误说明。"""
    info = bl.BrowserInfo("Edge", str(artifacts_dir / "nope" / "msedge.exe"))
    browser = bl.LoginBrowser(info, artifacts_dir / "profile", timeout=5.0)
    with pytest.raises(bl.BrowserLoginError):
        browser.start()


def _win_error(
    winerror: int, message: str = "拒绝访问", path: str | None = None
) -> OSError:
    """在所有平台显式设置 winerror 和对应的 errno，避免非 Windows 系统忽略 OSError 的第四个参数。"""
    errno_for_win = {2: errno.ENOENT, 5: errno.EACCES, 32: errno.EBUSY}
    exc = OSError(errno_for_win.get(winerror, errno.EACCES), message, path or "")
    exc.winerror = winerror  # type: ignore[attr-defined]
    return exc


class _PortWritingPopen:
    """模拟启动后立即写入 DevToolsActivePort 的浏览器进程。"""

    def __init__(self, args: list[str], **kwargs: object) -> None:
        self.args = list(args)
        self.kwargs = dict(kwargs)
        self.pid = 4321
        self.returncode: int | None = None
        profile = Path(next(a.split("=", 1)[1] for a in self.args if a.startswith("--user-data-dir=")))
        (profile / "DevToolsActivePort").write_text(
            "9333\n/devtools/browser/abc\n", encoding="utf-8"
        )

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0

    def kill(self) -> None:
        self.returncode = -1


class _SilentPopen:
    """模拟进程正常运行但未写入新端口文件的情况，检查旧文件不会误导启动判断。"""

    def __init__(self, args: list[str], **kwargs: object) -> None:
        self.args = list(args)
        self.kwargs = dict(kwargs)
        self.pid = 4321
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0

    def kill(self) -> None:
        self.returncode = -1


def test_port_file_fresh_recognises_only_a_new_file() -> None:
    """仅接受本次启动后更新的端口文件。"""
    assert bl._port_file_fresh("1\n/x\n", 10.0, None, None), "启动前没这个文件：写出来就是新的"
    assert not bl._port_file_fresh(
        "60105\n/old\n", 10.0, "60105\n/old\n", 10.0
    ), "内容与时间戳都没变：这是上次留下的一份"
    assert bl._port_file_fresh(
        "60222\n/new\n", 10.0, "60105\n/old\n", 10.0
    ), "内容变了：浏览器新写的一份"
    assert bl._port_file_fresh(
        "60105\n/old\n", 11.0, "60105\n/old\n", 10.0
    ), "时间戳变了：浏览器又写了一遍"


def test_launch_leaves_a_foreign_port_file_alone_and_never_trusts_it(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保留已有窗口的端口文件，避免将其端口误判为本次启动的结果。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    stale = profile / "DevToolsActivePort"
    stale_text = "60105\n/devtools/browser/old-window\n"
    stale.write_text(stale_text, encoding="utf-8")

    monkeypatch.setattr(bl.subprocess, "Popen", _SilentPopen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=0.3)
    with pytest.raises(bl.BrowserLoginError) as raised:
        browser._launch(profile)
    assert "调试端口超时" in str(raised.value), "旧端口文件不能作为本次启动成功的依据。"
    assert browser.port == 0
    assert stale.read_text(encoding="utf-8") == stale_text, "别人那扇窗的文件一个字节都不许动"


class _TakeoverPopen:
    """模拟已有实例接管窗口后，新进程以退出码 0 结束。"""

    def __init__(self, args: list[str], **kwargs: object) -> None:
        self.args = list(args)
        self.kwargs = dict(kwargs)
        self.pid = 4321
        self.returncode: int | None = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0

    def kill(self) -> None:
        self.returncode = -1


def test_launch_explains_a_takeover_by_an_already_open_window(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """若端口文件已存在且新进程正常退出，应提示已有实例接管了窗口。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    stale_text = "49714\n/devtools/browser/live-window\n"
    (profile / "DevToolsActivePort").write_text(stale_text, encoding="utf-8")

    monkeypatch.setattr(bl.subprocess, "Popen", _TakeoverPopen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=1.0)
    with pytest.raises(bl.BrowserLoginError) as raised:
        browser._launch(profile)
    message = str(raised.value)
    assert "退出码 0" in message
    assert "可能有其他浏览器实例在使用该目录" in message
    assert (profile / "DevToolsActivePort").read_text(encoding="utf-8") == stale_text


def test_launch_accepts_the_port_file_this_launch_wrote_over_the_old_one(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端口文件内容或修改时间变化时，使用新写入的端口。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "DevToolsActivePort").write_text(
        "60105\n/devtools/browser/old-window\n", encoding="utf-8"
    )

    monkeypatch.setattr(bl.subprocess, "Popen", _PortWritingPopen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=5.0)
    browser._launch(profile)
    assert browser.port == 9333
    assert browser.browser_ws_url == "ws://127.0.0.1:9333/devtools/browser/abc"


class _LoudDeadPopen:
    """模拟浏览器向 stderr 写入错误说明后以退出码 21 结束。"""

    def __init__(self, args: list[str], **kwargs: object) -> None:
        self.args = list(args)
        self.kwargs = dict(kwargs)
        self.pid = 4321
        self.returncode: int | None = 21
        stream = kwargs.get("stderr")
        if stream is not None and hasattr(stream, "write"):
            stream.write(b"ERROR: could not create the profile directory\n")  # type: ignore[union-attr]
            stream.write(b"ERROR: profile is locked by another process\n")  # type: ignore[union-attr]
            stream.flush()  # type: ignore[union-attr]

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0

    def kill(self) -> None:
        self.returncode = -1


def test_read_stderr_tail_keeps_only_the_last_few_lines(artifacts_dir: Path) -> None:
    """错误摘要取日志末尾数行，合并后限制长度。文件不存在时返回空字符串。"""
    log = artifacts_dir / "noisy.log"
    log.write_text("\n".join(f"line {i}" for i in range(1, 10)) + "\n", encoding="utf-8")
    assert bl.STDERR_TAIL_LINES == 5
    assert bl._read_stderr_tail(log) == "line 5 / line 6 / line 7 / line 8 / line 9"
    assert bl._read_stderr_tail(log, lines=2) == "line 8 / line 9"
    assert bl._read_stderr_tail(log, limit=7) == "line 5 "
    assert bl._read_stderr_tail(artifacts_dir / "missing.log") == ""
    empty = artifacts_dir / "empty.log"
    empty.write_text("\n\n", encoding="utf-8")
    assert bl._read_stderr_tail(empty) == ""


def test_launch_reports_the_browsers_own_last_words(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """浏览器启动后立即退出时，错误信息应包含 stderr 摘要。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    log = artifacts_dir / "browser-stderr.log"
    monkeypatch.setattr(bl, "_stderr_log_path", lambda: log)
    monkeypatch.setattr(bl.subprocess, "Popen", _LoudDeadPopen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=3.0)
    with pytest.raises(bl.BrowserLoginError) as raised:
        browser._launch(profile)
    message = str(raised.value)
    assert "退出码 21" in message
    assert "浏览器启动日志" in message
    assert "profile is locked by another process" in message, "原话要带出来，不能只留程序猜的"
    assert not log.exists(), "读完了就把日志删掉，别给它攒垃圾"


def test_launch_deletes_the_stderr_log_after_a_good_start(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动成功后清理临时错误日志。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    log = artifacts_dir / "browser-stderr.log"
    monkeypatch.setattr(bl, "_stderr_log_path", lambda: log)
    monkeypatch.setattr(bl.subprocess, "Popen", _PortWritingPopen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=5.0)
    browser._launch(profile)
    assert browser.port == 9333
    assert not log.exists()


def test_launch_still_starts_when_the_stderr_log_cannot_be_opened(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无法创建临时错误日志时仍可启动浏览器。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bl, "_stderr_log_path", lambda: artifacts_dir / "no-such-dir" / "x.log")
    monkeypatch.setattr(bl.subprocess, "Popen", _PortWritingPopen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=5.0)
    browser._launch(profile)
    assert browser.port == 9333
    assert browser._stderr_log is None


def test_launch_cleans_up_the_stderr_log_when_the_browser_cannot_even_start(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """创建进程失败时也要清理临时错误日志。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    log = artifacts_dir / "browser-stderr.log"

    def boom(args: list[str], **kwargs: object) -> object:
        raise _win_error(2, "系统找不到指定的文件。")

    monkeypatch.setattr(bl, "_stderr_log_path", lambda: log)
    monkeypatch.setattr(bl.subprocess, "Popen", boom)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=3.0)
    with pytest.raises(bl.BrowserLoginError) as raised:
        browser._launch(profile)
    assert "启动 Edge 失败" in str(raised.value)
    assert browser._stderr_log is None
    assert not log.exists(), "连浏览器都没起来，日志不该留着"


def test_start_reads_the_port_file_and_hides_the_console_window(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """图形界面启动浏览器时隐藏控制台，优先使用临时资料目录，并在关闭后清理。"""
    created: list[_PortWritingPopen] = []

    def fake_popen(args: list[str], **kwargs: object) -> _PortWritingPopen:
        process = _PortWritingPopen(args, **kwargs)
        created.append(process)
        return process

    monkeypatch.setattr(bl.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    info = bl.BrowserInfo("Edge", "msedge.exe")
    profile = artifacts_dir / "profile"
    with bl.LoginBrowser(info, profile, timeout=5.0) as browser:
        assert browser.port == 9333
        assert browser.browser_ws_url == "ws://127.0.0.1:9333/devtools/browser/abc"
        assert created[0].kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert created[0].kwargs["stdin"] == subprocess.DEVNULL
        assert created[0].kwargs["stdout"] == subprocess.DEVNULL
        chosen = Path(
            next(
                a.split("=", 1)[1]
                for a in created[0].args
                if a.startswith("--user-data-dir=")
            )
        )
        assert chosen != profile, "第一个候选该是新建的临时目录，不是配置目录里那个"
        assert browser.temp_profile == chosen
        assert "临时资料目录" in browser.profile_note, "得跟用户说清登录态没落在老地方"
        assert str(chosen) in browser.profile_note
    assert not chosen.exists(), "关掉登录窗口后临时目录该清掉，别在系统临时目录里攒垃圾"


def test_fresh_profile_dir_is_under_the_system_temp_dir() -> None:
    """每次启动使用系统临时目录下的独立子目录。"""
    first = bl.fresh_profile_dir()
    second = bl.fresh_profile_dir()

    assert first.parent == Path(tempfile.gettempdir())
    assert bl.USER_DATA_DIR_NAME in first.name
    assert first != second, "同一个名字会撞上前一次留下的目录"


def test_fallback_profile_dirs_are_fresh_and_not_the_original(artifacts_dir: Path) -> None:
    """备用目录去重并排除原目录。"""
    profile = artifacts_dir / "browser-profile"
    options = bl.fallback_profile_dirs(profile)

    assert options, "至少要给一个备用目录"
    assert profile not in options
    assert len(set(options)) == len(options)
    assert all(Path(option) != profile for option in options)


@pytest.mark.parametrize("winerror", [5, 32])
def test_profile_failure_recognises_permission_and_lock(winerror: int) -> None:
    """权限不足或目录被占用时允许换目录重试。"""
    assert bl._profile_failure(_win_error(winerror))


def test_profile_failure_reads_posix_errno_too() -> None:
    """在 POSIX 系统上通过 EACCES 和 EBUSY 识别权限和占用错误。"""
    assert bl._profile_failure(OSError(errno.EACCES, "拒绝访问"))
    assert bl._profile_failure(OSError(errno.EBUSY, "设备或资源忙"))


def test_profile_failure_sees_through_the_wrapped_error() -> None:
    """从 CdpError 的原始异常中识别资料目录错误。"""
    cause = _win_error(5, "拒绝访问。", "profile")
    try:
        try:
            raise cause
        except OSError as exc:
            raise bl.BrowserLoginError(f"启动 Edge 失败：{exc}") from exc
    except bl.BrowserLoginError as wrapped:
        assert bl._profile_failure(wrapped), "外面这层是壳，里面才是真原因"


def test_profile_failure_ignores_other_errors() -> None:
    assert not bl._profile_failure(_win_error(2, "找不到文件"))


def test_devtools_read_failure_recognises_a_refused_local_port() -> None:
    """端口文件已存在时，调试连接仍可能被拒绝。"""
    assert bl._devtools_read_failure(_win_error(10061, "由于目标计算机积极拒绝，无法连接。"))
    assert bl._devtools_read_failure(OSError(errno.ECONNREFUSED, "连接被拒"))
    assert bl._devtools_read_failure(OSError(errno.ECONNRESET, "连接被重置"))


def test_devtools_read_failure_sees_through_the_wrapped_error() -> None:
    """连接拒绝异常包装为 CdpError 后仍能识别。"""
    try:
        try:
            raise _win_error(10061, "由于目标计算机积极拒绝，无法连接。")
        except OSError as exc:
            raise bl.CdpError(f"读取浏览器的调试接口失败：{exc}") from exc
    except bl.CdpError as wrapped:
        assert bl._devtools_read_failure(wrapped)


def test_devtools_read_failure_ignores_errors_that_waiting_cannot_fix() -> None:
    """路径错误或端口文件损坏时跳过重试。"""
    assert not bl._devtools_read_failure(_win_error(2, "找不到文件"))
    assert not bl._devtools_read_failure(bl.CdpError("浏览器里没有可用的页面标签"))


class _FakeProcess:
    """仅模拟进程状态检查所用的 poll()。"""

    def __init__(self, exit_code: int | None = None) -> None:
        self.pid = 4321
        self.exit_code = exit_code

    def poll(self) -> int | None:
        return self.exit_code


def test_devtools_failure_hint_stays_quiet_while_the_browser_is_alive() -> None:
    """浏览器仍在运行时继续等待调试服务就绪。"""
    browser = bl.LoginBrowser(
        bl.BrowserInfo(name="Fake", path="fake-browser.exe"), Path("profile")
    )
    assert browser.devtools_failure_hint() == ""
    browser.process = _FakeProcess()
    assert browser.devtools_failure_hint() == ""


def test_devtools_failure_hint_reports_a_browser_that_already_died() -> None:
    """进程已退出时立即报告原因。"""
    browser = bl.LoginBrowser(
        bl.BrowserInfo(name="Fake", path="fake-browser.exe"), Path("profile")
    )
    browser.process = _FakeProcess(3)
    hint = browser.devtools_failure_hint()
    assert "Fake" in hint and "3" in hint
    assert bl._DEAD_ON_STARTUP_MARKER in hint
    assert "直接粘贴饼干登录" in hint, "应提供可用的替代登录方式。"
    assert "关掉" not in hint
    assert not bl._profile_failure(OSError(errno.ENOENT, "找不到文件"))
    assert not bl._profile_failure(RuntimeError("跟目录无关"))


def test_start_switches_profile_when_the_config_one_is_not_writable(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """临时目录和持久目录均不可用时，尝试下一个候选并提示实际使用的目录。"""
    profile = artifacts_dir / "browser-profile"
    refused = profile / "DevToolsActivePort"
    created: list[Path] = []

    def fake_popen(args: list[str], **kwargs: object) -> _PortWritingPopen:
        chosen = Path(
            next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
        )
        created.append(chosen)
        if chosen == profile:
            raise _win_error(5, "拒绝访问。", str(refused))
        if len(created) == 1:
            return _DeadBrowserPopen(args)
        return _PortWritingPopen(args, **kwargs)

    monkeypatch.setattr(bl.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    info = bl.BrowserInfo("Edge", "msedge.exe")
    with bl.LoginBrowser(info, profile, timeout=5.0) as browser:
        assert browser.port == 9333
        assert created[0] != profile, "第一个该是新临时目录"
        assert created[1] == profile, "临时目录不行就该试配置目录那个"
        assert created[2] not in (profile, created[0]), "被拒之后要换一个目录"
        assert browser.profile_note, "换了目录得留下话，好让界面说清楚"
        assert str(created[2]) in browser.profile_note


def test_start_tells_the_user_when_it_lands_on_the_persistent_profile(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回退到持久资料目录时，提示浏览器可能恢复上次打开的页面。"""
    profile = artifacts_dir / "browser-profile"

    def fake_popen(args: list[str], **kwargs: object) -> _PortWritingPopen:
        chosen = Path(
            next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
        )
        if chosen != profile:
            return _DeadBrowserPopen(args)
        return _PortWritingPopen(args, **kwargs)

    monkeypatch.setattr(bl.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    info = bl.BrowserInfo("Edge", "msedge.exe")
    with bl.LoginBrowser(info, profile, timeout=5.0) as browser:
        note = browser.profile_note
        assert note, "落到持久目录不能一声不吭"
        assert str(profile) in note, "得把用的是哪份目录点名"
        assert "与日常浏览器分开" in note
        assert "上次打开的饼干列表" in note
        assert "改名备份" in note and "删掉" not in note


def test_a_launch_error_that_never_retries_still_deletes_the_temp_profile(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """即使进程创建失败且无法重试，也要清理临时资料目录。"""
    temp_profile = artifacts_dir / "temp-profile"
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "fresh_profile_dir", lambda: temp_profile)

    def boom(args: list[str], **kwargs: object) -> None:
        raise _win_error(2, "系统找不到指定的文件。", args[0])

    monkeypatch.setattr(bl.subprocess, "Popen", boom)
    browser = bl.LoginBrowser(bl.BrowserInfo("假的浏览器", "没有这个.exe"), artifacts_dir / "p")
    with pytest.raises(bl.CdpError):
        browser.start()

    assert not temp_profile.exists(), "起都起不来，临时目录不该留着"
    assert browser.temp_profile is None


def test_failed_attempts_also_delete_the_temp_profile(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """每次启动失败后都应清理该次尝试创建的临时目录。"""
    temp_profile = artifacts_dir / "temp-profile"
    other = artifacts_dir / "temp-profile-2"

    def fake_fresh() -> Path:
        # 先创建目录，确保后续断言能验证清理操作。
        temp_profile.mkdir(parents=True, exist_ok=True)
        (temp_profile / "Cookies").write_bytes(b"x" * 16)
        return temp_profile

    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "fresh_profile_dir", fake_fresh)
    monkeypatch.setattr(bl, "fallback_profile_dirs", lambda profile: [other])
    monkeypatch.setattr(
        bl.subprocess,
        "Popen",
        lambda args, **kwargs: _DeadBrowserPopen(args),
    )
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), artifacts_dir / "profile")
    monkeypatch.setattr(bl, "browser_candidates", lambda info=None, env=None: [browser.info])
    with pytest.raises(bl.BrowserLoginError):
        browser.start()

    assert not temp_profile.exists(), "失败的那次也要把临时目录清掉"
    assert browser.temp_profile is None, "清过一次就不再记着它"
    assert other.exists(), "备用目录该照常被试到（只是不由程序删除）"


def test_each_browser_gets_a_fresh_temp_profile_and_none_is_left_behind(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """换用其他浏览器时重新分配临时目录，避免复用已清理的路径。"""
    edge = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    chrome = _fake_browser_info(artifacts_dir, "Chrome", "chrome.exe")
    handed_out: list[Path] = []

    def fake_fresh() -> Path:
        fresh = artifacts_dir / f"temp-profile-{len(handed_out) + 1}"
        fresh.mkdir(parents=True, exist_ok=True)
        (fresh / "Cookies").write_bytes(b"x" * 16)
        handed_out.append(fresh)
        return fresh

    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "fresh_profile_dir", fake_fresh)
    monkeypatch.setattr(bl, "fallback_profile_dirs", lambda profile: [])
    monkeypatch.setattr(bl, "browser_candidates", lambda info=None, env=None: [edge, chrome])
    monkeypatch.setattr(
        bl.subprocess, "Popen", lambda args, **kwargs: _DeadBrowserPopen(args)
    )
    browser = bl.LoginBrowser(edge, artifacts_dir / "browser-profile", timeout=5.0)
    with pytest.raises(bl.BrowserLoginError):
        browser.start()

    assert len(handed_out) == 2, "两个浏览器各拿一个干净目录，不共用"
    assert not any(path.exists() for path in handed_out), "试完一个都不许留在 %TEMP% 里"
    assert browser.temp_profile is None


def test_a_fallback_profile_under_the_temp_dir_is_cleaned_up_too(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动失败后清理系统临时目录中的备用资料目录。"""
    fake_temp = artifacts_dir / "temp-root"
    fake_temp.mkdir(parents=True, exist_ok=True)
    under_temp = fake_temp / f"xdao-export-{bl.USER_DATA_DIR_NAME}-{os.getpid()}"
    fresh = artifacts_dir / "temp-profile"
    other = artifacts_dir / "browser-profile-1"

    def fake_fresh() -> Path:
        fresh.mkdir(parents=True, exist_ok=True)
        return fresh

    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(fake_temp))
    monkeypatch.setattr(bl, "fresh_profile_dir", fake_fresh)
    monkeypatch.setattr(bl, "fallback_profile_dirs", lambda profile: [other, under_temp])
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(
        bl, "browser_candidates", lambda info=None, env=None: [bl.BrowserInfo("Edge", "msedge.exe")]
    )
    monkeypatch.setattr(
        bl.subprocess, "Popen", lambda args, **kwargs: _DeadBrowserPopen(args)
    )
    browser = bl.LoginBrowser(
        bl.BrowserInfo("Edge", "msedge.exe"), artifacts_dir / "browser-profile", timeout=5.0
    )
    with pytest.raises(bl.BrowserLoginError):
        browser.start()

    assert not fresh.exists(), "头一个候选（临时目录）要收掉"
    assert not under_temp.exists(), "建在系统临时目录下的备用目录也要收掉"
    assert other.exists(), "配置目录下的备用目录是用户的地盘，别动它"


def _backdate(path: Path, seconds: float) -> None:
    """将修改时间调早指定秒数。"""
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def _temp_profile(root: Path, name: str, *, age: float | None = None) -> Path:
    """在隔离目录中创建测试资料目录，可指定其存续时间。"""
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "Cookies").write_text("x", encoding="utf-8")
    if age is not None:
        _backdate(path, age)
    return path


def test_sweep_removes_old_temp_profiles_and_leaves_the_rest(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动时清理异常退出后遗留的过期程序目录，保留新建目录、其他目录和普通文件。"""
    root = artifacts_dir / "temp-root"
    root.mkdir(parents=True, exist_ok=True)
    old_login = _temp_profile(
        root, f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-1000-1", age=2 * bl.SWEEP_MIN_AGE
    )
    old_check = _temp_profile(root, "xdao-browser-check-abc123", age=2 * bl.SWEEP_MIN_AGE)
    new_login = _temp_profile(root, f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-2000-1")
    new_check = _temp_profile(root, "xdao-browser-check-def456")
    stranger = _temp_profile(root, "some-other-tool", age=2 * bl.SWEEP_MIN_AGE)
    plain_file = root / f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-3000-1"
    plain_file.write_text("名字像但不是目录", encoding="utf-8")
    _backdate(plain_file, 2 * bl.SWEEP_MIN_AGE)

    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(root))
    monkeypatch.setattr(bl, "_profile_in_use", lambda profile: False)

    assert bl.sweep_stale_temp_profiles() == 2
    assert not old_login.exists(), "登录窗口那份旧的该删"
    assert not old_check.exists(), "自检那份旧的也该删 —— 它同样是程序创建的"
    assert new_login.exists(), "刚建出来的多半是别的实例正在用，别碰"
    assert new_check.exists(), "自检那份同上"
    assert stranger.exists(), "不是程序创建的目录，一个都不许动"
    assert plain_file.exists(), "名字像但程序未将它当目录，别动"


def test_sweep_skips_a_profile_a_browser_is_still_using(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保留仍有浏览器使用的资料目录。"""
    root = artifacts_dir / "temp-root"
    root.mkdir(parents=True, exist_ok=True)
    busy = _temp_profile(
        root, f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-1000-1", age=2 * bl.SWEEP_MIN_AGE
    )
    idle = _temp_profile(
        root, f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-1000-2", age=2 * bl.SWEEP_MIN_AGE
    )

    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(root))
    monkeypatch.setattr(bl, "_profile_in_use", lambda profile: profile == busy)

    assert bl.sweep_stale_temp_profiles() == 1
    assert busy.exists(), "还有浏览器在用，删了等于把它脚下的目录抽走"
    assert not idle.exists(), "没人用的那份照删"


def test_sweep_keeps_the_paths_it_was_told_to_keep(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理时跳过 keep 指定的目录。"""
    root = artifacts_dir / "temp-root"
    root.mkdir(parents=True, exist_ok=True)
    mine = _temp_profile(
        root, f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-1000-1", age=2 * bl.SWEEP_MIN_AGE
    )
    other = _temp_profile(
        root, f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-1000-2", age=2 * bl.SWEEP_MIN_AGE
    )

    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(root))
    monkeypatch.setattr(bl, "_profile_in_use", lambda profile: False)

    assert bl.sweep_stale_temp_profiles(keep=[mine]) == 1
    assert mine.exists(), "这次会话正在用的那份不能被自己扫掉"
    assert not other.exists()


def test_sweep_returns_zero_when_it_cannot_even_look(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无法定位或列出临时目录时，清理数为零。"""

    def no_temp_dir() -> str:
        raise OSError("没有临时目录")

    monkeypatch.setattr(bl.tempfile, "gettempdir", no_temp_dir)
    assert bl.sweep_stale_temp_profiles() == 0

    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(artifacts_dir / "没有这个目录"))
    assert bl.sweep_stale_temp_profiles() == 0


def test_sweep_does_not_count_a_directory_it_could_not_delete(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """删除失败的目录不计入清理数。"""
    root = artifacts_dir / "temp-root"
    root.mkdir(parents=True, exist_ok=True)
    stubborn = _temp_profile(
        root, f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-1000-1", age=2 * bl.SWEEP_MIN_AGE
    )

    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(root))
    monkeypatch.setattr(bl, "_profile_in_use", lambda profile: False)
    monkeypatch.setattr(bl.shutil, "rmtree", lambda path, **kwargs: None)

    assert bl.sweep_stale_temp_profiles() == 0
    assert stubborn.exists()


def test_sweep_leaves_a_symlink_with_our_name_alone(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理时跳过符号链接，避免删除链接目标。"""
    root = artifacts_dir / "temp-root"
    root.mkdir(parents=True, exist_ok=True)
    target = artifacts_dir / "somebody-elses-dir"
    target.mkdir(parents=True, exist_ok=True)
    link = root / f"xdao-export-{bl.USER_DATA_DIR_NAME}-4242-1000-1"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("这台机器不给普通用户建符号链接")

    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(root))
    monkeypatch.setattr(bl, "_profile_in_use", lambda profile: False)

    assert bl.sweep_stale_temp_profiles() == 0
    assert link.exists(), "符号链接本身不该被删"
    assert target.exists(), "它指向的目录更不该被删"


def test_profile_in_use_asks_the_devtools_port(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仅当调试端口有响应时，才认为浏览器仍在使用该目录。"""
    profile = artifacts_dir / "profile-in-use"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "DevToolsActivePort").write_text("5555\n/devtools/browser/abc\n", encoding="utf-8")
    asked: list[str] = []

    def fake_once(url: str, timeout: float = 5.0) -> object:
        asked.append(url)
        return {"Browser": "Edg/1"}

    monkeypatch.setattr(cdp, "_http_json_once", fake_once)
    assert bl._profile_in_use(profile) is True
    assert asked == ["http://127.0.0.1:5555/json/version"], "要按端口文件里那个端口去问"

    def refused(url: str, timeout: float = 5.0) -> object:
        raise bl.CdpError(f"读取浏览器的调试接口失败：{_REFUSED}")

    monkeypatch.setattr(cdp, "_http_json_once", refused)
    assert bl._profile_in_use(profile) is False, "端口是死的，说明浏览器早没了"

    monkeypatch.setattr(cdp, "_http_json_once", fake_once)
    assert bl._profile_in_use(artifacts_dir / "没有这个目录") is False, "连端口文件都没有"
    (profile / "DevToolsActivePort").write_text("这不是数字\n", encoding="utf-8")
    assert bl._profile_in_use(profile) is False, "端口文件是坏的"


def test_is_temp_profile_dir_recognises_both_kinds_and_nothing_else(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """根据位置和名称前缀识别登录与自检使用的临时资料目录。"""
    root = artifacts_dir / "temp-root"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(root))

    assert bl._is_temp_profile_dir(root / f"xdao-export-{bl.USER_DATA_DIR_NAME}-1-2-3")
    assert bl._is_temp_profile_dir(root / "xdao-browser-check-abc123")
    assert not bl._is_temp_profile_dir(root / "some-other-tool")
    assert not bl._is_temp_profile_dir(artifacts_dir / "browser-profile")
    assert not bl._is_temp_profile_dir(
        root / f"xdao-export-{bl.USER_DATA_DIR_NAME}-1-2-3" / "Default"
    ), "系统临时目录**里面**的子目录不算 —— 收尾收的是那一份资料目录本身"


def test_is_fallback_profile_dir_only_accepts_the_strict_name(artifacts_dir: Path) -> None:
    """配置目录中的备用资料目录须带两段数字后缀，避免误删持久目录和用户自建目录。"""
    config_dir = artifacts_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    profile = config_dir / bl.USER_DATA_DIR_NAME
    spare = config_dir / f"{bl.USER_DATA_DIR_NAME}-12268-1790850954"

    assert bl._is_fallback_profile_dir(spare, profile)
    assert not bl._is_fallback_profile_dir(profile, profile), "持久目录本体不是备用目录"
    assert not bl._is_fallback_profile_dir(profile / "_new", profile), "_new 在 profile 里面"
    assert not bl._is_fallback_profile_dir(config_dir / f"{bl.USER_DATA_DIR_NAME}-backup", profile)
    assert not bl._is_fallback_profile_dir(
        config_dir / f"{bl.USER_DATA_DIR_NAME}-12268-1790850954-1", profile
    ), "多一段就不像程序创建的名字了"
    assert not bl._is_fallback_profile_dir(config_dir / f"{bl.USER_DATA_DIR_NAME}-abc-def", profile)
    assert not bl._is_fallback_profile_dir(config_dir / "some-other-tool-1-2", profile)
    assert not bl._is_fallback_profile_dir(
        artifacts_dir / f"{bl.USER_DATA_DIR_NAME}-12268-1790850954", profile
    ), "不在同一个父目录里，长得再像也不算"


def test_is_our_profile_dir_keeps_the_persistent_one_out(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """识别应由程序清理的临时目录、备用目录和 _new 目录。"""
    root = artifacts_dir / "temp-root"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(root))
    config_dir = artifacts_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    profile = config_dir / bl.USER_DATA_DIR_NAME

    assert bl._is_our_profile_dir(config_dir / f"{bl.USER_DATA_DIR_NAME}-7-1000", profile)
    assert bl._is_our_profile_dir(profile / "_new", profile)
    assert bl._is_our_profile_dir(root / f"xdao-export-{bl.USER_DATA_DIR_NAME}-7-1000-1", profile)
    assert not bl._is_our_profile_dir(profile, profile), "用户那份持久的永远不记、也不删"
    assert not bl._is_our_profile_dir(config_dir / "some-other-tool", profile)


def test_sweep_removes_old_fallback_profiles_but_never_the_persistent_one(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理配置目录中遗留的备用资料目录，保留持久的 browser-profile 目录。"""
    config_dir = artifacts_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    profile = config_dir / bl.USER_DATA_DIR_NAME
    _temp_profile(config_dir, bl.USER_DATA_DIR_NAME)
    _backdate(profile, 2 * bl.SWEEP_MIN_AGE)
    old_one = _temp_profile(
        config_dir, f"{bl.USER_DATA_DIR_NAME}-12268-1790850954", age=2 * bl.SWEEP_MIN_AGE
    )
    old_two = _temp_profile(
        config_dir, f"{bl.USER_DATA_DIR_NAME}-12268-1790850956", age=2 * bl.SWEEP_MIN_AGE
    )
    fresh = _temp_profile(config_dir, f"{bl.USER_DATA_DIR_NAME}-999-1790850960")
    stranger = _temp_profile(config_dir, "some-other-tool", age=2 * bl.SWEEP_MIN_AGE)
    inner = _temp_profile(profile, "_new", age=2 * bl.SWEEP_MIN_AGE)

    monkeypatch.setattr(bl, "_profile_in_use", lambda path: False)

    assert bl.sweep_stale_fallback_profiles(profile) == 3
    assert not old_one.exists()
    assert not old_two.exists()
    assert not inner.exists(), "profile/_new 是同一族的，也要收"
    assert profile.exists(), "用户那份持久的资料目录永远不许删"
    assert (profile / "Cookies").exists(), "里面的内容更不许动"
    assert fresh.exists(), "刚建出来的多半是别的实例正在用，别碰"
    assert stranger.exists(), "名字不是那副严格模样，一个都不许动"


def test_sweep_fallback_skips_a_dir_still_in_use_and_the_ones_kept(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保留端口仍有响应的目录及显式指定保留的目录。"""
    config_dir = artifacts_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    profile = config_dir / bl.USER_DATA_DIR_NAME
    busy = _temp_profile(config_dir, f"{bl.USER_DATA_DIR_NAME}-7-1000", age=2 * bl.SWEEP_MIN_AGE)
    mine = _temp_profile(config_dir, f"{bl.USER_DATA_DIR_NAME}-7-2000", age=2 * bl.SWEEP_MIN_AGE)
    idle = _temp_profile(config_dir, f"{bl.USER_DATA_DIR_NAME}-7-3000", age=2 * bl.SWEEP_MIN_AGE)

    monkeypatch.setattr(bl, "_profile_in_use", lambda path: path == busy)

    assert bl.sweep_stale_fallback_profiles(profile, keep=[mine]) == 1
    assert busy.exists(), "还有浏览器在用，删了等于把它脚下的目录抽走"
    assert mine.exists(), "这次会话点名要留的不能被自己扫掉"
    assert not idle.exists(), "没人用的那份照删"


def test_sweep_fallback_returns_zero_when_it_cannot_even_look(artifacts_dir: Path) -> None:
    """无法列出配置目录时，清理数为零。"""
    profile = artifacts_dir / "没有这个目录" / bl.USER_DATA_DIR_NAME
    assert bl.sweep_stale_fallback_profiles(profile) == 0


def test_a_config_dir_spare_profile_is_cleaned_up_and_the_persistent_one_is_not(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动失败时清理本次在配置目录中创建的备用资料目录。"""
    edge = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    config_dir = artifacts_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    profile = config_dir / bl.USER_DATA_DIR_NAME
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "Cookies").write_text("用户的登录状态", encoding="utf-8")
    spare = config_dir / f"{bl.USER_DATA_DIR_NAME}-4242-1700000000"

    def fake_popen(args: list[str], **kwargs: object):
        raise _win_error(2, "系统找不到指定的文件。", args[0])

    monkeypatch.setattr(bl.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(edge, profile, timeout=0.5)

    with pytest.raises(bl.BrowserLoginError):
        browser._launch(spare)
    assert not spare.exists(), "配置目录下的备用目录失败时要当场收掉，不再留空壳"

    with pytest.raises(bl.BrowserLoginError):
        browser._launch(profile)
    assert profile.exists(), "用户那份持久资料目录不许记进清单、更不许删"
    assert (profile / "Cookies").read_text(encoding="utf-8") == "用户的登录状态"


def test_a_self_check_profile_is_cleaned_up_by_stop(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关闭自检浏览器时一并清理其临时资料目录。"""
    fake_temp = artifacts_dir / "temp-root"
    fake_temp.mkdir(parents=True, exist_ok=True)
    check_dir = fake_temp / "xdao-browser-check-abc123"
    check_dir.mkdir()

    monkeypatch.setattr(bl.tempfile, "gettempdir", lambda: str(fake_temp))
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(
        bl.subprocess, "Popen", lambda args, **kwargs: _PortWritingPopen(args, **kwargs)
    )
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), check_dir, timeout=5.0)
    browser.fallback_profiles = False  # 自检使用指定的资料目录。
    browser.start()

    assert browser.temp_profile is None, "自检不用临时资料目录，用的是它自己建的那份"
    assert check_dir in browser._temp_dirs, "自检那份也要记进清单，收尾才有人删"
    browser.stop()
    assert not check_dir.exists(), "stop() 得把它收掉（自带重试，不等 browser_check 那一次）"


def test_start_still_reports_a_real_failure(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """与资料目录无关的启动错误应直接报告。"""
    profile = artifacts_dir / "browser-profile"
    attempts: list[Path] = []

    def fake_popen(args: list[str], **kwargs: object) -> _PortWritingPopen:
        chosen = Path(
            next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
        )
        attempts.append(chosen)
        raise _win_error(2, "系统找不到指定的文件。", args[0])

    monkeypatch.setattr(bl.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    info = bl.BrowserInfo("Edge", "msedge.exe")
    browser = bl.LoginBrowser(info, profile, timeout=5.0)
    with pytest.raises(bl.BrowserLoginError):
        browser.start()
    assert len(attempts) == 1, "跟目录无关的错不该换目录重试"
    assert attempts[0] != profile, "第一个候选是新临时目录"


class _DeadBrowserPopen:
    """模拟在写入端口文件前退出的浏览器进程。"""

    def __init__(self, args: list[str], exit_code: int = 21, **kwargs: object) -> None:
        self.args = list(args)
        self.pid = 4321
        self.returncode = exit_code

    def poll(self) -> int:
        return self.returncode

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode


def _fake_browser_info(artifacts_dir: Path, name: str, exe: str) -> bl.BrowserInfo:
    path = artifacts_dir / exe
    path.write_bytes(b"")
    return bl.BrowserInfo(name=name, path=str(path))


def test_dead_on_startup_sees_through_the_wrapped_error() -> None:
    """启动异常可能经多层包装，此处根据错误消息识别。"""
    dead = bl.BrowserLoginError("Edge 刚起来就退出了（退出码 21）")
    assert bl._dead_on_startup(dead)
    assert bl._dead_on_startup(bl.BrowserLoginError("换目录也白搭", dead))
    assert not bl._dead_on_startup(_win_error(2, "系统找不到指定的文件。"))
    assert not bl._dead_on_startup(
        bl.BrowserLoginError("跟启动无关的错", _win_error(2, "系统找不到指定的文件。"))
    )


def test_start_switches_to_the_next_browser_when_the_first_one_dies_at_once(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge 启动后立即退出时，依次尝试其他资料目录和浏览器。"""
    edge = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    chrome = _fake_browser_info(artifacts_dir, "Chrome", "chrome.exe")
    profile = artifacts_dir / "browser-profile"
    launched: list[str] = []

    def fake_popen(args: list[str], **kwargs: object):
        launched.append(args[0])
        if args[0] == edge.path:
            return _DeadBrowserPopen(args)
        return _PortWritingPopen(args, **kwargs)

    monkeypatch.setattr(bl.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "browser_candidates", lambda info=None, env=None: [edge, chrome])
    with bl.LoginBrowser(edge, profile, timeout=5.0) as browser:
        assert browser.port == 9333
        assert browser.info.path == chrome.path, "第一个起不来就该换下一个"
        assert "Chrome" in browser.browser_note
        assert browser.process is not None
    # 所有候选目录均失败后才切换浏览器。
    expected_dirs = 1 + 1 + len(bl.fallback_profile_dirs(profile))
    assert launched.count(edge.path) == expected_dirs, "Edge 该把每个候选目录都试一遍"
    assert launched.count(chrome.path) == 1


def test_start_reports_clearly_when_every_browser_dies_at_once(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """所有候选均失败时，提示可用的其他登录方式。"""
    edge = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    chrome = _fake_browser_info(artifacts_dir, "Chrome", "chrome.exe")

    def fake_popen(args: list[str], **kwargs: object) -> _DeadBrowserPopen:
        return _DeadBrowserPopen(args)

    monkeypatch.setattr(bl.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "browser_candidates", lambda info=None, env=None: [edge, chrome])
    browser = bl.LoginBrowser(edge, artifacts_dir / "browser-profile", timeout=5.0)
    with pytest.raises(bl.BrowserLoginError) as caught:
        browser.start()
    message = str(caught.value)
    assert bl._DEAD_ON_STARTUP_MARKER in message
    assert "直接粘贴饼干登录" in message
    assert "资料目录是否可写" in message
    assert "关掉" not in message
    assert browser.process is None, "试完要收干净，别留一个已经死掉的进程"
    assert browser.temp_profile is None or not browser.temp_profile.exists(), (
        "试完的临时目录也要清掉"
    )


def test_dead_persistent_profile_is_quarantined_after_two_strikes(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """持久目录连续两次启动失败后，将其改名备份，保留原有登录数据。"""
    edge = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    profile = artifacts_dir / "browser-profile"
    profile.mkdir()
    (profile / "Cookies").write_text("用户的登录状态", encoding="utf-8")
    monkeypatch.setattr(bl.subprocess, "Popen", lambda args, **kwargs: _DeadBrowserPopen(args))
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "browser_candidates", lambda info=None, env=None: [edge])
    monkeypatch.setattr(bl, "fresh_profile_dir", lambda: artifacts_dir / "fresh-profile")

    first = bl.LoginBrowser(edge, profile, timeout=0.5)
    with pytest.raises(bl.BrowserLoginError) as caught:
        first.start()
    assert bl._DEAD_ON_STARTUP_MARKER in str(caught.value)
    assert profile.exists(), "第一次只是记一笔，不许动用户的目录"
    assert "改名备份" not in str(caught.value)
    assert bl._dead_profile_strikes(profile) == 1

    second = bl.LoginBrowser(edge, profile, timeout=0.5)
    with pytest.raises(bl.BrowserLoginError) as caught:
        second.start()
    message = str(caught.value)
    assert f"连续 {bl.DEAD_PROFILE_STRIKES} 次启动失败" in message
    assert "原目录已改名备份" in message
    assert not profile.exists(), "第二次该让位了"
    backups = list(artifacts_dir.glob(f"{bl.USER_DATA_DIR_NAME}.damaged-*"))
    assert len(backups) == 1, backups
    assert backups[0].name in message, "要让用户知道东西被搬到哪个名字下面了"
    assert (backups[0] / "Cookies").read_text(encoding="utf-8") == "用户的登录状态"


def test_dead_persistent_profile_is_left_alone_while_a_window_still_uses_it(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """调试端口仍有响应时，保留正在使用的持久目录。"""
    edge = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    profile = artifacts_dir / "browser-profile"
    profile.mkdir()
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: True)
    browser = bl.LoginBrowser(edge, profile)
    assert browser._quarantine_dead_persistent(True) is None
    assert profile.exists()
    assert not list(artifacts_dir.glob(f"{bl.USER_DATA_DIR_NAME}.damaged-*"))
    assert not (profile / bl.DEAD_PROFILE_MARKER).exists(), "这份账也不许记"


def test_our_own_disposable_profile_is_never_quarantined(tmp_path: Path) -> None:
    """自检使用的临时目录由退出清理流程处理，无需改名备份。"""
    fresh = Path(tempfile.mkdtemp(prefix="xdao-browser-check-"))
    try:
        browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), fresh)
        assert browser._quarantine_dead_persistent(True) is None
        assert fresh.exists()
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def test_a_good_start_clears_the_dead_profile_account(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动成功后清除该目录的连续失败记录。"""
    edge = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    profile = artifacts_dir / "browser-profile"
    profile.mkdir()
    assert bl._note_dead_profile_strike(profile, "上次启动刚起来就退出") == 1
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(
        bl.subprocess, "Popen", lambda args, **kwargs: _PortWritingPopen(args, **kwargs)
    )
    browser = bl.LoginBrowser(edge, profile, timeout=5.0)
    assert browser._launch(profile).port == 9333
    assert bl._dead_profile_strikes(profile) == 0
    assert not (profile / bl.DEAD_PROFILE_MARKER).exists()


def test_dead_profile_account_reads_writes_and_clears(tmp_path: Path) -> None:
    """无效计数按零处理，清除操作可重复执行。"""
    profile = tmp_path / "browser-profile"
    profile.mkdir()
    assert bl._dead_profile_strikes(profile) == 0, "没有账就是 0 次"
    (profile / bl.DEAD_PROFILE_MARKER).write_text("读不懂的账\n", encoding="utf-8")
    assert bl._dead_profile_strikes(profile) == 0
    assert bl._note_dead_profile_strike(profile, "刚起来就退出") == 1
    assert bl._dead_profile_strikes(profile) == 1
    assert bl._note_dead_profile_strike(profile) == 2
    bl._clear_dead_profile_strikes(profile)
    assert bl._dead_profile_strikes(profile) == 0
    bl._clear_dead_profile_strikes(profile)


def test_quarantine_only_renames_and_never_overwrites_a_backup(tmp_path: Path) -> None:
    """备份重名时使用新后缀，保留已有备份。"""
    profile = tmp_path / "browser-profile"
    profile.mkdir()
    (profile / "Cookies").write_text("新的", encoding="utf-8")
    taken = tmp_path / "browser-profile.damaged-20261004-010101"
    taken.mkdir()
    (taken / "Cookies").write_text("旧的", encoding="utf-8")

    moved = bl._quarantine_profile_dir(profile, stamp="20261004-010101")

    assert moved == tmp_path / "browser-profile.damaged-20261004-010101-2"
    assert (moved / "Cookies").read_text(encoding="utf-8") == "新的"
    assert (taken / "Cookies").read_text(encoding="utf-8") == "旧的"
    assert not profile.exists()
    # 备份目录须排除在两种自动清理规则之外。
    assert not bl._is_fallback_profile_dir(moved, profile)
    assert not bl._is_temp_profile_dir(moved)
    assert not bl._is_our_profile_dir(moved, profile)


class _StubbornProcess:
    """模拟收到终止请求后仍在运行且等待超时的进程。"""

    pid = 4321

    def __init__(self) -> None:
        self.killed = False

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        raise subprocess.TimeoutExpired(cmd="msedge", timeout=timeout or 0)

    def kill(self) -> None:
        self.killed = True


def test_stop_removes_the_temp_profile_it_used(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关闭浏览器后删除本次使用的临时资料目录。"""
    temp_profile = artifacts_dir / "temp-profile"
    temp_profile.mkdir(parents=True, exist_ok=True)
    (temp_profile / "Cookies").write_bytes(b"x" * 32)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "fresh_profile_dir", lambda: temp_profile)

    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), artifacts_dir / "profile")
    monkeypatch.setattr(
        bl.subprocess,
        "Popen",
        lambda args, **kwargs: _PortWritingPopen(args, **kwargs),
    )
    browser.start()
    assert temp_profile.exists(), "刚起来时目录还在（浏览器正开着它）"

    browser.stop()

    assert not temp_profile.exists(), "关掉浏览器后临时目录要删掉"
    assert browser.temp_profile is None
    assert browser.cleanup_temp_profile() is False, "删过一次就不再是「用到了临时目录」"


def test_cleanup_leaves_a_directory_whose_window_is_still_open(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已有实例接管新窗口后仍会使用该目录，清理前须确认端口已失效。"""
    busy = artifacts_dir / "temp-profile"
    busy.mkdir(parents=True, exist_ok=True)
    (busy / "Cookies").write_bytes("用户的登录状态".encode("utf-8"))
    (busy / "DevToolsActivePort").write_text("60105\n/devtools/browser/live\n", encoding="utf-8")

    def _explode(profile: Path) -> None:
        raise AssertionError(f"还开着的窗不许动：{profile}")

    monkeypatch.setattr(bl, "_profile_in_use", lambda profile: Path(profile) == busy)
    monkeypatch.setattr(bl, "_kill_processes_using_profile", _explode)

    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), artifacts_dir / "profile")
    browser.temp_profile = busy

    assert browser.cleanup_temp_profile() is False, "有窗开着就别删"
    assert busy.exists(), "目录要留在原地"
    assert (busy / "Cookies").read_bytes() == "用户的登录状态".encode("utf-8"), "里面的登录状态不许丢"
    assert busy in browser._temp_dirs, "留在清单里，下次收尾再问一次端口"


def test_cleanup_temp_profile_gives_up_quietly_when_it_cannot_delete(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """临时目录删除失败时保留原始错误。"""
    temp_profile = artifacts_dir / "temp-profile"
    temp_profile.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "TEMP_PROFILE_WAIT", 0.0)
    monkeypatch.setattr(bl.shutil, "rmtree", lambda path, **kwargs: None)

    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), artifacts_dir / "profile")
    browser.temp_profile = temp_profile
    assert browser.cleanup_temp_profile() is False
    assert browser.temp_profile is None


def test_cleanup_temp_profile_skips_a_directory_that_is_gone(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """临时目录不存在时跳过进程查询。"""
    called: list[Path] = []
    monkeypatch.setattr(
        bl, "_kill_processes_using_profile", lambda profile: called.append(profile)
    )

    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), artifacts_dir / "profile")
    assert browser.cleanup_temp_profile() is False, "没用到临时目录时什么都不做"

    browser.temp_profile = artifacts_dir / "nope"
    assert browser.cleanup_temp_profile() is False
    assert called == [], "目录不在就不该去关什么进程"


def test_stop_escalates_to_a_whole_tree_kill(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """渲染和 GPU 子进程也会占用资料文件，等待超时后需结束整个进程树。"""
    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> None:
        commands.append(list(command))

    monkeypatch.setattr(bl, "_IS_WINDOWS", True)
    monkeypatch.setattr(bl.subprocess, "run", fake_run)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), artifacts_dir / "profile")
    browser.process = _StubbornProcess()  # type: ignore[assignment]
    browser.stop()
    assert browser.process is None
    assert commands, "超时后没有去收进程树"
    assert commands[0][:2] == ["taskkill", "/PID"]
    assert "/T" in commands[0] and "/F" in commands[0]


def test_stop_swallows_a_failing_tree_kill(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理异常不应掩盖原始错误。"""

    def boom(command: list[str], **kwargs: object) -> None:
        raise OSError("taskkill 不可用")

    monkeypatch.setattr(bl, "_IS_WINDOWS", True)
    monkeypatch.setattr(bl.subprocess, "run", boom)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), artifacts_dir / "profile")
    browser.process = _StubbornProcess()  # type: ignore[assignment]
    browser.stop()
    assert browser.process is None


def test_kill_process_tree_uses_kill_off_windows(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bl, "_IS_WINDOWS", False)
    process = _StubbornProcess()
    bl._kill_process_tree(process)  # type: ignore[arg-type]
    assert process.killed


def test_cdp_session_enter_connects() -> None:
    """进入上下文管理器时建立连接，失败时立即报告。"""
    with pytest.raises(bl.BrowserLoginError):
        with bl._new_session("ws://127.0.0.1:1/devtools/page/x", timeout=1.0):
            pass


# 粘贴内容解析


@pytest.mark.parametrize(
    "text,expected",
    [
        ("a=1; userhash=ABC12345; b=2", "ABC12345"),
        ("userhash=ABC12345", "ABC12345"),
        ("userhash=ABC12345\n", "ABC12345"),
        ("Set-Cookie: userhash=ABC12345; path=/", "ABC12345"),
        ('userhash="ABC12345"', "ABC12345"),
        ('{"cookie": "ABC12345"}', "ABC12345"),
        ('{"userhash":"ABC12345"}', "ABC12345"),
        ('  "ABC12345"  ', "ABC12345"),
        ("ABC12345", "ABC12345"),
        ("userhash\nABC12345", "ABC12345"),
        ("cookie\tABC12345", "ABC12345"),
    ],
)
def test_parse_userhash_input_accepts_every_paste_shape(
    text: str, expected: str
) -> None:
    assert bl.parse_userhash_input(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "   ", "hello world", "a=1; b=2", "userhash=", "{ not json", "{}"],
)
def test_parse_userhash_input_returns_none_for_junk(text: str) -> None:
    """拒绝无法识别的文本，避免将 HTML 误存为登录信息。"""
    assert bl.parse_userhash_input(text) is None


def test_parse_userhash_input_is_not_fooled_by_markup() -> None:
    assert bl.parse_userhash_input('{"userhash":"ABC12345"}') == "ABC12345"
    assert bl.parse_userhash_input("<div>userhash</div>") is None


@pytest.mark.parametrize(
    "value",
    ["ABC12345", "abcdefgh", "Ab3_-9", "123456"],
)
def test_looks_like_userhash_accepts_opaque_tokens(value: str) -> None:
    assert bl.looks_like_userhash(value)


@pytest.mark.parametrize(
    "value",
    ["", "abc", "ABC 12345", "ABC;12345", "ABC12345\n", "饼干饼干饼干", "ABC\t12345"],
)
def test_looks_like_userhash_rejects_everything_else(value: str) -> None:
    assert not bl.looks_like_userhash(value)


@pytest.mark.parametrize(
    "value",
    [
        # 兼容百分号转义。
        "D-%91%04%02%12%F8%B8E9",
        # 模拟解码后混有替换字符、高位字节和控制字符的文本。
        "D-\x91\x04\x02\x12\xf8\xb8E9",
        "\u00d2\u00ea\x04\x02\x12\xf8",
        "\ufffd\ufffdD-%91%04",
    ],
)
def test_looks_like_userhash_keeps_values_that_are_not_plain_ascii(value: str) -> None:
    """非 ASCII 输入的有效性由服务端判断。"""
    assert bl.looks_like_userhash(value)


@pytest.mark.parametrize(
    "value",
    [
        "并没有权限访问这块饼干",
        "<div>userhash</div>",
        "userhash：这块饼干已经过期了",
        "饼干 列表 请 重新登录",
    ],
)
def test_looks_like_userhash_still_rejects_page_text(value: str) -> None:
    """即使允许高位字节，也应拒绝完整的自然语言句子。"""
    assert not bl.looks_like_userhash(value)


# 饼干应用流程


COOKIE_LIST_URL = bl.COOKIE_SITE + bl.COOKIE_LIST_PATH


def test_build_find_apply_script_reads_the_page_without_requesting_anything() -> None:
    """识别页面状态时只读取当前文档，避免轮询触发网络请求。"""
    script = bl.build_find_apply_script()
    assert script.strip()
    for piece in (
        "location.href",
        "document.querySelectorAll('a[href]')",
        "getElementById('href')",
        "meta[http-equiv=\"refresh\" i]",
        "switchTo",
        "export",
        "new URL(raw, location.href).href",
    ):
        assert piece in script, piece
    assert "fetch(" not in script
    assert "XMLHttpRequest" not in script
    assert "DOMParser" not in script
    # 去除已有的 .html 后缀，避免重复拼接。
    assert r"Cookie\/(?:switchTo|export)\/id\/" in script
    assert r"replace(/\.html$/i, '')" in script
    # 列表按申请顺序排列。
    assert "state.ids[state.ids.length - 1]" in script
    # 兼容不含链接的表格。
    assert "querySelectorAll('tr')" in script
    assert "cells[1].textContent" in script


def test_build_find_apply_script_points_at_the_cookie_interfaces() -> None:
    script = bl.build_find_apply_script()
    assert '"https://www.nmbxd1.com/Member/User/Cookie/"' in script
    assert "switchTo/id/" in script


def test_build_find_apply_script_reports_a_countdown_page() -> None:
    """识别自动跳转的倒计时页，避免将过渡页面误判为最终页面。"""
    script = bl.build_find_apply_script()
    assert "countdown" in script
    assert "等待时间" in script
    # 检查实际判断条件，避免仅匹配脚本注释。
    assert "state.countdown = /等待时间|自动" in script
    assert "state.jump || state.countdown" in script


class _ScriptedSession:
    """模拟页面切换和登录状态变化。导航后按新地址返回预设的文档状态。"""

    def __init__(
        self,
        pages: dict | None = None,
        cookies: list[dict] | None = None,
        *,
        export_text: str = "",
        url: str = "",
    ) -> None:
        # 两个容器参数顺序颠倒时，dict() 和 list() 仍可能接受输入。
        assert pages is None or isinstance(pages, dict), "pages 要传「地址 → 页面状态」的字典"
        assert cookies is None or isinstance(cookies, list), "cookies 要传饼干表（列表）"
        self.pages: dict[str, dict] = dict(pages or {})
        self.cookies: list[dict] = list(cookies or [])
        self.export_text = export_text
        self.url = url
        self.navigations: list[str] = []
        self.cookie_reads: list[list[str] | None] = []
        self.evaluations: list[str] = []
        # 不按地址过滤的模拟结果默认为空，避免影响仅指定按地址查询结果的用例。
        self.all_cookies: list[dict] = []
        self.read_all_error: Exception | None = None
        self.all_cookie_reads: int = 0
        # 分别模拟不同接口的返回结果，便于验证合并和去重。
        self.storage_cookies: list[dict] = []
        self.read_storage_error: Exception | None = None
        self.storage_cookie_reads: int = 0
        # 不同浏览器上下文的测试数据相互独立。
        self.context_cookies: dict[str, list[dict]] = {}
        # 未登记的地址模拟请求受限或文档切换。
        self.fetch_pages: dict[str, dict] = {}
        self.user_agent = ""
        # 页面可见的模拟数据。
        self.document_cookie = ""
        self.document_cookie_error: Exception | None = None
        # 未指定目标列表时，默认仅有当前页面。
        self.page_targets: list[dict] | None = None

    def call(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        assert method == "Page.navigate", method
        self.url = str((params or {}).get("url") or "")
        self.navigations.append(self.url)
        return {}

    def current_url(self) -> str:
        return self.url

    def read_cookies(self, urls: list[str] | None = None) -> list[dict]:
        self.cookie_reads.append(list(urls) if urls else None)
        return list(self.cookies)

    def read_all_cookies(self) -> list[dict]:
        self.all_cookie_reads += 1
        if self.read_all_error is not None:
            raise self.read_all_error
        # 合并模拟结果时保留分区差异。
        merged = list(self.all_cookies)
        seen = {
            (
                str(item.get("name")),
                str(item.get("domain")),
                str(item.get("path")),
                json.dumps(item.get("partitionKey") or "", sort_keys=True),
            )
            for item in merged
        }
        for item in self.storage_cookies:
            key = (
                str(item.get("name")),
                str(item.get("domain")),
                str(item.get("path")),
                json.dumps(item.get("partitionKey") or "", sort_keys=True),
            )
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
        return merged

    def read_storage_cookies(self, browser_context_id: str = "") -> list[dict]:
        self.storage_cookie_reads += 1
        if self.read_storage_error is not None:
            raise self.read_storage_error
        if browser_context_id:
            # 默认不创建额外的浏览器上下文。
            return [dict(item) for item in self.context_cookies.get(browser_context_id, [])]
        return list(self.storage_cookies)

    def browser_context_ids(self) -> list[str]:
        """以测试数据中的键作为额外上下文的标识。"""
        return list(self.context_cookies)

    def list_page_targets(self) -> list[dict]:
        if self.page_targets is not None:
            return [dict(item) for item in self.page_targets]
        return [{"url": self.url, "type": "page"}]

    def evaluate(self, expression: str, await_promise: bool = False) -> str:
        self.evaluations.append(expression)
        if expression == bl.build_find_apply_script():
            return json.dumps(self.pages.get(self.url, {"url": self.url, "kind": "other"}))
        if expression == "document.readyState":
            return "complete"
        if expression == "navigator.userAgent":
            return self.user_agent
        if expression.startswith("(async"):
            # 缺少预设响应时模拟页面请求失败。
            _, sep, rest = expression.partition('fetch("')
            asked = rest.split('"', 1)[0] if sep else ""
            if asked not in self.fetch_pages:
                raise AssertionError(f"未登记的页面内 fetch：{asked}")
            return json.dumps(self.fetch_pages[asked])
        if expression == "location.href":
            return self.url
        if expression.startswith("document.body"):
            return self.export_text
        if expression == "document.cookie":
            if self.document_cookie_error is not None:
                raise self.document_cookie_error
            return self.document_cookie
        raise AssertionError(f"意料之外的脚本：{expression[:60]}")


def _login_page_state() -> dict:
    return {"url": bl.LOGIN_URL, "login": True, "jump": "", "kind": "login", "ids": []}


def _list_page_state(*ids: str) -> dict:
    newest = ids[-1]
    return {
        "url": COOKIE_LIST_URL,
        "login": False,
        "jump": "",
        "kind": "list",
        "ids": list(ids),
        "href": f"{bl.COOKIE_SITE}/Member/User/Cookie/switchTo/id/{newest}.html",
    }


def test_fetch_leaf_cookie_never_navigates_a_page_that_is_still_a_login_form() -> None:
    """轮询期间保留登录表单，避免打断用户输入验证码。"""
    session = _ScriptedSession({bl.LOGIN_URL: _login_page_state()}, url=bl.LOGIN_URL)
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.navigated is False
    assert session.navigations == []
    assert "登录" in result.detail


def test_fetch_leaf_cookie_applies_the_newest_cookie_and_reads_it_back() -> None:
    """检查应用最新条目后的浏览器登录状态。"""
    applied = f"{bl.COOKIE_SITE}/Member/User/Cookie/switchTo/id/bbb.html"
    session = _ScriptedSession(
        {bl.LOGIN_URL: _login_page_state(), COOKIE_LIST_URL: _list_page_state("aaa", "bbb")},
        [{"name": "userhash", "value": "ABC12345", "domain": ".nmbxd1.com"}],
        url=COOKIE_LIST_URL,
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345"
    assert result.navigated is True
    assert applied in session.navigations
    assert result.detail == ""
    assert session.cookie_reads and len(session.cookie_reads[-1] or []) >= 3


def test_fetch_leaf_cookie_goes_to_the_cookie_list_when_the_user_is_elsewhere() -> None:
    """当前页面不含列表时，允许导航到列表页。"""
    index = f"{bl.COOKIE_SITE}/"
    session = _ScriptedSession(
        {index: {"url": index, "kind": "other", "ids": []}, COOKIE_LIST_URL: _list_page_state("ccc")},
        [{"name": "userhash", "value": "ABC12345"}],
        url=index,
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345"
    assert session.navigations[0] == COOKIE_LIST_URL


def test_fetch_leaf_cookie_follows_the_sites_own_jump_page() -> None:
    """站点的跳转提示由页面脚本处理，需区分过渡页和最终页面。"""
    landed = f"{bl.COOKIE_SITE}/Member/User/Cookie/index.html?ok=1"
    session = _ScriptedSession(
        {
            bl.LOGIN_URL: {"url": bl.LOGIN_URL, "kind": "jump", "jump": landed, "ids": []},
            landed: _list_page_state("zzz"),
        },
        [{"name": "userhash", "value": "ABC12345"}],
        url=bl.LOGIN_URL,
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345"
    assert session.navigations[0] == landed


def test_fetch_leaf_cookie_reports_the_jump_back_to_the_login_page() -> None:
    """跳转后回到登录页时记录已发生的导航，避免界面反复重试。"""
    session = _ScriptedSession(
        {
            COOKIE_LIST_URL: {
                "url": COOKIE_LIST_URL,
                "kind": "jump",
                "jump": bl.LOGIN_URL,
                "ids": [],
            },
            bl.LOGIN_URL: _login_page_state(),
        },
        url=COOKIE_LIST_URL,
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.navigated is True
    assert "登录页" in result.detail
    assert session.navigations == [bl.LOGIN_URL]


def test_fetch_leaf_cookie_says_so_when_the_account_has_no_cookie_yet() -> None:
    """空列表应提示用户如何申请饼干。"""
    session = _ScriptedSession(
        {COOKIE_LIST_URL: {"url": COOKIE_LIST_URL, "kind": "empty", "ids": [], "rows": 0}},
        url=COOKIE_LIST_URL,
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.navigated is True
    assert "饼干" in result.detail


def test_fetch_leaf_cookie_reports_a_list_shape_it_does_not_understand() -> None:
    """列表格式未知时，报告已识别的行数和链接数。"""
    session = _ScriptedSession(
        {
            COOKIE_LIST_URL: {
                "url": COOKIE_LIST_URL,
                "kind": "list",
                "ids": [],
                "rows": 3,
                "links": 0,
            }
        },
        url=COOKIE_LIST_URL,
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value is None
    assert "3 行" in result.detail


def test_fetch_leaf_cookie_falls_back_to_the_page_text_of_the_export_view() -> None:
    """验证导出页面的三种模拟响应格式。"""
    export_url = f"{bl.COOKIE_SITE}/Member/User/Cookie/export/id/aaa.html"
    session = _ScriptedSession(
        {COOKIE_LIST_URL: _list_page_state("aaa")},
        [],
        export_text='{"cookie": "ABC12345"}',
        url=COOKIE_LIST_URL,
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345"
    assert export_url in session.navigations


class _SiteHoppingSession(_ScriptedSession):
    """模拟不提供目标链接、倒计时结束后自动跳转的页面。"""

    def __init__(
        self,
        countdown_url: str,
        countdown_state: dict,
        landed_url: str,
        landed_state: dict,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.countdown_url = countdown_url
        self.countdown_state = countdown_state
        self.landed_url = landed_url
        self.landed_state = landed_state
        self.countdown_reads = 0

    def evaluate(self, expression: str, await_promise: bool = False) -> str:
        if expression == bl.build_find_apply_script() and self.url == self.countdown_url:
            self.countdown_reads += 1
            if self.countdown_reads == 1:
                return json.dumps(self.countdown_state)
            # 模拟页面跳转完成后的状态更新。
            self.url = self.landed_url
            self.pages[self.landed_url] = self.landed_state
            self.cookies = [{"name": "userhash", "value": "ABC12345", "domain": ".nmbxd1.com"}]
            return json.dumps(self.landed_state)
        return super().evaluate(expression, await_promise)


def _countdown_state(url: str) -> dict:
    return {"url": url, "login": False, "jump": "", "countdown": True, "kind": "jump", "ids": []}


def test_fetch_leaf_cookie_waits_for_the_sites_own_countdown_page(monkeypatch) -> None:
    """等待倒计时页面完成跳转，避免过早离开当前页面。"""
    monkeypatch.setattr(bl, "NAVIGATE_POLL", 0.01)
    switch_url = f"{bl.COOKIE_SITE}/Member/User/Cookie/switchTo/id/aaa.html"
    landed_url = f"{bl.COOKIE_SITE}/Member/User/Index/index.html"
    session = _SiteHoppingSession(
        switch_url,
        _countdown_state(switch_url),
        landed_url,
        {"url": landed_url, "login": False, "jump": "", "kind": "other", "ids": []},
        pages={COOKIE_LIST_URL: _list_page_state("aaa")},
        url=COOKIE_LIST_URL,
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345"
    assert result.navigated is True
    assert session.countdown_reads >= 2, "倒计时页只读了一眼就走了"
    assert switch_url in session.navigations
    export_url = f"{bl.COOKIE_SITE}/Member/User/Cookie/export/id/aaa.html"
    assert export_url not in session.navigations, "还没等站点跳完就把标签页拽去导出页了"


def test_fetch_leaf_cookie_gives_up_on_a_countdown_page_that_never_lands(monkeypatch) -> None:
    """倒计时页面没有跳转时，等待时间不超过 JUMP_WAIT_SECONDS。"""
    monkeypatch.setattr(bl, "JUMP_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(bl, "NAVIGATE_POLL", 0.01)
    monkeypatch.setattr(bl, "COOKIE_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(bl, "COOKIE_WAIT_POLL", 0.01)
    switch_url = f"{bl.COOKIE_SITE}/Member/User/Cookie/switchTo/id/aaa.html"
    session = _ScriptedSession(
        {COOKIE_LIST_URL: _list_page_state("aaa"), switch_url: _countdown_state(switch_url)},
        [],
        url=COOKIE_LIST_URL,
    )
    started = time.monotonic()
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value is None
    assert time.monotonic() - started < 5.0, "等那一页等太久了"
    assert result.detail == "应用饼干后仍未读取到登录信息。请在当前窗口重新登录。"


class _LateJarSession(_ScriptedSession):
    """模拟页面跳转结束后登录状态延迟更新。"""

    def __init__(self, put_on_read: int, **kwargs) -> None:
        super().__init__(**kwargs)
        self.put_on_read = put_on_read

    def read_cookies(self, urls: list[str] | None = None) -> list[dict]:
        if len(self.cookie_reads) + 1 >= self.put_on_read:
            self.cookies = [{"name": "userhash", "value": "ABC12345", "domain": ".nmbxd1.com"}]
        return super().read_cookies(urls)


def test_fetch_leaf_cookie_keeps_looking_for_the_cookie_to_land(monkeypatch) -> None:
    """登录状态在第三次检查时才更新，首次结果为空时应继续等待。"""
    monkeypatch.setattr(bl, "COOKIE_WAIT_POLL", 0.01)
    session = _LateJarSession(
        3, pages={COOKIE_LIST_URL: _list_page_state("aaa")}, url=COOKIE_LIST_URL
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345"
    assert len(session.cookie_reads) >= 3, "只读了一眼饼干罐"


def test_fetch_leaf_cookie_keeps_trying_after_the_page_was_bounced_to_login() -> None:
    """站点自动返回登录页后，waiting_for_login=False 允许继续检查列表。"""
    session = _ScriptedSession(
        {bl.LOGIN_URL: _login_page_state(), COOKIE_LIST_URL: _login_page_state()},
        [],
        url=bl.LOGIN_URL,
    )
    result = bl.fetch_leaf_cookie(session, waiting_for_login=False)  # type: ignore[arg-type]
    assert result.value is None
    assert result.navigated is True
    assert COOKIE_LIST_URL in session.navigations, "被弹回登录页之后连试都不试了"
    assert "登录" in result.detail

    # 默认保留正在编辑的登录表单。
    quiet = _ScriptedSession({bl.LOGIN_URL: _login_page_state()}, url=bl.LOGIN_URL)
    assert bl.fetch_leaf_cookie(quiet).navigated is False  # type: ignore[arg-type]
    assert quiet.navigations == []


def test_fetch_leaf_cookie_with_navigate_false_only_relooks_at_the_jar() -> None:
    """只读模式检查页面和本地状态，保留当前标签页。"""
    on_login = _ScriptedSession(
        {bl.LOGIN_URL: _login_page_state()}, url=bl.LOGIN_URL
    )
    result = bl.fetch_leaf_cookie(on_login, navigate=False)  # type: ignore[arg-type]
    assert result.value is None
    assert result.navigated is False
    assert on_login.navigations == []
    assert on_login.cookie_reads, "没读饼干罐"
    # 只读模式仍需区分等待用户登录与登录信息缺失。
    assert result.detail == "请在当前浏览器窗口完成 X 岛登录。"

    elsewhere = "https://www.nmbxd1.com/Member/User/Index/index.html"
    on_home = _ScriptedSession(
        {elsewhere: {"url": elsewhere, "kind": "other", "ids": []}}, url=elsewhere
    )
    detail = bl.fetch_leaf_cookie(on_home, navigate=False).detail  # type: ignore[arg-type]
    assert detail == "尚未读取到登录信息。若页面显示已登录，请刷新后重试。"
    assert on_home.navigations == []

    ready = _ScriptedSession(cookies=[{"name": "userhash", "value": "ABC12345"}], url=bl.LOGIN_URL)
    assert bl.fetch_leaf_cookie(ready, navigate=False).value == "ABC12345"  # type: ignore[arg-type]
    assert ready.navigations == []


def test_fetch_leaf_cookie_will_not_work_on_a_page_outside_the_site() -> None:
    """离开站点时不要导航或在提示中显示用户正在访问的地址。"""
    outside = "https://example.com/"
    session = _ScriptedSession(
        {outside: {"url": outside, "kind": "other", "ids": []}}, url=outside
    )
    result = bl.fetch_leaf_cookie(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.navigated is False
    assert session.navigations == []
    assert result.detail == "请在当前浏览器窗口返回 X 岛登录页。"


def test_fetch_leaf_cookie_reports_a_broken_session_instead_of_raising() -> None:
    """浏览器通信失败时返回固定说明，不暴露底层异常内容。"""

    class Broken:
        def current_url(self) -> str:
            raise bl.CdpError("连接断了")

        def evaluate(self, expression: str, await_promise: bool = False) -> str:
            raise bl.CdpError("连接断了")

        def call(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
            raise bl.CdpError("连接断了")

        def read_cookies(self, urls: list[str] | None = None) -> list[dict]:
            raise bl.CdpError("连接断了")

    result = bl.fetch_leaf_cookie(Broken())  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "无法与登录窗口通信。请确认窗口仍然打开。"
    # 兼容仅返回值的接口。
    assert bl.apply_leaf_cookie(Broken()) is None  # type: ignore[arg-type]


def test_read_site_cookies_hands_back_the_whole_jar() -> None:
    """界面需保留完整的站点会话条目，供 HTTP 客户端使用。"""
    session = _ScriptedSession(
        cookies=[
            {"name": "PHPSESSID", "value": "abc123", "domain": ".nmbxd1.com"},
            {"name": "userhash", "value": "ABC12345", "domain": ".nmbxd1.com"},
        ],
        url=bl.LOGIN_URL,
    )
    cookies = bl.read_site_cookies(session)  # type: ignore[arg-type]
    assert [item["name"] for item in cookies] == ["PHPSESSID", "userhash"]
    assert session.cookie_reads, "没读饼干罐"
    assert session.cookie_reads[0], "读饼干要把问的地址带上（只看域名看不到路径限定的那块）"
    assert session.navigations == []


def test_read_site_cookies_raises_so_the_caller_can_say_what_happened() -> None:
    """会话连接异常应传递给界面，避免将读取失败误判为未登录。"""

    class Broken:
        def current_url(self) -> str:
            raise bl.CdpError("连接断了")

        def read_cookies(self, urls: list[str] | None = None) -> list[dict]:
            raise bl.CdpError("连接断了")

    with pytest.raises(bl.CdpError):
        bl.read_site_cookies(Broken())  # type: ignore[arg-type]


def test_read_site_cookies_keeps_an_empty_jar_as_an_empty_list() -> None:
    """成功返回空结果表示尚未登录，需要与读取失败区分。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    assert bl.read_site_cookies(session) == []  # type: ignore[arg-type]


def test_read_site_cookies_merges_what_the_address_filtered_read_missed() -> None:
    """按地址过滤遗漏的条目应出现在合并结果中。"""
    hidden = {
        "name": "userhash",
        "value": "D-9691%04%02abc",
        "domain": "www.nmbxd1.com",
        "path": "/",
    }
    session = _ScriptedSession(
        cookies=[{"name": "memberUserspapapa", "value": "G%C8%8D", "domain": ".nmbxd1.com"}],
        url=bl.LOGIN_URL,
    )
    session.all_cookies = [
        dict(hidden),
        {"name": "memberUserspapapa", "value": "G%C8%8D", "domain": ".nmbxd1.com"},
        # 合并所有域的结果时排除其他站点的条目。
        {"name": "sid", "value": "xyz", "domain": ".example.com"},
    ]
    cookies = bl.read_site_cookies(session)  # type: ignore[arg-type]
    names = [item["name"] for item in cookies]
    assert names == ["memberUserspapapa", "userhash"], names
    assert bl.userhash_from_cookies(cookies) == "D-9691%04%02abc"
    assert session.all_cookie_reads == 1, "整罐读该问一次"


def test_read_site_cookies_survives_a_broken_whole_jar_read() -> None:
    """补充查询失败时保留按地址查询的结果。"""
    session = _ScriptedSession(
        cookies=[{"name": "PHPSESSID", "value": "abc123", "domain": ".nmbxd1.com"}],
        url=bl.LOGIN_URL,
    )
    session.read_all_error = bl.CdpError("浏览器不认 getAllCookies")
    cookies = bl.read_site_cookies(session)  # type: ignore[arg-type]
    assert [item["name"] for item in cookies] == ["PHPSESSID"]


def _unconnected_session(answers: dict) -> tuple["cdp.CDPSession", list[str]]:
    """用预设响应替代会话调用，避免建立网络连接。"""
    session = cdp.CDPSession("ws://127.0.0.1:1/devtools/page/probe")
    asked: list[str] = []

    def fake_call(method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        asked.append(method)
        answer = answers[method]
        if isinstance(answer, Exception):
            raise answer
        return answer

    session.call = fake_call  # type: ignore[method-assign]
    return session, asked


def _partitioned_userhash(value: str = "D-9691%04%02abc", top: str = "https://www.nmbxd1.com") -> dict:
    return {
        "name": "userhash",
        "value": value,
        "domain": ".nmbxd1.com",
        "path": "/",
        "secure": True,
        "partitionKey": {"topLevelSite": top},
    }


def test_read_all_cookies_merges_the_storage_read_for_partitioned_cookies() -> None:
    """不同浏览器接口返回的条目可能不同，应取并集并去重。"""
    shared = {"name": "PHPSESSID", "value": "S", "domain": ".nmbxd1.com", "path": "/"}
    member = {"name": "memberUserspapapa", "value": "M", "domain": ".nmbxd1.com", "path": "/"}
    session, asked = _unconnected_session(
        {
            "Network.getAllCookies": {"cookies": [shared, member]},
            "Storage.getCookies": {"cookies": [dict(shared), _partitioned_userhash()]},
        }
    )
    merged = session.read_all_cookies()
    assert asked == ["Network.getAllCookies", "Storage.getCookies"], "两条老路都要问"
    assert [item["name"] for item in merged] == ["PHPSESSID", "memberUserspapapa", "userhash"]
    assert bl.userhash_from_cookies(merged) == "D-9691%04%02abc"


def test_read_all_cookies_keeps_the_surviving_read_when_one_side_fails() -> None:
    """一种查询失败时保留另一种查询的有效结果。"""
    session, asked = _unconnected_session(
        {
            "Network.getAllCookies": cdp.CdpError("浏览器不认 getAllCookies"),
            "Storage.getCookies": {"cookies": [_partitioned_userhash("ABCDEF12")]},
        }
    )
    assert [item["name"] for item in session.read_all_cookies()] == ["userhash"]
    assert asked == ["Network.getAllCookies", "Storage.getCookies"]


def test_read_all_cookies_raises_only_when_both_reads_fail() -> None:
    """两次查询都失败时传播首次异常。"""
    session, _ = _unconnected_session(
        {
            "Network.getAllCookies": cdp.CdpError("认不得这个命令"),
            "Storage.getCookies": cdp.CdpError("这条也认不得"),
        }
    )
    with pytest.raises(cdp.CdpError, match="认不得这个命令"):
        session.read_all_cookies()


def test_read_all_cookies_keeps_two_partitions_of_one_name_apart() -> None:
    """同名、同域、同路径的条目可能属于不同分区，去重时应保留分区差异。"""
    session, _ = _unconnected_session(
        {
            "Network.getAllCookies": {"cookies": []},
            "Storage.getCookies": {
                "cookies": [
                    _partitioned_userhash("AAAA1111", "https://a.example"),
                    _partitioned_userhash("BBBB2222", "https://b.example"),
                ]
            },
        }
    )
    assert len(session.read_all_cookies()) == 2


def test_read_site_cookies_takes_a_userhash_only_the_storage_read_sees() -> None:
    """检查仅由单一接口返回的模拟条目是否保留在合并结果中。"""
    session = _ScriptedSession(
        cookies=[], url=bl.COOKIE_SITE + "/Member/User/Cookie/index.html"
    )
    session.storage_cookies = [_partitioned_userhash()]
    cookies = bl.read_site_cookies(session)  # type: ignore[arg-type]
    assert [item["name"] for item in cookies] == ["userhash"]
    assert bl.read_userhash_cookie(session) == "D-9691%04%02abc"  # type: ignore[arg-type]


def test_jar_forensics_names_the_storage_read_apart_from_the_network_one() -> None:
    """诊断中应能区分各接口的结果，不记录条目值。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    session.all_cookies = [
        {"name": "PHPSESSID", "value": "S1", "domain": ".nmbxd1.com", "path": "/"}
    ]
    session.storage_cookies = [
        {"name": "PHPSESSID", "value": "S1", "domain": ".nmbxd1.com", "path": "/"},
        _partitioned_userhash("STORAGE-SECRET"),
    ]
    line = bl.jar_forensics(session)  # type: ignore[arg-type]
    assert "整罐读=PHPSESSID、userhash" in line, line
    assert "存储读=PHPSESSID、userhash" in line, line
    assert "全罐=2" in line, line
    assert "原始userhash=1块（域=.nmbxd1.com路=/分区）" in line, line
    assert "合并=" in line and "userhash" in line.split("合并=")[1], line
    assert "STORAGE-SECRET" not in line


def test_read_userhash_cookie_finds_a_userhash_only_the_whole_jar_sees() -> None:
    """只读检查也应使用合并后的结果。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    session.all_cookies = [
        {"name": "userhash", "value": "ABCDEF12", "domain": ".nmbxd1.com", "path": "/"}
    ]
    assert bl.read_userhash_cookie(session) == "ABCDEF12"  # type: ignore[arg-type]


def test_parse_document_cookie_keeps_equals_inside_values() -> None:
    """解析键值对时保留值中的等号。"""
    entries = bl.parse_document_cookie(
        'userhash=D-abc==; PHPSESSID=s1 ; =novalue; noequals',
        "www.nmbxd1.com",
    )
    assert entries == [
        {"name": "userhash", "value": "D-abc==", "domain": "www.nmbxd1.com", "path": "/"},
        {"name": "PHPSESSID", "value": "s1", "domain": "www.nmbxd1.com", "path": "/"},
    ]


def test_read_site_cookies_adds_the_page_js_view_when_cdp_reads_miss_it() -> None:
    """页面可见但其他查询遗漏的条目也应计入合并结果。"""
    session = _ScriptedSession(cookies=[], url=bl.COOKIE_SITE + "/Member/User/Cookie/index.html")
    session.document_cookie = "userhash=D-9691%04%02abc; PHPSESSID=sess1"
    cookies = bl.read_site_cookies(session)  # type: ignore[arg-type]
    assert [item["name"] for item in cookies] == ["userhash", "PHPSESSID"]
    assert cookies[0]["domain"] == "www.nmbxd1.com"
    assert bl.userhash_from_cookies(cookies) == "D-9691%04%02abc"
    assert bl.read_userhash_cookie(session) == "D-9691%04%02abc"  # type: ignore[arg-type]


def test_page_js_view_is_skipped_when_the_tab_is_off_site() -> None:
    """站外页面不得执行读取登录信息的脚本。"""
    session = _ScriptedSession(cookies=[], url="https://example.com/elsewhere")
    session.document_cookie = "userhash=D-NOPE12345"
    assert bl.read_site_cookies(session) == []  # type: ignore[arg-type]
    assert "document.cookie" not in session.evaluations


def test_page_js_view_never_breaks_the_main_reads() -> None:
    """文档切换导致页面读取失败时，保留已有结果。"""
    session = _ScriptedSession(
        cookies=[{"name": "PHPSESSID", "value": "abc123", "domain": ".nmbxd1.com"}],
        url=bl.LOGIN_URL,
    )
    session.document_cookie_error = bl.CdpError("页面正在换文档")
    cookies = bl.read_site_cookies(session)  # type: ignore[arg-type]
    assert [item["name"] for item in cookies] == ["PHPSESSID"]


def test_page_js_entries_dedup_against_the_cdp_ones() -> None:
    """不同来源返回相同条目时，合并结果只保留一条。"""
    session = _ScriptedSession(
        cookies=[
            {"name": "PHPSESSID", "value": "abc", "domain": "www.nmbxd1.com", "path": "/"}
        ],
        url=bl.LOGIN_URL,
    )
    session.document_cookie = "PHPSESSID=abc"
    cookies = bl.read_site_cookies(session)  # type: ignore[arg-type]
    assert [item["name"] for item in cookies] == ["PHPSESSID"]


def test_jar_forensics_lines_up_the_reads_and_never_leaks_values() -> None:
    """运行日志可能随截图公开，诊断摘要只列名称，不记录凭据值。"""
    session = _ScriptedSession(
        cookies=[{"name": "PHPSESSID", "value": "SESS-SECRET-1", "domain": ".nmbxd1.com"}],
        url=bl.COOKIE_SITE + "/Member/User/Cookie/index.html",
    )
    session.all_cookies = [
        {"name": "PHPSESSID", "value": "SESS-SECRET-1", "domain": ".nmbxd1.com"},
        {"name": "memberUserspapapa", "value": "MEMBER-SECRET-2", "domain": ".nmbxd1.com"},
        {"name": "unrelated", "value": "X", "domain": ".example.com"},
    ]
    session.document_cookie = "userhash=HASH-SECRET-3; PHPSESSID=SESS-SECRET-1"
    line = bl.jar_forensics(session)  # type: ignore[arg-type]
    assert "挂=https://www.nmbxd1.com/Member/User/Cookie/index.html" in line
    assert "页=1（https://www.nmbxd1.com/Member/User/Cookie/index.html）" in line, \
        "默认替身就一页，页= 段要把「此刻有几页、挂在哪」写出来（v0.13.36）"
    assert "｜罐=" not in line, "没传罐名不许凭空造一段"
    assert "按地址读=PHPSESSID" in line
    assert "整罐读=PHPSESSID、memberUserspapapa" in line
    assert "unrelated" not in line, "别家域名的饼干不许进对账"
    assert "全罐=3" in line, "不滤域的原始条数（分清「真没有」和「被过滤吃掉」）"
    assert "原始userhash=无" in line
    assert "页面JS=userhash、PHPSESSID" in line
    assert "合并=" in line and "userhash" in line.split("合并=")[1]
    for secret in ("HASH-SECRET-3", "SESS-SECRET-1", "MEMBER-SECRET-2"):
        assert secret not in line, f"对账行漏了饼干值：{secret}"


def test_jar_forensics_names_the_jar_and_a_userhash_the_domain_filter_ate() -> None:
    """诊断摘要包含资料目录标识、条目总数及分区属性，隐藏敏感值。"""
    session = _ScriptedSession(
        cookies=[{"name": "PHPSESSID", "value": "S1", "domain": ".nmbxd1.com"}],
        url=bl.COOKIE_SITE + "/Member/User/Index/login.html",
    )
    session.all_cookies = [
        {"name": "PHPSESSID", "value": "S1", "domain": ".nmbxd1.com"},
        {
            "name": "userhash", "value": "RAW-SECRET", "domain": ".other.example",
            "path": "/forum", "httpOnly": True, "partitionKey": "https://nmbxd1.com",
        },
    ]
    line = bl.jar_forensics(
        session, jar_tag="xdao-export-browser-profile-4321-1727000000123-0"
    )  # type: ignore[arg-type]
    assert "罐=xdao-export-browser-profile-4321" in line
    assert "全罐=2" in line
    assert "整罐读=PHPSESSID" in line, "别家域照旧不进名单"
    assert "原始userhash=1块（域=.other.example路=/forumHttpOnly分区）" in line
    assert "userhash" not in line.split("合并=")[1], "合并读按域过滤，这块不吃"
    assert "RAW-SECRET" not in line


def test_jar_forensics_reports_broken_reads_instead_of_raising() -> None:
    """某项查询失败时在摘要中标记该项，保留其余结果。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    session.read_all_error = bl.CdpError("浏览器不认 getAllCookies")
    line = bl.jar_forensics(session)  # type: ignore[arg-type]
    assert "整罐读=出错（CdpError）" in line
    assert "按地址读=空" in line


def test_jar_forensics_shows_every_attachable_tab_right_now() -> None:
    """诊断信息列出页面数量和地址，以区分当前连接页与其余标签。"""
    session = _ScriptedSession(
        cookies=[{"name": "PHPSESSID", "value": "SESS-VAL", "domain": ".nmbxd1.com"}],
        url=bl.COOKIE_SITE + "/Member/User/Cookie/index.html",
    )
    session.page_targets = [
        {"url": bl.LOGIN_URL, "type": "page"},
        {"url": bl.COOKIE_SITE + "/Member/User/Cookie/index.html", "type": "page"},
    ]
    line = bl.jar_forensics(session)  # type: ignore[arg-type]
    assert (
        "页=2（https://www.nmbxd1.com/Member/User/Index/login.html｜"
        "https://www.nmbxd1.com/Member/User/Cookie/index.html）"
    ) in line, line
    assert "SESS-VAL" not in line, "对账行永远不许带饼干值"


def test_jar_forensics_says_so_when_the_tab_reader_is_missing() -> None:
    """会话不支持页面查询时，诊断信息应标记该项不可读。"""
    import types

    session = types.SimpleNamespace(current_url=lambda: bl.LOGIN_URL)
    line = bl.jar_forensics(session)  # type: ignore[arg-type]
    assert "页=读不到（AttributeError）" in line, line


def test_jar_forensics_says_which_window_the_program_is_talking_to() -> None:
    """资料目录同名时，通过界面传入的连接标识区分不同窗口。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    line = bl.jar_forensics(session, jar_tag="browser-profile", link_tag="端口53124")  # type: ignore[arg-type]
    assert "｜接=端口53124｜罐=browser-profile｜" in line, line
    plain = bl.jar_forensics(session)  # type: ignore[arg-type]
    assert "接=" not in plain, "没传连接标签就不许凭空造一段"


def test_jar_forensics_names_every_other_window_when_asked() -> None:
    """逐窗摘要应区分未执行检查与没有其他可用窗口两种情况。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    line = bl.jar_forensics(
        session,  # type: ignore[arg-type]
        jar_tag="browser-profile",
        windows_tag="端口7002 browser-profile-8-9：PHPSESSID、userhash（userhash 在这一扇）",
    )
    assert "｜逐窗=端口7002 browser-profile-8-9：PHPSESSID、userhash（userhash 在这一扇）" in line
    assert bl.jar_forensics(session).endswith("｜逐窗=没有别的活窗口")  # type: ignore[arg-type]
    long_tag = "端口1 罐：" + "名" * 400
    assert len(bl.jar_forensics(session, windows_tag=long_tag)) < 1000  # type: ignore[arg-type]


def test_jar_forensics_names_the_mute_and_shared_jar_hints() -> None:
    """诊断区分端口无响应的窗口与共用资料目录的多个实例。"""
    session = _ScriptedSession(cookies=[], url=bl.LOGIN_URL)
    line = bl.jar_forensics(  # type: ignore[arg-type]
        session,
        stale_tag="browser-profile-12268-1790850954",
        procs_tag="2",
    )
    assert "｜哑窗=browser-profile-12268-1790850954｜" in line
    assert line.endswith("｜同罐进程=2")
    plain = bl.jar_forensics(session)  # type: ignore[arg-type]
    assert "哑窗=" not in plain and "同罐进程=" not in plain
    assert len(bl.jar_forensics(session, stale_tag="名" * 400)) < 1000  # type: ignore[arg-type]


def test_named_userhash_entries_separates_present_from_plausible() -> None:
    """诊断应区分缺少条目和条目值无效。"""
    short = {"name": "userhash", "value": "ab", "domain": ".nmbxd1.com"}
    cookies = [short, {"name": "userhash", "value": "别家的", "domain": ".example.com"}]
    entries = bl.named_userhash_entries(cookies)
    assert entries == [short], "只认名字对、域沾 nmbxd1 的那块"
    assert bl.userhash_from_cookies(cookies) is None, "值太短，粗筛不认"


def test_summarize_cookies_lists_names_only() -> None:
    """诊断只列出条目名称，避免泄露敏感信息。"""
    assert bl.summarize_cookies([]) == ""
    made_up = [
        {"name": "PHPSESSID", "value": "secret"},
        {"name": "memberUserspapapa", "value": "secret2"},
        {"name": "PHPSESSID", "value": "dup"},          # 重名去重。
        {"name": "  ", "value": "x"},
        {"value": "no-name"},
        "不是 dict",                                     # 忽略非字典项。
    ]
    summary = bl.summarize_cookies(made_up)  # type: ignore[arg-type]
    assert summary == "PHPSESSID、memberUserspapapa"
    assert "secret" not in summary and "dup" not in summary


class _HttpClient:
    """仅模拟 HTTP 流程调用的客户端方法。"""

    def __init__(self, value: str | None = None, error: Exception | None = None) -> None:
        self.value = value
        self.error = error
        self.imported: list[list] = []
        self.applied = 0

    def import_cookies(self, cookies) -> int:
        self.imported.append(list(cookies))
        return len(list(cookies))

    def apply_cookie(self) -> str | None:
        self.applied += 1
        if self.error is not None:
            raise self.error
        return self.value


def test_apply_leaf_cookie_over_http_pours_the_jar_in_and_asks_for_a_cookie() -> None:
    """检查客户端收到完整的模拟会话条目，并原样返回操作结果。"""
    jar = [
        {"name": "PHPSESSID", "value": "abc123", "domain": ".nmbxd1.com"},
        {"name": "userhash", "value": "OLD12345", "domain": ".nmbxd1.com"},
    ]
    client = _HttpClient("NEW12345")
    result = bl.apply_leaf_cookie_over_http(jar, client=client)
    assert result.value == "NEW12345"
    assert result.detail == ""
    assert result.navigated is False
    assert client.imported == [jar]
    assert client.applied == 1


def test_apply_leaf_cookie_over_http_hides_server_error_text() -> None:
    """站点返回的错误可能包含用户信息，不能显示原始内容。"""
    from xdao.client import XdaoError

    client = _HttpClient(error=XdaoError("fake-detail https://sample.invalid/private"))
    result = bl.apply_leaf_cookie_over_http([{"name": "a", "value": "b"}], client=client)
    assert result.value is None
    assert result.detail == "未能通过 HTTP 请求应用饼干。请在 X 岛确认登录状态和可用饼干。"


def test_apply_leaf_cookie_over_http_reports_unexpected_errors_as_a_line() -> None:
    """网络异常应给出下一步建议，不显示异常原文。"""
    client = _HttpClient(error=RuntimeError("连接被重置"))
    result = bl.apply_leaf_cookie_over_http([{"name": "a", "value": "b"}], client=client)
    assert result.value is None
    assert result.detail == "登录请求失败。请检查网络连接后重试。"


# 页面内请求


def test_read_user_agent_lets_the_browser_describe_itself() -> None:
    """从模拟页面读取浏览器的 User-Agent。"""
    session = _ScriptedSession(url=COOKIE_LIST_URL)
    session.user_agent = "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Edg/124.0.0.0"
    assert bl.read_user_agent(session) == session.user_agent  # type: ignore[arg-type]


def test_read_user_agent_silences_a_session_that_cannot_answer() -> None:
    """无法获取 User-Agent 时返回空字符串，后续流程仍可继续。"""

    class NoEvaluate:
        def current_url(self) -> str:
            return bl.LOGIN_URL

    assert bl.read_user_agent(NoEvaluate()) == ""  # type: ignore[arg-type]


def test_apply_leaf_cookie_over_http_builds_its_client_with_the_browsers_ua(
    monkeypatch,
) -> None:
    """创建客户端时传入浏览器的 User-Agent，未指定时保留默认设置。"""
    built: dict = {}

    class _SpyClient:
        def __init__(self, timeout: float = 20.0, user_agent: str | None = None) -> None:
            built["timeout"] = timeout
            built["user_agent"] = user_agent

        def import_cookies(self, cookies) -> int:
            return len(list(cookies))

        def apply_cookie(self) -> str | None:
            return "ABC12345"

    monkeypatch.setattr("xdao.client.XdaoClient", _SpyClient)
    jar = [{"name": "PHPSESSID", "value": "abc", "domain": ".nmbxd1.com"}]
    result = bl.apply_leaf_cookie_over_http(jar, user_agent="Edg/124.0.0.0")
    assert result.value == "ABC12345"
    assert built["user_agent"] == "Edg/124.0.0.0"
    assert built["timeout"] == 20.0
    bl.apply_leaf_cookie_over_http(jar)
    assert built["user_agent"] is None


def test_apply_leaf_cookie_in_browser_walks_the_whole_chain_by_fetch() -> None:
    """页面内请求完成列表、应用和导出流程，期间不得导航。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(url=bl.LOGIN_URL)
    session.fetch_pages = {
        base + "index.html": {
            "url": base + "index.html",
            "status": 200,
            "text": (
                '<html><a href="/Member/User/Cookie/switchTo/id/40618.html">应用</a>'
                '<a href="/Member/User/Cookie/export/id/40618.html">导出</a></html>'
            ),
        },
        base + "switchTo/id/40618.html": {
            "url": base + "switchTo/id/40618.html",
            "status": 200,
            "text": "<html>饼干切换成功!</html>",
        },
        base + "export/id/40618.html": {
            "url": base + "export/id/40618.html",
            "status": 200,
            "text": '{"cookie": "ABC12345"}',
        },
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345"
    assert result.detail == ""
    assert result.navigated is False
    assert session.navigations == [], "这条路的全部意义就是不碰页面"


def test_apply_leaf_cookie_in_browser_follows_the_jump_hint_page() -> None:
    """ThinkPHP 的跳转提示页可能返回 HTTP 200，应继续处理页面跳转。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(url=COOKIE_LIST_URL)
    session.fetch_pages = {
        base + "index.html": {
            "url": base + "index.html",
            "status": 200,
            "text": (
                "<html><title>跳转提示</title>"
                '<a id="href" href="/Member/User/Cookie/index.html?page=2"></a></html>'
            ),
        },
        base + "index.html?page=2": {
            "url": base + "index.html?page=2",
            "status": 200,
            "text": '<html><a href="/Member/User/Cookie/switchTo/id/7.html">应用</a></html>',
        },
        base + "switchTo/id/7.html": {
            "url": base + "switchTo/id/7.html",
            "status": 200,
            "text": "<html>饼干切换成功!</html>",
        },
        base + "export/id/7.html": {
            "url": base + "export/id/7.html",
            "status": 200,
            "text": "userhash=XYZ78901; path=/",
        },
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value == "XYZ78901"


def test_apply_leaf_cookie_in_browser_reads_the_jar_when_the_export_page_stays_silent() -> None:
    """模拟导出页正文为空但浏览器状态已更新的情况。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(
        url=COOKIE_LIST_URL,
        cookies=[{"name": "userhash", "value": "ABC12345", "domain": ".nmbxd1.com"}],
    )
    session.fetch_pages = {
        base + "index.html": {
            "url": base + "index.html",
            "status": 200,
            "text": '<html><a href="/Member/User/Cookie/switchTo/id/9.html">应用</a></html>',
        },
        base + "switchTo/id/9.html": {
            "url": base + "switchTo/id/9.html",
            "status": 200,
            "text": "<html>饼干切换成功!</html>",
        },
        base + "export/id/9.html": {
            "url": base + "export/id/9.html",
            "status": 200,
            "text": "<html>已应用</html>",
        },
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345"


def test_apply_leaf_cookie_in_browser_says_when_the_session_bounces_to_login() -> None:
    """页面内请求返回登录页时应提示当前窗口未登录，与 HTTP 客户端失败的提示区分。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(url=COOKIE_LIST_URL)
    session.fetch_pages = {
        base + "index.html": {
            "url": "https://www.nmbxd1.com/user/login/index.html",
            "status": 200,
            "text": "<html>请登录</html>",
        },
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert "返回了登录页" in result.detail, result.detail
    assert "重新登录" in result.detail, result.detail


def test_apply_leaf_cookie_in_browser_hides_jump_page_message() -> None:
    """提示用户在站内查看错误，避免将站点原文写入诊断信息。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(url=COOKIE_LIST_URL)
    session.fetch_pages = {
        base + "index.html": {
            "url": base + "index.html",
            "status": 200,
            "text": '<html><title>跳转提示</title><p class="error">没有权限访问</p></html>',
        },
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "站点未返回饼干列表。请在登录窗口查看站点提示。"


def test_apply_leaf_cookie_in_browser_says_the_account_has_no_cookie() -> None:
    """列表为空时提示检查可用饼干，不推断登录状态。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(url=COOKIE_LIST_URL)
    session.fetch_pages = {
        base + "index.html": {
            "url": base + "index.html",
            "status": 200,
            "text": "<html><table><tr><td>还没有领取过饼干</td></tr></table></html>",
        },
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "未找到可用饼干。请在 X 岛的「我的饼干」中确认。"


def test_apply_leaf_cookie_in_browser_refuses_pages_it_cannot_use() -> None:
    """页面不可用时不发起请求，也不报告地址。"""
    session = _ScriptedSession()  # 页面尚未加载。
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "暂时无法读取当前页面。请等待页面加载完成。"
    assert session.evaluations == []

    session.url = "https://example.com/some/page"
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "请在当前浏览器窗口返回 X 岛登录页。"
    assert session.evaluations == [], "站外页面不能发起站内请求"

    # 空白页没有站内上下文，应与登录失效区分。
    session.url = "about:blank"
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "请在当前浏览器窗口返回 X 岛登录页。"
    assert session.evaluations == [], "空白页面不能发起站内请求"


def test_apply_leaf_cookie_in_browser_reports_a_fetch_it_could_not_even_send() -> None:
    """脚本受限或文档切换时提示等待页面加载。"""
    session = _ScriptedSession(url=COOKIE_LIST_URL)
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "暂时无法加载饼干列表。请等待页面加载完成后重试。"
    assert session.navigations == []


def test_cookie_urls_for_asks_several_addresses() -> None:
    """按地址查询的结果取决于请求地址。"""
    elsewhere = f"{bl.COOKIE_SITE}/Member/User/Index/index.html"
    session = _ScriptedSession(url=elsewhere)
    urls = bl.cookie_urls_for(session)  # type: ignore[arg-type]
    assert bl.COOKIE_SITE + "/" in urls
    assert COOKIE_LIST_URL in urls
    assert "https://nmbxd1.com/" in urls
    # 当前页也应参与检查。
    assert urls[-1] == elsewhere


def test_cookie_urls_for_does_not_ask_the_same_address_twice() -> None:
    """当前页与列表页相同时，避免重复查询。"""
    session = _ScriptedSession(url=COOKIE_LIST_URL)
    urls = bl.cookie_urls_for(session)  # type: ignore[arg-type]
    assert urls.count(COOKIE_LIST_URL) == 1


def test_cookie_urls_for_survives_a_session_that_cannot_answer() -> None:
    """当前地址不可读时仍应保留预设地址。"""

    class Broken:
        def current_url(self) -> str:
            raise bl.CdpError("连接断了")

    urls = bl.cookie_urls_for(Broken())  # type: ignore[arg-type]
    assert len(urls) == 3


@pytest.mark.parametrize(
    "cookie",
    [
        {"name": "userhash", "value": "ABC12345"},
        {"name": "userhash", "value": "ABC12345", "domain": ".nmbxd1.com"},
        {"name": "userhash", "value": "ABC12345", "domain": "www.nmbxd1.com"},
    ],
)
def test_userhash_from_cookies_accepts_the_sites_own_cookie(cookie: dict) -> None:
    assert bl.userhash_from_cookies([cookie]) == "ABC12345"


@pytest.mark.parametrize(
    "cookie",
    [
        {"name": "userhash", "value": "abc"},  # 长度不足。
        {"name": "userhash", "value": ""},
        {"name": "userhash", "value": "ABC12345", "domain": ".example.com"},  # 其他站点。
        {"name": "PHPSESSID", "value": "ABC12345"},
    ],
)
def test_userhash_from_cookies_rejects_everything_else(cookie: dict) -> None:
    assert bl.userhash_from_cookies([cookie]) is None


def test_userhash_from_cookies_ignores_junk_entries() -> None:
    cookies = ["nonsense", None, 42, {"name": "userhash", "value": "ABC12345"}]
    assert bl.userhash_from_cookies(cookies) == "ABC12345"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text",
    [
        '{"cookie": "ABC12345"}',
        '{"status": 1, "data": {"cookie": "ABC12345"}}',
        "userhash=ABC12345; path=/; domain=.nmbxd1.com",
        '<script>var x = {"cookie": "ABC12345"};</script>',
    ],
)
def test_userhash_from_export_text_reads_the_three_shapes(text: str) -> None:
    assert bl.userhash_from_export_text(text) == "ABC12345"


@pytest.mark.parametrize("text", ["", "   ", "<html>跳转提示</html>", '{"cookie": "abc"}'])
def test_userhash_from_export_text_rejects_junk(text: str) -> None:
    """对页面正文中的候选值执行相同的格式校验。"""
    assert bl.userhash_from_export_text(text) is None


# 公共接口与依赖


def test_public_api_surface_matches_the_ui_contract() -> None:
    """检查界面层依赖的接口签名与常量。"""
    assert bl.USER_DATA_DIR_NAME == "browser-profile"
    assert bl.LOGIN_URL.endswith("/Member/User/Index/login.html")
    assert bl.COOKIE_LIST_PATH == "/Member/User/Cookie/index.html"
    assert bl.COOKIE_SITE == "https://www.nmbxd1.com"
    for name in (
        "known_paths",
        "find_browser",
        "user_data_dir",
        "build_args",
        "parse_devtools_port",
        "browser_open",
        "looks_like_userhash",
        "parse_userhash_input",
        "build_find_apply_script",
        "fetch_leaf_cookie",
        "cookie_urls_for",
        "userhash_from_cookies",
        "userhash_from_export_text",
        "read_userhash_cookie",
        "LeafCookie",
        "apply_leaf_cookie",
        "ensure_login_page",
        "LoginBrowser",
        "CDPSession",
        "BrowserInfo",
        "BrowserLoginError",
    ):
        assert hasattr(bl, name), name
    # 界面会通过 waiting_for_login 区分输入中的表单和跳转后返回的登录页。
    leaf = inspect.signature(bl.fetch_leaf_cookie)
    assert list(leaf.parameters) == ["session", "urls", "navigate", "waiting_for_login"]
    assert leaf.parameters["navigate"].kind is inspect.Parameter.KEYWORD_ONLY
    assert leaf.parameters["navigate"].default is True
    assert leaf.parameters["waiting_for_login"].kind is inspect.Parameter.KEYWORD_ONLY
    assert leaf.parameters["waiting_for_login"].default is True
    assert [field.name for field in dataclasses.fields(bl.LeafCookie)] == [
        "value",
        "detail",
        "navigated",
    ]
    assert list(inspect.signature(bl.cookie_urls_for).parameters) == ["session"]
    assert list(inspect.signature(bl.userhash_from_cookies).parameters) == ["cookies"]
    assert inspect.signature(bl.read_userhash_cookie).parameters["urls"].default is None
    assert list(inspect.signature(bl.apply_leaf_cookie).parameters) == ["session"]
    assert set(inspect.signature(bl.user_data_dir).parameters) == {"config_dir"}
    assert set(inspect.signature(bl.build_args).parameters) == {
        "info",
        "profile",
        "proxy",
        "start_url",
        # PDF 渲染使用无头模式，登录窗口默认可见。
        "headless",
    }
    assert inspect.signature(bl.build_args).parameters["headless"].default is False
    assert inspect.signature(bl.build_args).parameters["proxy"].default == ""
    assert inspect.signature(bl.build_args).parameters["start_url"].default == bl.LOGIN_URL
    # 新会话使用站点前缀。调试服务尚未就绪时，failure_hint 用于检查进程状态。
    assert set(inspect.signature(bl._new_session).parameters) == {
        "ws_url",
        "timeout",
        "failure_hint",
    }
    assert inspect.signature(bl._new_session).parameters["failure_hint"].default is None
    assert "failure_hint" in inspect.signature(bl.CDPSession.__init__).parameters
    assert inspect.signature(bl.CDPSession.__init__).parameters["timeout"].default == 15.0
    assert inspect.signature(bl.CDPSession.call).parameters["timeout"].default == 15.0
    assert inspect.signature(bl.CDPSession.evaluate).parameters["await_promise"].default is False


def test_library_has_no_gui_dependency() -> None:
    """命令行也需导入此模块，避免引入 Tcl/Tk 依赖。"""
    source = Path(bl.__file__).read_text(encoding="utf-8")
    assert "import tkinter" not in source
    assert "from tkinter" not in source


def test_library_only_imports_the_standard_library() -> None:
    """协议层只依赖标准库。"""
    source = Path(bl.__file__).read_text(encoding="utf-8")
    imported = {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith("import ")
    }
    assert "xdao" not in imported
    assert imported <= {
        "base64",
        "errno",
        "hashlib",
        "itertools",
        "json",
        "os",
        "queue",
        "re",
        "secrets",
        "shutil",
        "socket",
        "struct",
        "subprocess",
        "tempfile",
        "threading",
        "time",
        "urllib",
    }


# 浏览器集成测试，默认跳过

_REAL_BROWSER = bl.find_browser()
_INTEGRATION_ENABLED = os.environ.get("XDAO_BROWSER_TEST") == "1"


def _remove_tree(path: Path, budget: float = 20.0) -> None:
    """Windows 上进程退出后文件句柄可能尚未释放，在时限内重试删除临时目录。"""
    deadline = time.monotonic() + budget
    while True:
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists() or time.monotonic() >= deadline:
            return
        time.sleep(0.5)


@pytest.mark.skipif(
    not (_REAL_BROWSER and _INTEGRATION_ENABLED),
    reason="需要本机装了浏览器，并且显式设 XDAO_BROWSER_TEST=1 才跑（默认跳过）",
)
def test_real_browser_reports_a_devtools_port() -> None:
    """使用独立临时目录启动浏览器，检查页面连接、匿名只读结果和目录清理。"""
    assert _REAL_BROWSER is not None
    profile = Path(tempfile.mkdtemp(prefix="xdao-browser-login-"))
    try:
        with bl.LoginBrowser(_REAL_BROWSER, profile, timeout=45.0) as browser:
            assert 0 < browser.port < 65536
            assert browser.browser_ws_url.startswith(f"ws://127.0.0.1:{browser.port}")
            list_url = browser.devtools_http("/json/list")
            targets = bl._http_json(list_url, 10.0)
            site = bl._pick_site_page(
                [
                    target
                    for target in targets
                    if isinstance(target, dict) and target.get("type") == "page"
                ]
            )
            # 浏览器启动参数指定登录页为初始页面。
            assert site is not None, targets
            with bl._new_session(list_url, timeout=20.0) as session:
                # 浏览器内部页面可能先出现，需确认连接的是站内标签页。
                assert session._ws_url == site["webSocketDebuggerUrl"]
                # 页面列表可能先显示目标地址，文档加载期间仍允许 about:blank。
                href = session.current_url()
                assert href.startswith(bl.COOKIE_SITE) or href == "about:blank", href
                assert isinstance(session.read_cookies(), list)
                # 只读模式不触发导航，匿名状态下应返回 None。
                assert bl.fetch_leaf_cookie(session, navigate=False).value is None
    finally:
        _remove_tree(profile)
    assert not profile.exists(), "停止浏览器后临时用户目录应当能删掉"


# 进程参数与诊断信息


def test_user_data_dir_is_read_out_of_a_command_line():
    """解析命令行中的资料目录参数，兼容带引号的路径。"""
    assert (
        bl._parse_user_data_dir(
            '"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe" '
            "--user-data-dir=C:\\Users\\你\\AppData\\Local\\Temp\\xdao-export-browser-profile-9911-1 "
            "--remote-debugging-port=0"
        )
        == "C:\\Users\\你\\AppData\\Local\\Temp\\xdao-export-browser-profile-9911-1"
    )
    assert (
        bl._parse_user_data_dir('msedge.exe --user-data-dir="D:\\有 空格\\罐" --no-sandbox')
        == "D:\\有 空格\\罐"
    )
    assert bl._parse_user_data_dir("msedge.exe --remote-debugging-port=0") == ""
    assert bl._parse_user_data_dir("") == ""


def test_profile_of_process_gives_up_quietly_outside_windows(monkeypatch):
    """非 Windows 平台或未提供进程号时返回空字符串。"""
    monkeypatch.setattr(bl, "_IS_WINDOWS", False)
    assert bl.profile_of_process(4321) == ""
    monkeypatch.setattr(bl, "_IS_WINDOWS", True)
    assert bl.profile_of_process(0) == ""


def test_profile_of_process_reads_the_command_line_of_that_pid(monkeypatch):
    """进程实际使用的资料目录可能与候选目录不同，以模拟的 CIM 查询结果为准。"""
    monkeypatch.setattr(bl, "_IS_WINDOWS", True)
    seen: list[list[str]] = []

    class _Done:
        stdout = (
            '"C:\\msedge.exe" --user-data-dir="C:\\Temp\\xdao-export-browser-profile-7-1" '
            "--remote-debugging-port=50459\n"
        )

    def fake_run(args, **kwargs):  # noqa: ANN001
        seen.append(list(args))
        return _Done()

    import subprocess as real_subprocess

    monkeypatch.setattr(real_subprocess, "run", fake_run)
    assert bl.profile_of_process(9911) == "C:\\Temp\\xdao-export-browser-profile-7-1"
    assert seen and "ProcessId=9911" in seen[0][-1], seen
    # 显式指定 UTF-8，避免系统代码页影响中文路径。
    assert "OutputEncoding" in seen[0][-1], seen


def test_the_witness_line_names_every_jar_and_every_page(monkeypatch):
    """诊断中列出页面及所属上下文，不记录饼干值。"""
    monkeypatch.setattr(
        bl,
        "browser_level_jars",
        lambda browser_ws_url, **kwargs: [
            ("默认", [{"name": "PHPSESSID"}, {"name": "memberUserspapapa"}]),
            ("上下文2c8811", [{"name": "PHPSESSID"}]),
        ],
    )
    monkeypatch.setattr(
        bl,
        "browser_page_targets",
        lambda browser_ws_url, **kwargs: [
            {"url": "https://www.nmbxd1.com/Member/User/Index/index.html", "context": "2c8811ab"},
            {"url": "https://www.nmbxd1.com/Member/User/Index/login.html", "context": ""},
        ],
    )
    line = bl.browser_jar_witness("ws://127.0.0.1:1/devtools/browser/x")
    assert line.startswith("默认=PHPSESSID、memberUserspapapa｜上下文2c8811=PHPSESSID｜页="), line
    assert "第1扇（上下文2c8811）" in line and "第2扇（默认）" in line, line


def test_the_witness_line_marks_partitioned_cookies(monkeypatch):
    """单独标识带分区属性的条目。"""
    monkeypatch.setattr(
        bl,
        "browser_level_jars",
        lambda browser_ws_url, **kwargs: [
            ("默认", [{"name": "PHPSESSID"}, {"name": "userhash", "partitionKey": {"topLevelSite": "x"}}])
        ],
    )
    monkeypatch.setattr(bl, "browser_page_targets", lambda browser_ws_url, **kwargs: [])
    line = bl.browser_jar_witness("ws://127.0.0.1:1/devtools/browser/x")
    assert line == "默认=PHPSESSID、userhash（其中带分区的）", line


def test_the_witness_line_never_throws_and_never_blanks_out(monkeypatch):
    """诊断查询失败时返回空字符串，登录流程仍可继续。"""
    assert bl.browser_jar_witness("") == ""

    def boom(*args, **kwargs):  # noqa: ANN001
        raise RuntimeError("端口没了")

    monkeypatch.setattr(bl, "browser_level_jars", boom)
    assert bl.browser_jar_witness("ws://127.0.0.1:1/devtools/browser/x") == ""

    monkeypatch.setattr(bl, "browser_level_jars", lambda browser_ws_url, **kwargs: [("默认", [])])
    monkeypatch.setattr(bl, "browser_page_targets", boom)
    assert bl.browser_jar_witness("ws://127.0.0.1:1/devtools/browser/x") == "默认=空"


def test_userhash_is_looked_for_in_the_page_storage():
    """检查页面存储中模拟数据的匹配顺序。"""

    class _Session:
        url = "https://www.nmbxd1.com/Member/User/Index/index.html"

        def __init__(self, payload: str, *, boom: bool = False) -> None:
            self.payload = payload
            self.boom = boom

        def evaluate(self, expression: str, await_promise: bool = False) -> str:  # noqa: ARG002
            assert "localStorage" in expression and "sessionStorage" in expression, expression
            if self.boom:
                raise bl.CdpError("页面换文档了")
            return self.payload

    import json as _json

    good = _json.dumps(
        {
            "l": {"theme": "dark", "userhash": "D-9691%04%02abc"},
            "s": {},
        }
    )
    assert bl.userhash_from_page_storage(_Session(good)) == "D-9691%04%02abc"
    # 排除无关数据，避免误报登录成功。
    assert bl.userhash_from_page_storage(_Session(_json.dumps({"l": {"a": "1 2 3"}}))) == ""
    assert bl.userhash_from_page_storage(_Session("", boom=True)) == ""
    assert bl.userhash_from_page_storage(_Session("不是 JSON")) == ""


def test_decode_ps_output_falls_back_to_the_system_code_page():
    """Windows PowerShell 重定向输出时可能采用系统代码页，UTF-8 解码失败后尝试 GBK。"""
    raw = "D:\\罐路径\\x".encode("gbk")
    assert bl._decode_ps_output(raw) == "D:\\罐路径\\x"


def test_decode_ps_output_keeps_utf8_and_plain_text():
    assert bl._decode_ps_output("D:\\中文\\正常".encode("utf-8")) == "D:\\中文\\正常"
    # 测试替身也可能直接返回字符串。
    assert bl._decode_ps_output("已经是文本") == "已经是文本"

# 登录窗口启动与复用


def _fake_window(root: Path, name: str, *, port: int = 9666, age: float = 0.0) -> Path:
    """创建模拟浏览器资料目录，可指定端口文件的修改时间。"""
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    port_file = path / "DevToolsActivePort"
    port_file.write_text(f"{port}\n/devtools/browser/x\n", encoding="utf-8")
    if age:
        stamp = time.time() - age
        os.utime(port_file, (stamp, stamp))
    return path


def test_build_args_adds_headless_flags_only_when_asked(tmp_path: Path) -> None:
    """PDF 渲染采用无头模式，登录时保持窗口可见。"""
    info = bl.BrowserInfo("Edge", "msedge.exe")
    pdf_args = bl.build_args(info, tmp_path / "p", headless=True, start_url="file:///a.html")
    assert "--headless=new" in pdf_args and "--headless" in pdf_args
    assert pdf_args[-1] == "file:///a.html"
    login_args = bl.build_args(info, tmp_path / "p", start_url=bl.LOGIN_URL)
    assert not any(arg.startswith("--headless") for arg in login_args)


def test_starting_window_dirs_spares_only_fresh_mute_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仅将端口文件较新且端口尚无响应的窗口视为正在启动。"""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    fresh = _fake_window(temp, "xdao-export-browser-profile-fresh", age=1.0)
    mute = _fake_window(temp, "xdao-export-browser-profile-mute", age=5.0)
    live = _fake_window(temp, "xdao-export-browser-profile-live", age=1.0)
    stale = _fake_window(temp, "xdao-export-browser-profile-stale", age=600.0)
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: path == live)
    got = bl.starting_window_dirs(tmp_path / "profile", grace=120.0)
    assert got == [fresh, mute], "新的排前面；活的、老的都不算正在启动"
    assert live not in got and stale not in got


def test_wait_for_attachable_window_gives_a_starting_window_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """在宽限期内轮询，端口可用时立即返回。"""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    window = _fake_window(temp, "xdao-export-browser-profile-starting", age=1.0)
    left = {"n": 3}

    def probe(path: Path) -> bool:
        if path != window:
            return False
        left["n"] -= 1
        return left["n"] < 0

    naps: list[float] = []
    got = bl.wait_for_attachable_window(
        tmp_path / "profile", wait=10.0, poll=0.5, probe=probe, sleep=naps.append
    )
    assert got == [window]
    # 先检查一次启动状态，再轮询三次。前两次轮询失败后各等待一次。
    assert naps == [0.5, 0.5]


def test_wait_for_attachable_window_returns_at_once_when_nothing_is_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有正在启动的窗口时立即返回。"""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    naps: list[float] = []
    got = bl.wait_for_attachable_window(
        tmp_path / "profile", expect=0, probe=lambda path: False, sleep=naps.append
    )
    assert got == [] and naps == []


def test_wait_for_attachable_window_gives_up_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已检测到进程但始终没有端口文件时，等待超时后返回空列表。"""
    readings = iter([0.0, 0.5, 1.0, 2.0, 5.5])
    naps: list[float] = []
    got = bl.wait_for_attachable_window(
        tmp_path / "profile",
        wait=5.0,
        poll=0.5,
        expect=1,
        probe=lambda path: False,
        sleep=naps.append,
        now=lambda: next(readings),
    )
    assert got == []
    assert naps == [0.5, 0.5, 0.5]


def test_process_side_census_does_not_reap_a_window_that_is_still_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理进程时保留仍在启动的窗口。"""
    starting = _fake_window(tmp_path, "browser-profile-11-22", age=1.0)
    monkeypatch.setattr(bl, "program_profile_dirs", lambda profile: [starting])
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: False)
    killed: list = []
    monkeypatch.setattr(bl, "_kill_processes_using_profile", lambda path: killed.append(path))
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile")
    live: list[Path] = []
    reaped = browser._adopt_process_side_findings(live)
    assert reaped == [] and killed == []
    assert live == [starting], "将启动中的窗口加入候选列表，等待宽限期后再次探测"


def test_stop_reaps_an_adopted_window_by_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复用的窗口没有对应的 Popen 句柄，需按资料目录清理进程。"""
    killed: list[Path] = []
    monkeypatch.setattr(bl, "kill_profile_processes", lambda path: killed.append(path))
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile")
    browser._attached = True
    browser._profile = tmp_path / "adopted"
    browser.stop()
    assert killed == [tmp_path / "adopted"]
    assert browser._attached is False


def test_start_skips_the_live_window_census_when_attach_live_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PDF 渲染禁用窗口复用，跳过已有窗口检查。"""
    browser = bl.LoginBrowser(
        bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile", attach_live=False
    )
    called: list[int] = []
    monkeypatch.setattr(browser, "_try_attach_live", lambda: called.append(1))
    monkeypatch.setattr(browser, "_launch", lambda chosen: browser)
    assert browser.start() is browser
    assert called == []


def test_start_attaches_to_a_live_window_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """登录默认优先复用可用的程序窗口。"""
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), tmp_path / "profile")
    monkeypatch.setattr(browser, "_try_attach_live", lambda: browser)
    assert browser.start() is browser


def test_sweep_orphan_profiles_kills_quiet_temp_windows_and_keeps_logged_in_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理遗留的临时目录，保留已登录的窗口。"""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    profile = tmp_path / "config" / "browser-profile"
    orphan = _fake_window(temp, "xdao-export-browser-profile-orphan", age=600.0)
    logged_in = _fake_window(temp, "xdao-export-browser-profile-logged", age=600.0)
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: path == logged_in)
    monkeypatch.setattr(bl, "window_userhash", lambda ws_url: "HASH")
    killed: list[Path] = []
    monkeypatch.setattr(bl, "kill_profile_processes", lambda path: killed.append(path))
    cleaned, kept = bl.sweep_orphan_profiles(profile, grace=120.0)
    assert cleaned == [orphan]
    assert kept == [logged_in]
    assert killed == [orphan]
    assert not orphan.exists() and logged_in.exists()


# 启动进程退出后的窗口接管


class _HandOverPopen:
    """模拟浏览器把窗口交给其他进程后正常退出，调试端口仍有响应。"""

    starts: "list[_HandOverPopen]" = []

    def __init__(self, args: list[str], **kwargs: object) -> None:
        self.args = list(args)
        self.kwargs = dict(kwargs)
        self.pid = 4321
        self.returncode: int | None = 0
        profile = Path(
            next(a.split("=", 1)[1] for a in self.args if a.startswith("--user-data-dir="))
        )
        (profile / "DevToolsActivePort").write_text(
            "9555\n/devtools/browser/handover\n", encoding="utf-8"
        )
        type(self).starts.append(self)

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0

    def kill(self) -> None:
        self.returncode = -1


def test_launch_adopts_the_window_that_outlived_the_launcher(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动进程正常退出后，如调试端口仍可用，应复用该窗口。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    _HandOverPopen.starts = []
    monkeypatch.setattr(bl.subprocess, "Popen", _HandOverPopen)
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: path == profile)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=5.0)
    browser._launch(profile)
    assert len(_HandOverPopen.starts) == 1, "认下这扇之后不许再开第二扇"
    assert browser.port == 9555
    assert browser.browser_ws_url == "ws://127.0.0.1:9555/devtools/browser/handover"
    assert browser.process is not None and browser.process.returncode == 0
    assert browser._attached is True, "窗口不归 Popen 那个进程管，收尾要按资料目录收"
    assert "已接管登录窗口" in browser.handoff_note and "已连接原窗口" in browser.handoff_note


def test_launch_treats_a_mute_old_port_file_as_no_handover(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧端口文件未更新且端口无响应时，立即返回 None。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "DevToolsActivePort").write_text(
        "49714\n/devtools/browser/gone\n", encoding="utf-8"
    )
    monkeypatch.setattr(bl.subprocess, "Popen", _TakeoverPopen)
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: False)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=1.0)
    stale_mtime = (profile / "DevToolsActivePort").stat().st_mtime
    started = time.monotonic()
    assert browser._adopt_a_window_that_outlived_the_launcher(
        profile, "49714\n/devtools/browser/gone\n", stale_mtime
    ) is None
    assert time.monotonic() - started < bl.RELAUNCH_GRACE / 2, "哑掉的老端口不该等满宽限"


def test_launch_does_not_adopt_a_window_whose_port_stays_mute(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新端口文件已写入但端口持续无响应时，宽限期结束后返回 None。"""
    profile = artifacts_dir / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: False)
    monkeypatch.setattr(bl, "RELAUNCH_GRACE", 0.05)
    browser = bl.LoginBrowser(bl.BrowserInfo("Edge", "msedge.exe"), profile, timeout=1.0)
    (profile / "DevToolsActivePort").write_text(
        "9555\n/devtools/browser/handover\n", encoding="utf-8"
    )
    assert browser._adopt_a_window_that_outlived_the_launcher(profile, None, None) is None
    assert browser.port == 0


# 启动失败日志


def test_every_failed_attempt_leaves_a_line_for_the_log(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """每次启动失败都单独记录，序号从 1 开始连续递增。"""

    edge = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    chrome = _fake_browser_info(artifacts_dir, "Chrome", "chrome.exe")
    profile = artifacts_dir / "browser-profile"

    def fake_popen(args: list[str], **kwargs: object):
        if args[0] == edge.path:
            return _DeadBrowserPopen(args)
        return _PortWritingPopen(args, **kwargs)

    monkeypatch.setattr(bl.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    monkeypatch.setattr(bl, "browser_candidates", lambda info=None, env=None: [edge, chrome])
    with bl.LoginBrowser(edge, profile, timeout=2.0, attach_live=False) as browser:
        notes = browser.attempt_notes

    expected = 1 + 1 + len(bl.fallback_profile_dirs(profile))
    assert len(notes) == expected, "Edge 试了几个候选，就该留几行（一扇一行）"
    assert notes[0].startswith("第 1 次启动失败：Edge，"), notes[0]
    assert notes[-1].startswith(f"第 {expected} 次启动失败：Edge，"), notes[-1]
    assert any("退出码 21" in note for note in notes), "应说明具体退出原因。"
    assert "临时资料目录" in notes[0], "第一扇开在新建的临时目录上"
    assert str(profile) in notes[1], "第二扇开在配置目录那份持久资料目录上"


def test_a_good_launch_leaves_no_attempt_notes(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次启动成功时不记录失败信息。"""

    info = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    monkeypatch.setattr(
        bl.subprocess, "Popen", lambda args, **kwargs: _PortWritingPopen(args, **kwargs)
    )
    monkeypatch.setattr(bl, "_KILL_PROFILE_PROCESSES", False)
    with bl.LoginBrowser(
        info, artifacts_dir / "browser-profile", timeout=5.0, attach_live=False
    ) as browser:
        assert browser.attempt_notes == ()


# 浏览器查找及异常处理


def test_env_lookup_finds_a_name_in_another_case() -> None:
    """Windows 环境变量名不区分大小写。"""
    assert bl._env_lookup({"programfiles": r"C:\x"}, "PROGRAMFILES") == r"C:\x"
    assert bl._env_lookup({"PROGRAMFILES": ""}, "PROGRAMFILES") == ""


def test_known_paths_dedupes_two_variables_pointing_at_the_same_folder(
    artifacts_dir: Path,
) -> None:
    """多个环境变量指向同一目录时，同一可执行文件只列一次。"""
    shared = artifacts_dir / "shared"
    edge = _touch(shared, r"Microsoft\Edge\Application\msedge.exe")
    env = {
        "PROGRAMFILES": str(shared),
        "PROGRAMFILES(X86)": str(shared),
        "LOCALAPPDATA": "",
    }
    assert [info.path for info in bl.known_paths(env)] == [str(edge)]


def test_name_of_executable_gives_up_on_a_command_line_made_of_quotes() -> None:
    """命令行只有引号时，浏览器名称为空。"""
    assert bl._name_of_executable('"') == ""
    assert bl._name_of_executable('""') == ""


def test_name_of_executable_still_recognises_a_chromium_flavour_name() -> None:
    """通过模糊匹配识别 chrome-beta.exe 等带后缀的浏览器名称。"""
    assert bl._name_of_executable(r"C:\x\chrome-beta.exe") == "Chrome"
    assert bl._name_of_executable(r"C:\x\msedge-beta.exe") == "Edge"


def test_windows_default_exe_gives_up_when_the_prog_id_is_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UserChoice 中的 ProgId 为空时视为未设置默认浏览器。"""
    _fake_registry(
        monkeypatch,
        {(_FakeRegistry.HKEY_CURRENT_USER, bl._DEFAULT_BROWSER_KEY): {"ProgId": ""}},
    )
    assert bl._windows_default_exe() == ""


def test_windows_default_exe_takes_the_bare_command_when_it_has_no_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """可执行文件路径未加引号时，取第一个空格前的部分。"""
    prog_id = "ChromeHTML"
    _fake_registry(
        monkeypatch,
        {
            (_FakeRegistry.HKEY_CURRENT_USER, bl._DEFAULT_BROWSER_KEY): {"ProgId": prog_id},
            (
                _FakeRegistry.HKEY_LOCAL_MACHINE,
                rf"SOFTWARE\Classes\{prog_id}\shell\open\command",
            ): {"": r"C:\x\chrome.exe --single-argument %1"},
        },
    )
    assert bl._windows_default_exe() == r"C:\x\chrome.exe"


def test_ordered_browsers_keeps_the_order_when_the_default_is_not_installed(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认浏览器不在候选列表中时保留原顺序。"""
    pf = artifacts_dir / "pf"
    chrome = _touch(pf, r"Google\Chrome\Application\chrome.exe")
    chromium = _touch(pf, r"Chromium\Application\chrome.exe")
    env = {"PROGRAMFILES": str(pf), "PROGRAMFILES(X86)": "", "LOCALAPPDATA": ""}
    monkeypatch.setattr(bl, "_default_browser_label", lambda: "Edge")
    assert [info.path for info in bl.ordered_browsers(env)] == [str(chrome), str(chromium)]


def test_dead_profile_strikes_skips_blank_lines_and_stops_at_the_first_junk(
    tmp_path: Path,
) -> None:
    """读取首个非空行作为失败次数，缺失或格式无效时按零处理。"""
    profile = tmp_path / "browser-profile"
    profile.mkdir()
    marker = profile / bl.DEAD_PROFILE_MARKER
    marker.write_text("\n\n2\n后面写的都不算\n", encoding="utf-8")
    assert bl._dead_profile_strikes(profile) == 2
    marker.write_text("\n\n\n", encoding="utf-8")
    assert bl._dead_profile_strikes(profile) == 0
    marker.write_text("不是数字\n", encoding="utf-8")
    assert bl._dead_profile_strikes(profile) == 0


def test_note_dead_profile_strike_returns_zero_when_the_folder_is_actually_a_file(
    tmp_path: Path,
) -> None:
    """资料目录路径指向普通文件时，无法写入失败计数，返回零。"""
    profile = tmp_path / "not-a-folder"
    profile.write_text("x", encoding="utf-8")
    assert bl._note_dead_profile_strike(profile) == 0


def test_quarantine_profile_dir_returns_none_when_the_folder_is_gone(
    tmp_path: Path,
) -> None:
    """待备份目录已不存在时返回 None。"""
    assert bl._quarantine_profile_dir(tmp_path / "browser-profile", stamp="x") is None


def test_window_candidates_lists_each_folder_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """备用目录列表中相同的路径只保留一项。"""
    profile = tmp_path / "browser-profile"
    empty_temp = tmp_path / "temp"
    empty_temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(empty_temp))
    monkeypatch.setattr(bl, "fallback_profile_dirs", lambda wanted: [profile])
    assert bl._window_candidates(profile) == [profile]


def test_is_starting_window_treats_an_old_port_file_as_not_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端口文件的修改时间已超出宽限期时，不再等待窗口启动。"""
    monkeypatch.setattr(bl, "_profile_in_use", lambda path: False)
    window = _fake_window(tmp_path, "browser-profile", age=600.0)
    assert bl._is_starting_window(window, grace=120.0) is False
    fresh = _fake_window(tmp_path, "browser-profile-2-3", age=1.0)
    assert bl._is_starting_window(fresh, grace=120.0) is True


def test_remove_dir_keeps_trying_while_the_folder_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """目录被占用时重试，第三次删除成功后返回 True。"""
    target = tmp_path / "browser-profile"
    target.mkdir()
    calls: list[Path] = []
    naps: list[float] = []

    def flaky(path) -> None:
        calls.append(Path(path))
        if len(calls) < 3:
            raise OSError("被占着")

    monkeypatch.setattr(bl.shutil, "rmtree", flaky)
    monkeypatch.setattr(bl.time, "sleep", naps.append)
    assert bl._remove_dir(target) is True
    assert len(calls) == 3
    assert naps == [0.2, 0.2], "两次失败各等 0.2 秒，第三次成功不再等"


def test_remove_dir_gives_up_after_the_third_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续三次删除失败后返回 False。"""
    target = tmp_path / "browser-profile"
    target.mkdir()
    calls: list[Path] = []
    naps: list[float] = []

    def always_locked(path) -> None:
        calls.append(Path(path))
        raise OSError("还被占着")

    monkeypatch.setattr(bl.shutil, "rmtree", always_locked)
    monkeypatch.setattr(bl.time, "sleep", naps.append)
    assert bl._remove_dir(target) is False
    assert len(calls) == 3
    assert naps == [0.2, 0.2], "第三次失败直接放弃，不再等"


def test_sweep_orphan_profiles_spares_a_window_that_just_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """宽限期内的目录可能仍在使用，跳过端口检查和进程清理。"""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    profile = tmp_path / "browser-profile"
    window = _fake_window(temp, "xdao-export-browser-profile-starting", age=1.0)
    asked: list[Path] = []
    killed: list[Path] = []

    def ask(path) -> bool:
        asked.append(Path(path))
        return True

    cleaned, kept = bl.sweep_orphan_profiles(
        profile, probe=ask, kill=killed.append, grace=120.0
    )
    assert (cleaned, kept) == ([], [])
    assert asked == [] and killed == []
    assert window.exists()


def test_sweep_orphan_profiles_survives_a_port_file_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端口文件内容无效时仍清理过期的临时目录。"""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    profile = tmp_path / "browser-profile"
    window = _fake_window(temp, "xdao-export-browser-profile-junk", age=600.0)
    port_file = window / "DevToolsActivePort"
    port_file.write_text("not-a-port\n", encoding="utf-8")
    # 重写会更新文件的修改时间，需调回宽限期之前。
    stamp = time.time() - 600.0
    os.utime(port_file, (stamp, stamp))
    killed: list[Path] = []
    cleaned, kept = bl.sweep_orphan_profiles(
        profile, probe=lambda path: True, kill=killed.append, grace=120.0
    )
    assert cleaned == [window]
    assert kept == []
    assert killed == [window]


def test_sweep_orphan_profiles_keeps_a_folder_it_could_not_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """进程已结束但目录删除失败时，将目录列入保留列表。"""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    profile = tmp_path / "browser-profile"
    window = _fake_window(temp, "xdao-export-browser-profile-stuck", age=600.0)
    killed: list[Path] = []
    monkeypatch.setattr(bl, "_remove_dir", lambda path: False)
    cleaned, kept = bl.sweep_orphan_profiles(
        profile, probe=lambda path: False, kill=killed.append, grace=120.0
    )
    assert cleaned == []
    assert kept == [window]
    assert killed == [window]


class _ProcessTableDone:
    """模拟 PowerShell 进程的标准输出。"""

    def __init__(self, stdout: bytes) -> None:
        self.stdout = stdout


# 自动夹具会替换此函数，先为进程查询测试保留原实现。
_REAL_PROGRAM_PROFILE_DIRS = bl.program_profile_dirs


def test_program_profile_dirs_reports_the_folder_from_the_process_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """从进程命令行中识别程序使用的浏览器资料目录。"""
    profile = tmp_path / "browser-profile"
    lines = [
        "1111\t\"msedge.exe\" --user-data-dir=\"C:\\Users\\me\\AppData\\Local\\Other\\x\"",
        "2222\t\"msedge.exe\" --user-data-dir=\"" + str(profile) + "\"",
        "没有 TAB 的一行（正常输出中不会出现，截断输出可能缺少该字段）",
        "3333\t\"msedge.exe\" --user-data-dir=\"\"",
    ]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    monkeypatch.setattr(bl, "_PROCESS_CENSUS", True)
    monkeypatch.setattr(
        bl.subprocess, "run", lambda *a, **k: _ProcessTableDone(payload)
    )
    assert _REAL_PROGRAM_PROFILE_DIRS(profile) == [profile]


def test_program_profile_dirs_does_nothing_when_the_census_is_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """禁用进程查询时不启动 PowerShell。"""
    monkeypatch.setattr(bl, "_PROCESS_CENSUS", False)
    monkeypatch.setattr(
        bl.subprocess, "run", lambda *a, **k: pytest.fail("这一手该在起进程之前就返回")
    )
    assert bl.program_profile_dirs(tmp_path / "browser-profile") == []


def test_pick_helpers_fall_back_the_way_the_cdp_layer_does() -> None:
    """优先选择站内页面。仅 _pick_page 在找不到站内页面时返回首项。"""
    site = {"url": "https://www.nmbxd1.com/t/1"}
    edge = {"url": "edge://sync-confirmation-dialog/"}
    assert bl._pick_page([edge, site]) == site
    assert bl._pick_page([edge]) == edge
    assert bl._pick_site_page([site]) == site
    assert bl._pick_site_page([edge]) is None
    assert bl._pick_site_page([{"url": "about:blank"}]) is None


def test_reset_process_clears_the_handle_when_stopping_fails(
    artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """停止进程失败时仍清空句柄，允许尝试下一个候选目录。"""
    info = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    browser = bl.LoginBrowser(info, artifacts_dir / "browser-profile", attach_live=False)
    browser.process = object()  # type: ignore[assignment]

    def boom() -> None:
        raise RuntimeError("进程已经自己退了")

    monkeypatch.setattr(browser, "stop", boom)
    browser._reset_process()
    assert browser.process is None


def test_launch_says_the_profile_folder_is_unusable(
    artifacts_dir: Path,
) -> None:
    """资料目录路径指向普通文件时，报告目录不可用。"""
    info = _fake_browser_info(artifacts_dir, "Edge", "msedge.exe")
    browser = bl.LoginBrowser(info, artifacts_dir / "browser-profile", attach_live=False)
    blocked = artifacts_dir / "not-a-folder"
    blocked.write_text("x", encoding="utf-8")
    with pytest.raises(bl.CdpError) as caught:
        browser._launch(blocked)
    assert "浏览器资料目录不可用" in str(caught.value)


def test_window_userhash_returns_empty_when_the_session_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会话创建失败时返回空字符串。"""

    def boom(*args: object, **kwargs: object) -> None:
        raise bl.CdpError("地址不合法")

    monkeypatch.setattr(bl, "CDPSession", boom)
    assert bl.window_userhash("ws://127.0.0.1:1/devtools/page/x") == ""


def test_window_userhash_returns_empty_when_reading_the_jar_blows_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """读取饼干失败时返回空字符串并关闭会话。"""

    closed: list[bool] = []

    class _Window:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def connect(self) -> None:
            pass

        def close(self) -> None:
            closed.append(True)

    def boom(session, urls=None):
        raise RuntimeError("读罐时连接断了")

    monkeypatch.setattr(bl, "CDPSession", _Window)
    monkeypatch.setattr(bl, "read_userhash_cookie", boom)
    assert bl.window_userhash("ws://127.0.0.1:1/devtools/page/x") == ""
    assert closed == [True], "读失败也要把会话关掉"


def test_window_userhash_keeps_the_value_even_when_closing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭会话失败时保留已读取的值。"""

    class _Window:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def connect(self) -> None:
            pass

        def close(self) -> None:
            raise RuntimeError("关的时候连接已经没了")

    monkeypatch.setattr(bl, "CDPSession", _Window)
    monkeypatch.setattr(bl, "read_userhash_cookie", lambda session, urls=None: "ABC12345")
    assert bl.window_userhash("ws://127.0.0.1:1/devtools/page/x") == "ABC12345"


def test_browser_endpoint_gives_up_on_addresses_it_cannot_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """地址为空或缺少主机和端口时直接返回空字符串。"""
    probed: list[str] = []

    def probe(url: str, timeout: float = 5.0) -> dict:
        probed.append(url)
        return {}

    monkeypatch.setattr(bl, "_probe_http_json", probe)
    assert bl._browser_endpoint("", 1.0) == ""
    assert bl._browser_endpoint("ws:///devtools/page/x", 1.0) == ""
    assert probed == [], "这两种地址问都不用问"


def test_browser_endpoint_gives_up_when_the_version_probe_has_no_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/json/version 响应缺少 webSocketDebuggerUrl 时返回空字符串。"""
    monkeypatch.setattr(bl, "_probe_http_json", lambda url, timeout=5.0: {"Browser": "Edge/1"})
    assert bl._browser_endpoint("ws://127.0.0.1:7001/devtools/page/x", 1.0) == ""


def test_browser_endpoint_takes_the_address_from_the_version_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wanted = "ws://127.0.0.1:7001/devtools/browser/abc"
    monkeypatch.setattr(
        bl, "_probe_http_json", lambda url, timeout=5.0: {"webSocketDebuggerUrl": wanted}
    )
    assert bl._browser_endpoint("ws://127.0.0.1:7001/devtools/page/x", 1.0) == wanted


class _HalfDeadJarWindow:
    """模拟默认上下文和一个额外上下文均不可读的浏览器会话。"""

    def __init__(self, ws_url: str, **kwargs: object) -> None:
        self.ws_url = ws_url
        self.closed = False

    def connect(self) -> None:
        pass

    def browser_context_ids(self) -> list[str]:
        return ["3f2a1b77", "9c0d5e11"]

    def read_storage_cookies(self, browser_context_id: str = "") -> list[dict]:
        if not browser_context_id:
            raise bl.CdpError("默认那份读不动")
        if browser_context_id == "3f2a1b77":
            raise bl.CdpError("那一份刚好没了")
        return _site_cookies("userhash")

    def close(self) -> None:
        self.closed = True


def test_browser_level_jars_skips_the_jar_it_could_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """部分浏览器上下文不可读时，保留其余上下文的结果。"""
    monkeypatch.setattr(bl, "CDPSession", _HalfDeadJarWindow)
    jars = bl.browser_level_jars("ws://127.0.0.1:7001/devtools/browser/abc")
    assert [(label, [item["name"] for item in cookies]) for label, cookies in jars] == [
        ("上下文9c0d5e", ["userhash"])
    ]


def test_browser_page_targets_returns_empty_when_the_session_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无法连接浏览器端点时返回空列表。"""
    monkeypatch.setattr(bl, "_open_window_session", lambda *a, **k: None)
    assert bl.browser_page_targets("ws://127.0.0.1:7001/devtools/browser/abc") == []


def test_browser_jar_witness_returns_empty_when_no_jar_could_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """所有上下文均不可读时，诊断摘要为空。"""
    monkeypatch.setattr(bl, "browser_level_jars", lambda *a, **k: [])
    assert bl.browser_jar_witness("ws://127.0.0.1:7001/devtools/browser/abc") == ""


class _BlindSession(_ScriptedSession):
    """模拟文档切换期间无法读取当前地址的会话。"""

    def current_url(self) -> str:
        raise RuntimeError("页面正在换文档")


def test_apply_leaf_cookie_in_browser_treats_an_unreadable_address_as_nothing() -> None:
    """当前地址不可读时不发起请求。"""
    session = _BlindSession()
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "暂时无法读取当前页面。请等待页面加载完成。"
    assert session.evaluations == []


def test_apply_leaf_cookie_in_browser_says_when_a_jump_page_could_not_be_fetched() -> None:
    """识别到站点跳转后，报告目标页面加载失败。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(url=bl.COOKIE_SITE + bl.COOKIE_LIST_PATH)
    session.fetch_pages = {
        base + "index.html": {
            "url": base + "index.html",
            "status": 200,
            "text": (
                "<html><title>跳转提示</title>"
                '<a id="href" href="index.html?page=2"></a></html>'
            ),
        },
        # 不设置目标页响应，模拟请求受限或文档切换时的加载失败。
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "无法加载跳转后的页面。请刷新登录窗口后重试。"


def test_apply_leaf_cookie_in_browser_accepts_a_table_without_links() -> None:
    """列表页只有表格且缺少条目链接时，取每行第二列作为 ID。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(url=bl.COOKIE_SITE + bl.COOKIE_LIST_PATH)
    session.fetch_pages = {
        base + "index.html": {
            "url": base + "index.html",
            "status": 200,
            "text": (
                "<html><table>"
                "<tr><td>饼干 A</td><td>40618</td></tr>"
                "<tr><td>饼干 B</td><td>40619</td></tr>"
                "</table></html>"
            ),
        },
        base + "switchTo/id/40618.html": {
            "url": base + "switchTo/id/40618.html",
            "status": 200,
            "text": "<html>饼干切换成功!</html>",
        },
        base + "export/id/40618.html": {
            "url": base + "export/id/40618.html",
            "status": 200,
            "text": '{"cookie": "ABC12345"}',
        },
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value == "ABC12345", "取的是第一行的 id，拼的是 .html 后缀"


def test_apply_leaf_cookie_in_browser_says_when_nothing_holds_a_value() -> None:
    """应用后仍无登录信息时给出重新登录建议。"""
    base = bl._cookie_action_base()
    session = _ScriptedSession(url=bl.COOKIE_SITE + bl.COOKIE_LIST_PATH)
    session.fetch_pages = {
        base + "index.html": {
            "url": base + "index.html",
            "status": 200,
            "text": '<html><a href="/Member/User/Cookie/switchTo/id/9.html">应用</a></html>',
        },
        base + "switchTo/id/9.html": {
            "url": base + "switchTo/id/9.html",
            "status": 200,
            "text": "<html>饼干切换成功!</html>",
        },
        base + "export/id/9.html": {
            "url": base + "export/id/9.html",
            "status": 200,
            "text": "<html>已应用</html>",
        },
    }
    result = bl.apply_leaf_cookie_in_browser(session)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "应用饼干后仍未读取到登录信息。请在当前窗口重新登录。"


# 进程查询与页面读取失败时的处理


def test_program_profile_dirs_does_nothing_when_the_census_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """禁用进程查询时直接返回空列表，不启动 PowerShell。"""
    monkeypatch.setattr(bl, "_PROCESS_CENSUS", False)
    monkeypatch.setattr(
        bl.subprocess, "run", lambda *a, **k: pytest.fail("这一步不该起进程")
    )
    assert _REAL_PROGRAM_PROFILE_DIRS(tmp_path / "browser-profile") == []


def test_parse_profile_process_pids_skips_a_line_without_a_tab(
    tmp_path: Path,
) -> None:
    """跳过缺少制表符的行，继续解析其余进程记录。"""
    profile = tmp_path / "browser-profile"
    text = (
        "这是一行表头，没有 TAB\n"
        f"4321\t\"msedge.exe\" --user-data-dir=\"{profile}\"\n"
    )
    assert bl._parse_profile_process_pids(text, profile) == [4321]


def test_read_userhash_cookie_answers_none_when_the_jar_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """读取站点饼干失败时返回 None。"""

    def boom(session: object, urls: list[str] | None = None) -> list[dict]:
        raise bl.CdpError("读不动")

    monkeypatch.setattr(bl, "read_site_cookies", boom)
    assert bl.read_userhash_cookie(object()) is None  # type: ignore[arg-type]


def test_probe_http_json_forwards_to_the_single_shot_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """选择窗口时只检查一次，避免重复等待启动重试时限。"""
    seen: list[tuple[str, float]] = []

    def fake_once(url: str, timeout: float) -> object:
        seen.append((url, timeout))
        return {"ok": True}

    monkeypatch.setattr(cdp, "_http_json_once", fake_once)
    assert bl._probe_http_json("http://127.0.0.1:1/json/version", 2.5) == {"ok": True}
    assert seen == [("http://127.0.0.1:1/json/version", 2.5)]


def test_open_window_session_answers_none_when_the_session_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无法建立窗口会话时返回 None。"""

    def boom(*args: object, **kwargs: object) -> object:
        raise bl.CdpError("地址不对")

    monkeypatch.setattr(bl, "CDPSession", boom)
    assert bl._open_window_session("ws://127.0.0.1:1/devtools/page/x", 1.0) is None


def test_close_window_session_swallows_a_close_that_fails() -> None:
    """关闭连接时忽略清理异常。"""

    class _Grumpy:
        def close(self) -> None:
            raise OSError("句柄已经没了")

    bl._close_window_session(_Grumpy())  # type: ignore[arg-type]


def test_window_jar_answers_empty_when_the_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """读取期间窗口退出时返回空列表。"""

    class _Half:
        def connect(self) -> None:
            return None

        def read_all_cookies(self) -> list[dict]:
            raise bl.CdpError("窗退了")

        def close(self) -> None:
            return None

    monkeypatch.setattr(bl, "CDPSession", lambda *a, **k: _Half())
    assert bl.window_jar("ws://127.0.0.1:1/devtools/page/x", 1.0) == []


def test_parse_userhash_input_finds_a_quoted_cookie_field_in_broken_json() -> None:
    """输入不是完整的 JSON 时，仍可解析带引号的 cookie 字段。"""
    text = '有点别的东西在前面 "cookie": "abc12345" 后面还有'
    assert bl.parse_userhash_input(text) == "abc12345"


def test_fetch_in_page_answers_none_for_a_shape_it_does_not_know() -> None:
    """页面请求返回的数据格式不符时返回 None。"""

    class _Weird:
        def evaluate(self, expression: str, await_promise: bool = False) -> str:
            return '["不是对象"]'

    assert bl._fetch_in_page(_Weird(), "https://example.com/") is None  # type: ignore[arg-type]


def test_page_state_answers_empty_when_the_page_returns_junk() -> None:
    """页面状态不是有效的 JSON 时返回空字典。"""

    class _Junk:
        def evaluate(self, expression: str) -> str:
            return "{这不是 JSON"

    assert bl._page_state(_Junk()) == {}  # type: ignore[arg-type]


def test_page_text_answers_empty_when_the_read_fails() -> None:
    """页面正文不可读时返回空字符串。"""

    class _Mute:
        def evaluate(self, expression: str) -> str:
            raise bl.CdpError("读不动")

    assert bl._page_text(_Mute()) == ""  # type: ignore[arg-type]


def test_read_site_cookies_skips_a_non_dict_in_the_whole_jar() -> None:
    """合并查询结果时跳过非字典项。"""

    class _Mixed:
        def read_cookies(self, urls: list[str] | None = None) -> list[dict]:
            return [{"name": "a", "value": "1", "domain": ".nmbxd1.com", "path": "/"}]

        def read_all_cookies(self) -> list:
            return [
                "不是字典",
                {"name": "b", "value": "2", "domain": ".nmbxd1.com", "path": "/"},
            ]

        def evaluate(self, expression: str) -> str:
            return ""

        def current_url(self) -> str:
            return bl.COOKIE_SITE + "/"

    names = [item.get("name") for item in bl.read_site_cookies(_Mixed())]  # type: ignore[arg-type]
    assert names == ["a", "b"]


def test_read_page_document_cookies_answers_empty_when_the_address_fails() -> None:
    """无法获取当前地址时返回空列表。"""

    class _Blind:
        def current_url(self) -> str:
            raise RuntimeError("换文档")

    assert bl.read_page_document_cookies(_Blind()) == []  # type: ignore[arg-type]


def test_userhash_from_page_storage_answers_empty_for_shapes_it_cannot_use() -> None:
    """页面存储响应须为 JSON 对象字符串，格式错误或值均为空时返回空字符串。"""

    class _Scripted:
        def __init__(self, answer: object) -> None:
            self.answer = answer

        def evaluate(self, expression: str) -> object:
            return self.answer

    assert bl.userhash_from_page_storage(_Scripted([])) == ""  # type: ignore[arg-type]
    assert bl.userhash_from_page_storage(_Scripted("{坏 JSON")) == ""  # type: ignore[arg-type]
    assert bl.userhash_from_page_storage(_Scripted('["不是对象"]')) == ""  # type: ignore[arg-type]
    assert (
        bl.userhash_from_page_storage(_Scripted('{"l": {"k": "  "}, "s": {}}')) == ""
    )  # type: ignore[arg-type]


def test_jar_forensics_survives_an_address_it_cannot_read() -> None:
    """当前地址不可读时，在诊断摘要中标记异常类型。"""

    class _Blind(_ScriptedSession):
        def current_url(self) -> str:
            raise RuntimeError("换文档")

    line = bl.jar_forensics(_Blind())  # type: ignore[arg-type]
    assert "挂=<读不到（RuntimeError）>" in line, line


def test_jar_forensics_names_a_page_js_read_that_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """页面脚本读取失败时，在诊断摘要中标记异常类型。"""

    def boom(session: object) -> list[dict]:
        raise RuntimeError("JS 挂了")

    session = _ScriptedSession(cookies=[], url=bl.COOKIE_SITE + "/")
    monkeypatch.setattr(bl, "read_page_document_cookies", boom)
    line = bl.jar_forensics(session)  # type: ignore[arg-type]
    assert "页面JS=出错（RuntimeError）" in line, line


def test_jar_dump_records_a_page_js_read_that_failed(isolated_jar_dump: Path) -> None:
    session = _ScriptedSession()
    session.document_cookie_error = RuntimeError("fake private error")
    dump = bl.jar_dump(session)  # type: ignore[arg-type]
    assert dump["页面JS"] == {"状态": "出错"}


def test_stderr_tail_note_answers_empty_when_there_is_no_log() -> None:
    """缺少浏览器日志时，错误摘要为空。"""
    browser = bl.LoginBrowser(
        bl.BrowserInfo("Edge", "C:/x/msedge.exe"), Path("C:/tmp/none"), timeout=1.0
    )
    assert browser._stderr_tail_note() == ""


def test_browser_open_hands_the_arguments_to_a_login_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """browser_open 转发启动参数并返回浏览器句柄。"""
    seen: list[tuple] = []

    class _Handle:
        def __init__(self, info, profile, proxy="", timeout=20.0) -> None:
            seen.append((info, profile, proxy, timeout))

        def start(self) -> "_Handle":
            return self

    monkeypatch.setattr(bl, "LoginBrowser", _Handle)
    info = bl.BrowserInfo("Edge", "C:/x/msedge.exe")
    got = bl.browser_open(info, tmp_path / "profile", "http://127.0.0.1:7890", 7.0)
    assert isinstance(got, _Handle)
    assert seen == [(info, tmp_path / "profile", "http://127.0.0.1:7890", 7.0)]


def test_start_is_idempotent_once_a_process_is_held(tmp_path: Path) -> None:
    """已有进程时，重复调用 start 返回当前实例。"""
    info = bl.BrowserInfo("Edge", "C:/x/msedge.exe")
    browser = bl.LoginBrowser(info, tmp_path / "profile", timeout=5.0)
    browser.process = object()  # type: ignore[assignment]
    assert browser.start() is browser


def test_stop_tolerates_a_process_that_refuses_to_terminate(tmp_path: Path) -> None:
    """进程可能已退出，忽略 terminate 引发的 OSError。"""

    class _Stubborn:
        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            raise OSError("进程已经没了")

        def wait(self, timeout: float | None = None) -> int:
            return 0

    info = bl.BrowserInfo("Edge", "C:/x/msedge.exe")
    browser = bl.LoginBrowser(info, tmp_path / "profile", timeout=5.0)
    browser.process = _Stubborn()  # type: ignore[assignment]
    browser.stop()
    assert browser.process is None


def test_navigate_keeps_polling_through_a_document_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """导航期间发生 CdpError 时继续轮询，页面加载完成后返回地址。"""
    monkeypatch.setattr(bl, "NAVIGATE_POLL", 0.0)
    # 高负载时首次调用可能耗时较长，需给重试预留时间。
    monkeypatch.setattr(bl, "NAVIGATE_TIMEOUT", 30.0)
    calls: list[str] = []
    ready_states = ["loading", "complete"]

    class _Swapping:
        def call(
            self, method: str, params: dict | None = None, timeout: float = 15.0
        ) -> dict:
            return {}

        def evaluate(self, expression: str) -> str:
            calls.append(expression)
            if len(calls) == 1:
                raise bl.CdpError("换了文档")
            if expression == "document.readyState":
                return ready_states.pop(0) if ready_states else "complete"
            return "https://www.nmbxd1.com/t/1"

    href = bl._navigate(_Swapping(), "https://www.nmbxd1.com/t/1")  # type: ignore[arg-type]
    assert href == "https://www.nmbxd1.com/t/1"
    assert calls[0] == "document.readyState"
    # 确认首次异常后继续轮询，直至文档加载完成。
    assert calls.count("document.readyState") == 3


def test_follow_jumps_keeps_waiting_when_a_state_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """倒计时页面跳转期间暂时无法读取状态时继续等待。"""
    monkeypatch.setattr(bl, "NAVIGATE_POLL", 0.0)
    monkeypatch.setattr(bl, "MAX_COOKIE_JUMPS", 3)
    answers: list[object] = [bl.CdpError("正在跳"), {"jump": "", "countdown": False}]

    def fake_state(session: object) -> dict:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[return-value]

    monkeypatch.setattr(bl, "_page_state", fake_state)
    state, hops = bl._follow_jumps(None, {"countdown": True}, 0, budget=1.0)  # type: ignore[arg-type]
    assert hops == 0
    assert state == {"jump": "", "countdown": False}


def test_fetch_leaf_cookie_survives_a_page_state_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只读模式下无法读取页面状态时提示刷新后重试。"""

    def boom(session: object) -> dict:
        raise bl.CdpError("读不动")

    monkeypatch.setattr(bl, "_page_state", boom)
    result = bl.fetch_leaf_cookie(_ScriptedSession(cookies=[]), navigate=False)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "尚未读取到登录信息。若页面显示已登录，请刷新后重试。"


def test_fetch_leaf_cookie_says_so_when_the_tab_is_on_another_site(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只读模式遇到站外页面时提醒用户返回站内，不回显地址。"""
    monkeypatch.setattr(
        bl,
        "_page_state",
        lambda session: {"url": "https://example.com/x", "kind": "other"},
    )
    result = bl.fetch_leaf_cookie(_ScriptedSession(cookies=[]), navigate=False)  # type: ignore[arg-type]
    assert result.value is None
    assert result.detail == "请在当前浏览器窗口返回 X 岛登录页。"


def test_cleanup_temp_profile_retries_before_giving_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """目录暂时被占用时等待后重试，删除成功后立即返回。"""
    profile = tmp_path / "xdao-export-browser-profile-1"
    profile.mkdir()
    real_rmtree = bl.shutil.rmtree
    calls: list[int] = []

    def flaky(path, **kwargs):
        calls.append(1)
        if len(calls) >= 2:
            real_rmtree(path, **kwargs)

    monkeypatch.setattr(bl, "_profile_in_use", lambda path: False)
    monkeypatch.setattr(bl, "_IS_WINDOWS", False)
    monkeypatch.setattr(bl, "TEMP_PROFILE_WAIT", 30.0)
    monkeypatch.setattr(bl.shutil, "rmtree", flaky)
    monkeypatch.setattr(bl.time, "sleep", lambda seconds: None)
    browser = bl.LoginBrowser(
        bl.BrowserInfo("Edge", "C:/x/msedge.exe"), profile, timeout=1.0
    )
    browser.temp_profile = profile
    assert browser.cleanup_temp_profile() is True
    assert len(calls) >= 2
    assert not profile.exists()


def test_adopt_process_side_findings_skips_a_folder_it_already_knows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """进程和端口查询结果中的相同目录只加入候选列表一次。"""
    info = bl.BrowserInfo("Edge", "C:/x/msedge.exe")
    profile = tmp_path / "browser-profile"
    browser = bl.LoginBrowser(info, profile, timeout=5.0)
    monkeypatch.setattr(bl, "program_profile_dirs", lambda p: [profile])
    monkeypatch.setattr(bl, "_profile_in_use", lambda p: True)
    live = [profile]
    assert browser._adopt_process_side_findings(live) == []
    assert live == [profile]
