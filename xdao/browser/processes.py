"""系统进程查询及其输出格式解析。"""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

from .defaults import USER_DATA_DIR_NAME


def _parse_program_profile_lines(text: str, profile: Path) -> list[Path]:
    """从进程侧普查的输出里认出自家资料目录（v0.13.37）。

    每行形如 ``PID<TAB>整条命令行``；抠出所有 ``--user-data-dir=``（路径带空格时
    会被整体加引号，先剥掉）再筛「程序自己的」两族，口径和
    :func:`_is_temp_profile_dir` / :func:`fallback_profile_dirs` 一致：

    - 配置目录下名字以 ``browser-profile`` 开头的（现场目录和它的全部备用目录），
      外加现场目录里那个 ``_new`` 候选；
    - %TEMP% 下带项目前缀的（登录临时目录与 ``--check-browser`` 自检目录）。

    用户自己浏览器的 ``User Data`` 两族都不沾 —— 这是铁律：**普查永远不许碰他
    自己的窗**。比对不分大小写（Windows 路径本来就不分）。返回去重后的目录表。
    """
    from .. import browser_login

    own_parent = str(profile.parent).lower()
    prefix = USER_DATA_DIR_NAME.lower()
    temp_prefixes = tuple(item.lower() for item in browser_login.TEMP_DIR_PREFIXES)
    try:
        temp_root = str(Path(tempfile.gettempdir())).lower()
    except OSError:  # pragma: no cover —— 拿不到临时目录就只认配置目录那族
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
    """进程侧普查：此刻有哪些**活进程**正用着项目家的资料目录（v0.13.37）。

    仅按调试端口普查可能遗漏活动进程：饼干窗硬刷新都不弹回登录页 ——
    那扇窗的进程罐里明明有一张有效 userhash；程序的对账却写着 页=1（只有登录页）、
    整罐只有 PHPSESSID。两边都是真的，因为它们是**两个浏览器进程**：旧那扇的
    ``DevToolsActivePort`` 被后来哪一轮 ``_launch`` 预删了（:meth:`_launch` 里那手
    unlink），端口普查（:func:`live_browser_dirs`）只能问「名字猜得到的目录」，
    备用目录的名字带着当时进程的 PID 和时间戳，新进程猜不出 —— 于是旧窗彻底隐形。

    这一手不看端口文件，直接问操作系统：列出所有 msedge/chrome 进程的命令行，
    认出自家目录（:func:`_parse_program_profile_lines`）。查不到、非 Windows、
    powershell 被拦，一律回空表 —— 它是普查的补刀，不该拦下登录的正路。
    """
    from .. import browser_login

    if not browser_login._PROCESS_CENSUS:  # 用例把它关掉：这一手要真起一个 powershell
        return []
    # 和 :func:`_kill_processes_using_profile` 同一个理由：当场 import 标准库，
    # 不走本模块顶部那个名字 —— 用例会把 subprocess.Popen 换成假浏览器。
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
    except (OSError, _subprocess.SubprocessError):  # pragma: no cover —— 尽力而为
        return []
    return _parse_program_profile_lines(browser_login._decode_ps_output(done.stdout or b""), profile)


def _parse_profile_process_pids(text: str, profile: Path) -> list[int]:
    """从进程侧普查的输出里挑出「命令行里正拿着这个资料目录」的 PID（v0.13.46，只读）。

    每行形如 ``PID<TAB>整条命令行``；命令行里所有 ``--user-data-dir=`` 都抠出来，
    只认**恰好等于** ``profile`` 的那个（不认备用目录：备用目录是程序自己开的
    一次性窗，不是「用户可能在里面登录的那扇」）。
    """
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
            except ValueError:  # pragma: no cover —— 表头行之类
                pass
            break
    return pids


