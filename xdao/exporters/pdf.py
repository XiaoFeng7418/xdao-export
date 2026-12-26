"""通过本机 Chrome 或 Edge 的无头模式将 HTML 打印为 PDF。

正文和图片由 :class:`~xdao.exporters.html.HtmlBuilder` 生成。默认使用命令行
``--print-to-pdf``，自定义纸张、方向、边距、缩放或页码范围时使用 CDP。
"""

from __future__ import annotations

import base64
import errno
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .. import browser_flags
from ..browser_flags import launch_flags
from ..cancel import check as check_cancel
from ..cdp import CDPSession, CdpError
from ..client import XdaoClient
from ..pdf_opts import DEFAULT_PAPER, PdfOptions
from ._shared import ThreadData, ensure_writable
from .base import Exporter, staged_output
from .html import HtmlBuilder

# Windows 默认安装路径，优先查找 Chrome。
BROWSER_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

# 单次渲染的超时秒数，预留大量内嵌图片的加载时间。
DEFAULT_TIMEOUT = 900

# 等待浏览器退出时检查取消请求的间隔，单位为秒。
_POLL_INTERVAL = 0.2

# 只读末尾一小段，避免为校验再次载入整份长串 PDF。
_PDF_TAIL_BYTES = 1024


class PdfError(Exception):
    """PDF 导出失败。"""


@dataclass
class BrowserInfo:
    path: Path
    name: str

    def __str__(self) -> str:
        return f"{self.name}（{self.path}）"


def find_browser(explicit: str | Path | None = None) -> BrowserInfo:
    """找出可用的浏览器。显式指定的路径优先。"""
    if explicit:
        path = Path(explicit)
        if not path.exists():
            raise PdfError(f"指定的浏览器不存在：{path}")
        return BrowserInfo(path=path, name=path.stem)

    for raw in BROWSER_CANDIDATES:
        path = Path(raw)
        if path.exists():
            name = "Edge" if "msedge" in path.name.lower() else "Chrome"
            return BrowserInfo(path=path, name=name)
    raise PdfError(
        "没有找到 Chrome 或 Edge，无法导出 PDF。\n"
        "可以改用 HTML 格式（浏览器里打开后按 Ctrl+P 也能另存为 PDF），"
        "或在设置里指定浏览器的完整路径。"
    )


def is_frozen() -> bool:
    """判断当前进程是否为 PyInstaller 打包程序。"""
    return browser_flags.is_frozen()


def browser_launch_failure_hint(returncode: int) -> str:
    """根据浏览器退出码和当前运行环境生成启动失败提示。"""
    hint = ""
    unsigned = returncode & 0xFFFFFFFF
    if unsigned == 0x80000003:
        hint = "（浏览器被系统中断：STATUS_BREAKPOINT）"
    elif unsigned == 0x80000004:
        hint = "（浏览器被系统中断：STATUS_SINGLE_STEP）"
    lines = [f"可以改用 HTML 格式，或在设置里换一个浏览器路径。{hint}"]
    if is_frozen():
        lines.append(
            "另外：打包版启动浏览器时如果被安全软件拦下，"
            "可以改用 HTML 格式，或从源码运行（python main.py -f pdf）。"
        )
    return "\n" + "\n".join(lines)


def render_html_to_pdf(
    html: str | None,
    output_pdf: Path | str,
    *,
    browser_path: str | Path | None = None,
    options: PdfOptions | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    progress=None,
    work_dir: Path | None = None,
    stop=None,
    html_writer=None,
) -> Path:
    """将 HTML 渲染为 PDF，返回输出路径。

    改动排版、页码或背景时通过 CDP 打印。
    """
    if options is None or not options.needs_cdp:
        return _render_with_command_line(
            html,
            output_pdf,
            browser_path=browser_path,
            timeout=timeout,
            progress=progress,
            work_dir=work_dir,
            stop=stop,
            html_writer=html_writer,
        )
    return print_html_to_pdf(
        html,
        output_pdf,
        browser_path=browser_path,
        options=options,
        timeout=timeout,
        progress=progress,
        work_dir=work_dir,
        stop=stop,
        html_writer=html_writer,
    )


