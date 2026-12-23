"""导出器公共基础：文本处理、文件名推导、图片解析。

所有导出器（HTML / TXT / EPUB / Markdown）都复用这里的函数，
避免同一套逻辑在多处实现后渐渐走样。

目录与写权限那部分（``ensure_writable`` / ``can_write_dir`` /
``choose_writable_dir`` 等）**不在这里实现**，而是住在 :mod:`xdao.paths`——
它是基础设施，缓存层与自检层也要用；文件末尾只做同名转发，兼容既有导入写法。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import html as html_lib
import re
import stat
import threading
import urllib.parse
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from ..client import Post, XdaoClient
from ._inline import InlineImage, InlineLink, InlinePart, _BODY_START, _TAG_RE, external_href, inline_parts

# 先筛出可能含图的楼层，不为长正文和内嵌图片创建整份小写副本。
_IMAGE_START = re.compile(r"<img", re.IGNORECASE | re.ASCII)

MAX_STEM_LENGTH = 80
# 文件名里 Windows 不允许出现的字符。
_ILLEGAL_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')
# 控制字符（含 \x00）也不能进文件名：NTFS 会拒，或者在不同工具里表现不一。
_CONTROL_FILENAME_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# Windows 的设备名：叫这些名字的文件（无论有没有扩展名）都写不出来。
# 标题恰好是「PRN」「COM1」这类时，导出会以 FileNotFoundError / FileExistsError
# 收场且提示莫名其妙，所以在后面补一个下划线绕开。
_RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL", "CLOCK$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
    *(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "¹²³"),
}
# 一句话的结束符，中英文都要覆盖。
_SENTENCE_SPLIT = re.compile(r"[\n。！？!?]")
# 兼容接口 markdown_images_to_xhtml 识别独立的 Markdown 图片行。
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((?:<([^<>\n]+)>|([^)]+))\)")


def plain_text(value: str) -> str:
    """去掉真实 HTML 标记，保留字面尖括号；``<br>`` 视为换行。"""
    if "<" in value and _BODY_START.search(value):
        return "".join(part for part in inline_parts(value, links=False) if isinstance(part, str)).strip()
    value = _TAG_RE.sub(lambda match: "\n" if match["tag"].lower() == "br" else "", value)
    value = html_lib.unescape(value)
    return value.strip()


def sanitize_filename(name: str, fallback: str = "xdao-thread") -> str:
    """把任意字符串规整成安全的 Windows 文件名（不含扩展名）。

    除了替换 ``\\ / : * ? " < > |``，还挡掉控制字符（``\\x00`` 会让 ``open()``
    直接抛 ``ValueError``）和 ``CON`` / ``PRN`` / ``COM1`` 这类设备名（标题恰好
    叫这些时文件写不出来）。改名只在真的撞上时才发生，普通标题逐字不变。
    """
    cleaned = _ILLEGAL_FILENAME_CHARS.sub("_", _CONTROL_FILENAME_CHARS.sub("_", name)).strip()
    cleaned = cleaned.strip(" .")
    if len(cleaned) > MAX_STEM_LENGTH:
        cleaned = cleaned[:MAX_STEM_LENGTH].strip(" .")
    # Windows 会把 NUL.txt / NUL.tar.gz 同样解析成 NUL 设备；下划线必须
    # 放在第一个点之前，附加到整个名字末尾（NUL.txt_）仍会写进设备。
    stem, dot, suffix = cleaned.partition(".")
    if stem.rstrip(" ").upper() in _RESERVED_FILENAMES:
        cleaned = (stem.rstrip(" ") + "_" + dot + suffix)[:MAX_STEM_LENGTH].rstrip(" .")
    return cleaned or fallback


def render_filename(template: str | None, thread: "ThreadData", fallback: str) -> str:
    """按模板渲染文件名主体（不含扩展名）。

    可用占位符：``{title}`` 标题、``{id}`` 串号、``{date}`` 导出日期（YYYYMMDD）、
    ``{po}`` PO 饼干、``{count}`` 楼层数。模板为空或渲染失败时回退到默认标题推导。
    """
    if not template:
        return fallback
    import datetime

    try:
        rendered = template.format(
            title=fallback,
            id=thread.thread_id,
            date=datetime.date.today().strftime("%Y%m%d"),
            po=thread.po_hash or "",
            count=len(thread.posts),
        )
    except (KeyError, IndexError, ValueError):
        # 模板写错不该导致导出失败，静默回退。
        return fallback
    return sanitize_filename(rendered) or fallback


@dataclass
class ThreadData:
    """一个串的完整数据。"""

    thread_id: int
    title: str
    po_hash: str
    posts: list[Post]
    site: str = "xdao"
    # 缺页或提前结束时另存。用户指定的范围已全部抓完时沿用正常文件名。
    has_failed_pages: bool = False

    @property
    def reply_count(self) -> int:
        """回复数（不含主帖）。"""
        return max(0, len(self.posts) - 1)

    def is_po_post(self, post: Post) -> bool:
        """主帖本身，或与发串人同一饼干，都算 PO。"""
        return bool(post.is_po or (self.po_hash and post.user_hash == self.po_hash))

    def filter_posts(
        self,
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ) -> list[Post]:
        """按范围筛选楼层。

        - ``scope="all"``：全部楼层；``scope="po"``：仅 PO（主帖始终保留）。
        - ``include_hashes``：非空时只保留这些饼干的楼层；此时主帖也遵守该筛选，
          因为它同样属于某个饼干。
        """
        wanted = {h.strip() for h in include_hashes or [] if h and h.strip()}
        selected: list[Post] = []
        for post in self.posts:
            if wanted and post.user_hash not in wanted:
                continue
            if not wanted and scope == "po" and not self.is_po_post(post):
                continue
            selected.append(post)
        return selected


def derive_filename(thread: ThreadData) -> str:
    """默认文件名推导：优先标题，无标题时取第一楼正文的第一句话。"""
    title = plain_text(thread.title)
    if title and title not in ("无标题",):
        return title
    for post in thread.posts:
        text = plain_text(post.content)
        if not text:
            continue
        first = _SENTENCE_SPLIT.split(text)[0].strip()
        if first:
            return first
    return f"串{thread.thread_id}"


def is_data_uri(url: str) -> bool:
    """只检查协议头，避免为大图复制整个 Base64 正文。"""
    return url[:5].lower() == "data:"


def resolve_image_url(client: XdaoClient, src: str) -> str:
    """把正文里的图片地址补全为绝对 URL。"""
    src = (src or "").strip()
    if not src or is_data_uri(src):
        return src
    if src.startswith("//"):
        # 离线文件没有原网页的协议，沿用站点的 HTTPS，避免拼到图片 CDN 下。
        return external_href("https:" + src)
    if src[:8].lower().startswith(("http://", "https://")):
        # 只统一协议名，保留路径和查询参数的大小写。预取和渲染共用同一缓存键。
        scheme, rest = src.split(":", 1)
        return scheme.lower() + ":" + rest
    base = client.cdn_path or ""
    if base and not base.endswith("/"):
        base += "/"
    return base + src.lstrip("/")


def iter_post_image_urls(client: XdaoClient, post: Post, *, include_data: bool = True) -> list[str]:
    """按出现顺序去重。下载队列排除已有数据的图片，TXT 仍保留全部地址。"""
    urls: list[str] = []
    urls.extend(attachment_image_urls(client, post))
    content = post.content or ""
    if "<" in content and _IMAGE_START.search(content):
        for part in inline_parts(content, links=False):
            if isinstance(part, InlineImage):
                urls.append(resolve_image_url(client, part.src))

    seen: set[str] = set()
    unique: list[str] = []
    for url in urls:
        if not include_data and is_data_uri(url):
            continue
        if url and url not in seen:
            seen.add(url)
            unique.append(url)
    return unique


def attachment_image_urls(client: XdaoClient, post: Post) -> list[str]:
    """Return normalized attachment URLs, with the legacy single-image fallback."""
    normalized = getattr(post, "images", None) or []
    if normalized:
        urls = [image.url for image in normalized if image.url]
    elif post.img and post.ext:
        try:
            urls = [client.image_url(post.img, post.ext)]
        except Exception:
            return []
    else:
        return []
    return list(dict.fromkeys(url for url in urls if url))


def attachment_image_url(client: XdaoClient, post: Post) -> str:
    """Compatibility helper returning the first attachment, or an empty string."""
    urls = attachment_image_urls(client, post)
    return urls[0] if urls else ""


def merged_prefixes(threads: list[ThreadData]) -> list[str]:
    """保留原有 X 岛锚点，重复输入的串和 B 岛各自使用独立前缀。"""
    prefixes = []
    seen: set[int] = set()
    for index, thread in enumerate(threads, 1):
        if thread.site == "bog":
            prefixes.append(f"bog-{index}-")
        elif thread.thread_id in seen:
            prefixes.append(f"xdao-{index}-")
        else:
            prefixes.append("")
            seen.add(thread.thread_id)
    return prefixes


# 超过常规串号长度的数字按正文保留，不只取前几位拼成另一个楼层。
_REFERENCE_RE = re.compile(r">>(?:No|Po)\.([0-9]{1,20})(?![0-9])")


def render_reference_html(text: str, href_for_id) -> str:
    """Escape text while turning normalized references into local links."""
    result: list[str] = []
    previous = 0
    for match in _REFERENCE_RE.finditer(text):
        result.append(html_lib.escape(text[previous:match.start()], quote=False))
        label = html_lib.escape(match.group(0), quote=False)
        href = href_for_id(int(match.group(1)))
        if href:
            result.append(f'<a class="quote" href="{html_lib.escape(href, quote=True)}">{label}</a>')
        else:
            result.append(label)
        previous = match.end()
    result.append(html_lib.escape(text[previous:], quote=False))
    return "".join(result)


def render_reference_markdown(text: str, href_for_id=None) -> str:
    """Link normalized references when their target is present in the export."""

    if href_for_id is None:
        def href_for_id(post_id):
            return f"#p{post_id}"

    parts: list[str] = []
    previous = 0
    for match in _REFERENCE_RE.finditer(text):
        href = href_for_id(int(match.group(1)))
        if not href:
            continue
        parts.append(_before_markdown_link(text[previous:match.start()]))
        parts.append(f"[{match.group(0)}]({href})")
        previous = match.end()
    parts.append(text[previous:])
    return "".join(parts)


def fetch_image(client: XdaoClient, url: str) -> bytes | None:
    """下载图片，失败返回 None（导出流程绝不因单张图片中断）。"""
    if not url or is_data_uri(url):
        return None
    try:
        return client.download_image(url)
    except Exception:
        return None


#: 并发下载图片的线程数。图片是「慢、可重试、互不依赖」的，串行下会慢好几倍。
IMAGE_WORKERS = 6


def download_images(
    urls: Iterable[str],
    fetch,
    notify,
    *,
    check_cancel=None,
    workers: int = IMAGE_WORKERS,
    batch_size: int | None = None,
    after_batch=None,
) -> None:
    """并发下载一批图片，附带进度与取消检查。

    HTML / EPUB / Markdown 目录模式原来各写了一份同样的循环（线程池 + 每 10%
    报一句 + 取消检查），一处改了三处得跟着改。这里收成一份：

    - ``fetch(url)`` 在下载线程里跑，自己负责把结果存进各自的缓存；
    - ``check_cancel()`` 也在下载线程里调，抛出的异常由 ``executor.map``
      带回调用方（取消能立刻生效，不必等主线程走到下一个检查点）；
    - 进度按「已下好的张数」报，顺序无关，所以日志可能比串行时乱一点，
      但成品不受影响（落盘仍由各调用方按正文顺序决定）。
    """
    # 签名写的是 Iterable，实现要用 len() 与 executor.map，所以先落地成列表：
    # 生成器进来也不会在 len() 上炸掉（三个调用方目前都传列表，这是兜底）。
    queue = list(urls)
    total = len(queue)
    if not total:
        return
    notify(f"正在下载 {total} 张图片…")
    # 每完成约 10% 报一次：从「正在下载 N 张」到结束之间原来一句话都没有，
    # 图多的串看着像卡住了。步长取整且至少 1，短列表也不会刷屏。
    step = max(1, total // 10)
    lock = threading.Lock()
    done = 0

    def load(url: str) -> None:
        nonlocal done
        if check_cancel is not None:
            check_cancel()
        fetch(url)
        with lock:
            done += 1
            finished = done
        if finished % step == 0 or finished == total:
            notify(f"正在下载图片：{finished}/{total}")

    batch_size = max(1, batch_size or total)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        for start in range(0, total, batch_size):
            batch = queue[start : start + batch_size]
            list(executor.map(load, batch))
            if after_batch is not None:
                after_batch(batch)


def guess_mime(url: str, data: bytes | None = None) -> str:
    """判断图片 MIME：优先看魔数，其次看扩展名。"""
    if data:
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return "image/gif"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
    lowered = (url or "").lower().split("?")[0]
    for ext, mime in (
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".png", "image/png"),
        (".gif", "image/gif"),
        (".webp", "image/webp"),
    ):
        if lowered.endswith(ext):
            return mime
    return "image/jpeg"


_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def mime_to_ext(mime: str) -> str:
    """MIME 对应的文件扩展名。"""
    return _MIME_EXT.get(mime, ".jpg")


@dataclass
class _ImageCandidates:
    """同词根、格式、长度的图片。只有撞名时才为旧文件分块计算摘要。"""

    pending: list[Path] = field(default_factory=list)
    indexed: dict[bytes, Path] = field(default_factory=dict)

    def find(self, data: bytes) -> Path | None:
        if len(self.pending) == 1 and not self.indexed:
            candidate = self.pending[0]
        else:
            # 批量同名 URL 时每个旧文件只建一次索引，避免每张图都重读所有候选。
            while self.pending:
                path = self.pending.pop()
                try:
                    digest = hashlib.sha256()
                    with path.open("rb") as handle:
                        while chunk := handle.read(64 * 1024):
                            digest.update(chunk)
                    self.indexed[digest.digest()] = path
                except OSError:
                    continue
            candidate = self.indexed.get(hashlib.sha256(data).digest())
        # 即使摘要命中也要复核当前文件，不能让离线文档引用被替换的图片。
        return candidate if candidate and _same_file_bytes(candidate, data) else None


def _same_file_bytes(path: Path, data: bytes) -> bool:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != len(data):
            return False
        with path.open("rb") as handle:
            offset = 0
            while chunk := handle.read(64 * 1024):
                if data[offset : offset + len(chunk)] != chunk:
                    return False
                offset += len(chunk)
        return offset == len(data)
    except OSError:
        return False


class ImageFolderWriter:
    """把图片写进成品旁边的同名目录（「存到同名目录」模式）。

    HTML 与 Markdown 共用这一份：文件名规则、重名处理、相对路径转义都相同，
    分成两份实现迟早走样。写盘失败不抛异常（导出不能因为一张图中断），
    只记进 :attr:`missing`，调用方收尾时汇总一句。
    """

    #: 日志里逐张列出失败图片的上限，超过就只报总数。
    MAX_MISSING_LOGS = 10

    def __init__(self, notify) -> None:
        self._notify = notify
        self.directory: Path | None = None
        self.relative = ""
        self._names: set[str] = set()
        self._files_by_stem: dict[tuple[str, str, int], _ImageCandidates] = {}
        self._serial = 0
        #: url -> 图片字节；``None`` 表示下不到（预取试过一次就不再重试）。
        self._data: dict[str, bytes | None] = {}
        #: url -> 正文里要写的相对路径：同一张图出现多次只落一个文件。
        self._paths: dict[str, str] = {}
        #: 没写成功的图片地址（下载失败或写盘失败），按出现顺序。
        self.missing: list[str] = []

    def prepare(self, path: Path) -> None:
        """按成品路径定下图片目录：``成品.md`` → ``成品.files/``。"""
        folder = path.with_name(path.stem + ".files")
        self.directory = folder
        self.relative = folder.name
        self._names.clear()
        self._files_by_stem.clear()
        self._serial = 0
        self._data.clear()
        self._paths.clear()
        self.missing.clear()
        try:
            for item in folder.iterdir():
                self._names.add(item.name.casefold())
                try:
                    info = item.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    self._index_file(item, info.st_size)
        except FileNotFoundError:
            pass
        except OSError:
            # exclusive create in write() remains the final guard if listing fails.
            pass

    def finish(self) -> None:
        """释放当前文档的临时图片数据与映射。"""
        self.directory = None
        self.relative = ""
        self._names.clear()
        self._files_by_stem.clear()
        self._serial = 0
        self._data.clear()
        self._paths.clear()

    def prefetch(
        self,
        client: XdaoClient,
        urls: list[str],
        *,
        check_cancel=None,
        workers: int = 6,
    ) -> None:
        """按有界批次并发下载并落盘，带进度与取消检查。

        HTML 与 EPUB 早就这么下了；Markdown 的「存到同名目录」原先在渲染正文时
        一张一张串行下，图多的串看起来像卡住，中途点取消也要等当前那张下完。
        每批下载完成后按正文顺序落盘并释放字节，限制峰值内存且保持文件名顺序。
        """
        wanted: list[str] = []
        seen: set[str] = set()
        for url in urls:
            if url and url not in seen and url not in self._data and url not in self._paths:
                seen.add(url)
                wanted.append(url)
        if not wanted:
            return

        def flush(batch: list[str]) -> None:
            for url in batch:
                if check_cancel is not None:
                    check_cancel()
                self.write(client, url)

        download_images(
            wanted,
            lambda url: self._data.__setitem__(url, fetch_image(client, url)),
            self._notify,
            check_cancel=check_cancel,
            workers=workers,
            batch_size=workers,
            after_batch=flush,
        )

    @property
    def enabled(self) -> bool:
        """有没有落盘位置（PDF 内存渲染、纯文本导出时是 False）。"""
        return self.directory is not None

    def _image_stem_suffix(self, url: str, data: bytes) -> tuple[str, str]:
        suffix = _MIME_EXT.get(guess_mime(url, data), ".img")
        stem = ""
        try:
            stem = Path(urllib.parse.urlsplit(url).path).stem
        except (TypeError, ValueError):
            stem = ""
        stem = sanitize_filename(stem, fallback="") if stem else ""
        if not stem:
            # 无文件名的地址按内容命名，监控刷新不受目录大小、帖子顺序影响。
            stem = "img-" + hashlib.sha256(data).hexdigest()[:16]
        return stem, suffix

    def _index_file(self, path: Path, size: int) -> None:
        stem, suffix = path.stem.casefold(), path.suffix.casefold()
        # pic-7 可能是原名，也可能是 pic 撞名后的副本。只回溯最后一层，
        # 兼容旧版跳号和原图自带编号的情况，如 pic-7-9。
        base, _, serial = stem.rpartition("-")
        numbered = base and serial.isascii() and serial.isdecimal() and not serial.startswith("0")
        for key in (stem, base) if numbered else (stem,):
            self._files_by_stem.setdefault((key, suffix, size), _ImageCandidates()).pending.append(path)

    def _next_name(self, stem: str, suffix: str) -> str:
        """保留原名词根，按出现顺序分配不重名的文件名。"""
        name = f"{stem}{suffix}"
        while name.casefold() in self._names:
            self._serial += 1
            name = f"{stem}-{self._serial}{suffix}"
        self._names.add(name.casefold())
        return name

    def write(self, client: XdaoClient, url: str) -> str:
        """下载并写盘，返回正文里该用的相对路径；失败返回空串。"""
        if not url or self.directory is None:
            return ""
        # 同一张图在多个楼层出现时只写一个文件、返回同一个相对路径：
        # HTML 的图片缓存本来就是这么做的，Markdown 以前会写出「同名-1.jpg」这种副本。
        if url in self._paths:
            return self._paths[url]
        data = self.fetch(client, url)
        if not data:
            self._paths[url] = ""
            self._data.pop(url, None)
            self.remember_missing(url, "图片下载失败")
            return ""
        stem, suffix = self._image_stem_suffix(url, data)
        try:
            target = self._store(stem, suffix, data)
        except OSError:
            self._paths[url] = ""
            self.remember_missing(url, "图片存不进目录")
            return ""
        finally:
            self._data.pop(url, None)
        # 相对地址一律用正斜杠；空格/中文按 URL 规则转义（Markdown 与浏览器都认）。
        value = urllib.parse.quote(f"{self.relative}/{target.name}", safe="/")
        self._paths[url] = value
        return value

    def _store(self, stem: str, suffix: str, data: bytes) -> Path:
        assert self.directory is not None
        candidates = self._files_by_stem.get((stem.casefold(), suffix.casefold(), len(data)))
        if candidates:
            identical = candidates.find(data)
            if identical is not None:
                return identical
        self.directory.mkdir(parents=True, exist_ok=True)
        while True:
            target = self.directory / self._next_name(stem, suffix)
            try:
                handle = target.open("xb")
            except FileExistsError:
                # prepare() 之后别的导出任务可能刚好写了同名文件。
                if _same_file_bytes(target, data):
                    self._index_file(target, len(data))
                    return target
                continue
            try:
                with handle:
                    handle.write(data)
            except OSError:
                # 仅清理本次独占创建、未完整写入的文件，不能删掉撞名的旧文件。
                with suppress(OSError):
                    target.unlink()
                raise
            self._index_file(target, len(data))
            return target

    def fetch(self, client: XdaoClient, url: str) -> bytes | None:
        """取图片字节：预取过的直接用缓存，没预取过的现下（失败也记下来不重试）。"""
        if url in self._data:
            return self._data[url]
        data = fetch_image(client, url)
        self._data[url] = data
        return data

    def remember_missing(self, url: str, reason: str) -> None:
        if url in self.missing:
            return
        self.missing.append(url)
        if len(self.missing) <= self.MAX_MISSING_LOGS:
            self._notify(f"{reason}，已保留链接：{url}")

    def report(self, *, embedded: bool = False) -> None:
        """失败超过上限时收尾汇总一句，免得日志里刷满逐条记录。"""
        count = len(self.missing)
        if count <= self.MAX_MISSING_LOGS:
            return
        reason = "没下到" if embedded else "没存进目录"
        urls = "、".join(self.missing[:3])
        self._notify(
            f"一共 {count} 张图片{reason}，已保留原链接"
            f"（逐条日志只列了前 {self.MAX_MISSING_LOGS} 张）；前三张是：{urls}"
        )


def collapse_blank_lines(text: str) -> str:
    """把 3 个以上连续空行折叠成 2 个，并去掉首尾空白。"""
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _markdown_destination(url: str) -> str:
    """保留网址中的括号和字面实体，避免被 Markdown 解析为分隔符或 HTML。"""
    if "&" in url:
        url = re.sub(r"&(?=#?\w+;)", "&amp;", url)
    if "(" in url or ")" in url or " " in url:
        return f"<{url}>"
    return url


def _markdown_link(link: InlineLink) -> str:
    """保护链接文字与目标的边界，网址本身作标签时只显示一次。"""
    if link.text == link.href:
        return f"<{link.href}>"
    label = html_lib.escape(link.text, quote=False)
    label = re.sub(r"([\\\[\]`*_~])", r"\\\1", label)
    label = re.sub(r"\r\n?|\n", "<br>", label)
    return f"[{label}]({_markdown_destination(link.href)})"


def _before_markdown_link(text: str) -> str:
    """保护前文末尾的反斜杠和感叹号，防止转义链接或把它变成图片。"""
    prefix = text.removesuffix("!")
    slashes = len(prefix) - len(prefix.rstrip("\\"))
    return prefix + "\\" * slashes + (r"\!" if text.endswith("!") else "")


def markdown_image(url: str, embedder=None) -> str:
    """正文图与附件图共用一套地址处理，已内嵌的图片无需再下载。"""
    if embedder is not None and not is_data_uri(url):
        url = embedder(url) or url
    return f"![图片]({_markdown_destination(url)})"


def render_inline_content(
    client: XdaoClient,
    content: str,
    image_mode: str = "url",
    embedder=None,
    *,
    reference_link=None,
    external_links: bool | None = None,
) -> str:
    """把一楼正文渲染为 Markdown。站内引用按实际导出的楼层生成。"""
    parts: list[str] = []
    if external_links is None:
        external_links = reference_link is None
    for part in inline_parts(content or "", links=external_links):
        if isinstance(part, InlineImage):
            if image_mode == "drop":
                continue
            url = resolve_image_url(client, part.src)
            if url:
                image = markdown_image(url, embedder if image_mode == "embed" else None)
                parts.append(f"\n{image}\n")
        elif isinstance(part, InlineLink):
            if parts and parts[-1].endswith(("!", "\\")):
                parts[-1] = _before_markdown_link(parts[-1])
            parts.append(_markdown_link(part))
        else:
            # 让 HTML 示例保持字面可读，保留普通数学比较符和楼层引用。
            if "<" in part:
                part = re.sub(
                    r"<[a-zA-Z!/][^<>\n]*>", lambda m: html_lib.escape(m[0], quote=False), part
                )
            parts.append(render_reference_markdown(part, reference_link) if reference_link else part)
    text = "".join(parts)
    return collapse_blank_lines("\n".join(line.rstrip() for line in text.split("\n")))


def render_xhtml_parts(parts: Iterable[InlinePart], image_attr, reference_link=None) -> str:
    """从原始片段生成 EPUB 段落。只对图片片段调用 image_attr。"""
    blocks: list[str] = []
    paragraph: list[str] = []
    line: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append("<p>" + "<br/>".join(paragraph) + "</p>")
            paragraph.clear()

    def flush_line() -> None:
        text = "".join(line).strip()
        line.clear()
        if text:
            paragraph.append(text)
        else:
            flush_paragraph()

    for part in parts:
        if isinstance(part, InlineImage):
            src = image_attr(part.src)
            if src:
                flush_line()
                flush_paragraph()
                blocks.append(
                    f'<div class="img"><img src="{html_lib.escape(src)}" alt="图片"/></div>'
                )
            continue
        if isinstance(part, InlineLink):
            label = re.sub(r"\r\n?|\n", "<br/>", html_lib.escape(part.text, quote=False))
            line.append(f'<a href="{html_lib.escape(part.href)}">{label}</a>')
            continue
        for index, segment in enumerate(part.split("\n")):
            if index:
                flush_line()
            if not segment:
                continue
            if reference_link:
                line.append(render_reference_html(segment, reference_link))
            else:
                line.append(html_lib.escape(segment, quote=False))
    flush_line()
    flush_paragraph()
    return "\n".join(blocks)


def markdown_images_to_xhtml(text: str, image_attr, reference_link=None) -> str:
    """兼容已有调用方，显式转换独占一行的 Markdown 图片。"""
    parts: list[InlinePart] = []
    for line in text.split("\n"):
        match = _MD_IMAGE_RE.fullmatch(line.strip())
        if match:
            url = match.group(1) or match.group(2)
            parts.append(InlineImage(re.sub(r"&amp;(?=#?\w+;)", "&", url)))
        else:
            parts.append(line + "\n")
    return render_xhtml_parts(parts, image_attr, reference_link)


def output_path(output_dir: Path, name: str, suffix: str) -> Path:
    """拼出导出文件路径，文件名安全化后加上扩展名。"""
    return Path(output_dir) / (sanitize_filename(name) + suffix)


# ---------------------------------------------------------------------------
# 目录与写权限（能不能写、写不进去怎么兜底）已搬到 ``xdao/paths.py``。
# 2026-10-07 架构评审：缓存层与自检层不该为了探一次目录去依赖「导出格式」子包，
# ``cache.py`` 与 ``preflight.py`` 现在直接 ``from ..paths import …``；
# 这里保留同名转发，只为兼容既有的导入写法（测试与文档里仍有
# ``xdao.exporters._shared.PROBE_NAME`` 这类引用）。
# ---------------------------------------------------------------------------
from ..paths import (  # noqa: E402, F401  （转发，真源在 xdao/paths.py）
    CLASSIC_BLOCK_HINT,
    PROBE_ALT_NAME,
    PROBE_NAME,
    DirChoice,
    OutputDirNotWritable,
    can_write_dir,
    choose_writable_dir,
    ensure_writable,
    fallback_dirs,
    probe_writable,
)

__all__ = [
    "CLASSIC_BLOCK_HINT",
    "DirChoice",
    "OutputDirNotWritable",
    "PROBE_ALT_NAME",
    "PROBE_NAME",
    "ThreadData",
    "can_write_dir",
    "attachment_image_url",
    "attachment_image_urls",
    "choose_writable_dir",
    "collapse_blank_lines",
    "derive_filename",
    "ensure_writable",
    "fallback_dirs",
    "fetch_image",
    "guess_mime",
    "iter_post_image_urls",
    "markdown_images_to_xhtml",
    "mime_to_ext",
    "output_path",
    "plain_text",
    "probe_writable",
    "render_filename",
    "render_inline_content",
    "resolve_image_url",
    "sanitize_filename",
]
