"""经典版缓存管理。用户可指定任意目录，只处理能核对来源的下载缓存。"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from ..cache import CACHE_VERSION
from ..client import XdaoClient, XdaoError
from ..exporters import iter_post_image_urls
from ..sites.base import normalized_page

_KEY = re.compile(r"(?:bog_)?[1-9][0-9]*")
_PAGE = re.compile(r"[1-9][0-9]*\.json")
_SHARD = re.compile(r"[0-9a-f]{2}")
_IMAGE = re.compile(r"[0-9a-f]{40}\.(?:jpg|png|gif|webp|bmp|img)")
_MAX_JSON = 16 * 1024 * 1024


def _linked(info: os.stat_result) -> bool:
    # Windows 目录联接、卷挂载点等也可能指向用户的其他目录。
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def check_cache_dir(path: Path) -> bool:
    """从盘符开始逐层检查，避免 resolve() 先把链接隐藏起来。"""
    if ".." in path.parts:
        raise OSError(f"请使用不含上级目录符号的完整路径：{path}")
    path = path.absolute()
    for parent in (*reversed(path.parents), path):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            return False
        if _linked(info):
            raise OSError(f"为避免误删，已跳过链接或目录联接：{parent}")
        if not stat.S_ISDIR(info.st_mode):
            return False
    return True


@dataclass
class CacheReport:
    threads: int = 0
    pages: int = 0
    images: int = 0
    size: int = 0
    removed: int = 0
    skipped: int = 0
    error: str = ""

    def entries(self, folder: Path, *, directories: bool = False):
        try:
            if not check_cache_dir(folder):
                return
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        self.error = self.error or str(exc)
                        continue
                    if _linked(info) or (not directories and info.st_nlink > 1):
                        self.skipped += 1
                    elif directories and stat.S_ISDIR(info.st_mode):
                        yield Path(entry.path), info
                    elif not directories and stat.S_ISREG(info.st_mode):
                        yield Path(entry.path), info
        except OSError as exc:
            self.error = self.error or str(exc)

    def candidates(self, root: Path):
        for path, info in self.entries(root / "threads"):
            if path.suffix == ".json" and _KEY.fullmatch(path.stem):
                yield "threads", path, info
        for key, _ in self.entries(root / "pages", directories=True):
            if _KEY.fullmatch(key.name):
                for path, info in self.entries(key):
                    if _PAGE.fullmatch(path.name):
                        yield "pages", path, info
        for shard, _ in self.entries(root / "images", directories=True):
            if _SHARD.fullmatch(shard.name):
                for path, info in self.entries(shard):
                    if path.name.startswith(shard.name) and _IMAGE.fullmatch(path.name):
                        yield "images", path, info


def estimate_cache(root: Path) -> CacheReport:
    """只按路径和文件大小估算，启动时无需加载所有分页。"""
    report = CacheReport()
    for kind, _, info in report.candidates(root):
        setattr(report, kind, getattr(report, kind) + 1)
        report.size += info.st_size
    return report


def _owned_json(path: Path, kind: str, client: XdaoClient, images: set[Path]) -> bool:
    with path.open("rb") as source:
        size = os.fstat(source.fileno()).st_size
        if size > _MAX_JSON:
            return False
        raw = source.read(size + 1)
    if len(raw) != size:
        return False
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return False
        if kind == "threads":
            return (
                data.get("version") == CACHE_VERSION
                and str(data.get("thread_id")) == path.stem.removeprefix("bog_")
                and isinstance(data.get("fingerprints"), dict)
                and {"reply_count", "pages", "last_page_hash", "last_page_count",
                     "last_fetch_at", "saved_at"} <= data.keys()
            )
        key = path.parent.name
        if str(data.get("id")) != key.removeprefix("bog_") or "ReplyCount" not in data:
            return False
        if data.get("_normalized_page") == 1 and {"PageCount", "po_hash", "posts"} <= data.keys():
            posts = normalized_page(data).posts
        elif (
            not key.startswith("bog_") and "_normalized_page" not in data
            and isinstance(data.get("Replies"), list)
            and {"user_hash", "content", "fid"} <= data.keys()
        ):
            posts = client.parse_thread_page(data, page=1)["posts"]
        else:
            return False
        if not posts or posts[0].id != int(data["id"]):
            return False
        # 图片没有独立的归属标记。仅凭分片和散列文件名无法区分其他程序的缓存。
        referenced = {
            target
            for post in posts
            for url in iter_post_image_urls(client, post, include_data=False)
            if (target := client._cache_path(url)) is not None
        }
        images.update(referenced)
        return True
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError, XdaoError):
        return False


def _snapshot(path: Path) -> os.stat_result | None:
    if check_cache_dir(path.parent):
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and not _linked(info) and info.st_nlink == 1:
            return info
    return None


def _looks_like_image(path: Path) -> bool:
    # URL 可能没有扩展名，实际类型以文件头为准。
    with path.open("rb") as source:
        header = source.read(12)
    return header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM")) or (
        header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    )


def clear_download_cache(root: Path, cdn_path: str = "") -> CacheReport:
    """先核对缓存记录与图片 URL，逐个移除文件。保留所有目录和 watch 记录。"""
    report = CacheReport()
    client = XdaoClient()
    client.cdn_path = cdn_path or client.cdn_path
    client.image_cache_dir = root / "images"
    images: set[Path] = set()
    for kind, path, _ in report.candidates(root):
        try:
            before = _snapshot(path)
            if before is None:
                report.skipped += 1
                continue
            if kind == "images":
                owned = path in images and _looks_like_image(path)
            else:
                owned = _owned_json(path, kind, client, images)
            after = _snapshot(path) if owned else None
            if not after or not os.path.samestat(before, after) or (
                before.st_size, before.st_mtime_ns
            ) != (after.st_size, after.st_mtime_ns):
                report.skipped += 1
                continue
            path.unlink()
            report.removed += 1
        except OSError as exc:
            report.error = report.error or str(exc)
    return report
