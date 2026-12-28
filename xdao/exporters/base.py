"""导出器共用的文件命名、冲突处理和保存逻辑。

TXT 和 Markdown 使用基类的文本保存流程。HTML、EPUB 和 PDF 各自实现文件写入。
"""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from itertools import count
from pathlib import Path

from ..cancel import check as check_cancel
from ..client import XdaoClient, XdaoError
from ..paths import ensure_writable
from ._shared import MAX_STEM_LENGTH, ThreadData, derive_filename, render_filename, sanitize_filename

_PARTIAL_MARK = "（未完整）"


@contextmanager
def staged_output(path: Path, stop=None) -> Iterator[Path]:
    """在目标目录创建临时文件，写入成功且未取消时才替换原文件。"""
    check_cancel(stop)
    with tempfile.NamedTemporaryFile(
        dir=Path(path).parent, prefix="xdao-", suffix=".part", delete=False
    ) as handle:
        part = Path(handle.name)
    try:
        yield part
        check_cancel(stop)
        os.replace(part, path)
    except BaseException:
        with suppress(OSError):
            part.unlink()
        raise


class NoMatchingPosts(XdaoError):
    """筛选结果为空，禁止覆盖已有内容。"""

    def __init__(self) -> None:
        super().__init__("筛选后没有楼层，已保留同名文件。请检查指定作者和抓取范围。")


class ImageRepairFailed(Exception):
    """仅补图时仍有图片缺失，保留原文档。"""


class ExportBatch:
    """保留同一批导出和后续重试的文件名归属，不缓存楼层或导出选项。"""

    def __init__(self, entries: tuple[str, ...] = ()) -> None:
        self._entries = entries
        self._owners: dict[str, tuple[tuple[str, int], ...]] = {}

    @classmethod
    def for_entries(cls, entries: list[str], previous: ExportBatch | None) -> ExportBatch | None:
        """按截止筛选前的有序清单识别同一批次，避免抓取失败或改变截止号后串名错配。"""
        if len(entries) < 2:
            return None
        key = tuple(entries)
        if previous is not None and previous._entries == key:
            return previous
        return cls(key)

    @staticmethod
    def _key(path: Path) -> str:
        from unicodedata import normalize

        # 选择同一目录的不同写法（如 子目录/..）时，仍按同一批次避让。
        return normalize("NFC", os.path.join(os.path.realpath(path.parent), path.name).casefold())

    def reserve_report(self, path: Path) -> None:
        """报告不属于任何串，重试导出时不能覆盖或复用它。"""
        self._owners[self._key(path)] = ()

    def available(self, targets: Iterator[Path], owner: tuple[tuple[str, int], ...], *, reserve: bool) -> bool:
        keys = {self._key(path) for path in targets}
        if any(self._owners.get(key, owner) != owner for key in keys):
            return False
        if reserve:
            for key in keys:
                self._owners[key] = owner
        return True


