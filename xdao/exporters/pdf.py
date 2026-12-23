"""PDF 导出器：调用本机浏览器的无头模式把 HTML 渲染成 PDF。

思路：先复用 :class:`~xdao.exporters.html.HtmlBuilder` 生成**图片已内嵌**的单文件 HTML，
再交给无头浏览器打印成 PDF。这样 PDF 完全离线可用，不依赖网络。

两条渲染路径：

1. **命令行**（``--print-to-pdf``）：默认走这条。命令行的打印选项是写死的，
   输出与老版本逐字节一致，纸张沿用网页自己的 ``@page`` 样式。
2. **CDP**（``Page.printToPDF``）：用户改了纸张/页边距/方向/缩放/背景/页码范围时走这条
   —— 命令行没有这些开关，只有 CDP 能设。

采用浏览器排版的依据是：中文字体、长文分页、图片缩放这些交给浏览器最稳妥，
也不必引入任何第三方依赖（项目一直保持纯标准库）。

已知限制：

- 需要本机装有 Chrome 或 Edge（Windows 上基本都有）；都没有时给出明确提示；
- 内容很多的串（例如内嵌上百张图）渲染会比较慢，且 PDF 体积可能很大；
- 页眉页脚由 `--print-to-pdf-no-header` 关闭。
"""

from __future__ import annotations

import base64
import errno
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

# 常见安装位置，按顺序探测（用户自己装的优先于系统自带的 Edge）。
BROWSER_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

# 单次渲染的等待上限。图多的大串需要更久，留足余量。
DEFAULT_TIMEOUT = 900

# 等浏览器子进程时每隔多久回来看一眼取消位。
_POLL_INTERVAL = 0.2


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
    """当前是否运行在 PyInstaller 打好的可执行文件里。

    判据只有一处（``browser_flags``），免得两处各写一份、哪天改歪一处。
    """
    return browser_flags.is_frozen()


