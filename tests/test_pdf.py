"""PDF 导出器的测试。

全部用「假浏览器」替代真实浏览器：一层平台对应的启动脚本包一层 Python 脚本，
读取 --print-to-pdf 参数并写出文件，从而在不启动浏览器的前提下验证完整调用链。
真实浏览器的渲染结果由 tests/test_pdf_render.py 单独覆盖（需要浏览器，默认跳过）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests import FakeClient, sample_thread
from xdao.cancel import ExportCancelled
from xdao.exporters import EXPORTERS, create_exporter
from xdao.exporters.pdf import (
    PdfBuilder,
    PdfError,
    find_browser,
    render_html_to_pdf,
)

IS_WINDOWS = os.name == "nt"
PDF_BYTES = b"%PDF-1.4\n%test\nstartxref\n9\n%%EOF\n"
TRUNCATED_PDF = b"%PDF-1.7\n1 0 obj\n"


def _console_code_page() -> int:
    """当前控制台代码页；拿不到就返回 0（当作老式 ANSI 环境）。"""
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetConsoleOutputCP())
    except Exception:  # pragma: no cover —— 只有非 Windows 会走到
        return 0


def _batch_bytes(text: str) -> bytes:
    """把批处理内容编成 cmd.exe 认得的字节。

    cmd.exe 读批处理用的不是固定编码：默认按系统 ANSI 代码页（中文系统是
    GBK），但控制台被切到 65001（UTF-8）时它就按 UTF-8 读。编码猜错的表现
    是命令行里的中文路径变成乱码，子进程报 ``can't open file ...`` ——
    2026-10-23 十二条 PDF 用例一起栽在这里，2026-10-25 又因为控制台变成
    UTF-8 而复发（本机仓库路径含中文）。
    """
    if _console_code_page() == 65001:
        return text.encode("utf-8")
    try:
        return text.encode("mbcs")
    except (LookupError, UnicodeEncodeError):  # pragma: no cover —— 只有非 Windows / 生僻字会走到
        return text.encode("utf-8")


@pytest.fixture
def out_dir(artifacts_dir: Path) -> Path:
    path = artifacts_dir / "pdf"
    path.mkdir()
    return path


def make_fake_exe(directory: Path, stem: str) -> Path:
    """造一个「看起来像可执行文件」的空壳，跨平台可用。

    Windows 要 .exe 后缀，POSIX 上只要求有执行位（真正的可执行性由
    render_html_to_pdf 的返回码校验兜住）。
    """
    if IS_WINDOWS:
        path = directory / f"{stem}.exe"
        path.write_bytes(b"MZ")
    else:
        path = directory / stem
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)
    return path


def make_fake_browser(
    artifacts_dir: Path,
    *,
    write_pdf: bool = True,
    content: bytes = PDF_BYTES,
    returncode: int = 0,
    is_windows: bool | None = None,
    python_exe: str | None = None,
    shell_stem: str = "sh",
) -> Path:
    """造一个假的浏览器可执行文件，返回可执行包装脚本的路径。

    Windows 上是 .cmd 批处理，其他平台上是带执行位的 sh 脚本 —— 早先只写
    .cmd，导致 Linux 上 subprocess 直接 PermissionError（CI 抓到的就是它）。

    参数会记录到同目录的 flags.txt，供用例断言"实际传了什么给浏览器"。
    ``is_windows`` / ``python_exe`` 允许在 Windows 上验证 POSIX 分支
    （见 tools/posix_check.py）。
    """
    if is_windows is None:
        is_windows = IS_WINDOWS
    exe = python_exe or sys.executable
    if shell_stem != "sh":
        # POSIX shebang 要按文件名找解释器，Windows 上验证时指向 Git 自带的 sh。
        exe_posix = str(exe).replace("\\", "/")
        interpreter = f"#!{exe_posix}\n"
    else:
        interpreter = "#!/bin/sh\n"

    script = artifacts_dir / "fake_browser_impl.py"
    flags_file = artifacts_dir / "flags.txt"
    script.write_text(
        "import sys, pathlib\n"
        "args = sys.argv[1:]\n"
        "target = None\n"
        "for a in args:\n"
        "    if a.startswith('--print-to-pdf='):\n"
        "        target = a.split('=', 1)[1]\n"
        f"pathlib.Path({str(flags_file)!r}).write_text('\\n'.join(args), encoding='utf-8')\n"
        f"WRITE = {write_pdf!r}\n"
        f"CONTENT = {content!r}\n"
        "if WRITE and target:\n"
        "    pathlib.Path(target).write_bytes(CONTENT)\n"
        f"sys.exit({returncode!r})\n",
        encoding="utf-8",
    )
    if is_windows:
        wrapper = artifacts_dir / "fake_browser.cmd"
        # 直接写字节：①cmd.exe 按 ANSI 代码页读批处理，中文路径必须同码（见 _batch_bytes）；
        # ②write_text 会把 "\r\n" 再翻一次，变成 "\r\r\n"。
        wrapper.write_bytes(
            _batch_bytes(
                "@echo off\r\n"
                f'"{exe}" "{script}" %*\r\n'
                "exit /b %ERRORLEVEL%\r\n"
            )
        )
    else:
        wrapper = artifacts_dir / "fake_browser.sh"
        # 解释器路径可能带空格，用引号包住；SCRIPT 由 shell 原样展开。
        wrapper.write_text(
            interpreter + f'exec "{exe}" "{script}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return wrapper


# ---------- find_browser ----------


def test_find_browser_uses_explicit_path(artifacts_dir):
    exe = make_fake_exe(artifacts_dir, "mybrowser")
    info = find_browser(exe)
    assert info.path == exe
    assert "mybrowser" in info.name


def test_find_browser_rejects_missing_path(artifacts_dir):
    with pytest.raises(PdfError, match="不存在"):
        find_browser(artifacts_dir / "没有这个.exe")


def test_find_browser_reports_when_none_installed(monkeypatch):
    import xdao.exporters.pdf as pdf_module

    monkeypatch.setattr(pdf_module, "BROWSER_CANDIDATES", ())
    with pytest.raises(PdfError, match="Chrome 或 Edge"):
        find_browser()


def test_find_browser_prefers_first_candidate(monkeypatch, artifacts_dir):
    import xdao.exporters.pdf as pdf_module

    first = make_fake_exe(artifacts_dir, "chrome")
    second = make_fake_exe(artifacts_dir, "msedge")
    monkeypatch.setattr(pdf_module, "BROWSER_CANDIDATES", (str(first), str(second)))
    info = find_browser()
    assert info.path == first
    assert info.name == "Chrome"


def test_fake_browser_is_actually_executable(artifacts_dir):
    """守住这次 CI 抓到的坑：造出来的假浏览器必须真能被执行。"""
    browser = make_fake_browser(artifacts_dir)
    assert browser.exists()
    completed = subprocess.run(
        [str(browser), "--print-to-pdf=" + str(artifacts_dir / "probe.pdf")],
        capture_output=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
    assert (artifacts_dir / "flags.txt").exists()


def test_fake_browser_batch_file_is_written_in_the_cmd_code_page(artifacts_dir):
    """批处理要按 cmd.exe 的代码页写、CRLF 只能有一个 CR（2026-10-23 的坑）。

    不用 skipif —— 仓库的「不许意外跳过」闸会把带条件的整条用例判红（CI 2026-10-23
    实测）：非 Windows 上就只钉「字节里的 CRLF 没被翻成双 CR」，代码页那段跳过不看。
    """
    batch = make_fake_browser(artifacts_dir, is_windows=True)
    raw = batch.read_bytes()
    assert b"\r\r" not in raw, "CRLF 被 write_text 又翻了一遍，cmd 会读到空行"
    assert raw.count(b"\r\n") == 3
    if IS_WINDOWS:
        # 本机仓库路径带中文：按「当前控制台代码页」解不开就说明编码选错了
        codec = "utf-8" if _console_code_page() == 65001 else "mbcs"
        assert str(artifacts_dir) in raw.decode(codec)
    # POSIX 包装脚本由 tools/posix_check.py 覆盖，这里只管 Windows 的批处理。


# ---------- render_html_to_pdf ----------


def test_render_writes_pdf_and_passes_expected_flags(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir)
    target = out_dir / "结果.pdf"

    messages: list[str] = []
    result = render_html_to_pdf(
        "<html><body>你好</body></html>",
        target,
        browser_path=browser,
        progress=messages.append,
    )

    assert result == target
    assert target.read_bytes().startswith(b"%PDF")

    # 校验传给了浏览器的参数
    args_file = browser.parent / "flags.txt"
    flags = args_file.read_text(encoding="utf-8")
    assert "--headless=new" in flags
    assert "--print-to-pdf-no-header" in flags
    assert "--user-data-dir=" in flags
    assert "--print-to-pdf=" in flags
    assert "source.html" in flags
    # 临时文件必须用 ASCII 名，避免浏览器处理中文路径出问题
    assert "结果" not in flags
    assert any("渲染" in m for m in messages)
    assert any("完成" in m for m in messages)


def test_render_passes_no_sandbox_when_frozen(out_dir, artifacts_dir, monkeypatch):
    """打包版渲染 PDF 时必须带上 ``--no-sandbox``。

    冻结进程里不带这个开关，浏览器会在读参数阶段就被系统中断
    （退出码 ``2147483651``），一个字节的 PDF 都出不来 ——
    2026-10-01 在冻结探针上实测过（见 ``xdao/browser_flags.py`` 的排除表）。
    这里守的是「命令行渲染这条路确实接上了开关」。
    """
    import xdao.exporters.pdf as pdf_module
    from xdao import browser_flags

    browser = make_fake_browser(artifacts_dir)
    monkeypatch.setattr(browser_flags, "is_frozen", lambda: True)
    monkeypatch.setattr(pdf_module, "browser_flags", browser_flags)

    render_html_to_pdf("<html></html>", out_dir / "冻结.pdf", browser_path=browser)

    flags = (browser.parent / "flags.txt").read_text(encoding="utf-8")
    assert "--no-sandbox" in flags
    # 开关得是这次现算出来的，不能是靠别处塞进来的。
    assert browser_flags.FROZEN_EXTRA_FLAGS == ("--no-sandbox",)
    # 开关必须排在本地文件地址之前，否则会被浏览器当成网址。
    assert flags.index("--no-sandbox") < flags.index("source.html")


def test_render_keeps_the_sandbox_in_source_runs(out_dir, artifacts_dir, monkeypatch):
    """源码运行（``python main.py``）不该出现 ``--no-sandbox``。"""
    from xdao import browser_flags

    browser = make_fake_browser(artifacts_dir)
    monkeypatch.setattr(browser_flags, "is_frozen", lambda: False)

    render_html_to_pdf("<html></html>", out_dir / "源码.pdf", browser_path=browser)

    flags = (browser.parent / "flags.txt").read_text(encoding="utf-8")
    assert "--no-sandbox" not in flags


def test_render_works_in_chinese_directory(out_dir, artifacts_dir):
    """导出目录与文件名都含中文时，临时文件名仍应是 ASCII，且结果落到正确位置。"""
    chinese_dir = out_dir / "中文目录"
    chinese_dir.mkdir(parents=True, exist_ok=True)
    browser = make_fake_browser(artifacts_dir)
    target = chinese_dir / "中文文件名.pdf"

    render_html_to_pdf("<html></html>", target, browser_path=browser)

    flags = (browser.parent / "flags.txt").read_text(encoding="utf-8")
    # 交给浏览器的临时文件名必须是 ASCII（路径可能含中文，那是导出目录本身）
    assert "source.html" in flags
    assert "output.pdf" in flags
    assert "中文文件名.pdf" not in flags
    # 最终文件用中文名落到用户指定的位置
    assert target.exists()
    assert target.read_bytes().startswith(b"%PDF")


def test_render_reports_missing_output(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir, write_pdf=False)
    with pytest.raises(PdfError, match="没有生成 PDF"):
        render_html_to_pdf("<html></html>", out_dir / "x.pdf", browser_path=browser)


def test_render_rejects_non_pdf_output(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir, content=b"<html>error page</html>")
    with pytest.raises(PdfError, match="不是有效的 PDF"):
        render_html_to_pdf("<html></html>", out_dir / "x.pdf", browser_path=browser)


@pytest.mark.parametrize(
    ("content", "returncode", "message"),
    [
        (PDF_BYTES, 7, "退出码 7"),
        (TRUNCATED_PDF, 0, "不完整"),
        (PDF_BYTES + b"1 0 obj\n", 0, "不完整"),
        (TRUNCATED_PDF + b"stream%%EOF", 0, "不完整"),
    ],
)
def test_render_preserves_old_pdf_on_browser_failure(
    out_dir, artifacts_dir, content, returncode, message
):
    browser = make_fake_browser(artifacts_dir, content=content, returncode=returncode)
    target = out_dir / "原件.pdf"
    target.write_bytes(b"old pdf")
    messages = []
    with pytest.raises(PdfError, match=message):
        render_html_to_pdf("<html></html>", target, browser_path=browser, progress=messages.append)
    assert target.read_bytes() == b"old pdf"
    assert not any("PDF 完成" in message for message in messages)
    assert not list(out_dir.glob(".xdao-pdf-*"))


def test_render_cancellation_at_browser_exit_skips_fallback(out_dir, artifacts_dir, monkeypatch):
    browser = make_fake_browser(artifacts_dir, returncode=7)
    stop = threading.Event()
    builder = PdfBuilder(FakeClient(), browser_path=str(browser), stop=stop)
    thread = sample_thread()
    target = builder.target_path(thread, out_dir)
    target.write_bytes(b"old pdf")
    communicate = subprocess.Popen.communicate

    def cancel_on_exit(process, *args, **kwargs):
        result = communicate(process, *args, **kwargs)
        stop.set()
        return result

    monkeypatch.setattr(subprocess.Popen, "communicate", cancel_on_exit)
    with pytest.raises(ExportCancelled):
        builder.save(thread, output_dir=out_dir)
    assert target.read_bytes() == b"old pdf"
    assert list(out_dir.iterdir()) == [target]


class _HangingBrowser:
    """假 Popen：没被 kill 之前永远不结束（拿来试超时与取消）。"""

    def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        self.returncode = None
        self.killed = False

    def communicate(self, timeout=None):
        if self.killed:
            self.returncode = -9
            return "", ""
        if timeout is not None:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        self.returncode = 0
        return "", ""

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True


def test_render_reports_timeout(out_dir, artifacts_dir, monkeypatch):
    browser = make_fake_browser(artifacts_dir)
    processes: list[_HangingBrowser] = []

    def fake_popen(*args, **kwargs):
        process = _HangingBrowser()
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    with pytest.raises(PdfError, match="超时"):
        render_html_to_pdf("<html></html>", out_dir / "x.pdf", browser_path=browser, timeout=0)
    # 超时之后必须把那个还挂着的浏览器进程收掉，别留在后台。
    assert processes and processes[0].killed


def test_render_can_be_cancelled_mid_way(out_dir, artifacts_dir, monkeypatch):
    """命令行渲染期间点「取消导出」要真的收手，而不是干等到超时（v0.17.0）。

    以前这里用 ``subprocess.run(timeout=…)``：一口气阻塞实际，用户点了取消也得等
    浏览器把长串渲完。现在改成轮询 ``Popen``，每 0.2 秒看一眼停止位。
    """
    browser = make_fake_browser(artifacts_dir)
    stop = threading.Event()
    processes: list[_HangingBrowser] = []

    def fake_popen(*args, **kwargs):
        process = _HangingBrowser()
        processes.append(process)
        # 浏览器已经在渲染了，用户这时点了「取消导出」。
        stop.set()
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    with pytest.raises(ExportCancelled):
        render_html_to_pdf(
            "<html></html>", out_dir / "x.pdf", browser_path=browser, timeout=30, stop=stop
        )
    assert processes and processes[0].killed


def test_render_cleans_up_temp_dir(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir)
    render_html_to_pdf("<html></html>", out_dir / "x.pdf", browser_path=browser)
    leftovers = [p for p in out_dir.iterdir() if p.name.startswith(".xdao-pdf-")]
    assert leftovers == []


def test_render_overwrites_existing_pdf(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir)
    target = out_dir / "same.pdf"
    target.write_bytes(b"old content")
    render_html_to_pdf("<html></html>", target, browser_path=browser)
    assert target.read_bytes().startswith(b"%PDF")


# ---------- PdfBuilder ----------


def test_builder_save_uses_template_and_embeds_images(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir)
    builder = PdfBuilder(
        FakeClient(), filename_template="[{id}] {title}", browser_path=str(browser)
    )
    path = builder.save(sample_thread("标/题"), "all", out_dir)

    assert path.name == "[1001] 标_题.pdf"
    assert path.read_bytes().startswith(b"%PDF")

    # 交给浏览器的 HTML 里图片应当是内嵌的；临时目录已被清理，
    # 改从参数文件确认调用发生过
    assert (browser.parent / "flags.txt").exists()


def test_builder_output_name_without_template(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir)
    builder = PdfBuilder(FakeClient(), browser_path=str(browser))
    assert builder.output_name(sample_thread("我的标题")) == "我的标题"


def test_builder_checks_directory_writable(out_dir, monkeypatch):
    from xdao.exporters import OutputDirNotWritable

    builder = PdfBuilder(FakeClient(), browser_path="不存在的浏览器.exe")
    monkeypatch.setattr(
        "xdao.exporters.pdf.ensure_writable",
        lambda *a, **k: (_ for _ in ()).throw(OutputDirNotWritable("目录不可写（测试）")),
    )
    with pytest.raises(OutputDirNotWritable):
        builder.save(sample_thread(), "all", out_dir)


def test_create_exporter_supports_pdf(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir)
    exporter = create_exporter(
        "pdf", FakeClient(), filename_template="{id}", browser_path=str(browser)
    )
    path = exporter.save(sample_thread(), "all", out_dir)
    assert path.suffix == ".pdf"
    assert path.name == "1001.pdf"


def test_registry_pdf_entry_exists():
    assert "pdf" in EXPORTERS
    assert EXPORTERS["pdf"][2] is PdfBuilder


# ---------- 浏览器启不来时的降级 ----------


def test_save_falls_back_to_html_when_browser_fails(out_dir, monkeypatch):
    """浏览器起不来时（路径写错、装了安全软件、机器上其实没装）不能让用户什么都拿不到。

    改存 HTML，并说明怎么自己打印成 PDF。打包版当年的 STATUS_BREAKPOINT
    已经在 v0.10.0 修掉（见 ``browser_flags``），但这条兜底仍然要留着。
    """
    builder = PdfBuilder(FakeClient(), browser_path="C:/不存在.exe")

    with pytest.raises(PdfError):
        # 先确认不允许降级时确实会抛错
        PdfBuilder(FakeClient(), browser_path="C:/不存在.exe", fallback_html=False).save(
            sample_thread("降级测试"), "all", out_dir
        )

    path = builder.save(sample_thread("降级测试"), "all", out_dir)
    assert path.suffix == ".html"
    assert path.exists()
    assert path.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    assert "降级测试.html" in builder.fallback_note
    assert "Ctrl+P" in builder.fallback_note


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("browser_options", [{"write_pdf": False}, {"content": TRUNCATED_PDF}, {"returncode": 7}])
def test_fallback_reuses_rendered_html_even_when_images_disappear(
    out_dir, artifacts_dir, merged, browser_options
):
    class OnceClient(FakeClient):
        def download_image(self, url):
            if url in self.downloaded:
                self.fail_urls.add(url)
            return super().download_image(url)

    browser = make_fake_browser(artifacts_dir, **browser_options)
    client = OnceClient()
    builder = PdfBuilder(client, browser_path=str(browser))
    thread = sample_thread()
    pdf = builder.merged_path([thread, thread], out_dir) if merged else builder.target_path(thread, out_dir)
    pdf.write_bytes(b"old pdf")
    if merged:
        path = builder.save_many([thread, thread], output_dir=out_dir)
    else:
        path = builder.save(thread, output_dir=out_dir)
    assert pdf.read_bytes() == b"old pdf"
    assert path == pdf.with_suffix(".html")
    assert len(client.downloaded) == 2
    assert path.read_bytes().count(b"data:image/jpeg;base64,") == (4 if merged else 2)
    assert not builder._html.missing_images
    assert not list(out_dir.glob(".xdao-pdf-*"))
    assert not list(out_dir.glob("*.part"))


@pytest.mark.parametrize("interrupted", [False, True])
def test_cross_device_pdf_replaces_only_after_copy(tmp_path, monkeypatch, interrupted):
    import errno
    import os
    import shutil

    from xdao.exporters.pdf import _check_and_move

    target = tmp_path / "rendered.pdf"
    target.write_bytes(PDF_BYTES)
    output = tmp_path / "old.pdf"
    output.write_bytes(b"%PDF-old")
    replace = os.replace

    def cross_device(src, dst):
        if src == target:
            raise OSError(errno.EXDEV, "different volume")
        replace(src, dst)

    def fail_copy(src, dst):
        dst.write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", cross_device)
    if interrupted:
        monkeypatch.setattr(shutil, "copyfile", fail_copy)
        with pytest.raises(OSError, match="disk full"):
            _check_and_move(target, output)
        assert output.read_bytes() == b"%PDF-old"
    else:
        _check_and_move(target, output)
        assert output.read_bytes() == PDF_BYTES
    assert not list(tmp_path.glob("*.part"))


def test_failed_pdf_does_not_replace_html_when_fallback_is_off(out_dir, artifacts_dir):
    browser = make_fake_browser(artifacts_dir, write_pdf=False)
    builder = PdfBuilder(FakeClient(), browser_path=str(browser), fallback_html=False)
    thread = sample_thread()
    old = builder.target_path(thread, out_dir).with_suffix(".html")
    old.write_bytes(b"previous")
    with pytest.raises(PdfError):
        builder.save(thread, output_dir=out_dir)
    assert old.read_bytes() == b"previous"
    assert not list(out_dir.glob(".xdao-pdf-*"))


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("started", [False, True])
def test_skip_existing_also_protects_pdf_fallback_html(out_dir, artifacts_dir, merged, started):
    from xdao.export_report import take_missing_images

    browser = str(make_fake_browser(artifacts_dir, write_pdf=False)) if started else "C:/不存在.exe"
    client = FakeClient()
    builder = PdfBuilder(client, browser_path=browser, skip_existing=True)
    thread = sample_thread("保留原件")
    threads = [thread, thread]
    pdf = builder.merged_path(threads, out_dir) if merged else builder.target_path(thread, out_dir)
    old = pdf.with_suffix(".html")
    old.write_bytes(b"original")
    stamp = old.stat().st_mtime_ns
    save = (lambda: builder.save_many(threads, output_dir=out_dir)) if merged else (
        lambda: builder.save(thread, output_dir=out_dir)
    )
    assert save() == old
    assert old.read_bytes() == b"original" and old.stat().st_mtime_ns == stamp
    assert builder.last_skipped and "跳过" in builder.fallback_note and "已改存" not in builder.fallback_note
    assert take_missing_images(builder) == ()
    if not started:
        assert not client.downloaded
    assert not list(out_dir.glob(".xdao-pdf-*"))
    old.write_bytes(b"")
    assert save() == old and old.read_bytes().startswith(b"<!DOCTYPE html>")
    assert not builder.last_skipped and "已改存" in builder.fallback_note
    pdf.write_bytes(b"%PDF-current")
    assert save() == pdf and builder.last_skipped and not builder.fallback_note


def test_existing_html_does_not_prevent_pdf_render(out_dir, artifacts_dir):
    builder = PdfBuilder(FakeClient(), browser_path=str(make_fake_browser(artifacts_dir)), skip_existing=True)
    thread = sample_thread("保留同名网页")
    old = builder.target_path(thread, out_dir).with_suffix(".html")
    old.write_bytes(b"original")
    path = builder.save(thread, output_dir=out_dir)
    assert path.read_bytes().startswith(b"%PDF") and old.read_bytes() == b"original"
    assert not builder.last_skipped and not builder.fallback_note


def test_fallback_reports_via_progress(out_dir):
    messages: list[str] = []
    builder = PdfBuilder(
        FakeClient(), progress=messages.append, browser_path="C:/不存在.exe"
    )
    builder.save(sample_thread(), "all", out_dir)
    assert any("改为保存 HTML" in m for m in messages)


def test_browser_launch_failure_hint_mentions_breakpoint():
    from xdao.exporters.pdf import browser_launch_failure_hint

    hint = browser_launch_failure_hint(0x80000003)
    assert "STATUS_BREAKPOINT" in hint
    assert "HTML" in hint


def test_browser_launch_failure_hint_for_other_codes():
    from xdao.exporters.pdf import browser_launch_failure_hint

    assert "STATUS_BREAKPOINT" not in browser_launch_failure_hint(1)


def test_is_frozen_reflects_interpreter(monkeypatch):
    import sys

    import xdao.exporters.pdf as pdf_module

    # 判据在 browser_flags 里，读的就是这个全局 sys：直接改源头上那个属性。
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert pdf_module.is_frozen() is False
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert pdf_module.is_frozen() is True


# ---------- 渲染路径路由（纸张/边距只走 CDP） ----------


def test_default_options_go_through_the_command_line(out_dir, artifacts_dir, monkeypatch):
    """全默认（跟随网页样式）必须还是走命令行，输出与老版本一致。"""
    import xdao.exporters.pdf as pdf_module
    from xdao.pdf_opts import PdfOptions

    calls: list[str] = []
    monkeypatch.setattr(
        pdf_module, "print_html_to_pdf", lambda *a, **k: calls.append("cdp") or a[1]
    )
    browser = make_fake_browser(artifacts_dir)
    target = out_dir / "默认.pdf"

    pdf_module.render_html_to_pdf(
        "<html><body>你好</body></html>",
        target,
        browser_path=browser,
        options=PdfOptions(),
    )

    assert calls == []
    assert (browser.parent / "flags.txt").exists(), "命令行没被调用"


def test_custom_options_go_through_cdp(out_dir, artifacts_dir, monkeypatch):
    """改过纸张时不能再走命令行：命令行没有纸张开关。"""
    import xdao.exporters.pdf as pdf_module
    from xdao.pdf_opts import PdfOptions

    seen: list[object] = []

    def fake_cdp(html, output_pdf, **kwargs):
        seen.append(kwargs.get("options"))
        return Path(output_pdf)

    monkeypatch.setattr(pdf_module, "print_html_to_pdf", fake_cdp)
    target = out_dir / "a3.pdf"
    options = PdfOptions(paper="a3")

    result = pdf_module.render_html_to_pdf(
        "<html></html>", target, browser_path="C:/随便.exe", options=options
    )

    assert result == target
    assert seen == [options]


@pytest.mark.parametrize("params", [{"page_ranges": "1-3"}, {"background": False}])
def test_non_layout_options_also_go_through_cdp(out_dir, monkeypatch, params):
    """仅指定页码或关闭背景时，仍需传入浏览器打印参数。"""
    import xdao.exporters.pdf as pdf_module
    from xdao.pdf_opts import PdfOptions

    seen: list[object] = []

    def fake_cdp(html, output_pdf, **kwargs):
        seen.append(kwargs.get("options"))
        return Path(output_pdf)

    monkeypatch.setattr(pdf_module, "print_html_to_pdf", fake_cdp)
    pdf_module.render_html_to_pdf(
        "<html></html>",
        out_dir / "页码.pdf",
        browser_path="C:/随便.exe",
        options=PdfOptions(**params),
    )

    assert seen == [PdfOptions(**params)]


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("params", [{"margin": "none"}, {"margin": "wide"}, {"margin_mm": 34}])
def test_pdf_template_leaves_explicit_margins_to_the_browser(merged, params):
    from xdao.pdf_opts import PdfOptions

    template = PdfBuilder(FakeClient(), pdf_options=PdfOptions(**params))._html
    doc = template.build_many([sample_thread()]) if merged else template.build(sample_thread())
    assert "@page" not in doc
    assert "print-color-adjust: exact" in doc


def test_pdf_without_background_keeps_badges_readable():
    from xdao.pdf_opts import PdfOptions

    template = PdfBuilder(FakeClient(), pdf_options=PdfOptions(background=False))._html
    style = template.build(sample_thread()).split("@media print")[1].split("</style>")[0]
    assert "print-color-adjust: economy" in style
    assert ".badge-po, .badge-admin, .badge-sage { color: var(--text)" in style
    assert "@page { margin: 16mm; }" in style


def test_default_html_and_pdf_keep_the_same_print_style():
    from xdao.exporters.html import HtmlBuilder
    from xdao.pdf_opts import PdfOptions

    template = PdfBuilder(FakeClient(), pdf_options=PdfOptions())._html
    for builder in (HtmlBuilder(FakeClient()), template):
        style = builder.build(sample_thread()).split("@media print")[1].split("</style>")[0]
        assert "@page { margin: 16mm; }" in style
        assert "print-color-adjust: exact" in style


def test_builder_passes_pdf_options_to_the_renderer(monkeypatch):
    """渲染器应收到界面传给 PdfBuilder 的选项。"""
    import xdao.exporters.pdf as pdf_module
    from xdao.pdf_opts import PdfOptions

    seen: list[object] = []

    def fake_render(html, output_pdf, **kwargs):
        seen.append(kwargs.get("options"))
        return Path(output_pdf)

    monkeypatch.setattr(pdf_module, "render_html_to_pdf", fake_render)
    options = PdfOptions(paper="a4", margin="narrow", scale=1.2)
    builder = PdfBuilder(FakeClient(), browser_path="C:/随便.exe", pdf_options=options)
    builder.render_pdf("<html></html>", Path("."), Path("out.pdf"))

    assert seen == [options]


def test_builder_without_options_still_renders(monkeypatch):
    import xdao.exporters.pdf as pdf_module

    seen: list[object] = []

    def fake_render(html, output_pdf, **kwargs):
        seen.append(kwargs.get("options"))
        return Path(output_pdf)

    monkeypatch.setattr(pdf_module, "render_html_to_pdf", fake_render)
    builder = PdfBuilder(FakeClient(), browser_path="C:/随便.exe")
    builder.render_pdf("<html></html>", Path("."), Path("out.pdf"))

    assert seen == [None]


def test_cdp_params_drop_css_page_size_when_paper_is_explicit():
    """显式纸张时绝不能带 preferCSSPageSize —— 带了纸张就白选了。

    运行环境实测：两者同时出现时浏览器改以页面 CSS 的 ``@page size`` 为准
    （用户选 A3 出 A4），而且时对时错；见 ``_scratch/cmp_pdf_paths.py``。
    """
    from xdao.exporters.pdf import _cdp_params
    from xdao.pdf_opts import PdfOptions

    params = _cdp_params(PdfOptions(paper="a3"))
    assert "preferCSSPageSize" not in params
    assert params["paperWidth"] == 11.69
    assert params["paperHeight"] == 16.54

    # 跟随网页样式时才让页面自己决定纸张。
    assert _cdp_params(PdfOptions())["preferCSSPageSize"] is True

    # 边距也交给页面时不影响这个判断。
    landscape = _cdp_params(PdfOptions(paper="a3", orientation="landscape"))
    assert "preferCSSPageSize" not in landscape
    assert landscape["paperWidth"] == 16.54


# ---------- CDP 结果的解码 ----------

def test_decode_pdf_data_accepts_base64_pdf():
    import base64

    from xdao.exporters.pdf import _decode_pdf_data

    raw = b"%PDF-1.4 hello"
    assert _decode_pdf_data({"data": base64.b64encode(raw).decode("ascii")}) == raw


@pytest.mark.parametrize(
    ("result", "match"),
    [
        ({}, "空的"),
        (None, "空的"),
        # 非法 base64：必须报「解不开」。默认的 b64decode 会静默丢掉非法字符，
        # 那样会变成「结果是空的」，看不出真正的原因。
        ({"data": "这不是 base64"}, "解不开"),
        # 合法 base64 但不是 PDF（b"hello"）。
        ({"data": "aGVsbG8="}, "不是有效"),
    ],
)
def test_decode_pdf_data_rejects_bad_payloads(result, match):
    from xdao.exporters.pdf import _decode_pdf_data

    with pytest.raises(PdfError, match=match):
        _decode_pdf_data(result)


def test_check_and_move_rejects_empty_file(out_dir):
    from xdao.exporters.pdf import _check_and_move

    target = out_dir / "空.pdf"
    target.write_bytes(b"")
    with pytest.raises(PdfError, match="空"):
        _check_and_move(target, out_dir / "结果.pdf")


def test_check_and_move_rejects_non_pdf(out_dir):
    from xdao.exporters.pdf import _check_and_move

    target = out_dir / "假.pdf"
    target.write_bytes(b"<html>not a pdf</html>")
    with pytest.raises(PdfError, match="不是有效"):
        _check_and_move(target, out_dir / "结果.pdf")


@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n", b" \t\r\n"])
def test_check_and_move_accepts_pdf_line_endings(out_dir, ending):
    from xdao.exporters.pdf import _check_and_move

    target = out_dir / "临时.pdf"
    data = PDF_BYTES.rstrip().replace(b"\n", b"\r\n") + ending
    target.write_bytes(data)
    output = out_dir / "结果.pdf"
    _check_and_move(target, output)
    assert output.read_bytes() == data


# 自定义打印选项的加载、超时和取消

class _FakeLoginBrowserForBudget:
    """记录浏览器的启动超时和窗口选项。"""

    def __init__(self) -> None:
        self.granted: list[float] = []
        self.headless: list[bool] = []
        self.attach_live: list[bool] = []
        self.browser_ws_url = "ws://fake"

    def __call__(self, info, profile, *, timeout, start_url=None, headless=False, attach_live=True):
        self.granted.append(timeout)
        self.headless.append(headless)
        self.attach_live.append(attach_live)
        self._profile = profile
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeSessionForBudget:
    """模拟文档加载过程，分别记录连接和打印超时。"""

    def __init__(self) -> None:
        self.granted: list[float] = []
        self.call_granted: list[float] = []
        self.pdf_bytes = PDF_BYTES
        self.states: list[bool | Exception] = [True]
        self.probes: list[str] = []

    def __call__(self, ws_url, *, timeout, site_urls=None):
        self.granted.append(timeout)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def connect(self) -> None:
        pass

    def call(self, method: str, params=None, *, timeout=None):
        import base64

        if method == "Runtime.evaluate":
            self.probes.append(params["expression"])
            state = self.states.pop(0)
            if isinstance(state, Exception):
                raise state
            return {"result": {"value": state}}
        assert method == "Page.printToPDF"
        self.call_granted.append(timeout)
        return {"data": base64.b64encode(self.pdf_bytes).decode("ascii")}


class _FakeClock:
    """按给定顺序返回单调时钟读数。"""

    def __init__(self, readings: list[float]) -> None:
        self._readings = readings
        self._index = 0

    def monotonic(self) -> float:
        index = min(self._index, len(self._readings) - 1)
        self._index += 1
        return self._readings[index]

    def sleep(self, seconds: float) -> None:
        """测试由预设读数推进。"""


def _prepare_budget_fakes(monkeypatch, readings: list[float]):
    """把 ``print_html_to_pdf`` 依赖的浏览器、会话、时钟全换成替身。"""
    import xdao.browser_login as browser_login
    import xdao.exporters.pdf as pdf_module

    info = type("假浏览器信息", (), {"name": "假浏览器", "path": "C:/假浏览器.exe"})()
    monkeypatch.setattr(pdf_module, "find_browser", lambda path=None: info)
    monkeypatch.setattr(browser_login, "find_browser", lambda explicit=None: info)
    login_browser = _FakeLoginBrowserForBudget()
    session = _FakeSessionForBudget()
    monkeypatch.setattr(browser_login, "LoginBrowser", login_browser)
    monkeypatch.setattr(pdf_module, "CDPSession", session)
    monkeypatch.setattr(pdf_module, "time", _FakeClock(readings))
    return login_browser, session


def test_pdf_handles_relative_temp_directories(out_dir, monkeypatch):
    """Python 3.10 和 3.11 在 dir 为相对路径时也会返回相对路径。"""
    import xdao.exporters.pdf as pdf_module

    _prepare_budget_fakes(monkeypatch, [0.0])
    monkeypatch.chdir(out_dir)
    create = pdf_module.tempfile.mkdtemp

    def relative_directory(*, dir, prefix):
        return os.path.relpath(create(dir=dir, prefix=prefix))

    monkeypatch.setattr(pdf_module.tempfile, "mkdtemp", relative_directory)
    target = Path("串存档") / "成品.pdf"
    pdf_module.print_html_to_pdf("<p>正文</p>", target)
    assert target.read_bytes() == PDF_BYTES
    assert not list(target.parent.glob(".xdao-pdf-*"))


def test_cdp_waits_for_the_export_document_before_printing(out_dir, monkeypatch):
    from xdao.cdp import CdpError
    from xdao.exporters.pdf import print_html_to_pdf

    _, session = _prepare_budget_fakes(monkeypatch, [0.0])
    session.states = [False, CdpError("页面切换"), False, True]
    target = out_dir / "含空格 # 中文 %" / "结果.pdf"
    print_html_to_pdf("<p>正文</p>", target)

    assert len(session.probes) == 4
    assert all("source.html" in expr and "document.documentURI" in expr for expr in session.probes)
    assert all("document.readyState" in expr for expr in session.probes)
    assert len(session.call_granted) == 1
    assert target.read_bytes() == PDF_BYTES


def test_cdp_unready_document_never_replaces_an_existing_pdf(out_dir, monkeypatch):
    from xdao.exporters.pdf import print_html_to_pdf

    _, session = _prepare_budget_fakes(monkeypatch, [0.0] * 7 + [31.0])
    session.states = [False] * 5
    target = out_dir / "旧成品.pdf"
    target.write_bytes(b"original")
    with pytest.raises(PdfError, match="加载.*超时"):
        print_html_to_pdf("<p>正文</p>", target)
    assert session.probes and not session.call_granted
    assert target.read_bytes() == b"original"
    assert not list(out_dir.glob(".xdao-pdf-*"))


def test_cdp_cancellation_while_waiting_skips_print_and_fallback(out_dir, monkeypatch):
    import xdao.exporters.pdf as pdf_module

    _, session = _prepare_budget_fakes(monkeypatch, [0.0])
    session.states = [False, True]
    stop = threading.Event()
    monkeypatch.setattr(pdf_module.time, "sleep", lambda seconds: stop.set())
    builder = PdfBuilder(FakeClient(), stop=stop, pdf_options=pdf_module.PdfOptions(paper="a4"))
    with pytest.raises(ExportCancelled):
        builder.save(sample_thread(), output_dir=out_dir)
    assert len(session.probes) == 1 and not session.call_granted
    assert not list(out_dir.iterdir())


def test_cdp_render_rejects_truncated_pdf(out_dir, monkeypatch):
    from xdao.exporters.pdf import print_html_to_pdf

    _, session = _prepare_budget_fakes(monkeypatch, [0.0])
    session.pdf_bytes = TRUNCATED_PDF
    target = out_dir / "自定义纸张.pdf"
    target.write_bytes(b"old pdf")
    with pytest.raises(PdfError, match="不完整"):
        print_html_to_pdf("<html></html>", target)
    assert target.read_bytes() == b"old pdf"
    assert not list(out_dir.glob(".xdao-pdf-*"))


def test_cdp_render_grants_each_phase_from_one_budget(out_dir, monkeypatch):
    """启动、连接、加载和打印共用同一个超时期限。"""
    from xdao.exporters.pdf import print_html_to_pdf

    login_browser, session = _prepare_budget_fakes(monkeypatch, [0.0, 880.0, 885.0, 890.0, 895.0])
    target = out_dir / "预算.pdf"

    print_html_to_pdf("<html></html>", target, timeout=900)

    assert login_browser.granted == [pytest.approx(20.0)]
    assert login_browser.headless == [True], "PDF 渲染应使用无头浏览器"
    assert login_browser.attach_live == [False], "PDF 渲染应使用独立浏览器"
    assert session.granted == [pytest.approx(15.0)]
    assert session.call_granted == [pytest.approx(5.0)]
    assert target.read_bytes().startswith(b"%PDF")


def test_cdp_render_stops_as_soon_as_the_budget_runs_out(out_dir, monkeypatch):
    """到期后不再启动浏览器。"""
    from xdao.exporters.pdf import print_html_to_pdf

    login_browser, _ = _prepare_budget_fakes(monkeypatch, [0.0, 901.0])
    target = out_dir / "超时.pdf"

    with pytest.raises(PdfError, match="超时"):
        print_html_to_pdf("<html></html>", target, timeout=900)

    assert login_browser.granted == []


def test_cdp_render_caps_the_wait_for_load_at_thirty_seconds(out_dir, monkeypatch):
    """加载时限取剩余时间和 30 秒中的较小值。"""
    import xdao.exporters.pdf as pdf_module
    from xdao.exporters.pdf import print_html_to_pdf

    seen: list[float] = []
    real_wait = pdf_module._wait_for_load

    def fake_wait(session, timeout, source_url, stop):
        seen.append(timeout)
        real_wait(session, timeout, source_url, stop)

    monkeypatch.setattr(pdf_module, "_wait_for_load", fake_wait)
    _prepare_budget_fakes(monkeypatch, [0.0, 800.0, 800.0, 860.0, 860.0])

    print_html_to_pdf("<html></html>", out_dir / "等加载.pdf", timeout=900)

    assert seen == [pytest.approx(30.0)]

# ---------- 书签目录（v0.21.17） ----------


def test_render_asks_the_browser_to_build_a_document_outline(out_dir, artifacts_dir):
    """命令行路径必须带 --generate-pdf-document-outline。

    没有它，合并导出的 PDF 只有一叠页，翻起来找不到是哪个串；
    这个开关由浏览器按页面里的 h1/h2 自动生成 /Outlines。
    """
    browser = make_fake_browser(artifacts_dir)
    target = out_dir / "带书签.pdf"

    render_html_to_pdf("<html><body>你好</body></html>", target, browser_path=browser)

    flags = (browser.parent / "flags.txt").read_text(encoding="utf-8")
    assert "--generate-pdf-document-outline" in flags


def test_cdp_params_ask_for_a_document_outline():
    """CDP 路径也要带 generateDocumentOutline（两条路都得有书签）。"""
    from xdao.exporters.pdf import _cdp_params
    from xdao.pdf_opts import PdfOptions

    assert _cdp_params(PdfOptions())["generateDocumentOutline"] is True
    assert _cdp_params(PdfOptions(paper="a3"))["generateDocumentOutline"] is True
    assert _cdp_params(PdfOptions(margin="none", background=False))["generateDocumentOutline"] is True


class _OutlineRejectingSession(_FakeSessionForBudget):
    """第一次打印拒绝 generateDocumentOutline，去掉它之后再成功。"""

    def __init__(self, always: bool = False) -> None:
        super().__init__()
        self.params_seen: list[dict] = []
        self.always = always

    def call(self, method: str, params=None, *, timeout=None):
        import base64

        from xdao.cdp import CdpError

        if method == "Runtime.evaluate":
            return super().call(method, params, timeout=timeout)
        self.call_granted.append(timeout)
        self.params_seen.append(dict(params or {}))
        if "generateDocumentOutline" in (params or {}) or self.always:
            raise CdpError("Invalid parameters: generateDocumentOutline")
        return {"data": base64.b64encode(self.pdf_bytes).decode("ascii")}


def _prepare_outline_fakes(monkeypatch, session):
    import xdao.browser_login as browser_login
    import xdao.exporters.pdf as pdf_module

    info = type("假浏览器信息", (), {"name": "假浏览器", "path": "C:/假浏览器.exe"})()
    monkeypatch.setattr(pdf_module, "find_browser", lambda path=None: info)
    monkeypatch.setattr(browser_login, "find_browser", lambda explicit=None: info)
    monkeypatch.setattr(browser_login, "LoginBrowser", _FakeLoginBrowserForBudget())
    monkeypatch.setattr(pdf_module, "CDPSession", session)
    return session


def test_cdp_render_retries_without_the_outline_when_the_browser_rejects_it(out_dir, monkeypatch):
    """老版本浏览器不认这个参数时：去掉它再打一次，别让整趟导出失败。"""
    from xdao.exporters.pdf import print_html_to_pdf

    session = _prepare_outline_fakes(monkeypatch, _OutlineRejectingSession())
    target = out_dir / "退让.pdf"

    print_html_to_pdf("<html></html>", target, timeout=900)

    assert target.read_bytes().startswith(b"%PDF")
    assert "generateDocumentOutline" in session.params_seen[0]
    assert "generateDocumentOutline" not in session.params_seen[-1]


def test_cdp_render_reports_a_pdf_error_when_the_retry_also_fails(out_dir, monkeypatch):
    from xdao.exporters.pdf import print_html_to_pdf

    session = _prepare_outline_fakes(monkeypatch, _OutlineRejectingSession(always=True))

    with pytest.raises(PdfError, match="没能生成 PDF"):
        print_html_to_pdf("<html></html>", out_dir / "还是失败.pdf", timeout=900)

    assert len(session.params_seen) == 2
