"""图形界面入口、设置、导出和监控的回归测试。"""

from __future__ import annotations

import gc
import json
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

import pytest

import xdao.gui as gui
from xdao import pdf_opts
from xdao.settings import AppSettings

from . import conftest


class FakeRoot:
    """记录 Tk 定时器和主循环调用。"""

    def __init__(self) -> None:
        self.after_calls: list[tuple] = []
        self.mainloop_called = False
        self.report_callback_exception = None

    def after(self, delay, func=None, *args):
        self.after_calls.append((delay, func, args))
        return "after#1"

    def mainloop(self) -> None:
        self.mainloop_called = True

    def destroy(self) -> None:  # pragma: no cover - 替身
        pass


def test_run_reports_fatal_when_tk_cannot_start(monkeypatch):
    """创建 Tk 根窗口失败时弹窗报告异常。"""
    calls: list[tuple[str, BaseException]] = []

    def fake_report(title, exc):
        calls.append((title, exc))

    def boom() -> None:
        raise RuntimeError("模拟：没有可用的显示环境")

    monkeypatch.setattr(gui.tk, "Tk", boom)
    monkeypatch.setattr(gui, "_report_fatal", fake_report)

    with pytest.raises(SystemExit) as excinfo:
        gui.run()

    assert excinfo.value.code == 1
    assert calls and calls[0][0] == "启动界面失败"
    assert "没有可用的显示环境" in str(calls[0][1])


def test_run_reports_fatal_when_app_init_fails(monkeypatch):
    """App 初始化失败时也由入口统一报告异常。"""
    calls: list[tuple[str, BaseException]] = []
    monkeypatch.setattr(gui.tk, "Tk", FakeRoot)
    monkeypatch.setattr(gui, "_report_fatal", lambda title, exc: calls.append((title, exc)))

    def boom(root) -> None:
        raise ValueError("模拟：配置文件损坏")

    monkeypatch.setattr(gui, "App", boom)

    with pytest.raises(SystemExit) as excinfo:
        gui.run()

    assert excinfo.value.code == 1
    assert calls and "配置文件损坏" in str(calls[0][1])



def test_run_exits_quietly_when_ctrl_c_breaks_the_event_loop(monkeypatch) -> None:
    """Ctrl+C 中断主循环时正常退出。"""
    roots: list[object] = []

    class _Root:
        def __init__(self) -> None:
            self.report_callback_exception = None
            self.protocol_calls: list[tuple] = []
            roots.append(self)

        def protocol(self, name, func) -> None:  # noqa: ANN001
            self.protocol_calls.append((name, func))

        def mainloop(self) -> None:
            raise KeyboardInterrupt

    class _App:
        def __init__(self, root) -> None:  # noqa: ANN001
            self.root = root

        def on_close(self) -> None:
            pass

    monkeypatch.setattr(gui.tk, "Tk", _Root)
    monkeypatch.setattr(gui, "App", _App)

    gui.run()

    assert roots and roots[0].protocol_calls[0][0] == "WM_DELETE_WINDOW"

def test_describe_export_failure_explains_permission_errors(tmp_path):
    """写入被拒时，提示目标目录、建议保存位置和可能的拦截原因。"""
    target = tmp_path / "输出目录" / "某串.html"
    text = gui.describe_export_failure(PermissionError(13, "Permission denied", str(target)))
    assert "PermissionError" in text
    assert "输出目录" in text
    assert "文档" in text
    assert "安全软件" in text or "受控文件夹" in text


def test_describe_export_failure_passes_other_errors_through():
    """其他异常保留原始类型和消息。"""
    text = gui.describe_export_failure(ValueError("模板占位符写错了"))
    assert text == "ValueError: 模板占位符写错了"


def test_describe_export_failure_explains_a_rejected_cookie():
    """饼干失效时保留接口返回的原文，并提示重新登录。"""
    from xdao.client import XdaoError

    text = gui.describe_export_failure(XdaoError("必须登入领取饼干后才可以访问"))
    assert "必须登入领取饼干后才可以访问" in text
    assert "登录" in text
    assert "饼干" in text


def test_describe_login_failure_says_what_to_do_for_a_session_that_did_not_stick():
    """登录后被重定向回登录页时，提示重试或改用浏览器登录。"""
    title, body = gui.describe_login_failure(
        "登录后没能进入用户系统（X 岛把请求弹回了登录页。）请重新登录：确认密码正确、"
        "验证码是刚刷新出来的那一张。"
    )
    assert title == "登录没有生效"
    assert "重新" in body
    assert "用浏览器登录" in body
    assert "未找到可用的饼干" not in title


def test_describe_login_failure_keeps_the_captcha_and_password_hints():
    title, body = gui.describe_login_failure("验证码错误，请点击验证码图片刷新后重试。")
    assert "验证码" in title
    assert "新" in body  # 提示用户使用新验证码

    title2, body2 = gui.describe_login_failure("密码错误，请重新输入。")
    assert "密码" in title2
    assert "用浏览器登录" in body2


def test_describe_login_failure_passes_unknown_errors_through():
    title, body = gui.describe_login_failure("网络错误：连接被重置")
    assert title == "登录失败"
    assert body == "网络错误：连接被重置"


def test_run_installs_a_callback_exception_handler(monkeypatch):
    """PyInstaller 的 --windowed 模式没有 stderr，Tk 回调异常需在界面上报告。"""
    root = FakeRoot()
    logged: list[str] = []
    shown: list[tuple] = []

    class FakeApp:
        def __init__(self, r) -> None:
            assert r is root

        def log(self, message: str) -> None:
            logged.append(message)

    monkeypatch.setattr(gui.tk, "Tk", lambda: root)
    monkeypatch.setattr(gui, "App", FakeApp)
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, text: shown.append((title, text))
    )

    gui.run()

    assert root.mainloop_called is True
    handler = root.report_callback_exception
    assert callable(handler), "必须给 root 装回调异常处理器"

    try:
        raise KeyError("模拟：某个按钮的回调炸了")
    except KeyError:
        import sys

        handler(*sys.exc_info())

    assert logged, "界面出错时要写进日志面板"
    assert "模拟：某个按钮的回调炸了" in logged[0]
    assert shown and "KeyError" in shown[0][1]


# 粘贴饼干登录


class _FakePasteClient:
    def __init__(self) -> None:
        self.userhash: str | None = None

    def set_userhash(self, value: str) -> None:
        self.userhash = value


class FakeLoginDialog:
    """提供手动登录所需的窗口接口。"""

    def __init__(self) -> None:
        self.client = _FakePasteClient()
        self.userhash = ""
        self.destroyed = False
        self.released = 0
        self.grabs = 0

    def grab_release(self) -> None:
        self.released += 1

    def grab_set(self) -> None:
        self.grabs += 1

    def winfo_exists(self) -> bool:
        return True

    def destroy(self) -> None:
        self.destroyed = True


class FakeBrowserLoginDialog:
    """模拟浏览器登录窗口，返回 userhash 和失败原因。"""

    made: list["FakeBrowserLoginDialog"] = []

    def __init__(self, master, client, settings, log=None) -> None:
        self.master = master
        self.client = client
        self.settings = settings
        self.log = log
        self.userhash: str | None = None
        self.failure = ""
        FakeBrowserLoginDialog.made.append(self)


def _run_open_browser_login(monkeypatch, *, failure: str, userhash: str | None = None):
    """记录浏览器登录窗口关闭后的日志和关窗操作。"""
    destroyed: list[bool] = []
    holder = SimpleNamespace(
        client=object(),
        settings=object(),
        userhash=None,
        grab_release=lambda: None,
        grab_set=lambda: None,
        wait_window=lambda dialog: None,
        winfo_exists=lambda: True,
        destroy=lambda: destroyed.append(True),
        logs=[],
    )
    # 由 holder 同时模拟登录窗口和主窗口，记录 self.app.log 的调用。
    holder.app = holder
    holder.log = holder.logs.append
    FakeBrowserLoginDialog.made.clear()

    def fake_dialog(master, client, settings, log=None):
        dialog = FakeBrowserLoginDialog(master, client, settings, log=log)
        dialog.failure = failure
        dialog.userhash = userhash
        return dialog

    monkeypatch.setattr(gui, "BrowserLoginDialog", fake_dialog)
    gui.LoginDialog._open_browser_login(holder)
    return holder, holder.logs, destroyed


def test_browser_login_failure_lands_in_the_run_log(monkeypatch):
    """浏览器登录窗口关闭后，运行日志保留失败原因。"""
    holder, logs, _ = _run_open_browser_login(
        monkeypatch, failure="Edge 刚起来就退出了（退出码 21）"
    )

    assert holder.userhash is None, "没成功就不该把饼干当成功"
    assert len(logs) == 1
    assert logs[0].endswith("Edge 刚起来就退出了（退出码 21）")
    assert "浏览器登录失败" in logs[0]
    # 子窗口通过主窗口的日志回调记录领取饼干的结果。
    assert FakeBrowserLoginDialog.made[-1].log is holder.log


def test_browser_login_success_does_not_log_a_failure(monkeypatch):
    """浏览器登录成功时接收 userhash，关闭窗口时不追加日志。"""
    holder, logs, _ = _run_open_browser_login(monkeypatch, failure="", userhash="ABCD1234")

    assert holder.userhash == "ABCD1234"
    assert logs == []


def test_browser_login_without_an_app_still_works(monkeypatch):
    """未传入主窗口时，浏览器登录失败也能正常返回，无需写日志。"""
    logs: list[str] = []
    holder = SimpleNamespace(
        client=object(),
        settings=object(),
        userhash=None,
        app=None,
        grab_release=lambda: None,
        grab_set=lambda: None,
        wait_window=lambda dialog: None,
        winfo_exists=lambda: True,
        destroy=lambda: None,
        log=lambda message: logs.append(message),
    )

    def fake_dialog(master, client, settings, log=None):
        dialog = FakeBrowserLoginDialog(master, client, settings, log=log)
        dialog.failure = "起不来"
        return dialog

    monkeypatch.setattr(gui, "BrowserLoginDialog", fake_dialog)
    FakeBrowserLoginDialog.made.clear()
    gui.LoginDialog._open_browser_login(holder)

    assert holder.userhash is None
    assert logs == [], "没有主窗口就写不了日志，但也不许抛异常"
    assert FakeBrowserLoginDialog.made[-1].log is None, "没有主窗口时不该凭空造一个日志出口"


def _paste(monkeypatch, text):
    """模拟粘贴窗口返回的 userhash，记录手动登录时的提示。"""
    asked: list[object] = []
    warnings: list[tuple] = []
    errors: list[tuple] = []

    def fake_ask(master):
        asked.append(master)
        return text

    monkeypatch.setattr(gui, "ask_pasted_cookie", fake_ask)
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warnings.append(a))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))

    dialog = FakeLoginDialog()
    gui.LoginDialog._manual_userhash(dialog)
    return dialog, asked, warnings, errors


def test_manual_userhash_uses_the_paste_window(monkeypatch):
    """手动登录使用粘贴窗口返回的 userhash。"""
    dialog, asked, warnings, errors = _paste(monkeypatch, "ABCD1234")

    assert asked == [dialog], "必须把对话框自己当父窗口传给粘贴窗口"
    assert dialog.client.userhash == "ABCD1234"
    assert dialog.userhash == "ABCD1234"
    assert dialog.destroyed is True
    assert warnings == [] and errors == []


def test_manual_userhash_gives_the_grab_back(monkeypatch):
    """打开子窗口前释放鼠标抓取，关闭后恢复。"""
    dialog, _, _, _ = _paste(monkeypatch, "ABCD1234")

    assert dialog.released == 1
    assert dialog.grabs == 1, "子窗口关掉之后要把 grab 收回来，否则主窗口点不动"


def test_manual_userhash_does_nothing_when_the_paste_window_is_cancelled(monkeypatch):
    dialog, _, warnings, errors = _paste(monkeypatch, None)

    assert dialog.client.userhash is None
    assert dialog.destroyed is False
    assert warnings == [] and errors == []


def test_paste_window_explains_why_and_where_to_copy(monkeypatch):
    """粘贴窗口应说明资料隔离、隐私风险和操作步骤。"""
    why = gui.PASTE_WHY
    steps = gui.PASTE_STEPS

    assert "独立的资料目录" in why and "不会读取日常浏览器" in why
    assert "密码" in why and "插件" in why and "登录状态" in why
    assert "登录凭据" in why and "请勿分享" in why
    for needle in ("F12", "应用程序 / Application", "Cookie", "userhash", "nmbxd1"):
        assert needle in steps, needle
    assert "复制" in steps


# PDF 纸张、边距和缩放参数


def test_choice_key_maps_every_label_back_to_its_key():
    """将纸张选项的中文标签转换为 pdf_opts 使用的配置键。"""
    keys = list(pdf_opts.PAPER_LABELS)
    for key in keys:
        assert gui._choice_key(pdf_opts.PAPER_LABELS, keys, pdf_opts.PAPER_LABELS[key]) == key


def test_choice_key_falls_back_to_the_first_entry():
    """无法识别下拉框文本时使用默认选项。"""
    keys = list(pdf_opts.MARGIN_PRESETS)
    assert gui._choice_key(pdf_opts.MARGIN_PRESETS, keys, "窄边距（乱写的）") == keys[0]


def test_choice_text_shows_the_label_and_survives_a_broken_config():
    assert gui._choice_text(pdf_opts.PAPER_LABELS, "a4", "兜底") == pdf_opts.PAPER_LABELS["a4"]
    assert gui._choice_text(pdf_opts.PAPER_LABELS, "b5", "兜底") == "兜底"


def test_scale_text_never_shows_float_noise():
    """显示缩放比例时省略小数末尾多余的零，避免显示浮点误差。"""
    assert gui._scale_text("1.0") == "1"
    assert gui._scale_text(0.8) == "0.8"
    assert gui._scale_text("坏值") == "1"
    assert gui._scale_text(None) == "1"


def test_pdf_scale_text_is_validated_by_pdf_opts():
    """按 pdf_opts 的规则校验缩放值，输入无效时保留原值。"""
    assert gui._pdf_scale_text(" 1.2 ", "1") == "1.2"
    assert gui._pdf_scale_text("0.5", "1") == "0.5"
    assert gui._pdf_scale_text("2.5", "1") == "1"
    assert gui._pdf_scale_text("abc", "1") == "1"
    assert gui._pdf_scale_text("", "1") == "1"


def test_pdf_margin_mm_text_keeps_good_values_and_original_text():
    assert gui._pdf_margin_mm_text(" 22.5 ", "") == "22.5"
    assert gui._pdf_margin_mm_text("0", "18") == "0"
    assert gui._pdf_margin_mm_text("51", "18") == "18", "超出 0~50 毫米"
    assert gui._pdf_margin_mm_text("abc", "18") == "18"
    assert gui._pdf_margin_mm_text("", "18") == "", "清空＝改回用左边的预设"


def test_pdf_page_ranges_text_normalizes_and_keeps_good_values():
    assert gui._pdf_page_ranges_text("1-3, 5", "") == "1-3,5"
    assert gui._pdf_page_ranges_text("5-2", "1-3") == "1-3"
    assert gui._pdf_page_ranges_text("", "1-3") == ""


# 设置对话框（无显示环境时跳过）


def _close(widget) -> None:
    try:
        if widget.winfo_exists():
            widget.destroy()
    except tk.TclError:  # pragma: no cover - 窗口已经没了
        pass


@pytest.fixture
def dialog_root():
    root = conftest.make_root()
    try:
        root.geometry("900x700+3000+3000")
        root.update()
        yield root
    finally:
        _close(root)


def _open_settings(root, settings) -> gui.SettingsDialog:
    dialog = gui.SettingsDialog(root, settings)
    root.update()
    return dialog


def test_settings_dialog_starts_from_a_clean_config(dialog_root, artifacts_dir):
    """旧配置缺少 PDF 选项时沿用网页样式、100% 缩放和背景。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    dialog = _open_settings(dialog_root, settings)
    try:
        assert dialog.pdf_paper_var.get() == pdf_opts.PAPER_LABELS["default"]
        assert dialog.pdf_orientation_var.get() == pdf_opts.ORIENTATION_LABELS["portrait"]
        assert dialog.pdf_margin_var.get() == pdf_opts.MARGIN_PRESETS["default"]
        assert dialog.pdf_margin_mm_var.get() == ""
        assert dialog.pdf_scale_var.get() == "1"
        assert dialog.pdf_pages_var.get() == ""
        assert dialog.pdf_background_var.get() is True
        notebook = next(
            child for outer in dialog.winfo_children() for child in outer.winfo_children()
            if child.winfo_class() == "TNotebook"
        )
        tabs = notebook.tabs()
        assert [notebook.tab(tab, "text") for tab in tabs] == ["网络", "缓存", "导出", "PDF 页面"]
        size = dialog.winfo_width(), dialog.winfo_height()
        for tab in tabs:
            notebook.select(tab)
            dialog_root.update()
            assert (dialog.winfo_width(), dialog.winfo_height()) == size
            for button in notebook.nametowidget(tab).winfo_children():
                if button.winfo_class() in {"TCheckbutton", "TButton"}:
                    assert button.winfo_width() + 1 >= button.winfo_reqwidth()
        assert dialog.winfo_height() < 680, "设置保存按钮必须留在最小主窗口的高度范围内"
    finally:
        _close(dialog)


def test_settings_dialog_saves_pdf_options_without_exporting(
    dialog_root, artifacts_dir, monkeypatch
):
    """保存设置时只写入配置，不启动导出。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    exported: list[tuple] = []
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: exported.append((a, k)))

    dialog = _open_settings(dialog_root, settings)
    try:
        dialog.pdf_paper_var.set(pdf_opts.PAPER_LABELS["a4"])
        dialog.pdf_orientation_var.set(pdf_opts.ORIENTATION_LABELS["landscape"])
        dialog.pdf_margin_var.set(pdf_opts.MARGIN_PRESETS["wide"])
        dialog.pdf_margin_mm_var.set("15.5")
        dialog.pdf_scale_var.set("0.75")
        dialog.pdf_pages_var.set("1-3, 7")
        dialog.pdf_background_var.set(False)
        dialog._save()
    finally:
        _close(dialog)

    assert dialog.saved is True
    assert settings.pdf_paper == "a4"
    assert settings.pdf_orientation == "landscape"
    assert settings.pdf_margin == "wide"
    assert settings.pdf_margin_mm == "15.5"
    assert settings.pdf_scale == "0.75"
    assert settings.pdf_page_ranges == "1-3,7"
    assert settings.pdf_background is False
    assert exported == []

    saved = json.loads((artifacts_dir / "config.json").read_text(encoding="utf-8"))
    assert saved["pdf_paper"] == "a4"
    assert saved["pdf_scale"] == "0.75"
    assert saved["pdf_background"] is False


def test_settings_dialog_keeps_good_values_when_the_input_is_bad(dialog_root, artifacts_dir):
    """输入无效时保留原有设置。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.pdf_scale = "0.8"
    settings.pdf_page_ranges = "1-3"
    settings.pdf_margin_mm = "18"

    dialog = _open_settings(dialog_root, settings)
    try:
        dialog.pdf_scale_var.set("飞快")
        dialog.pdf_pages_var.set("5-2")
        dialog.pdf_margin_mm_var.set("999")
        dialog._save()
    finally:
        _close(dialog)

    assert settings.pdf_scale == "0.8"
    assert settings.pdf_page_ranges == "1-3"
    assert settings.pdf_margin_mm == "18"


# 导出正文字号的保存与校验


def test_settings_dialog_starts_from_the_saved_font_size(dialog_root, artifacts_dir):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.export_font_size = 20

    dialog = _open_settings(dialog_root, settings)
    try:
        assert dialog.export_font_var.get() == "20"
    finally:
        _close(dialog)


def test_settings_dialog_saves_the_font_size(dialog_root, artifacts_dir):
    """将导出正文的字号写入配置文件。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")

    dialog = _open_settings(dialog_root, settings)
    try:
        dialog.export_font_var.set("22")
        dialog._save()
    finally:
        _close(dialog)

    assert settings.export_font_size == 22
    saved = json.loads((artifacts_dir / "config.json").read_text(encoding="utf-8"))
    assert saved["export_font_size"] == 22


@pytest.mark.parametrize("bad", ("abc", "", "9", "29", "0", "-4"))
def test_settings_dialog_keeps_a_good_font_size_when_the_input_is_bad(
    dialog_root, artifacts_dir, bad
):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.export_font_size = 16

    dialog = _open_settings(dialog_root, settings)
    try:
        dialog.export_font_var.set(bad)
        dialog._save()
    finally:
        _close(dialog)

    assert settings.export_font_size == 16


# 导出时的正文字号


def test_gui_export_passes_font_size_to_the_exporter(artifacts_dir, monkeypatch):
    """将正文字号传给导出器，并在日志中记录。"""
    _patch_gui_export(monkeypatch)
    recorded: list[dict] = []
    monkeypatch.setattr(
        gui, "create_exporter", lambda *a, **k: recorded.append(k) or _RecordingExporter()
    )
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.export_font_size = 20

    app = _FakeApp(settings, artifacts_dir / "out")
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])

    assert [kwargs["font_size"] for kwargs in recorded] == [20]
    assert any("正文字号：20 CSS 像素" in line for line in app.logs)


def test_gui_public_bog_export_does_not_prompt_for_xdao_login(artifacts_dir, monkeypatch):
    _patch_gui_export(monkeypatch)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = None
    app = _FakeApp(settings, artifacts_dir / "out")
    prompts = []
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: prompts.append(a))

    gui.App.start(app, ["https://bog.ac/t/12345678"])

    assert prompts == []
    assert app._exporting is True
    assert not any("前 100 页" in line for line in app.logs)