def _prepare_staging(
    html: str | None,
    output_pdf: Path,
    work_dir: Path | None,
    html_writer=None,
) -> tuple[Path, Path, Path]:
    """准备临时工作区，返回 ``(temp_dir, source, profile)``。

    临时文件使用 ASCII 名称，减少浏览器处理非 ASCII 路径时的兼容性问题。
    """
    staging = Path(work_dir) if work_dir else output_pdf.parent
    staging.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(dir=staging, prefix=".xdao-pdf-")).absolute()
    source = temp_dir / "source.html"
    profile = temp_dir / "profile"
    try:
        profile.mkdir()
        if html_writer is not None:
            html_writer(source)
        else:
            source.write_text(html or "", encoding="utf-8")
    except BaseException:
        # 尚未返回给渲染器，外层 finally 无法清理这个目录。
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return temp_dir, source, profile


@dataclass
class _FallbackHtml:
    """PDF 渲染失败时，按覆盖策略保存备用 HTML。"""

    write: Callable[[Path], Path]
    path: Path
    should_skip: Callable[[Path], bool]
    saved: bool = False
    skipped: bool = False

    def save(self, source: Path | None = None) -> None:
        # 仅在回退时检查同名 HTML，避免已有网页影响 PDF 导出。
        if self.should_skip(self.path):
            self.skipped = True
            return
        if source is None:
            self.write(self.path)  # 浏览器未启动，没有可用的源文档。
        else:
            os.replace(source, self.path)
        self.saved = True

    def __call__(self, target: Path) -> Path:
        return self.write(target)


@contextmanager
def _pdf_workspace(
    html: str | None, output_pdf: Path, work_dir: Path | None, html_writer, stop,
) -> Iterator[tuple[Path, Path, Path]]:
    temp_dir, source, profile = _prepare_staging(html, output_pdf, work_dir, html_writer)
    try:
        yield temp_dir / "output.pdf", source, profile
    except PdfError:
        if isinstance(html_writer, _FallbackHtml):
            # 复用完整的源文档，避免重新下载图片时丢失已嵌入的内容。
            check_cancel(stop)
            html_writer.save(source)
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _check_and_move(target: Path, output_pdf: Path, stop=None) -> None:
    """检查浏览器输出的文件头和结束标记，再替换已有 PDF。"""
    size = target.stat().st_size if target.exists() else 0
    if not size:
        raise PdfError("渲染结果为空，没有生成 PDF。")
    with target.open("rb") as handle:
        if handle.read(4) != b"%PDF":
            raise PdfError("渲染结果不是有效的 PDF 文件")
        handle.seek(max(0, size - _PDF_TAIL_BYTES))
        tail = handle.read(_PDF_TAIL_BYTES).rstrip()
        if not tail.endswith((b"\n%%EOF", b"\r%%EOF")):
            raise PdfError("浏览器生成的 PDF 不完整，缺少文件结束标记。")
    check_cancel(stop)
    try:
        os.replace(target, output_pdf)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # 跨盘移动时先复制到目标目录的临时文件，避免中途失败覆盖旧文件。
        with staged_output(output_pdf, stop) as part:
            shutil.copyfile(target, part)


