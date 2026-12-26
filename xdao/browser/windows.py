"""程序窗口生命周期与退出后的清理。"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

from ..cdp import CdpError
from .defaults import STARTING_GRACE, STARTING_POLL, STARTING_WAIT


def _window_candidates(profile: Path) -> list[Path]:
    """按优先顺序列出配置目录、备用目录和程序临时目录，去除重复路径。"""
    from .. import browser_login

    candidates: list[Path] = [profile, *browser_login.fallback_profile_dirs(profile)]
    try:
        root = Path(tempfile.gettempdir())
        candidates.extend(entry for entry in root.iterdir() if browser_login._is_temp_profile_dir(entry))
    except OSError:  # pragma: no cover  无法枚举临时目录时沿用已知路径
        pass
    unique: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        unique.append(candidate)
    return unique


def live_browser_dirs(profile: Path, *, probe=None) -> list[Path]:
    """列出调试端口可用的资料目录，按端口文件修改时间降序排列。"""
    from .. import browser_login

    ask = probe if probe is not None else browser_login._profile_in_use
    live: list[tuple[float, Path]] = []
    for candidate in _window_candidates(profile):
        try:
            mtime = (candidate / "DevToolsActivePort").stat().st_mtime
        except OSError:
            continue
        if not ask(candidate):
            continue
        live.append((mtime, candidate))
    live.sort(key=lambda item: item[0], reverse=True)
    return [candidate for _, candidate in live]


def starting_window_dirs(
    profile: Path, *, grace: float = STARTING_GRACE, probe=None
) -> list[Path]:
    """列出端口文件刚更新但调试服务尚未响应的目录，最新的排在前面。

    浏览器可能先写入端口文件，再开始接受连接。在 grace 秒内将其视为正在启动。
    """
    from .. import browser_login

    ask = probe if probe is not None else browser_login._profile_in_use
    now = time.time()
    found: list[tuple[float, Path]] = []
    for candidate in _window_candidates(profile):
        try:
            mtime = (candidate / "DevToolsActivePort").stat().st_mtime
        except OSError:
            continue
        if now - mtime > grace:
            continue
        if ask(candidate):
            continue  # 可连接的窗口由 live_browser_dirs 返回。
        found.append((mtime, candidate))
    found.sort(key=lambda item: item[0], reverse=True)
    return [candidate for _, candidate in found]


def _is_starting_window(profile: Path, *, grace: float = STARTING_GRACE) -> bool:
    """端口文件在宽限期内更新且调试服务尚未响应时，视为正在启动。"""
    from .. import browser_login

    try:
        mtime = (Path(profile) / "DevToolsActivePort").stat().st_mtime
    except OSError:
        return False
    if time.time() - mtime > grace:
        return False
    return not browser_login._profile_in_use(profile)


def wait_for_attachable_window(
    profile: Path,
    *,
    wait: float = STARTING_WAIT,
    poll: float = STARTING_POLL,
    grace: float = STARTING_GRACE,
    expect: int = 0,
    probe=None,
    sleep=None,
    now=None,
) -> list[Path]:
    """短暂等待已启动的窗口就绪，避免重复打开浏览器。

    未检测到正在启动的窗口且 expect 不为正时直接返回。否则轮询至发现
    可连接的目录或超时。expect 只决定是否等待，不限制返回数量。
    """
    from .. import browser_login

    ask = probe if probe is not None else browser_login._profile_in_use
    clock = now if now is not None else time.monotonic
    nap = sleep if sleep is not None else time.sleep
    if expect <= 0 and not starting_window_dirs(profile, grace=grace, probe=ask):
        return []
    deadline = clock() + max(0.0, float(wait))
    while True:
        if probe is None:
            found = list(browser_login.live_browser_dirs(profile))
        else:
            stamped: list[tuple[float, Path]] = []
            for candidate in _window_candidates(profile):
                try:
                    mtime = (candidate / "DevToolsActivePort").stat().st_mtime
                except OSError:
                    continue
                if ask(candidate):
                    stamped.append((mtime, candidate))
            stamped.sort(key=lambda item: item[0], reverse=True)
            found = [candidate for _, candidate in stamped]
        if found:
            return found
        if clock() >= deadline:
            return []
        nap(poll)


def kill_profile_processes(profile: Path) -> None:
    """关闭使用指定资料目录的浏览器进程，供窗口退出时清理。"""
    from .. import browser_login

    browser_login._kill_processes_using_profile(Path(profile))


def _remove_dir(path: Path) -> bool:
    """尝试删除目录，最多三次，返回是否成功。"""
    for attempt in range(3):
        try:
            shutil.rmtree(path)
            return True
        except OSError:
            if attempt == 2:
                return False
            time.sleep(0.2)
    return False  # pragma: no cover


def sweep_orphan_profiles(
    profile: Path,
    *,
    probe=None,
    kill=None,
    grace: float = STARTING_GRACE,
) -> tuple[list[Path], list[Path]]:
    """清理程序遗留的临时和备用目录，返回已删除和保留的目录。

    跳过持久目录、缺少端口文件的目录和仍在启动宽限期内的目录。
    保留可连接且有登录信息的窗口，删除失败的目录也计入保留列表。
    """
    from .. import browser_login

    ask = probe if probe is not None else browser_login._profile_in_use
    killer = kill if kill is not None else browser_login.kill_profile_processes
    cleaned: list[Path] = []
    kept: list[Path] = []
    now = time.time()
    for candidate in _window_candidates(profile):
        if not browser_login._is_our_profile_dir(candidate, Path(profile)):
            continue
        try:
            mtime = (candidate / "DevToolsActivePort").stat().st_mtime
        except OSError:
            continue
        if now - mtime <= grace:
            continue  # 启动宽限期内保留窗口。
        if ask(candidate):
            try:
                port, ws_path = browser_login._parse_devtools_file(
                    (candidate / "DevToolsActivePort").read_text(
                        encoding="utf-8", errors="replace"
                    )
                )
            except (OSError, CdpError):
                port, ws_path = 0, ""
            if port and browser_login.window_userhash(f"ws://127.0.0.1:{port}{ws_path}"):
                kept.append(candidate)
                continue
        killer(candidate)
        if browser_login._remove_dir(candidate):
            cleaned.append(candidate)
        else:
            kept.append(candidate)
    return cleaned, kept


def stale_window_dirs(profile: Path) -> list[str]:
    """按端口文件修改时间倒序列出调试端口无响应的目录名，仅用于诊断。"""
    from .. import browser_login

    stale: list[tuple[float, str]] = []
    for candidate in _window_candidates(profile):
        try:
            mtime = (candidate / "DevToolsActivePort").stat().st_mtime
        except OSError:
            continue
        if browser_login._profile_in_use(candidate):
            continue
        stale.append((mtime, candidate.name))
    stale.sort(key=lambda item: item[0], reverse=True)
    return [name for _, name in stale]