def test_gui_export_keeps_quiet_about_the_font_size_for_plain_text(
    artifacts_dir, monkeypatch
):
    """TXT 和 Markdown 导出不记录正文字号。"""
    _patch_gui_export(monkeypatch)
    recorded: list[dict] = []
    monkeypatch.setattr(
        gui, "create_exporter", lambda *a, **k: recorded.append(k) or _RecordingExporter()
    )
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    app = _FakeApp(settings, artifacts_dir / "out")
    monkeypatch.setattr(_FakeApp, "current_format", lambda self: "txt")
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])

    assert recorded, "导出主流程没跑起来"
    assert not any("正文字号" in line for line in app.logs)


# 界面字号与窗口重建


@pytest.fixture
def live_app(dialog_root, artifacts_dir, monkeypatch):
    """创建隐藏的主窗口，测试结束后销毁窗口并恢复全局字号比例。"""
    from xdao import theme

    _isolate_settings(monkeypatch, artifacts_dir)
    original = theme.FONT_SCALE
    try:
        app = gui.App(dialog_root, maintenance=False)
    except tk.TclError as exc:  # pragma: no cover - 取决于运行环境
        pytest.skip(f"没有可用的显示环境：{exc}")
    try:
        yield app
    finally:
        theme.set_font_scale(original)
        try:
            app.root.destroy()
        except tk.TclError:  # pragma: no cover - 已经拆了
            pass


def test_header_offers_every_font_scale_choice(live_app):
    from xdao import theme

    assert live_app._font_scale_var.get() == "标准"
    box = live_app._font_scale_box
    assert tuple(box.cget("values")) == tuple(label for label, _ in theme.FONT_SCALE_CHOICES)


def test_switching_the_font_scale_rebuilds_the_window(live_app):
    """切换字号后立即更新全局比例、配置、下拉框、左栏宽度和日志。"""
    from xdao import theme

    live_app.urls_text.insert("1.0", "https://www.nmbxd1.com/t/50000001")

    assert live_app.switch_font_scale(theme.font_scale_for_label("更大")) is True

    assert theme.FONT_SCALE == pytest.approx(1.3)
    assert live_app.settings.ui_font_scale == pytest.approx(1.3)
    assert live_app._font_scale_var.get() == "更大"
    assert theme.settings_column_width() > theme.SETTINGS_COLUMN_WIDTH
    assert "界面字号已切换为「更大」" in live_app.log_text.get("1.0", "end-1c")
    # 重建后保留已输入的串地址。
    assert "50000001" in live_app.urls_text.get("1.0", "end-1c")


def test_switching_to_the_same_scale_changes_nothing(live_app):
    assert live_app.switch_font_scale(1.0) is False


def test_font_scale_switch_is_refused_while_exporting(live_app, monkeypatch):
    """导出期间拒绝切换字号，避免重建界面打断进度和日志更新。"""
    from xdao import theme

    calls = _messagebox_calls(monkeypatch)
    live_app._exporting = True
    live_app._font_scale_var.set("特大")

    live_app._on_font_scale_selected()

    assert calls and calls[0][0] == "showinfo"
    assert live_app._font_scale_var.get() == "标准"
    assert theme.FONT_SCALE == 1.0


# 导出与监控互斥


def test_is_busy_tracks_both_flags(live_app):
    assert live_app.is_busy() is False
    live_app._exporting = True
    assert live_app.is_busy() is True
    live_app._exporting = False
    live_app._watching = True
    assert live_app.is_busy() is True


def test_start_is_refused_while_watching(live_app, monkeypatch):
    """监控期间阻止手动导出，避免同时写入文件。"""
    calls = _messagebox_calls(monkeypatch)
    live_app._watching = True
    live_app.urls_text.insert("1.0", "https://www.nmbxd1.com/t/50000001")

    live_app.start()

    assert calls and calls[0][0] == "showinfo"
    assert calls[0][1] == "任务进行中"
    assert "监控" in calls[0][2]
    # 导出未启动，停止标记也不应创建。
    assert live_app._exporting is False
    assert live_app._export_stop is None


def test_watching_is_refused_while_exporting(live_app, monkeypatch):
    calls = _messagebox_calls(monkeypatch)
    live_app._exporting = True

    live_app.start_watching(60.0)

    assert calls and calls[0][1] == "任务进行中"
    assert "导出" in calls[0][2]
    assert live_app._watching is False


def test_checking_watch_once_is_refused_while_exporting(live_app, monkeypatch):
    calls = _messagebox_calls(monkeypatch)
    live_app._exporting = True

    live_app.check_watch_once()

    assert calls and calls[0][1] == "任务进行中"


def test_watch_thread_end_clears_the_watching_flag(live_app):
    """监控线程退出后清除运行标记。"""
    live_app._watching = True
    live_app._watch_notifier = object()  # 监控结束后应清除通知器

    live_app.watch_queue.put(gui._WATCH_STOPPED)
    live_app._poll_watch()

    assert live_app._watching is False
    assert live_app._watch_notifier is None


# 使用同步线程和模拟抓取器、导出器测试 App.start()


class _SyncThread:
    """让后台任务在调用 start() 时同步执行。"""

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self) -> None:
        self._target()


def _messagebox_calls(monkeypatch) -> list[tuple[str, str, str]]:
    """替换阻塞式消息框，记录函数名、标题和正文。"""
    calls: list[tuple[str, str, str]] = []
    for name in ("showwarning", "showerror", "showinfo"):
        monkeypatch.setattr(
            gui.messagebox,
            name,
            lambda title, message, _name=name, **kw: calls.append((_name, title, message)),
        )
    return calls



class _FakeWidget:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def config(self, **kwargs) -> None:
        self.calls.append(("config", kwargs))

    def configure(self, **kwargs) -> None:
        self.calls.append(("configure", kwargs))

    def start(self, interval=None) -> None:
        self.calls.append(("start", interval))

    def stop(self) -> None:
        self.calls.append(("stop", None))

    def set_value(self, value, maximum) -> None:
        self.calls.append(("set_value", value, maximum))


class _FakeVar:
    def __init__(self, value) -> None:
        self._value = value

    def get(self):
        return self._value

    def set(self, value) -> None:
        self._value = value


class _FakeApp:
    """提供 App.start() 所需的主窗口接口。"""

    def __init__(self, settings, output_dir: Path) -> None:
        self.settings = settings
        self._exporting = False
        self._output_dir = None
        self._export_queue: queue.Queue = queue.Queue()
        self._last_failed: list[str] = []
        self.client = SimpleNamespace(image_cache_dir=None)
        self.start_button = _FakeWidget()
        self.retry_button = _FakeWidget()
        self._export_stop = None
        self.progress_bar = _FakeWidget()
        self.progress_var = _FakeVar("")
        self.scope_var = _FakeVar("all")
        self.until_floor_var = _FakeVar("")
        self.until_post_id_var = _FakeVar("")
        self.use_cache_var = _FakeVar(False)
        self.root = SimpleNamespace(after=lambda delay, func=None: None)
        self.logs: list[str] = []
        self._output = output_dir

    def log(self, message: str) -> None:
        self.logs.append(message)

    def prepare_export_dir(self):
        return self._output

    def persist_prefs(self) -> None:
        pass

    def apply_settings_to_client(self) -> None:
        pass

    def current_format(self) -> str:
        return "pdf"

    def parse_hashes(self) -> bool:
        return False

    def max_pages_limit(self) -> int:
        """使用默认页数上限。"""
        return 0

    def until_thread_id(self):
        """不限制截止串号。"""
        return None

    def current_cache_dir(self):
        return self._output

    def current_image_mode(self) -> str:
        return "embed"

    def _log_image_mode_note(self) -> None:
        """图片模式的回退提示由独立用例验证。"""

    def _resolved_output_dir(self) -> Path:
        """提供导出汇总弹窗显示的目录。"""
        return self._output

    def cancel_export(self) -> None:
        """导出期间的取消按钮回调。"""
        pass

    def _refuse_when_busy(self, doing: str) -> bool:
        """模拟主窗口空闲。"""
        return False

    def start(self, urls=None) -> None:
        """导出结束后恢复的开始按钮回调。"""
        pass

    def refresh_cache_info(self) -> None:
        pass

    def _set_export_controls(self, *, running: bool) -> None:
        """只记录导出状态，按钮行为由独立用例验证。"""
        self._exporting = running

    def _poll_export(self) -> None:
        """跳过 Tk 定时轮询，由测试读取导出队列。"""
        pass


class _FakeAppWithRange(_FakeApp):
    """为 App.start() 指定页数上限和截止串号。"""

    def __init__(self, settings, output_dir: Path, *, max_pages: int = 0, until=None) -> None:
        super().__init__(settings, output_dir)
        self._max_pages = max_pages
        self._until = until

    def max_pages_limit(self) -> int:
        return self._max_pages

    def until_thread_id(self):
        return self._until


class _RecordingExporter:
    """记录待写入的串，跳过文件写入。"""

    def __init__(self) -> None:
        self.saved: list[object] = []

    def save(self, thread, scope, path, include_hashes=False):
        self.saved.append(thread)
        return Path(path) / "结果.html"


def test_gui_export_passes_pdf_options_to_the_exporter(artifacts_dir, monkeypatch):
    """将 PDF 纸张和边距设置传给导出器，并在日志中记录。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.pdf_paper = "a4"
    settings.pdf_margin = "narrow"
    settings.pdf_scale = "0.8"
    settings.pdf_page_ranges = "1-3"
    recorded: list[dict] = []

    class _FakeExporter:
        def save(self, thread, scope, path, include_hashes=False):
            return path / "结果.pdf"

    def fake_create_exporter(*args, **kwargs):
        recorded.append(kwargs)
        return _FakeExporter()

    class _FakeFetcher:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def fetch(self, url, **kwargs):
            return SimpleNamespace(
                meta=SimpleNamespace(thread_id="12345678", title="测试串", po_hash="PO"),
                posts=[],
                reason="测试用抓取结果",
                retry_note="",
                cache_warning="",
            )

    monkeypatch.setattr(gui, "create_exporter", fake_create_exporter)
    monkeypatch.setattr(gui, "CachedThreadFetcher", _FakeFetcher)
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)

    app = _FakeApp(settings, artifacts_dir / "out")
    gui.App.start(app, ["https://www.nmbxd1.com/t/12345678"])

    assert recorded, "start() 必须真的走到导出器那一步"
    assert recorded[0]["pdf_options"] == pdf_opts.from_settings(settings)
    assert recorded[0]["pdf_options"].paper == "a4"
    assert recorded[0]["pdf_options"].margin == "narrow"
    assert any(line.startswith("PDF 设置：") for line in app.logs)


def test_gui_export_does_not_mention_pdf_options_when_they_are_default(
    artifacts_dir, monkeypatch
):
    """使用默认网页样式时省略 PDF 设置日志。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    class _FakeExporter:
        def save(self, thread, scope, path, include_hashes=False):
            return path / "结果.html"

    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: _FakeExporter())
    monkeypatch.setattr(
        gui,
        "CachedThreadFetcher",
        lambda *a, **k: SimpleNamespace(
            fetch=lambda url, **kwargs: SimpleNamespace(
                meta=SimpleNamespace(thread_id="1", title="测试串", po_hash="PO"),
                posts=[],
                reason="测试用抓取结果",
                retry_note="",
                cache_warning="",
            )
        ),
    )
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)

    app = _FakeApp(settings, artifacts_dir / "out")
    gui.App.start(app, ["https://www.nmbxd1.com/t/12345678"])

    assert not any("PDF 设置" in line for line in app.logs)
    assert any(line.startswith("导出目录：") for line in app.logs)


# 页数上限与截止串号


def _patch_gui_export(monkeypatch) -> list[tuple[str, dict]]:
    """模拟抓取和导出，记录每次抓取的网址和参数。"""
    calls: list[tuple[str, dict]] = []

    class RecordingFetcher:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def fetch(self, url, **kwargs):
            calls.append((url, kwargs))
            return SimpleNamespace(
                meta=SimpleNamespace(thread_id="50000001", title="测试串", po_hash="PO"),
                posts=[],
                reason="测试用抓取结果",
                retry_note="",
                cache_warning="",
            )

    exporter = _RecordingExporter()
    monkeypatch.setattr(gui, "CachedThreadFetcher", RecordingFetcher)
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: exporter)
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)
    return calls


def test_untils_hint_says_the_cutoff_thread_is_included():
    """范围提示说明默认页数和截止串号的边界。"""
    hint = gui.MAX_PAGES_HINT + gui.UNTIL_THREAD_ID_HINT
    assert "含截止串号" in hint
    assert "含" in gui.UNTIL_THREAD_ID_UNIT
    assert f"留空或填 0，最多 {gui.SAFETY_MAX_PAGES} 页" in hint and "不限" not in hint
    assert "跳过更大的串号" in hint


def test_max_pages_text_parses_user_input():
    """只有空值和零使用默认页数上限。"""
    for raw in ("", "  ", "0", " 00 "):
        assert gui._max_pages_text(raw) == 0
    assert gui._max_pages_text("12") == 12
    assert gui._max_pages_text(" 7 ") == 7
    for bad in ("abc", "-3", "1.5", "2页", "1_0", "²"):
        with pytest.raises(ValueError, match="最多页数"):
            gui._max_pages_text(bad)


def test_until_thread_text_keeps_parseable_values_only():
    """保留有效的串号和网址，避免把输入错误当作清空截止值。"""
    for raw in ("", "  ", "0", " 00 "):
        assert gui._until_thread_text(raw) == ""
    for raw in (
        "50000001", "https://www.nmbxd1.com/t/50000001", "https://bog.ac/t/7001/3",
        "https://www.nmbxd1.com/Forum/po/id/7001/page/4.html", "https://www.nmbxd1.com/m/t/7001?page=64",
    ):
        assert gui._until_thread_text(f" {raw} ") == raw
    assert gui._until_thread_text("https://bog.ac/t/12/3") == "12"
    for bad in (
        "不是网址", "abc123xyz", "7001串", "7001.5", "-1", "²", "https://example.com/t/7001",
        "https://www.nmbxd1.com/t/7001.5", "https://www.nmbxd1.com/t/7001串", "https://bog.ac/t/7001/0",
    ):
        with pytest.raises(ValueError, match="截止串号"):
            gui._until_thread_text(bad)


@pytest.mark.parametrize(("pages", "until", "field"), [
    ("2页", "", "最多页数"), ("-1", "", "最多页数"), ("1.5", "", "最多页数"),
    ("", "7001.5", "截止串号"), ("", "无效串号", "截止串号"),
])
def test_invalid_range_stops_before_login_or_directory_setup(live_app, monkeypatch, pages, until, field):
    calls = _patch_gui_export(monkeypatch)
    popped = _messagebox_calls(monkeypatch)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **kw: pytest.fail("校验失败时不应询问登录"))
    monkeypatch.setattr(live_app, "prepare_export_dir", lambda: pytest.fail("校验失败时不应创建目录"))
    live_app.max_pages_var.set(pages)
    live_app.until_thread_var.set(until)
    summary = live_app._advanced_toggle_var.get()
    assert field in summary and "无效" in summary and "已启用" not in summary

    live_app.start(["7001"])

    assert not live_app._exporting and not calls
    assert len(popped) == 1 and popped[0][0] == "showwarning" and field in popped[0][2]
    assert live_app._advanced_options_open
    entry = live_app.max_pages_entry if pages else live_app.until_thread_entry
    assert entry.get() == (pages or until) and entry.selection_present()


@pytest.mark.parametrize(("name", "value", "field"), [
    ("until_floor", "No.12345678", "截止楼层"), ("until_post_id", "#3210", "截止回复号"),
])
def test_post_limit_error_selects_offending_entry_before_fetch(live_app, monkeypatch, name, value, field):
    calls = _patch_gui_export(monkeypatch)
    warnings = _messagebox_calls(monkeypatch)
    getattr(live_app, name + "_var").set(value)
    assert f"{field}无效" in live_app._advanced_toggle_var.get()
    live_app.start(["7001001"])
    assert not live_app._exporting and not calls
    assert len(warnings) == 1 and field in warnings[0][2]
    assert live_app._advanced_options_open and getattr(live_app, name + "_entry").selection_present()


def test_post_limits_persist_only_valid_values_and_reach_each_fetch(live_app, artifacts_dir, monkeypatch):
    calls = _patch_gui_export(monkeypatch)
    live_app.settings.userhash = "TESTHASH"
    live_app.output_var.set(str(artifacts_dir))
    live_app.until_floor_var.set("#3210")
    live_app.until_post_id_var.set("No.12345678")
    live_app.until_thread_var.set("7001002")
    live_app.start(["7001001", "7001002", "7001003"])
    expected = {"max_pages": 0, "until_floor": 3210, "until_post_id": 12345678}
    assert calls == [("7001001", expected), ("7001002", expected)]

    live_app.until_floor_var.set("#")
    live_app.until_post_id_var.set("No.")
    live_app.switch_font_scale(1.3)
    assert live_app.until_floor_var.get() == "#" and live_app.until_post_id_var.get() == "No."
    assert live_app.settings.until_floor == 3210 and live_app.settings.until_post_id == 12345678
    live_app.until_floor_var.set("")
    live_app.until_post_id_var.set("0")
    live_app.persist_prefs()
    assert live_app.settings.until_floor == live_app.settings.until_post_id == 0


def test_range_summary_and_prefs_follow_valid_inputs_across_rebuild(live_app):
    url = "https://bog.ac/t/7001/3"
    live_app.max_pages_var.set("7")
    live_app.until_thread_var.set(url)
    assert live_app.validate_export_range() == (7, 7001)
    summary = live_app._advanced_toggle_var.get()
    assert "最多 7 页" in summary and "截止串号 7001" in summary
    live_app.persist_prefs()

    live_app.max_pages_var.set("2页")
    live_app.until_thread_var.set("7001串")
    live_app.switch_font_scale(1.3)
    assert live_app.settings.max_pages == 7 and live_app.settings.until_thread_id == url
    assert live_app.max_pages_var.get() == "2页" and live_app.until_thread_var.get() == "7001串"
    assert "无效" in live_app._advanced_toggle_var.get()

    for raw in ("", "0", " 00 "):
        live_app.max_pages_var.set(raw)
        live_app.until_thread_var.set(raw)
        assert live_app.validate_export_range() == (0, None)
        label = live_app._advanced_toggle_var.get()
        assert "已启用" not in label and "无效" not in label
        live_app.persist_prefs()
        assert live_app.settings.max_pages == 0 and live_app.settings.until_thread_id == ""


def test_app_reads_the_range_inputs_from_its_own_variables():
    """从界面输入框读取页数上限和截止串号。"""

    class Stub:
        max_pages_var = SimpleNamespace(get=lambda: "9")
        until_thread_var = SimpleNamespace(get=lambda: "https://www.nmbxd1.com/t/50000001")

    assert gui.App.max_pages_limit(Stub()) == 9
    assert gui.App.until_thread_id(Stub()) == 50000001

    class Empty:
        max_pages_var = SimpleNamespace(get=lambda: "")
        until_thread_var = SimpleNamespace(get=lambda: "")

    assert gui.App.max_pages_limit(Empty()) == 0
    assert gui.App.until_thread_id(Empty()) is None


def test_gui_export_passes_max_pages_to_the_fetcher(artifacts_dir, monkeypatch):
    """将界面中填写的页数上限传给抓取器。"""
    calls = _patch_gui_export(monkeypatch)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    app = _FakeAppWithRange(settings, artifacts_dir / "out", max_pages=3)
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])

    assert [kwargs["max_pages"] for _, kwargs in calls] == [3]
    assert any("最多 3 页" in line for line in app.logs)


def test_gui_export_reports_default_safety_limit(artifacts_dir, monkeypatch):
    """未指定页数时，日志显示抓取器使用的默认上限。"""
    calls = _patch_gui_export(monkeypatch)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    app = _FakeAppWithRange(settings, artifacts_dir / "out", max_pages=0)
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])

    assert [kwargs["max_pages"] for _, kwargs in calls] == [0]
    assert any(f"默认最多 {gui.SAFETY_MAX_PAGES} 页" in line for line in app.logs)


def test_gui_export_skips_threads_after_the_cutoff(artifacts_dir, monkeypatch):
    """抓取串号小于或等于截止值的串，跳过超出上限的串。"""
    calls = _patch_gui_export(monkeypatch)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    app = _FakeAppWithRange(settings, artifacts_dir / "out", until=7003)
    gui.App.start(
        app,
        [
            "https://www.nmbxd1.com/t/7001",
            "https://www.nmbxd1.com/t/7003",
            "https://www.nmbxd1.com/t/7005",
        ],
    )

    assert [url for url, _ in calls] == [
        "https://www.nmbxd1.com/t/7001",
        "https://www.nmbxd1.com/t/7003",
    ]
    assert any("含上限" in line for line in app.logs)
    assert any("跳过 1 个超出上限的串" in line for line in app.logs)


def test_gui_export_warns_when_the_cutoff_blocks_every_thread(
    artifacts_dir, monkeypatch
):
    """所有串号超过上限时，提示截止串号包含在导出范围内并停止抓取。"""
    calls = _patch_gui_export(monkeypatch)
    popped = _messagebox_calls(monkeypatch)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    gui.App.start(
        _FakeAppWithRange(settings, artifacts_dir / "out", until=7003),
        ["https://www.nmbxd1.com/t/7005"],
    )

    assert calls == []
    assert popped and popped[0][0] == "showwarning"
    assert "小于或等于截止串号" in popped[0][2]
    assert "调大或清空「截止串号」" in popped[0][2]


def test_retry_failed_logs_only_items_admitted_by_the_cutoff(artifacts_dir, monkeypatch):
    calls = _patch_gui_export(monkeypatch)
    dialogs = _messagebox_calls(monkeypatch)
    settings = AppSettings(_path=artifacts_dir / "config.json", userhash="TESTHASH")
    app = _FakeAppWithRange(settings, artifacts_dir, until=7001)
    app.start = lambda urls, **kwargs: gui.App.start(app, urls, **kwargs)
    app._last_failed = ["7002", "7003"]

    gui.App.retry_failed(app)
    assert dialogs and not calls
    assert not any("重试" in line for line in app.logs)
    assert app._last_failed == ["7002", "7003"]

    app._until = 7002
    gui.App.retry_failed(app)
    assert [url for url, _ in calls] == ["7002"]
    retry_logs = [line for line in app.logs if "重试" in line]
    assert len(retry_logs) == 1 and "1 个" in retry_logs[0]
    assert gui._log_tone(retry_logs[0]) == "info"