def _render_with_command_line(
    html: str | None,
    output_pdf: Path | str,
    *,
    browser_path: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    progress=None,
    work_dir: Path | None = None,
    stop=None,
    html_writer=None,
) -> Path:
    """使用 ``--print-to-pdf`` 打印，纸张尺寸沿用网页样式。"""
    output_pdf = Path(output_pdf)
    browser = find_browser(browser_path)
    if progress:
        progress(f"正在用 {browser.name} 渲染 PDF…")

    with _pdf_workspace(html, output_pdf, work_dir, html_writer, stop) as (target, source, profile):
        command = [
            str(browser.path),
            "--headless=new",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-crash-reporter",
            "--disable-extensions",
            "--print-to-pdf-no-header",
            # 根据网页标题层级生成 PDF 书签，方便定位合并导出的各个串。
            "--generate-pdf-document-outline",
            f"--print-to-pdf={target}",
            # 打包版的浏览器兼容参数由 browser_flags 统一提供。
            *launch_flags(),
            source.as_uri(),
        ]
        # 避免浏览器继承打包程序的 Tcl/Tk 路径并加载不兼容的库。
        env = dict(os.environ)
        for key in ("TCL_LIBRARY", "TK_LIBRARY"):
            env.pop(key, None)

        started = time.monotonic()
        deadline = started + float(timeout)
        # 分段等待子进程，以便渲染期间响应取消请求。
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(timeout=_POLL_INTERVAL)
                    break
                except subprocess.TimeoutExpired:
                    check_cancel(stop)
                    if time.monotonic() >= deadline:
                        raise PdfError(
                            f"渲染 PDF 超时（超过 {timeout} 秒）。"
                            "串太长或图片太多时可能发生，可以改用 HTML 格式。"
                        ) from None
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

        check_cancel(stop)
        missing = not target.exists() or target.stat().st_size == 0
        if process.returncode != 0 or missing:
            reason = "没有生成 PDF" if missing else "渲染 PDF 时异常退出"
            detail = (stderr or stdout or "").strip()[-400:]
            raise PdfError(
                f"{browser.name} {reason}（退出码 {process.returncode}）。\n"
                f"{detail}{browser_launch_failure_hint(process.returncode)}"
            )

        _check_and_move(target, output_pdf, stop)
        if progress:
            elapsed = time.monotonic() - started
            progress(
                f"PDF 完成：{output_pdf.name}"
                f"（{output_pdf.stat().st_size / 1024 / 1024:.1f} MB，用时 {elapsed:.0f} 秒）"
            )
        return output_pdf


def print_html_to_pdf(
    html: str | None,
    output_pdf: Path | str,
    *,
    browser_path: str | Path | None = None,
    options: PdfOptions | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    progress=None,
    work_dir: Path | None = None,
    stop=None,
    html_writer=None,
) -> Path:
    """用 CDP 的 ``Page.printToPDF`` 应用自定义打印选项。

    启动浏览器、等待页面加载和打印共用同一超时期限。
    """
    from ..browser_login import LoginBrowser, find_browser as find_login_browser

    output_pdf = Path(output_pdf)
    opts = options or PdfOptions()
    info = find_browser(browser_path)
    started = time.monotonic()
    deadline = started + float(timeout)

    def remaining(cap: float = float("inf")) -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise PdfError(
                f"渲染 PDF 超时（超过 {timeout} 秒）。"
                "串太长或图片太多时可能发生，可以改用 HTML 格式。"
            )
        return min(left, cap)

    check_cancel(stop)
    if progress:
        progress(f"正在用 {info.name} 渲染 PDF（{opts.describe()}）…")

    with _pdf_workspace(html, output_pdf, work_dir, html_writer, stop) as (target, source, profile):
        login_info = find_login_browser(explicit=str(info.path))
        if login_info is None:  # pragma: no cover - find_browser 刚确认过它存在
            raise PdfError(f"指定的浏览器不存在：{info.path}")
        source_url = source.as_uri()
        browser = LoginBrowser(
            login_info,
            profile,
            timeout=remaining(60.0),
            start_url=source_url,
            # 使用独立的无头浏览器，避免将用户当前的标签页切换到本地 HTML。
            headless=True,
            attach_live=False,
        )
        with browser:
            session = CDPSession(
                browser.browser_ws_url, timeout=remaining(60.0), site_urls=[source_url]
            )
            with session:
                session.connect()
                _wait_for_load(session, remaining(30.0), source_url, stop)
                check_cancel(stop)
                params = _cdp_params(opts)
                try:
                    result = session.call("Page.printToPDF", params, timeout=remaining())
                except CdpError as exc:
                    # 旧版浏览器可能不支持书签参数，移除该参数后重试。
                    if "generateDocumentOutline" in str(exc):
                        params.pop("generateDocumentOutline", None)
                        try:
                            result = session.call(
                                "Page.printToPDF", params, timeout=remaining()
                            )
                        except CdpError as retry_exc:
                            raise PdfError(f"浏览器没能生成 PDF：{retry_exc}") from retry_exc
                    else:
                        raise PdfError(f"浏览器没能生成 PDF：{exc}") from exc
        check_cancel(stop)
        data = _decode_pdf_data(result)
        target.write_bytes(data)
        _check_and_move(target, output_pdf, stop)
        if progress:
            elapsed = time.monotonic() - started
            progress(
                f"PDF 完成：{output_pdf.name}"
                f"（{output_pdf.stat().st_size / 1024 / 1024:.1f} MB，用时 {elapsed:.0f} 秒）"
            )
        return output_pdf


