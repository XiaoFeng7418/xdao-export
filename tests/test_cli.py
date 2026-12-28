"""离线检查命令行参数、导出、监控和诊断结果。"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from main import build_parser, main

ARTIFACTS = Path(__file__).resolve().parent.parent / ".test-artifacts"


@pytest.fixture
def out_dir() -> Path:
    import shutil

    path = ARTIFACTS / "cli"
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture(params=[(), ("--fail-on-partial",)], ids=["default", "fail_on_partial"])
def partial_flags(request):
    return request.param


def test_parser_knows_all_formats():
    args = build_parser().parse_args(["7001"])
    assert args.format is None
    for fmt in ("html", "pdf", "txt", "markdown", "epub"):
        assert build_parser().parse_args(["7001", "-f", fmt]).format == fmt


def test_parser_pdf_options():
    args = build_parser().parse_args(
        ["7001", "-f", "pdf", "--pdf-browser", r"D:\chrome.exe", "--pdf-timeout", "120"]
    )
    assert args.pdf_browser == r"D:\chrome.exe"
    assert args.pdf_timeout == 120


def test_parser_watch_and_scope():
    args = build_parser().parse_args(["7001", "7002", "--watch", "--interval", "60", "--scope", "po"])
    assert args.threads == ["7001", "7002"]
    assert args.watch is True
    assert args.interval == 60
    assert args.scope == "po"


@pytest.mark.parametrize("raw", ["-1", "abc", "NaN", "Infinity", "-Infinity", "1e999", "1e300", str(31_536_001)])
def test_interval_rejects_invalid_or_excessive_delays(raw, capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["7001", "--watch", f"--interval={raw}"])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "--interval" in error and "秒" in error


def test_cli_merge_keeps_same_numeric_id_for_different_sites():
    from main import _merge_thread_sources

    args = SimpleNamespace(
        threads=["12345678", "https://bog.ac/t/12345678", "https://bog.ac/t/12345678/2"],
        input=None,
    )

    assert _merge_thread_sources(args) == (["12345678", "https://bog.ac/t/12345678"], [])


def test_version_flag_exits_zero(capsys):
    from xdao import __version__

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


class OfflineClient:
    """模拟 run_cli 使用的客户端接口，禁止下载图片。"""

    def __init__(self, *args, **kwargs) -> None:
        self.cdn_path = "https://image.nmb.best/"
        self.image_cache_dir = None
        self.userhash = ""

    def set_userhash(self, value: str) -> None:
        self.userhash = value

    def apply_config(self, settings) -> None:  # pragma: no cover - 保留接口
        pass

    def image_url(self, img: str, ext: str, thumb: bool = False) -> str:
        return f"{self.cdn_path}image/{img}{ext}"

    def download_image(self, url: str) -> bytes:  # pragma: no cover
        raise AssertionError("离线用例不应该下载图片")


class OfflineSettings:
    """使用内存中的测试配置替代 AppSettings。"""

    def __init__(self) -> None:
        self.userhash = "TESTHASH"
        self.output_dir = None
        self.proxy = ""
        self.timeout = 20.0
        self.retries = 2
        self.throttle = 0.08
        self.format_key = "html"
        self.scope = "all"
        self.filename_template = ""
        self.image_mode = "embed"
        self.pdf_browser = ""
        self.use_cache = False
        self.cache_dir = ""
        self.watch_interval = 300.0
        self.verify_cached = False
        self.watch_targets: list = []
        self.notify = False
        self.notify_interval = 0.0

    @classmethod
    def load(cls) -> "OfflineSettings":
        return cls()

    def save(self) -> None:
        pass

    def resolved_cache_dir(self, output_dir=None):
        return Path(output_dir or ".") / ".cache"

    def parse_hashes(self, raw=None):
        return []


def patch_offline(monkeypatch):
    """替换客户端和配置，返回导出器与缓存模块供各用例设置。"""
    import xdao.cache as cache_module
    import xdao.client as client_module
    import xdao.exporters as exporters_module
    import xdao.settings as settings_module

    monkeypatch.setattr(client_module, "XdaoClient", OfflineClient)
    monkeypatch.setattr(settings_module, "AppSettings", OfflineSettings)
    return exporters_module, cache_module


@pytest.fixture(autouse=True)
def isolate_settings(monkeypatch):
    """隔离本机配置，避免读取用户的登录信息。"""
    import xdao.settings as settings_module

    monkeypatch.setattr(settings_module, "AppSettings", OfflineSettings)
    yield


def make_fake_fetcher(thread_id: int, title: str):
    class FakeResult:
        cache_warning = ""
        reason = "测试用抓取结果"

        class meta:  # noqa: N801
            pass

        posts: list = []

    FakeResult.meta.thread_id = thread_id
    FakeResult.meta.title = title
    FakeResult.meta.po_hash = "PO"

    class FakeFetcher:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def fetch(self, *args, **kwargs):
            return FakeResult()

    return FakeFetcher


@pytest.mark.parametrize("url", ["12345678", "https://bog.ac/t/12345678"])
def test_logged_out_export_advises_login_only_for_xdao(url, out_dir, monkeypatch, capsys):
    _, cache = patch_offline(monkeypatch)
    settings = OfflineSettings()
    settings.userhash = ""
    monkeypatch.setattr(OfflineSettings, "load", lambda: settings)
    monkeypatch.setattr(cache, "CachedThreadFetcher", make_fake_fetcher(12345678, "公开串"))
    assert main([url, "-f", "txt", "-o", str(out_dir)]) == 0
    notice = capsys.readouterr().err
    if url.isdigit():
        assert "可能受限" in notice and "--cookie" in notice and "前 100 页" not in notice
    else:
        assert "未登录" not in notice


def make_recording_fetcher():
    """记录每次 fetch 的网址和参数，便于检查串号筛选结果与页数上限。"""
    from xdao.cache import parse_thread_id

    calls: list[tuple[str, dict]] = []

    class RecordingFetcher:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def fetch(self, url, **kwargs):
            calls.append((url, kwargs))
            thread_id = parse_thread_id(url) or 50000001
            return SimpleNamespace(
                meta=SimpleNamespace(thread_id=thread_id, title=f"测试串 {thread_id}", po_hash="PO"),
                posts=[],
                reason="测试用抓取结果",
                retry_note="",
                cache_warning="",
            )

    return RecordingFetcher, calls


def make_init_recording_fetcher():
    """单独记录构造参数。page_workers 在创建抓取器时传入。"""
    base, calls = make_recording_fetcher()
    inits: list[dict] = []

    class RecordingFetcher(base):
        def __init__(self, *args, **kwargs) -> None:
            inits.append(kwargs)
            super().__init__(*args, **kwargs)

    return RecordingFetcher, calls, inits


def make_writing_exporter():
    class FakeExporter:
        def save(self, thread, scope, output_dir, include_hashes=None):
            path = Path(output_dir) / "结果.html"
            path.write_text("ok", encoding="utf-8")
            return path

    return lambda *a, **k: FakeExporter()


def test_failure_reason_is_written_to_log(out_dir, monkeypatch):
    """导出失败时，日志应记录串号、失败原因和成功数量。"""
    exporters_module, cache_module = patch_offline(monkeypatch)

    def boom(*args, **kwargs):
        raise RuntimeError("模拟的导出失败原因")

    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_fake_fetcher(5001, "测试串"))
    monkeypatch.setattr(
        exporters_module, "create_exporter", lambda *a, **k: type("X", (), {"save": staticmethod(boom)})()
    )

    code = main(["5001", "-f", "html", "-o", str(out_dir)])
    assert code == 1

    log = out_dir / "xdao-export.log"
    assert log.exists(), "失败时必须写日志文件"
    text = log.read_text(encoding="utf-8")
    assert "模拟的导出失败原因" in text
    assert "5001" in text
    assert "成功 0 / 1" in text


def test_success_also_writes_log(out_dir, monkeypatch):
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_fake_fetcher(5002, "测试串"))

    written: list[Path] = []

    class FakeExporter:
        def save(self, thread, scope, output_dir, include_hashes=None):
            path = Path(output_dir) / "结果.html"
            path.write_text("ok", encoding="utf-8")
            written.append(path)
            return path

    monkeypatch.setattr(exporters_module, "create_exporter", lambda *a, **k: FakeExporter())

    code = main(["5002", "-f", "html", "-o", str(out_dir)])
    assert code == 0
    assert written and written[0].exists()
    text = (out_dir / "xdao-export.log").read_text(encoding="utf-8")
    assert "成功 1 / 1" in text
    assert "结果.html" in text


def test_invalid_output_dir_gives_clean_error(capsys):
    """目录创建失败时显示路径和错误说明，避免输出堆栈。"""
    blocker = ARTIFACTS / "cli-not-a-dir"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    if blocker.exists():
        blocker.unlink()
    blocker.write_text("我是一个文件，不是文件夹", encoding="utf-8")

    try:
        code = main(["50000001", "-f", "txt", "-o", str(blocker)])
    finally:
        blocker.unlink(missing_ok=True)

    assert code == 1
    err = capsys.readouterr().err
    assert "无法创建导出目录" in err and str(blocker) in err
    assert "Traceback" not in err


def test_output_dir_falls_back_when_the_configured_one_is_blocked(
    out_dir, tmp_path, monkeypatch, capsys
):
    """未指定 -o 且配置的导出目录不可写时，改用本地应用数据目录并提示用户。"""
    import xdao.paths as paths_module

    exporters_module, cache_module = patch_offline(monkeypatch)
    local = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("TEMP", str(tmp_path / "Temp"))

    blocked = tmp_path / "桌面" / "被拦的新建文件夹"
    blocked.mkdir(parents=True)
    # choose_writable_dir 默认通过 xdao.paths.can_write_dir 检查写入权限。
    monkeypatch.setattr(paths_module, "can_write_dir", lambda path: Path(path) != blocked)

    written: list[Path] = []

    class FakeExporter:
        def save(self, thread, scope, output_dir, include_hashes=None):
            path = Path(output_dir) / "结果.html"
            path.write_text("ok", encoding="utf-8")
            written.append(path)
            return path

    monkeypatch.setattr(exporters_module, "create_exporter", lambda *a, **k: FakeExporter())
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_fake_fetcher(5003, "测试串"))

    class BlockedSettings(OfflineSettings):
        def __init__(self) -> None:
            super().__init__()
            self.output_dir = str(blocked)

    import xdao.settings as settings_module

    monkeypatch.setattr(settings_module, "AppSettings", BlockedSettings)

    code = main(["5003", "-f", "html"])
    assert code == 0

    out = capsys.readouterr().out
    assert "受控文件夹访问" in out
    assert str(local / "xdao-export" / "导出") in out
    assert written and written[0].exists()
    assert written[0].parent == local / "xdao-export" / "导出"


def test_explicit_output_dir_is_never_silently_moved(out_dir, tmp_path, monkeypatch, capsys):
    """显式指定 -o 时，写入检查失败只提示用户，保留指定路径。"""
    import xdao.paths as paths_module

    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))

    requested = tmp_path / "用户指定的目录"
    monkeypatch.setattr(paths_module, "can_write_dir", lambda path: False)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_fake_fetcher(5004, "测试串"))

    code = main(["5004", "-f", "txt", "-o", str(requested)])

    out = capsys.readouterr().out
    assert "注意：" in out and str(requested) in out
    assert str(tmp_path / "LocalAppData") not in out
    assert code in (0, 1)  # 仅模拟写入检查失败，临时目录仍可写。
    assert (requested / "xdao-export.log").exists()


def test_unexpected_error_in_cli_is_caught(monkeypatch, capsys):
    """遇到意外异常时显示错误类型和原因，省略堆栈并返回 1。"""
    import main as main_module

    def boom(args):
        raise PermissionError("模拟的意外错误")

    monkeypatch.setattr(main_module, "run_cli", boom)
    code = main_module.main(["50000001", "-f", "txt", "-o", str(ARTIFACTS)])

    assert code == 1
    err = capsys.readouterr().err
    assert "PermissionError" in err
    assert "模拟的意外错误" in err
    assert "Traceback" not in err


def test_needs_console_only_for_command_line_usage():
    """无参数或仅有串号时无需连接控制台，命令行选项会触发连接。"""
    from main import _needs_console

    assert _needs_console([]) is False
    assert _needs_console(["50000001"]) is False
    assert _needs_console(["--version"]) is True
    assert _needs_console(["--help"]) is True
    assert _needs_console(["--selftest"]) is True
    for flag in ("--watch", "--no-notify", "--watch-import", "--watch-import-replace", "--watch-export"):
        assert _needs_console([flag]) is True
    assert _needs_console(["--cache-dir=D:\\x"]) is True
    assert _needs_console(["--until-floor=3"]) is True
    assert _needs_console(["--until-post", "7001"]) is True


def test_attach_parent_console_is_skipped_outside_frozen_build(monkeypatch):
    """源码运行时跳过父进程控制台的连接检查。"""
    import main as main_module

    monkeypatch.delattr(main_module.sys, "frozen", raising=False)
    calls: list[str] = []
    monkeypatch.setattr(main_module, "_needs_console", lambda argv=None: calls.append("asked") or True)

    main_module._attach_parent_console(["--version"])

    assert calls == []


# PDF 参数校验与导出设置
# 这里只检查传给导出器的参数，实际渲染由 tests/test_pdf_render.py 覆盖。


def capture_pdf_options(monkeypatch, thread_id: int = 5005) -> list:
    """记录传给 create_exporter 的 pdf_options，跳过实际渲染。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    seen: list = []

    class FakeExporter:
        def save(self, thread, scope, output_dir, include_hashes=None):
            path = Path(output_dir) / "结果.pdf"
            path.write_text("ok", encoding="utf-8")
            return path

    def fake_create_exporter(*args, **kwargs):
        seen.append(kwargs.get("pdf_options"))
        return FakeExporter()

    monkeypatch.setattr(exporters_module, "create_exporter", fake_create_exporter)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_fake_fetcher(thread_id, "测试串"))
    return seen


