"""解析命令行和图形界面共用的导出清单。

每行填写一个串号或网址。忽略空行和以 # 或 // 开头的注释。
发现无效条目时报告行号，整份清单不予导入。
"""

from __future__ import annotations

from pathlib import Path

from .sites import resolve_thread_ref

MAX_REPORTED_LINES = 5


class ThreadListError(Exception):
    """清单读取失败或内容无效。"""


def parse_thread_list(text: str, *, site: str = "auto") -> list[str]:
    """按站点和串号去重，保留条目首次出现的顺序。"""
    entries: list[str] = []
    seen: set[tuple[str, int]] = set()
    problems: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        # 先核对站点。X 岛网址转成纯数字后就无法判断它与 --site 是否冲突。
        ref = resolve_thread_ref(line, site=site)
        if ref is None:
            conflict = site != "auto" and resolve_thread_ref(line) is not None
            note = f"（与 --site {site} 不符）" if conflict else ""
            problems.append(f"第 {lineno} 行：{line}{note}")
            continue
        site_key = (ref.site, ref.thread_id)
        if site_key in seen:
            continue
        seen.add(site_key)
        entries.append(line if ref.site == "bog" and not line.isdecimal() else str(ref.thread_id))

    if problems:
        shown = "\n".join(problems[:MAX_REPORTED_LINES])
        more = len(problems) - MAX_REPORTED_LINES
        tail = f"\n……还有 {more} 行未列出。" if more > 0 else ""
        raise ThreadListError(f"以下清单条目无效，请检查串号或网址：\n{shown}{tail}")
    if not entries:
        raise ThreadListError("清单里没有串号：一行写一个串号或网址（空行与 # 开头的注释不算）。")
    return entries


def read_thread_list(path: str | Path, *, site: str = "auto") -> list[str]:
    """读取 UTF-8 清单，兼容带 BOM 的文件。"""
    target = Path(path)
    # Windows 打开目录时可能抛出 PermissionError，先区分目录和权限问题。
    if target.is_dir():
        raise ThreadListError(f"这是个文件夹，不是清单文件：{target}")
    try:
        text = target.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ThreadListError(f"找不到清单文件：{target}") from None
    except IsADirectoryError:
        raise ThreadListError(f"这是个文件夹，不是清单文件：{target}") from None
    except UnicodeDecodeError:
        raise ThreadListError(
            f"清单文件不是 UTF-8 编码，读不出来：{target}\n"
            "用记事本打开后「另存为」→ 编码选 UTF-8 再试。"
        ) from None
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise ThreadListError(f"读不了清单文件：{target}\n{reason}") from None
    return parse_thread_list(text, site=site)


__all__ = ["MAX_REPORTED_LINES", "ThreadListError", "parse_thread_list", "read_thread_list"]