class _FakeWatchApp:
    """为单轮检查与持续监控提供主窗口状态。"""

    def __init__(self, settings, output_dir: Path, target) -> None:
        self.settings = settings
        self.client = SimpleNamespace(image_cache_dir=None)
        self.output_var = _FakeVar(str(output_dir))
        self.use_cache_var = _FakeVar(False)
        self.watch_targets = [target]
        self.watch_queue: queue.Queue = queue.Queue()

    def persist_prefs(self) -> None:
        pass

    def apply_settings_to_client(self) -> None:
        pass

    def current_cache_dir(self):
        return Path(self.output_var.get()) / ".cache"

    def log(self, message: str) -> None:
        pass

    def _refuse_when_busy(self, doing: str) -> bool:
        """模拟主窗口空闲。"""
        return False

    def _poll_watch(self) -> None:
        """跳过 Tk 定时轮询。"""


@pytest.mark.parametrize('once', [True, False])
def test_watch_uses_current_cache_choice_on_the_same_client(artifacts_dir, monkeypatch, once):
    from xdao.watcher import WatchResult

    app = _FakeWatchApp(AppSettings(_path=artifacts_dir / 'config.json'), artifacts_dir, gui.WatchTarget('7001'))
    app.notify_var = _FakeVar(False)
    app.persist_watch_targets = app.refresh_watch_status = lambda: None
    calls = []

    def check(client, *args, **kwargs):
        calls.append((kwargs.get('use_cache'), kwargs['cache_dir'], client.image_cache_dir))
        return WatchResult(app.watch_targets[0])

    monkeypatch.setattr(gui, 'check_once' if once else 'watch_forever', check)
    monkeypatch.setattr(gui.threading, 'Thread', _SyncThread)
    for index, enabled in enumerate((True, False, True)):
        app._watching = False
        app.output_var.set(str(artifacts_dir / str(index)))
        app.use_cache_var.set(enabled)
        if once:
            assert gui.App.check_watch_once(app)
        else:
            gui.App.start_watching(app, 60)
        cache = app.current_cache_dir()
        assert calls == [(enabled, cache, cache / 'images' if enabled else None)]
        calls.clear()


def test_gui_watch_check_hands_pdf_options_to_every_check(artifacts_dir, monkeypatch):
    """单轮监控检查沿用 PDF 纸张和边距设置。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.pdf_paper = "a3"
    settings.pdf_margin = "none"
    settings.pdf_browser = "C:/假浏览器.exe"
    calls: list[dict] = []

    def fake_check(client, target, output_dir, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(target=target, error="", exported=None)

    monkeypatch.setattr(gui, "check_once", fake_check)
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)

    app = _FakeWatchApp(settings, artifacts_dir / "out", gui.WatchTarget("7001", format_key="pdf"))
    gui.App.check_watch_once(app)

    assert calls, "检查一轮都没跑"
    options = calls[0]["pdf_options"]
    assert (options.paper, options.margin) == ("a3", "none")
    assert calls[0]["browser_path"] == "C:/假浏览器.exe"

# 监控列表与导入导出


class _WatchApp:
    """提供监控列表窗口需要的主窗口接口。"""

    def __init__(self, settings, targets, root=None) -> None:
        self.settings = settings
        self.watch_targets = list(targets)
        self.persisted = 0
        self._watching = False
        self.root = root

    def persist_watch_targets(self) -> None:
        self.settings.watch_targets = [t.to_dict() for t in self.watch_targets]
        self.persisted += 1

    def refresh_watch_status(self) -> None:
        pass

    def _collect_urls(self):
        return []

    def stop_watching(self) -> None:
        self._watching = False

    def start_watching(self, interval, verify_cached) -> None:  # pragma: no cover
        self._watching = True


def _open_watch(root, app) -> gui.WatchDialog:
    app.root = root
    dialog = gui.WatchDialog(app)
    root.update()
    return dialog


class _AddTargetApp(_WatchApp):
    """为从输入框添加监控项提供当前设置。"""

    def __init__(self, settings, targets, root=None, max_pages: int = 5) -> None:
        super().__init__(settings, targets, root)
        self._max_pages = max_pages
        self.scope_var = _FakeVar("all")
        self.until_floor_var = _FakeVar("")
        self.until_post_id_var = _FakeVar("")

    def _collect_urls(self):
        return ["https://www.nmbxd1.com/t/7001337"]

    def current_format(self) -> str:
        return "html"

    def parse_hashes(self):
        return []

    def current_image_mode(self) -> str:
        return "url"

    def max_pages_limit(self) -> int:
        return self._max_pages

    def until_thread_id(self):
        return None


def test_watch_dialog_add_from_input_snapshots_current_settings(dialog_root, artifacts_dir):
    """添加监控项时保存当前图片模式和页数上限。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _AddTargetApp(settings, [], dialog_root, max_pages=5)
    dialog = _open_watch(dialog_root, app)
    dialog._add_from_input()
    dialog_root.update_idletasks()

    assert len(app.watch_targets) == 1
    target = app.watch_targets[0]
    assert target.thread_id == 7001337
    assert target.max_pages == 5
    assert target.image_mode == "url"
    assert app.persisted == 1


def test_watch_dialog_shows_the_page_cap_in_the_table(dialog_root, artifacts_dir):
    """监控列表只为设有页数上限的条目显示「最多 N 页」。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(
        settings,
        [
            gui.WatchTarget("7001234", format_key="html", max_pages=7),
            gui.WatchTarget("7002000", format_key="html"),
        ],
        dialog_root,
    )
    dialog = _open_watch(dialog_root, app)
    dialog_root.update_idletasks()
    rows = [dialog.tree.item(iid, "values") for iid in dialog.tree.get_children()]
    assert "最多 7 页" in rows[0][1]
    assert "最多" not in rows[1][1]


def test_watch_dialog_names_the_hash_filtered_and_po_only_scopes(dialog_root, artifacts_dir):
    """范围列区分指定饼干、仅 PO 发言和全部发言。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(
        settings,
        [
            gui.WatchTarget("7001234", format_key="html", include_hashes=["abc123"]),
            gui.WatchTarget("7002000", format_key="html", scope="po"),
            gui.WatchTarget("7003000", format_key="html"),
        ],
        dialog_root,
    )
    dialog = _open_watch(dialog_root, app)
    dialog_root.update_idletasks()
    rows = [dialog.tree.item(iid, "values") for iid in dialog.tree.get_children()]
    assert [row[1] for row in rows] == ["指定饼干", "仅 PO", "全部"]


def test_watch_dialog_exports_the_list_to_the_chosen_file(dialog_root, artifacts_dir, monkeypatch):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(
        settings,
        [gui.WatchTarget("https://www.nmbxd1.com/t/7001234", format_key="txt")],
    )
    out = artifacts_dir / "监控列表.json"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: str(out))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: None)

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._export_list()
        assert "已导出 1 个监控串" in dialog.status_var.get()
    finally:
        _close(dialog)

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert [t["thread_id"] for t in payload["targets"]] == [7001234]
    assert payload["targets"][0]["hashes"] == []


def test_watch_dialog_export_of_an_empty_list_changes_nothing(dialog_root, artifacts_dir, monkeypatch):
    """监控列表为空时跳过导出。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [])
    asked: list = []
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: asked.append(k) or "")
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: None)

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._export_list()
    finally:
        _close(dialog)

    assert asked == [], "空列表不该弹出保存对话框"


def test_watch_dialog_import_merges_and_persists(dialog_root, artifacts_dir, monkeypatch):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [gui.WatchTarget("7001111")])
    source = artifacts_dir / "来.json"
    source.write_text(
        json.dumps({"targets": [{"url_or_id": "7002222"}, {"url_or_id": "7003333"}]}),
        encoding="utf-8",
    )
    shown: list[str] = []
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(source))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, text, **k: shown.append(text))

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._import_list()
        assert "导入完成" in dialog.status_var.get()
        assert [t.thread_id for t in app.watch_targets] == [7001111, 7002222, 7003333]
        assert app.persisted == 1, "导入之后必须写回配置，否则关掉窗口就白导了"
    finally:
        _close(dialog)

    assert settings.watch_targets[1]["url_or_id"] == "7002222"
    assert shown and "新增 2 条" in shown[0]


def test_watch_dialog_import_shows_why_entries_were_skipped(dialog_root, artifacts_dir, monkeypatch):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [])
    source = artifacts_dir / "来.json"
    source.write_text(
        json.dumps({"targets": [{"url_or_id": "7002222", "format_key": "docx"}]}),
        encoding="utf-8",
    )
    shown: list[str] = []
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(source))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, text, **k: shown.append(text))

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._import_list()
    finally:
        _close(dialog)

    assert shown and "导出格式无效：docx" in shown[0]
    assert app.watch_targets == []


def test_watch_dialog_import_of_a_broken_file_shows_an_error(dialog_root, artifacts_dir, monkeypatch):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [])
    broken = artifacts_dir / "坏.json"
    broken.write_text("不是 JSON", encoding="utf-8")
    errors: list[str] = []
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(broken))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, text, **k: errors.append(text))

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._import_list()
    finally:
        _close(dialog)

    assert errors and "不是有效的 JSON" in errors[0]
    assert app.persisted == 0, "导入失败不该动配置"

def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


def _text_of(widget) -> str:
    try:
        return str(widget.cget("text"))
    except tk.TclError:  # pragma: no cover - 不是所有控件都有 text
        return ""


def _content_root(dialog):
    """监控列表外层同时管理标题、弹性表格和固定底栏。"""
    children = dialog.winfo_children()
    assert len(children) == 1, "监控窗口必须只有一个外层容器"
    outer = children[0]
    assert [type(child) for child in outer.winfo_children()] == [gui.ttk.Label, gui.ttk.Frame, gui.Card]
    return outer


def test_watch_dialog_leaves_room_for_every_row(dialog_root, artifacts_dir):
    """检查当前 Tk 缩放下窗口能否容纳所有控件。其他 DPI 下的请求高度可能不同。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [gui.WatchTarget("7001234")])

    dialog = _open_watch(dialog_root, app)
    try:
        for _ in range(10):
            dialog_root.update()
        assert dialog.winfo_height() > 1, "对话框没量到尺寸"
        content = _content_root(dialog)
        needed = content.winfo_reqheight()
        room = content.winfo_height()
        assert needed > 100, f"内容高度量得不对劲（{needed}）"
        assert needed <= room, f"窗口装不下监控列表的内容（需要 {needed}，只给了 {room}）"
    finally:
        _close(dialog)


