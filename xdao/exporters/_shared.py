"""导出器共用的楼层筛选、文件命名、正文渲染和图片处理。"""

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

from ..client import Post, XdaoClient, XdaoError
from ._inline import InlineImage, InlineLink, InlinePart, _BODY_START, _TAG_RE, external_href, inline_parts

# 先筛出可能含图的楼层，不为长正文和内嵌图片创建整份小写副本。
_IMAGE_START = re.compile(r"<img", re.IGNORECASE | re.ASCII)

MAX_STEM_LENGTH = 80
_ILLEGAL_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')
_CONTROL_FILENAME_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# Windows 也将上标数字 ¹、²、³ 识别为设备编号。
_RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL", "CLOCK$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
    *(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "¹²³"),
}
_SENTENCE_SPLIT = re.compile(r"[\n。！？!?]")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((?:<([^<>\n]+)>|([^)]+))\)")


def plain_text(value: str) -> str:
    """移除 HTML 标签，保留正文中的尖括号，将 <br> 转为换行。"""
    if "<" in value and _BODY_START.search(value):
        return "".join(part for part in inline_parts(value, links=False) if isinstance(part, str)).strip()
    value = _TAG_RE.sub(lambda match: "\n" if match["tag"].lower() == "br" else "", value)
    value = html_lib.unescape(value)
    return value.strip()


def sanitize_filename(name: str, fallback: str = "xdao-thread") -> str:
    """按 Windows 文件名规则清理并截短名称，结果为空时使用 fallback。"""
    cleaned = _ILLEGAL_FILENAME_CHARS.sub("_", _CONTROL_FILENAME_CHARS.sub("_", name)).strip()
    cleaned = cleaned.strip(" .")
    if len(cleaned) > MAX_STEM_LENGTH:
        cleaned = cleaned[:MAX_STEM_LENGTH].strip(" .")
    # Windows 仍将 NUL.tar.gz 识别为设备名，须在第一个点之前加下划线。
    stem, dot, suffix = cleaned.partition(".")
    if stem.rstrip(" ").upper() in _RESERVED_FILENAMES:
        cleaned = (stem.rstrip(" ") + "_" + dot + suffix)[:MAX_STEM_LENGTH].rstrip(" .")
    return cleaned or fallback


