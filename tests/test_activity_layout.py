"""真实 Tk 右栏布局，独立于左栏分配及本机的配置。"""

from __future__ import annotations

from itertools import pairwise
from tkinter import filedialog, messagebox, ttk
from unittest.mock import Mock

import pytest

from xdao import gui, theme
from xdao.settings import AppSettings

from .conftest import make_root


@pytest.fixture(params=[theme.LIGHT, theme.DARK], ids=["light", "dark"])
def activity(request):
    root = make_root()
    previous = theme.PALETTE, theme.font_scale()
    try:
        root.geometry("360x530+3000+3000")
        theme.set_font_scale(1.5)
        gui.apply_theme(root, request.param)
        gui.refresh_fonts(root)
        gui.refresh_colors()
        # 仅搭建右栏，不初始化设置、网络客户端或定时任务。
        app = gui.App.__new__(gui.App)
        app.root = root
        app._error_cursor = "1.0"
        parent = ttk.Frame(root)
        parent.pack(fill="both", expand=True)
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(1, weight=1)
        app._build_activity_card(parent)
        root.update()
        yield app
    finally:
        theme.set_palette(previous[0])
        theme.set_font_scale(previous[1])
        gui.refresh_colors()
        gui.refresh_fonts(root)
        root.destroy()


def _assert_visible(app, widget):
    name = widget.cget("text") if "text" in widget.keys() else widget.winfo_class()
    assert widget.winfo_ismapped(), name
    assert widget.winfo_width() >= widget.winfo_reqwidth(), name
    assert widget.winfo_height() >= widget.winfo_reqheight(), name
    assert widget.winfo_rootx() >= app.root.winfo_rootx(), name
    assert widget.winfo_rootx() + widget.winfo_width() <= app.root.winfo_rootx() + app.root.winfo_width(), name
    assert widget.winfo_rooty() + widget.winfo_height() <= app.log_text.winfo_rooty(), name


def test_log_tools_fit_at_large_font_and_return_to_one_row(activity):
    app = activity
    buttons = [w for w in gui.Card._walk(app.root) if isinstance(w, ttk.Button)]
    assert {b.cget("text") for b in buttons} == {"检查更新", "自检", "清空", "保存…", "下一错误"}
    for status in ("检查更新", "升级中 123456 KB", "有新版本"):
        app._update_button_text(status)
        app.root.update()
        for widget in [*buttons, app._log_filter, app._error_label]:
            _assert_visible(app, widget)
        assert app.log_text.winfo_height() >= 120
    app.root.geometry("810x530")
    app.root.update()
    assert len({b.winfo_rooty() for b in buttons}) == 1
    for button in buttons:
        _assert_visible(app, button)


def _filter(app, value):
    app._log_filter.set(value)
    app._log_filter.event_generate("<<ComboboxSelected>>")
    app.root.update()


def _visible_text(app):
    log = app.log_text
    return log.tk.call(str(log), "get", "-displaychars", "1.0", "end-1c")


def test_log_filter_keeps_multiline_entries_and_saves_everything(activity, monkeypatch, artifacts_dir):
    app = activity
    app.log("准备开始\n准备第二行")
    app.log("已保存：结果")
    app.log("部分缺图：图片下载中断\n需要重试")
    app.log("导出失败：第一条\n详情")
    original = app.log_text.get("1.0", "end-1c")
    _filter(app, "警告与错误")
    assert _visible_text(app) == "".join(original.splitlines(keepends=True)[3:])
    _filter(app, "仅错误")
    assert _visible_text(app) == "".join(original.splitlines(keepends=True)[5:])
    app.log("提示：暂不显示")
    unchanged = _visible_text(app)
    app.log("导出失败：第二条")
    assert _visible_text(app).startswith(unchanged)
    assert "提示" not in _visible_text(app) and "第二条" in _visible_text(app)
    assert app._error_label.cget("text") == "2 条错误"
    assert app._error_button.instate(["!disabled"])
    for expected in ("第一条\n详情", "第二条", "第一条\n详情"):
        app._error_button.invoke()
        assert app.log_text.get("sel.first", "sel.last").endswith(expected)
    path = artifacts_dir / "complete.log"
    monkeypatch.setattr(filedialog, "asksaveasfilename", lambda **kw: str(path))
    complete = app.log_text.get("1.0", "end-1c")
    app.save_log()
    assert path.read_text(encoding="utf-8") == complete
    _filter(app, "全部日志")
    assert _visible_text(app) == app.log_text.get("1.0", "end-1c")
    assert _visible_text(app).startswith(original)