def browser_launch_failure_hint(returncode: int) -> str:
    """针对浏览器启动失败给出更有用的解释。

    实测：打包版里的 Chrome/Edge 会在读参数阶段被系统中断
    （``STATUS_BREAKPOINT``，0x80000003）。v0.10.0 起冻结环境会自动补
    ``--no-sandbox`` 绕开它（见 ``browser_flags``），所以这个提示只在
    「补了开关还是起不来」时才出现 —— 那种情况多半是浏览器路径不对、
    或者安全软件拦下了进程。
    """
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
    """把一段 HTML 渲染成 PDF，返回写入的路径。

    这是模块级的实现，:class:`PdfBuilder` 只是把它和 HTML 生成串起来，
    这样渲染部分可以单独调用与测试。

    走哪条路取决于 ``options``：没给、或者「旧命令行能表达的那些项都没动过」时走命令行，
    输出与老版本逐字节一致；用户真改了纸张/边距/缩放，或者只填了页码时改走 CDP。

    判断用的是 :attr:`PdfOptions.needs_cdp` 而**不是** ``is_default``：
    ``is_default`` 不看 ``page_ranges``，只填页码时会误判成「没改过」，
    于是用户填的页码范围被静默丢掉。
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
    """开一个临时目录，把 HTML 写进去。

    浏览器对非 ASCII 路径支持不稳定，临时文件统一用 ASCII 名。
    返回 ``(temp_dir, source, profile)``。
    """
    staging = Path(work_dir) if work_dir else output_pdf.parent
    staging.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(dir=staging, prefix=".xdao-pdf-"))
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
    """只有允许降级的 save 才能把已生成的 source.html 留给用户。"""

    write: Callable[[Path], Path]
    path: Path
    should_skip: Callable[[Path], bool]
    saved: bool = False
    skipped: bool = False

    def save(self, source: Path | None = None) -> None:
        # 到确定需要回退时再查 HTML，不能因为有网页就直接跳过 PDF 打印。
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
            # 浏览器出错时源文档已完整写好，重做可能重复下载，甚至丢掉第一次成功的图。
            check_cancel(stop)
            html_writer.save(source)
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _check_and_move(target: Path, output_pdf: Path, stop=None) -> None:
    """校验产物确实是 PDF，再挪到最终位置。"""
    if not target.exists() or target.stat().st_size == 0:
        raise PdfError("渲染结果为空，没有生成 PDF。")
    with target.open("rb") as handle:
        if handle.read(4) != b"%PDF":
            raise PdfError("渲染结果不是有效的 PDF 文件")
    check_cancel(stop)
    try:
        os.replace(target, output_pdf)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # 只有显式指定跨盘 work_dir 时才需要复制；复制不完整也不能覆盖旧文件。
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
    """命令行渲染路径（``--print-to-pdf``）：默认走这条，纸张沿用网页样式。

    超时是**整趟共用**的一个截止时刻，不再每条目各自计时；轮询过程中也看取消位，
    用户可以中途停掉一个已经开始渲染的长串（以前这条路只能干等到超时）。
    """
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
            # 书签目录：浏览器按页面里的 h1/h2 自动生成 /Outlines。
            # 没有这个开关时，合并导出的 PDF 只有一叠页，翻起来找不到是哪个串。
            "--generate-pdf-document-outline",
            f"--print-to-pdf={target}",
            # 打包版必须补的开关（冻结环境里浏览器会被系统中断，见 browser_flags 的说明）。
            *launch_flags(),
            source.as_uri(),
        ]
        # 浏览器不要继承本进程的 Tcl/Tk 变量：打包版会设它们，指向与系统版本
        # 不匹配的 DLL，子进程加载后会直接崩掉。
        env = dict(os.environ)
        for key in ("TCL_LIBRARY", "TK_LIBRARY"):
            env.pop(key, None)

        started = time.monotonic()
        deadline = started + float(timeout)
        # 用 Popen 轮询而不是 subprocess.run(timeout=…)：后者会一口气阻塞到超时，
        # 期间看不见取消位，用户点了「取消导出」也得等浏览器慢慢渲染完。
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

        if not target.exists() or target.stat().st_size == 0:
            detail = (stderr or stdout or "").strip()[-400:]
            raise PdfError(
                f"{browser.name} 没有生成 PDF（退出码 {process.returncode}）。\n{detail}{browser_launch_failure_hint(process.returncode)}"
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
    """用 CDP 的 ``Page.printToPDF`` 渲染：只有这条路能设纸张与页边距。

    此处使用 CDP：``--print-to-pdf`` 没有任何纸张/边距开关，选项只能从 CDP 传。
    走 CDP 要先起浏览器（复用浏览器登录那条 ``LoginBrowser``），再连上它的调试端口；
    页面里的 ``document.readyState`` 变成 ``complete`` 之后才打印，否则会打出空白页。

    ``timeout`` 是整趟共用的截止时刻：起浏览器、等加载、打印三段的等待都从同一个
    预算里扣，以前三段各给一份 ``timeout``，实际最坏能拖到三倍。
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
        # 用登录模块的浏览器句柄：它已经把「等调试端口 → 独立 profile → 不弹黑框」
        # 这些实战细节做完了，PDF 渲染没必要再实现一遍。
        login_info = find_login_browser(explicit=str(info.path))
        if login_info is None:  # pragma: no cover - find_browser 刚确认过它存在
            raise PdfError(f"指定的浏览器不存在：{info.path}")
        browser = LoginBrowser(
            login_info,
            profile,
            timeout=remaining(60.0),
            start_url=source.as_uri(),
            # v0.17.3：PDF 只要渲染结果，不显示窗口，也不复用用户开着的窗 ——
            # 实际运行中这条路的窗口被当成「程序乱弹浏览器」报告过；复用已打开的窗口还会
            # 把它正在看的页面抢去导航成本地文件。
            headless=True,
            attach_live=False,
        )
        with browser:
            session = CDPSession(
                browser.browser_ws_url, timeout=remaining(60.0), site_urls=["file://"]
            )
            with session:
                session.connect()
                _wait_for_load(session, remaining(30.0))
                check_cancel(stop)
                params = _cdp_params(opts)
                try:
                    result = session.call("Page.printToPDF", params, timeout=remaining())
                except CdpError as exc:
                    # 老版本浏览器不认 generateDocumentOutline：去掉它再打一次，
                    # 宁可少一份书签，也不要因为一个可选参数让整趟导出失败。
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
    """把选项翻成 ``Page.printToPDF`` 的参数，并堵住一个会白选纸张的组合。

    ``preferCSSPageSize`` 与显式 ``paperWidth``/``paperHeight`` **不能同时出现**：
    运行环境实测（见 ``_scratch/cmp_pdf_paths.py``）这种情况下浏览器改以页面 CSS 的
    ``@page size`` 为准，用户选的纸张被静默忽略；而且它还是竞态 —— 同一份 HTML、
    同一组参数连跑三次，只有 ``@page`` 还没解析完的那一次才按显式纸张出纸
    （A3＝841.92×1191.12），其余两次都出成页面里写的 A4（594.96×841.92）。
    即「选了 A3，出来 A4」，用户看到的还是时对时错。

    所以只要纸张是显式指定的，就一律丢掉这个键：显式选择优先于页面样式。
    """
    params = dict(options.to_cdp_params())
    if options.paper != DEFAULT_PAPER:
        params.pop("preferCSSPageSize", None)
    # 书签目录：浏览器按页面里的 h1/h2 自动生成 /Outlines。
    # 老版本浏览器不认识这个参数时，调用方会去掉它再打一次（见 print_html_to_pdf）。
    params["generateDocumentOutline"] = True
    return params


