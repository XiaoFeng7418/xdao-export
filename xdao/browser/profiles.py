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

#: 用进程内序号区分同一毫秒生成的路径。
_FRESH_PROFILE_SEQ = 0
def user_data_dir(config_dir: Path) -> Path:
    """返回配置目录下的独立浏览器资料路径，与日常浏览器资料分开。"""
    return Path(config_dir) / USER_DATA_DIR_NAME


def fallback_profile_dirs(profile: Path) -> list[Path]:
    """按尝试顺序返回备用资料路径，排除原目录。"""
    profile = Path(profile)
    parent = profile.parent
    options = [parent / f"{USER_DATA_DIR_NAME}-{os.getpid()}-{int(time.time())}", profile / "_new"]
    try:
        temp_root = Path(tempfile.gettempdir())
        options.append(temp_root / f"xdao-export-{USER_DATA_DIR_NAME}-{os.getpid()}")
    except OSError:  # pragma: no cover  缺少临时目录时仅使用配置路径
        pass
    return [candidate for candidate in options if candidate != profile]


def fresh_profile_dir() -> Path:
    """生成新的临时资料路径，避免上次启动遗留的状态影响登录。"""
    global _FRESH_PROFILE_SEQ
    _FRESH_PROFILE_SEQ += 1
    return Path(tempfile.gettempdir()) / (
        f"xdao-export-{USER_DATA_DIR_NAME}-{os.getpid()}-"
        f"{int(time.time() * 1000)}-{_FRESH_PROFILE_SEQ}"
    )


#: 启动失败时附加的 stderr 行数和字符数上限。
STDERR_TAIL_LINES = 5
STDERR_TAIL_CHARS = 600


def _stderr_log_path() -> Path:
    """生成本次启动的临时 stderr 日志路径。"""
    return Path(tempfile.gettempdir()) / (
        f"xdao-browser-stderr-{os.getpid()}-{time.time_ns()}.log"
    )


def _read_stderr_tail(
    path: Path, *, lines: int = STDERR_TAIL_LINES, limit: int = STDERR_TAIL_CHARS
) -> str:
    """合并日志末尾的非空行，限制总字符数。无法读取时返回空串。"""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    rows = [row.strip() for row in text.splitlines() if row.strip()]
    if not rows:
        return ""
    return " / ".join(rows[-lines:])[:limit]


#: 登录窗口与浏览器自检使用的临时资料目录前缀。
TEMP_DIR_PREFIXES = (f"xdao-export-{USER_DATA_DIR_NAME}", "xdao-browser-check-")


def _is_temp_profile_dir(path: Path) -> bool:
    """按父目录和名称前缀识别程序在系统临时目录下的资料路径。"""
    try:
        root = Path(tempfile.gettempdir())
    except OSError:  # pragma: no cover
        return False
    return path.parent == root and path.name.startswith(TEMP_DIR_PREFIXES)


#: 只匹配带数字进程号和时间戳的备用目录，避免误删持久目录。
_FALLBACK_DIR_RE = re.compile(rf"^{re.escape(USER_DATA_DIR_NAME)}-(\d+)-(\d+)$")


def _is_fallback_profile_dir(path: Path, profile: Path) -> bool:
    """按位置和完整命名格式识别与持久资料目录同级的备用目录。"""
    path = Path(path)
    profile = Path(profile)
    return path.parent == profile.parent and bool(_FALLBACK_DIR_RE.match(path.name))


def _first_line_of(exc: BaseException, limit: int = 90) -> str:
    """提取异常首行并限制长度，异常信息为空时记录异常类型。"""

    text = str(exc).strip()
    text = text.splitlines()[0].strip() if text else type(exc).__name__
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _is_our_profile_dir(path: Path, profile: Path) -> bool:
    """判断目录是否属于可清理的临时目录、同级备用目录或 _new 子目录。"""
    path = Path(path)
    profile = Path(profile)
    return (
        _is_temp_profile_dir(path)
        or _is_fallback_profile_dir(path, profile)
        or path == profile / "_new"
    )


#: 清理时保留近期修改的目录，避免影响其他实例。
SWEEP_MIN_AGE = 3600.0

#: 清理前单次调试端口检查的超时时间（秒）。
SWEEP_PROBE_TIMEOUT = 0.5

#: 仅在连续启动失败达到阈值后备份持久目录。
DEAD_PROFILE_STRIKES = 2

#: 记录随资料目录一同改名，新目录从零计数。
DEAD_PROFILE_MARKER = "login-failures.txt"


def _profile_in_use(profile: Path) -> bool:
    """检查资料目录中记录的调试端口是否响应。文件缺失或端口无响应时返回 False。"""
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
    """读取持久资料目录的连续启动失败次数，记录缺失或无效时返回零。"""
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
    """记录本次启动失败并返回连续失败次数。写入失败时返回零，防止误隔离。"""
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
    """成功启动后清除持久资料目录的失败记录。"""
    try:
        (Path(profile) / DEAD_PROFILE_MARKER).unlink()
    except OSError:  # pragma: no cover  可能尚无失败记录
        pass


def _quarantine_profile_dir(profile: Path, *, stamp: str | None = None) -> Path | None:
    """将异常资料目录改名备份，保留原内容。遇到重名时添加序号，失败时返回 None。"""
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
    return None  # pragma: no cover  同时间戳的备份序号已用尽


def _sweep_one_profile_dir(entry: Path, min_age: float, keep_set: set[Path]) -> bool:
    """跳过保留项、符号链接、近期修改或仍在使用的目录，仅删除成功时返回 True。"""
    from .. import browser_login

    if entry in keep_set:
        return False
    try:
        if entry.is_symlink() or not entry.is_dir():
            return False
        age = time.time() - entry.stat().st_mtime
    except OSError:  # pragma: no cover  目录消失或无法读取属性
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
    """清理系统临时目录中过期的程序资料目录，返回删除数量。"""
    try:
        root = Path(tempfile.gettempdir())
    except OSError:  # pragma: no cover
        return 0
    keep_set = {Path(item) for item in keep}
    try:
        entries = list(root.iterdir())
    except OSError:  # pragma: no cover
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
    """清理配置目录中过期的备用资料目录，保留持久目录和 keep 指定的路径。"""
    profile = Path(profile)
    keep_set = {Path(item) for item in keep} | {profile}
    try:
        entries = list(profile.parent.iterdir())
    except OSError:  # pragma: no cover
        return 0
    # _new 是持久目录的子目录，需单独加入候选。
    candidates = [entry for entry in entries if _is_fallback_profile_dir(entry, profile)]
    candidates.append(profile / "_new")
    deleted = 0
    for entry in candidates:
        if _sweep_one_profile_dir(entry, min_age, keep_set):
            deleted += 1
    return deleted