def render_filename(template: str | None, thread: "ThreadData", fallback: str) -> str:
    """按模板生成文件名主体，模板缺失或格式有误时使用默认名称。

    {title} 为默认名称，{id} 为串号，{date} 为导出日期（YYYYMMDD），
    {po} 为 PO 饼干，{count} 为筛选前的楼层数。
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
        return fallback
    return sanitize_filename(rendered) or fallback


@dataclass
class ThreadData:
    """一个串的元数据和已抓取的楼层。"""

    thread_id: int
    title: str
    po_hash: str
    posts: list[Post]
    site: str = "xdao"
    # 缺页或提前结束时另存为未完整副本。
    has_failed_pages: bool = False
    # 指定楼层或回复号时，避免覆盖全串文件和配图目录。
    limit_suffix: str = ""

    @property
    def reply_count(self) -> int:
        """回复数（不含主帖）。"""
        return max(0, len(self.posts) - 1)

    def is_po_post(self, post: Post) -> bool:
        """主帖和使用同一 PO 饼干的回复均视为 PO 发言。"""
        return bool(post.is_po or (self.po_hash and post.user_hash == self.po_hash))

    def filter_posts(
        self,
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ) -> list[Post]:
        """指定饼干时只保留匹配的楼层，主帖也参与筛选。未指定时按 scope 选择全部或仅 PO。"""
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
    """优先使用标题。无标题时依次尝试各楼首句，均为空则使用串号。"""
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
    """先列附件再列正文图片，按地址去重。预取时可排除已内嵌的图片。"""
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
    """按顺序返回附件地址。没有图片列表时使用单图字段 img 和 ext。"""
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
    """返回首个附件地址，无附件时返回空字符串。"""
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


# 超过 20 位的数字保留为正文，避免截取前缀后链接到其他楼层。
_REFERENCE_RE = re.compile(r">>(?:No|Po)\.([0-9]{1,20})(?![0-9])")


def render_reference_html(text: str, href_for_id) -> str:
    """转义 HTML 正文，为有目标地址的楼层引用添加链接。"""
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
    """将楼层引用转为 Markdown 链接，未指定地址解析函数时使用本地锚点。"""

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
    """下载外部图片。地址为空、图片已内嵌或下载失败时返回 None。"""
    if not url or is_data_uri(url):
        return None
    try:
        return client.download_image(url)
    except Exception:
        return None


#: 默认图片下载线程数。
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
    """分批并发下载图片，在每次调用 fetch 前检查取消请求。

    工作线程调用 fetch 保存下载结果，并按完成数报告进度。
    每批完成后，调用线程按输入顺序将这批地址交给 after_batch。
    """
    queue = list(urls)
    total = len(queue)
    if not total:
        return
    notify(f"正在下载 {total} 张图片…")
    # 图片较多时约每完成 10% 报告一次进度。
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
    """按文件头、扩展名的顺序判断图片类型，无法识别时默认按 JPEG 处理。"""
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
    """返回 MIME 类型对应的扩展名，未知类型默认使用 .jpg。"""
    return _MIME_EXT.get(mime, ".jpg")


@dataclass
class _ImageCandidates:
    """按文件名主体、扩展名和字节数分组的图片候选。"""

    pending: list[Path] = field(default_factory=list)
    indexed: dict[bytes, Path] = field(default_factory=dict)

    def find(self, data: bytes) -> Path | None:
        if len(self.pending) == 1 and not self.indexed:
            candidate = self.pending[0]
        else:
            # 多个候选共用摘要索引，避免每次查找都重读全部文件。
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
        # 索引建立后文件可能已被替换，复用前需逐字节核对。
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


def image_folder_available(folder: Path) -> bool:
    """HTML 和 Markdown 可以共用目录，但不能沿链接写进其他位置。"""
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return True
    # Windows 的目录联接可能同时带有普通目录属性。
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


class ImageFolderWriter:
    """为 HTML 和 Markdown 写入同名图片目录，失败时保留外链并记录地址。"""

    #: 超出逐张记录的上限后，汇总失败总数和前三个地址。
    MAX_MISSING_LOGS = 10

    def __init__(self, notify) -> None:
        self._notify = notify
        self.directory: Path | None = None
        self._monitored = False
        self.relative = ""
        self._names: set[str] = set()
        self._files_by_stem: dict[tuple[str, str, int], _ImageCandidates] = {}
        self._serial = 0
        #: 按地址暂存下载结果，None 表示下载失败。
        self._data: dict[str, bytes | None] = {}
        #: 同一文档内复用图片相对路径，空字符串表示本次保存失败。
        self._paths: dict[str, str] = {}
        #: 按首次记录的顺序保存下载或写入失败的地址。
        self.missing: list[str] = []
        self.saved_files: dict[str, tuple[int, int]] = {}

    def prepare(self, path: Path, *, watch_path: Path | None = None) -> None:
        """根据最终文档路径确定同名 .files 目录，索引已有图片。"""
        self._monitored = watch_path is not None
        folder = (watch_path or path).with_suffix(".files")
        if self._monitored and not image_folder_available(folder):
            raise XdaoError("配图目录已变更，本次未导出。请检查目录后重试。")
        self.directory = folder
        self.relative = folder.name
        self._names.clear()
        self._files_by_stem.clear()
        self._serial = 0
        self._data.clear()
        self._paths.clear()
        self.missing.clear()
        self.saved_files.clear()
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
            # 目录读取失败时仍以独占创建防止覆盖。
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
        """按批次并发下载，按正文顺序写入并释放图片数据。"""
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
        """当前文档是否已指定图片目录。"""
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
        # pic-7 可能是原名，也可能是 pic 的重名副本。保留两种索引，只去掉末尾一组序号。
        base, _, serial = stem.rpartition("-")
        numbered = base and serial.isascii() and serial.isdecimal() and not serial.startswith("0")
        for key in (stem, base) if numbered else (stem,):
            self._files_by_stem.setdefault((key, suffix, size), _ImageCandidates()).pending.append(path)

    def _next_name(self, stem: str, suffix: str) -> str:
        """优先使用原名，重名时在扩展名前追加序号。"""
        name = f"{stem}{suffix}"
        while name.casefold() in self._names:
            self._serial += 1
            name = f"{stem}-{self._serial}{suffix}"
        self._names.add(name.casefold())
        return name

    def write(self, client: XdaoClient, url: str) -> str:
        """保存或复用图片并返回相对路径，失败时返回空字符串。"""
        if not url or self.directory is None:
            return ""
        # 同一地址在多个楼层出现时复用相对路径。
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
            if self._monitored:
                self.saved_files[target.name] = (len(data), target.lstat().st_mtime_ns)
        except OSError:
            self._paths[url] = ""
            self.remember_missing(url, "图片存不进目录")
            return ""
        finally:
            self._data.pop(url, None)
        # HTML 和 Markdown 共用相对 URL，保留路径分隔符并转义文件名。
        value = urllib.parse.quote(f"{self.relative}/{target.name}", safe="/")
        self._paths[url] = value
        return value

    def _store(self, stem: str, suffix: str, data: bytes) -> Path:
        assert self.directory is not None
        stems = [stem]
        if self._monitored:
            if not image_folder_available(self.directory):
                raise XdaoError("配图目录已变更，本次未导出。请检查目录后重试。")
            # 目录可能由多份文档共用，补图顺序改变时不能借用另一张缺图的文件名。
            # 已存在的旧版图片仍可按原名匹配，复用前逐字节验证。
            digest = hashlib.sha256(data).hexdigest()[:24]
            stem = f"{stem[:MAX_STEM_LENGTH - 25]}-{digest}"
            stems.insert(0, stem)
        for name in stems:
            candidates = self._files_by_stem.get((name.casefold(), suffix.casefold(), len(data)))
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
                # 扫描目录后，其他任务可能已写入同名文件。
                if _same_file_bytes(target, data):
                    self._index_file(target, len(data))
                    return target
                continue
            try:
                with handle:
                    handle.write(data)
            except OSError:
                # 只删除本次独占创建且未写完的文件。
                with suppress(OSError):
                    target.unlink()
                raise
            self._index_file(target, len(data))
            return target

    def fetch(self, client: XdaoClient, url: str) -> bytes | None:
        """优先复用尚未写入的下载结果，包括失败记录。"""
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
        """缺图数超过逐张记录的上限时补充汇总。"""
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
    """连续换行最多保留两个，并去掉首尾空白。"""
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
    """将楼层正文渲染为 Markdown。提供 reference_link 时为楼层引用添加链接。"""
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
    """将独占一行的 Markdown 图片转换为 XHTML 图片，其他行按正文处理。"""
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
    """清理文件名并追加扩展名，返回导出路径。"""
    return Path(output_dir) / (sanitize_filename(name) + suffix)


# 兼容从本模块导入目录检查工具的调用方。
from ..paths import (  # noqa: E402, F401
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
