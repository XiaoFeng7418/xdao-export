"""下载、验证和安装 Windows 免安装包。

:mod:`xdao.update_check` 提供发布信息。原地升级要求程序目录和父目录可写，
源码运行或缺少启动器时需手动升级。新版通过离线自检后，由升级包内的辅助进程
等待旧进程退出，备份旧目录，再安装并启动新版。
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# 升级包目录和启动器名称与打包脚本共用。
from .appinfo import LAUNCHER_NAME, PAYLOAD_PREFIX, USER_AGENT
from .github_api import detect_proxy  # noqa: F401 - 保留 updater.detect_proxy 供现有调用方替换
from .github_api import proxy_handlers
from .paths import can_write_dir as _paths_can_write_dir
from .update_check import UpdateCheckError

#: 下载超时（秒）。
DOWNLOAD_TIMEOUT = 60.0
#: 单个升级包允许写入磁盘的最大字节数。
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
#: 系统临时目录中的升级暂存目录名。
STAGING_DIR_NAME = "xdao-export-update"
#: Windows 下辅助进程可能仍占用文件。暂存目录改名后由后续启动清理。
LEFTOVER_SUFFIX = ".leftover-"
#: 已改名目录的清理等待时间（秒）。确认辅助进程退出后可提前清理。
LEFTOVER_MIN_AGE = 30.0
#: 普通暂存目录的过期时间（秒），为下载、解压和自检预留时间。
STAGING_STALE_SECONDS = 600.0
#: 备份目录名格式为 ``<原目录名>.old-<年月日>-<时分秒>``。
BACKUP_SUFFIX = ".old-"
_BACKUP_TIME_FORMAT = "%Y%m%d-%H%M%S"
#: 从备份生成时间和目录修改时间中较晚的一项起算的保留期（秒）。
BACKUP_KEEP_SECONDS = 24 * 60 * 60
#: 等待旧进程退出的最长时间（秒）。
WAIT_FOR_EXIT_SECONDS = 60.0

SELFTEST_TIMEOUT = 180.0


def is_frozen() -> bool:
    """判断当前程序是否为打包版。"""
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """返回打包版的启动器目录或源码运行时的仓库根目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def launcher_path() -> Path:
    return app_dir() / LAUNCHER_NAME


def can_write_dir(path: Path) -> bool:
    """检查已有目录及其子目录的写入权限。

    目录不存在时直接返回 False，避免 :func:`xdao.paths.can_write_dir` 创建目录。
    """
    if not path.is_dir():
        return False
    return _paths_can_write_dir(path)


def default_staging_root() -> Path:
    import tempfile

    return Path(tempfile.gettempdir()) / STAGING_DIR_NAME


def _download_size(asset_size: int) -> str:
    if asset_size <= 0:
        return "大小未知"
    return f"{asset_size / 1024 / 1024:.1f} MB"


def download_asset(
    url: str,
    target: Path,
    *,
    proxy: str = "",
    timeout: float = DOWNLOAD_TIMEOUT,
    progress: Callable[[int, int], None] | None = None,
    opener_factory: Any = None,
) -> Path:
    """下载升级包到 ``target``。网络错误或超出大小限制时抛出 UpdateCheckError。

    ``progress`` 接收已写入字节数和总字节数，响应未声明大小时总数为 0。
    """
    if not url:
        raise UpdateCheckError("没有下载地址")
    handlers = proxy_handlers(proxy)
    build = opener_factory or urllib.request.build_opener
    opener = build(*handlers)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/octet-stream",
        },
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with opener.open(request, timeout=timeout) as response:
            total = int(response.headers.get("Content-Length") or 0)
            written = 0
            with open(target, "wb") as handle:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_DOWNLOAD_BYTES:
                        raise UpdateCheckError("升级包太大了，放弃")
                    handle.write(chunk)
                    if progress is not None:
                        progress(written, total)
    except UpdateCheckError:
        remove_quietly(target)
        raise
    except urllib.error.HTTPError as exc:
        remove_quietly(target)
        raise UpdateCheckError(f"下载失败（HTTP {exc.code}）") from exc
    except urllib.error.URLError as exc:
        remove_quietly(target)
        raise UpdateCheckError(f"下载失败（{exc.reason}）") from exc
    except OSError as exc:
        remove_quietly(target)
        raise UpdateCheckError(f"下载失败（{exc}）") from exc
    return target