def test_parser_knows_pdf_page_options():
    args = build_parser().parse_args(
        [
            "7001",
            "-f",
            "pdf",
            "--pdf-paper",
            "a4",
            "--pdf-orientation",
            "landscape",
            "--pdf-margin",
            "narrow",
            "--pdf-margin-mm",
            "12.5",
            "--pdf-scale",
            "0.9",
            "--pdf-pages",
            "1-3,5",
        ]
    )
    assert args.pdf_paper == "a4"
    assert args.pdf_orientation == "landscape"
    assert args.pdf_margin == "narrow"
    assert args.pdf_margin_mm == "12.5"
    assert args.pdf_scale == "0.9"  # 保留原始字符串，便于后续校验时用中文提示错误。
    assert args.pdf_pages == "1-3,5"


def test_parser_pdf_options_are_none_when_not_given():
    """用 None 区分未指定的选项和显式传入的 default。"""
    args = build_parser().parse_args(["7001"])
    for name in ("pdf_paper", "pdf_orientation", "pdf_margin", "pdf_margin_mm", "pdf_scale", "pdf_pages"):
        assert getattr(args, name) is None
    assert args.pdf_no_background is False


def test_pdf_help_text_comes_from_pdf_opts():
    """帮助文本列出 PDF 选项，并使用 pdf_opts 中的中文纸张标签。"""
    import main as main_module
    from xdao import pdf_opts

    help_text = main_module._pdf_value_help("PAPER_LABELS")
    assert pdf_opts.PAPER_LABELS["a4"] in help_text
    assert "跟随网页样式" in help_text

    parser_help = build_parser().format_help()
    for flag in ("--pdf-paper", "--pdf-pages", "--pdf-no-background"):
        assert flag in parser_help


def test_pdf_options_are_passed_to_the_exporter(out_dir, monkeypatch, capsys):
    seen = capture_pdf_options(monkeypatch)

    code = main(
        [
            "5005",
            "-f",
            "pdf",
            "-o",
            str(out_dir),
            "--pdf-paper",
            "a4",
            "--pdf-orientation",
            "landscape",
            "--pdf-margin",
            "narrow",
            "--pdf-margin-mm",
            "12.5",
            "--pdf-scale",
            "0.9",
            "--pdf-pages",
            "1-3,5",
        ]
    )

    assert code == 0
    options = seen[0]
    assert (options.paper, options.orientation) == ("a4", "landscape")
    assert options.margin_mm == 12.5  # 自定义毫米数优先于 narrow 预设。
    assert options.scale == 0.9
    assert options.page_ranges == "1-3,5"
    assert options.background is True
    assert options.needs_cdp is True

    out = capsys.readouterr().out
    assert "PDF 设置" in out
    assert "A4" in out and "横向" in out


def test_old_config_gets_v070_behaviour(out_dir, monkeypatch, capsys):
    """配置中没有 pdf_* 字段时，沿用默认设置并省略 PDF 设置摘要。"""
    from xdao.pdf_opts import PdfOptions

    seen = capture_pdf_options(monkeypatch, 5006)

    code = main(["5006", "-f", "pdf", "-o", str(out_dir)])

    assert code == 0
    assert seen[0] == PdfOptions()
    assert seen[0].needs_cdp is False
    assert "PDF 设置" not in capsys.readouterr().out


def test_settings_values_are_used_and_cli_wins(out_dir, monkeypatch, capsys):
    """命令行只覆盖显式指定的 PDF 选项，其余设置沿用配置值。"""
    import xdao.settings as settings_module

    class PdfSettings(OfflineSettings):
        def __init__(self) -> None:
            super().__init__()
            self.pdf_paper = "a3"
            self.pdf_orientation = "landscape"
            self.pdf_margin = "wide"
            self.pdf_margin_mm = ""
            self.pdf_scale = "0.8"
            self.pdf_background = False
            self.pdf_page_ranges = "2,4"

    seen = capture_pdf_options(monkeypatch, 5007)
    monkeypatch.setattr(settings_module, "AppSettings", PdfSettings)

    code = main(["5007", "-f", "pdf", "-o", str(out_dir), "--pdf-paper", "a5"])

    assert code == 0
    options = seen[0]
    assert options.paper == "a5"
    assert options.orientation == "landscape"
    assert options.scale == 0.8
    assert options.background is False
    assert options.page_ranges == "2,4"

    out = capsys.readouterr().out
    assert "A5" in out and "不打印背景" in out


def test_margin_also_accepts_a_plain_millimetre_number(out_dir, monkeypatch):
    """--pdf-margin 可直接指定毫米数。"""
    seen = capture_pdf_options(monkeypatch, 5010)

    code = main(["5010", "-f", "pdf", "-o", str(out_dir), "--pdf-margin", "18"])

    assert code == 0
    assert seen[0].margin_mm == 18.0


def test_no_background_is_reported_even_though_paper_is_default(out_dir, monkeypatch, capsys):
    """仅关闭背景打印时，仍需显示 PDF 设置摘要。"""
    seen = capture_pdf_options(monkeypatch, 5009)

    code = main(["5009", "-f", "pdf", "-o", str(out_dir), "--pdf-no-background"])

    assert code == 0
    assert seen[0].background is False
    assert seen[0].is_default is True  # 背景打印不影响 is_default。
    out = capsys.readouterr().out
    assert "PDF 设置" in out and "不打印背景" in out


@pytest.mark.parametrize(
    ("flag", "value", "expected"),
    (
        ("--pdf-pages", "5-2", "页码"),
        ("--pdf-scale", "5", "缩放"),
        ("--pdf-scale", "abc", "缩放"),
        ("--pdf-margin", "thin", "边距"),
        ("--pdf-margin-mm", "999", "边距"),
        ("--pdf-paper", "b5", "纸张"),
        ("--pdf-orientation", "斜", "方向"),
    ),
)
def test_illegal_pdf_values_stop_before_any_work(monkeypatch, capsys, flag, value, expected):
    """PDF 参数无效时，报告具体选项和值并返回 2，跳过目录和导出器的创建。"""
    import shutil

    target = ARTIFACTS / "pdf-参数有误时不该建的目录"
    shutil.rmtree(target, ignore_errors=True)

    seen = capture_pdf_options(monkeypatch, 5008)

    code = main(["5008", "-f", "pdf", "-o", str(target), flag, value])

    err = capsys.readouterr().err
    assert code == 2
    assert "PDF 参数有误" in err
    assert expected in err and value in err
    assert "Traceback" not in err
    assert seen == []
    assert not target.exists()


def test_pdf_flags_are_still_checked_for_other_formats(out_dir, monkeypatch, capsys, partial_flags):
    """导出 HTML 时也要校验显式传入的 PDF 参数。"""
    code = main(["5011", "-f", "html", "-o", str(out_dir), "--pdf-pages", "5-2", *partial_flags])

    assert code == 2
    assert "PDF 参数有误" in capsys.readouterr().err