def test_watch_dialog_shows_import_export_on_their_own_row(dialog_root, artifacts_dir):
    """导入和导出按钮单独占一行，位于底部操作栏上方。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [])

    dialog = _open_watch(dialog_root, app)
    try:
        for _ in range(10):
            dialog_root.update()
        rows: dict[int, set[str]] = {}
        for widget in _walk(dialog):
            text = _text_of(widget)
            if text in {"开始监控", "关闭", "立即检查一次", "导出列表", "导入列表", "移除选中"}:
                rows.setdefault(widget.winfo_rooty(), set()).add(text)
        assert len(rows) >= 3, f"按钮挤成了 {len(rows)} 行：{rows}"
        by_y = [rows[key] for key in sorted(rows)]
        last, before_last = by_y[-1], by_y[-2]
        assert "开始监控" in last, f"最底下那行应当是开始监控：{by_y}"
        assert {"导出列表", "导入列表"} <= before_last, f"导入/导出应当单独占一行：{by_y}"
        assert "移除选中" not in before_last, f"导入/导出又挤回添加那一行了：{by_y}"
    finally:
        _close(dialog)


def test_watch_dialog_has_both_list_io_buttons(dialog_root, artifacts_dir):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [])

    dialog = _open_watch(dialog_root, app)
    try:
        labels = {_text_of(w) for w in _walk(dialog)}
    finally:
        _close(dialog)

    assert "导出列表" in labels
    assert "导入列表" in labels


# 环境自检


class _SelftestApp:
    """提供自检对话框所需的主窗口接口。"""

    def __init__(self, root) -> None:
        self.root = root
        self.logged: list[str] = []

    def log(self, message: str) -> None:
        self.logged.append(message)


def _isolate_settings(monkeypatch, artifacts_dir) -> None:
    """让自检从临时目录加载设置，避免读取用户配置。"""
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(artifacts_dir / key))
    monkeypatch.setattr("tempfile.tempdir", str(artifacts_dir))
    monkeypatch.setattr(
        AppSettings,
        "load",
        classmethod(lambda cls: cls(_path=artifacts_dir / "config.json")),
    )


def _open_selftest(root, app) -> gui.SelftestDialog:
    dialog = gui.SelftestDialog(app)
    dialog.update()
    return dialog


def test_selftest_dialog_survives_a_broken_config(
    dialog_root, artifacts_dir, monkeypatch
):
    """配置目录不可写时仍应显示完整的自检报告。"""
    from xdao import preflight

    _isolate_settings(monkeypatch, artifacts_dir)
    monkeypatch.setattr(preflight, "can_write_dir", lambda directory: False)
    app = _SelftestApp(dialog_root)

    dialog = _open_selftest(dialog_root, app)
    try:
        content = dialog.text.get("1.0", "end")
    finally:
        _close(dialog)

    assert "[失败] 配置目录" in content
    assert "自检未通过" in content
    assert "程序版本" in content, "对话框没打抬头"


def test_selftest_dialog_uses_current_output_and_cache_paths(dialog_root, artifacts_dir, monkeypatch):
    _isolate_settings(monkeypatch, artifacts_dir)
    monkeypatch.setattr("xdao.preflight.find_browser", lambda *args: None)
    app = _SelftestApp(dialog_root)
    app.settings = AppSettings(_path=artifacts_dir / "config.json")
    output = artifacts_dir / "当前目录"
    app.output_var = tk.StringVar(master=dialog_root, value=str(output))
    dialog = _open_selftest(dialog_root, app)
    try:
        assert str(output / ".cache") in dialog.text.get("1.0", "end")
        app.settings.cache_dir = str(artifacts_dir / "指定缓存")
        dialog._run_local()
        assert app.settings.cache_dir in dialog.text.get("1.0", "end")
        assert not app.settings._path.exists()
    finally:
        _close(dialog)


def test_selftest_dialog_grows_with_the_window(dialog_root, artifacts_dir, monkeypatch):
    """自检报告文本区随窗口高度伸缩。"""
    _isolate_settings(monkeypatch, artifacts_dir)
    app = _SelftestApp(dialog_root)
    dialog = _open_selftest(dialog_root, app)
    try:
        dialog.geometry("660x620")
        dialog.update()
        tall = dialog.text.winfo_height()
        dialog.geometry("660x400")
        dialog.update()
        short = dialog.text.winfo_height()
    finally:
        _close(dialog)

    assert tall > 400, f"窗口 620 高时文本区只有 {tall}px"
    assert short < tall, f"窗口变矮文本区没跟着缩：{short} vs {tall}"


def test_selftest_dialog_copy_puts_the_report_on_the_clipboard(
    dialog_root, artifacts_dir, monkeypatch
):
    _isolate_settings(monkeypatch, artifacts_dir)
    app = _SelftestApp(dialog_root)
    dialog = _open_selftest(dialog_root, app)
    clipboard = ["原有内容"]
    monkeypatch.setattr(dialog, "clipboard_clear", clipboard.clear)
    monkeypatch.setattr(dialog, "clipboard_append", clipboard.append)
    try:
        expected = dialog.text.get("1.0", "end").strip()
        dialog._copy()
        status = dialog.status_var.get()
    finally:
        _close(dialog)

    assert "已复制" in status and "个人信息" in status
    assert "自检" in expected and "配置文件" in expected
    assert clipboard == [expected]
    assert app.logged, "自检结果没有写进运行日志"


def _wait_until(root, predicate, timeout: float = 20.0) -> bool:
    """在主线程调用 Tk 的 update()，直到满足条件或超时。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def test_selftest_dialog_has_a_way_to_find_out_if_the_browser_even_starts(
    dialog_root, artifacts_dir, monkeypatch
):
    """用模拟浏览器和本地服务验证启动、响应测试和界面结果。"""
    from http.server import HTTPServer

    from .test_browser_check import _VersionHandler, _fake_browser

    from xdao import browser_check, browser_login

    _isolate_settings(monkeypatch, artifacts_dir)
    server = HTTPServer(("127.0.0.1", 0), _VersionHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    info = _fake_browser(artifacts_dir, "live", str(port))
    monkeypatch.setattr(
        browser_login, "find_browser", lambda explicit=None, env=None: info
    )
    monkeypatch.setattr(
        browser_check, "find_browser", lambda explicit=None, env=None: info
    )
    # 即使模拟浏览器意外失败，也不能回退到本机安装的浏览器。
    monkeypatch.setattr(browser_check, "browser_candidates", lambda head: [head])
    gate = threading.Event()
    # 替换前保存原函数，避免 gated_check 递归调用自身。
    real_check = browser_check.check_all

    def gated_check(*args, **kwargs):
        report = real_check(*args, **kwargs)
        gate.wait(20.0)  # 等主线程读取按钮状态后再返回结果
        return report

    monkeypatch.setattr(browser_check, "check_all", gated_check)
    app = _SelftestApp(dialog_root)
    dialog = _open_selftest(dialog_root, app)
    try:
        labels = {_text_of(w) for w in _walk(dialog)}
        dialog._run_browser_check()
        dialog.update_idletasks()
        busy_text = dialog.browser_button.instate(["disabled"])
        busy_status = dialog.status_var.get()
        gate.set()
        got = _wait_until(dialog_root, lambda: "响应正常" in dialog.text.get("1.0", "end"))
        content = dialog.text.get("1.0", "end")
        ready = dialog.browser_button.instate(["!disabled"])
    finally:
        gate.set()
        _close(dialog)
        server.shutdown()
        server.server_close()

    assert "测试浏览器" in labels
    assert busy_text is True, "测试期间应禁用按钮，防止重复启动"
    assert "正在测试浏览器" in busy_status
    assert "不会登录 X 岛" in content
    assert got, f"没等到浏览器结论：{content!r}"
    assert "[通过] 假浏览器" in content
    assert "假浏览器" in content
    assert ready, "跑完了按钮该恢复"
    assert any("假浏览器 已通过启动和响应测试" in line for line in app.logged), app.logged


def test_selftest_browser_check_says_so_when_the_probe_itself_blows_up(
    dialog_root, artifacts_dir, monkeypatch
):
    """自检窗口显示浏览器探测过程中的异常。"""
    from xdao import browser_check

    _isolate_settings(monkeypatch, artifacts_dir)

    def boom(*args, **kwargs):
        raise RuntimeError("探测炸了")

    monkeypatch.setattr(browser_check, "check_all", boom)
    app = _SelftestApp(dialog_root)
    dialog = _open_selftest(dialog_root, app)
    try:
        dialog._run_browser_check()
        got = _wait_until(dialog_root, lambda: "探测炸了" in dialog.text.get("1.0", "end"))
        content = dialog.text.get("1.0", "end")
        ready = dialog.browser_button.instate(["!disabled"])
    finally:
        _close(dialog)

    assert got, f"没等到出错说明：{content!r}"
    assert "[失败] 浏览器测试出错" in content
    assert ready, "出错也要把按钮放开"


# 检查更新


class _FakeUpdateButton:
    def __init__(self) -> None:
        self.text = "检查更新"

    def config(self, **kwargs) -> None:
        if "text" in kwargs:
            self.text = kwargs["text"]

    def winfo_exists(self) -> bool:
        return True


class _UpdateApp:
    """沿用 App 的更新检查和升级逻辑，模拟其余窗口接口。"""

    def __init__(self, root) -> None:
        self.root = root
        self.logged: list[str] = []
        self._update_result = None
        self._update_button = _FakeUpdateButton()
        self._checking_update = True
        self._update_queue = queue.Queue()
        # 升级状态与消息队列
        self._upgrading = False
        self._upgrade_spawned = False
        self._upgrade_queue = queue.Queue()
        self.upgrades_started: list[object] = []
        self.finished: list[tuple[bool, str, str]] = []
        self.quits: list[bool] = []

    def log(self, message: str) -> None:
        self.logged.append(message)

    def _start_upgrade(self, result) -> None:
        self.upgrades_started.append(result)

    def _upgrade_finish(self, ok: bool, message: str, action: str) -> None:
        """记录升级结果，避免弹窗或退出测试进程。"""
        self.finished.append((ok, message, action))
        self._upgrading = False

    _closing = False
    _update_view_active = gui.App._update_view_active
    _update_done = gui.App._update_done
    _poll_update = gui.App._poll_update
    _offer_download = gui.App._offer_download
    _upgrade_worker = gui.App._upgrade_worker
    _upgrade_progress = gui.App._upgrade_progress
    _upgrade_progress_text = gui.App._upgrade_progress_text
    _update_button_text = gui.App._update_button_text
    _end_self_for_upgrade = gui.App._end_self_for_upgrade


def _call_update_worker(app, monkeypatch, result) -> None:
    """同步执行后台检查和主线程的结果处理。"""
    from xdao import update_check

    monkeypatch.setattr(update_check, "check_for_update", lambda **kwargs: result)
    gui.App._update_worker(app, app._update_queue)
    gui.App._poll_update(app)


@pytest.mark.parametrize(
    ("first_tag", "fresh_tag", "should_offer"),
    [
        ("v9.0.1", "v9.0.2", True),  # 点「有新版本」时，只能用刚查到的包。
        ("v9.0.1", "v0.0.1", False),
        ("v9.0.1", None, False),
        ("v0.0.1", "v9.0.2", False),  # 点「检查更新」只显示结果。
    ],
)
def test_silent_update_reuses_cache_and_manual_check_refreshes(
    tmp_path, monkeypatch, first_tag, fresh_tag, should_offer
):
    from xdao import update_check

    cache = tmp_path / "updates.json"
    calls = []
    offered = []
    workers = []
    logged = []

    def fetch(**kwargs):
        tag = fresh_tag if calls else first_tag
        calls.append(tag)
        if tag is None:
            raise update_check.UpdateCheckError("离线")
        return update_check.ReleaseInfo(tag=tag, asset_url=f"https://example.invalid/{tag}.zip")

    class DeferredThread:
        def __init__(self, target, args, daemon):
            self.start = lambda: workers.append((target, args))

    def finish_request():
        target, args = workers.pop()
        target(*args)

    def run_callback(app):
        _, callback, args = app.root.after_calls.pop()
        callback(*args)

    def start_app():
        app = _bare_app(
            root=FakeRoot(), _update_button=_FakeUpdateButton(), _closing=False, _upgrading=False,
            _checking_update=False, _update_result=None, log=logged.append,
            _offer_download=offered.append,
        )
        app.check_update(silent=True)
        finish_request()
        run_callback(app)
        return app

    monkeypatch.setattr(gui, "threading", SimpleNamespace(Thread=DeferredThread))
    monkeypatch.setattr(update_check, "cache_path", lambda: cache)
    monkeypatch.setattr(update_check, "detect_proxy", lambda: "")
    monkeypatch.setattr(update_check, "fetch_latest", fetch)
    assert not start_app()._update_result.from_cache
    app = start_app()
    assert app._update_result.from_cache and calls == [first_tag]
    assert app._update_button.text == ("有新版本" if first_tag == "v9.0.1" else "检查更新")
    assert "缓存" not in logged[0] and "缓存" in logged[1]
    assert not offered

    app.check_update()
    run_callback(app)  # 第一次轮询时，网络请求还没有结束。
    assert app._checking_update
    finish_request()
    assert not offered  # 后台线程不能弹窗。
    run_callback(app)
    assert not app._checking_update and "缓存" not in logged[-1]
    assert calls == [first_tag, fresh_tag]
    assert not app._update_result.from_cache
    assert app._update_result.latest_version == (fresh_tag or "")
    assert offered == ([app._update_result] if should_offer else [])
    if should_offer:
        assert offered[0].asset_url == f"https://example.invalid/{fresh_tag}.zip"


def test_update_check_logs_the_newer_release_and_marks_the_button(
    dialog_root, monkeypatch
):
    from xdao import update_check

    app = _UpdateApp(dialog_root)
    result = update_check.UpdateResult(
        ok=True,
        newer=True,
        current="0.11.0",
        latest=update_check.ReleaseInfo(tag="v9.9.9", url="https://example.invalid/9"),
    )

    _call_update_worker(app, monkeypatch, result)

    assert app._checking_update is False
    assert app._update_button.text == "有新版本"
    assert any("9.9.9" in line for line in app.logged), "有新版本却没写进日志"


def test_update_check_says_being_current_without_marking_the_button(
    dialog_root, monkeypatch
):
    from xdao import update_check

    app = _UpdateApp(dialog_root)
    result = update_check.UpdateResult(ok=True, newer=False, current="0.11.0")

    _call_update_worker(app, monkeypatch, result)

    assert app._update_button.text == "检查更新"
    assert any("已是最新版本" in line for line in app.logged)
    assert app._update_result is result


def test_update_check_survives_a_broken_checker(dialog_root, monkeypatch):
    """检查更新时发生异常也要恢复按钮状态。"""
    app = _UpdateApp(dialog_root)
    app._update_button.config(text="检查中…")
    from xdao import update_check

    def boom(**kwargs):
        raise RuntimeError("天知道")

    monkeypatch.setattr(update_check, "check_for_update", boom)

    gui.App._update_worker(app, app._update_queue)
    gui.App._poll_update(app)

    assert app._checking_update is False
    assert app._update_button.text == "检查更新"


def test_app_schedules_one_update_check_after_startup():
    """主窗口启动后静默检查一次更新。"""
    import inspect
    import re

    from xdao.gui import App

    source = inspect.getsource(App.__init__)
    pattern = r"root\.after\(\s*\d+,\s*self\.check_update\(silent=True\)|root\.after\(\s*\d+,\s*lambda:\s*self\.check_update\(silent=True\)"
    assert re.search(pattern, source), "App 起来之后没有安排那次新版本检查"
    assert source.count("check_update(silent=True)") == 1, "启动时只该问一次"


def test_startup_sweeps_the_old_temp_profiles(monkeypatch):
    """启动时在后台清理异常退出后遗留在 %TEMP% 的浏览器资料目录。清理失败不影响启动。"""
    import inspect
    import re

    from xdao import browser_login
    from xdao.gui import App

    source = inspect.getsource(App.__init__)
    assert re.search(r"Thread\(target=self\._sweep_temp_profiles", source), (
        "启动时没有安排那次临时资料目录清扫"
    )

    calls: list[str] = []
    monkeypatch.setattr(
        browser_login,
        "sweep_stale_temp_profiles",
        lambda **kwargs: (calls.append("sweep"), 0)[1],
    )
    app = App.__new__(App)
    app._sweep_temp_profiles()
    assert calls == ["sweep"]

    def boom(**kwargs):
        raise OSError("被安全软件拦下了")

    monkeypatch.setattr(browser_login, "sweep_stale_temp_profiles", boom)
    app._sweep_temp_profiles()


def test_startup_sweeps_the_config_dir_spare_profiles_too(monkeypatch, tmp_path):
    """启动清理也覆盖配置目录下的备用浏览器资料目录。"""
    from xdao import browser_login
    from xdao.gui import App

    config_dir = tmp_path / "xdao-export"
    config_dir.mkdir()
    calls: list[Path] = []
    monkeypatch.setattr(browser_login, "sweep_stale_temp_profiles", lambda **kwargs: 0)
    monkeypatch.setattr(
        browser_login,
        "sweep_stale_fallback_profiles",
        lambda profile, **kwargs: (calls.append(Path(profile)), 0)[1],
    )
    app = App.__new__(App)
    app.settings = SimpleNamespace(config_path=str(config_dir / "config.json"))
    app._sweep_temp_profiles()
    assert calls == [browser_login.user_data_dir(config_dir)], (
        "要按配置目录算出持久资料目录，再用它去扫那族备用目录"
    )

    def boom(profile, **kwargs):
        raise OSError("被安全软件拦下了")

    monkeypatch.setattr(browser_login, "sweep_stale_fallback_profiles", boom)
    app._sweep_temp_profiles()


# 一键升级


def _newer_result(*, asset: bool = True):
    from xdao import update_check

    return update_check.UpdateResult(
        ok=True,
        newer=True,
        current="0.12.0",
        latest=update_check.ReleaseInfo(
            tag="v9.9.9",
            url="https://example.invalid/9",
            asset_url="https://example.invalid/9/xdao-export-v9.9.9-win64.zip" if asset else "",
            asset_name="xdao-export-v9.9.9-win64.zip" if asset else "",
            asset_size=11 * 1024 * 1024 if asset else 0,
        ),
    )


class _UpgradeSpy:
    """在临时目录模拟下载和解压，记录升级步骤，支持模拟下载异常和自检失败。"""

    def __init__(self, *, staging, test_ok=True, confirm=True, boom=False) -> None:
        from xdao import updater

        self.calls: list[str] = []
        self.staging = staging
        self.plans = [
            updater.UpgradePlan(True, "", staging / "app", staging / "app" / "xdao-export.exe", 4242)
        ]
        self.test_ok = test_ok
        self.confirm = confirm
        self.boom = boom
        self.spawned = False
        self.discarded: list[object] = []

    def plan_upgrade(self, **kwargs):
        self.calls.append("plan")
        return self.plans[0]

    def default_staging_root(self):
        return self.staging

    def detect_proxy(self):
        return ""

    def download_asset(self, url, target, **kwargs):
        self.calls.append("download")
        if self.boom:
            raise OSError("网络断了")
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(b"zip")
        if kwargs.get("progress"):
            kwargs["progress"](10, 100)

    def extract_payload(self, archive, into):
        self.calls.append("extract")
        Path(into).mkdir(parents=True, exist_ok=True)
        return Path(into)

    def payload_launcher(self, payload):
        return Path(payload) / "xdao-export.exe"

    def run_selftest(self, exe, **kwargs):
        self.calls.append("selftest")
        if self.test_ok:
            return True, "本机自检全部通过。"
        return False, "有 1 项没过：配置目录"

    def spawn_helper(self, plan, payload):
        self.calls.append("spawn")
        self.spawned = True

    def discard_staging(self, root=None):
        self.calls.append("discard")
        self.discarded.append(root)


def _drive_upgrade(app, result, monkeypatch, spy, *, agree=True, seconds=30.0):
    """在独立线程执行升级。二次确认时 decision.get() 会阻塞，需由主线程回复。"""
    import threading

    _patch_updater(monkeypatch, spy)
    # 拦截 os._exit，避免升级完成后终止 pytest 进程。
    monkeypatch.setattr(gui.os, "_exit", lambda code=0: None)
    worker = threading.Thread(target=app._upgrade_worker, args=(result, app._upgrade_queue))
    worker.daemon = True
    worker.start()
    messages: list[tuple] = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            message = app._upgrade_queue.get(timeout=1.0)
        except queue.Empty:
            if not worker.is_alive() and app._upgrade_queue.empty():
                break
            continue
        messages.append(message)
        kind, payload = message
        if kind == "confirm":
            payload[1].put(bool(agree))  # type: ignore[index]
        elif kind == "finish":
            break
    worker.join(timeout=5.0)
    assert not worker.is_alive(), "升级线程没退出来"
    # 在主线程回收 Tk 变量，避免在其他线程析构时触发 RuntimeError。
    gc.collect()
    time.sleep(0.2)
    gc.collect()
    return messages


def _patch_updater(monkeypatch, spy) -> None:
    from xdao import updater

    monkeypatch.setattr(updater, "plan_upgrade", spy.plan_upgrade)
    monkeypatch.setattr(updater, "default_staging_root", spy.default_staging_root)
    monkeypatch.setattr(updater, "detect_proxy", spy.detect_proxy)
    monkeypatch.setattr(updater, "download_asset", spy.download_asset)
    monkeypatch.setattr(updater, "extract_payload", spy.extract_payload)
    monkeypatch.setattr(updater, "payload_launcher", spy.payload_launcher)
    monkeypatch.setattr(updater, "run_selftest", spy.run_selftest)
    monkeypatch.setattr(updater, "spawn_helper", spy.spawn_helper)
    monkeypatch.setattr(updater, "discard_staging", spy.discard_staging)


def test_upgrade_worker_runs_the_whole_five_steps(dialog_root, tmp_path, monkeypatch):
    """升级包下载、解压、自检和二次确认后，保留暂存文件供升级助手使用。"""
    from xdao import updater

    app = _UpdateApp(dialog_root)
    spy = _UpgradeSpy(staging=tmp_path / updater.STAGING_DIR_NAME)

    messages = _drive_upgrade(app, _newer_result(), monkeypatch, spy)

    assert spy.calls[:5] == ["plan", "download", "extract", "selftest", "spawn"]
    assert spy.spawned is True
    assert app._upgrade_spawned is True, "交给帮手之后不能再删暂存（帮手要用）"
    assert spy.discarded == [], "已经交给帮手了，暂存不能删"
    kinds = [kind for kind, _ in messages]
    assert kinds[-1] == "finish"
    ok, message, action = messages[-1][1]
    assert ok is True
    assert action == "exit", "辅助进程等待主程序退出，得真的退"
    assert "9.9.9" in message


def test_upgrade_worker_keeps_the_old_copy_when_the_selftest_fails(
    dialog_root, tmp_path, monkeypatch
):
    """新版自检失败时保留现有版本并清理暂存目录。"""
    from xdao import updater

    app = _UpdateApp(dialog_root)
    spy = _UpgradeSpy(staging=tmp_path / updater.STAGING_DIR_NAME, test_ok=False)

    messages = _drive_upgrade(app, _newer_result(), monkeypatch, spy)

    assert "spawn" not in spy.calls, "自检未通过时不应启动升级进程。"
    assert app._upgrade_spawned is False
    assert spy.discarded == [spy.staging], "没换成，暂存要清掉"
    ok, message, _ = messages[-1][1]
    assert ok is False
    assert "已保留当前版本" in message


def test_upgrade_worker_does_not_swap_when_the_user_says_no(
    dialog_root, tmp_path, monkeypatch
):
    """二次确认时取消升级，清理暂存目录并保留现有版本。"""
    from xdao import updater

    app = _UpdateApp(dialog_root)
    spy = _UpgradeSpy(staging=tmp_path / updater.STAGING_DIR_NAME)

    messages = _drive_upgrade(app, _newer_result(), monkeypatch, spy, agree=False)

    assert "spawn" not in spy.calls
    assert spy.discarded == [spy.staging]
    ok, message, _ = messages[-1][1]
    assert ok is False
    assert "取消" in message


def test_upgrade_worker_survives_a_dead_network(dialog_root, tmp_path, monkeypatch):
    from xdao import updater

    app = _UpdateApp(dialog_root)
    spy = _UpgradeSpy(staging=tmp_path / updater.STAGING_DIR_NAME, boom=True)

    messages = _drive_upgrade(app, _newer_result(), monkeypatch, spy)

    assert "spawn" not in spy.calls
    assert spy.discarded == [spy.staging]
    ok, message, _ = messages[-1][1]
    assert ok is False
    assert "网络断了" in message, "失败原因要如实写出来"


def test_upgrade_worker_stops_when_the_release_has_no_package(
    dialog_root, tmp_path, monkeypatch
):
    """缺少免安装包时提示手动下载。"""
    from xdao import updater

    app = _UpdateApp(dialog_root)
    spy = _UpgradeSpy(staging=tmp_path / updater.STAGING_DIR_NAME)

    messages = _drive_upgrade(app, _newer_result(asset=False), monkeypatch, spy)

    assert spy.calls == ["plan", "discard"]
    assert spy.discarded == [spy.staging]
    ok, message, _ = messages[-1][1]
    assert ok is False
    assert "手动下载" in message


def test_upgrade_progress_asks_once_more_before_swapping(dialog_root, monkeypatch):
    """自检通过后再次确认升级，将用户的选择发回工作线程。"""
    app = _UpdateApp(dialog_root)
    ask = {"called": 0}

    def fake_ask(*args, **kwargs):
        ask["called"] += 1
        return True

    monkeypatch.setattr(gui.messagebox, "askyesno", fake_ask)
    decision: queue.Queue = queue.Queue()

    keep_going = app._upgrade_progress("confirm", ("v9.9.9", decision))

    assert keep_going is True
    assert ask["called"] == 1
    assert decision.get() is True


def test_upgrade_progress_records_a_cancel(dialog_root, monkeypatch):
    app = _UpdateApp(dialog_root)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: False)
    decision: queue.Queue = queue.Queue()

    assert app._upgrade_progress("confirm", ("v9.9.9", decision)) is True
    assert decision.get() is False
    assert any("取消" in line for line in app.logged)


def test_upgrade_progress_finishes_and_stops_polling(dialog_root):
    app = _UpdateApp(dialog_root)
    app._upgrading = True

    assert app._upgrade_progress("finish", (False, "没换成", "")) is False
    assert app.finished == [(False, "没换成", "")]
    assert app._upgrading is False


def test_upgrade_progress_text_shows_a_percentage(dialog_root):
    app = _UpdateApp(dialog_root)

    app._upgrade_progress_text((512, 1024))

    assert app._update_button.text == "升级中 50%"


def test_upgrade_progress_text_falls_back_to_kilobytes(dialog_root):
    app = _UpdateApp(dialog_root)

    app._upgrade_progress_text((2048,))

    assert app._update_button.text == "升级中 2 KB"


def test_upgrade_progress_text_ignores_junk(dialog_root):
    """忽略格式无效的升级进度消息。"""
    app = _UpdateApp(dialog_root)

    app._upgrade_progress_text("不知道这是什么")
    app._upgrade_progress_text(())


def test_end_self_for_upgrade_quits_the_loop_and_ends_the_process(
    dialog_root, monkeypatch
):
    """升级助手等待原进程退出。root.quit() 只结束事件循环，还需终止进程。"""
    app = _UpdateApp(dialog_root)
    exited: list[int] = []
    monkeypatch.setattr(gui.os, "_exit", lambda code=0: exited.append(code))

    app.root.quit = lambda: app.quits.append(True)  # type: ignore[method-assign]
    gui.App._end_self_for_upgrade(app)

    assert app.quits == [True], "先正常退出事件循环"
    assert exited == [0], "再把进程结束掉，不然帮手永远等不到"
    assert any("正在退出程序以安装新版本" in line for line in app.logged)


@pytest.fixture
def no_popups(monkeypatch):
    """在 App._upgrade_finish() 中屏蔽模态消息框，避免测试等待人工确认。"""
    quiet = lambda *a, **k: None  # noqa: E731
    for name in (
        "showinfo",
        "showwarning",
        "showerror",
        "askyesno",
        "askokcancel",
        "askretrycancel",
    ):
        monkeypatch.setattr(gui.messagebox, name, quiet)
    return quiet


def test_upgrade_finish_calls_the_end_self_step_on_success(dialog_root, no_popups):
    app = _UpdateApp(dialog_root)
    app.end_self_calls = []

    def fake_end_self(self=app):
        app.end_self_calls.append(True)

    app._end_self_for_upgrade = fake_end_self  # type: ignore[method-assign]

    gui.App._upgrade_finish(app, True, "新版本 0.13.0 已就位。", "exit")

    assert app.end_self_calls == [True], "换成功了就必须走「结束自己」这一步"
    assert app._update_button.text == "准备重启"


def test_upgrade_finish_does_not_end_the_process_when_it_failed(
    dialog_root, monkeypatch, no_popups
):
    app = _UpdateApp(dialog_root)
    exited: list[int] = []
    monkeypatch.setattr(gui.os, "_exit", lambda code=0: exited.append(code))

    gui.App._upgrade_finish(app, False, "没换成", "")

    assert exited == [], "没成功就别退，用户还得接着用"
    assert app._update_button.text == "有新版本", "没换成，按钮得回到「有新版本」让人再试"


# 取消导出与结果汇总


def _fake_app(tmp_path: Path) -> _FakeApp:
    settings = AppSettings(_path=tmp_path / "config.json")
    return _FakeApp(settings, tmp_path)


def test_cancel_export_lifts_the_stop_flag(tmp_path):
    """请求取消导出时设置停止标记，并将按钮改为「正在取消…」。"""
    app = _fake_app(tmp_path)
    event = threading.Event()
    app._exporting = True
    app._export_stop = event

    gui.App.cancel_export(app)

    assert event.is_set(), "停止位没举起来，后台根本看不见这次取消"
    assert app.progress_var.get() == "正在取消…"
    assert app.start_button.calls[-1] == (
        "config",
        {"state": "disabled", "text": "正在取消…"},
    )
    assert "正在取消" in app.logs[-1]
    assert "已经导出的文件会保留" in app.logs[-1]


def test_cancel_export_does_nothing_when_nothing_is_running(tmp_path):
    app = _fake_app(tmp_path)
    event = threading.Event()
    app._exporting = False
    app._export_stop = event

    gui.App.cancel_export(app)

    assert not event.is_set()
    assert app.logs == []


def test_set_export_controls_swaps_start_into_cancel(tmp_path):
    """导出期间将「开始导出」切换为「取消导出」，结束后恢复。"""
    app = _fake_app(tmp_path)

    gui.App._set_export_controls(app, running=True)
    kwargs = app.start_button.calls[-1][1]
    assert kwargs["text"] == "取消导出"
    assert kwargs["command"].__self__ is app, "按钮要指回这个窗口自己的取消方法"
    assert kwargs["command"].__func__.__name__ == "cancel_export"
    assert app.retry_button.calls[-1] == ("configure", {"state": "disabled"})

    app._last_failed = ["https://www.nmbxd1.com/t/7001234"]
    gui.App._set_export_controls(app, running=False)
    assert app.start_button.calls[-1][1]["text"] == "开始导出"
    assert app.start_button.calls[-1][1]["command"].__func__.__name__ == "start"
    assert app.retry_button.calls[-1] == ("configure", {"state": "normal"})


def test_finish_after_cancel_says_what_was_kept(tmp_path, monkeypatch):
    """取消后汇总已完成数量、总数和文件位置。"""
    app = _fake_app(tmp_path)
    app._last_failed = ["https://www.nmbxd1.com/t/7001"]
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showinfo", lambda title, text: shown.append((title, text))
    )

    gui.App._finish(app, 2, 5, [], 63.0, None, cancelled=True)

    assert shown and shown[0][0] == "已取消导出"
    assert "取消前完成 2 / 5 个串" in shown[0][1]
    assert "已经导出的文件" in shown[0][1]
    assert app.progress_var.get() == "已取消：完成 2 / 5 个串，用时 63 秒"
    assert app._exporting is False
    assert app._export_stop is None
    assert app.progress_bar.calls == [("stop", None), ("set_value", 2, 5)]
    assert any("已保留导出的文件" in line for line in app.logs)


@pytest.mark.parametrize("succeeded", [0, 1])
def test_finish_cancelled_after_failure_keeps_failed_count_and_list(tmp_path, monkeypatch, succeeded):
    app = _fake_app(tmp_path)
    dialogs = _messagebox_calls(monkeypatch)
    failed = ["https://bog.ac/t/7001234"]

    gui.App._finish(app, succeeded, 3, failed, 7.0, cancelled=True)

    (_, title, body), = dialogs
    phase, detail, tone, done, total, _ = app._activity_state
    assert title == "已取消导出" and (phase, tone, done, total) == ("已取消", "warn", succeeded, 3)
    assert app._last_failed == failed
    assert any("失败清单" in line and failed[0] in line for line in app.logs)
    for text in (body, detail, app.progress_var.get(), "\n".join(app.logs)):
        assert "失败 1 个" in text