def extract_payload(archive: Path, into: Path) -> Path:
    """仅解压并返回唯一匹配 PAYLOAD_PREFIX 的顶层目录。

    跳过其他顶层目录，拒绝目标目录下包含 ``..`` 或空路径段的条目。
    """
    if into.exists():
        shutil.rmtree(into, ignore_errors=True)
    into.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive) as zipped:
            names = zipped.namelist()
            roots = {
                name.replace("\\", "/").split("/")[0]
                for name in names
                if name.replace("\\", "/").split("/")[0]
            }
            payload_names = sorted(n for n in roots if n.startswith(PAYLOAD_PREFIX))
            if len(payload_names) != 1:
                raise UpdateCheckError("升级包里没找到程序目录")
            payload = payload_names[0]
            members = []
            for name in names:
                normalised = name.replace("\\", "/")
                parts = normalised.split("/")
                if not parts or parts[0] != payload:
                    continue
                if any(part in ("..", "") for part in parts):
                    raise UpdateCheckError("升级包里有不安全的路径")
                members.append(name)
            if not members:
                raise UpdateCheckError("升级包是空的")
            for name in members:
                zipped.extract(name, into)
    except zipfile.BadZipFile as exc:
        raise UpdateCheckError("升级包不是有效的 zip") from exc
    except OSError as exc:
        raise UpdateCheckError(f"解压失败（{exc}）") from exc
    return into / payload


def payload_launcher(payload: Path) -> Path:
    return payload / LAUNCHER_NAME


def run_selftest(
    exe: Path,
    timeout: float = SELFTEST_TIMEOUT,
    *,
    prefix: list[str] | None = None,
) -> tuple[bool, str]:
    """运行新版的 ``--selftest --offline``，返回是否通过及单行摘要。

    ``timeout`` 以秒计，超时、启动失败或退出码非零均视为未通过。
    测试可用 ``prefix`` 指定脚本解释器，默认直接运行可执行文件。
    """
    if not exe.exists():
        return False, "升级包里没有 xdao-export.exe"
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    command = [*(prefix or []), str(exe), "--selftest", "--offline"]
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired:
        return False, "新版本自检超时"
    except OSError as exc:
        return False, f"新版本跑不起来（{exc}）"
    text = (done.stdout or b"").decode("utf-8", "replace")
    if done.returncode == 0:
        return True, "新版本自检通过"
    tail = [line for line in text.splitlines() if line.strip()]
    detail = tail[-1].strip() if tail else f"退出码 {done.returncode}"
    return False, f"新版本自检没过：{detail}"


@dataclass
class UpgradePlan:
    """原地升级的可行性、目标路径和待退出进程。"""

    possible: bool
    reason: str = ""
    target: Path | None = None
    launcher: Path | None = None
    pid: int = 0

    @property
    def backup_dir(self) -> Path:
        if self.target is None:
            return Path()
        stamp = time.strftime(_BACKUP_TIME_FORMAT)
        return self.target.with_name(f"{self.target.name}{BACKUP_SUFFIX}{stamp}")


def plan_upgrade(
    *,
    target: Path | None = None,
    launcher: Path | None = None,
    frozen: bool | None = None,
    writable: Callable[[Path], bool] = can_write_dir,
) -> UpgradePlan:
    """检查原地升级条件，失败时在 ``reason`` 中提供可直接显示的原因。"""
    frozen_now = is_frozen() if frozen is None else frozen
    here = target or app_dir()
    exe = launcher or (here / LAUNCHER_NAME)
    if not frozen_now:
        return UpgradePlan(False, "源码运行时不能原地升级，请去下载页取免安装包", here, exe)
    if not exe.exists():
        return UpgradePlan(False, f"这个目录里没有 {LAUNCHER_NAME}，只好手工升级", here, exe)
    parent = here.parent
    if not writable(parent):
        return UpgradePlan(False, f"程序所在的上级目录写不进去（{parent}），只好手工升级", here, exe)
    if not writable(here):
        return UpgradePlan(False, f"程序目录写不进去（{here}），只好手工升级", here, exe)
    return UpgradePlan(True, "", here, exe, os.getpid())


def _pid_running(pid: int) -> bool:
    """判断进程是否仍在运行。

    Windows 上 ``os.kill(pid, 0)`` 无法可靠探测进程状态，改用 OpenProcess
    获取句柄并通过 WaitForSingleObject 检查退出状态。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _windows_pid_running(pid: int) -> bool:
    import ctypes

    SYNCHRONIZE = 0x00100000
    WAIT_TIMEOUT = 0x00000102
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, ctypes.c_ulong(pid).value)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def wait_for_exit(pid: int, timeout: float = WAIT_FOR_EXIT_SECONDS) -> bool:
    """等待指定进程退出，超时返回 False。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_running(pid):
            return True
        time.sleep(0.2)
    return not _pid_running(pid)


