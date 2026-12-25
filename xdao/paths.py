"""导出、缓存和自检共用的目录写入检查与备用目录选择。

系统可能单独限制测试文件。探测结果用于选择目录和提示用户，
实际写入失败时由调用方报告目标文件名和系统错误。
"""

from __future__ import annotations

import os
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class OutputDirNotWritable(Exception):
    """无法创建指定的输出目录。"""


# 测试文件使用普通文件名。某些系统策略会限制隐藏文件或特定扩展名。
PROBE_NAME = "xdao-write-test.tmp"
PROBE_ALT_NAME = "xdao-write-test.txt"


def _probe_path(target: Path, name: str) -> Path:
    return target / f"{uuid.uuid4().hex[:12]}-{name}"


def _write_probe(probe: Path) -> None:
    """独占创建测试文件，仅在创建成功后清理本次文件。"""
    handle = probe.open("x", encoding="utf-8")
    try:
        with handle:
            handle.write("ok")
    finally:
        with suppress(OSError):
            probe.unlink()


def ensure_writable(output_dir: Path | str, kind: str = "导出") -> Path:
    """创建目录并尝试写入，仅在目录无法创建时抛出 OutputDirNotWritable。"""
    target = Path(output_dir)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OutputDirNotWritable(
            f"{kind}目录无法创建：{target}\n{exc}\n"
            "请换一个可写的目录，或检查该位置的权限。"
        ) from exc

    with suppress(OSError):
        _write_probe(_probe_path(target, PROBE_NAME))
    return target


def _probe_once(target: Path, name: str) -> str:
    """在目标目录和临时子目录中试写文件。成功返回空串，失败返回出错步骤和原因。

    缓存和导出都可能使用子目录，父目录可写并不保证能在子目录中写入。
    """
    probe = _probe_path(target, name)
    try:
        _write_probe(probe)
    except OSError as exc:
        return f"写入测试文件 {probe.name} 时：{exc}"
    child = target / f"{name}.d{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        child.mkdir()
    except OSError as exc:
        return f"建子目录 {child.name} 时：{exc}"
    try:
        _write_probe(child / probe.name)
    except OSError as exc:
        return f"在子目录 {child.name} 里写文件时：{exc}"
    finally:
        with suppress(OSError):
            child.rmdir()
    return ""


def probe_writable(directory: Path | str) -> tuple[bool, str]:
    """返回目录是否可写及失败原因，成功时原因为空串。

    首次试写失败后换用另一种扩展名重试，两次都失败时保留各自的错误。
    """
    target = Path(directory)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"目录建不出来：{exc}"
    reasons: list[str] = []
    for name in (PROBE_NAME, PROBE_ALT_NAME):
        reason = _probe_once(target, name)
        if not reason:
            return True, ""
        reasons.append(reason)
    return False, "；".join(reasons)


def can_write_dir(directory: Path | str) -> bool:
    """检查目录及子目录是否可写。需要失败原因时使用 :func:`probe_writable`。"""
    return probe_writable(directory)[0]


@dataclass(frozen=True)
class DirChoice:
    """选定的目录、给用户的说明及是否改用了备用目录。"""

    path: Path
    notes: list[str]
    fallback: bool


def fallback_dirs() -> list[Path]:
    """按优先级列出备用目录，调用方仍需检查写入权限。"""
    bases: list[Path] = []
    local = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
    if local:
        bases.append(Path(local) / "xdao-export" / "导出")
    temp = os.environ.get("TEMP") or os.environ.get("TMP")
    if temp:
        bases.append(Path(temp) / "xdao-export")
    if not bases:
        bases.append(Path.home() / "xdao-export")
    return bases


def _unique_dir(path: Path) -> Path:
    """目录已存在时尝试追加 -2 至 -99 的编号，全部占用时返回原路径。"""
    if not path.exists():
        return path
    for index in range(2, 100):
        candidate = path.with_name(f"{path.name}-{index}")
        if not candidate.exists():
            return candidate
    return path


def _with_reason(text: str, why: str) -> str:
    """有具体错误时将其附在提示末尾。"""
    return f"{text}（{why}）" if why else text


# 探测未返回具体错误时提示常见原因。
CLASSIC_BLOCK_HINT = (
    "当前账户没有写入权限；或程序是从一个被限制写入的目录里启动的（把程序文件夹挪到不受限的位置）；"
    "或被安全软件的「受控文件夹访问」/「文件保护」拦住"
)


def choose_writable_dir(
    requested: Path | str,
    *,
    kind: str = "导出",
    allow_fallback: bool = True,
    probe: Callable[[Path], bool] | None = None,
) -> DirChoice:
    """优先使用指定目录，试写失败时依次检查备用目录。

    禁止切换或所有备用目录均未通过检查时，仍返回原目录并附上说明。
    ``probe`` 默认为 :func:`can_write_dir`，可传入其他返回布尔值的检查函数。
    """
    check = probe or can_write_dir
    target = Path(requested)
    if check(target):
        return DirChoice(target, [], False)
    # 自定义检查的失败原因无法通过默认探测推断。
    why = "" if probe is not None else probe_writable(target)[1]
    tail = "这一趟仍然写在你选的目录里；真写不进去会在导出时报出真实的文件名与错误。"

    if not allow_fallback:
        return DirChoice(
            target,
            [f"{kind}目录 {target} 写不进去（{why or CLASSIC_BLOCK_HINT}）。" + tail],
            False,
        )

    failures: list[str] = []
    for base in fallback_dirs():
        candidate = _unique_dir(base)
        if check(candidate):
            return DirChoice(
                candidate,
                [
                    f"{kind}目录 {target} 写不进去（{why or CLASSIC_BLOCK_HINT}），"
                    f"已自动改用 {candidate}。",
                    f"这次的成品都在 {candidate} 里；想固定用别的位置，可以在「设置」里"
                    "换一个目录，或把本程序加入安全软件的白名单。",
                ],
                True,
            )
        reason = "" if probe is not None else probe_writable(candidate)[1]
        failures.append(_with_reason(str(candidate), reason))

    note = _with_reason(f"{kind}目录 {target} 写不进去", why)
    if failures:
        note += f"，连备用位置 {'、'.join(failures)} 也不行"
    else:
        note += "，没有可用的备用目录"
    return DirChoice(target, [note + "。" + tail], False)