def test_log_placeholder_and_error_button_follow_filter_and_clear(activity):
    app = activity
    assert app._log_empty.winfo_ismapped()
    assert not app.log_text.get("1.0", "end-1c")
    assert app._error_button.instate(["disabled"])
    app.log("开始任务")
    app.root.update()
    assert not app._log_empty.winfo_ismapped()
    _filter(app, "仅错误")
    app.log("警告：稍后重试")
    app.root.update()
    assert not _visible_text(app)
    assert app._log_empty.winfo_ismapped()
    assert "错误" in app._log_empty.cget("text")
    app.log("导出失败：第一次")
    app.root.update()
    assert not app._log_empty.winfo_ismapped()
    app.clear_log()
    app.root.update()
    assert app._log_filter.get() == "仅错误"
    assert app._log_empty.winfo_ismapped()
    assert app._error_button.instate(["disabled"])
    assert app._error_label.cget("text") == "0 条错误"
    assert not app.log_text.get("1.0", "end-1c")
    assert str(app.log_text.cget("state")) == "disabled"


@pytest.fixture
def full_app(artifacts_dir, request):
    root = make_root()
    previous = theme.PALETTE, theme.font_scale(), theme.dpi_scale(), root.tk.call("tk", "scaling")
    try:
        large = getattr(request, "param", None) == "large"
        if large:
            root.tk.call("tk", "scaling", 2.0)
            theme.set_dpi_scale(1.5)
        root.geometry("1060x760+3000+3000")
        settings = AppSettings(
            _path=artifacts_dir / "config.json", cache_dir=str(artifacts_dir / "cache"),
            output_dir=str(artifacts_dir / "out"), theme_name="light", ui_font_scale=1.5 if large else 1.0,
        )
        app = gui.App(root, settings=settings, maintenance=False)
        if large:
            root.minsize(940, 680)
            root.geometry("940x680")
        root.update()
        yield app
    finally:
        theme.set_palette(previous[0])
        theme.set_font_scale(previous[1])
        theme.set_dpi_scale(previous[2])
        root.tk.call("tk", "scaling", previous[3])
        gui.refresh_colors()
        gui.refresh_fonts(root)
        root.destroy()


@pytest.mark.parametrize("full_app", ["large"], indirect=True)
def test_startup_log_follows_new_entries_until_manually_scrolled(full_app):
    app = full_app
    log = app.log_text
    assert log.yview() == (0.0, 1.0)
    for index in range(10):
        app.log(f"已导出第 {index + 1} 个串")
    app.root.update()
    assert log.yview()[1] == 1
    assert log.dlineinfo("end-2c") is not None
    app._present_activity("还有待重试项", "剩余 2 项", "warn", 1234, 1234)
    app.root.update()
    app.log("还有待重试项")
    app.root.update()
    assert log.yview()[1] == 1
    log.yview_moveto(0)
    app._present_activity("导出中", "正在抓取", "accent", 1, 2)
    app.root.update()
    app.log("继续导出")
    app.root.update()
    assert log.index("@0,0") == "1.0"
    log.yview_moveto(1)
    app.log("导出结束")
    app.root.update()
    assert log.yview()[1] == 1


@pytest.mark.parametrize("full_app", ["large"], indirect=True)
def test_compact_progress_keeps_counts_horizontal_and_log_visible(full_app):
    app = full_app
    line = int(app.root.tk.call("font", "metrics", gui.MONO_FONT, "-linespace"))
    for phase, done, total, eta in (
        ("还有待重试项", 1, 1, 0),
        ("还有待重试项", 1234, 1234, 0),
        ("合并文件不完整", 100, 150, 0),
        ("导出中", 12345, 30000, 45240),
    ):
        app._present_activity(phase, "任务详情", "warn", done, total, eta)
        app.root.update()
        label = app._activity_eta
        assert app._activity_state[0] == phase
        assert app._activity_pill._text == phase
        assert f"{done}/{total}" in label.cget("text").replace(" ", "")
        if eta:
            assert "剩" in label.cget("text")
        assert app.log_text.winfo_ismapped()
        assert app.log_text.winfo_height() >= 2 * line + theme.gap(3)
        assert label.winfo_height() <= app._activity_pill.winfo_height() * (2 if eta else 1)
        for widget in (app._activity_metric, label, app._activity_pill, app._activity_detail):
            _assert_visible(app, widget)
    # Tk 默认会把测试窗口限制在运行机的屏幕尺寸以内。
    app.root.maxsize(1500, 950)
    app.root.geometry("1500x950")
    app.root.update()
    assert (app.root.winfo_width(), app.root.winfo_height()) == (1500, 950)
    assert "12345 / 30000" in label.cget("text")
    assert "12 小时 34 分" in label.cget("text")