def swap_in(payload: Path, plan: UpgradePlan) -> Path:
    """将旧程序目录改名备份，再移入新版并返回备份路径。

    移入失败时，仅在目标路径不存在且备份仍可用时恢复原名。
    """
    if plan.target is None or not plan.possible:
        raise UpdateCheckError("这次升级没办法原地进行")
    target = plan.target
    backup = plan.backup_dir
    os.replace(target, backup)
    try:
        shutil.move(str(payload), str(target))
    except OSError:
        if not target.exists() and backup.exists():
            os.replace(backup, target)
        raise
    return backup


def _plain_entry(path: Path, kind: int) -> os.stat_result | None:
    info = path.lstat()
    # Windows 目录联接可能同时具有普通目录属性。
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return None
    return info if stat.S_IFMT(info.st_mode) == kind else None


def _installation_info(directory: Path) -> os.stat_result | None:
    """仅识别包含普通启动器文件和 _internal 目录的免安装包。"""
    info = _plain_entry(directory, stat.S_IFDIR)
    if info is None or _plain_entry(directory / LAUNCHER_NAME, stat.S_IFREG) is None:
        return None
    if _plain_entry(directory / "_internal", stat.S_IFDIR) is None:
        return None
    return info


def cleanup_backups(
    parent: Path | None = None, *, keep_seconds: float = BACKUP_KEEP_SECONDS
) -> list[Path]:
    """仅清理当前安装目录的过期备份，返回成功删除的路径。"""
    here = parent or app_dir()
    removed: list[Path] = []
    if not here.name or ".." in here.parts:
        return removed
    try:
        for ancestor in reversed(here.absolute().parents):
            if _plain_entry(ancestor, stat.S_IFDIR) is None:
                return removed
        if _installation_info(here) is None:
            return removed
        entries = list(here.parent.iterdir())
    except OSError:
        return removed
    prefix = here.name + BACKUP_SUFFIX
    now = time.time()
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        stamp = entry.name[len(prefix):]
        try:
            created = datetime.strptime(stamp, _BACKUP_TIME_FORMAT)
            # strptime 也接受部分省略前导零的日期，备份名必须和生成格式完全相同。
            if created.strftime(_BACKUP_TIME_FORMAT) != stamp:
                continue
            info = _installation_info(entry)
            if info is None:
                continue
            # 改名可能保留旧安装目录的 mtime，不能因此提前删除刚生成的备份。
            age = now - max(created.timestamp(), info.st_mtime)
        except (OSError, ValueError, OverflowError):
            continue
        if age < keep_seconds:
            continue
        try:
            shutil.rmtree(entry)
        except OSError:
            continue
        removed.append(entry)
    return removed


def spawn_helper(
    plan: UpgradePlan,
    payload: Path,
    *,
    exe: Path | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
) -> Any:
    """启动升级包中的辅助进程，调用方随后应退出。

    辅助进程使用包内的启动器和 ``_internal``，无需系统安装 Python 或运行 PowerShell。
    """
    helper_exe = exe or payload_launcher(payload)
    if not helper_exe.exists():
        raise UpdateCheckError("升级包里没有可用的程序文件")
    if plan.target is None:
        raise UpdateCheckError("不知道要换到哪个目录")
    args = [
        str(helper_exe),
        "--apply-update",
        str(plan.target),
        str(payload),
        str(plan.pid or os.getpid()),
        str(plan.launcher or (plan.target / LAUNCHER_NAME)),
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # 打包版没有控制台，尽量将辅助进程输出写入日志，打开日志失败仍可升级。
    try:
        log = open(  # noqa: SIM115 - 日志句柄传给子进程
            payload.parent.parent / "xdao-update.log", "a", encoding="utf-8"
        )
    except OSError:
        log = None
    if log is None:
        return popen(args, close_fds=True, creationflags=creationflags)
    return popen(args, close_fds=True, creationflags=creationflags, stdout=log, stderr=log)


def apply_update(
    target: Path,
    payload: Path,
    pid: int,
    launcher: Path,
    *,
    spawn: Callable[..., Any] = subprocess.Popen,
) -> int:
    """等待旧进程退出，替换目录并启动新版。

    替换和启动均成功时返回退出码 0，暂存目录清理失败不影响退出码。
    """
    out = sys.stdout
    if not wait_for_exit(pid):
        print(f"老进程（{pid}）一直没退出，这次不换了。", file=out)
        return 1
    if not payload.exists():
        print("升级包不见了，这次不换了。", file=out)
        return 1
    plan = UpgradePlan(True, "", target, launcher, 0)
    try:
        backup = swap_in(payload, plan)
    except OSError as exc:
        print(f"替换失败（{exc}），现场保持原样。", file=out)
        return 1
    print(f"已换上 {target.name}，旧版本留在 {backup.name}。", file=out)
    try:
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0)
        spawn(
            [str(launcher)],
            close_fds=True,
            cwd=str(target),
            creationflags=creationflags,
        )
    except OSError as exc:
        print(f"新版换好了，但没启动起来（{exc}），请自己打开 {launcher}。", file=out)
        return 1
    if _retire_staging(_staging_root_of(payload)) is not None:
        print("暂存目录已改名留记号，新版本下次启动会自己清掉。", file=out)
    return 0