def _cdp_params(options: PdfOptions) -> dict:
    """构造 ``Page.printToPDF`` 参数。

    指定纸张时移除 ``preferCSSPageSize``，避免网页的 ``@page`` 覆盖指定尺寸。
    """
    params = dict(options.to_cdp_params())
    if options.paper != DEFAULT_PAPER:
        params.pop("preferCSSPageSize", None)
    # 与命令行渲染一致，按网页标题层级生成 PDF 书签。
    params["generateDocumentOutline"] = True
    return params


def _wait_for_load(session: CDPSession, timeout: float, source_url: str, stop=None) -> None:
    """仅在本次导出的源文档加载完成后打印。"""
    # 浏览器启动时的空白页也可能处于 complete 状态。
    ready = (
        "decodeURIComponent(document.documentURI) === "
        f"decodeURIComponent(new URL({json.dumps(source_url)}).href)"
        " && document.readyState === 'complete' && document.body !== null"
        " && document.fonts.status === 'loaded'"
    )
    deadline = time.monotonic() + min(30.0, timeout)
    while True:
        check_cancel(stop)
        left = deadline - time.monotonic()
        if left <= 0:
            raise PdfError("浏览器加载导出页面超时，已停止打印。")
        try:
            reply = session.call(
                "Runtime.evaluate",
                {"expression": ready, "returnByValue": True},
                timeout=min(left, 2.0),
            )
        except CdpError:
            # 导航时旧页面的脚本环境会失效，下一轮再检查新文档。
            pass
        else:
            if reply.get("result", {}).get("value") is True:
                return
        time.sleep(min(_POLL_INTERVAL, max(0.0, deadline - time.monotonic())))


def _decode_pdf_data(result: dict) -> bytes:
    """严格解码 CDP 返回的 Base64 数据并检查 PDF 文件头。

    启用 ``validate`` 可在解码时报告非法字符，避免将损坏的数据误报为空文件。
    """
    payload = result.get("data") if isinstance(result, dict) else None
    if not payload:
        raise PdfError("浏览器返回的 PDF 是空的。")
    try:
        data = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError) as exc:
        raise PdfError("浏览器返回的 PDF 数据解不开。") from exc
    if not data.startswith(b"%PDF"):
        raise PdfError("浏览器返回的不是有效的 PDF 数据。")
    return data