def test_filter_and_error_count_survive_theme_and_font_rebuilds(full_app):
    app = full_app
    app.log("准备开始")
    app.log("导出失败：第一条")
    app.log("导出失败：第二条")
    _filter(app, "仅错误")
    visible = _visible_text(app)
    for change, value in ((app.switch_theme, "dark"), (app.switch_font_scale, 1.5)):
        assert change(value, persist=False)
        app.root.update()
        assert app._log_filter.get() == "仅错误"
        assert _visible_text(app) == visible
        assert "准备开始" in app.log_text.get("1.0", "end-1c")
        assert app._error_label.cget("text") == "2 条错误"
        assert app._error_button.instate(["!disabled"])
        assert not app._log_empty.winfo_ismapped()
    app.log("导出失败：第三条")
    assert app._error_label.cget("text") == "3 条错误"


def test_idle_activity_follows_nonblank_input_across_rebuilds(full_app, monkeypatch):
    app = full_app
    assert app._activity_metric.cget("text") == "等待输入"
    collect = Mock(wraps=app._collect_urls)
    monkeypatch.setattr(app, "_collect_urls", collect)
    app.urls_text.insert("1.0", "7001\n \n待核对\n\t\n7001\n")
    app.root.update()
    assert app._activity_metric.cget("text") == "已输入 3 行"
    assert "开始导出" in app._activity_detail.cget("text")
    app.root.geometry("940x680")
    app.root.update()
    collect.assert_called_once_with()
    for change, value in ((app.switch_theme, "dark"), (app.switch_font_scale, 1.5)):
        assert change(value, persist=False)
        app.root.update()
        assert app._activity_metric.cget("text") == "已输入 3 行"
        assert "开始导出" in app._activity_detail.cget("text")
    app.urls_text.replace("1.0", "end", " \n \t\n")
    app.root.update()
    assert app._activity_metric.cget("text") == "等待输入"
    assert "网址或串号" in app._activity_detail.cget("text")


def test_idle_activity_fits_small_window_at_large_scale(full_app):
    app = full_app
    app.root.tk.call("tk", "scaling", 2.0)
    theme.set_dpi_scale(1.5)
    app.switch_font_scale(1.5, persist=False)
    app.root.minsize(940, 680)
    app.root.geometry("940x680")
    for count in (0, 3, 12345, 0):
        app.urls_text.replace("1.0", "end", "7001\n" * count)
        app.root.update()
        metric = app._activity_metric.cget("text")
        if count:
            assert f"{count} 行" in metric
        else:
            assert metric == "等待输入"
        detail = app._activity_detail.cget("text")
        assert ("开始导出" if count else "网址或串号") in detail
        assert "…" not in detail and "\n" not in detail and not app._activity_detail.cget("cursor")
        for widget in (app._activity_metric, app._activity_detail, app._activity_pill):
            _assert_visible(app, widget)
        assert app._activity_metric.winfo_rootx() + app._activity_metric.winfo_width() <= app._activity_pill.winfo_rootx()


def test_input_edits_preserve_active_and_finished_progress(full_app):
    app = full_app
    for index, state in enumerate((
        ("准备中", "正在准备", "accent", 0, 0, 0),
        ("导出中", "正在抓取", "accent", 2, 5, 31),
        ("已完成", "已保存文件", "ok", 5, 5, 0),
        ("导出失败", "抓取失败", "danger", 0, 5, 0),
        ("已取消", "保留已完成部分", "warn", 2, 5, 0),
    )):
        app._present_activity(*state)
        app.root.update()
        metric = app._activity_metric.cget("text")
        app.urls_text.insert("end", "7001\n")
        app.root.update()
        assert app._activity_state == state and app._activity_metric.cget("text") == metric
        assert app.switch_theme("dark" if index % 2 == 0 else "light", persist=False)
        app.root.update()
        assert app._activity_state == state and app._activity_metric.cget("text") == metric
        assert app._activity_detail.cget("text") == state[1]