def test_pdf_settings_are_not_logged_for_other_formats(out_dir, monkeypatch, capsys):
    """导出 HTML 时省略 PDF 设置摘要。"""
    import xdao.settings as settings_module

    class PdfSettings(OfflineSettings):
        def __init__(self) -> None:
            super().__init__()
            self.pdf_paper = "a3"

    capture_pdf_options(monkeypatch, 5012)
    monkeypatch.setattr(settings_module, "AppSettings", PdfSettings)

    code = main(["5012", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert "PDF 设置" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "args, contents, expected",
    [
        ([], "# 清单\n7002\n\n7001\n7002\n", ["7002", "7001"]),
        (
            ["7003", "invalid", "7005", "https://www.nmbxd1.com/t/7003", "--until", "7003"],
            "7003\n7001\nhttps://bog.ac/t/7003\n7004\n",
            ["7003", "7001", "B岛 7003"],
        ),
        (["7002", "7001", "--until", "7001"], None, ["7001"]),
        (["7002", "7001"], None, ["7002", "7001"]),
    ],
    ids=["list-only", "mixed-sites", "until", "positional-only"],
)
def test_watch_uses_filtered_inputs_each_round(args, contents, expected, tmp_path, monkeypatch, capsys):
    from xdao import watcher

    patch_offline(monkeypatch)
    if contents is not None:
        source = tmp_path / "threads.txt"
        source.write_text(contents, encoding="utf-8")
        args = [*args, "--input", str(source)]
    rounds = [[]]

    def fake_check(client, target, out, **kwargs):
        rounds[-1].append(target.label)
        return watcher.WatchResult(target)

    def stop_after_two_rounds(seconds):
        if len(rounds) == 2:
            raise KeyboardInterrupt
        rounds.append([])

    monkeypatch.setattr(watcher, "check_once", fake_check)
    monkeypatch.setattr(watcher, "time", SimpleNamespace(sleep=stop_after_two_rounds))
    assert main([*args, "--watch", "--no-notify", "-o", str(tmp_path)]) == 0
    assert rounds == [expected, expected]
    assert f"监控 {len(expected)} 个串" in capsys.readouterr().out


@pytest.mark.parametrize(
    "contents, error",
    [("# 空清单\n", "清单里没有串号"), ("7004\n7005\n", "所有串号都超过了上限 7003")],
)
def test_watch_empty_inputs_do_not_start_polling(contents, error, tmp_path, monkeypatch, capsys):
    from xdao import watcher

    patch_offline(monkeypatch)
    source = tmp_path / "threads.txt"
    source.write_text(contents, encoding="utf-8")
    output = tmp_path / "unused"

    def unexpected(*args, **kwargs):
        pytest.fail("没有可监控的串时不应启动检查")

    monkeypatch.setattr(watcher, "check_once", unexpected)
    monkeypatch.setattr(watcher, "watch_forever", unexpected)
    assert main(["--watch", "--input", str(source), "--until", "7003", "-o", str(output)]) == 2
    assert error in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize('saved,flags,enabled', [
    (True, [], True), (True, ['--no-cache'], False), (False, [], False), (False, ['--use-cache'], True),
])
def test_watch_cache_choice_reaches_first_check_and_loop(out_dir, monkeypatch, saved, flags, enabled):
    from xdao import watcher

    _, cache = patch_offline(monkeypatch)
    settings = OfflineSettings()
    settings.use_cache = saved
    monkeypatch.setattr(OfflineSettings, 'load', lambda: settings)
    fallback = out_dir / 'fallback'
    monkeypatch.setattr(cache, 'resolve_cache_dir', lambda path: (fallback, ''))
    calls = []

    def check(client, target, output, *args, **kwargs):
        calls.append((kwargs.get('use_cache'), kwargs['cache_dir'], client.image_cache_dir))
        return watcher.WatchResult(target)

    monkeypatch.setattr(watcher, 'check_once', check)
    monkeypatch.setattr(watcher, 'watch_forever', check)
    assert main(['7001', '--watch', '-o', str(out_dir), *flags]) == 0
    assert calls == [(enabled, fallback, fallback / 'images' if enabled else None)] * 2


@pytest.mark.parametrize(
    "raw, delay", [("42", 42), ("0", 300), ("3", 15), ("16.5", 16.5), (str(31_536_000), 31_536_000)]
)
def test_watch_waits_after_the_verbose_first_round(out_dir, monkeypatch, capsys, raw, delay):
    from xdao import watcher

    patch_offline(monkeypatch)
    events = []

    def fake_check(client, target, out, **kwargs):
        events.append(target.label)
        return watcher.WatchResult(target, error="本次检查失败")

    def stop(seconds):
        events.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(watcher, "check_once", fake_check)
    monkeypatch.setattr(watcher, "time", SimpleNamespace(sleep=stop))
    assert main(["5009", "--watch", "--interval", raw, "--no-notify", "-o", str(out_dir)]) == 0
    assert events == ["5009", delay]
    report = capsys.readouterr().out
    assert report.count("本次检查失败") == 1 and f"每 {delay} 秒" in report


def test_watch_mode_hands_pdf_options_to_every_check(out_dir, monkeypatch):
    """检查监控导出使用的 PDF 纸张、边距和浏览器。"""
    import xdao.watcher as watcher_module

    patch_offline(monkeypatch)
    calls: list[tuple] = []
    empty = watcher_module.WatchResult(target=watcher_module.WatchTarget("5009"))

    def fake_check(client, target, out, **kwargs):
        calls.append((target, kwargs))
        return empty

    # 仅执行首轮检查。
    monkeypatch.setattr(watcher_module, "check_once", fake_check)
    monkeypatch.setattr(watcher_module, "watch_forever", lambda *a, **k: None)

    code = main(
        [
            "5009",
            "--watch",
            "-f",
            "pdf",
            "-o",
            str(out_dir),
            "--pdf-paper",
            "a3",
            "--pdf-margin",
            "none",
            "--pdf-browser",
            "C:/假浏览器.exe",
        ]
    )

    assert code == 0
    assert calls, "监控一轮都没跑"
    target, kwargs = calls[0]
    assert target.format_key == "pdf"
    options = kwargs["pdf_options"]
    assert (options.paper, options.margin) == ("a3", "none")
    assert kwargs["browser_path"] == "C:/假浏览器.exe"


# 监控列表的导入与导出


class SettingsWithTargets(OfflineSettings):
    """从给定的原始监控记录加载测试配置。"""

    targets: list = []
    load_failed = False

    @classmethod
    def load(cls) -> "SettingsWithTargets":
        obj = cls()
        obj.watch_targets = deepcopy(cls.targets)
        return obj


@pytest.fixture()
def watch_settings(monkeypatch, tmp_path):
    """记录每次保存的监控列表。"""
    import xdao.settings as settings_module

    saved: list[list] = []
    monkeypatch.setattr(SettingsWithTargets, "config_path", tmp_path / "config.json", raising=False)
    SettingsWithTargets.targets = [
        {
            "url_or_id": "https://www.nmbxd1.com/t/7001111",
            "scope": "all",
            "format_key": "html",
            "include_hashes": [],
            "image_mode": "embed",
        }
    ]
    monkeypatch.setattr(settings_module, "AppSettings", SettingsWithTargets)

    def save(self):
        saved.append(list(self.watch_targets))
        return True

    monkeypatch.setattr(SettingsWithTargets, "save", save)
    yield SettingsWithTargets, saved
    SettingsWithTargets.targets = []


@pytest.mark.parametrize("already_saved", [False, True])
def test_watch_export_refuses_the_settings_path(watch_settings, capsys, already_saved):
    cls, saved = watch_settings
    path = cls.config_path
    if already_saved:
        path.write_bytes(b'{}')
    assert main(["--watch-export", str(path)]) == 2
    assert "配置文件" in capsys.readouterr().err
    assert not saved and path.exists() == already_saved
    if already_saved:
        assert path.read_bytes() == b'{}'


def test_watch_export_writes_the_list_without_touching_the_network(watch_settings, tmp_path):
    """导出已保存的列表无需联网或指定串号。"""
    out = tmp_path / "列表.json"
    code = main(["--watch-export", str(out)])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert [t["thread_id"] for t in payload["targets"]] == [7001111]


@pytest.mark.parametrize("command", ["--watch-export", "--watch-import", "--watch-import-replace"])
def test_watch_list_read_failure_protects_the_config_and_backup(
    watch_settings, tmp_path, monkeypatch, capsys, command
):
    cls, saved = watch_settings
    monkeypatch.setattr(cls, "load_failed", True)
    path = tmp_path / "列表.json"
    original = json.dumps({"targets": [{"url_or_id": "7002222"}]})
    path.write_text(original, encoding="utf-8")
    args = [command, str(path)]
    if command == "--watch-import-replace":
        args = ["--watch-import", str(path), command]

    assert main(args) == 2
    report = capsys.readouterr()
    assert "配置" in report.err and "备份" in report.err and "检查" in report.err
    assert not saved and not report.out and path.read_text(encoding="utf-8") == original


def test_watch_export_counts_skipped_settings_and_preserves_order(watch_settings, tmp_path, capsys):
    cls, saved = watch_settings
    cls.targets.extend([
        None, {"url_or_id": "7003", "scope": "unknown"}, {"url_or_id": "7004", "max_pages": "invalid"},
    ])
    output = tmp_path / "列表.json"
    assert main(["--watch-export", str(output)]) == 0
    targets = json.loads(output.read_text(encoding="utf-8"))["targets"]
    assert [t["thread_id"] for t in targets] == [7001111, 7004]
    assert targets[1]["max_pages"] == 0
    report = capsys.readouterr()
    assert "2 条" in report.err and "跳过" in report.err and "已导出 2 个" in report.out
    assert not saved


def test_watch_export_all_invalid_does_not_overwrite_an_existing_backup(watch_settings, tmp_path, capsys):
    cls, saved = watch_settings
    cls.targets = [{"url_or_id": "7001", "site": "unknown"}, {}]
    output = tmp_path / "列表.json"
    output.write_bytes(b"existing backup")
    assert main(["--watch-export", str(output)]) == 2
    report = capsys.readouterr()
    assert "2 条" in report.err and "无效" in report.err and "已导出" not in report.out
    assert output.read_bytes() == b"existing backup" and not saved


def test_watch_export_accepts_an_empty_saved_list(watch_settings, tmp_path):
    cls, _ = watch_settings
    cls.targets = []
    output = tmp_path / "列表.json"
    assert main(["--watch-export", str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["targets"] == []


def test_watch_merge_only_appends_and_preserves_all_saved_entries(watch_settings, tmp_path, capsys):
    cls, saved = watch_settings
    cls.targets[0]["custom"] = {"label": ["收藏"]}
    cls.targets.extend([None, {"url_or_id": "7002222", "site": "unknown"}])
    source = tmp_path / "列表.json"
    rules = [{"url_or_id": "7001111"}, {"url_or_id": "7002222"}]
    source.write_text(json.dumps({"targets": rules}), encoding="utf-8")

    assert main(["--watch-import", str(source)]) == 0
    assert len(saved) == 1 and saved[0][:-1] == cls.targets
    assert saved[0][-1]["url_or_id"] == "7002222"
    report = capsys.readouterr()
    assert "2 条" in report.err and "保留" in report.err and "新增 1 个" in report.out


def test_watch_merge_no_additions_avoids_rewriting_settings(watch_settings, tmp_path):
    _, saved = watch_settings
    source = tmp_path / "列表.json"
    source.write_text(json.dumps({"targets": [{"url_or_id": "7001111"}]}), encoding="utf-8")
    assert main(["--watch-import", str(source)]) == 0
    assert not saved


def test_watch_replace_counts_invalid_saved_entries_and_keeps_imported_rules(watch_settings, tmp_path, capsys):
    cls, saved = watch_settings
    cls.targets.extend([None, {"url_or_id": "7001", "site": "unknown"}])
    source = tmp_path / "列表.json"
    rules = [{"url_or_id": "7001111"}, {"url_or_id": "7002222"}]
    source.write_text(json.dumps({"targets": rules * 2}), encoding="utf-8")

    assert main(["--watch-import", str(source), "--watch-import-replace"]) == 0
    assert [record["url_or_id"] for record in saved[0]] == ["7002222", "7001111"]
    report = capsys.readouterr()
    assert "2 条" in report.err and "无效" in report.err
    assert "保留 1 个相同条目" in report.out and report.out.count("跳过") == 2


def test_watch_import_merges_into_the_existing_list(watch_settings, tmp_path):
    _, saved = watch_settings
    source = tmp_path / "来.json"
    source.write_text(
        json.dumps({"targets": [{"url_or_id": "7002222"}]}, ensure_ascii=False), encoding="utf-8"
    )

    code = main(["--watch-import", str(source)])

    assert code == 0
    assert saved, "导入之后必须把列表存进配置"
    ids = [t["url_or_id"] for t in saved[0]]
    assert ids == ["https://www.nmbxd1.com/t/7001111", "7002222"]


def test_watch_import_replace_replaces_the_list(watch_settings, tmp_path):
    _, saved = watch_settings
    source = tmp_path / "来.json"
    source.write_text(
        json.dumps({"targets": [{"url_or_id": "7002222"}]}, ensure_ascii=False), encoding="utf-8"
    )

    code = main(["--watch-import", str(source), "--watch-import-replace"])

    assert code == 0
    assert [t["url_or_id"] for t in saved[0]] == ["7002222"]


def test_watch_import_replace_keeps_entries_that_match_the_existing_list(
    watch_settings, tmp_path
):
    """替换时保留文件和当前列表中共有的规则。"""
    _, saved = watch_settings
    source = tmp_path / "来.json"
    source.write_text(
        json.dumps(
            {
                "targets": [
                    {"url_or_id": "7001111"},  # 已有规则
                    {"url_or_id": "7002222"},  # 新增规则
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    code = main(["--watch-import", str(source), "--watch-import-replace"])

    assert code == 0
    # 完整网址和纯数字可能指向同一个串。
    from xdao.watcher import parse_thread_id

    got = [parse_thread_id(t["url_or_id"]) for t in saved[0]]
    assert got == [7002222, 7001111], (
        "替换后应保留导入文件与当前列表共有的规则"
    )


def test_watch_replace_collapses_identical_rules_and_keeps_distinct_limits(watch_settings, tmp_path, capsys):
    _, saved = watch_settings
    source = tmp_path / "列表.json"
    rules = [{"url_or_id": value, "max_pages": limit} for value in ("7001111", "7002222") for limit in (0, 1)]
    source.write_text(json.dumps({"targets": rules * 2}), encoding="utf-8")
    assert main(["--watch-import", str(source), "--watch-import-replace"]) == 0
    assert len(saved[0]) == 4 and {t["max_pages"] for t in saved[0]} == {0, 1}
    report = capsys.readouterr().out
    assert "保留 1 个相同条目" in report and report.count("跳过") == 4


def test_watch_replace_with_an_explicit_empty_list(watch_settings, tmp_path):
    _, saved = watch_settings
    source = tmp_path / "空列表.json"
    source.write_text(json.dumps({"targets": []}), encoding="utf-8")
    assert main(["--watch-import", str(source), "--watch-import-replace"]) == 0
    assert saved == [[]]


def test_watch_replace_does_not_clear_the_list_on_invalid_entries(watch_settings, tmp_path, capsys):
    _, saved = watch_settings
    source = tmp_path / "列表.json"
    source.write_text(json.dumps({"targets": [{"url_or_id": "7002222", "format_key": "docx"}]}), encoding="utf-8")
    assert main(["--watch-import", str(source), "--watch-import-replace"]) == 2
    assert not saved and "未替换" in capsys.readouterr().err


def test_watch_import_reports_save_errors(watch_settings, tmp_path, capsys, monkeypatch):
    cls, _ = watch_settings
    monkeypatch.setattr(cls, "save", lambda self: False)
    source = tmp_path / "列表.json"
    source.write_text(json.dumps({"targets": [{"url_or_id": "7002222"}]}), encoding="utf-8")
    assert main(["--watch-import", str(source)]) == 2
    output = capsys.readouterr()
    assert "保存" in output.err and "已合并" not in output.out


def test_watch_import_reports_skipped_entries(watch_settings, tmp_path, capsys):
    source = tmp_path / "来.json"
    source.write_text(
        json.dumps({"targets": [{"url_or_id": "7002222", "format_key": "docx"}]}, ensure_ascii=False),
        encoding="utf-8",
    )

    code = main(["--watch-import", str(source)])

    assert code == 0
    printed = capsys.readouterr().out
    assert "跳过" in printed
    assert "导出格式无效：docx" in printed


def test_watch_import_bad_file_exits_with_two(watch_settings, tmp_path, capsys):
    broken = tmp_path / "坏.json"
    broken.write_text("这不是 JSON", encoding="utf-8")

    code = main(["--watch-import", str(broken)])

    assert code == 2
    assert "不是有效的 JSON" in capsys.readouterr().err


def test_watch_export_and_import_together_are_refused(watch_settings, tmp_path, capsys):
    code = main(["--watch-export", str(tmp_path / "a.json"), "--watch-import", str(tmp_path / "b.json")])
    assert code == 2
    assert "只能用一个" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--watch-export", "--watch-import"])
def test_empty_watch_list_path_stops_before_export(flag, monkeypatch, capsys):
    monkeypatch.setattr("main.run_cli", lambda args: pytest.fail("文件路径为空时不应执行导出"))
    assert main(["7001", flag, ""]) == 2
    assert "文件路径" in capsys.readouterr().err


def test_replace_without_import_cannot_overwrite_an_export(watch_settings, tmp_path, capsys):
    output = tmp_path / "列表.json"
    output.write_bytes(b"existing backup")
    assert main(["--watch-export", str(output), "--watch-import-replace"]) == 2
    assert "必须与 --watch-import 一起使用" in capsys.readouterr().err
    assert output.read_bytes() == b"existing backup"


def test_replace_without_import_is_refused_instead_of_opening_the_gui(watch_settings, capsys):
    """未提供导入文件时，报告参数错误并退出。"""
    code = main(["--watch-import-replace"])
    assert code == 2
    assert "必须与 --watch-import 一起使用" in capsys.readouterr().err


# --selftest 自检


def _stub_preflight(monkeypatch, *, fail=False):
    """使用固定结果检查自检参数和输出格式。"""
    from xdao import preflight

    def fake_local(**kwargs):
        report = preflight.Report()
        report.add(name="配置目录", status="fail" if fail else "ok", detail="能写")
        return report

    called: list[str] = []
    # Windows 上 platform.platform() 可能启动子进程查询系统版本。
    monkeypatch.setattr(preflight.platform, "platform", lambda: "测试系统")
    monkeypatch.setattr(preflight, "run_local_checks", fake_local)
    monkeypatch.setattr(
        preflight,
        "run_network_checks",
        lambda: called.append("network")
        or [preflight.Check(name="联网·接口连接", status="ok", detail="CDN = x")],
    )
    return preflight, called


def test_selftest_offline_never_touches_the_network(monkeypatch, capsys):
    preflight, called = _stub_preflight(monkeypatch)

    code = main(["--selftest", "--offline"])

    assert code == 0
    assert called == [], "--offline 时不该跑联网那两条"
    printed = capsys.readouterr().out
    assert "程序版本：" in printed
    assert "[通过] 配置目录" in printed
    assert "正在检查接口连接" not in printed


def test_selftest_runs_the_network_checks_by_default(monkeypatch, capsys):
    preflight, called = _stub_preflight(monkeypatch)

    code = main(["--selftest"])

    assert code == 0
    assert called == ["network"]
    printed = capsys.readouterr().out
    assert "正在检查接口连接" in printed
    assert "联网·接口连接" in printed


def test_selftest_returns_one_when_something_is_broken(monkeypatch, capsys):
    _stub_preflight(monkeypatch, fail=True)

    code = main(["--selftest", "--offline"])

    assert code == 1
    assert "[失败] 配置目录" in capsys.readouterr().out


def test_selftest_json_is_valid_json_without_the_header(monkeypatch, capsys):
    _stub_preflight(monkeypatch)

    code = main(["--selftest-json", "--offline"])

    assert code == 0
    out = capsys.readouterr().out
    assert "程序版本：" not in out, "JSON 模式不该打抬头"
    payload = json.loads(out)
    assert payload["检查结果"][0]["项目"] == "配置目录"


def test_offline_alone_is_refused_instead_of_opening_the_gui(monkeypatch, capsys):
    """单独使用 --offline 时应报错，不启动图形界面。"""
    code = main(["--offline"])
    assert code == 2
    assert "必须与 --selftest 或 --selftest-json 一起使用" in capsys.readouterr().err


@pytest.mark.parametrize("ok", [True, False])
def test_check_browser_progress_is_text_only(ok, monkeypatch, capsys):
    from xdao import browser_check

    patch_offline(monkeypatch)

    def fake_check(explicit, *, progress):
        progress("正在测试示例浏览器…")
        check = browser_check.BrowserCheck("示例浏览器", "example.exe", ok, "测试结果")
        return browser_check.BrowserReport([check])

    monkeypatch.setattr(browser_check, "check_all", fake_check)
    expected_code = 0 if ok else 1
    assert main(["--check-browser"]) == expected_code
    printed = capsys.readouterr().out
    assert "正在测试示例浏览器" in printed
    assert ("[通过]" if ok else "[失败]") in printed

    assert main(["--check-browser-json"]) == expected_code
    assert json.loads(capsys.readouterr().out)["ok"] is ok


# --check-update 版本检查


def _stub_update(monkeypatch, result):
    """模拟更新检查结果并记录调用参数。"""
    from xdao import update_check

    calls: list[dict] = []

    def fake_check(**kwargs):
        calls.append(kwargs)
        return result

    monkeypatch.setattr(update_check, "check_for_update", fake_check)
    return calls


def test_check_update_prints_the_newer_release(monkeypatch, capsys):
    from xdao import update_check

    newer = update_check.UpdateResult(
        ok=True,
        newer=True,
        current="0.11.0",
        latest=update_check.ReleaseInfo(tag="v9.9.9", url="https://example.invalid/9"),
    )
    calls = _stub_update(monkeypatch, newer)

    code = main(["--check-update"])

    assert code == 0
    out = capsys.readouterr().out
    assert "有新版本可用" in out
    assert "9.9.9" in out
    assert calls and calls[0]["force"] is True, "手动查一次就该现问，不吃缓存"


def test_check_update_says_when_it_is_current(monkeypatch, capsys):
    from xdao import update_check

    current = update_check.UpdateResult(ok=True, newer=False, current="0.11.0")
    _stub_update(monkeypatch, current)

    code = main(["--check-update"])

    assert code == 0
    assert "已是最新版本" in capsys.readouterr().out


def test_check_update_still_exits_zero_when_it_cannot_reach_github(monkeypatch, capsys):
    """无法连接 GitHub 时显示检查失败的原因，退出码仍为 0。"""
    from xdao import update_check

    failed = update_check.UpdateResult(ok=False, reason="连不上 GitHub（连接被重置）")
    _stub_update(monkeypatch, failed)

    code = main(["--check-update"])

    assert code == 0
    out = capsys.readouterr().out
    assert "没查到" in out
    assert "连不上 GitHub" in out


def test_check_update_json_outputs_only_json(monkeypatch, capsys):
    from xdao import update_check

    newer = update_check.UpdateResult(
        ok=True,
        newer=True,
        current="0.11.0",
        latest=update_check.ReleaseInfo(tag="v9.9.9", url="https://example.invalid/9"),
    )
    _stub_update(monkeypatch, newer)

    code = main(["--check-update-json"])

    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["有没有新的"] is True
    assert payload["最新版本"] == "v9.9.9"


def test_offline_with_check_update_is_refused(monkeypatch, capsys):
    """--offline 与 --check-update 同时使用时返回 2，不发起更新检查。"""
    calls = _stub_update(monkeypatch, None)

    code = main(["--check-update", "--offline"])

    assert code == 2
    assert calls == [], "说了 --offline 却还是去问了接口"
    assert "不能一起用" in capsys.readouterr().err


# 页数、清单串号与串内截止位置


def test_parser_max_pages_accepts_zero_and_rejects_junk():
    """--max-pages 接受非负整数，0 表示使用默认安全上限。"""
    assert build_parser().parse_args(["50000001", "--max-pages", "0"]).max_pages == 0
    assert build_parser().parse_args(["50000001", "--max-pages", "3"]).max_pages == 3
    assert build_parser().parse_args(["50000001", "--max-pages", " ０３ "]).max_pages == 3
    assert build_parser().parse_args(["50000001"]).max_pages is None

    for bad in ("-1", "abc", "2.5", "", "+2", "-0", "1_2", "²"):
        with pytest.raises(SystemExit) as exc:
            build_parser().parse_args(["50000001", "--max-pages", bad])
        assert exc.value.code == 2


def test_parser_until_keeps_the_raw_value():
    """解析命令行时保留 --until 的原始网址或串号，供后续解析。"""
    args = build_parser().parse_args(["7001", "--until", "https://www.nmbxd1.com/t/7003"])
    assert args.until == "https://www.nmbxd1.com/t/7003"
    assert build_parser().parse_args(["7001"]).until is None


def test_help_says_the_cutoff_thread_is_included(capsys):
    """帮助文本应说明截止串号也在导出范围内。"""
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--max-pages" in out
    assert "--until" in out
    assert "含上限" in out
    assert "--until-floor" in out and "含该楼" in out
    assert "--until-post" in out and "含该回复" in out


@pytest.mark.parametrize("raw", ["7001.5", "7001页", "https://bog.ac/t/7001.5", "-1"])
def test_invalid_cutoff_stops_before_export(out_dir, monkeypatch, capsys, raw):
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())
    assert main(["7001", "7002", "--until", raw, "-o", str(out_dir)]) == 2
    assert "--until" in capsys.readouterr().err
    assert not calls and not list(out_dir.iterdir())


@pytest.mark.parametrize("flag, value, extra", [
    ("--until-floor", "2.5", []),
    ("--until-post", "No.bad", []),
    ("--until-floor", "-1", []),
    ("--until-post", "-1", []),
    ("--until-floor", "1", ["--watch"]),
    ("--until-post", "7002", ["--watch"]),
])
def test_invalid_post_limit_stops_before_io(artifacts_dir, monkeypatch, capsys, flag, value, extra):
    patch_offline(monkeypatch)
    output = artifacts_dir / "unused"
    args = ["--input", str(artifacts_dir / "missing.txt"), "-o", str(output)]
    assert main([*args, flag, value, *extra]) == 2
    error = capsys.readouterr().err
    assert flag in error and not output.exists()
    if extra:
        assert "--watch" in error


@pytest.mark.parametrize("flags, expected", [
    ([], {"until_floor": 12, "until_post_id": 7010}),
    (["--until-floor", "#4"], {"until_floor": 4, "until_post_id": 7010}),
    (["--until-floor", "0", "--until-post", "No.7009"], {"until_post_id": 7009}),
    (["--until-post", ""], {"until_floor": 12}),
    (["--until-floor", "", "--until-post", "0"], {}),
])
def test_post_limits_apply_per_thread_and_override_saved_fields(artifacts_dir, monkeypatch, flags, expected):
    exporters, cache = patch_offline(monkeypatch)
    settings = OfflineSettings()
    settings.until_floor, settings.until_post_id = 12, 7010
    monkeypatch.setattr(OfflineSettings, "load", lambda: settings)
    fetcher, calls = make_recording_fetcher()
    monkeypatch.setattr(cache, "CachedThreadFetcher", fetcher)
    monkeypatch.setattr(exporters, "create_exporter", make_writing_exporter())
    assert main(["7003", "7005", "7001", "--until", "7003", "-o", str(artifacts_dir), *flags]) == 0
    assert [url for url, _ in calls] == ["7003", "7001"]
    for _, kwargs in calls:
        assert {k: v for k, v in kwargs.items() if k.startswith("until_")} == expected
    assert (settings.until_floor, settings.until_post_id) == (12, 7010)


@pytest.mark.parametrize("flags, label", [
    (["--until-floor", "#4"], "截止楼层 4"),
    (["--until-post", "No.7004"], "截止回复号 No.7004"),
])
def test_post_limit_stops_mid_page_before_author_filter(artifacts_dir, monkeypatch, capsys, flags, label):
    """使用真实抓取器和 TXT 导出器，确保只保存截止楼和之前的匹配发言。"""
    patch_offline(monkeypatch)
    pages = []

    def fetch_page(self, thread_id, page):
        pages.append(page)
        replies = [
            {"id": thread_id + i, "user_hash": "PO" if i >= 3 else "other", "content": f"回复正文{i}"}
            for i in (page * 2 - 1, page * 2)
        ]
        return {
            "_normalized_page": 1, "id": thread_id, "po_hash": "PO", "title": "测试串",
            "ReplyCount": 6, "PageCount": 3,
            "posts": [{"id": thread_id, "user_hash": "PO", "content": "主帖正文"}, *replies],
        }

    monkeypatch.setattr(OfflineClient, "fetch_thread_page", fetch_page, raising=False)
    full = artifacts_dir / "测试串.txt"
    full.write_text("已有全串", encoding="utf-8")
    args = ["7001", "-f", "txt", "-o", str(artifacts_dir), "--scope", "po", "--page-workers", "4"]
    assert main([*args, *flags, "--fail-on-partial"]) == 0
    assert pages == [1, 2]
    assert full.read_text(encoding="utf-8") == "已有全串"
    limited, = [path for path in artifacts_dir.glob("*.txt") if path != full]
    assert "未完整" not in limited.name
    content = limited.read_text(encoding="utf-8")
    assert "主帖正文" in content and "回复正文3" in content
    assert "回复正文1" not in content and "回复正文2" not in content and "回复正文4" not in content
    for text in (capsys.readouterr().out, (artifacts_dir / "xdao-export.log").read_text(encoding="utf-8")):
        assert label in text and "逐页抓取" in text
        assert "第 4 楼" in text and "No.7004" in text


def test_until_keeps_the_cutoff_thread_and_skips_the_rest(out_dir, monkeypatch, capsys):
    """保留等于截止值的串号，跳过更大的串号。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(
        [
            "https://www.nmbxd1.com/t/7001",
            "https://www.nmbxd1.com/t/7003",
            "https://www.nmbxd1.com/t/7005",
            "--until",
            "7003",
            "-f",
            "html",
            "-o",
            str(out_dir),
        ]
    )

    assert code == 0
    assert [url for url, _ in calls] == [
        "https://www.nmbxd1.com/t/7001",
        "https://www.nmbxd1.com/t/7003",
    ]
    out = capsys.readouterr().out
    assert "串号上限 7003（含上限）" in out
    log = (out_dir / "xdao-export.log").read_text(encoding="utf-8")
    assert "成功 2 / 2" in log  # 按筛选后的串数统计。


def test_until_without_the_cutoff_thread_keeps_everything_at_or_below(
    out_dir, monkeypatch, capsys
):
    """即使列表中没有截止串，也按串号上限筛选。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(
        [
            "https://www.nmbxd1.com/t/7001",
            "https://www.nmbxd1.com/t/7003",
            "https://www.nmbxd1.com/t/7011",
            "--until",
            "7007",
            "-f",
            "html",
            "-o",
            str(out_dir),
        ]
    )

    assert code == 0
    assert [url for url, _ in calls] == [
        "https://www.nmbxd1.com/t/7001",
        "https://www.nmbxd1.com/t/7003",
    ]
    assert "跳过 1 个超出上限的串" in capsys.readouterr().out


def test_until_that_blocks_every_thread_exits_cleanly(out_dir, monkeypatch, capsys):
    """所有串号均超出上限时返回 2，不创建目录或发起请求。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(
        [
            "https://www.nmbxd1.com/t/7005",
            "--until",
            "7003",
            "-f",
            "html",
            "-o",
            str(out_dir),
        ]
    )

    assert code == 2
    assert calls == [], "超出上限的串不应触发抓取"
    err = capsys.readouterr().err
    assert "没有可导出的串" in err and "7003" in err
    assert "小于或等于上限" in err and "--until" in err
    assert not (out_dir / "xdao-export.log").exists()


def test_a_thread_id_that_cannot_be_parsed_says_so(out_dir, monkeypatch, capsys):
    """无效输入应报告解析错误，避免误报串号超出上限。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["abcdef", "-f", "html", "-o", str(out_dir)])

    err = capsys.readouterr().err
    assert code == 2
    assert calls == []
    assert "无法识别串号" in err and "abcdef" in err
    assert "所有输入均无效" in err
    assert "串号截止" not in err and "上限" not in err


def test_a_mixed_list_warns_about_the_unreadable_ones_and_still_exports(
    out_dir, monkeypatch, capsys
):
    """列出无法识别的输入，继续导出有效条目。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["https://www.nmbxd1.com/t/7001", "abcdef", "-f", "html", "-o", str(out_dir)])

    err = capsys.readouterr().err
    assert code == 0
    assert [url for url, _ in calls] == ["https://www.nmbxd1.com/t/7001"]
    assert "无法识别串号" in err and "abcdef" in err


def test_max_pages_reaches_the_fetcher(out_dir, monkeypatch):
    """将 --max-pages 指定的页数上限传给抓取器。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["50000001", "--max-pages", "2", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["max_pages"] for _, kwargs in calls] == [2]


def test_max_pages_defaults_to_safety_limit(out_dir, monkeypatch, capsys):
    """不指定页数时显示默认安全上限。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["50000001", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["max_pages"] for _, kwargs in calls] == [0]
    assert f"默认最多 {cache_module.SAFETY_MAX_PAGES} 页" in capsys.readouterr().out


def test_max_pages_falls_back_to_the_saved_setting(out_dir, monkeypatch):
    """未指定 --max-pages 时沿用配置中的页数上限。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    class SettingsWithRange(OfflineSettings):
        def __init__(self) -> None:
            super().__init__()
            self.max_pages = 5
            self.until_thread_id = ""

    import xdao.settings as settings_module

    monkeypatch.setattr(settings_module, "AppSettings", SettingsWithRange)

    code = main(["50000001", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["max_pages"] for _, kwargs in calls] == [5]


# --font-size 正文字号


def test_parser_font_size_accepts_the_range_and_rejects_junk():
    """--font-size 仅接受 10 到 28 之间的整数，含两端。"""
    assert build_parser().parse_args(["50000001", "--font-size", "10"]).font_size == 10
    assert build_parser().parse_args(["50000001", "--font-size", "28"]).font_size == 28
    assert build_parser().parse_args(["50000001"]).font_size is None

    for bad in ("9", "29", "0", "abc", "14.5", ""):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["50000001", "--font-size", bad])


def test_help_mentions_font_size(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--help"])
    assert "--font-size" in capsys.readouterr().out


def test_font_size_reaches_the_exporter(out_dir, monkeypatch):
    """导出器和日志使用相同的正文字号。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    code = main(["50000001", "--font-size", "20", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["font_size"] for kwargs in seen] == [20]
    log = (out_dir / "xdao-export.log").read_text(encoding="utf-8")
    assert "正文字号：20px" in log


def test_font_size_defaults_to_fourteen(out_dir, monkeypatch):
    """命令行和配置均未指定字号时，默认使用 14px。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    code = main(["50000001", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["font_size"] for kwargs in seen] == [14]


def test_font_size_falls_back_to_the_saved_setting(out_dir, monkeypatch):
    """未指定 --font-size 时沿用配置中的正文字号。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    class SettingsWithFont(OfflineSettings):
        def __init__(self) -> None:
            super().__init__()
            self.export_font_size = 18

    import xdao.settings as settings_module

    monkeypatch.setattr(settings_module, "AppSettings", SettingsWithFont)

    assert main(["50000001", "-f", "html", "-o", str(out_dir)]) == 0
    assert [kwargs["font_size"] for kwargs in seen] == [18]


def test_font_size_flag_wins_over_the_saved_setting(out_dir, monkeypatch):
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    class SettingsWithFont(OfflineSettings):
        def __init__(self) -> None:
            super().__init__()
            self.export_font_size = 18

    import xdao.settings as settings_module

    monkeypatch.setattr(settings_module, "AppSettings", SettingsWithFont)

    assert main(["50000001", "--font-size", "24", "-f", "html", "-o", str(out_dir)]) == 0
    assert [kwargs["font_size"] for kwargs in seen] == [24]


@pytest.mark.parametrize("flags", [
    ["--skip-existing", "--no-skip-existing"], ["--no-skip-existing", "--skip-existing"],
    ["--use-cache", "--no-cache"], ["--no-cache", "--use-cache"],
    ["--hashes", "abc", "--no-hashes"], ["--no-hashes", "--hashes", "abc"],
])
def test_conflicting_reexport_options_stop_before_export(flags):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["7001", *flags])
    assert exc.value.code == 2


@pytest.mark.parametrize(("flags", "expected"), [
    ([], ("po", ["saved"], True, False, 100)),
    (["--scope", "all"], ("all", ["saved"], True, False, 100)),
    (["--no-hashes"], ("po", [], True, False, 100)),
    (["--hashes", "abc,def", "--use-cache"], ("po", ["abc", "def"], True, True, 100)),
    (["--scope", "all", "--no-hashes", "--use-cache", "--max-pages", "0", "--no-skip-existing"],
     ("all", [], False, True, 0)),
])
def test_reexport_can_override_saved_filters_without_changing_them(out_dir, monkeypatch, flags, expected):
    exporters, cache = patch_offline(monkeypatch)
    settings = OfflineSettings()
    settings.skip_existing = True
    settings.scope = "po"
    settings.max_pages = 100
    settings.parse_hashes = lambda: ["saved"]
    before = deepcopy(vars(settings))
    monkeypatch.setattr(OfflineSettings, "load", lambda: settings)
    fetcher, calls, inits = make_init_recording_fetcher()
    monkeypatch.setattr(cache, "CachedThreadFetcher", fetcher)
    seen = []

    def create(*args, **options):
        def save(thread, scope, output_dir, include_hashes):
            seen.append((scope, include_hashes, options["skip_existing"]))
            return make_writing_exporter()().save(thread, scope, output_dir, include_hashes)
        return SimpleNamespace(save=save)

    monkeypatch.setattr(exporters, "create_exporter", create)
    assert main(["7001", "-o", str(out_dir), *flags]) == 0
    assert len(seen) == len(inits) == len(calls) == 1
    assert (*seen[0], inits[0]["use_cache"], calls[0][1]["max_pages"]) == expected
    assert vars(settings) == before


def test_reexport_replaces_an_old_txt_only_when_requested(out_dir, monkeypatch):
    from xdao.client import Post

    _, cache = patch_offline(monkeypatch)
    settings = OfflineSettings()
    settings.skip_existing = True
    settings.scope = "po"
    settings.parse_hashes = lambda: ["saved"]
    monkeypatch.setattr(OfflineSettings, "load", lambda: settings)

    class CompleteThread(_fetcher_with_note()):
        def fetch(self, url, **kwargs):
            result = super().fetch(url, **kwargs)
            result.posts = [
                Post(50000001, "PO", "", "", "主帖正文", "", "", "", 0),
                Post(50577215, "other", "", "", "第一百零一页的回复", "", "", "", 0, page=101),
            ]
            return result

    monkeypatch.setattr(cache, "CachedThreadFetcher", CompleteThread)
    old = out_dir / "测试串 50000001.txt"
    old.write_text("旧版只导出了 1901 楼", encoding="utf-8")
    original = old.read_bytes(), old.stat().st_mtime_ns
    args = ["50000001", "-f", "txt", "-o", str(out_dir)]
    assert main(args) == 0
    assert (old.read_bytes(), old.stat().st_mtime_ns) == original
    settings.until_thread_id = "7001"
    settings.until_floor, settings.until_post_id = 3, 50577215
    assert main([*args, "--scope", "all", "--no-hashes", "--until", "0", "--max-pages", "0",
                 "--until-floor", "0", "--until-post", "0", "--use-cache", "--no-skip-existing"]) == 0
    content = old.read_text(encoding="utf-8")
    assert "主帖正文" in content and "第一百零一页的回复" in content and "旧版" not in content
    assert settings.skip_existing and settings.until_thread_id == "7001" and settings.scope == "po"
    assert settings.until_floor == 3 and settings.until_post_id == 50577215
    assert settings.parse_hashes() == ["saved"] and not settings.use_cache


def test_reexport_filters_apply_to_both_watch_phases(out_dir, monkeypatch, capsys):
    from xdao import watcher

    patch_offline(monkeypatch)
    settings = OfflineSettings()
    settings.scope = "po"
    settings.max_pages = 100
    settings.until_thread_id = "7001"
    settings.until_floor, settings.until_post_id = 3, 50577215
    settings.parse_hashes = lambda: ["saved"]
    monkeypatch.setattr(OfflineSettings, "load", lambda: settings)
    seen = []

    def record(client, target, output, *args, **options):
        if isinstance(target, list):
            target, = target
        seen.append((target.scope, target.include_hashes, target.max_pages, options["use_cache"]))
        return watcher.WatchResult(target)

    monkeypatch.setattr(watcher, "check_once", record)
    monkeypatch.setattr(watcher, "watch_forever", record)
    assert main(["50000001", "--watch", "-o", str(out_dir), "--scope", "all", "--no-hashes",
                 "--until", "0", "--max-pages", "0", "--use-cache"]) == 0
    assert seen == [("all", [], 0, True)] * 2
    output = capsys.readouterr().out
    assert "截止楼层" not in output and "截止回复号" not in output


def test_skip_existing_flag_reaches_the_exporter(out_dir, monkeypatch):
    """导出器和日志使用同一份跳过设置。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    code = main(["50000001", "--skip-existing", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["skip_existing"] for kwargs in seen] == [True]
    log = (out_dir / "xdao-export.log").read_text(encoding="utf-8")
    assert "已存在就跳过：开启" in log


@pytest.mark.parametrize("merge", [False, True])
def test_skipping_an_existing_file_does_not_label_it_incomplete(out_dir, monkeypatch, capsys, merge):
    _, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note())
    args = ["50000001", "7001002", "--skip-existing", "-f", "txt", "-o", str(out_dir)]
    if merge:
        args.append("--merge")
    assert main(args) == 0
    old = {p.name: p.read_bytes() for p in out_dir.glob("*.txt")}
    assert len(old) == (1 if merge else 2)
    assert "成功 2 / 2" in capsys.readouterr().out
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note("缺第 3 页"))
    assert main(args) == 0
    assert {p.name: p.read_bytes() for p in out_dir.glob("*.txt")} == old
    for text in (capsys.readouterr().out, (out_dir / "xdao-export.log").read_text(encoding="utf-8")):
        assert "新导出 0 个串，跳过已有成品 2 个串" in text and "成功 2 / 2" not in text
        assert "全部跳过" in text and "未更新" in text and "--no-skip-existing" in text and "备份" in text


@pytest.mark.parametrize("partial", [False, True])
def test_cli_skip_counts_exclude_new_and_incomplete_threads(out_dir, monkeypatch, capsys, partial):
    _, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note("缺第 3 页" if partial else ""))
    original = out_dir / "测试串 50000001.txt"
    original.write_bytes(b"keep")
    assert main(["50000001", "7001002", "--skip-existing", "-f", "txt", "-o", str(out_dir)]) == 0
    assert original.read_bytes() == b"keep"
    for text in (capsys.readouterr().out, (out_dir / "xdao-export.log").read_text(encoding="utf-8")):
        assert "跳过已有成品 1 个串" in text and "成功 2 / 2" not in text
        assert "全部跳过" not in text and "--no-skip-existing" not in text
        assert ("1 个串缺页" if partial else "新导出 1 个串") in text


def test_skip_existing_defaults_to_off(out_dir, monkeypatch):
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    code = main(["50000001", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["skip_existing"] for kwargs in seen] == [False]
    log = (out_dir / "xdao-export.log").read_text(encoding="utf-8")
    assert "已存在就跳过：关闭" in log

# 图片模式

def test_image_mode_folder_reaches_the_exporter_for_html(out_dir, monkeypatch):
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    code = main(["50000001", "-f", "html", "-o", str(out_dir), "--image-mode", "folder"])

    assert code == 0
    assert seen[0]["image_mode"] == "folder"


def test_image_mode_folder_is_downgraded_for_pdf(out_dir, monkeypatch, capsys):
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    code = main(["50000001", "-f", "pdf", "-o", str(out_dir), "--image-mode", "folder"])

    assert code == 0
    assert seen[0]["image_mode"] == "embed"
    assert "只对 HTML 与 Markdown 生效" in capsys.readouterr().out


def test_exporter_gets_a_progress_printer(out_dir, monkeypatch, capsys):
    """抓取完成后，导出器仍可通过进度回调在终端显示图片下载进度。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    seen: list[dict] = []
    monkeypatch.setattr(
        exporters_module,
        "create_exporter",
        lambda *a, **k: seen.append(k) or make_writing_exporter()(),
    )

    code = main(["50000001", "-f", "markdown", "-o", str(out_dir), "--image-mode", "folder"])

    assert code == 0
    printer = seen[0]["progress"]
    assert callable(printer)
    printer("正在下载 6 张图片…")
    assert "    正在下载 6 张图片…" in capsys.readouterr().out


# --input 清单导入


def test_parser_knows_the_input_option() -> None:
    import main as cli_main

    parser = cli_main.build_parser()

    args = parser.parse_args(["--input", "清单.txt"])

    assert args.input == "清单.txt"


def test_input_file_adds_the_threads_it_lists(out_dir, tmp_path, monkeypatch, capsys) -> None:
    exporters_module, cache_module = patch_offline(monkeypatch)
    RecordingFetcher, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", RecordingFetcher)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())
    listing = tmp_path / "清单.txt"
    listing.write_text("# 攒了几天\n7001002\nhttps://www.nmbxd1.com/t/7001003\n", encoding="utf-8")

    code = main(["50000001", "--input", str(listing), "-o", str(out_dir)])

    assert code == 0
    assert [call[0] for call in calls] == ["50000001", "7001002", "7001003"]


def test_input_file_alone_is_enough(out_dir, tmp_path, monkeypatch) -> None:
    exporters_module, cache_module = patch_offline(monkeypatch)
    RecordingFetcher, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", RecordingFetcher)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())
    listing = tmp_path / "清单.txt"
    listing.write_text("7001004\n7001005\n", encoding="utf-8")

    code = main(["--input", str(listing), "-o", str(out_dir)])

    assert code == 0
    assert [call[0] for call in calls] == ["7001004", "7001005"]


def test_input_file_deduplicates_against_the_command_line(out_dir, tmp_path, monkeypatch) -> None:
    exporters_module, cache_module = patch_offline(monkeypatch)
    RecordingFetcher, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", RecordingFetcher)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())
    listing = tmp_path / "清单.txt"
    listing.write_text("50000001\n7001006\n", encoding="utf-8")

    code = main(["50000001", "--input", str(listing), "-o", str(out_dir)])

    assert code == 0
    assert [call[0] for call in calls] == ["50000001", "7001006"]


def test_input_file_merges_by_site_and_thread_id_in_auto_mode(artifacts_dir) -> None:
    from main import _merge_thread_sources

    listing = artifacts_dir / "清单.txt"
    bog = "https://bog.ac/t/7001/2"
    listing.write_text(f"{bog}\nhttps://www.nmbxd1.com/t/7001\n7002\n", encoding="utf-8")
    args = build_parser().parse_args(["7001", "--input", str(listing)])

    assert _merge_thread_sources(args) == (["7001", bog, "7002"], [])


@pytest.mark.parametrize(
    "site, url",
    [("bog", "https://www.nmbxd1.com/t/7001"), ("xdao", "https://bog.ac/t/7001/2")],
)
@pytest.mark.parametrize("watch", [False, True])
def test_input_file_site_conflict_stops_before_export_or_watch(
    artifacts_dir, monkeypatch, capsys, site, url, watch
):
    def unexpected_client(*args, **kwargs):
        pytest.fail("清单有误时不应创建网络客户端")

    monkeypatch.setattr("xdao.client.XdaoClient", unexpected_client)
    listing = artifacts_dir / "清单.txt"
    listing.write_text(f"7001\n{url}\n", encoding="utf-8")
    output = artifacts_dir / "导出"
    args = ["7002", "--input", str(listing), "--site", site, "-o", str(output)]
    if watch:
        args.append("--watch")

    assert main(args) == 2
    err = capsys.readouterr().err
    assert "清单文件有误" in err and "第 2 行" in err
    assert url in err and f"--site {site}" in err
    assert not output.exists()


def test_bad_input_file_stops_before_any_network(out_dir, tmp_path, monkeypatch, capsys) -> None:
    exporters_module, cache_module = patch_offline(monkeypatch)
    RecordingFetcher, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", RecordingFetcher)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())
    listing = tmp_path / "清单.txt"
    listing.write_text("7001007\n不是串号\n", encoding="utf-8")

    code = main(["--input", str(listing), "-o", str(out_dir)])

    assert code == 2
    assert calls == []
    err = capsys.readouterr().err
    assert "清单文件有误" in err
    assert "第 2 行" in err


def test_missing_input_file_is_reported(out_dir, tmp_path, monkeypatch, capsys) -> None:
    exporters_module, cache_module = patch_offline(monkeypatch)
    RecordingFetcher, calls = make_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", RecordingFetcher)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["--input", str(tmp_path / "没有这个.txt"), "-o", str(out_dir)])

    assert code == 2
    assert calls == []
    assert "找不到清单文件" in capsys.readouterr().err

# --merge 合并导出


def make_mergeable_exporter():
    """记录 save 和 save_many 的调用，并写入测试文件。"""
    calls: list[tuple[str, int]] = []

    class FakeExporter:
        supports_merge = True

        def save(self, thread, scope, output_dir, include_hashes=None):
            calls.append(("save", thread.thread_id))
            path = Path(output_dir) / f"{thread.thread_id}.html"
            path.write_text("一份", encoding="utf-8")
            return path

        def save_many(self, threads, scope, output_dir, include_hashes=None):
            calls.append(("save_many", len(threads)))
            path = Path(output_dir) / "合并.html"
            path.write_text("合并", encoding="utf-8")
            return path

    return (lambda *a, **k: FakeExporter()), calls


def test_parser_knows_the_merge_option() -> None:
    import main as cli_main

    assert cli_main.build_parser().parse_args(["--merge"]).merge is True
    assert cli_main.build_parser().parse_args([]).merge is False


def test_batch_export_is_one_file_per_thread_by_default(out_dir, monkeypatch) -> None:
    """未指定 --merge 时，每个串单独导出一个文件。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    factory, calls = make_mergeable_exporter()
    monkeypatch.setattr(exporters_module, "create_exporter", factory)

    code = main(["50000001", "7001002", "-o", str(out_dir)])

    assert code == 0
    assert calls == [("save", 50000001), ("save", 7001002)]


def test_merge_flag_collects_every_thread_into_one_call(out_dir, monkeypatch) -> None:
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])
    factory, calls = make_mergeable_exporter()
    monkeypatch.setattr(exporters_module, "create_exporter", factory)

    code = main(["50000001", "7001002", "--merge", "-o", str(out_dir)])

    assert code == 0
    assert calls == [("save_many", 2)]
    log = (out_dir / "xdao-export.log").read_text(encoding="utf-8")
    assert "合并导出：开启" in log
    assert "合并完成" in log


@pytest.mark.parametrize("missing_page", [False, True])
def test_cli_merged_images_are_collected_after_writing(out_dir, monkeypatch, capsys, missing_page, partial_flags):
    exporters, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note("缺第 3 页" if missing_page else ""))
    exporter = make_mergeable_exporter()[0]()
    save_many = exporter.save_many

    def save(*args, **kwargs):
        exporter.missing_images = ["https://cdn.example/lost.jpg"] * 2
        return save_many(*args, **kwargs)

    monkeypatch.setattr(exporter, "save_many", save)
    monkeypatch.setattr(exporters, "create_exporter", lambda *a, **kw: exporter)
    args = ["50000001", "7001002", "--merge", "-o", str(out_dir), *partial_flags]
    assert main(args) == (1 if partial_flags else 0)
    for output in (capsys.readouterr().out, (out_dir / "xdao-export.log").read_text(encoding="utf-8")):
        saved = next(line for line in output.splitlines() if "合并.html" in line)
        assert "缺图" in saved and ("缺页" in saved) == missing_page
        summary = output.splitlines()[-1]
        assert "合并文件有缺图" in summary and "个串缺图" not in summary
        assert ("--fail-on-partial" in summary) == bool(partial_flags)
        assert ("2 个串缺页" in summary) == missing_page and "成功" not in summary
    report, = out_dir.glob("导出报告-*.txt")
    text = report.read_text(encoding="utf-8")
    assert ("这次有 2 个串没能完整导出。" in text) == missing_page
    assert text.count("缺第 3 页") == (2 if missing_page else 0)
    assert "── 合并文件" in text and text.count("https://cdn.example/lost.jpg") == 1
    assert exporter.missing_images == []


@pytest.mark.parametrize("missing_page", [False, True])
def test_cli_per_file_images_warn_once_per_thread(out_dir, monkeypatch, capsys, missing_page, partial_flags):
    exporters, cache = patch_offline(monkeypatch)

    class Fetcher(_fetcher_with_note()):
        def fetch(self, url, **kwargs):
            item = super().fetch(url, **kwargs)
            if url == "50000001" and missing_page:
                item.retry_note = "缺第 3 页"
            return item

    monkeypatch.setattr(cache, "CachedThreadFetcher", Fetcher)
    exporter = make_mergeable_exporter()[0]()
    exporter.missing_images = ["https://cdn.example/lost.jpg"] * 2
    monkeypatch.setattr(exporters, "create_exporter", lambda *a, **kw: exporter)
    args = ["50000001", "7001002", "-o", str(out_dir), *partial_flags]
    assert main(args) == (1 if partial_flags else 0)
    issue = "缺页且缺图" if missing_page else "缺图"
    for output in (capsys.readouterr().out, (out_dir / "xdao-export.log").read_text(encoding="utf-8")):
        saved = next(line for line in output.splitlines() if "50000001.html" in line)
        assert issue in saved and "已保存" in saved
        assert "完成" in next(line for line in output.splitlines() if "7001002.html" in line)
        summary = output.splitlines()[-1]
        expected = f"共 2 个串，其中 1 个串{issue}。"
        if partial_flags:
            assert summary.startswith(expected) and "--fail-on-partial" in summary
        else:
            assert summary == expected
    report, = out_dir.glob("导出报告-*.txt")
    text = report.read_text(encoding="utf-8")
    assert "这次有 1 个串没能完整导出。" in text and "7001002.html" not in text
    assert text.count("https://cdn.example/lost.jpg") == 1


@pytest.mark.parametrize("io_error", [False, True])
def test_cli_failed_merge_logs_original_inputs_without_a_report(out_dir, monkeypatch, capsys, io_error):
    from xdao.client import XdaoError

    exporters, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note("缺第 3 页"))
    exporter = make_mergeable_exporter()[0]()

    def fail(*args, **kwargs):
        raise (OSError if io_error else XdaoError)("无法写入")

    monkeypatch.setattr(exporter, "save_many", fail)
    monkeypatch.setattr(exporters, "create_exporter", lambda *a, **kw: exporter)
    inputs = ["https://www.nmbxd1.com/t/50000001", "7001002"]
    assert main([*inputs, "--merge", "-o", str(out_dir)]) == 1
    log = (out_dir / "xdao-export.log").read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert "成功 0 / 2" in log and "合并失败" in err and "无法写入" in log
    assert "、".join(inputs) in log and "、".join(inputs) in err
    assert not list(out_dir.glob("导出报告-*.txt"))


@pytest.mark.parametrize(("fmt", "mode", "suffix"), [("html", "embed", "html"), ("markdown", "folder", "md")])
@pytest.mark.parametrize("merge", [False, True])
def test_cli_missing_images_with_real_writer(out_dir, monkeypatch, capsys, fmt, mode, suffix, merge):
    from tests import make_post
    from xdao.client import XdaoError

    _, cache = patch_offline(monkeypatch)
    image = "https://cdn.example/missing.jpg"

    class Fetcher(_fetcher_with_note()):
        def fetch(self, url, **kwargs):
            if url == "7001002":
                raise XdaoError("无法抓取")
            item = super().fetch(url, **kwargs)
            item.posts = [make_post(1, f'<img src="{image}">')]
            return item

    def offline(self, url):
        raise XdaoError("图片不可用")

    monkeypatch.setattr(cache, "CachedThreadFetcher", Fetcher)
    monkeypatch.setattr(OfflineClient, "download_image", offline)
    inputs = ["50000001", "7001002", "7001003", "--merge"] if merge else ["50000001"]
    assert main([*inputs, "-f", fmt, "--image-mode", mode, "-o", str(out_dir)]) == (1 if merge else 0)
    output = capsys.readouterr()
    if merge:
        assert "失败 1 个：7001002" in output.err
        assert "合并文件有缺图，失败 1 个" in output.out and "成功 2 / 3" not in output.out
    else:
        assert "1 个串缺图" in output.out and "成功 1 / 1" not in output.out
    document, = out_dir.glob(f"*.{suffix}")
    assert image in document.read_text(encoding="utf-8")
    report, = out_dir.glob("导出报告-*.txt")
    text = report.read_text(encoding="utf-8")
    assert document.name in text and text.count(image) == 1
    assert ("合并文件有缺图" in text) == merge
    if merge:
        assert document.stem.endswith("（未完整）") and text.count("── 合并文件") == 1
        assert text.count("No.7001002") == 1 and "个串没能完整导出" not in text


def test_failed_save_does_not_attach_image_errors_to_next_skipped_file(out_dir, monkeypatch):
    exporters, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note())

    class Exporter:
        missing_images = []

        def save(self, thread, scope, output_dir, **kwargs):
            if thread.thread_id == 50000001:
                self.missing_images.append("https://cdn.example/lost.jpg")
                raise OSError("磁盘满了")
            return output_dir / "已有成品.html"

    exporter = Exporter()
    monkeypatch.setattr(exporters, "create_exporter", lambda *a, **kw: exporter)
    assert main(["50000001", "7001002", "-o", str(out_dir)]) == 1
    assert not list(out_dir.glob("导出报告-*.txt"))


def test_cli_does_not_claim_that_an_unwritable_log_was_saved(out_dir, monkeypatch, capsys):
    exporters, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note())
    exporter = make_mergeable_exporter()[0]()

    def fail(*args, **kwargs):
        raise OSError("无法写入")

    monkeypatch.setattr(exporter, "save_many", fail)
    monkeypatch.setattr(exporters, "create_exporter", lambda *a, **kw: exporter)
    (out_dir / "xdao-export.log").mkdir()
    assert main(["50000001", "7001002", "--merge", "-o", str(out_dir)]) == 1
    err = capsys.readouterr().err
    assert "无法写入日志 xdao-export.log" in err and "失败原因已写入" not in err