class PdfBuilder(Exporter):
    """把串导出为 PDF。"""

    key = "pdf"
    #: 合并导出时先生成一份 HTML，再统一打印。
    supports_merge = True
    display = "PDF（浏览器渲染）"
    suffix = ".pdf"
    save_message = "正在整理 HTML…"

    def __init__(
        self,
        client: XdaoClient,
        progress=None,
        filename_template: str | None = None,
        browser_path: str | None = None,
        pdf_timeout: int | None = None,
        fallback_html: bool = True,
        pdf_options: PdfOptions | None = None,
        **options,
    ) -> None:
        super().__init__(client, progress, filename_template, **options)
        self.browser_path = browser_path
        self.timeout = int(pdf_timeout or DEFAULT_TIMEOUT)
        self.fallback_html = fallback_html
        self.fallback_note = ""
        self.pdf_options = pdf_options
        # PDF 的正文字号来自 HTML 样式，图片也由同一导出器处理。
        self._html = HtmlBuilder(
            client,
            progress=progress,
            filename_template=filename_template,
            font_size=options.get("font_size"),
            print_options=pdf_options,
            image_mode=options.get("image_mode"),
            stop=options.get("stop"),
        )
        # 沿用 HTML 导出器归一化后的图片模式。
        self.image_mode = self._html.image_mode
        self.missing_images = self._html.missing_images

    def _reset_save_state(self) -> None:
        self.fallback_note = ""
        super()._reset_save_state()

    def _output_targets(self, path: Path) -> Iterator[Path]:
        # 选择文件名时一并检查备用 HTML，避免回退时覆盖或误用已有网页。
        yield path
        if self.fallback_html:
            yield path.with_suffix(".html")

    def render_pdf(self, html: str | None, _work_dir: Path, output_pdf: Path, html_writer=None) -> Path:
        self.check_cancel()
        return render_html_to_pdf(
            html,
            output_pdf,
            browser_path=self.browser_path,
            options=self.pdf_options,
            timeout=self.timeout,
            progress=self._progress,
            stop=self.stop,
            html_writer=html_writer,
        )

    def build(
        self,
        thread: ThreadData,
        scope: str = "all",
        output_pdf: Path | str = "output.pdf",
        include_hashes: list[str] | None = None,
    ) -> Path:
        output_pdf = Path(output_pdf)
        writer = lambda target: self._html.write_document(  # noqa: E731
            thread, scope, include_hashes, target
        )
        return self.render_pdf(None, output_pdf.parent, output_pdf, html_writer=writer)

    def _save_pdf(
        self, path: Path, threads: list[ThreadData], scope: str, include_hashes: list[str] | None,
        write_html: Callable[[Path], Path],
    ) -> Path:
        def check_destination(target: Path) -> bool:
            return self._check_destination(target, threads, scope, include_hashes)

        if check_destination(path):
            return self.reuse_existing(path)
        self._notify(self.save_message)
        if not self.fallback_html:
            return self.render_pdf(None, path.parent, path, html_writer=write_html)
        fallback = _FallbackHtml(write_html, path.with_suffix(".html"), check_destination)
        try:
            return self.render_pdf(None, path.parent, path, html_writer=fallback)
        except PdfError:
            if not fallback.saved and not fallback.skipped:
                self.check_cancel()
                fallback.save()
            if fallback.skipped:
                self.fallback_note = f"PDF 渲染失败，已跳过已有成品 {fallback.path.name}，未改写原文件。"
                self._notify(self.fallback_note)
                return self.reuse_existing(fallback.path)
            self._notify("PDF 渲染失败，改为保存 HTML（可在浏览器里打印成 PDF）…")
            self.fallback_note = (
                f"PDF 渲染失败，已改存 {fallback.path.name}；"
                "在浏览器里打开它，按 Ctrl+P 选「另存为 PDF」即可得到同样的结果。"
            )
            self._notify(self.fallback_note)
            return fallback.path

    def save_many(
        self,
        threads: list[ThreadData],
        scope: str = "all",
        output_dir: Path | str = ".",
        include_hashes: list[str] | None = None,
    ) -> Path:
        """将多个串合并为一份 PDF。启用 ``fallback_html`` 时，渲染失败后改存 HTML。"""
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self.merged_path(threads, output_dir, reserve=True)
        return self._save_pdf(
            path, threads, scope, include_hashes,
            lambda target: self._html.write_merged(threads, scope, include_hashes, target)
        )

    def save(
        self,
        thread: ThreadData,
        scope: str = "all",
        output_dir: Path | str = ".",
        include_hashes: list[str] | None = None,
    ) -> Path:
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self._save_path(thread, output_dir)
        return self._save_pdf(
            path, [thread], scope, include_hashes,
            lambda target: self._html.write_document(thread, scope, include_hashes, target)
        )