def test_finish_cancelled_without_files_does_not_suggest_any_were_saved(tmp_path, monkeypatch):
    app = _fake_app(tmp_path)
    dialogs = _messagebox_calls(monkeypatch)

    gui.App._finish(app, 0, 3, [], 2.0, cancelled=True)

    (_, title, body), = dialogs
    assert title == "已取消导出" and app._activity_state[0] == "已取消"
    for text in (body, app._activity_state[1], "\n".join(app.logs)):
        assert "已导出的文件" not in text and "已经导出的文件" not in text and "已保留导出的文件" not in text


def test_finish_all_failed_reports_the_same_outcome_everywhere(tmp_path, monkeypatch):
    app = _fake_app(tmp_path)
    dialogs = _messagebox_calls(monkeypatch)
    failed = ["7001234", "https://bog.ac/t/7002345"]

    gui.App._finish(app, 0, 2, failed, 9.0)

    (kind, title, body), = dialogs
    phase, detail, tone, done, total, _ = app._activity_state
    assert kind == "showwarning" and title == phase == "导出失败"
    assert (tone, done, total) == ("danger", 0, 2)
    assert app._last_failed == failed
    assert any("失败清单" in line and all(url in line for url in failed) for line in app.logs)
    assert app.progress_var.get().startswith(phase)
    assert any(line.startswith(phase) and gui._log_tone(line) == "danger" for line in app.logs)
    assert not any(gui._log_tone(line) == "ok" for line in app.logs)
    for text in (body, detail, app.progress_var.get(), "\n".join(app.logs)):
        assert "失败 2 个" in text


def test_finish_after_failures_lists_what_failed_and_where_the_rest_went(tmp_path, monkeypatch):
    """部分导出失败时显示警告，记录失败的串并保留重试清单。"""
    app = _fake_app(tmp_path)
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, text: warnings.append((title, text))
    )

    gui.App._finish(
        app,
        3,
        5,
        ["https://www.nmbxd1.com/t/7001234", "https://www.nmbxd1.com/t/7002345"],
        91.0,
        None,
    )

    assert warnings and warnings[0][0] == "部分失败"
    assert "成功 3 / 5 个串" in warnings[0][1]
    assert "失败 2 个" in warnings[0][1]
    assert str(tmp_path) in warnings[0][1], "弹窗要告诉用户文件写在哪"
    assert app._last_failed == [
        "https://www.nmbxd1.com/t/7001234",
        "https://www.nmbxd1.com/t/7002345",
    ], "失败清单要留着，重试按钮靠它"
    assert any("失败清单" in line for line in app.logs)
    assert any("7001234" in line for line in app.logs), "点不到具体是哪个串就白记了"
    assert app._activity_state[0] == "有失败项" and app._activity_state[2:5] == ("warn", 3, 5)
    for text in (app._activity_state[1], app.progress_var.get(), "\n".join(app.logs)):
        assert "失败 2 个" in text
    assert not any(gui._log_tone(line) == "ok" for line in app.logs)


def test_finish_warns_about_threads_that_were_only_partly_fetched(tmp_path, monkeypatch):
    """导出成功但有缺页时单独警告，弹窗列出前五条，日志保留全部记录。"""
    app = _fake_app(tmp_path)
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, text: warnings.append((title, text))
    )
    notes = [f"第 {index} 串只抓到一半" for index in range(1, 8)]

    gui.App._finish(app, 8, 8, [], 40.0, notes)

    assert warnings and warnings[0][0] == "部分页面未能导出"
    body = warnings[0][1]
    assert "其中 7 个" in body
    assert "第 1 串只抓到一半" in body
    assert "…" in body, "只列前五条，剩下的用省略号收尾"
    assert "第 7 串只抓到一半" not in body
    assert any("7 个串缺页：" in line for line in app.logs)
    assert sum(1 for line in app.logs if "只抓到一半" in line) == 7, "日志里要逐条记全"


def test_finish_after_a_clean_run_reports_nothing_but_success(tmp_path, monkeypatch):
    """全部导出成功时只提示完成，日志中没有失败记录。"""
    app = _fake_app(tmp_path)
    infos: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showinfo", lambda title, text: infos.append((title, text))
    )
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, text: warnings.append((title, text))
    )

    gui.App._finish(app, 4, 4, [], 12.5, None)

    assert warnings == []
    assert infos and infos[0][0] == "完成"
    assert "成功导出 4 / 4 个串" in infos[0][1]
    assert str(tmp_path) in infos[0][1]
    assert not any("失败" in line for line in app.logs)


# 编辑监控项


def _open_watch_edit(dialog_root, artifacts_dir, targets):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _AddTargetApp(settings, list(targets), dialog_root)
    dialog = _open_watch(dialog_root, app)
    target = app.watch_targets[0]
    edit = gui.WatchEditDialog(dialog, target)
    dialog_root.update()
    return app, dialog, edit, target


def test_watch_edit_dialog_saves_scope_format_image_and_pages(dialog_root, artifacts_dir):
    """保存监控项的范围、格式、图片模式和页数上限。"""
    target = gui.WatchTarget("7001234", format_key="txt", image_mode="embed")
    app, dialog, edit, target = _open_watch_edit(dialog_root, artifacts_dir, [target])
    try:
        edit.scope_box.current(1)  # 仅 PO 发言
        edit.format_box.current(edit._format_keys.index("html"))
        edit.image_box.current(1)  # 仅保留链接
        edit.pages_var.set("6")

        edit._save()

        assert target.scope == "po"
        assert target.format_key == "html"
        assert target.image_mode == "url"
        assert target.max_pages == 6
        assert target.thread_id == 7001234, "串号不该被编辑改动"
        assert app.persisted == 1, "改完要立刻存盘"
    finally:
        _close(edit)
        _close(dialog)


def test_watch_edit_dialog_rejects_a_bad_page_cap(dialog_root, artifacts_dir, monkeypatch):
    """页数上限无效时保留编辑窗口，跳过保存。"""
    target = gui.WatchTarget("7001234", format_key="html", max_pages=3)
    app, dialog, edit, target = _open_watch_edit(dialog_root, artifacts_dir, [target])
    warnings: list[tuple] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda *a, **kw: warnings.append(a)
    )
    try:
        edit.pages_var.set("很多")

        edit._save()

        assert warnings, "填坏了要提示，不能悄悄忽略"
        assert "页数上限无效" in warnings[0][1]
        assert target.max_pages == 3, "坏值不该写进目标"
        assert app.persisted == 0
        assert edit.winfo_exists(), "窗口要留着，别把人填的其它项一起丢掉"
    finally:
        _close(edit)
        _close(dialog)


def test_watch_edit_dialog_greys_the_image_box_for_formats_without_images(
    dialog_root, artifacts_dir
):
    """选择 TXT 格式后禁用图片模式下拉框。"""
    target = gui.WatchTarget("7001234", format_key="txt")
    app, dialog, edit, target = _open_watch_edit(dialog_root, artifacts_dir, [target])
    try:
        assert str(edit.image_box.cget("state")) == "disabled"

        edit.format_box.current(edit._format_keys.index("epub"))
        edit.format_box.event_generate("<<ComboboxSelected>>")
        dialog_root.update()

        assert str(edit.image_box.cget("state")) == "readonly"

        # Markdown 支持将图片存到同名目录。
        edit.format_box.current(edit._format_keys.index("markdown"))
        edit.format_box.event_generate("<<ComboboxSelected>>")
        dialog_root.update()

        assert str(edit.image_box.cget("state")) == "readonly"
    finally:
        _close(edit)
        _close(dialog)


# 主窗口关闭时的浏览器登录清理


def _open_browser_login(live_app):
    """在主窗口下创建登录对话框，跳过触发浏览器启动的事件循环。"""
    live_app.root.app = live_app  # 由主窗口代替 LoginDialog 作为父窗口
    return gui.BrowserLoginDialog(
        live_app.root, client=None, settings=live_app.settings
    )


def test_run_binds_the_close_button_to_the_app_close_handler(monkeypatch):
    """将主窗口的关闭事件绑定到 App.on_close。"""
    closed: list[int] = []

    class ClosingRoot(FakeRoot):
        def __init__(self) -> None:
            super().__init__()
            self.protocol_calls: list[tuple] = []

        def protocol(self, name, func=None):
            self.protocol_calls.append((name, func))

    class ClosingApp:
        def __init__(self, root) -> None:
            pass

        def on_close(self) -> None:
            closed.append(1)

    root = ClosingRoot()
    monkeypatch.setattr(gui.tk, "Tk", lambda: root)
    monkeypatch.setattr(gui, "App", ClosingApp)

    gui.run()

    assert root.protocol_calls and root.protocol_calls[0][0] == "WM_DELETE_WINDOW"
    assert callable(root.protocol_calls[0][1])


def test_browser_login_dialog_registers_itself_on_the_app(live_app):
    """登录对话框创建时向主窗口登记，销毁时移除引用。"""
    dialog = _open_browser_login(live_app)
    try:
        assert dialog in live_app._login_dialogs
        dialog.destroy()
        assert dialog not in live_app._login_dialogs, "销毁后要摘掉，别留死引用"
    finally:
        try:
            if dialog.winfo_exists():
                dialog.destroy()
        except tk.TclError:  # pragma: no cover
            pass


def test_on_close_cancels_login_dialogs_and_defers_destroy(live_app, monkeypatch):
    """关闭主窗口时先取消浏览器登录，再延迟销毁主窗口。"""
    dialog = _open_browser_login(live_app)
    scheduled: list[tuple] = []
    monkeypatch.setattr(
        live_app.root, "after", lambda ms, func=None, *a: scheduled.append((ms, func))
    )
    try:
        live_app.on_close()
        assert dialog._closing is True, "对话框要按「取消」这条正路收尾"
        assert dialog not in live_app._login_dialogs
        assert live_app._closing is True
        assert scheduled and scheduled[0][0] == 1200, "给导出线程留一点收手时间再销毁"
    finally:
        try:
            if dialog.winfo_exists():
                dialog.destroy()
        except tk.TclError:  # pragma: no cover
            pass
        live_app._closing = False


def test_login_worker_releases_the_browser_when_starting_fails(live_app, monkeypatch):
    """浏览器启动失败时也要释放已创建的句柄。"""
    from types import SimpleNamespace

    from xdao import browser_login as bl

    dialog = _open_browser_login(live_app)
    created: list = []

    class FailingBrowser:
        def __init__(self, *args, **kwargs):
            self.stopped = False
            created.append(self)

        def start(self) -> None:
            raise RuntimeError("端口一直没接上")

        def stop(self) -> None:
            self.stopped = True

        def cleanup_temp_profile(self) -> None:
            pass

    backend = SimpleNamespace(
        user_data_dir=lambda base: Path(base) / "browser-profile",
        LoginBrowser=FailingBrowser,
    )
    monkeypatch.setattr(gui, "_load_browser_login", lambda: backend)
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: bl.BrowserInfo("假浏览器", "C:/假.exe"),
    )
    try:
        gui.BrowserLoginDialog._worker(dialog)
        assert created and created[0].stopped is True, "失败分支必须释放浏览器"
        assert dialog._browser is None
        queued = []
        while True:
            try:
                queued.append(dialog._queue.get_nowait())
            except queue.Empty:
                break
        assert ("error", "打开浏览器失败，请检查浏览器设置。\n端口一直没接上") in queued
    finally:
        try:
            if dialog.winfo_exists():
                dialog.destroy()
        except tk.TclError:  # pragma: no cover
            pass

def test_app_registers_itself_on_the_root_window(live_app):
    """登录对话框通过 master.app 找到主窗口。"""
    assert live_app.root.app is live_app


def test_login_worker_writes_each_failed_attempt_into_the_log(live_app, monkeypatch):
    """浏览器启动后即使调试连接失败，也要逐条记录此前的启动失败原因。"""
    from types import SimpleNamespace

    from xdao import browser_login as bl

    dialog = _open_browser_login(live_app)

    class NotesBrowser:
        def __init__(self, *args, **kwargs):
            self.attempt_notes = (
                "第 1 扇没成：Edge 开在 临时资料目录 A，刚起来就退出了（退出码 21）",
                "第 2 扇没成：Edge 开在 持久资料目录 B，调试端口一直没写出来",
            )
            self.census_note = ""
            self.profile_note = ""
            self.browser_note = ""
            self.handoff_note = ""
            self.browser_ws_url = "ws://127.0.0.1:9/devtools/browser/x"
            self.devtools_failure_hint = ""

        def start(self) -> None:
            # start() 返回后才记录此前的失败原因，因此将异常留到创建调试会话时触发。
            pass

        def stop(self) -> None:
            pass

        def cleanup_temp_profile(self) -> None:
            pass

    def _boom(*args, **kwargs):
        raise RuntimeError("连不上调试接口")

    backend = SimpleNamespace(
        user_data_dir=lambda base: Path(base) / "browser-profile",
        LoginBrowser=NotesBrowser,
        _new_session=_boom,
    )
    monkeypatch.setattr(gui, "_load_browser_login", lambda: backend)
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: bl.BrowserInfo("假浏览器", "C:/假.exe"),
    )
    try:
        gui.BrowserLoginDialog._worker(dialog)
        queued = []
        while True:
            try:
                queued.append(dialog._queue.get_nowait())
            except queue.Empty:
                break
        notes = [text for kind, text in queued if kind == "note"]
        assert (
            "第 1 扇没成：Edge 开在 临时资料目录 A，刚起来就退出了（退出码 21）" in notes
        ), "每一扇失败的窗都要落进运行日志"
        assert "第 2 扇没成：Edge 开在 持久资料目录 B，调试端口一直没写出来" in notes
        assert any(kind == "error" for kind, _ in queued)
    finally:
        try:
            if dialog.winfo_exists():
                dialog.destroy()
        except tk.TclError:  # pragma: no cover
            pass


# 所有候选浏览器启动失败时的日志


def test_login_worker_writes_the_attempt_notes_when_every_candidate_fails(
    live_app, monkeypatch
):
    """所有候选均启动失败时，按顺序记录尝试结果，保留窗口探测信息并释放浏览器。"""
    from types import SimpleNamespace

    from xdao import browser_login as bl

    dialog = _open_browser_login(live_app)
    created: list = []

    class DeadAllBrowser:
        def __init__(self, *args, **kwargs):
            self.attempt_notes = (
                "第 1 扇没成：Edge 开在 临时资料目录 A，刚起来就退出了（退出码 21）",
                "第 2 扇没成：Chrome 开在 持久资料目录 B，调试端口一直没写出来",
            )
            self.census_note = "开窗前普查：探到 1 扇还活着的程序窗口（A），挨个问了一遍都没接上。"
            self.stopped = False
            created.append(self)

        def start(self) -> None:
            raise RuntimeError("每个候选目录都没起来")

        def stop(self) -> None:
            self.stopped = True

        def cleanup_temp_profile(self) -> None:
            pass

    backend = SimpleNamespace(
        user_data_dir=lambda base: Path(base) / "browser-profile",
        LoginBrowser=DeadAllBrowser,
    )
    monkeypatch.setattr(gui, "_load_browser_login", lambda: backend)
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: bl.BrowserInfo("假浏览器", "C:/假.exe"),
    )
    try:
        gui.BrowserLoginDialog._worker(dialog)
        queued = []
        while True:
            try:
                queued.append(dialog._queue.get_nowait())
            except queue.Empty:
                break
        notes = [payload for kind, payload in queued if kind == "note"]
        assert created and created[0].stopped is True, "失败分支仍要释放浏览器"
        first = next(n for n in notes if n.startswith("第 1 扇没成"))
        second = next(n for n in notes if n.startswith("第 2 扇没成"))
        assert notes.index(first) < notes.index(second), "顺序要与真发生的顺序一致"
        assert (
            "census",
            "开窗前普查：探到 1 扇还活着的程序窗口（A），挨个问了一遍都没接上。",
        ) in queued
        assert any(kind == "error" for kind, _ in queued)
    finally:
        try:
            if dialog.winfo_exists():
                dialog.destroy()
        except tk.TclError:  # pragma: no cover
            pass


# 跳过已有文件


