"""启动选项、端口文件校验和启动错误分类。"""

from __future__ import annotations

import errno
from pathlib import Path

from ..cdp import CdpError
from .defaults import LOGIN_URL
from .discovery import BrowserInfo


def _profile_failure(exc: BaseException) -> bool:
    """沿异常链检查权限或目录占用错误，供启动流程决定是否更换资料目录。"""
    win_codes = (5, 32)  # ERROR_ACCESS_DENIED / ERROR_SHARING_VIOLATION
    posix_codes = (errno.EACCES, errno.EBUSY)
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "winerror", None) in win_codes:
            return True
        if getattr(current, "errno", None) in posix_codes:
            return True
        pending.extend((current.__cause__, current.__context__))
    return False


def _devtools_read_failure(exc: BaseException) -> bool:
    """按系统错误码识别调试接口的连接失败，检查包装异常的原因和上下文。"""
    win_codes = (10060, 10061, 10065, 10054)
    posix_codes = (errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT)
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "winerror", None) in win_codes:
            return True
        if getattr(current, "errno", None) in posix_codes:
            return True
        pending.extend((current.__cause__, current.__context__))
    return False


def _dead_on_startup(exc: BaseException) -> bool:
    """沿异常链查找启动进程提前退出的标记。此标记须与启动错误提示保持一致。"""
    from .. import browser_login

    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if browser_login._DEAD_ON_STARTUP_MARKER in str(current):
            return True
        pending.extend((current.__cause__, current.__context__))
    return False


def build_args(
    info: BrowserInfo,
    profile: Path,
    proxy: str = "",
    start_url: str = LOGIN_URL,
    *,
    headless: bool = False,
) -> list[str]:
    """构造浏览器启动参数。

    登录使用独立的可见窗口，禁用同步和隐式登录，避免引入本机账号资料。
    访客或无痕模式无法保留登录状态。PDF 渲染使用无头模式和本地文件地址。
    打包环境的兼容参数由 launch_flags 统一提供。
    """
    from .. import browser_login

    args = [
        info.path,
        "--remote-debugging-port=0",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        f"--disable-features={browser_login._DISABLE_FEATURES}",
        *browser_login.launch_flags(),
    ]
    if headless:
        # 同时保留新旧 Chromium 的无头模式参数。
        args.extend(["--headless=new", "--headless"])
    if proxy:
        args.append(f"--proxy-server={proxy}")
    args.append(start_url)
    return args


def parse_devtools_port(text: str) -> int:
    """从 DevToolsActivePort 首个非空行读取并校验端口号。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise CdpError("浏览器的调试端口文件是空的，启动可能没成功。")
    try:
        port = int(lines[0])
    except ValueError as exc:
        raise CdpError(f"调试端口文件的内容不对：{lines[0][:40]}") from exc
    if not 0 < port < 65536:
        raise CdpError(f"调试端口超出范围：{port}")
    return port


def _parse_devtools_file(text: str) -> tuple[int, str]:
    """返回调试端口和浏览器级 WebSocket 路径，路径缺失时使用空串。"""
    port = parse_devtools_port(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return port, lines[1] if len(lines) > 1 else ""


def _port_file_fresh(
    text: str, mtime: float, stale_text: str | None, stale_mtime: float | None
) -> bool:
    """按文件内容和修改时间识别启动后新建或更新的端口文件，避免误用旧端口。"""
    if stale_text is None or stale_mtime is None:
        return True
    return text != stale_text or mtime != stale_mtime