def profile_process_pids(profile: Path) -> list[int]:
    """问一次系统：此刻有几个浏览器进程正拿着这个资料目录（v0.13.46，**只读**）。

    独立查询进程数量的依据是：程序 CDP 读到的那只罐里只有一条
    PHPSESSID、逐窗读也没探到别的活窗口，可用户在同一个目录名（``browser-profile``）
    的另一扇窗里明明登着、F12 里三条饼干都在。同一只罐不可能一条也读不到，
    只有两种形状说得通：

    * 还有**另一个浏览器进程**也在用这个名字的目录（Windows 上第二个实例发现
      目录被占时可能另开一份内存罐），它不会出现在端口普查里（端口文件被新的
      一轮 :meth:`LoginBrowser._launch` 覆盖/占着，或压根不是程序起的）；
    * 用户是**在自己平时的浏览器**里登录的 —— 那种情况这表里也只有程序自己那一个
      pid，比例才是可分辨的：pid 多于一个 ⇒ 前者；只有一个 ⇒ 后者。

    非 Windows、powershell 被拦、普查被用例关掉（``_PROCESS_CENSUS``）一律回空表 ——
    这一手只用来给日志多一行证据，绝不许拦下登录的正路。
    """
    from .. import browser_login

    if not browser_login._PROCESS_CENSUS:
        return []
    # 和 :func:`program_profile_dirs` 同一个理由：当场 import 标准库。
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
    except (OSError, _subprocess.SubprocessError):  # pragma: no cover —— 尽力而为
        return []
    return _parse_profile_process_pids(browser_login._decode_ps_output(done.stdout or b""), profile)


def _parse_user_data_dir(text: str) -> str:
    """从一段命令行里抠出 ``--user-data-dir=…``（v0.13.51，只读）。"""
    for raw in re.findall(r"--user-data-dir=(\"[^\"]*\"|\S+)", text or "", flags=re.IGNORECASE):
        path = raw.strip().strip('"').strip()
        if path:
            return path
    return ""


def profile_of_process(pid: int, *, timeout: float = 20.0) -> str:
    """问系统：这个 PID 的浏览器**真正**在用哪只资料目录（v0.13.51，**只读**）。

    不能仅依赖 ``used_profile``：那是程序**打算**用的候选目录，不一定就是眼前这只
    浏览器真在用的那只。复现时的对账行报的是配置目录里的
    ``…/xdao-export/browser-profile``，可磁盘上那只罐一个多月没被碰过、``Cookies``
    一行都没有 —— 那只浏览器其实用的是 %TEMP% 里的一次性目录（关窗就删），
    日志里那行路径把「哪一只罐」指错了方向。命令行才是实据。

    非 Windows、PID 为空、powershell 被拦一律回空串：这一手只给日志添证据，
    绝不许拦下登录的正路。
    """
    from .. import browser_login

    if not browser_login._IS_WINDOWS or not pid:
        return ""
    # 和 :func:`profile_process_pids` 同一个理由：当场 import 标准库，躲开用例的替身。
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
    except (OSError, _subprocess.SubprocessError):  # pragma: no cover —— 尽力而为
        return ""
    return _parse_user_data_dir(browser_login._decode_ps_output(done.stdout or b""))


def _kill_process_tree(process: subprocess.Popen[bytes]) -> None:
    """强杀，并且尽量连子进程一起收掉。

    浏览器把渲染、GPU、崩溃上报拆成一堆子进程，它们同样占着用户目录里的文件：
    只 terminate 父进程的话，界面层随后删临时目录会失败，在 %TEMP% 里留下删不掉的垃圾。
    ``taskkill /T`` 收的是当前实例启动的这一棵进程树，不会碰到用户自己开着的浏览器。
    任何一步失败都不抛异常 —— 收尾阶段的报错不该盖住真正的问题。
    """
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
    """把命令行里带这个资料目录的浏览器进程收掉（只为让目录删得掉）。

    增加该处理步骤的原因是：浏览器是多进程的，**父进程退出不等于子进程都走了** ——
    实际运行中就是这么留下过一批还开着 ``--user-data-dir=<临时目录>`` 的 msedge 子进程，
    把目录里的文件句柄按着，界面层随后怎么删都删不干净。``taskkill /T`` 只收得住
    当前实例启动的那一棵树，收不住「父进程已经把活交出去、自己先退了」的那些。

    用绝对路径匹配命令行，免得把用户自己开着的浏览器窗口误伤；查不到就什么都不做。

    **这里的 ``subprocess`` 是当场 import 标准库拿的**，不走本模块顶部那个名字：
    用例会把 ``browser_login.subprocess.Popen`` 换成替身来假装浏览器，收尾时要是
    同时用了那个替身，就会在测试里真去弹一个 powershell。收尾这一手没有别的意思，
    就是想删目录，不该被替身带着走。
    """
    from .. import browser_login

    if not browser_login._KILL_PROFILE_PROCESSES:  # 用例把它关掉：里面要真起一个 powershell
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
    except (OSError, _subprocess.SubprocessError):  # pragma: no cover —— 尽力而为
        pass