def _wait_for_load(session: CDPSession, timeout: float) -> None:
    """等页面加载完成；等不到也给一枪（CDP 自己会按当前状态打印）。"""
    deadline = time.monotonic() + min(30.0, float(timeout))
    while time.monotonic() < deadline:
        try:
            if session.evaluate("document.readyState") == "complete":
                return
        except CdpError:
            return  # 页面还没建好，交给下面的打印去报错
        time.sleep(0.2)


def _decode_pdf_data(result: dict) -> bytes:
    """把 ``Page.printToPDF`` 的结果解成 PDF 字节。

    ``validate=True`` 是故意的：默认的 ``b64decode`` 会**静默丢掉**非法字符
    （中文之类的会变成空串），那样错误会以「渲染结果为空」的面目出现，
    看不出真正的原因。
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
    #: 合并导出：多个串先拼成一份 HTML，再交给浏览器渲染成一个 PDF。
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
        # 浏览器启不来时是否退而保存 HTML（对用户总比什么都没有强）
        self.fallback_html = fallback_html
        self.fallback_note = ""
        # 纸张/页边距这些打印选项；没给或全默认时走命令行，输出与老版本一致。
        self.pdf_options = pdf_options
        # 复用 HTML 导出器：图片内嵌、正文渲染这些逻辑不再重复实现。
        # 字号得跟着递过去：PDF 是把这份 HTML 打印出来的，正文字号就来自它的 CSS。
        self._html = HtmlBuilder(
            client,
            progress=progress,
            filename_template=filename_template,
            font_size=options.get("font_size"),
            image_mode=options.get("image_mode"),
            stop=options.get("stop"),
        )
        # 图片模式以内部 HTML 导出器归一化后的值为准（认不出的值在那里会退回 embed）。
        self.image_mode = self._html.image_mode
        self.missing_images = self._html.missing_images

    def _reset_save_state(self) -> None:
        self.fallback_note = ""
        super()._reset_save_state()

    def _partial_targets(self, path: Path) -> Iterator[Path]:
        # PDF 和回退网页都内嵌图片。旧网页也要占名，否则回退时会覆盖或误跳。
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

    def _save_pdf(self, path: Path, write_html: Callable[[Path], Path]) -> Path:
        if not self.fallback_html:
            return self.render_pdf(None, path.parent, path, html_writer=write_html)
        fallback = _FallbackHtml(write_html, path.with_suffix(".html"), self._should_skip)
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
        """多个串合并成一个 PDF（v0.21.0）：拼一份 HTML 再一次渲染。

        失败时与单串一样可退而存 HTML（``fallback_html`` 打开时），
        因为用户自己还能按 Ctrl+P 补出来。
        """
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self.merged_path(threads, output_dir)
        if self._should_skip(path):
            return self.reuse_existing(path)
        self._notify(self.save_message)
        return self._save_pdf(
            path, lambda target: self._html.write_merged(threads, scope, include_hashes, target)
        )

    def save(
        self,
        thread: ThreadData,
        scope: str = "all",
        output_dir: Path | str = ".",
        include_hashes: list[str] | None = None,
    ) -> Path:
        # PDF 与 HTML 一样，先确认目录可写，别等渲染完才失败。
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self._save_path(thread, output_dir)
        if self._should_skip(path):
            return self.reuse_existing(path)
        self._notify(self.save_message)
        return self._save_pdf(
            path, lambda target: self._html.write_document(thread, scope, include_hashes, target)
        )