def test_settings_dialog_saves_skip_existing(dialog_root, artifacts_dir):
    """保存「跳过已有的非空文件」选项以便下次启动时恢复。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")

    dialog = _open_settings(dialog_root, settings)
    try:
        assert dialog.skip_existing_var.get() is False
        dialog.skip_existing_var.set(True)
        dialog._save()
    finally:
        _close(dialog)

    assert settings.skip_existing is True
    saved = json.loads((artifacts_dir / "config.json").read_text(encoding="utf-8"))
    assert saved["skip_existing"] is True


@pytest.mark.parametrize(("scope", "authors", "summary"), [
    ("all", " , ", "所有人发言"),
    ("po", "", "仅 PO 发言"),
    ("all", "sampleA, sampleA", "只导出指定的 1 位作者"),
    ("po", "sampleA 0, sampleB", "只导出指定的 3 位作者"),
])
def test_export_log_shows_active_author_filter_without_names(artifacts_dir, monkeypatch, scope, authors, summary):
    _patch_gui_export(monkeypatch)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    app = _FakeApp(settings, artifacts_dir / "out")
    app.scope_var.set(scope)
    app.parse_hashes = lambda: settings.parse_hashes(authors)
    gui.App.start(app, ["50000001"])
    start, = (line for line in app.logs if line.startswith("开始导出："))
    assert summary in start
    assert all(name not in line for name in ("sampleA", "sampleB") for line in app.logs)
    if authors.startswith("sample"):
        assert "所有人发言" not in start and "仅 PO 发言" not in start


def test_gui_export_passes_skip_existing_and_says_so(artifacts_dir, monkeypatch):
    """将跳过已有文件的选项传给导出器，并在日志中说明。"""
    _patch_gui_export(monkeypatch)
    recorded: list[dict] = []
    monkeypatch.setattr(
        gui, "create_exporter", lambda *a, **k: recorded.append(k) or _RecordingExporter()
    )
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.skip_existing = True

    app = _FakeApp(settings, artifacts_dir / "out")
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])

    assert [kwargs["skip_existing"] for kwargs in recorded] == [True]
    assert any("已开启「跳过已有的非空文件」" in line and "同名空文件仍会重新导出" in line for line in app.logs)


def test_gui_export_keeps_quiet_when_skip_existing_is_off(artifacts_dir, monkeypatch):
    _patch_gui_export(monkeypatch)
    recorded: list[dict] = []
    monkeypatch.setattr(
        gui, "create_exporter", lambda *a, **k: recorded.append(k) or _RecordingExporter()
    )
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    app = _FakeApp(settings, artifacts_dir / "out")
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])

    assert [kwargs["skip_existing"] for kwargs in recorded] == [False]
    assert not any("已开启「跳过已有的非空文件」" in line for line in app.logs)

# 图片存到同名目录


def test_the_image_dropdown_offers_the_folder_mode(live_app):
    """图片模式下拉框的第四项「存到同名目录」对应 folder。"""
    values = tuple(live_app.image_mode_box.cget("values"))
    assert values == gui.IMAGE_MODE_LABELS
    assert len(values) == 4
    assert values[3] == "存到同名目录"
    assert live_app._image_mode_keys[3] == "folder"


def test_choosing_the_folder_mode_sticks_in_the_settings(live_app):
    live_app.image_mode_box.current(3)
    live_app.persist_prefs()
    assert live_app.settings.image_mode == "folder"


def test_the_edit_dialog_accepts_the_folder_mode():
    """编辑监控项时也能选择「存到同名目录」。"""
    assert "folder" in gui.WatchEditDialog.IMAGE_KEYS


def test_folder_mode_with_a_non_html_format_says_it_falls_back(live_app):
    """PDF 选择同名目录时，提示此选项仅对 HTML 和 Markdown 生效。"""
    live_app.image_mode_box.current(3)
    live_app.format_box.current(live_app._format_keys.index("pdf"))
    live_app._log_image_mode_note()
    logs = live_app.log_text.get("1.0", "end-1c")
    assert "「存到同名目录」只对 HTML 与 Markdown 生效" in logs


def test_folder_mode_with_html_says_nothing(live_app):
    """HTML 支持同名目录，无需提示回退。"""
    live_app.image_mode_box.current(3)
    live_app.format_box.current(live_app._format_keys.index("html"))
    live_app._log_image_mode_note()
    assert "只对 HTML 生效" not in live_app.log_text.get("1.0", "end-1c")


# 从文件导入串号清单


def _listing(tmp_path: Path, body: str) -> Path:
    target = tmp_path / "清单.txt"
    target.write_text(body, encoding="utf-8")
    return target


def test_load_thread_list_appends_what_the_file_lists(
    live_app, tmp_path, monkeypatch
) -> None:
    chosen = _listing(tmp_path, "# 攒的\n7001002\n7001003\n")
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kwargs: str(chosen))

    live_app.load_thread_list()

    text = live_app.urls_text.get("1.0", "end-1c")
    assert "7001002" in text
    assert "7001003" in text
    assert "清单共 2 个串，新增 2 个，重复 0 个" in live_app.log_text.get("1.0", "end-1c")


def test_load_thread_list_keeps_a_newline_before_the_new_entries(
    live_app, tmp_path, monkeypatch
) -> None:
    """原有输入末尾缺少换行时，从新行追加串号。"""
    live_app.urls_text.insert("1.0", "https://www.nmbxd1.com/t/50000001")
    chosen = _listing(tmp_path, "7001002\n")
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kwargs: str(chosen))

    live_app.load_thread_list()

    lines = [line for line in live_app.urls_text.get("1.0", "end").splitlines() if line.strip()]
    assert lines == ["https://www.nmbxd1.com/t/50000001", "7001002"]


def test_load_thread_list_skips_entries_that_are_already_there(
    live_app, tmp_path, monkeypatch
) -> None:
    live_app.urls_text.insert("1.0", "50000001\n")
    chosen = _listing(tmp_path, "50000001\n7001002\n")
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kwargs: str(chosen))

    live_app.load_thread_list()

    body = live_app.urls_text.get("1.0", "end-1c")
    assert body.count("50000001") == 1
    assert "新增 1 个，重复 1 个" in live_app.log_text.get("1.0", "end-1c")


def test_load_thread_list_distinguishes_sites_but_ignores_page_numbers(
    live_app, artifacts_dir, monkeypatch
) -> None:
    existing = ["7001", "https://bog.ac/t/7002", "https://bog.ac/t/12/3", "未填完"]
    live_app.urls_text.insert("1.0", "\n".join(existing))
    chosen = _listing(
        artifacts_dir,
        "https://bog.ac/t/7001/3\n7002\nhttps://bog.ac/t/12\nhttps://bog.ac/t/13\n"
        "https://www.nmbxd1.com/t/7001\n",
    )
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kwargs: str(chosen))

    live_app.load_thread_list()

    assert live_app.urls_text.get("1.0", "end-1c").splitlines() == [
        *existing, "https://bog.ac/t/7001/3", "7002", "https://bog.ac/t/13",
    ]
    assert "新增 3 个，重复 2 个" in live_app.log_text.get("1.0", "end-1c")


def test_load_thread_list_says_so_when_nothing_new_is_added(
    live_app, tmp_path, monkeypatch
) -> None:
    live_app.urls_text.insert("1.0", "50000001\n")
    chosen = _listing(tmp_path, "50000001\n")
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kwargs: str(chosen))

    live_app.load_thread_list()

    assert "个串均已添加" in live_app.log_text.get("1.0", "end-1c")


def test_load_thread_list_reports_a_bad_file_and_keeps_the_box(
    live_app, tmp_path, monkeypatch
) -> None:
    chosen = _listing(tmp_path, "50000001\n不是串号\n")
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kwargs: str(chosen))
    calls = _messagebox_calls(monkeypatch)

    live_app.load_thread_list()

    assert calls and calls[-1][0] == "showerror"
    assert "第 2 行" in calls[-1][2]
    assert live_app.urls_text.get("1.0", "end-1c").strip() == ""


def test_load_thread_list_does_nothing_when_the_dialog_is_cancelled(
    live_app, monkeypatch
) -> None:
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kwargs: "")

    live_app.load_thread_list()

    assert live_app.urls_text.get("1.0", "end-1c").strip() == ""

# 合并导出（默认每串一份文件）


def _drain_logs(app) -> list[str]:
    """模拟窗口没有事件循环，需手动读取导出队列中的日志。"""
    lines: list[str] = []
    while not app._export_queue.empty():
        kind, payload = app._export_queue.get_nowait()
        if kind == "log":
            lines.append(payload)
    return lines


class _MergeExporter:
    """分别记录 save 和 save_many 的调用次数。"""

    supports_merge = True

    def __init__(self) -> None:
        self.saved: list[object] = []
        self.merged: list[int] = []

    def save(self, thread, scope, path, include_hashes=False):
        self.saved.append(thread)
        return Path(path) / "结果.html"

    def save_many(self, threads, scope, path, include_hashes=None):
        self.merged.append(len(threads))
        return Path(path) / "合并.html"


def test_settings_dialog_starts_from_the_saved_merge_flag(dialog_root, artifacts_dir):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.merge_export = True

    dialog = _open_settings(dialog_root, settings)
    try:
        assert dialog.merge_export_var.get() is True
    finally:
        _close(dialog)


def test_settings_dialog_saves_the_merge_flag(dialog_root, artifacts_dir):
    settings = AppSettings(_path=artifacts_dir / "config.json")

    dialog = _open_settings(dialog_root, settings)
    try:
        assert dialog.merge_export_var.get() is False
        dialog.merge_export_var.set(True)
        dialog._save()
    finally:
        _close(dialog)

    assert settings.merge_export is True


def test_gui_export_merges_when_the_setting_is_on(artifacts_dir, monkeypatch):
    _patch_gui_export(monkeypatch)
    exporter = _MergeExporter()
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: exporter)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.merge_export = True

    app = _FakeApp(settings, artifacts_dir / "out")
    gui.App.start(
        app,
        [
            "https://www.nmbxd1.com/t/50000001",
            "https://www.nmbxd1.com/t/7001002",
        ],
    )

    assert exporter.merged == [2]
    assert exporter.saved == []
    logs = app.logs + _drain_logs(app)
    assert any("合并完成" in line for line in logs)
    assert any("合并导出：所有串将保存到同一文件" in line for line in logs)


@pytest.mark.parametrize("skip", [False, True])
def test_gui_failed_thread_keeps_old_output_and_retry_target(artifacts_dir, monkeypatch, skip):
    def fetch(url, **kwargs):
        if url != "50000001":
            raise OSError("抓取失败")
        return SimpleNamespace(
            meta=SimpleNamespace(thread_id=50000001, title="测试串", po_hash="PO"),
            posts=[], reason="成功",
        )

    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)
    monkeypatch.setattr(gui, "CachedThreadFetcher", lambda *a, **k: SimpleNamespace(fetch=fetch))
    warnings = []
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda title, text: warnings.append((title, text)))
    settings = AppSettings(_path=artifacts_dir / "config.json", merge_export=True, skip_existing=skip)
    settings.userhash = "TESTHASH"
    app = _FakeApp(settings, artifacts_dir)
    app.current_format = lambda: "txt"
    original = artifacts_dir / "测试串.txt"
    original.write_bytes(b"complete")
    failed = "https://bog.ac/t/7001002?query=ignored"
    gui.App.start(app, ["50000001", failed])
    messages = _drain(app)
    done = next(payload for kind, payload in messages if kind == "done")
    assert done[:3] == (1, 2, [failed]) and not done[4]
    assert original.read_bytes() == b"complete"
    gui.App._finish(app, *done)
    assert app._last_failed == [failed] and app.progress_bar.calls[-1] == ("set_value", 1, 2)
    assert "失败 1 个" in warnings[0][1]
    logs = "\n".join(payload for kind, payload in messages if kind == "log")
    assert "合并完成" not in logs
    if skip:
        assert "跳过已有文件" in logs and "不完整" not in warnings[0][0]
        assert "新导出 0 个串" in warnings[0][1] and "跳过已有成品 1 个串" in warnings[0][1]
        assert not list(artifacts_dir.glob("导出报告-*.txt"))
        return
    assert "合并文件不完整" in warnings[0][0] and "B岛 No.7001002" in warnings[0][1]
    saved = artifacts_dir / "测试串（未完整）.txt"
    assert saved.is_file() and saved.name in logs
    report, = artifacts_dir.glob("导出报告-*.txt")
    text = report.read_text(encoding="utf-8")
    assert saved.name in text and "B岛 No.7001002" in text and "query=ignored" not in text


def test_gui_merged_images_are_reported_once(artifacts_dir, monkeypatch):
    _patch_gui_export(monkeypatch)

    class MissingImageExporter(_MergeExporter):
        def save_many(self, *args, **kwargs):
            self.missing_images = ["https://cdn.example/a.jpg"] * 2
            return super().save_many(*args, **kwargs)

    exporter = MissingImageExporter()
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: exporter)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.merge_export = True
    out = artifacts_dir / "out"
    out.mkdir()
    app = _FakeApp(settings, out)
    gui.App.start(app, ["50000001", "7001002"])
    messages = _drain(app)
    assert next(payload for kind, payload in messages if kind == "done")[:3] == (2, 2, [])
    report, = out.glob("导出报告-*.txt")
    text = report.read_text(encoding="utf-8")
    assert "成品：合并.html" in text and text.count("https://cdn.example/a.jpg") == 1
    assert "合并文件有缺图" in text and "个串没能完整导出" not in text


def test_gui_export_keeps_one_file_per_thread_when_merge_is_off(artifacts_dir, monkeypatch):
    _patch_gui_export(monkeypatch)
    exporter = _MergeExporter()
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: exporter)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    app = _FakeApp(settings, artifacts_dir / "out")
    gui.App.start(
        app,
        [
            "https://www.nmbd1.com/t/50000001",
            "https://www.nmbd1.com/t/7001002",
        ],
    )

    assert exporter.merged == []
    assert len(exporter.saved) == 2
    assert not any("合并导出" in line for line in app.logs)


def test_gui_export_says_why_a_format_cannot_merge(artifacts_dir, monkeypatch):
    _patch_gui_export(monkeypatch)

    class _PlainExporter:
        supports_merge = False

        def save(self, thread, scope, path, include_hashes=False):
            return Path(path) / "一份.epub"

    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: _PlainExporter())
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.merge_export = True

    app = _FakeApp(settings, artifacts_dir / "out")
    app.current_format = lambda: "epub"
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])

    logs = app.logs + _drain_logs(app)
    assert any("不支持合并导出" in line for line in logs)
    assert not any("所有串将保存到同一文件" in line for line in logs)



# 启动和停止监控、移除选中项


class _WatchLoopApp(_WatchApp):
    """记录开始监控的参数、停止次数和单轮检查次数。"""

    def __init__(self, settings, targets, root=None) -> None:
        super().__init__(settings, targets, root)
        self.started: list[tuple[float, bool]] = []
        self.stopped = 0
        self.checked = 0

    def start_watching(self, interval, verify_cached) -> None:
        self.started.append((interval, verify_cached))
        self._watching = True

    def stop_watching(self) -> None:
        self.stopped += 1
        self._watching = False

    def check_watch_once(self) -> None:
        self.checked += 1


def _watch_loop_app(artifacts_dir, targets) -> _WatchLoopApp:
    settings = AppSettings(_path=artifacts_dir / "config.json")
    return _WatchLoopApp(settings, targets)


def _two_watch_targets() -> list:
    return [
        gui.WatchTarget("https://www.nmbxd1.com/t/50000001"),
        gui.WatchTarget("https://www.nmbxd1.com/t/7002222", format_key="markdown"),
    ]


def test_watch_dialog_start_records_the_interval_and_turns_the_switch_on(
    dialog_root, artifacts_dir
) -> None:
    app = _watch_loop_app(artifacts_dir, _two_watch_targets())
    dialog = _open_watch(dialog_root, app)
    try:
        dialog.interval_var.set("90")
        dialog.verify_var.set(True)
        dialog._start()

        assert app.started == [(90.0, True)]
        assert app.settings.watch_interval == 90.0
        assert app.settings.verify_cached is True
        assert app.persisted >= 1, "开始监控前要把列表写回配置"
        assert dialog.toggle_button.cget("text") == "停止监控"
    finally:
        _close(dialog)


def test_watch_dialog_start_rounds_a_short_interval_up_to_fifteen_seconds(
    dialog_root, artifacts_dir
) -> None:
    app = _watch_loop_app(artifacts_dir, _two_watch_targets())
    dialog = _open_watch(dialog_root, app)
    try:
        dialog.interval_var.set("2")
        dialog._start()
        assert app.started == [(15.0, False)]
    finally:
        _close(dialog)


def test_watch_dialog_start_falls_back_to_five_minutes_when_the_input_is_junk(
    dialog_root, artifacts_dir
) -> None:
    app = _watch_loop_app(artifacts_dir, _two_watch_targets())
    dialog = _open_watch(dialog_root, app)
    try:
        dialog.interval_var.set("半小时")
        dialog._start()
        assert app.started == [(300.0, False)]
    finally:
        _close(dialog)


def test_watch_dialog_start_refuses_an_empty_list(
    dialog_root, artifacts_dir, monkeypatch
) -> None:
    app = _watch_loop_app(artifacts_dir, [])
    dialog = _open_watch(dialog_root, app)
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, text, **kwargs: calls.append((title, text))
    )
    try:
        dialog._start()
    finally:
        _close(dialog)

    assert app.started == []
    assert calls and "先添加" in calls[0][1]


def test_watch_dialog_toggle_starts_then_stops(dialog_root, artifacts_dir) -> None:
    app = _watch_loop_app(artifacts_dir, _two_watch_targets())
    dialog = _open_watch(dialog_root, app)
    try:
        dialog._toggle()
        running = app._watching
        dialog._toggle()
        text = dialog.toggle_button.cget("text")
    finally:
        _close(dialog)

    assert running is True
    assert app._watching is False
    assert app.stopped == 1
    assert text == "开始监控"


def test_watch_dialog_remove_selected_drops_the_rows_and_persists(
    dialog_root, artifacts_dir
) -> None:
    targets = _two_watch_targets()
    app = _watch_loop_app(artifacts_dir, targets)
    dialog = _open_watch(dialog_root, app)
    try:
        dialog.tree.selection_set(str(id(targets[0])))
        dialog._remove_selected()
        left = [t.thread_id for t in app.watch_targets]
        persisted = len(app.settings.watch_targets)
        stopped = app.stopped
    finally:
        _close(dialog)

    assert left == [7002222]
    assert persisted == 1
    assert stopped == 0, "还剩一条时不该把监控停掉"


def test_watch_dialog_removing_the_last_row_stops_a_running_loop(
    dialog_root, artifacts_dir
) -> None:
    targets = _two_watch_targets()
    app = _watch_loop_app(artifacts_dir, targets)
    app._watching = True
    dialog = _open_watch(dialog_root, app)
    try:
        dialog.tree.selection_set(str(id(targets[0])), str(id(targets[1])))
        dialog._remove_selected()
        empty = app.watch_targets == []
        stopped = app.stopped
    finally:
        _close(dialog)

    assert empty is True
    assert stopped == 1


def test_watch_dialog_check_now_refuses_an_empty_list(
    dialog_root, artifacts_dir, monkeypatch
) -> None:
    app = _watch_loop_app(artifacts_dir, [])
    dialog = _open_watch(dialog_root, app)
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, text, **kwargs: calls.append((title, text))
    )
    try:
        dialog._check_now()
    finally:
        _close(dialog)

    assert app.checked == 0
    assert calls and "先添加" in calls[0][1]


def test_watch_dialog_tracks_single_check_shutdown(dialog_root, artifacts_dir, monkeypatch):
    app = _watch_loop_app(artifacts_dir, _two_watch_targets())
    dialog = _open_watch(dialog_root, app)
    monkeypatch.setattr(app, "check_watch_once", lambda: setattr(app, "_watching", True))
    try:
        dialog._check_now()
        assert dialog.toggle_button.cget("text") == "停止监控"
        app._watching = False
        app._watch_stopping = True
        dialog._poll()
        assert dialog.toggle_button.instate(["disabled"])
        app._watch_stopping = False
        dialog._poll()
        assert dialog.toggle_button.instate(["!disabled"])
        assert dialog.toggle_button.cget("text") == "开始监控"
    finally:
        _close(dialog)


def test_watch_dialog_check_now_triggers_one_round(dialog_root, artifacts_dir) -> None:
    app = _watch_loop_app(artifacts_dir, _two_watch_targets())
    dialog = _open_watch(dialog_root, app)
    try:
        dialog._check_now()
        text = dialog.status_var.get()
    finally:
        _close(dialog)

    assert app.checked == 1
    assert "正在检查监控列表" in text

# 编辑选中的监控项


def test_edit_selected_asks_to_pick_one_first(dialog_root, artifacts_dir, monkeypatch) -> None:
    """未选中监控项时只显示提示。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _AddTargetApp(settings, [], dialog_root)
    dialog = _open_watch(dialog_root, app)
    opened: list[object] = []
    monkeypatch.setattr(gui, "WatchEditDialog", lambda *args: opened.append(args))
    calls = _messagebox_calls(monkeypatch)
    try:
        dialog.tree.selection_remove(dialog.tree.selection())
        dialog._edit_selected()
    finally:
        _close(dialog)

    assert opened == []
    assert calls and calls[0][0] == "showinfo"
    assert "请先选择要编辑的监控项" in calls[0][2]


def test_edit_selected_opens_the_editor_for_the_chosen_row(
    dialog_root, artifacts_dir, monkeypatch
) -> None:
    """按选中行的 ID 查找监控项并打开编辑对话框。"""
    target = gui.WatchTarget("7001234", format_key="html")
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _AddTargetApp(settings, [target], dialog_root)
    dialog = _open_watch(dialog_root, app)
    opened: list[tuple] = []
    monkeypatch.setattr(gui, "WatchEditDialog", lambda *args: opened.append(args))
    try:
        selected = str(id(target))
        dialog.tree.selection_set(selected)
        dialog.tree.focus(selected)
        dialog._refresh()
        assert dialog.tree.selection() == (selected,), "自动刷新不能清掉正在操作的那一行"
        assert dialog.tree.focus() == selected
        dialog._edit_selected()
    finally:
        _close(dialog)

    assert len(opened) == 1
    parent, chosen = opened[0]
    assert parent is dialog
    assert chosen is target


