"""启动选项、端口文件校验和启动错误分类。"""

from __future__ import annotations

import errno
from pathlib import Path

from ..cdp import CdpError
from .defaults import LOGIN_URL
from .discovery import BrowserInfo


def _profile_failure(exc: BaseException) -> bool:
    """这次失败是否「这个 profile 用不了」造成的（权限 / 占用）。

    Windows 上看错误码：5 = 拒绝访问，32 = 文件被占用。别的错（比如浏览器路径
    不对、启动就退出）换目录也没用，别白白重试一遍。

    同时认一下 ``errno``：同一个错误在 Linux / macOS 上只带 ``errno``（分别是
    ``EACCES`` 和 ``EBUSY``），而且 Linux 上 ``OSError(..., winerror=5)`` 会把
    ``winerror`` 抹成 ``None`` —— 运行环境行为靠 Windows 那两个码，跨平台只认这两个。

    要顺着 ``__cause__`` / ``__context__`` 一起看：启动失败是包成
    :class:`CdpError` 抛出来的，只盯着最外层会漏掉里面那个 ``PermissionError``。
    """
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
    """这次失败是否「调试端口写了、口却连不上」。

    实际运行中的表现（界面截图）：
    ``打开浏览器失败：读取浏览器的调试接口失败：<urlopen error [WinError 10061]
    由于目标计算机积极拒绝，无法连接。>``

    ``cdp._http_json`` 自己会在这个时差里重试几秒（端口文件出现到调试服务
    开始收连接之间有三五百毫秒），所以走到这里还带着这个错，说明重试也没
    连上 —— 进程当场死了、或者本地调试端口被拦了。前一种换一个干净资料目录
    常常就能起来，因此 :meth:`LoginBrowser.start` 把它也归到「换目录再试」。

    只看这一种：别的错（浏览器路径不对、目录写不进去）换目录也没用，
    白白多起一次进程。
    """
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
    """这次失败是否「浏览器刚起来就退出了」。

    实际运行中量到过：Edge 起来就退，退出码 21（用户装了安全软件）。这类失败和
    资料目录里的旧状态有关 —— 换一个空目录、或者换一个浏览器，常常就没事了，
    所以 :meth:`LoginBrowser.start` 会为它多试几轮，而不是立刻报错。

    认的是错误文案里那句固定的话（退出码在 ``__cause__`` 链上的每一层都放过）。
    """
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
    """拼启动参数。

    刻意不加的几项都有原因：``--guest`` / ``--incognito`` 用完即弃，留不住
    登录态，下次还得重来。

    ``start_url`` 默认是登录页；PDF 渲染这类「不需要人看」的场景会传本地文件地址。

    ``headless=True`` 给 PDF 用（v0.17.3）：那条路只要页面渲染结果，不需要人看窗口。
    运行环境 2026-10-18 的教训是它也会被用户当成「浏览器窗口乱弹」投诉，所以 PDF 一律
    不显示窗口。登录那条路必须看得见窗口，所以默认是 False。

    打包好的 exe 里还要补 ``--no-sandbox``（冻结环境里浏览器会以 STATUS_BREAKPOINT
    直接退出），补哪几个由 ``browser_flags`` 决定 —— 源码运行不带这个开关。

    ``--disable-sync`` 与 ``msImplicitSignin``（v0.17.7）盯的是隐私：窗口必须是一次性
    的干净窗，不能拿本机账号登进 Edge、更不能把云端密码带进自动填充。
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
        # 新版的写法；旧版 Chrome 只认 --headless。两个都给，认哪个算哪个。
        args.extend(["--headless=new", "--headless"])
    if proxy:
        args.append(f"--proxy-server={proxy}")
    args.append(start_url)
    return args


def parse_devtools_port(text: str) -> int:
    """从 DevToolsActivePort 文件内容里取端口（第一行）。

    文件里第二行是浏览器级 WebSocket 路径，端口取不到时整个流程都无从谈起，
    所以这里直接抛错，让界面层给一句人话。
    """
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
    """取（端口, 浏览器级 WebSocket 路径）。"""
    port = parse_devtools_port(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return port, lines[1] if len(lines) > 1 else ""


def _port_file_fresh(
    text: str, mtime: float, stale_text: str | None, stale_mtime: float | None
) -> bool:
    """这份端口文件是否项目这次启动**之后**写出来的（v0.13.38）。

    ``stale_*`` 是启动前记下的旧内容与旧时间戳（原本没有这个文件时都是 ``None``）。
    只要两者之一对不上（内容变了、或者时间戳变了），就说明浏览器新写了一份、可以认。
    有了这个判据，就不必像以前那样先删文件 —— 那一删很可能删在**另一扇还开着的
    窗**头上（见 :meth:`LoginBrowser._launch` 里那段说明）。
    """
    if stale_text is None or stale_mtime is None:
        return True
    return text != stale_text or mtime != stale_mtime
