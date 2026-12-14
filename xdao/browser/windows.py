"""程序窗口生命周期与退出后的清理。"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

from ..cdp import CdpError
from .defaults import STARTING_GRACE, STARTING_POLL, STARTING_WAIT


def _window_candidates(profile: Path) -> list[Path]:
    """**可能**是自家窗口的资料目录（去重、保持顺序）：现场目录 + 备用目录 + %TEMP% 临时目录。

    备用目录与临时目录的名字里带着**上一个进程**的 PID / 时间戳，新进程猜不出名字，
    只能列出来挨个问（复现时的普查盲区就是这么来的）。
    """
    from .. import browser_login

    candidates: list[Path] = [profile, *browser_login.fallback_profile_dirs(profile)]
    try:
        root = Path(tempfile.gettempdir())
        candidates.extend(entry for entry in root.iterdir() if browser_login._is_temp_profile_dir(entry))
    except OSError:  # pragma: no cover —— 临时目录列不出来就只问已知的几个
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
    """把「浏览器还开着的」资料目录列出来，新的排前面（v0.13.33）。

    要问的地方见 :func:`_window_candidates`。每个目录按 ``DevToolsActivePort``
    的端口答不答话判死活（见 :func:`_profile_in_use`）：答话的就是还开着的窗口。
    按端口文件的修改时间倒序 —— 最晚开的那个才是用户眼前看着的那扇窗。

    ``probe`` 只在用例里换：它得是「这个目录的端口答不答话」那个判据。
    """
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
    """刚开出来、调试端口还没开始收连接的那几扇窗口的资料目录（v0.17.3）。

    该步骤用于处理以下情况：用户点一次「用浏览器登录」，屏幕上留下
    四扇 Edge、一扇 Chrome，全停在登录页。日志里 ``[17:49:31] 开窗前普查：没探到
    活着的程序窗口，这次是全新开的一扇`` 与 18 秒后的
    ``逐窗=端口60463 …browser-profile-15884：PHPSESSID`` 直接矛盾 —— 普查那一刻
    窗口**已经起来**（端口文件写了），可调试服务还没开始收连接（首次启动要装扩展、
    下载组件），:func:`_profile_in_use` 问不到，就被当成「没有活窗口」，于是又开一扇。

    判据只有两条、都很保守：``DevToolsActivePort`` 是 ``grace`` 秒内写的，而且
    端口此刻不答话。**正在启动**和**已经死掉**没法完全分清，这里偏向前者 ——
    多等几秒的代价，比再开一扇窗引起「两扇窗两个罐」小得多。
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
            continue  # 端口答话：那是活窗，归 live_browser_dirs 管
        found.append((mtime, candidate))
    found.sort(key=lambda item: item[0], reverse=True)
    return [candidate for _, candidate in found]


def _is_starting_window(profile: Path, *, grace: float = STARTING_GRACE) -> bool:
    """这扇窗是「刚开出来、端口还没接上」吗（端口文件够新，但端口不答话）。

    「正在启动」和「已经死掉」单看端口分不出来；这里偏向前者 —— 多等几秒的代价，
    比在它旁边再开一扇窗小得多（见 :func:`starting_window_dirs`）。
    """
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
    """等「正在启动的那扇窗」把端口接上，返回活着的目录表；等不到回空表（v0.17.3）。

    增加该步骤的原因是：开窗前普查只能问端口，端口答不话的窗在它眼里等于不存在。
    实际运行中那几秒里浏览器还在装扩展、还没把调试服务拉起来，于是程序又开一扇 ——
    一次点击开出好几扇窗的现场就是这么来的。这里先给它 :data:`STARTING_WAIT` 秒。

    返回空表有两种意思，调用方要分清：

    * 根本没有「正在启动」的窗（``expect`` 为 0 且没有新鲜的端口文件）—— 正常路径，
      立刻返回，一秒都不等；
    * 等了 ``wait`` 秒它还是没答话 —— 那多半是启动失败留下的半截目录，照常新开一扇。

    ``expect`` 是进程侧普查已经点名的「正在启动」窗数：有它时即便端口文件还没写出来，
    也值得等一等。

    普查本身走 :func:`live_browser_dirs`（模块级，用例会把它钉成空表，免得真去读
    测试环境 ``%TEMP%`` 里遗留的窗）；只在用例显式传 ``probe`` 时才就地扫。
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
    """把用着这份资料目录的浏览器进程收掉（收尾兜底用，v0.17.3）。

    和 :func:`_kill_processes_using_profile` 是同一手，只是给外面一个明确的名字：
    程序关窗、退出时要能对**不属于本次对象**的那扇窗动手（已复用的窗口口 ``process``
    是 ``None``，只终结 process 会把它漏下来）。
    """
    from .. import browser_login

    browser_login._kill_processes_using_profile(Path(profile))


def _remove_dir(path: Path) -> bool:
    """尽力删掉一个目录，返回删没删掉（被占着时再试两下）。"""
    for attempt in range(3):
        try:
            shutil.rmtree(path)
            return True
        except OSError:
            if attempt == 2:
                return False
            time.sleep(0.2)
    return False  # pragma: no cover —— 循环里已经返回


def sweep_orphan_profiles(
    profile: Path,
    *,
    probe=None,
    kill=None,
    grace: float = STARTING_GRACE,
) -> tuple[list[Path], list[Path]]:
    """收掉先前批次程序退出时留下的孤儿窗口与临时目录（v0.17.3）。

    运行环境 2026-10-18 现场：程序退出后 ``%TEMP%\\xdao-export-browser-profile-15884``
    里那扇 Edge 还开着（端口 60463 还答话，占了 598 MB）。第二天用户重开程序，
    端口普查把它认成「还活着的程序窗口」—— 可它没有登录痕迹、横幅也早没了，用户
    根本不会去用它。这类孤儿窗还会让普查在「两扇窗两个罐」之间来回挑。

    规则只有两条：

    * 只动手清**临时/备用**资料目录（:func:`_is_our_profile_dir` 认的那两族）；
      持久目录 ``browser-profile`` 里的登录状态是用户下次还要用的，不碰；
    * 端口还答话的先问罐（:func:`window_userhash`）：有 userhash 的留着 —— 那是用户
      真登过的窗，可能正开在屏幕上；没有的才算孤儿，杀进程 + 删目录。

    ``grace`` 秒内刚写过端口文件的目录跳过：那可能是当前批次正在启动的窗。
    返回 ``(清掉的目录, 留下的目录)``，调用方拿去写一行日志。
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
            continue  # 刚起来的：可能是当前批次正在开的窗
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
    """有 ``DevToolsActivePort``、但那个端口**不答话**的自家目录名（v0.13.46）。

    这一类目录需要单独扫描：对账行一直「接=端口…、罐=browser-profile、
    全罐=1」，而同一屏的 F12 里明明有三条饼干含 userhash。逐窗读又一句都没多报 ——
    说明那把 userhash 所在的窗**不是**程序能问到的活窗。可能的两种形状靠这一族分开：
    那扇窗的调试端口已经死了（文件还在）⇒ 名字出现在这里；那扇窗压根不是程序开的
    （用户自己平时的浏览器）⇒ 这一族也空，只剩「请在那扇窗里登录或直接粘贴饼干」一条路。

    只报目录名、不报路径（这行会被界面截图贴到公开版面）。按端口文件修改时间倒序。
    """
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
