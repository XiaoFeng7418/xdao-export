"""系统进程查询及其输出格式解析。"""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

from .defaults import USER_DATA_DIR_NAME


def _parse_program_profile_lines(text: str, profile: Path) -> list[Path]:
    """从进程列表中提取程序使用的资料目录，忽略路径大小写并按出现顺序去重。

    每行包含进程号和命令行，以制表符分隔。仅接受配置路径和临时目录中
    符合命名规则的候选目录。
    """
    from .. import browser_login

    own_parent = str(profile.parent).lower()
    prefix = USER_DATA_DIR_NAME.lower()
    temp_prefixes = tuple(item.lower() for item in browser_login.TEMP_DIR_PREFIXES)
    try:
        temp_root = str(Path(tempfile.gettempdir())).lower()
    except OSError:  # pragma: no cover  临时目录不可用时只检查配置路径
        temp_root = ""
    found: list[Path] = []
    seen: set[str] = set()
    for line in text.splitlines():
        _, _, command_line = line.partition("\t")
        if not command_line:
            continue
        for raw in re.findall(r"--user-data-dir=(\"[^\"]*\"|\S+)", command_line, flags=re.IGNORECASE):
            raw = raw.strip('"').rstrip("\\/")
            if not raw:
                continue
            path = Path(raw)
            name = path.name.lower()
            parent = str(path.parent).lower()
            ours = (parent == own_parent and name.startswith(prefix)) or (
                parent == str(profile).lower() and name == "_new"
            ) or (bool(temp_root) and parent == temp_root and name.startswith(temp_prefixes))
            key = raw.lower()
            if ours and key not in seen:
                seen.add(key)
                found.append(path)
    return found


def program_profile_dirs(profile: Path) -> list[Path]:
    """查询运行中浏览器使用的程序资料目录，补充端口文件检查遗漏的窗口。

    查询被禁用或失败时返回空列表。
    """
    from .. import browser_login

    if not browser_login._PROCESS_CENSUS:
        return []
    # 单独引用标准库，避免依赖测试中替换的浏览器启动接口。
    import subprocess as _subprocess

    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' or Name='chrome.exe'\" |"
        " ForEach-Object { if ($_.CommandLine -match '--user-data-dir') {"
        " \"$($_.ProcessId)`t$($_.CommandLine)\" } }"
    )
    try:
        done = _subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", browser_login._PS_UTF8 + script],
            capture_output=True,
            timeout=20.0,
            creationflags=getattr(_subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, _subprocess.SubprocessError):  # pragma: no cover
        return []
    return _parse_program_profile_lines(browser_login._decode_ps_output(done.stdout or b""), profile)


def _parse_profile_process_pids(text: str, profile: Path) -> list[int]:
    """按完整资料目录路径筛选进程号，忽略大小写和末尾的目录分隔符。"""
    wanted = str(profile).rstrip("\\/").lower()
    pids: list[int] = []
    for line in text.splitlines():
        head, _, command_line = line.partition("\t")
        if not command_line:
            continue
        for raw in re.findall(r"--user-data-dir=(\"[^\"]*\"|\S+)", command_line, flags=re.IGNORECASE):
            if raw.strip('"').rstrip("\\/").lower() != wanted:
                continue
            try:
                pids.append(int(head.strip()))
            except ValueError:  # pragma: no cover  忽略无效的进程号
                pass
            break
    return pids


def profile_process_pids(profile: Path) -> list[int]:
    """查询使用指定资料目录的浏览器进程号，查询被禁用或失败时返回空列表。"""
    from .. import browser_login

    if not browser_login._PROCESS_CENSUS:
        return []
    import subprocess as _subprocess

    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' or Name='chrome.exe'\" |"
        " ForEach-Object { if ($_.CommandLine -match '--user-data-dir') {"
        " \"$($_.ProcessId)`t$($_.CommandLine)\" } }"
    )
    try:
        done = _subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", browser_login._PS_UTF8 + script],
            capture_output=True,
            timeout=20.0,
            creationflags=getattr(_subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, _subprocess.SubprocessError):  # pragma: no cover
        return []
    return _parse_profile_process_pids(browser_login._decode_ps_output(done.stdout or b""), profile)


def _parse_user_data_dir(text: str) -> str:
    """提取命令行中首个非空的 --user-data-dir 参数值，支持带引号的路径。"""
    for raw in re.findall(r"--user-data-dir=(\"[^\"]*\"|\S+)", text or "", flags=re.IGNORECASE):
        path = raw.strip().strip('"').strip()
        if path:
            return path
    return ""


def profile_of_process(pid: int, *, timeout: float = 20.0) -> str:
    """在 Windows 上读取指定进程的资料目录参数，无法确定时返回空串。"""
    from .. import browser_login

    if not browser_login._IS_WINDOWS or not pid:
        return ""
    import subprocess as _subprocess

    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        f"Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\" |"
        " Select-Object -ExpandProperty CommandLine"
    )
    try:
        done = _subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", browser_login._PS_UTF8 + script],
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(_subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, _subprocess.SubprocessError):  # pragma: no cover
        return ""
    return _parse_user_data_dir(browser_login._decode_ps_output(done.stdout or b""))


def _kill_process_tree(process: subprocess.Popen[bytes]) -> None:
    """结束浏览器进程，在 Windows 上同时结束其子进程以释放文件句柄。"""
    from .. import browser_login

    try:
        if browser_login._IS_WINDOWS:
            browser_login.subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdin=browser_login.subprocess.DEVNULL,
                stdout=browser_login.subprocess.DEVNULL,
                stderr=browser_login.subprocess.DEVNULL,
                creationflags=getattr(browser_login.subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        else:
            process.kill()
    except OSError:
        pass


def _kill_processes_using_profile(profile: Path) -> None:
    """在 Windows 上清理命令行包含指定资料目录的浏览器进程。

    启动进程可能先退出，剩余进程仍会占用目录。此处仅供程序浏览器收尾使用。
    """
    from .. import browser_login

    if not browser_login._KILL_PROFILE_PROCESSES:
        return
    import subprocess as _subprocess

    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' or Name='chrome.exe'\" |"
        f" Where-Object {{ $_.CommandLine -like '*{profile}*' }} |"
        " ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    try:
        _subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", browser_login._PS_UTF8 + script],
            stdin=_subprocess.DEVNULL,
            stdout=_subprocess.DEVNULL,
            stderr=_subprocess.DEVNULL,
            timeout=20.0,
            creationflags=getattr(_subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, _subprocess.SubprocessError):  # pragma: no cover
        pass
