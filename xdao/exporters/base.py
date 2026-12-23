"""导出器基类：把「探目录 → 推导文件名 → 写盘」这套骨架收成一份。

2026-10-07 架构评审发现的毛病：五个导出器各写一份 ``save``（同一套流程抄五遍）、
扩展名在 ``EXPORTERS`` 注册表和各 ``save`` 里各写一份、构造签名彼此不同，于是
``create_exporter`` 只能靠「带全部参数 → ``TypeError`` 就删一项再试」的五层阶梯
兼容（那次阶梯悄悄丢过 ``browser_path`` / ``pdf_timeout`` / ``fallback_html`` /
``pdf_options``）。现在：

* 显示名、扩展名、注册表键是**类属性**，注册表由这些类推导（不再抄一份）；
* 构造签名统一成 ``(client, progress=None, filename_template=None, **options)``，
  不认识的参数落进 ``self.options`` 而不是炸掉构造；
* ``save()`` 是模板方法，子类只管实现 ``build()``（产出内容）。

EPUB 与 PDF 仍然自己覆盖 ``save()``：它们不是「先生成字符串再写文本文件」——
EPUB 直接写 zip，PDF 要交给浏览器渲染，还可能退而存 HTML。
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
from ..client import XdaoClient
from ..paths import ensure_writable
from ._shared import MAX_STEM_LENGTH, ThreadData, derive_filename, render_filename, sanitize_filename

_PARTIAL_MARK = "（未完整）"


@contextmanager
def staged_output(path: Path, stop=None) -> Iterator[Path]:
    """写完并关闭后才替换旧成品。每个任务只清理自己在目标目录独占创建的临时文件。"""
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


class Exporter:
    """所有导出器的共同骨架。"""

    #: 注册表键（``EXPORTERS`` 的键，界面与命令行都读它）
    key = ""
    #: 界面上显示的名字
    display = "导出"
    #: 产物扩展名（含点）
    suffix = ".txt"
    #: 保存前给用户的一句提示；空串表示这个导出器自己（在 ``build`` 里）提示
    save_message = ""
    #: 文本产物是否强制用 ``\n`` 写盘（Windows 上 ``write_text`` 会写成 CRLF）
    lf_newlines = False
    #: 能不能把多个串合并成一个文件（v0.21.0）。默认不行——合并会改变「一个串一份
    #: 文件」这套既有约定，只有显式实现了 ``build_many()`` 的格式才把它打开。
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
        # 取消用的停止位（threading.Event）：界面点「取消导出」时举起来。
        # 没传就是 None，等于这趟导出不可取消（命令行、监控都走这条）。
        self.stop = options.get("stop")
        # 不认识的参数留在这里，不炸构造：调用方可以把所有参数一次性交给每个导出器，
        # 由各自取用（这正是 ``create_exporter`` 能删掉那条回退阶梯的原因）。
        self.options: dict = dict(options)
        # 批量断点续跑：同名成品已存在且非空就不重做。只影响手动/命令行导出，
        # 监控每轮本来就该重新导出新回复，所以不走这条路。
        self.skip_existing = bool(options.get("skip_existing"))
        # 一个实例对应一批任务；只留文件名和串标识，不持有已导出的楼层。
        self._batch_owners: dict[str, tuple[str, int]] | None = {} if options.get("batch") else None
        #: 这一趟是否「跳过」而不是真导出（调用方据此计数/写日志）
        self.last_skipped = False
        self.missing_images: list[str] = []

    def _reset_save_state(self) -> None:
        """同一实例服务整批任务。即使本次跳过 build，也要重置上份结果。"""
        self.last_skipped = False
        self.missing_images.clear()

    def _should_skip(self, path: Path) -> bool:
        if not self.skip_existing:
            return False
        try:
            info = path.stat()
        except FileNotFoundError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size > 0

    # ---------- 基础工具 ----------

    def check_cancel(self) -> None:
        """停止位举起来了就抛 :class:`~xdao.cancel.ExportCancelled`。"""
        check_cancel(self.stop)

    def _notify(self, message: str) -> None:
        if self._progress:
            self._progress(message)

    def existing_output(self, thread: ThreadData, output_dir: Path | str) -> Path | None:
        """开关打开、且目标文件已存在且非空时，返回那个路径（表示应当跳过）。"""
        if not self.skip_existing:
            return None
        path = self.target_path(thread, output_dir)
        return path if self._should_skip(path) else None

    def reuse_existing(self, path: Path) -> Path:
        """把「跳过」这件事记在对象上并提示一句，然后返回原路径。"""
        self.last_skipped = True
        # PDF 打印失败后可能复用同名 HTML，渲染阶段的缺图不属于旧成品。
        self.missing_images.clear()
        self._notify(f"已存在，跳过：{path.name}")
        return path

    def output_name(self, thread: ThreadData) -> str:
        """按文件名模板（若设置）推导文件名主体。"""
        return render_filename(self.filename_template, thread, derive_filename(thread))

    @staticmethod
    def _path_key(path: Path) -> str:
        from unicodedata import normalize

        return normalize("NFC", str(path.absolute()).casefold())

    def target_path(self, thread: ThreadData, output_dir: Path | str) -> Path:
        """查询路径，不占名。批内按安全化后的文件名判断冲突，首个串沿用原名。"""
        return self._thread_paths(thread, output_dir)[1]

    def _partial_targets(self, path: Path) -> Iterator[Path]:
        """列出缺页导出会写入的位置，避免把旧配图目录当作新副本的一部分。"""
        yield path
        if getattr(self, "image_mode", None) == "folder":
            yield path.with_suffix(".files")

    def _protect_output(self, path: Path, has_failed_pages: bool, merge_suffix: str = "") -> Path:
        """跳过已有成品时沿用原名。新写的缺页文件另存，避免下次补齐时误跳。"""
        if not has_failed_pages or self._should_skip(path):
            return path
        # 本次重试可能只抓到更短的一段。无论是否开启「跳过已有」，都保留
        # 以前的副本，并避开目录、空文件和失效链接等同名项。
        title = path.stem.removesuffix(merge_suffix)
        for index in count(1):
            serial = "" if index == 1 else f" ({index})"
            tail = merge_suffix + serial + _PARTIAL_MARK
            stem = title[:MAX_STEM_LENGTH - len(tail)]
            partial = path.with_name(stem + tail + self.suffix)
            if partial != path and not any(os.path.lexists(item) for item in self._partial_targets(partial)):
                return partial

    def _thread_paths(self, thread: ThreadData, output_dir: Path | str) -> tuple[Path, Path]:
        """同时检查完整文件名和缺页副本名，保证同批次的其他串不会占用它们。"""
        stem = sanitize_filename(self.output_name(thread))
        path = Path(output_dir) / (stem + self.suffix)
        owner = (thread.site, thread.thread_id)
        number = 1
        while True:
            output = self._protect_output(path, thread.has_failed_pages)
            if not self._batch_owners or all(
                self._batch_owners.get(self._path_key(item), owner) == owner for item in {path, output}
            ):
                return path, output
            # 前缀不会被 80 字截断。若模板本身也叫这个名字，再加序号。
            label = "B.No." if thread.site == "bog" else "No."
            prefix = "" if number == 1 else f"({number}) "
            name = sanitize_filename(f"{prefix}{label}{thread.thread_id} {stem}")
            path = path.with_name(name + self.suffix)
            number += 1

    def _save_path(self, thread: ThreadData, output_dir: Path) -> Path:
        """跳过检查和实际写出用同一路径。即便跳过或写入失败也保留本批次的归属。"""
        normal, path = self._thread_paths(thread, output_dir)
        if self._batch_owners is not None:
            for item in {normal, path}:
                self._batch_owners[self._path_key(item)] = (thread.site, thread.thread_id)
        return path

    @staticmethod
    def _merge_suffix(size: int) -> str:
        return f" 等 {size} 个串" if size > 1 else ""

    def merged_name(self, threads: list[ThreadData]) -> str:
        """合并产物的文件名主体：第一个串的名字 + 「等 N 个串」。"""
        if not threads:
            return "合并导出"
        return derive_filename(threads[0]) + self._merge_suffix(len(threads))

    def merged_path(self, threads: list[ThreadData], output_dir: Path | str) -> Path:
        """合并产物的路径：与单串产物同一个目录，文件名带「等 N 个串」。"""
        suffix = self._merge_suffix(len(threads))
        name = sanitize_filename(self.merged_name(threads))
        # 沿用旧版整体清理后的短文件名。长标题若截掉合订标记，则只缩短标题。
        if suffix and name != suffix.lstrip() and not name.endswith(suffix):
            name = name[:MAX_STEM_LENGTH - len(suffix)] + suffix
        path = Path(output_dir) / (name + self.suffix)
        return self._protect_output(path, any(thread.has_failed_pages for thread in threads), suffix)

    # ---------- 子类实现 ----------

    def prepare_output(self, path: Path) -> None:
        """build 之前告诉导出器成品落在哪；默认不需要知道（v0.19.0 给「图片存到目录」用）。"""

    def build(
        self,
        thread: ThreadData,
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ):
        """产出内容（文本导出器返回字符串）。子类必须实现。"""
        raise NotImplementedError(f"{type(self).__name__} 没有实现 build()")

    def build_many(
        self,
        threads: list[ThreadData],
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ) -> str:
        """把多个串渲染进同一份内容。支持合并的导出器必须实现。"""
        raise NotImplementedError(f"{type(self).__name__} 不支持合并导出")

    # ---------- 模板方法 ----------

    def write_text(self, path: Path, text: str) -> None:
        """写文本产物；需要固定 ``\n`` 的导出器把 :attr:`lf_newlines` 打开。"""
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
        """先确认目录可写，再生成内容并写盘，返回产物路径。

        目录先探一次是因为抓一个长串可能要几分钟，写不进去的话那一趟就白跑了。
        """
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self._save_path(thread, output_dir)
        if self._should_skip(path):
            return self.reuse_existing(path)
        if self.save_message:
            self._notify(self.save_message)
        self.prepare_output(path)
        content = self.build(thread, scope, include_hashes)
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
        """把多个串存进同一份文件（v0.21.0）。

        与 :meth:`save` 同一套骨架：先探目录、再定路径、生成内容、最后才落盘。
        只有 ``supports_merge`` 为真的导出器才会被调用到这里。
        """
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self.merged_path(threads, output_dir)
        if self._should_skip(path):
            return self.reuse_existing(path)
        if self.save_message:
            self._notify(self.save_message)
        self.prepare_output(path)
        content = self.build_many(threads, scope, include_hashes)
        with staged_output(path, self.stop) as part:
            self.write_text(part, content)
        return path
