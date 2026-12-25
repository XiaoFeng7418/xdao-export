"""监控专用：比较上次写出的内容，并为同名成品选择不冲突的位置。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import asdict
from pathlib import Path

from . import cancel
from .cache import post_fingerprint
from .client import Post, XdaoError
from .exporters import EXPORTERS, ThreadData, derive_filename, output_path, plain_text, render_filename
from .exporters.html import DEFAULT_FONT_SIZE
from .pdf_opts import PdfOptions


def _digest(data) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode("utf-8")).hexdigest()


def snapshot(thread: ThreadData, selected: list[Post], format_key: str, font_size, pdf_options, stop) -> dict:
    """只记录筛选后的楼号和摘要。不保存正文、标题、浏览器或成品路径。"""
    layout = {}
    if format_key in ("html", "pdf", "epub"):
        default = None if format_key == "epub" else DEFAULT_FONT_SIZE
        layout["font"] = font_size or default
    if format_key == "pdf":
        layout["pdf"] = asdict(pdf_options or PdfOptions())
    # 无标题时，HTML 页眉还可能取未通过筛选的主帖正文。
    heading = thread.posts[0].content if not plain_text(thread.title) and thread.posts else ""
    header = _digest([thread.site, thread.thread_id, thread.title, thread.po_hash, heading, layout])
    floors = {}
    for post in selected:
        cancel.check(stop)
        floors[str(post.id)] = _digest([post_fingerprint(post), post.title, post.is_po, post.sage])[:20]
    return {"header": header, "floors": floors}


def changes(previous: dict, current: dict) -> tuple[bool, int, int]:
    """以逐条监控的成功记录为准。共享的抓页缓存可能已由别的任务更新。"""
    old = previous.get("floors")
    new = current["floors"]
    if not isinstance(old, dict) or not old:
        return True, 0, 0  # 首次建立基准或升级旧记录，不把历史楼层算作新增。
    if old == new and all(a == b for a, b in zip(old, new, strict=True)):
        return previous.get("header") != current["header"], 0, 0
    added = sum(key not in old for key in new)
    edited = sum(key in old and old[key] != value for key, value in new.items())
    return True, added, edited


def file_stamp(path: Path) -> list[int] | None:
    """只查文件元信息，不必每轮读取大文件；空文件和缺失文件都需要重建。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return []  # 目录或符号链接也占用这个名字，但永远不认作自己的成品。
    if not info.st_size:
        return None
    return [info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino]


def image_stamp(name: str, size: int) -> str:
    """缓存只保存文件名和大小的摘要，不保存图片地址或本地路径。"""
    return _digest([name, size])[:24]


def folder_intact(path: Path, previous: dict, stop) -> bool:
    """只检查文档用到的图片。其他格式可能在同一目录中增加文件。"""
    saved = previous.get("images")
    if not isinstance(saved, list) or not saved:
        return True
    wanted = {key for key in saved if isinstance(key, str)}
    try:
        with os.scandir(path.with_suffix(".files")) as files:
            for entry in files:
                cancel.check(stop)
                if entry.is_file(follow_symlinks=False):
                    wanted.discard(image_stamp(entry.name, entry.stat(follow_symlinks=False).st_size))
                    if not wanted:
                        return True
    except FileNotFoundError:
        return False
    return not wanted


def _image_folder_available(folder: Path) -> bool:
    """HTML 和 Markdown 可以共用目录，但不能沿链接写进其他位置。"""
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return True
    # Windows 的目录联接可能同时带有普通目录属性。
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def choose_output(
    thread: ThreadData, output_dir: Path, format_key: str, previous: dict, *, image_mode: str = "embed",
) -> tuple[Path, str | None, int, bool]:
    """只从可信的当前输出目录和标题推导文件名，不接受缓存里的路径或模板。"""
    _, suffix, _ = EXPORTERS.get(format_key, EXPORTERS["html"])
    title = derive_filename(thread)
    needs_folder = image_mode == "folder" and format_key in ("html", "markdown")
    slot = previous.get("slot", 0)
    if type(slot) is not int or not 0 <= slot < 100:
        slot = 0
    # 优先沿用自己的编号。编号放在标题前，长标题截短后也不会重新撞名。
    for offset in range(100):
        number = (slot + offset) % 100
        template = f"No.{{id}} ({number}) {{title}}" if number else None
        path = output_path(output_dir, render_filename(template, thread, title), suffix)
        stamp = file_stamp(path)
        owned = bool(stamp) and number == slot and previous.get("file") == stamp
        if stamp is None or owned:
            if needs_folder and not _image_folder_available(path.with_suffix(".files")):
                continue
            return path, template, number, owned
    raise XdaoError("监控导出遇到太多同名文件，请清理重复副本或更换导出目录。")
