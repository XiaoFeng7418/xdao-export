"""程序自建的资料目录、临时文件和过期清理。"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Iterable

from ..cdp import CdpError
from .defaults import USER_DATA_DIR_NAME

#: :func:`fresh_profile_dir` 的进程内序号：同一个毫秒里连叫两次也要拿到不同的名字。
_FRESH_PROFILE_SEQ = 0
def user_data_dir(config_dir: Path) -> Path:
    """浏览器用户目录在配置目录下的位置。

    使用独立浏览器 profile 的依据是：一是他可能正开着浏览器，
    同一个 profile 会被锁住（新进程只会把标签页丢给已开的窗口，不监听调试端口）；
    二是调试端口和临时登录态都不该落进他的日常浏览记录里。
    """
    return Path(config_dir) / USER_DATA_DIR_NAME


def fallback_profile_dirs(profile: Path) -> list[Path]:
    """``profile`` 用不了时的备用目录（按顺序试）。

    实际运行中遇到过这一条：配置目录里的 ``browser-profile`` 因为权限或占用，
    浏览器一碰就是「[WinError 5] 拒绝访问」，用户看到的就是一句
    「打开浏览器失败」，怎么点都打不开。这时候换到临时目录下的一个新 profile
    通常就能起来 —— 登录窗口本来就是临时的，放哪儿都能用。

    优先复用同一个父目录下带后缀的新目录（把浏览器状态留在用户自己的配置目录里），
    只有父目录本身也写不进去，才退到系统临时目录。
    """
    profile = Path(profile)
    parent = profile.parent
    options = [parent / f"{USER_DATA_DIR_NAME}-{os.getpid()}-{int(time.time())}", profile / "_new"]
    try:
        temp_root = Path(tempfile.gettempdir())
        options.append(temp_root / f"xdao-export-{USER_DATA_DIR_NAME}-{os.getpid()}")
    except OSError:  # pragma: no cover —— 拿不到临时目录就算了
        pass
    return [candidate for candidate in options if candidate != profile]


def fresh_profile_dir() -> Path:
    """一个新的、系统临时目录下的浏览器资料目录。

    登录流程需要**先**使用它（v0.13.9 起，见 :meth:`LoginBrowser.start`）：
    ``--check-browser`` 走的就是这个位置，实际运行中「登录点不动、可自检里浏览器又
    起得来」的时候，差别往往只在资料目录 —— 配置目录里那个是从上一次登录留到
    现在的，里面存着会话状态，坏掉之后浏览器一起来就退（典型现场是 Edge 退出码
    21），而每次换一个空的就没事。登录窗口本来就是临时的，用完就删。

    名字里除了毫秒还要带一个进程内的序号：同一个毫秒里连叫两次（用例就这么干）
    光靠毫秒会撞成同一个目录。
    """
    global _FRESH_PROFILE_SEQ
    _FRESH_PROFILE_SEQ += 1
    return Path(tempfile.gettempdir()) / (
        f"xdao-export-{USER_DATA_DIR_NAME}-{os.getpid()}-"
        f"{int(time.time() * 1000)}-{_FRESH_PROFILE_SEQ}"
    )


#: 浏览器自己那几句「启动失败原因」是写在 stderr 上的；v0.13.40 起把它留到临时
#: 日志里，报「刚起来就退出了」时最多带上这么多行、这么多字符。
STDERR_TAIL_LINES = 5
STDERR_TAIL_CHARS = 600


def _stderr_log_path() -> Path:
    """这次启动给浏览器 stderr 用的临时日志文件（v0.13.40）。

    名字故意不带 :data:`TEMP_DIR_PREFIXES` 里那两个前缀：它是个几 KB 的小文件，
    不是资料目录，别让清扫函数把它当目录看。
    """
    return Path(tempfile.gettempdir()) / (
        f"xdao-browser-stderr-{os.getpid()}-{time.time_ns()}.log"
    )


def _read_stderr_tail(
    path: Path, *, lines: int = STDERR_TAIL_LINES, limit: int = STDERR_TAIL_CHARS
) -> str:
    """读浏览器自己最后那几行话；文件不在、读不动、是空文件都回空串。

    行与行之间用 `` / `` 连成一行：这些话要嵌进一句错误文案里，单行比多行好读，
    也免得一次往日志里塞进十几行。
    """
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    rows = [row.strip() for row in text.splitlines() if row.strip()]
    if not rows:
        return ""
    return " / ".join(rows[-lines:])[:limit]


#: 项目建在系统临时目录下的目录名前缀：登录用的临时资料目录，以及 ``--check-browser``
#: 自检时那一份（``browser_check`` 用 ``mkdtemp(prefix="xdao-browser-check-")`` 建的）。
#: 两样都是临时的、都该在收尾时删掉，所以清理时要一起认。
TEMP_DIR_PREFIXES = (f"xdao-export-{USER_DATA_DIR_NAME}", "xdao-browser-check-")


def _is_temp_profile_dir(path: Path) -> bool:
    """这个资料目录是否「项目建在系统临时目录下」的那种（是就该由项目负责删）。

    认位置 + 名字前缀：系统临时目录下的 ``xdao-export-browser-profile…`` 与
    ``xdao-browser-check-…``。备用候选里也有一个是这么命名的
    （见 :func:`fallback_profile_dirs`），它同样是项目建出来的，
    收尾得一起清。用户配置目录里的 ``browser-profile`` 不在此列 —— 那是他自己的资料，
    留着下次还能用，不能替他删。
    """
    try:
        root = Path(tempfile.gettempdir())
    except OSError:  # pragma: no cover —— 拿不到临时目录就算不是
        return False
    return path.parent == root and path.name.startswith(TEMP_DIR_PREFIXES)


#: 配置目录下「备用资料目录」的名字：``browser-profile-<PID>-<时间戳>``
#: （见 :func:`fallback_profile_dirs`）。两段都必须是纯数字 —— 认名字要认到这么死，
#: 才不会把持久的 ``browser-profile``、或者用户自己起的名字误收掉。
_FALLBACK_DIR_RE = re.compile(rf"^{re.escape(USER_DATA_DIR_NAME)}-(\d+)-(\d+)$")


def _is_fallback_profile_dir(path: Path, profile: Path) -> bool:
    """这个目录是否项目建在**配置目录**里的备用资料目录（v0.13.39）。

    这一族曾经是没人收的垃圾：:func:`fallback_profile_dirs` 在配置目录这一级建的名字
    带着当时进程的 PID 和时间戳，下一个进程猜不出名字；而
    :meth:`LoginBrowser.cleanup_temp_profile` 当时只记 ``%TEMP%`` 那一族
    （:func:`_is_temp_profile_dir`）⇒ 程序被强杀（或者某次「起来就退」之后没走到收尾）
    时，它们就留在用户自己的配置目录里。运行环境 2026-10-01 量到过两个：
    ``browser-profile-12268-1790850954``（96 个文件 / 5.6MB）与
    ``browser-profile-12268-1790850956``（66 个文件 / 6.3MB）。v0.13.39 起两边都认。
    """
    path = Path(path)
    profile = Path(profile)
    return path.parent == profile.parent and bool(_FALLBACK_DIR_RE.match(path.name))


def _first_line_of(exc: BaseException, limit: int = 90) -> str:
    """把异常压成一行，放进运行日志（v0.17.5）。

    日志是给「事后对账」看的：一行一句、意思完整，比 traceback 好读。
    太长的说一半就够 —— 后半截通常是重复的提示。
    """

    text = str(exc).strip()
    text = text.splitlines()[0].strip() if text else type(exc).__name__
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _is_our_profile_dir(path: Path, profile: Path) -> bool:
    """这个资料目录是否项目**自己建出来、该由项目收尾删掉**的那种。

    用户配置目录里那份持久的 ``browser-profile`` 靠名字/位置两道规则挡在外面
    （它既不在系统临时目录下，名字也不符合 ``browser-profile-<数字>-<数字>``），
    那是他下次还要用的登录状态，不能替他删。注意 ``--check-browser`` 那条路会把
    自建在 ``%TEMP%`` 里的那份**当成** ``profile`` 传进来，那一份照样算项目的。
    """
    path = Path(path)
    profile = Path(profile)
    return (
        _is_temp_profile_dir(path)
        or _is_fallback_profile_dir(path, profile)
        or path == profile / "_new"
    )


#: 启动时扫旧临时资料目录的年龄门槛（秒）：比这新的不碰（多半是别的实例正开着登录窗口）。
SWEEP_MIN_AGE = 3600.0

#: 扫的时候问一次调试端口的等待上限（秒）。只问一次 —— 这里不是在等浏览器起来。
SWEEP_PROBE_TIMEOUT = 0.5

#: 持久资料目录（``browser-profile``）连着几次「刚起来就退出」就判它没救了（v0.13.41）。
#: 判据不是「失败过」而是「**连着**失败」：偶尔一次可能是安全软件正忙、或者用户手快
#: 又点了一次，攒够两次才值得动用户自己的目录。
DEAD_PROFILE_STRIKES = 2

#: 把「连着几次刚起来就退出」记在持久资料目录里的文件名（v0.13.41）。
#: 写在资料目录**里面**不是别处：目录一改名让位，这份账跟着一起走，天然清零。
DEAD_PROFILE_MARKER = "login-failures.txt"


def _profile_in_use(profile: Path) -> bool:
    """这一份临时资料目录是否还有活着的浏览器在用。

    看 ``DevToolsActivePort`` 里那个端口答不答话：浏览器还开着这个目录时它一定答话
    （程序被强杀时浏览器自己会活下来），那一份就不能删。文件不在、端口是死的、
    接口报错，都算没人用。
    """
    from .. import browser_login

    try:
        text = (profile / "DevToolsActivePort").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    try:
        port = browser_login.parse_devtools_port(text)
    except CdpError:
        return False
    from ..cdp import _http_json_once

    try:
        _http_json_once(f"http://127.0.0.1:{port}/json/version", timeout=SWEEP_PROBE_TIMEOUT)
    except CdpError:
        return False
    return True


def _dead_profile_strikes(profile: Path) -> int:
    """读持久资料目录里记的「连着几次刚起来就退出」（v0.13.41）。

    只认第一行那个整数；文件不在、读不动、内容不是数字，一律算 0 次
    —— 宁可少记一笔，也不能凭一份读不懂的账去动用户的目录。
    """
    try:
        text = (Path(profile) / DEAD_PROFILE_MARKER).read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return max(0, int(line))
        except ValueError:
            return 0
    return 0


def _note_dead_profile_strike(profile: Path, note: str = "") -> int:
    """记一次「刚起来就退出」，返回连着的次数；写不进去就回 0（不拿它赌任何事）。

    跨进程保留状态记录的原因是：实际运行中「这一份资料目录的旧状态坏了」是一票否决式的病
    —— 只要那份目录不换掉，用户每次点「用浏览器登录」都是同一个下场，界面上看不出
    任何变化。所以次数必须留在盘上，而放在**用户配置目录那份持久资料目录里面**正合适。
    """
    profile = Path(profile)
    count = _dead_profile_strikes(profile) + 1
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        (profile / DEAD_PROFILE_MARKER).write_text(
            f"{count}\n{stamp}{(' ' + note) if note else ''}\n", encoding="utf-8"
        )
    except OSError:
        return 0
    return count


def _clear_dead_profile_strikes(profile: Path) -> None:
    """这一份目录又顺利起来了，账就清了（v0.13.41）。"""
    try:
        (Path(profile) / DEAD_PROFILE_MARKER).unlink()
    except OSError:  # pragma: no cover —— 本来就没有这份账是常态
        pass


def _quarantine_profile_dir(profile: Path, *, stamp: str | None = None) -> Path | None:
    """把没救的资料目录改名让位，返回改名后的路径（v0.13.41；只改名，**绝不删**）。

    名字取 ``browser-profile.damaged-<时间戳>``：既不符合备用目录那一族的严格命名
    （``browser-profile-<数字>-<数字>``，见 :func:`_is_fallback_profile_dir`），也不在
    临时目录前缀里，所以两个清扫函数都不会把它当垃圾同时删掉 —— 里面存的是用户
    以前的登录状态，留着他随时可以自己删、或者改名回来接着用。

    ``stamp`` 只给用例用（好把名字钉死），正常调用留空。
    """
    profile = Path(profile)
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    for index in range(1, 100):
        suffix = "" if index == 1 else f"-{index}"
        target = profile.with_name(f"{profile.name}.damaged-{stamp}{suffix}")
        if target.exists():
            continue
        try:
            profile.rename(target)
        except OSError:
            return None
        return target
    return None  # pragma: no cover —— 同一秒里攒出 99 个同名备份才会走到这儿


def _sweep_one_profile_dir(entry: Path, min_age: float, keep_set: set[Path]) -> bool:
    """试删一个「程序管理的」资料目录，真删掉了才回 True。

    两个扫法（临时目录族、配置目录下的备用族）共用这一段判据，见
    :func:`sweep_stale_temp_profiles` 里那三条。
    """
    from .. import browser_login

    if entry in keep_set:
        return False
    try:
        if entry.is_symlink() or not entry.is_dir():
            return False
        age = time.time() - entry.stat().st_mtime
    except OSError:  # pragma: no cover —— 刚被别人删掉了、或读不到属性
        return False
    if age < min_age:
        return False
    if browser_login._profile_in_use(entry):
        return False
    shutil.rmtree(entry, ignore_errors=True)
    return not entry.exists()


def sweep_stale_temp_profiles(
    *, min_age: float = SWEEP_MIN_AGE, keep: Iterable[Path] = ()
) -> int:
    """把以前留下的临时资料目录扫掉，返回删掉几个。

    :meth:`LoginBrowser.cleanup_temp_profile` 只在**程序自己收尾**时删。程序被强杀
    （任务管理器结束进程、停电、被安全软件拦下）就没人收尾，那些目录会一直躺在
    ``%TEMP%`` 里 —— 实际运行中量到过 147 个，多数是空壳，也有一次登录十几 MB 的。

    三条全中才删：在系统临时目录下且名字前缀是项目的（:data:`TEMP_DIR_PREFIXES`）；
    目录的修改时间比 ``min_age`` 秒还老（刚建出来的多半是别的实例正在用）；
    **调试端口没人答话**（见 :func:`_profile_in_use`）。``keep`` 里的路径一律不碰
    （这次会话自己建的那几份）。删不掉的留着，下次启动再说 —— 这里不跟文件较劲。
    """
    try:
        root = Path(tempfile.gettempdir())
    except OSError:  # pragma: no cover —— 拿不到临时目录就没什么可扫的
        return 0
    keep_set = {Path(item) for item in keep}
    try:
        entries = list(root.iterdir())
    except OSError:  # pragma: no cover —— 临时目录列不出来就算了
        return 0
    deleted = 0
    for entry in entries:
        if not _is_temp_profile_dir(entry):
            continue
        if _sweep_one_profile_dir(entry, min_age, keep_set):
            deleted += 1
    return deleted


def sweep_stale_fallback_profiles(
    profile: Path, *, min_age: float = SWEEP_MIN_AGE, keep: Iterable[Path] = ()
) -> int:
    """把配置目录下遗留的备用资料目录扫掉，返回删掉几个（v0.13.39）。

    扫的是 :func:`fallback_profile_dirs` 在配置目录这一级建的那一族
    （``browser-profile-<PID>-<时间戳>``，认名字认到纯数字为止），外加
    ``profile/_new``（同一族的「里面那份」）。判据与
    :func:`sweep_stale_temp_profiles` 完全一样：**名字严格对得上**、目录比
    ``min_age`` 秒还老、**调试端口没人答话**，三条全中才删。``keep`` 里的一律不碰。

    绝不碰 ``profile`` 本体：那是用户下次还要用的资料目录（里面存着他的登录状态），
    名字也不符合那条严格规则 —— 两道保险。
    """
    profile = Path(profile)
    keep_set = {Path(item) for item in keep} | {profile}
    try:
        entries = list(profile.parent.iterdir())
    except OSError:  # pragma: no cover —— 配置目录列不出来就算了
        return 0
    # profile/_new 不在 parent 那一层，单独算一个候选。
    candidates = [entry for entry in entries if _is_fallback_profile_dir(entry, profile)]
    candidates.append(profile / "_new")
    deleted = 0
    for entry in candidates:
        if _sweep_one_profile_dir(entry, min_age, keep_set):
            deleted += 1
    return deleted
