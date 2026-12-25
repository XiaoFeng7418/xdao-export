"""经典版缓存管理。用户可指定任意目录，只处理能核对来源的下载缓存。"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import datetime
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
    _failed_paths: set[Path] = field(default_factory=set, repr=False)

    def failed(self, path: Path, exc: OSError) -> None:
        self.error = self.error or str(exc)
        self._failed_paths.add(path)

    def needs_retry(self, image_dir: Path, refs: set[Path]) -> bool:
        failed = self._failed_paths
        return bool(failed) and (
            image_dir in failed or any(image in failed or image.parent in failed for image in refs)
        )

    def entries(self, folder: Path, *, directories: bool = False):
        try:
            if not check_cache_dir(folder):
                return
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        self.failed(Path(entry.path), exc)
                        continue
                    if _linked(info) or (not directories and info.st_nlink > 1):
                        self.skipped += 1
                    elif directories and stat.S_ISDIR(info.st_mode):
                        yield Path(entry.path), info
                    elif not directories and stat.S_ISREG(info.st_mode):
                        yield Path(entry.path), info
        except OSError as exc:
            self.failed(folder, exc)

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


def _valid_thread(data: dict, key: str) -> bool:
    # 按 ThreadCache.save 的写盘格式核验。bool 与 int 在 Python 中可以相等。
    fetched = data.get("last_fetch_at")
    last_hash = data.get("last_page_hash")
    fingerprints = data.get("fingerprints")
    try:
        datetime.strptime(data.get("saved_at"), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return False
    return (
        type(data.get("version")) is int and data["version"] == CACHE_VERSION
        and type(data.get("thread_id")) is int and str(data["thread_id"]) == key.removeprefix("bog_")
        and all(type(data.get(k)) is int and data[k] >= 0 for k in ("reply_count", "pages", "last_page_count"))
        and type(fetched) in (int, float) and math.isfinite(fetched) and fetched >= 0
        and isinstance(last_hash, str) and (not last_hash or re.fullmatch(r"[0-9a-f]{16}", last_hash) is not None)
        and isinstance(fingerprints, dict)
        and all(
            re.fullmatch(r"[1-9][0-9]*", post_id)
            and isinstance(value, str) and re.fullmatch(r"[0-9a-f]{12}", value)
            for post_id, value in fingerprints.items()
        )
    )


def _valid_page(data: dict, page: int) -> bool:
    # normalized_page 会补齐缺失字段并覆盖楼层页码，必须先核对写盘时的原值。
    # 长串的总页数可能滞后，不能拿 PageCount 限制实际页号。
    posts = data.get("posts")
    return (
        type(data.get("_normalized_page")) is int and data["_normalized_page"] == 1
        and type(data.get("ReplyCount")) is int and data["ReplyCount"] >= 0
        and type(data.get("PageCount")) is int and data["PageCount"] >= 1
        and isinstance(data.get("po_hash"), str)
        and isinstance(posts, list) and bool(posts)
        and all(
            isinstance(post, dict)
            and type(post.get("id")) is int and post["id"] > 0
            and type(post.get("page")) is int and post["page"] == page
            and isinstance(post.get("user_hash"), str) and isinstance(post.get("content"), str)
            for post in posts
        )
        and posts[0]["id"] == data["id"]
    )


def _valid_legacy_reply(reply: dict) -> bool:
    if not isinstance(reply, dict):
        return False
    # 与 XdaoClient.parse_thread_page 一致，系统提示不参与正文和图片归属判断。
    if str(reply.get("id")) == "9999999" or reply.get("user_hash") == "Tips":
        return True
    return (
        re.fullmatch(r"[1-9][0-9]*", str(reply.get("id"))) is not None
        and isinstance(reply.get("user_hash"), str) and isinstance(reply.get("content"), str)
    )


def _valid_legacy_page(data: dict, page: int) -> bool:
    # 旧版 X 岛原始响应可用十进制字符串表示数字，通常没有当前页字段。
    return (
        "_normalized_page" not in data
        and re.fullmatch(r"[1-9][0-9]*", str(data.get("fid"))) is not None
        and re.fullmatch(r"[0-9]+", str(data.get("ReplyCount"))) is not None
        and isinstance(data.get("user_hash"), str) and isinstance(data.get("content"), str)
        and isinstance(data.get("Replies"), list)
        and all(_valid_legacy_reply(reply) for reply in data["Replies"])
        and all(str(data.get(key, page)) == str(page) for key in ("page", "Page"))
    )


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
            return _valid_thread(data, path.stem)
        key = path.parent.name
        if str(data.get("id")) != key.removeprefix("bog_"):
            return False
        page = int(path.stem)
        if _valid_page(data, page):
            posts = normalized_page(data, page).posts
        elif not key.startswith("bog_") and _valid_legacy_page(data, page):
            posts = client.parse_thread_page(data, page=page)["posts"]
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


def _unchanged(path: Path, before: os.stat_result) -> bool:
    after = _snapshot(path)
    return (
        after is not None and os.path.samestat(before, after)
        and before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns
    )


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
    pending: dict[Path, tuple[os.stat_result, set[Path]]] = {}
    # candidates 先枚举全部分页，再按图片目录枚举，避免探测未下载的图或重复删除共享图。
    for kind, path, _ in report.candidates(root):
        try:
            if kind == "images" and path not in images:
                report.skipped += 1
                continue
            before = _snapshot(path)
            if before is None:
                report.skipped += 1
                continue
            refs: set[Path] = set()
            if kind == "images":
                owned = _looks_like_image(path)
            else:
                owned = _owned_json(path, kind, client, refs)
            if not owned or not _unchanged(path, before):
                report.skipped += 1
                continue
            if refs:
                images.update(refs)
                pending[path] = before, refs
                continue
            path.unlink()
            report.removed += 1
        except OSError as exc:
            report.failed(path, exc)

    # 图片读取、删除或分片扫描失败时，保留所有关联页供下次重新核验归属。
    for path, (before, refs) in pending.items():
        try:
            if report.needs_retry(client.image_cache_dir, refs) or not _unchanged(path, before):
                report.skipped += 1
                continue
            path.unlink()
            report.removed += 1
        except OSError as exc:
            report.failed(path, exc)
    return report