def test_edit_selected_ignores_a_row_that_is_no_longer_in_the_list(
    dialog_root, artifacts_dir, monkeypatch
) -> None:
    """监控列表刷新后忽略已失效的行 ID。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _AddTargetApp(settings, [], dialog_root)
    dialog = _open_watch(dialog_root, app)
    opened: list[object] = []
    monkeypatch.setattr(gui, "WatchEditDialog", lambda *args: opened.append(args))
    try:
        dialog.tree.insert("", "end", iid="999999", values=("7001999", "全部", "HTML", "内嵌图片", ""))
        dialog.tree.selection_set("999999")
        dialog._edit_selected()
    finally:
        _close(dialog)

    assert opened == []

# 主窗口操作


class _Var:
    """模拟 StringVar 和 BooleanVar 的值读写。"""

    def __init__(self, value="") -> None:
        self._value = value

    def get(self):  # noqa: ANN201
        return self._value

    def set(self, value):  # noqa: ANN001, ANN201
        self._value = value


def _bare_app(**attrs):  # noqa: ANN003, ANN202
    app = object.__new__(gui.App)
    for name, value in attrs.items():
        setattr(app, name, value)
    return app


def test_retry_failed_says_there_is_nothing_to_retry(monkeypatch) -> None:
    app = _bare_app(_last_failed=[])
    calls: list[tuple] = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: calls.append(a))

    app.retry_failed()

    assert calls == [("提示", "没有失败项需要重试。")]


def test_retry_failed_hands_the_list_back_to_start(monkeypatch) -> None:
    started: list[object] = []
    logs: list[str] = []
    app = _bare_app(_last_failed=["50000001", "12345678"])
    app.start = lambda urls=None, **kwargs: started.append((urls, kwargs))  # noqa: E731
    app.log = logs.append

    app.retry_failed()

    assert started == [(["50000001", "12345678"], {"retry": True})]
    assert logs == []  # 由 start 校验通过后按实际入选数量记录。
    # 传入副本，避免 start() 修改原失败清单。
    assert started[0][0] is not app._last_failed


def test_poll_export_swallows_a_broken_log_and_keeps_polling() -> None:
    """写日志失败时，尚未结束的导出任务仍需继续轮询。"""
    import queue

    scheduled: list[tuple] = []

    class _Root:
        def after(self, delay, callback):  # noqa: ANN001, ANN201
            scheduled.append((delay, callback.__name__))

    app = _bare_app(
        _export_queue=queue.Queue(),
        _exporting=True,
        _export_stop=None,
        root=_Root(),
        progress_bar=_FakeWidget(),
        progress_var=_Var(),
    )

    def boom(_text):  # noqa: ANN001
        raise RuntimeError("日志框没了")

    app.log = boom
    app._export_queue.put(("log", "这一句会炸"))

    app._poll_export()

    assert scheduled == [(50, "_poll_export")]


def test_check_watch_once_asks_for_a_target_first(monkeypatch) -> None:
    warned: list[tuple] = []
    app = _bare_app(watch_targets=[], _exporting=False, _watching=False)
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warned.append(a))

    app.check_watch_once()

    assert warned == [("提示", "请先添加要监控的串。")]


def test_check_watch_once_asks_for_an_output_dir_next(monkeypatch) -> None:
    from xdao.watcher import WatchTarget

    warned: list[tuple] = []
    app = _bare_app(
        watch_targets=[WatchTarget("50000001", format_key="html")],
        output_var=_Var("   "),
        _exporting=False,
        _watching=False,
    )
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warned.append(a))

    app.check_watch_once()

    assert warned == [("提示", "请先选择导出目录。")]


def test_choose_folder_keeps_the_current_dir_when_cancelled(monkeypatch) -> None:
    refreshed: list[bool] = []
    app = _bare_app(output_var=_Var("D:\\XY"), _dir_pinned=False)
    app.refresh_cache_info = lambda: refreshed.append(True)
    monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kwargs: "")

    app.choose_folder()

    assert app.output_var.get() == "D:\\XY"
    assert app._dir_pinned is False
    assert refreshed == []


def test_choose_folder_pins_the_new_dir_and_refreshes_the_cache_line(monkeypatch) -> None:
    refreshed: list[bool] = []
    app = _bare_app(output_var=_Var("D:\\XY"), _dir_pinned=False)
    app.refresh_cache_info = lambda: refreshed.append(True)
    monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kwargs: "E:\\新目录")

    app.choose_folder()

    assert app.output_var.get() == "E:\\新目录"
    assert app._dir_pinned is True
    assert refreshed == [True]


def _poll_cache_results(app) -> None:
    deadline = time.monotonic() + 5
    while app.root.after_calls and time.monotonic() < deadline:
        _, poll, args = app.root.after_calls.pop(0)
        poll(*args)
        if app.root.after_calls:
            time.sleep(0.005)
    assert not app.root.after_calls


def test_cache_refresh_is_read_only_and_keeps_tk_on_the_main_thread(artifacts_dir, monkeypatch):
    from xdao.ui import files

    cache_dir = artifacts_dir / "missing" / "cache"
    checks, ui = [], []
    check = files.check_cache_dir

    def inspect(path):
        checks.append(threading.current_thread())
        return check(path)

    def display(text):
        ui.append((threading.current_thread(), text))

    monkeypatch.setattr(files, "check_cache_dir", inspect)
    app = _bare_app(
        root=FakeRoot(), output_var=_Var(), cache_info_var=SimpleNamespace(set=display),
        settings=SimpleNamespace(resolved_cache_dir=lambda _: cache_dir),
    )
    app.refresh_cache_info()
    _poll_cache_results(app)
    assert checks and all(t is not threading.main_thread() for t in checks)
    assert all(t is threading.main_thread() for t, _ in ui)
    assert "0 个串" in ui[-1][1] and not cache_dir.parent.exists()


def test_cache_refresh_discards_old_results_and_coalesces_repeated_requests(artifacts_dir, monkeypatch):
    pending = []

    def defer(*, target, daemon):
        return SimpleNamespace(start=lambda: pending.append(target))

    monkeypatch.setattr(gui, "threading", SimpleNamespace(Thread=defer))
    app = _bare_app(
        root=FakeRoot(), cache_info_var=_Var(), output_var=_Var("first"),
        settings=SimpleNamespace(resolved_cache_dir=lambda name: artifacts_dir / name),
    )
    app.refresh_cache_info()
    app.output_var.set("second")
    for _ in range(5):
        app.refresh_cache_info()
    assert len(pending) == 2
    pending.pop()()
    _, poll, _ = app.root.after_calls.pop()
    poll()
    assert len(pending) == 2  # 同目录连续请求只补扫一次。
    pending.pop()()
    _, poll, _ = app.root.after_calls.pop()
    poll()
    text = app.cache_info_var.get()
    assert "0 个串" in text and str(artifacts_dir / "second") in text
    pending.pop()()
    _poll_cache_results(app)
    assert app.cache_info_var.get() == text


def test_cache_cleanup_invalidates_scans_and_does_not_poll_after_close(artifacts_dir, monkeypatch):
    from xdao.ui import files

    pending, cleared = [], []

    def defer(*, target, daemon):
        return SimpleNamespace(start=lambda: pending.append(target))

    def clear(path, cdn):
        cleared.append(path)
        return files.CacheReport(error="占用")

    monkeypatch.setattr(gui, "threading", SimpleNamespace(Thread=defer))
    monkeypatch.setattr(files, "clear_download_cache", clear)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *_: True)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *_: pytest.fail("关闭后不能弹窗"))
    app = _bare_app(
        root=FakeRoot(), cache_info_var=_Var(), output_var=_Var(), log=lambda _: None,
        settings=SimpleNamespace(resolved_cache_dir=lambda _: artifacts_dir),
        client=SimpleNamespace(cdn_path=""), _refuse_when_busy=lambda _: False,
    )
    app.refresh_cache_info()
    app.clear_cache()
    app.refresh_cache_info()
    scan, cleanup = pending
    scan()
    _, poll, _ = app.root.after_calls.pop(0)
    poll()
    assert "正在清理缓存" in app.cache_info_var.get()
    app._closing = True
    cleanup()
    _poll_cache_results(app)
    assert cleared == [artifacts_dir] and len(pending) == 2


def test_refresh_cache_info_counts_threads_and_images(tmp_path, monkeypatch) -> None:
    cache_dir = tmp_path / "cache"
    (cache_dir / "threads").mkdir(parents=True)
    (cache_dir / "threads" / "50000001.json").write_text("{}", encoding="utf-8")
    (cache_dir / "threads" / "12345678.json").write_text("{}", encoding="utf-8")
    (cache_dir / "pages" / "12345678").mkdir(parents=True)
    (cache_dir / "pages" / "12345678" / "1.json").write_bytes(b"x" * 1024 * 1024)
    (cache_dir / "images" / "aa").mkdir(parents=True)
    (cache_dir / "images" / "aa" / ("a" * 40 + ".jpg")).write_bytes(b"x" * 1024)
    (cache_dir / "images" / "b.jpg").write_bytes(b"x" * 1024 * 1024)

    from types import SimpleNamespace

    info = _Var()
    app = _bare_app(
        root=FakeRoot(),
        cache_info_var=info,
        output_var=_Var("D:\\XY"),
        settings=SimpleNamespace(resolved_cache_dir=lambda _chosen: cache_dir),
    )
    monkeypatch.setattr(gui, "resolve_cache_dir", lambda _: pytest.fail("统计不应探测目录"))

    app.refresh_cache_info()
    _poll_cache_results(app)

    text = info.get()
    assert text.startswith("缓存估算：2 个串 · 1 页 · 1 张图片 · 1.0 MB")
    assert str(cache_dir) in text
    assert "已自动切换目录" not in text

# 启动错误、监控窗口复用与下载页


def test_report_fatal_puts_the_original_error_in_a_plain_dialog(monkeypatch) -> None:
    shown: list[tuple] = []
    import tkinter.messagebox as _mb

    monkeypatch.setattr(_mb, "showerror", lambda *a, **k: shown.append(a))

    gui._report_fatal("界面起不来", RuntimeError("配置坏了"))

    assert len(shown) == 1
    title, text = shown[0]
    assert title == "界面起不来"
    assert "RuntimeError: 配置坏了" in text
    assert "配置文件损坏" in text
    assert "备份" in text and "请勿分享" in text and "删掉" not in text
    assert "详细信息" in text


def test_report_fatal_never_raises_even_if_the_dialog_is_broken(monkeypatch) -> None:
    def boom(*args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        raise RuntimeError("连对话框都弹不出来")

    import tkinter.messagebox as _mb

    monkeypatch.setattr(_mb, "showerror", boom)

    gui._report_fatal("界面起不来", ValueError("随便什么错"))


def test_open_watch_reuses_the_dialog_that_is_already_on_screen() -> None:
    calls: list[str] = []

    class _Dialog:
        def winfo_exists(self) -> bool:
            return True

        def lift(self) -> None:
            calls.append("lift")

        def focus_set(self) -> None:
            calls.append("focus")

    app = object.__new__(gui.App)
    app._watch_dialog = _Dialog()

    app.open_watch()

    assert calls == ["lift", "focus"]
    assert isinstance(app._watch_dialog, _Dialog)


def test_open_watch_creates_a_dialog_when_there_is_none(monkeypatch) -> None:
    made: list[object] = []

    class _Dialog:
        def __init__(self, app):  # noqa: ANN001
            made.append(app)

    monkeypatch.setattr(gui, "WatchDialog", _Dialog)
    app = object.__new__(gui.App)
    app._watch_dialog = None

    app.open_watch()

    assert made == [app]
    assert isinstance(app._watch_dialog, _Dialog)


def test_open_download_page_hands_the_url_to_the_browser(monkeypatch) -> None:
    opened: list[str] = []
    import webbrowser as _wb

    monkeypatch.setattr(_wb, "open", lambda url: opened.append(url))
    app = object.__new__(gui.App)
    app.log = lambda _text: None

    app._open_download_page("https://example.invalid/releases")

    assert opened == ["https://example.invalid/releases"]


def test_open_download_page_logs_the_url_when_the_browser_refuses(monkeypatch) -> None:
    logs: list[str] = []

    def boom(_url):  # noqa: ANN001
        raise OSError("没有默认浏览器")

    import webbrowser as _wb

    monkeypatch.setattr(_wb, "open", boom)
    app = object.__new__(gui.App)
    app.log = logs.append

    app._open_download_page("https://example.invalid/releases")

    assert logs == ["下载页：https://example.invalid/releases"]

# 工作线程的结果处理


class _ImmediateThread:
    """在 start() 中同步执行线程任务。"""

    def __init__(self, target=None, daemon=None, **kwargs) -> None:  # noqa: ANN001
        self._target = target

    def start(self) -> None:
        if self._target is not None:
            self._target()


def _no_threads(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(gui, "threading", SimpleNamespace(Thread=_ImmediateThread))


class _Button:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def config(self, **kwargs) -> None:  # noqa: ANN003
        self.calls.append(kwargs)


class _Form:
    hash_value = "form-hash"
    captcha_bytes = b"not-an-image"


def test_refresh_captcha_reports_the_load_failure(monkeypatch) -> None:
    import queue as _queue
    from types import SimpleNamespace

    _no_threads(monkeypatch)
    dialog = object.__new__(gui.LoginDialog)
    dialog._busy = False
    dialog._result_queue = _queue.Queue()
    dialog.captcha_button = _Button()
    dialog.login_button = _Button()
    dialog.verify_var = SimpleNamespace(set=lambda value: None)
    dialog.after = lambda *a: None

    def boom():  # noqa: ANN202
        raise OSError("连不上站点")

    dialog.client = SimpleNamespace(fetch_login_form=boom)

    dialog._refresh_captcha()

    assert dialog._result_queue.get_nowait() == ("form_error", "连不上站点")


def test_refresh_captcha_hands_the_form_over_on_success(monkeypatch) -> None:
    import queue as _queue
    from types import SimpleNamespace

    _no_threads(monkeypatch)
    dialog = object.__new__(gui.LoginDialog)
    dialog._busy = False
    dialog._result_queue = _queue.Queue()
    dialog.captcha_button = _Button()
    dialog.login_button = _Button()
    dialog.verify_var = SimpleNamespace(set=lambda value: None)
    dialog.after = lambda *a: None
    form = _Form()
    dialog.client = SimpleNamespace(fetch_login_form=lambda: form)

    dialog._refresh_captcha()

    assert dialog._result_queue.get_nowait() == ("form", form)


def test_do_login_reports_the_failure_and_leaves_the_button_alone(monkeypatch) -> None:
    import queue as _queue
    from types import SimpleNamespace

    _no_threads(monkeypatch)
    dialog = object.__new__(gui.LoginDialog)
    dialog._busy = False
    dialog._result_queue = _queue.Queue()
    dialog.login_button = _Button()
    dialog.captcha_button = dialog.browser_button = dialog.paste_button = _Button()
    dialog.after = lambda *a: None
    dialog.update_idletasks = lambda: None
    dialog.email_var = SimpleNamespace(get=lambda: "a@b.c")
    dialog.password_var = SimpleNamespace(get=lambda: "pw")
    dialog.verify_var = SimpleNamespace(get=lambda: "1234")
    dialog.form = _Form()

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        raise RuntimeError("账号或密码不对")

    dialog.client = SimpleNamespace(login=boom)

    dialog._do_login()

    assert dialog._result_queue.get_nowait() == ("fail", "账号或密码不对")


def test_do_login_passes_the_form_hash_and_returns_the_userhash(monkeypatch) -> None:
    import queue as _queue
    from types import SimpleNamespace

    _no_threads(monkeypatch)
    seen: list[tuple] = []
    dialog = object.__new__(gui.LoginDialog)
    dialog._busy = False
    dialog._result_queue = _queue.Queue()
    dialog.login_button = _Button()
    dialog.captcha_button = dialog.browser_button = dialog.paste_button = _Button()
    dialog.after = lambda *a: None
    dialog.update_idletasks = lambda: None
    dialog.email_var = SimpleNamespace(get=lambda: "a@b.c")
    dialog.password_var = SimpleNamespace(get=lambda: "pw")
    dialog.verify_var = SimpleNamespace(get=lambda: "1234")
    dialog.form = _Form()
    dialog.client = SimpleNamespace(login=lambda *a: seen.append(a) or "hash-xyz")

    dialog._do_login()

    assert seen == [("a@b.c", "pw", "1234", "form-hash")]
    assert dialog._result_queue.get_nowait() == ("ok", "hash-xyz")


def test_cookie_picker_keeps_authors_from_other_pages_when_adding_one(dialog_root):
    target = tk.StringVar(dialog_root, "Later, Beta Other Later")
    picker = gui.CookiePicker(dialog_root, {"Alpha": 5, "Beta": 1}, "Alpha", target)
    choices = [w for w in _walk(picker) if isinstance(w, tk.Checkbutton)]
    choices[0].invoke()
    picker._apply()
    assert target.get() == "Later Beta Other Alpha"


@pytest.mark.parametrize(("button", "expected"), [("取消", "Later, Beta"), ("应用", "")])
def test_cookie_picker_clear_only_changes_the_filter_on_apply(dialog_root, button, expected):
    target = tk.StringVar(dialog_root, "Later, Beta")
    picker = gui.CookiePicker(dialog_root, {"Alpha": 5, "Beta": 1}, "Alpha", target)
    buttons = {w.cget("text"): w for w in _walk(picker) if isinstance(w, gui.ttk.Button)}
    assert picker._count_var.get() == "已选 2 / 3"
    buttons["全选"].invoke()
    assert picker._count_var.get() == "已选 3 / 3"
    buttons["全不选"].invoke()
    assert picker._count_var.get() == "已选 0 / 3"
    buttons[button].invoke()
    assert target.get() == expected


def test_cookie_picker_can_reach_and_uncheck_an_off_page_author(dialog_root):
    author = "LongAuthorFromAnotherPage"
    target = tk.StringVar(dialog_root, f"First {author}")
    counter = {"First": 10, **{f"demo{i}": 1 for i in range(30)}}
    picker = gui.CookiePicker(dialog_root, counter, "First", target)
    width, height = picker.minsize()
    picker.geometry(f"{width}x{height}+3000+3000")
    picker.update()
    choices = [w for w in _walk(picker) if isinstance(w, tk.Checkbutton)]
    last = choices[-1]
    assert author in last.cget("text") and "未出现" in last.cget("text")
    assert last.winfo_width() >= last.winfo_reqwidth()
    assert picker.focus_lastfor() == choices[0]
    assert choices[-2].tk_focusNext() == last
    last.event_generate("<FocusIn>")
    picker.update()
    canvas = last.master.master
    assert canvas.winfo_rooty() <= last.winfo_rooty()
    assert last.winfo_rooty() + last.winfo_height() <= canvas.winfo_rooty() + canvas.winfo_height()
    last.invoke()
    picker._apply()
    assert target.get() == "First"


def _picker_app(monkeypatch, *urls, cutoff="", pages=""):
    _no_threads(monkeypatch)
    return _bare_app(
        root=FakeRoot(), _cookie_queue=queue.Queue(), pick_cookie_button=_Button(),
        _collect_urls=lambda: list(urls), apply_settings_to_client=lambda: None,
        max_pages_var=_Var(pages), until_thread_var=_Var(cutoff),
        until_floor_var=_Var(""), until_post_id_var=_Var(""),
        hashes_var=_Var("Beta"), scope_var=_Var("po"),
        client=SimpleNamespace(parse_thread_page=gui.XdaoClient().parse_thread_page),
    )


def test_pick_cookies_turns_a_text_reply_into_an_error(monkeypatch) -> None:
    app = _picker_app(monkeypatch, "https://www.nmbxd1.com/t/50000001")
    app.client.fetch_thread_page = lambda *a: "串不存在"

    app.pick_cookies()

    assert app._cookie_queue.get_nowait() == ("fail", "串不存在")


def test_pick_cookies_reports_the_site_side_error(monkeypatch) -> None:
    app = _picker_app(monkeypatch, "https://www.nmbxd1.com/t/50000001")
    app.client.fetch_thread_page = lambda *a: {"success": False, "error": "需要登录"}

    app.pick_cookies()

    assert app._cookie_queue.get_nowait() == ("fail", "需要登录")


@pytest.mark.parametrize("pages", ["", "0", "1", "７"])
def test_pick_cookies_reads_only_first_page_in_range(monkeypatch, pages) -> None:
    app = _picker_app(monkeypatch, "1002", "1001", "1000", cutoff="1001", pages=pages)
    calls = []

    def fetch(number, page):
        calls.append((number, page))
        return {"id": number, "user_hash": "Alpha", "PageCount": 10,
                "Replies": [{"id": 1111, "user_hash": "Beta"}]}

    app.client.fetch_thread_page = fetch
    app.pick_cookies()

    assert calls == [(1001, 1)]
    kind, posts = app._cookie_queue.get_nowait()
    assert kind == "ok"
    assert [post.user_hash for post in posts] == ["Alpha", "Beta"]


@pytest.mark.parametrize(("floor", "post"), [("#2", ""), ("", "No.1111")])
def test_pick_cookies_limits_first_page_to_live_form_input(monkeypatch, floor, post):
    app = _picker_app(monkeypatch, "1001")
    app.until_floor_var.set(floor)
    app.until_post_id_var.set(post)
    app.client.fetch_thread_page = lambda *args: {
        "id": 1001, "user_hash": "Alpha", "PageCount": 10,
        "Replies": [{"id": 1111, "user_hash": "Beta"}, {"id": 1122, "user_hash": "Later"}],
    }
    app.pick_cookies()
    kind, posts = app._cookie_queue.get_nowait()
    assert kind == "ok" and [post.user_hash for post in posts] == ["Alpha", "Beta"]


@pytest.mark.parametrize("number", [12, 7001])
def test_pick_cookies_reads_bog_authors_and_keeps_current_filter(monkeypatch, number) -> None:
    url = f"https://bog.ac/t/{number}/3"
    app = _picker_app(monkeypatch, "7002", url, cutoff=url)
    messages = _messagebox_calls(monkeypatch)
    requests, pickers = [], []

    def request(url):
        requests.append(url)
        info = {"id": number, "cookie": "Alpha", "reply": [{"id": 8001, "cookie": "Beta"}]}
        return json.dumps({"type": "ok", "info": info}).encode()

    app.client._request = request
    monkeypatch.setattr(gui, "CookiePicker", lambda *args: pickers.append(args))
    app.pick_cookies()
    assert requests == [f"https://bog.ac/api/threads/{number}/1"]
    app._poll_cookies()

    assert not messages
    assert pickers == [(app.root, {"Alpha": 1, "Beta": 1}, "Alpha", app.hashes_var)]
    assert app.hashes_var.get() == "Beta"


@pytest.mark.parametrize("url", ["1001", "https://bog.ac/t/1001"])
def test_pick_cookies_rejects_a_different_thread(monkeypatch, url) -> None:
    app = _picker_app(monkeypatch, url)
    app.client.fetch_thread_page = lambda *a: {"id": 1002, "user_hash": "Other"}
    app.client._request = lambda url: b'{"type":"ok","info":{"id":1002,"cookie":"Other"}}'

    app.pick_cookies()

    kind, message = app._cookie_queue.get_nowait()
    assert kind == "fail" and "不一致" in message


@pytest.mark.parametrize(("url", "pages", "cutoff", "hint"), [
    ("1001", "1e3", "", "最多页数"), ("1001", "", "1001.5", "截止串号"),
    ("1001", "", "1000", "截止"), ("https://invalid.example/t/1001", "", "", "无法识别"),
    ("²", "", "1000", "无法识别"), ("https://bog.ac/t/1001/0", "", "", "无法识别"),
])
def test_pick_cookies_stops_before_loading_invalid_input(
    live_app, monkeypatch, url, pages, cutoff, hint
) -> None:
    live_app.urls_text.insert("1.0", url)
    live_app.hashes_var.set("Beta")
    live_app.max_pages_var.set(pages)
    live_app.until_thread_var.set(cutoff)
    messages = _messagebox_calls(monkeypatch)
    live_app.apply_settings_to_client = lambda: pytest.fail("不应开始读取")

    live_app.pick_cookies()

    assert len(messages) == 1 and hint in messages[0][2]
    assert str(live_app.pick_cookie_button.cget("state")) == "normal"
    assert live_app.hashes_var.get() == "Beta"
    if hint in ("最多页数", "截止串号"):
        entry = live_app.max_pages_entry if pages else live_app.until_thread_entry
        assert entry.get() == (pages or cutoff) and entry.selection_present()


def test_pick_cookies_restores_button_when_thread_cannot_start(monkeypatch) -> None:
    app = _picker_app(monkeypatch, "1001")
    messages = _messagebox_calls(monkeypatch)

    def fail(self):
        raise RuntimeError("无法启动线程")

    monkeypatch.setattr(_ImmediateThread, "start", fail)
    app.pick_cookies()

    assert app.pick_cookie_button.calls[-1] == {"state": "normal", "text": "从串中挑选…"}
    assert not app.root.after_calls and app._cookie_queue.empty()
    assert messages == [("showerror", "读取失败", "无法启动线程")]

# 监控与设置对话框的输入校验


class _SilentApp(_AddTargetApp):
    """模拟主窗口的串号和饼干输入。"""

    def __init__(
        self,
        settings,
        targets,
        root=None,
        urls=None,
        hashes=None,
        max_pages: int = 0,
    ) -> None:
        super().__init__(settings, targets, root, max_pages=max_pages)
        self._urls = list(urls or [])
        self._hashes = list(hashes or [])

    def _collect_urls(self):
        return list(self._urls)

    def parse_hashes(self):
        return list(self._hashes)


def test_watch_add_from_input_refuses_with_an_empty_box(dialog_root, artifacts_dir, monkeypatch):
    """输入为空时提示用户，监控列表保持不变。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _SilentApp(settings, [], dialog_root, urls=[])
    calls = _messagebox_calls(monkeypatch)

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._add_from_input()
    finally:
        _close(dialog)

    assert calls == [("showwarning", "提示", "请先在主窗口输入串网址或串号。")]
    assert app.persisted == 0


