"""查找可用浏览器，优先选择 Windows 默认浏览器。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping


@dataclass(frozen=True)
class BrowserInfo:
    """候选浏览器的显示名称和可执行文件路径。"""

    name: str
    path: str


# 按查找顺序列出显示名称、安装根目录的环境变量和相对路径。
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
    """优先读取传入的环境变量。显式空值会屏蔽同名系统变量。"""
    if env is not None:
        if key in env:
            return env[key]
        for name, value in env.items():
            if name.upper() == key:
                return value
    return os.environ.get(key, "")


def known_paths(env: Mapping[str, str] | None = None) -> list[BrowserInfo]:
    """按候选表顺序返回存在的浏览器文件，按路径去重。"""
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


#: 当前用户的 HTTPS 默认应用注册表项（HKCU）。
_DEFAULT_BROWSER_KEY = (
    r"SOFTWARE\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
)
#: 浏览器可执行文件名（小写）及对应的显示名称。
_EXE_NAMES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("msedge.exe", "msedge", "edge.exe"), "Edge"),
    (("chrome.exe", "chrome"), "Chrome"),
    (("brave.exe", "brave", "brave-browser.exe"), "Brave"),
    (("chromium.exe", "chromium"), "Chromium"),
)
#: 非 Windows 环境可通过此入口注入模拟注册表，测试默认浏览器排序。
_REGISTRY_OPENER: Callable[[], object] | None = None


def _registry() -> object:
    """获取注册表接口。未注入替代实现且缺少 winreg 时抛出 ImportError。"""
    from .. import browser_login

    if browser_login._REGISTRY_OPENER is not None:
        return browser_login._REGISTRY_OPENER()
    import winreg  # noqa: PLC0415  仅 Windows 提供此模块

    return winreg


def _name_of_executable(command: str) -> str:
    """按命令行或路径中的可执行文件名识别浏览器，无法识别时返回空字符串。"""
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
    """从 Windows 注册表读取默认 HTTPS 浏览器的可执行文件路径。

    非 Windows 环境、注册表项缺失或无法读取时返回空字符串，保留候选表顺序。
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
        # 用户级注册表可能只记录 ProgId，启动命令则注册在机器级（HKLM）。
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
    except Exception:  # noqa: BLE001  默认应用查询失败时仍可使用其他浏览器
        return ""


def _default_browser_label() -> str:
    """返回系统默认浏览器的名称，无法识别时返回空字符串。"""
    return _name_of_executable(_windows_default_exe())


def ordered_browsers(env: Mapping[str, str] | None = None) -> list[BrowserInfo]:
    """将匹配系统默认浏览器的候选项置顶，其余保持原顺序。"""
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
    """优先使用指定文件。路径无效时自动查找，无可用浏览器时返回 None。"""
    if explicit:
        candidate = Path(explicit)
        if candidate.is_file():
            return BrowserInfo(name=_guess_name(candidate), path=str(candidate))
    found = ordered_browsers(env)
    return found[0] if found else None


def _guess_name(path: Path) -> str:
    """根据可执行文件路径推断浏览器的显示名称。"""
    # POSIX 的 Path 会将 Windows 反斜杠视为文件名的一部分，先统一分隔符。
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
    """返回启动重试顺序。

    指定 info 时先尝试该路径，随后按 ordered_browsers 的顺序尝试其余路径。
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