def test_merge_falls_back_with_a_note_for_formats_without_merge(out_dir, monkeypatch, capsys) -> None:
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", make_recording_fetcher()[0])

    saved: list[int] = []

    class PlainExporter:
        supports_merge = False

        def save(self, thread, scope, output_dir, include_hashes=None):
            saved.append(thread.thread_id)
            path = Path(output_dir) / "一份.epub"
            path.write_text("epub", encoding="utf-8")
            return path

    monkeypatch.setattr(exporters_module, "create_exporter", lambda *a, **k: PlainExporter())

    code = main(["50000001", "7001002", "--merge", "-f", "epub", "-o", str(out_dir)])

    assert code == 0
    assert saved == [50000001, 7001002]
    assert "不支持合并导出" in capsys.readouterr().err

# --page-workers 并行抓取页数


def test_parser_page_workers_accepts_the_range_and_rejects_junk():
    """--page-workers 接受 1 到 6 之间的整数，省略时解析为 None。"""
    assert build_parser().parse_args(["50000001"]).page_workers is None
    assert build_parser().parse_args(["50000001", "--page-workers", "1"]).page_workers == 1
    assert build_parser().parse_args(["50000001", "--page-workers", "6"]).page_workers == 6
    for bad in ("0", "-1", "7", "abc", "2.5", ""):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["50000001", "--page-workers", bad])