def test_watch_add_from_input_skips_junk_and_duplicates(dialog_root, artifacts_dir):
    """跳过无效地址和与现有监控设置相同的串。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    existing = gui.WatchTarget("https://www.nmbxd1.com/t/7001234", image_mode="url")
    app = _SilentApp(
        settings,
        [existing],
        dialog_root,
        urls=[
            "不是网址",
            "https://www.nmbxd1.com/t/7001234",
            "https://www.nmbxd1.com/t/7009999",
        ],
    )

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._add_from_input()
    finally:
        _close(dialog)

    assert [t.thread_id for t in app.watch_targets] == [7001234, 7009999]
    assert app.persisted == 1, "加完要存盘"


def test_watch_add_from_input_says_when_nothing_was_added(dialog_root, artifacts_dir, monkeypatch):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _SilentApp(settings, [], dialog_root, urls=["垃圾", "还是垃圾"])
    calls = _messagebox_calls(monkeypatch)

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._add_from_input()
    finally:
        _close(dialog)

    assert calls == [("showinfo", "提示", "未识别出串号，请检查主窗口中的输入。")]
    assert app.persisted == 0
    assert app.watch_targets == []


def test_watch_export_does_nothing_when_the_save_dialog_is_cancelled(
    dialog_root, artifacts_dir, monkeypatch
):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [gui.WatchTarget("7001234")])
    asked: list[dict] = []
    monkeypatch.setattr(
        gui.filedialog, "asksaveasfilename", lambda **k: asked.append(k) or ""
    )
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: None)

    dialog = _open_watch(dialog_root, app)
    try:
        before = dialog.status_var.get()
        dialog._export_list()
        after = dialog.status_var.get()
    finally:
        _close(dialog)

    assert asked, "空列表以外的情况本该弹出保存对话框"
    assert after == before, "取消保存不该改状态栏"


def test_unreadable_config_protects_watch_backup(dialog_root, artifacts_dir, monkeypatch):
    settings = AppSettings(_path=artifacts_dir / "config.json", load_failed=True)
    backup = artifacts_dir / "rules.json"
    backup.write_bytes(b'[1000,1001]')
    app = _WatchApp(settings, [gui.WatchTarget("7001234")])
    calls = _messagebox_calls(monkeypatch)
    asked = []
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kw: asked.append(kw) or str(backup))
    dialog = _open_watch(dialog_root, app)
    try:
        dialog._export_list()
    finally:
        _close(dialog)
    assert backup.read_bytes() == b'[1000,1001]' and not asked
    assert any(kind == "showerror" and "读取失败" in message for kind, _, message in calls)


def test_watch_export_preserves_the_active_settings(dialog_root, artifacts_dir, monkeypatch):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    assert settings.save()
    before = settings.config_path.read_bytes()
    app = _WatchApp(settings, [gui.WatchTarget("7001234")])
    calls = _messagebox_calls(monkeypatch)
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: str(settings.config_path))
    dialog = _open_watch(dialog_root, app)
    try:
        dialog._export_list()
    finally:
        _close(dialog)
    assert settings.config_path.read_bytes() == before
    assert any(kind == "showerror" and "配置文件" in message for kind, _, message in calls)


def test_watch_export_reports_a_write_failure(dialog_root, artifacts_dir, monkeypatch):
    from xdao import watch_list

    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [gui.WatchTarget("7001234")])
    calls = _messagebox_calls(monkeypatch)
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: str(artifacts_dir / "x.json"))

    def boom(*args, **kwargs):
        raise watch_list.WatchListError("磁盘满了")

    monkeypatch.setattr(watch_list, "export_targets", boom)

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._export_list()
    finally:
        _close(dialog)

    assert ("showerror", "导出失败", "磁盘满了") in calls


def test_watch_import_does_nothing_when_the_open_dialog_is_cancelled(
    dialog_root, artifacts_dir, monkeypatch
):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [gui.WatchTarget("7001234")])
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: "")

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._import_list()
    finally:
        _close(dialog)

    assert [t.thread_id for t in app.watch_targets] == [7001234]
    assert app.persisted == 0


def test_watch_import_lists_at_most_ten_skipped_entries(dialog_root, artifacts_dir, monkeypatch):
    """导入时最多列出十条跳过的记录，其余只显示数量。"""
    import json

    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [])
    source = artifacts_dir / "来.json"
    source.write_text(
        json.dumps({"targets": [{"url_or_id": f"70012{i}0", "format_key": "docx"} for i in range(12)]}),
        encoding="utf-8",
    )
    shown: list[str] = []
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(source))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, text, **k: shown.append(text))

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._import_list()
    finally:
        _close(dialog)

    assert shown and "…另有 2 条。" in shown[0]
    assert shown[0].count("导出格式无效：docx") == 10


def test_watch_import_of_an_empty_file_says_so(dialog_root, artifacts_dir, monkeypatch):
    import json

    settings = AppSettings(_path=artifacts_dir / "config.json")
    app = _WatchApp(settings, [])
    source = artifacts_dir / "空.json"
    source.write_text(json.dumps({"targets": []}), encoding="utf-8")
    shown: list[str] = []
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(source))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, text, **k: shown.append(text))

    dialog = _open_watch(dialog_root, app)
    try:
        dialog._import_list()
    finally:
        _close(dialog)

    assert shown and "文件中没有监控项。" in shown[0]


def test_watch_edit_refuses_the_hashes_scope_without_any_hash(dialog_root, artifacts_dir, monkeypatch):
    """选择「指定饼干」但未填写饼干时提示用户并停止保存。"""
    target = gui.WatchTarget("7001234", format_key="html")
    app, dialog, edit, target = _open_watch_edit(dialog_root, artifacts_dir, [target])
    calls = _messagebox_calls(monkeypatch)
    try:
        edit.scope_box.current(2)
        edit._save()

        assert calls and calls[0][0] == "showwarning"
        assert "请先在主窗口「筛选与范围」中填写「指定饼干」" in calls[0][2]
        assert app.persisted == 0
        assert edit.winfo_exists(), "没保存就不该关窗，用户还要改回来"
    finally:
        _close(edit)
        _close(dialog)


def test_watch_edit_refuses_a_negative_page_cap(dialog_root, artifacts_dir, monkeypatch):
    target = gui.WatchTarget("7001234", format_key="html")
    app, dialog, edit, target = _open_watch_edit(dialog_root, artifacts_dir, [target])
    calls = _messagebox_calls(monkeypatch)
    try:
        edit.pages_var.set("-3")
        edit._save()

        assert ("showwarning", "提示", f"页数上限不能为负数。填 0 时最多 {gui.SAFETY_MAX_PAGES} 页。") in calls
        assert app.persisted == 0
    finally:
        _close(edit)
        _close(dialog)


def test_settings_dialog_keeps_good_numbers_when_the_input_is_junk(dialog_root, artifacts_dir):
    """超时和重试次数无法解析时恢复默认值。"""
    from xdao.settings import DEFAULT_RETRIES, DEFAULT_TIMEOUT

    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.timeout = 33.0
    settings.retries = 7
    dialog = _open_settings(dialog_root, settings)
    try:
        dialog.timeout_var.set("很久")
        dialog.retries_var.set("几次")
        dialog._save()
    finally:
        _close(dialog)

    assert settings.timeout == DEFAULT_TIMEOUT
    assert settings.retries == DEFAULT_RETRIES


def test_settings_dialog_picks_the_cache_and_browser_folders(dialog_root, artifacts_dir, monkeypatch):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    dialog = _open_settings(dialog_root, settings)
    try:
        monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **k: "E:\\缓存目录")
        monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: "C:\\浏览器.exe")
        dialog._choose_cache()
        dialog._choose_browser()
        assert dialog.cache_var.get() == "E:\\缓存目录"
        assert dialog.browser_var.get() == "C:\\浏览器.exe"

        # 取消文件选择时返回空字符串，保留原值。
        monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **k: "")
        monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: "")
        dialog._choose_cache()
        dialog._choose_browser()
        assert dialog.cache_var.get() == "E:\\缓存目录"
    finally:
        _close(dialog)


def test_update_button_text_survives_a_missing_or_dead_button(monkeypatch):
    """更新按钮不存在或已销毁时跳过文本更新。"""
    import tkinter as tk

    app = _bare_app(_update_button=None)
    app._update_button_text("随便")

    class _Dead:
        def winfo_exists(self) -> bool:
            return False

        def config(self, **kwargs):  # pragma: no cover - 不该被调用
            raise AssertionError("按钮不存在时不该写文案")

    app._update_button = _Dead()
    app._update_button_text("随便")

    class _Gone:
        def winfo_exists(self) -> bool:
            return True

        def config(self, **kwargs):
            raise tk.TclError("窗口已经销毁")

    app._update_button = _Gone()
    app._update_button_text("随便")


def test_refresh_cache_info_survives_unreadable_files(tmp_path, monkeypatch):
    """某个缓存目录被占用时仍显示剩余的统计并注明有跳过。"""
    import os

    cache_dir = tmp_path / "cache"
    (cache_dir / "threads").mkdir(parents=True)
    (cache_dir / "threads" / "50000001.json").write_text("{}", encoding="utf-8")
    (cache_dir / "images").mkdir()
    real_scandir = os.scandir

    def flaky(path):
        if path == cache_dir / "images":
            raise OSError("读不了")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", flaky)
    info = _Var()
    app = _bare_app(
        root=FakeRoot(),
        cache_info_var=info,
        output_var=_Var("D:\\XY"),
        settings=__import__("types").SimpleNamespace(resolved_cache_dir=lambda _chosen: cache_dir),
    )
    monkeypatch.setattr(gui, "resolve_cache_dir", lambda _: pytest.fail("统计不应探测目录"))

    app.refresh_cache_info()
    _poll_cache_results(app)

    assert info.get().startswith("缓存估算：1 个串 · 0 页 · 0 张图片 · 0.0 MB")
    assert "部分路径已跳过" in info.get()


def test_refresh_cache_info_explains_a_fallback_directory(tmp_path, monkeypatch):
    cache_dir = tmp_path / "temp-cache"
    cache_dir.mkdir()
    requested = tmp_path / "requested"
    info = _Var()
    app = _bare_app(
        root=FakeRoot(),
        cache_info_var=info,
        output_var=_Var("D:\\XY"),
        settings=SimpleNamespace(resolved_cache_dir=lambda _chosen: requested),
    )
    monkeypatch.setattr(
        gui,
        "resolve_cache_dir",
        lambda _requested: (cache_dir, "原目录写不进去"),
    )

    assert app.current_cache_dir() == cache_dir
    monkeypatch.setattr(gui, "resolve_cache_dir", lambda _: pytest.fail("统计不应探测目录"))
    app.refresh_cache_info()
    _poll_cache_results(app)

    assert str(cache_dir) in info.get() and str(requested) in info.get()
    assert "（原目录" in info.get()
    assert "不可写，已自动切换目录" in info.get()


def test_offer_download_offers_the_in_place_upgrade(dialog_root, monkeypatch):
    """支持原地升级时，确认下载后开始升级。"""
    from types import SimpleNamespace

    from xdao import updater

    monkeypatch.setattr(updater, "plan_upgrade", lambda: SimpleNamespace(possible=True, reason=""))
    prompts = []
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda title, text: prompts.append(text) or True)
    app = _UpdateApp(dialog_root)

    class _Result:
        url = "https://example.invalid/dl"
        asset_url = "https://example.invalid/pkg.zip"
        asset_size = 12 * 1024 * 1024

        def line(self) -> str:
            return "有新版本 1.2.3"

    gui.App._offer_download(app, _Result())

    assert "现在下载新版本（12.0 MB）吗？" in prompts[0]
    assert "自检通过后，需再次确认安装" in prompts[0]
    assert len(app.upgrades_started) == 1


def test_offer_download_says_why_it_cannot_upgrade_in_place(dialog_root, monkeypatch):
    from types import SimpleNamespace

    from xdao import updater

    monkeypatch.setattr(
        updater,
        "plan_upgrade",
        lambda: SimpleNamespace(possible=False, reason="当前不是免安装版，不能原地升级。"),
    )
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: False)
    app = _UpdateApp(dialog_root)

    class _Result:
        url = "https://example.invalid/dl"
        asset_url = ""
        asset_size = 0

        def line(self) -> str:
            return "有新版本 1.2.3"

    gui.App._offer_download(app, _Result())

    assert any("不能原地升级" in line for line in app.logged)


def test_offer_download_logs_the_line_when_there_is_no_url(dialog_root, monkeypatch):
    from types import SimpleNamespace

    from xdao import updater

    monkeypatch.setattr(updater, "plan_upgrade", lambda: SimpleNamespace(possible=False, reason=""))
    app = _UpdateApp(dialog_root)

    class _Result:
        url = ""
        asset_url = ""
        asset_size = 0

        def line(self) -> str:
            return "有新版本，但找不到下载地址"

    gui.App._offer_download(app, _Result())

    assert app.logged == ["有新版本，但找不到下载地址"]
# 手动导出与监控的并发抓页设置


def test_settings_dialog_starts_from_the_saved_page_workers(dialog_root, artifacts_dir):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.page_workers = 3
    dialog = _open_settings(dialog_root, settings)
    try:
        assert dialog.page_workers_var.get() == "3"
    finally:
        _close(dialog)


def test_settings_dialog_saves_the_page_workers(dialog_root, artifacts_dir):
    settings = AppSettings(_path=artifacts_dir / "config.json")
    dialog = _open_settings(dialog_root, settings)
    try:
        dialog.page_workers_var.set("4")
        dialog._save()
    finally:
        _close(dialog)

    assert settings.page_workers == 4
    saved = json.loads((artifacts_dir / "config.json").read_text(encoding="utf-8"))
    assert saved["page_workers"] == 4


@pytest.mark.parametrize("value", ("99", "0", "-3"))
def test_settings_dialog_clamps_the_page_workers(dialog_root, artifacts_dir, value):
    """保存时将同时抓页数限制在 1 至 6 之间。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    dialog = _open_settings(dialog_root, settings)
    try:
        dialog.page_workers_var.set(value)
        dialog._save()
    finally:
        _close(dialog)

    assert 1 <= settings.page_workers <= 6


@pytest.mark.parametrize("bad", ("abc", "", "2.5"))
def test_settings_dialog_keeps_a_good_page_workers_when_the_input_is_bad(
    dialog_root, artifacts_dir, bad
):
    """同时抓页数无法解析为整数时保留原值。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.page_workers = 5
    dialog = _open_settings(dialog_root, settings)
    try:
        dialog.page_workers_var.set(bad)
        dialog._save()
    finally:
        _close(dialog)

    assert settings.page_workers == 5


def test_gui_export_opens_the_fetcher_with_the_configured_page_workers(
    artifacts_dir, monkeypatch
):
    """手动导出使用设置中的同时抓页数创建抓取器。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.page_workers = 4
    inits: list[dict] = []

    class RecordingFetcher:
        def __init__(self, *args, **kwargs) -> None:
            inits.append(kwargs)

        def fetch(self, url, **kwargs):
            return SimpleNamespace(
                meta=SimpleNamespace(thread_id="50000001", title="测试串", po_hash="PO"),
                posts=[],
                reason="测试用抓取结果",
                retry_note="",
                cache_warning="",
            )

    monkeypatch.setattr(gui, "CachedThreadFetcher", RecordingFetcher)
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: _RecordingExporter())
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)

    app = _FakeApp(settings, artifacts_dir / "out")
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])

    assert [kwargs["page_workers"] for kwargs in inits] == [4]


def test_gui_watch_check_hands_page_workers_to_the_check(artifacts_dir, monkeypatch):
    """单轮监控检查使用设置中的同时抓页数。"""
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.page_workers = 3
    calls: list[dict] = []

    def fake_check(client, target, output_dir, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(target=target, error="", exported=None)

    monkeypatch.setattr(gui, "check_once", fake_check)
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)

    app = _FakeWatchApp(
        settings, artifacts_dir / "out", gui.WatchTarget("7001", format_key="html")
    )
    gui.App.check_watch_once(app)

    assert calls, "检查一轮都没跑"
    assert calls[0]["page_workers"] == 3


# 导出报告、预计剩余时间与限流后的并发设置


def _patch_gui_export_with_note(monkeypatch, note: str = ""):
    """模拟可附带缺页说明的抓取结果，记录抓取参数。"""
    calls: list[tuple[str, dict]] = []

    class RecordingFetcher:
        page_workers = 2

        def __init__(self, *args, **kwargs) -> None:
            pass

        def fetch(self, url, **kwargs):
            calls.append((url, kwargs))
            return SimpleNamespace(
                meta=SimpleNamespace(thread_id="50000001", title="测试串", po_hash="PO"),
                posts=[],
                reason="测试用抓取结果",
                retry_note=note,
                cache_warning="",
            )

    exporter = _RecordingExporter()
    monkeypatch.setattr(gui, "CachedThreadFetcher", RecordingFetcher)
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: exporter)
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)
    return calls


def _drain(app) -> list[tuple[str, object]]:
    """手动读取导出队列中的全部消息。"""
    messages: list[tuple[str, object]] = []
    while True:
        try:
            messages.append(app._export_queue.get_nowait())
        except queue.Empty:
            return messages


def test_gui_export_writes_a_report_when_a_thread_is_incomplete(
    artifacts_dir, monkeypatch
):
    """有缺页时在导出目录写入报告，列出串号和缺页原因。"""
    note = "第 3 页抓了 2 次都没成功"
    _patch_gui_export_with_note(monkeypatch, note=note)
    out = artifacts_dir / "out"
    out.mkdir()
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    app = _FakeApp(settings, out)
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])
    messages = _drain(app)

    reports = sorted(out.glob("导出报告-*.txt"))
    assert len(reports) == 1
    text = reports[0].read_text(encoding="utf-8")
    assert note in text
    assert "No.50000001" in text
    assert any(
        kind == "log" and "缺页/缺图的清单已写入" in payload for kind, payload in messages
    )


@pytest.mark.parametrize(("merge", "count"), [(False, 1), (False, 2), (True, 2)])
def test_gui_does_not_attach_new_notes_to_skipped_documents(artifacts_dir, monkeypatch, merge, count):
    _patch_gui_export_with_note(monkeypatch, note="缺第 3 页")
    exporter = _MergeExporter()
    exporter.last_skipped = True
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: exporter)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.merge_export = merge
    settings.skip_existing = True
    out = artifacts_dir / "out"
    out.mkdir()
    app = _FakeApp(settings, out)
    gui.App.start(app, ["50000001", "7001002"][:count])
    messages = _drain(app)
    done = next(payload for kind, payload in messages if kind == "done")
    assert done[:3] == (count, count, []) and not done[4]
    assert not list(out.glob("导出报告-*.txt"))
    assert any("跳过已有文件" in str(msg) for kind, msg in messages if kind == "log")

    infos = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, body: infos.append((title, body)))
    for method in ("showwarning", "askyesno"):
        monkeypatch.setattr(gui.messagebox, method, lambda *a, **kw: pytest.fail("不应提示缺页或登录"))
    gui.App._finish(app, *done)

    (title, body), = infos
    assert title == app._activity_state[0] == "全部跳过"
    assert app._activity_state[2] == "warn"
    assert app.progress_var.get().startswith("全部跳过")
    for text in (body, app.progress_var.get(), app._activity_state[1], "\n".join(app.logs)):
        assert f"新导出 0 个串，跳过已有成品 {count} 个串" in text
    assert "未更新" in body and str(out) in body
    assert "设置 → 导出" in body and "关闭「跳过已有的非空文件」" in body
    assert "开始导出" in body and "缺第 3 页" not in body


def test_gui_export_writes_no_report_when_everything_is_clean(artifacts_dir, monkeypatch):
    """导出完整时跳过生成空报告。"""
    _patch_gui_export_with_note(monkeypatch)
    out = artifacts_dir / "out"
    out.mkdir()
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"

    app = _FakeApp(settings, out)
    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])
    messages = _drain(app)

    assert list(out.glob("*.txt")) == []
    assert not any("缺页/缺图的清单" in str(payload) for _, payload in messages)


def test_gui_export_puts_the_estimate_into_the_progress_line():
    """导出进度显示预计剩余时间。"""
    app = _FakeApp(AppSettings(), Path("."))
    app._exporting = True
    app._finish = lambda *a, **k: None
    app._export_queue.put(("progress", (1, 3, "[2/3] https://example/t/1", 125.0)))
    app._export_queue.put(("done", (1, 3, [], 1.0)))

    gui.App._poll_export(app)

    assert "约剩 2 分 5 秒" in app.progress_var.get()


def test_gui_export_progress_without_an_estimate_still_works():
    """兼容不含剩余时间的三元组进度消息。"""
    app = _FakeApp(AppSettings(), Path("."))
    app._exporting = True
    app._finish = lambda *a, **k: None
    app._export_queue.put(("progress", (1, 3, "[2/3] https://example/t/1")))
    app._export_queue.put(("done", (1, 3, [], 1.0)))

    gui.App._poll_export(app)

    assert app.progress_var.get() == "[2/3] https://example/t/1（1/3）"


def test_a_rate_limited_export_remembers_the_serial_fallback(artifacts_dir, monkeypatch):
    """同时抓页数从 4 降至 2 后，保存调整后的设置。"""
    _patch_gui_export_with_note(monkeypatch)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    settings.page_workers = 4  # 模拟抓取器返回的并发数为 2

    app = _FakeApp(settings, artifacts_dir / "out")
    persisted: list[int] = []
    app.persist_prefs = lambda: persisted.append(settings.page_workers)
    app._finish = lambda *a, **k: None
    app._exporting = True

    gui.App.start(app, ["https://www.nmbxd1.com/t/50000001"])
    gui.App._poll_export(app)

    assert settings.page_workers == 2
    # 开始导出时会保存初始值，此处检查调整后的最后一次保存。
    assert persisted[-1] == 2
    assert any("同时抓页数" in line and "2" in line for line in app.logs)
    assert not any("并保存设置" in line for line in app.logs)


def test_gui_batch_collision_with_same_title(artifacts_dir, monkeypatch):
    class Fetcher:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, entry, **kwargs):
            return SimpleNamespace(
                meta=SimpleNamespace(thread_id=int(entry), title="同名", po_hash="PO"),
                posts=[], reason="测试", retry_note="", cache_warning="",
            )

    monkeypatch.setattr(gui, "CachedThreadFetcher", Fetcher)
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)
    settings = AppSettings(_path=artifacts_dir / "config.json")
    settings.userhash = "TESTHASH"
    app = _FakeApp(settings, artifacts_dir / "out")
    app.current_format = lambda: "txt"
    gui.App.start(app, ["50000001", "7001002"])
    assert {p.stem for p in app._output.glob("*.txt")} == {"同名", "No.7001002 同名"}, _drain(app)
