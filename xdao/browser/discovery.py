"""浏览器候选路径和系统默认浏览器排序。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping


@dataclass(frozen=True)
class BrowserInfo:
    """一个候选浏览器：名字只用于界面提示，路径才是真正要启动的东西。"""

    name: str
    path: str


# 候选浏览器。顺序就是优先级：先 Edge（Windows 必装），再 Chrome、Chromium、Brave。
# 每一项是（界面名, 环境变量, 相对路径）。
_CANDIDATES: tuple[tuple[str, str, str], ...] = (
    ("Edge", "PROGRAMFILES(X86)", r"Microsoft\Edge\Application\msedge.exe"),
    ("Edge", "PROGRAMFILES", r"Microsoft\Edge\Application\msedge.exe"),
    ("Chrome", "PROGRAMFILES", r"Google\Chrome\Application\chrome.exe"),
    ("Chrome", "PROGRAMFILES(X86)", r"Google\Chrome\Application\chrome.exe"),
    ("Chrome", "LOCALAPPDATA", r"Google\Chrome\Application\chrome.exe"),
    ("Chromium", "PROGRAMFILES", r"Chromium\Application\chrome.exe"),
    ("Chromium", "PROGRAMFILES(X86)", r"Chromium\Application\chrome.exe"),
    ("Chromium", "LOCALAPPDATA", r"Chromium\Application\chrome.exe"),
    ("Brave", "PROGRAMFILES", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("Brave", "PROGRAMFILES(X86)", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("Brave", "LOCALAPPDATA", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
)


def _env_lookup(env: Mapping[str, str] | None, key: str) -> str:
    """取一个环境变量。

    传进来的映射里**显式给了空串**就表示「当前环境没有它」，不再去看真实环境 ——
    测试要能用空串把候选全关掉，确保测试结果不受实际安装的浏览器影响。
    """
    if env is not None:
        if key in env:
            return env[key]
        for name, value in env.items():
            if name.upper() == key:
                return value
    return os.environ.get(key, "")


def known_paths(env: Mapping[str, str] | None = None) -> list[BrowserInfo]:
    """按固定顺序列出当前环境上真正存在的浏览器（Edge → Chrome → Chromium → Brave）。"""
    found: list[BrowserInfo] = []
    seen: set[str] = set()
    for name, variable, relative in _CANDIDATES:
        base = _env_lookup(env, variable)
        if not base:
            continue
        path = Path(base) / Path(relative)
        marker = os.path.normcase(str(path))
        if marker in seen:
            continue
        seen.add(marker)
        if path.is_file():
            found.append(BrowserInfo(name=name, path=str(path)))
    return found


# ---------------------------------------------------------------- 浏览器选谁
#
# 实际运行中量到的期望差：用户会把 Windows 默认浏览器改成 Chrome，可这里一直从 Edge
# 开始尝试时可能与用户配置的 Chrome 不一致。因此先把
# 「系统默认的那个」排到最前面，再按 Edge → Chrome → … 的顺序补全。
#: Windows 注册表里记默认浏览器的位置（HKCU）。
_DEFAULT_BROWSER_KEY = (
    r"SOFTWARE\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
)
#: 认默认浏览器**可执行文件**用的表：进程名（小写）→ 界面名。
_EXE_NAMES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("msedge.exe", "msedge", "edge.exe"), "Edge"),
    (("chrome.exe", "chrome"), "Chrome"),
    (("brave.exe", "brave", "brave-browser.exe"), "Brave"),
    (("chromium.exe", "chromium"), "Chromium"),
)
#: 打开注册表用的模块（实际运行中是 ``winreg``）。
#:
#: 写成模块级变量是为了**让测试能钉住「读默认浏览器」这条逻辑**：CI 的 Linux
#: 机器上没有 ``winreg``，用例若直接跳过，这段代码在那边就没人看着了。
#: 测试把它换成假的注册表实现，本地与 CI 跑的是同一份断言。
_REGISTRY_OPENER: Callable[[], object] | None = None


def _registry() -> object:
    """打开注册表的模块；没有 ``winreg``（非 Windows）就抛 ``ImportError``。"""
    from .. import browser_login

    if browser_login._REGISTRY_OPENER is not None:
        return browser_login._REGISTRY_OPENER()
    import winreg  # noqa: PLC0415 —— 只有 Windows 走这条路

    return winreg


def _name_of_executable(command: str) -> str:
    """从一条命令行/路径里认出浏览器名字；认不出返回空串。

    只按可执行文件名认（``--single-argument %1`` 这类尾巴要丢掉），这样
    「默认浏览器是哪一行命令」这种问题不必去解析整条命令行。
    """
    if not command:
        return ""
    token = command.strip().strip('"').split('"', 1)[0].strip()
    if not token:
        token = command.strip().strip('"')
    exe = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for names, label in _EXE_NAMES:
        if exe in names:
            return label
    for names, label in _EXE_NAMES:
        if any(name.rsplit(".", 1)[0] in exe for name in names):
            return label
    return ""


def _windows_default_exe() -> str:
    """读 Windows 的默认浏览器设置，返回它的可执行文件路径；读不到返回空串。

    固定从 Edge 开始尝试会忽略 Windows 的默认浏览器设置。
    此处只读注册表，不修改默认应用；读不出来（没有这个键、注册表
    被锁、非 Windows）就当没有，按原来的固定顺序来。
    """
    try:
        winreg = _registry()
        with winreg.OpenKey(  # type: ignore[attr-defined]
            winreg.HKEY_CURRENT_USER,  # type: ignore[attr-defined]
            _DEFAULT_BROWSER_KEY,
        ) as key:
            prog_id = str(winreg.QueryValueEx(key, "ProgId")[0] or "")  # type: ignore[attr-defined]
        if not prog_id:
            return ""
        command = ""
        command_key = rf"SOFTWARE\Classes\{prog_id}\shell\open\command"
        # ProgId 的命令行可能只写在机器级（HKLM）里：用户只是「用某个浏览器打开过一次」，
        # HKCU 下就只多一个 UserChoice，什么都没有。两边都看一眼，谁有就用谁。
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):  # type: ignore[attr-defined]
            try:
                with winreg.OpenKey(hive, command_key) as key:  # type: ignore[attr-defined]
                    command = str(winreg.QueryValueEx(key, "")[0] or "")  # type: ignore[attr-defined]
            except OSError:
                continue
            if command:
                break
        if not command:
            return ""
        start = command.find('"')
        if start >= 0:
            end = command.find('"', start + 1)
            if end > start:
                return command[start + 1 : end]
        return command.split(" ", 1)[0].strip()
    except Exception:  # noqa: BLE001 —— 读不到默认浏览器不该拦住登录
        return ""


def _default_browser_label() -> str:
    """默认浏览器叫什么（"Edge" / "Chrome" / …）；认不出返回空串。"""
    return _name_of_executable(_windows_default_exe())


def ordered_browsers(env: Mapping[str, str] | None = None) -> list[BrowserInfo]:
    """可用的浏览器，**系统默认那个排最前**，其余按固定顺序跟在后面。

    认不出默认浏览器（或者它不在候选表里，比如 Firefox 和一堆国产壳浏览器）
    就按 :func:`known_paths` 的原顺序返回 —— 宁可用 Edge，也不能不登录。
    """
    from .. import browser_login

    installed = known_paths(env)
    if len(installed) < 2:
        return installed
    label = browser_login._default_browser_label()
    if not label:
        return installed
    preferred = [info for info in installed if info.name == label]
    if not preferred:
        return installed
    others = [info for info in installed if info.name != label]
    return [*preferred, *others]


def find_browser(
    explicit: str | None = None, env: Mapping[str, str] | None = None
) -> BrowserInfo | None:
    """挑一个浏览器：**系统默认的优先**，其次 Edge → Chrome → …。

    用户手动指定的路径最优先（他可能装在非默认位置）；指定的路径不存在时
   不报错，而是退回去自动找 —— 用户随手填个错路径不该让整条路走不下去。
    """
    if explicit:
        candidate = Path(explicit)
        if candidate.is_file():
            return BrowserInfo(name=_guess_name(candidate), path=str(candidate))
    found = ordered_browsers(env)
    return found[0] if found else None


def _guess_name(path: Path) -> str:
    """按可执行文件名猜浏览器名，只用于界面文案。"""
    # 只用字节名，不依赖宿主平台的分隔符：Windows 上 ``Path("C:\\x\\msedge.exe").stem``
    # 是 ``msedge``，Linux 上同一串会被当成**一个**文件名（反斜杠不是分隔符），
    # ``stem`` 变成 ``C:\\x\\msedge``，界面文案就会带上整段路径。
    stem = str(path).replace("\\", "/").rsplit("/", 1)[-1].lower()
    if "msedge" in stem or stem == "edge":
        return "Edge"
    if "brave" in stem:
        return "Brave"
    if "chromium" in str(path).lower():
        return "Chromium"
    if "chrome" in stem:
        return "Chrome"
    return (stem.rsplit(".", 1)[0] if "." in stem else stem) or "Chromium"


def browser_candidates(
    info: BrowserInfo | None = None, env: Mapping[str, str] | None = None
) -> list[BrowserInfo]:
    """按顺序列出「可以拿来试」的浏览器：``info`` 排最前，其余按默认优先级跟在后面。

    :meth:`LoginBrowser.start` 用它做「一个浏览器起不来就换下一个」的兜底。
    单独列一个函数是为了让测试能钉住这条顺序 —— 实际运行中它决定了用户看到的是哪个窗口。

    ``info`` 为 None（或者仅检测到该浏览器）时就是 :func:`known_paths` 的结果。
    """
    installed = ordered_browsers(env)
    if info is None:
        return installed
    if any(candidate.path == info.path for candidate in installed):
        head = [info]
        rest = [candidate for candidate in installed if candidate.path != info.path]
    else:
        head = [info]
        rest = installed
    return [*head, *rest]