class Exporter:
    """导出格式定义及单串、合并导出的默认实现。"""

    #: 界面和命令行共用的格式标识。
    key = ""
    display = "导出"
    #: 文件扩展名，包含开头的点。
    suffix = ".txt"
    #: 留空时基类不发送保存前的进度提示。
    save_message = ""
    #: 启用后固定使用 LF 换行，避免 Windows 自动转换为 CRLF。
    lf_newlines = False
    #: 支持合并的格式须实现 build_many() 或重写 save_many()。
    supports_merge = False

    def __init__(
        self,
        client: XdaoClient,
        progress=None,
        filename_template: str | None = None,
        **options,
    ) -> None:
        self._client = client
        self._progress = progress
        self.filename_template = filename_template
        # 手动导出和监控都可传入取消事件，供渲染和文件写入时检查。
        self.stop = options.get("stop")
        self.options: dict = dict(options)
        # 监控自行判断是否需要更新，不按文件名跳过。
        self.skip_existing = bool(options.get("skip_existing"))
        batch = options.get("batch")
        self._batch = batch if isinstance(batch, ExportBatch) else (ExportBatch() if batch else None)
        #: 最近一次保存是否复用了已有文件。
        self.last_skipped = False
        self.missing_images: list[str] = []
        self.require_complete_images = False
        # 监控先在临时目录生成文档，配图仍写入最终文档旁的共享目录。
        self.watch_path: Path | None = None

    def _check_images(self) -> None:
        if self.require_complete_images and self.missing_images:
            raise ImageRepairFailed

    def _reset_save_state(self) -> None:
        """在检查是否跳过文件之前清除上一次保存的结果。"""
        self.last_skipped = False
        self.missing_images.clear()

    @staticmethod
    def _nonempty_file(path: Path) -> bool:
        try:
            info = path.stat()
        except FileNotFoundError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size > 0

    def _should_skip(self, path: Path) -> bool:
        return self.skip_existing and self._nonempty_file(path)

    def _check_destination(
        self, path: Path, threads: list[ThreadData], scope: str, include_hashes: list[str] | None,
    ) -> bool:
        """返回是否复用旧文件。筛选后整份文档为空时，拒绝覆盖已有内容。"""
        if self.skip_existing:
            return self._should_skip(path)
        if (include_hashes or scope == "po") and self._nonempty_file(path):
            if not any(thread.filter_posts(scope, include_hashes) for thread in threads):
                raise NoMatchingPosts()
        return False

    def check_cancel(self) -> None:
        """收到取消请求时抛出 :class:`~xdao.cancel.ExportCancelled`。"""
        check_cancel(self.stop)

    def _notify(self, message: str) -> None:
        if self._progress:
            self._progress(message)

    def existing_output(self, thread: ThreadData, output_dir: Path | str) -> Path | None:
        """启用跳过选项时，返回可复用的非空文件路径。"""
        if not self.skip_existing:
            return None
        path = self.target_path(thread, output_dir)
        return path if self._should_skip(path) else None

    def reuse_existing(self, path: Path) -> Path:
        """标记本次跳过写入，通知调用方并返回原路径。"""
        self.last_skipped = True
        # PDF 打印失败后可能复用同名 HTML，渲染阶段的缺图不属于旧成品。
        self.missing_images.clear()
        self._notify(f"已存在，跳过：{path.name}")
        return path

    def output_name(self, thread: ThreadData) -> str:
        """按模板生成不含扩展名的文件名，未设置模板时使用默认名称。"""
        return render_filename(self.filename_template, thread, derive_filename(thread))

    def target_path(self, thread: ThreadData, output_dir: Path | str) -> Path:
        """查询输出路径，不在当前批次中预留文件名。"""
        return self._document_path([thread], output_dir, self.output_name(thread), reserve=False)

    def _output_targets(self, path: Path) -> Iterator[Path]:
        """文档和同名配图目录需要一起避让。"""
        yield path
        if getattr(self, "image_mode", None) == "folder":
            yield path.with_suffix(".files")

    def _protect_output(self, path: Path, has_failed_pages: bool, suffix: str = "") -> Path:
        """新写入的缺页文件另存为副本，避免下次补齐时被跳过。"""
        if not has_failed_pages or self._should_skip(path):
            return path
        # 重试时可能抓到更少的内容。保留旧副本，并避开同名目录、空文件和失效链接。
        title = path.stem.removesuffix(suffix)
        for index in count(1):
            serial = "" if index == 1 else f" ({index})"
            tail = suffix + serial + _PARTIAL_MARK
            stem = title[:MAX_STEM_LENGTH - len(tail)]
            partial = path.with_name(stem + tail + self.suffix)
            if partial != path and not any(os.path.lexists(item) for item in self._output_targets(partial)):
                return partial

    def _document_path(
        self, threads: list[ThreadData], output_dir: Path | str, name: str, *, reserve: bool, suffix: str = "",
    ) -> Path:
        """选取不与同批其他串冲突的路径。查询不占名，保存时同时保留原名和未完整副本名。"""
        stem = sanitize_filename(name)
        # 一批串共用同一截止设置。长标题截短或重试改名时保留串数和截止位置。
        limit = sanitize_filename(threads[0].limit_suffix, fallback="") if threads else ""
        incomplete = any(thread.has_failed_pages for thread in threads)
        owner = tuple((t.site, t.thread_id) for t in threads) if self._batch else ()
        candidate = stem
        for number in count(1):
            # 标题仅含空格或点时，清理后的合并文件名从“等”开始。
            tail = suffix.lstrip() if candidate == suffix.lstrip() else suffix
            if tail and not candidate.endswith(tail):
                candidate = candidate[:MAX_STEM_LENGTH - len(tail)] + tail
            if limit:
                title = candidate.removesuffix(tail)[:MAX_STEM_LENGTH - len(tail) - len(limit)]
                tail += limit
                # 原标题恰好以截止标记结尾时，截短后也不能与全串文件同名。
                if (title + tail).casefold() == candidate.casefold():
                    title = title[:-1]
                candidate = title + tail
            path = Path(output_dir) / (candidate + self.suffix)
            output = self._protect_output(path, incomplete, tail)
            if not self._batch or not threads:
                return output
            targets = (item for doc in {path, output} for item in self._output_targets(doc))
            if self._batch.available(targets, owner, reserve=reserve):
                return output
            # 串号放在开头，避免长标题截断时丢失。仍然重名时再加序号。
            first = threads[0]
            label = "B.No." if first.site == "bog" else "No."
            prefix = "" if number == 1 else f"({number}) "
            candidate = sanitize_filename(f"{prefix}{label}{first.thread_id} {stem}")

    def _save_path(self, thread: ThreadData, output_dir: Path) -> Path:
        return self._document_path([thread], output_dir, self.output_name(thread), reserve=True)

    @staticmethod
    def _merge_suffix(size: int) -> str:
        return f" 等 {size} 个串" if size > 1 else ""

    def merged_name(self, threads: list[ThreadData]) -> str:
        """以首串命名，合并多个串时附加串数。"""
        if not threads:
            return "合并导出"
        return derive_filename(threads[0]) + self._merge_suffix(len(threads))

    def merged_path(self, threads: list[ThreadData], output_dir: Path | str, *, reserve: bool = False) -> Path:
        """合并文件按有序的站点和串号列表区分，长标题截断时保留串数。"""
        return self._document_path(
            threads, output_dir, self.merged_name(threads), reserve=reserve, suffix=self._merge_suffix(len(threads)),
        )

    def prepare_output(self, path: Path) -> None:
        """生成内容前，子类可根据输出路径准备配图目录。"""

    def build(
        self,
        thread: ThreadData,
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ):
        """生成单串内容。使用默认保存流程时须返回字符串。"""
        raise NotImplementedError(f"{type(self).__name__} 没有实现 build()")

    def build_many(
        self,
        threads: list[ThreadData],
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ) -> str:
        """生成合并文本，供默认的 save_many() 写入文件。"""
        raise NotImplementedError(f"{type(self).__name__} 不支持合并导出")

    def write_text(self, path: Path, text: str) -> None:
        """按指定的换行方式写入 UTF-8 文本。"""
        if self.lf_newlines:
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        else:
            path.write_text(text, encoding="utf-8")

    def save(
        self,
        thread: ThreadData,
        scope: str = "all",
        output_dir: Path | str = ".",
        include_hashes: list[str] | None = None,
    ) -> Path:
        """保存单串，返回新写入或复用的文件路径。"""
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self._save_path(thread, output_dir)
        if self._check_destination(path, [thread], scope, include_hashes):
            return self.reuse_existing(path)
        if self.save_message:
            self._notify(self.save_message)
        self.prepare_output(path)
        content = self.build(thread, scope, include_hashes)
        self._check_images()
        with staged_output(path, self.stop) as part:
            self.write_text(part, content)
        return path

    def save_many(
        self,
        threads: list[ThreadData],
        scope: str = "all",
        output_dir: Path | str = ".",
        include_hashes: list[str] | None = None,
    ) -> Path:
        """合并保存多个串，返回新写入或复用的文件路径。"""
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self.merged_path(threads, output_dir, reserve=True)
        if self._check_destination(path, threads, scope, include_hashes):
            return self.reuse_existing(path)
        if self.save_message:
            self._notify(self.save_message)
        self.prepare_output(path)
        content = self.build_many(threads, scope, include_hashes)
        with staged_output(path, self.stop) as part:
            self.write_text(part, content)
        return path