def test_compact_progress_only_shows_100_percent_when_all_items_are_done(activity):
    app = activity
    app.root.geometry("360x430")
    for phase, tone, done, expected in (
        ("导出中", "accent", 0, "0%"),
        ("导出中", "accent", 416, "42%"),
        ("导出中", "accent", 995, "99%"),
        ("导出中", "accent", 999, "99%"),
        ("有失败项", "warn", 999, "99%"),
        ("已完成", "ok", 1000, "100%"),
    ):
        app._present_activity(phase, phase, tone, done, 1000)
        app.root.update()
        assert app._activity_compact
        assert app._activity_metric.cget("text") == expected
        assert app._activity_eta.cget("text") == f"{done} / 1000"
        widgets = (app._activity_metric, app._activity_eta, app._activity_pill)
        for widget in widgets:
            _assert_visible(app, widget)
        for left, right in pairwise(widgets):
            assert left.winfo_rootx() + left.winfo_width() <= right.winfo_rootx()


def test_progress_and_remaining_time_fit_as_task_and_width_change(activity):
    app = activity
    app._present_activity("导出中", "正在抓取回复", "accent", 7, 10, 2)
    app.root.update()
    _assert_visible(app, app._activity_eta)
    app._present_activity("导出中", "正在抓取回复", "accent", 12345, 30000, 45240)
    for width in (360, 810, 360):
        app.root.geometry(f"{width}x530")
        app.root.update()
        assert app._activity_metric.cget("text") == "41%"
        assert "12345 / 30000" in app._activity_eta.cget("text")
        assert "12 小时 34 分" in app._activity_eta.cget("text")
        _assert_visible(app, app._activity_metric)
        _assert_visible(app, app._activity_eta)
        assert app._activity_eta.winfo_rooty() + app._activity_eta.winfo_height() <= app.progress_bar.winfo_rooty()
        assert app.log_text.winfo_height() >= 120


def test_long_detail_is_accessible_and_resizing_restores_normal_summary(activity, monkeypatch):
    app = activity
    detail = "正在下载附件：" + "文件名" * 100
    shown = []
    monkeypatch.setattr(messagebox, "showinfo", lambda _title, body, **kw: shown.append(body))
    app._present_activity("导出中", detail, "accent", 7, 10, 2)
    for height, lines in ((710, 2), (430, 1), (710, 2)):
        app.root.geometry(f"360x{height}")
        app.root.update()
        summary = app._activity_detail.cget("text")
        assert len(summary.splitlines()) == lines
        assert summary.endswith("…")
        assert bool(app._activity_title.winfo_ismapped()) == (lines == 2)
        assert app.log_text.winfo_height() >= 100
        app._activity_detail.event_generate("<Button-1>")
    assert shown == [detail] * 3
    app._present_activity("已完成", "导出完成", "ok", 10, 10)
    app._activity_detail.event_generate("<Button-1>")
    assert shown == [detail] * 3


@pytest.mark.parametrize(("width", "dpi"), [(1326, 1.5), (984, 1.25)])
def test_readable_log_when_dpi_and_font_scaling_stack(artifacts_dir, width, dpi):
    root = make_root()
    original = theme.PALETTE, theme.font_scale(), theme.dpi_scale(), root.tk.call("tk", "scaling")
    try:
        root.tk.call("tk", "scaling", dpi * 96 / 72)
        theme.set_dpi_scale(dpi)
        settings = AppSettings(
            _path=artifacts_dir / "config.json", cache_dir=str(artifacts_dir / "cache"),
            output_dir=str(artifacts_dir / "out"), ui_font_scale=1.5,
        )
        app = gui.App(root, settings=settings, maintenance=False)
        root.minsize(1, 1)
        root.maxsize(width, 688)
        root.geometry(f"{width}x688+3000+3000")
        root.update()
        assert (root.winfo_width(), root.winfo_height()) == (width, 688)
        line = int(root.tk.call("font", "metrics", gui.MONO_FONT, "-linespace")) + 2 * theme.gap(0.5)
        for label in (None, "下载附件 " + "很长的文件名\n" * 150):
            if label:
                app._update_button_text("升级中 123456 KB")
                app._present_activity("导出中", label, "accent", 12345, 30000, 45240)
                root.update()
            assert app.log_text.winfo_height() >= line * 3 + theme.gap(3)
            for w in (app._activity_pill, app._activity_detail, app._log_filter, app._error_button, app._update_button):
                _assert_visible(app, w)
        assert app._activity_state[1] == label
        assert app._activity_detail.cget("text").endswith("…")
        _assert_visible(app, app._activity_metric)
        _assert_visible(app, app._activity_eta)
        assert app._activity_metric.cget("text") == "41%"
        assert "12345 / 30000" in app._activity_eta.cget("text")
    finally:
        theme.set_palette(original[0])
        theme.set_font_scale(original[1])
        theme.set_dpi_scale(original[2])
        root.tk.call("tk", "scaling", original[3])
        gui.refresh_colors()
        gui.refresh_fonts(root)
        root.destroy()