def _remove_tree(path: Path, wait: float = 1.2) -> bool:
    """删除目录，文件仍被占用时每隔 0.25 秒重试，超时返回 False。"""
    deadline = time.monotonic() + max(wait, 0.0)
    while True:
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def _staging_root_of(payload: Path) -> Path:
    """按 STAGING_DIR_NAME 查找暂存目录，兼容不同的解压层级。

    未匹配时返回 ``payload.parent``，由调用方在清理前核对目录名。
    """
    for candidate in (payload.parent, *payload.parents):
        if candidate.name == STAGING_DIR_NAME:
            return candidate
    return payload.parent


def _cleanup_staging(payload: Path, wait: float = 1.2) -> None:
    """升级中止后清理暂存目录，删除失败时改名以便下次启动清理。"""
    root = _staging_root_of(payload)
    if root.name != STAGING_DIR_NAME:
        return
    if _remove_tree(root, wait):
        return
    _retire_staging(root)


def _retire_staging(root: Path) -> Path | None:
    """将进程号和时间戳追加到暂存目录名，供后续启动识别。

    Windows 可能因辅助进程仍占用文件而拒绝删除，升级完成后先尝试改名。
    """
    if root.name != STAGING_DIR_NAME:
        return None
    marker = root.with_name(f"{root.name}{LEFTOVER_SUFFIX}{os.getpid()}-{int(time.time())}")
    try:
        os.replace(root, marker)
    except OSError:
        return None
    return marker


def cleanup_staging_leftovers(
    root: Path | None = None, wait: float = 1.2, *, min_age: float | None = None
) -> int:
    """清理升级暂存目录并返回成功删除的目录数。

    普通目录按 STAGING_STALE_SECONDS 判断是否过期。已改名目录的辅助进程
    退出后可立即清理，否则按 LEFTOVER_MIN_AGE 判断。``min_age`` 可覆盖这两个期限，
    ``wait`` 指定单个目录的删除重试时限，单位均为秒。
    """
    parent = (root if root is not None else default_staging_root()).parent
    removed = 0
    try:
        entries = list(parent.iterdir())
    except OSError:
        return 0
    now = time.time()
    for entry in entries:
        name = entry.name
        helper_pid = 0
        if name == STAGING_DIR_NAME:
            limit = STAGING_STALE_SECONDS
        elif name.startswith(f"{STAGING_DIR_NAME}{LEFTOVER_SUFFIX}"):
            limit = LEFTOVER_MIN_AGE
            head = name[len(f"{STAGING_DIR_NAME}{LEFTOVER_SUFFIX}"):].split("-", 1)[0]
            if head.isdigit():
                helper_pid = int(head)
        else:
            continue
        if min_age is not None:
            limit = min_age
        try:
            age = now - entry.stat().st_mtime
        except OSError:
            continue
        if helper_pid and not _pid_running(helper_pid):
            pass  # 辅助进程已退出，无需等待目录过期。
        elif age < limit:
            continue
        if _remove_tree(entry, wait):
            removed += 1
    return removed


def cleanup_staging_leftovers_at_startup(
    root: Path | None = None,
    *,
    wait: float = 3.0,
    attempts: int = 5,
    gap: float = 6.0,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """启动时分轮清理升级残留，返回累计删除的目录数。

    新版启动时辅助进程可能仍占用文件，默认每隔 6 秒再试一次，共尝试 5 轮。
    """
    total = 0
    for attempt in range(max(1, attempts)):
        total += cleanup_staging_leftovers(root, wait)
        if attempt + 1 < attempts:
            sleep(gap)
    return total


def discard_staging(root: Path | None = None) -> None:
    """取消升级或自检失败后清理暂存目录，仅处理名称匹配的目录。"""
    target = root if root is not None else default_staging_root()
    if target.name != STAGING_DIR_NAME:
        return
    shutil.rmtree(target, ignore_errors=True)


def remove_quietly(path: Path) -> None:
    """删除文件，忽略文件不存在或被占用等系统错误。"""
    try:
        path.unlink()
    except OSError:
        pass