@pytest.mark.parametrize(
    "bad,needle",
    (("abc", "整数"), ("0", "1~6"), ("9", "1~6")),
)
def test_page_workers_error_message_says_what_is_wrong(bad, needle, capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["50000001", "--page-workers", bad])
    assert needle in capsys.readouterr().err


def test_help_mentions_page_workers(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--help"])
    assert "--page-workers" in capsys.readouterr().out


def test_page_workers_reaches_the_fetcher(out_dir, monkeypatch):
    """创建抓取器时传入命令行指定的并发数。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls, inits = make_init_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["50000001", "--page-workers", "4", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["page_workers"] for kwargs in inits] == [4]


def test_page_workers_defaults_to_two_lanes(out_dir, monkeypatch):
    """命令行和配置均未指定并发数时，默认并行抓取两页。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls, inits = make_init_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["50000001", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["page_workers"] for kwargs in inits] == [2]


def test_page_workers_falls_back_to_the_saved_setting(out_dir, monkeypatch):
    """未指定 --page-workers 时沿用配置中的并发数。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    fetcher_class, calls, inits = make_init_recording_fetcher()
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", fetcher_class)
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    class SettingsWithWorkers(OfflineSettings):
        def __init__(self) -> None:
            super().__init__()
            self.page_workers = 3

    import xdao.settings as settings_module

    monkeypatch.setattr(settings_module, "AppSettings", SettingsWithWorkers)

    code = main(["50000001", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    assert [kwargs["page_workers"] for kwargs in inits] == [3]


def test_watch_mode_hands_page_workers_to_every_check(out_dir, monkeypatch):
    """监控模式下，首次检查也使用命令行指定的并发数。"""
    import xdao.watcher as watcher_module

    patch_offline(monkeypatch)
    calls: list[tuple] = []
    empty = watcher_module.WatchResult(target=watcher_module.WatchTarget("5009"))

    def fake_check(client, target, out, **kwargs):
        calls.append((target, kwargs))
        return empty

    monkeypatch.setattr(watcher_module, "check_once", fake_check)
    monkeypatch.setattr(watcher_module, "watch_forever", lambda *a, **k: None)

    code = main(
        ["5009", "--watch", "--page-workers", "3", "-f", "html", "-o", str(out_dir)]
    )

    assert code == 0
    assert calls, "监控一轮都没跑"
    _, kwargs = calls[0]
    assert kwargs["page_workers"] == 3


# 剩余时间估算、缺页缺图报告与限流处理


def _fetcher_with_note(note: str = "", page_workers: int | None = None, *, truncated: bool | None = None):
    """模拟抓取结果，可指定重试说明、并发数和截断状态。"""

    class RecordingFetcher:
        def __init__(self, *args, **kwargs) -> None:
            if page_workers is not None:
                self.page_workers = page_workers

        def fetch(self, url, **kwargs):
            from xdao.cache import parse_thread_id

            thread_id = parse_thread_id(url) or 50000001
            return SimpleNamespace(
                meta=SimpleNamespace(
                    thread_id=thread_id, title=f"测试串 {thread_id}", po_hash="PO"
                ),
                posts=[],
                reason="测试用抓取结果",
                retry_note=note,
                cache_warning="",
                **({"truncated": truncated} if truncated is not None else {}),
            )

    return RecordingFetcher


def test_cli_says_how_long_is_left(out_dir, monkeypatch, capsys):
    """批量导出时，终端和日志都应显示剩余串数和预计耗时。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", _fetcher_with_note())
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["50000001", "7001002", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    out = capsys.readouterr().out
    assert "还剩 1 个串，按当前速度约" in out
    log = (out_dir / "xdao-export.log").read_text(encoding="utf-8")
    assert "还剩 1 个串，按当前速度约" in log


def test_cli_writes_a_report_when_a_thread_is_incomplete(out_dir, monkeypatch, capsys):
    """抓取缺页时，在导出目录生成包含串号和失败原因的报告。"""
    note = "第 5 页抓了 3 次都没成功"
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", _fetcher_with_note(note))
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    code = main(["50000001", "-f", "html", "-o", str(out_dir)])

    assert code == 0
    reports = sorted(out_dir.glob("导出报告-*.txt"))
    assert len(reports) == 1
    text = reports[0].read_text(encoding="utf-8")
    assert note in text
    assert "50000001" in text
    assert "缺页/缺图的清单" in capsys.readouterr().out


def test_cli_writes_no_report_when_the_export_is_clean(out_dir, monkeypatch):
    """导出完整时不生成缺页缺图报告。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(cache_module, "CachedThreadFetcher", _fetcher_with_note())
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    assert main(["50000001", "-f", "html", "-o", str(out_dir)]) == 0

    assert list(out_dir.glob("导出报告-*.txt")) == []


@pytest.mark.parametrize("limit", [0, 2, 3])
def test_cli_incomplete_range_preserves_the_previous_file(out_dir, monkeypatch, limit, partial_flags):
    _, cache = patch_offline(monkeypatch)

    class ShortFetcher(_fetcher_with_note(truncated=True)):
        def fetch(self, url, **kwargs):
            result = super().fetch(url, **kwargs)
            result.meta.pages = 2
            result.failed_pages = []
            return result

    monkeypatch.setattr(cache, "CachedThreadFetcher", ShortFetcher)
    normal = out_dir / "测试串.txt"
    normal.write_bytes(b"previous export")
    args = ["50000001", "-f", "txt", "--template", "测试串", "--max-pages", str(limit), "-o", str(out_dir)]
    assert main([*args, *partial_flags]) == (1 if partial_flags and limit != 2 else 0)
    assert (normal.read_bytes() == b"previous export") is (limit != 2)
    assert (out_dir / "测试串（未完整）.txt").is_file() is (limit != 2)


def test_cli_recovered_pages_are_informational(out_dir, monkeypatch, capsys, partial_flags):
    note = "有 1 页第一次没抓下来，补抓成功。"
    exporters, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note(note, truncated=False))
    monkeypatch.setattr(exporters, "create_exporter", make_writing_exporter())

    assert main(["50000001", "-o", str(out_dir), *partial_flags]) == 0

    output = capsys.readouterr()
    assert note in output.out and note not in output.err
    assert "成功 1 / 1" in output.out
    assert not list(out_dir.glob("导出报告-*.txt"))


@pytest.mark.parametrize("merge", [True, False])
def test_cli_repeated_pages_are_partial_even_when_saved(out_dir, monkeypatch, capsys, merge, partial_flags):
    note = "第 101 页重复返回第 100 页的内容。"
    exporters, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note(note, truncated=True))
    monkeypatch.setattr(exporters, "create_exporter", make_mergeable_exporter()[0])
    args = ["50000001", "7001002", "-o", str(out_dir)]
    if merge:
        args.append("--merge")

    assert main([*args, *partial_flags]) == (1 if partial_flags else 0)

    output = capsys.readouterr()
    assert note in output.err
    for text in (output.out, (out_dir / "xdao-export.log").read_text(encoding="utf-8")):
        assert "2 个串缺页" in text and "成功 2 / 2" not in text
        assert ("--fail-on-partial" in text) == bool(partial_flags)
        assert ("退出码为 1" in text) == bool(partial_flags)
    report, = out_dir.glob("导出报告-*.txt")
    assert report.read_text(encoding="utf-8").count(note) == 2


@pytest.mark.parametrize("skip", [False, True])
@pytest.mark.parametrize("survivors", [["50000001"], ["50000001", "7001003"]])
def test_cli_failed_thread_never_overwrites_a_complete_merge(
    out_dir, monkeypatch, capsys, skip, survivors, partial_flags,
):
    _, cache = patch_offline(monkeypatch)

    class Fetcher(_fetcher_with_note()):
        def fetch(self, url, **kwargs):
            if url == "7001002":
                raise OSError("抓取失败")
            return super().fetch(url, **kwargs)

    monkeypatch.setattr(cache, "CachedThreadFetcher", Fetcher)
    stem = "测试串 50000001" + (" 等 2 个串" if len(survivors) == 2 else "")
    original = out_dir / f"{stem}.txt"
    original.write_bytes(b"old")
    args = ["7001002", *survivors, "--merge", "--site", "bog", "-f", "txt", "-o", str(out_dir)]
    if skip:
        args.append("--skip-existing")
    assert main([*args, *partial_flags]) == 1
    assert original.read_bytes() == b"old"
    output = capsys.readouterr()
    assert "失败 1 个：7001002" in output.err
    assert "合并完成" not in output.out
    if skip:
        assert "--fail-on-partial" not in output.out
        assert "跳过已有成品" in output.out and "不完整" not in output.out
        assert f"新导出 0 个串，跳过已有成品 {len(survivors)} 个串，失败 1 个" in output.out
        assert list(out_dir.glob("*.txt")) == [original]
        return
    copy = out_dir / f"{stem}（未完整）.txt"
    assert copy.is_file()
    for text in (output.out, (out_dir / "xdao-export.log").read_text(encoding="utf-8")):
        assert copy.name in text and "合并文件不完整" in text and "B岛 No.7001002" in text
        assert ("--fail-on-partial" in text) == bool(partial_flags)
        assert "个串缺页" not in text
    report, = out_dir.glob("导出报告-*.txt")
    text = report.read_text(encoding="utf-8")
    assert copy.name in text and text.count("B岛 No.7001002") == 1
    assert "缺页：" not in text and "合并文件有缺图" not in text


def test_cli_mixed_results_count_only_saved_partial_threads(out_dir, monkeypatch, capsys):
    exporters, cache = patch_offline(monkeypatch)

    class MixedFetcher(_fetcher_with_note()):
        def fetch(self, url, **kwargs):
            if url == "7001002":
                raise OSError("抓取失败")
            result = super().fetch(url, **kwargs)
            result.truncated = url == "50000001"
            result.retry_note = "缺第 3 页" if result.truncated else "第 3 页补抓成功"
            return result

    monkeypatch.setattr(cache, "CachedThreadFetcher", MixedFetcher)
    monkeypatch.setattr(exporters, "create_exporter", make_mergeable_exporter()[0])
    assert main(["50000001", "7001002", "7001003", "--merge", "-o", str(out_dir)]) == 1
    assert "1 个串缺页，失败 1 个" in capsys.readouterr().out
    report, = out_dir.glob("导出报告-*.txt")
    text = report.read_text(encoding="utf-8")
    assert "50000001" in text and "7001003" not in text
    assert "未收录" in text and text.count("7001002") == 1
    assert "这次有 1 个串没能完整导出。" in text and text.count("缺页：") == 1


@pytest.mark.parametrize("merge", [True, False])
def test_cli_skipped_outputs_do_not_inherit_missing_pages(out_dir, monkeypatch, capsys, merge, partial_flags):
    exporters, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note("缺第 3 页", truncated=True))
    exporter = make_mergeable_exporter()[0]()
    exporter.last_skipped = True
    monkeypatch.setattr(exporters, "create_exporter", lambda *a, **k: exporter)
    args = ["50000001", "7001002", "--skip-existing", "-o", str(out_dir)]
    if merge:
        args.append("--merge")

    assert main([*args, *partial_flags]) == 0

    output = capsys.readouterr()
    assert "跳过已有成品" in output.out and "个串缺页" not in output.out
    assert not list(out_dir.glob("导出报告-*.txt"))


def test_fail_on_partial_accepts_complete_html_after_pdf_fallback(out_dir, monkeypatch, capsys):
    exporters, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note())
    exporter = make_writing_exporter()()
    exporter.fallback_note = "PDF 渲染失败，已改存 HTML。"
    monkeypatch.setattr(exporters, "create_exporter", lambda *a, **kw: exporter)

    assert main(["50000001", "-f", "pdf", "--fail-on-partial", "-o", str(out_dir)]) == 0
    assert (out_dir / "结果.html").is_file()
    for text in (capsys.readouterr().out, (out_dir / "xdao-export.log").read_text(encoding="utf-8")):
        assert exporter.fallback_note in text and "--fail-on-partial" not in text


def test_fail_on_partial_does_not_stop_watch(out_dir, monkeypatch, capsys):
    from xdao import watcher

    patch_offline(monkeypatch)
    calls = []

    def check(client, target, out, **kwargs):
        return watcher.WatchResult(target, error="缺第 101 页")

    monkeypatch.setattr(watcher, "check_once", check)
    monkeypatch.setattr(watcher, "watch_forever", lambda *a, **kw: calls.append("watch"))
    assert main(["50000001", "--watch", "--fail-on-partial", "-o", str(out_dir)]) == 0
    assert calls == ["watch"]
    assert "缺第 101 页" in capsys.readouterr().out


def test_cli_says_when_the_fetch_fell_back_to_one_lane(out_dir, monkeypatch, capsys):
    """限流后应提示用户已改为逐页抓取。"""
    exporters_module, cache_module = patch_offline(monkeypatch)
    monkeypatch.setattr(
        cache_module, "CachedThreadFetcher", _fetcher_with_note(page_workers=1)
    )
    monkeypatch.setattr(exporters_module, "create_exporter", make_writing_exporter())

    assert main(["50000001", "-f", "html", "-o", str(out_dir)]) == 0

    out = capsys.readouterr().out
    assert "服务器已限流" in out and "逐页抓取" in out and "--page-workers 1" in out


def test_batch_collision_resume_checks_each_document(out_dir, monkeypatch):
    _, cache = patch_offline(monkeypatch)
    monkeypatch.setattr(cache, "CachedThreadFetcher", _fetcher_with_note())
    args = ["50000001", "7001002", "-f", "txt", "--template", "同名", "-o", str(out_dir)]
    assert main(args) == 0
    first, second = out_dir / "同名.txt", out_dir / "No.7001002 同名.txt"
    assert "测试串 50000001" in first.read_text(encoding="utf-8")
    assert "测试串 7001002" in second.read_text(encoding="utf-8")
    first.write_bytes(b"keep")
    second.unlink()
    assert main([*args, "--skip-existing"]) == 0
    assert first.read_bytes() == b"keep" and "测试串 7001002" in second.read_text(encoding="utf-8")
    assert len(list(out_dir.glob("*.txt"))) == 2
