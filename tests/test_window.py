"""经典主窗口的布局、交互和后台任务回归测试。"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import uuid
from pathlib import Path
from tkinter import ttk

import pytest

from xdao import gui, theme
from xdao.cache import ThreadCache
from xdao.settings import AppSettings

from tests import make_post

from .conftest import ARTIFACTS_ROOT, make_root


_WINDOW_LAYOUT = ARTIFACTS_ROOT / f"window-layout-{uuid.uuid4().hex}"


@pytest.fixture(scope="module", autouse=True)
def isolated_settings():
    """让 AppSettings.load 使用测试专属的配置、导出和缓存目录。"""
    probe = make_root()
    probe.destroy()

    base = _WINDOW_LAYOUT
    out_dir = base / "out"
    cache_dir = base / "cache"
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    def fake_load(cls):  # noqa: ANN001 - 模拟 classmethod
        settings = cls(_path=base / "config.json")
        settings.output_dir = str(out_dir)
        settings.cache_dir = str(cache_dir)
        settings.use_cache = True
        settings.notify = False
        settings.watch_targets = []
        settings.userhash = None
        return settings

    try:
        # 上下文退出时恢复原 classmethod，以便后续测试的配置子类指定路径。
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(AppSettings, "load", classmethod(fake_load))
            yield
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(scope="module")
def root_window():
    """整组用例复用根窗口，减少 Windows 上反复初始化 Tk 的开销和失败风险。"""
    root = make_root()
    yield root
    root.destroy()


@pytest.fixture
def app(root_window: tk.Tk) -> gui.App:
    """每个用例重建子控件。窗口移到屏幕外并保持映射，便于测量实际布局。"""
    for child in root_window.winfo_children():
        child.destroy()
    root_window.geometry("1060x760+3000+3000")
    # 禁用后台维护，避免旧实例的定时器在后续用例中触发。
    instance = gui.App(root_window, maintenance=False)
    for _ in range(3):
        root_window.update_idletasks()
        root_window.update()
    return instance


def _grid_child(parent: tk.Misc, row: int, column: int) -> tk.Misc:
    for child in parent.grid_slaves(row=row, column=column):
        return child
    raise AssertionError(f"row={row} column={column} 没有子控件")


@pytest.fixture
def columns(app: gui.App) -> tuple[tk.Misc, tk.Misc]:
    outer = app.root.winfo_children()[0]
    return _grid_child(outer, 1, 0), _grid_child(outer, 1, 1)


def wait_visible(widget: tk.Misc, width: int = 1, timeout: float = 3.0) -> bool:
    """处理 Tk 事件，等待控件完成映射并达到指定宽度。"""
    deadline = time.monotonic() + timeout
    while True:
        widget.update_idletasks()
        widget.update()
        if widget.winfo_ismapped() and widget.winfo_width() >= width:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


# 窗口标题和状态


def test_window_title_and_geometry(app: gui.App) -> None:
    assert app.root.title() == "X岛串导出"
    # 1024×768 桌面可能限制默认窗口尺寸，因此只校验 940×680 下限。
    default = [int(part) for part in app.root.geometry().split("+")[0].split("x")]
    assert default[0] >= 940 and default[1] >= 680
    assert app.root.minsize() == (940, 680)


def test_window_uses_the_theme_background(app: gui.App) -> None:
    assert app.root.cget("bg").lower() == theme.PALETTE.bg.lower()


def test_login_pill_follows_the_saved_cookie(app: gui.App) -> None:
    """登录标记单独保存文本，需与状态变量同步，换肤后也应保留。"""
    app.settings.userhash = None
    app.show_login_state()
    assert app.status_var.get() == "未登录"
    assert app.status_pill._text == "未登录"

    app.settings.userhash = "TESTHASH"
    app.show_login_state()
    assert app.status_var.get() == "已配置登录"
    assert app.status_pill._text == "已配置登录"
    app.switch_theme("dark", persist=False)
    assert app.status_pill._text == "已配置登录"


# 左右栏布局


def test_left_column_keeps_its_fixed_width(columns) -> None:  # noqa: ANN001
    left, right = columns
    # 关闭尺寸传播后，请求宽度可能仍是画布默认值，因此测量布局后的实际宽度。
    # 上限额外预留 24 像素，容纳小屏幕上可能出现的竖向滚动条。
    expected = theme.settings_column_width()
    assert expected <= left.winfo_width() <= expected + 24, (
        f"左栏宽度 {left.winfo_width()} 不在 {expected}~{expected + 24} 之间"
    )
    assert right.winfo_width() > 200, "右栏被左栏挤扁了（历史上曾只剩 39px）"


def test_right_column_gets_all_the_spare_width(columns) -> None:  # noqa: ANN001
    left, right = columns
    width = left.winfo_toplevel().winfo_width()
    assert right.winfo_width() > left.winfo_width()
    # 右栏占用剩余宽度，扣除边框和栏间距。
    assert right.winfo_width() >= width - left.winfo_width() - 40, (
        f"右栏只有 {right.winfo_width()}，窗口宽 {width}、左栏 {left.winfo_width()}"
    )


def test_columns_do_not_overlap(columns) -> None:  # noqa: ANN001
    left, right = columns
    assert left.winfo_x() + left.winfo_width() <= right.winfo_x() + 1


def scroll_canvas(app: gui.App) -> tk.Canvas:
    """返回左栏的滚动画布，固定操作栏位于滚动区之外。"""
    columns = _grid_child(app.root.winfo_children()[0], 1, 0)
    holder = _grid_child(columns, 0, 0)
    for child in holder.winfo_children():
        if isinstance(child, tk.Canvas):
            return child
    raise AssertionError("左栏里没找到滚动区的画布")


def test_scroll_area_does_not_show_a_scrollbar_when_it_fits(app: gui.App) -> None:
    """默认布局无需滚动。1024×768 桌面上，系统可能将 1060×760 限制为 1028×728。"""
    app.root.geometry("1060x760")
    for _ in range(3):
        app.root.update_idletasks()
        app.root.update()
    assert app._scroll_needed is False  # noqa: SLF001


@pytest.fixture
def compact_app(app: gui.App):
    """模拟 1024×768 桌面上 984×688 的窗口，使用最大字号并展开高级选项。"""
    scale = theme.font_scale()
    try:
        app.switch_font_scale(1.5, persist=False)
        app.root.minsize(984, 688)
        app.root.geometry("984x688")
        app.toggle_advanced_options()
        app.root.update()
        yield app
    finally:
        theme.set_font_scale(scale)


def test_large_font_keeps_room_for_the_log_and_export_options(compact_app: gui.App) -> None:
    app = compact_app
    right = _grid_child(app.root.winfo_children()[0], 1, 1)
    assert right.winfo_width() >= 400
    for widget in (app.format_box, app.image_mode_box, app._font_scale_box, app._output_entry):
        assert _widget_font(widget)[1] >= theme.scaled(theme.SIZE_SMALL)
        assert widget.winfo_ismapped()
        assert widget.winfo_width() >= widget.winfo_reqwidth()


def test_watch_summary_fits_whole_entries_and_restores_details(compact_app: gui.App) -> None:
    app = compact_app
    app.watch_targets = [gui.WatchTarget("7001234"), gui.WatchTarget("7001235", format_key="markdown", max_pages=80)]
    app.root.minsize(940, 680)
    app.refresh_watch_status()
    for width in (940, 1340, 940):
        app.root.geometry(f"{width}x680")
        _settle(app)
        text = app.watch_status_var.get()
        full = gui.describe_targets(app.watch_targets)
        assert text in {full, "监控 2 个串：No.7001234.html、…", "监控 2 个串"}
        row = app._login_hint.master
        for label in row.winfo_children():
            if isinstance(label, ttk.Label):
                assert label.winfo_width() >= label.winfo_reqwidth()
        needed = int(app.root.tk.call("font", "measure", gui.SMALL_FONT, full))
        if row.winfo_width() >= app._login_hint.winfo_reqwidth() + needed + theme.gap(3):
            assert text == full


def test_watch_summary_handles_large_lists_and_state_changes(compact_app: gui.App) -> None:
    app = compact_app
    app.watch_targets = [gui.WatchTarget(str(i)) for i in range(7001, 8001)]
    app.refresh_watch_status()
    app.switch_theme("dark", persist=False)
    _settle(app)
    text = app.watch_status_var.get()
    assert text.startswith("监控 1000 个串") and len(text) < 80
    app._watching = True
    app.refresh_watch_status()
    assert app.watch_status_var.get() == "监控中（1000 个串）"
    app._watching = False
    app._watch_stopping = True
    app.refresh_watch_status()
    assert app.watch_status_var.get() == "正在停止监控…"
    app._watch_stopping = False
    app.watch_targets.clear()
    app.refresh_watch_status()
    assert app.watch_status_var.get() == ""


def test_stacked_form_labels_align_with_the_first_control(compact_app: gui.App) -> None:
    app = compact_app
    app.root.minsize(940, 680)
    app.root.geometry("940x680")
    # 增大两行的首个控件，确保使用较窄的系统字体时也能触发换行。
    app.format_box.configure(width=25)
    app.max_pages_entry.configure(width=25)
    _settle(app)
    assert app.image_mode_box.winfo_rooty() > app.format_box.winfo_rooty()
    assert app.until_thread_entry.winfo_rooty() > app.max_pages_entry.winfo_rooty()
    for text, control in (("导出格式", app.format_box), ("最多页数", app.max_pages_entry)):
        label = next(w for w in _widgets(scroll_canvas(app)) if isinstance(w, ttk.Label) and w.cget("text") == text)
        label_y = label.winfo_rooty() + label.winfo_height() / 2
        control_y = control.winfo_rooty() + control.winfo_height() / 2
        assert abs(label_y - control_y) <= 2, text


def test_large_dpi_keeps_collapsed_form_inside_viewport(app: gui.App) -> None:
    root = app.root
    scaling = root.tk.call("tk", "scaling")
    dpi, font = theme.dpi_scale(), theme.font_scale()
    try:
        root.tk.call("tk", "scaling", 2.0)
        theme.set_dpi_scale(1.5)
        app.watch_targets = [gui.WatchTarget("7001234")]
        app.settings.userhash = "DEMO"
        app.switch_font_scale(1.5, persist=False)
        root.minsize(940, 680)
        root.geometry("940x680")
        app.urls_text.insert("1.0", "7001\n7002\n7003")
        app.cache_info_var.set("缓存估算：3 个串 · 28 页 · 42 张图片 · 8.6 MB · 演示目录")
        for filters in (("", "", ""), ("DEMO", "120", "7500"), ("DEMO", "120", "-4"), ("", "-5", "-4")):
            app.hashes_var.set(filters[0])
            app.max_pages_var.set(filters[1])
            app.until_thread_var.set(filters[2])
            _settle(app)
            canvas = scroll_canvas(app)
            assert canvas.winfo_children()[0].winfo_width() == canvas.winfo_width()
            for control in (app.load_list_button, app.image_mode_box, app._advanced_toggle):
                assert control.winfo_rootx() + control.winfo_width() <= canvas.winfo_rootx() + canvas.winfo_width()
                assert control.winfo_width() >= control.winfo_reqwidth()
            if filters[0]:
                assert "最多 120 页" in app._advanced_toggle_var.get()
                if filters[2] == "-4":
                    assert "无效" in app._advanced_toggle_var.get()
                for control in (app._selected_authors, app.clear_authors_button):
                    assert control.winfo_ismapped() and control.winfo_width() >= control.winfo_reqwidth()
                    assert control.winfo_rootx() + control.winfo_width() <= canvas.winfo_rootx() + canvas.winfo_width()
                canvas.yview_moveto(1)
                root.update()
                app.clear_authors_button.event_generate("<FocusIn>")
                root.update()
                offset = app.clear_authors_button.winfo_rooty() - canvas.winfo_rooty()
                assert 0 <= offset <= canvas.winfo_height() - app.clear_authors_button.winfo_height()
            assert app.cache_label.winfo_width() >= canvas.winfo_width() / 2
            assert "3 行" in app._input_hint.get()
            assert app.load_list_button.master.winfo_height() <= app.load_list_button.winfo_height() + theme.gap(1)
            for label in app._login_hint.master.winfo_children():
                if isinstance(label, ttk.Label):
                    assert label.winfo_width() >= label.winfo_reqwidth()
            assert "监控 1 个串" in app.watch_status_var.get()
        assert "无效" in app._advanced_toggle_var.get()
        assert app.status_pill.winfo_width() >= app.status_pill.winfo_reqwidth()
    finally:
        root.tk.call("tk", "scaling", scaling)
        theme.set_dpi_scale(dpi)
        theme.set_font_scale(font)


@pytest.mark.parametrize("scope", ["all", "po"])
def test_selected_authors_replace_scope_until_cleared(compact_app: gui.App, scope: str) -> None:
    app = compact_app
    app.scope_var.set(scope)
    app.max_pages_var.set("0100")
    app.until_thread_var.set("7001")
    raw = "  DemoA, 0 DemoA,  "
    app.hashes_var.set(raw)
    _settle(app)
    assert app.parse_hashes() == ["DemoA", "0"]
    assert app._selected_authors.cget("text") == "已选 2 位作者"
    assert app.clear_authors_button.winfo_ismapped()
    assert app.hashes_var.get() == raw
    app.toggle_advanced_options()
    app.switch_theme("dark", persist=False)
    app.switch_font_scale(1.3, persist=False)
    _settle(app)
    canvas = scroll_canvas(app)
    radios = {str(w.cget("value")): w for w in _widgets(canvas) if isinstance(w, ttk.Radiobutton)}
    assert set(radios) == {"all", "po"} and not any(w.winfo_ismapped() for w in radios.values())
    assert app.scope_var.get() == scope and app.hashes_var.get() == raw
    assert app._selected_authors.winfo_ismapped() and app.clear_authors_button.winfo_ismapped()
    assert app.urls_text.tk_focusNext() is app.clear_authors_button
    summary = app._advanced_toggle_var.get()
    assert "DemoA" not in summary and "最多 100 页" in summary
    app.clear_authors_button.invoke()
    _settle(app)
    assert not app.hashes_var.get() and not app._advanced_options_open
    assert not app._selected_authors.winfo_ismapped() and not app.clear_authors_button.winfo_ismapped()
    assert all(w.winfo_ismapped() for w in radios.values()) and radios[scope].instate(["selected"])
    assert app.root.focus_lastfor() is radios[scope]
    assert app.max_pages_var.get() == "0100" and app.until_thread_var.get() == "7001"
    assert "最多 100 页" in app._advanced_toggle_var.get()


def test_selected_authors_reflow_when_count_changes(app: gui.App) -> None:
    app.hashes_var.set("0")
    _settle(app)
    first, second = app._selected_authors, app.clear_authors_button
    # 只留够一位数的空间，人数变化时容器宽度保持不变。
    width = first.winfo_reqwidth() + second.winfo_reqwidth() + theme.gap(1) + 1
    first.master.grid_configure(sticky="w")
    first.master.grid_propagate(False)
    first.master.configure(width=width, height=second.winfo_reqheight() * 3)
    _settle(app)
    assert second.grid_info()["row"] == 0
    app.hashes_var.set(",".join(str(i) for i in range(1024)))
    _settle(app)
    assert first.cget("text") == "已选 1024 位作者" and second.grid_info()["row"] == 1
    assert all(w.winfo_width() >= w.winfo_reqwidth() for w in (first, second))
    app.hashes_var.set("0")
    _settle(app)
    assert second.grid_info()["row"] == 0


def test_author_scope_uses_parsed_values_without_rewriting_input(app: gui.App) -> None:
    app.scope_var.set("po")
    for raw, count in [("0", 1), ("  0, 0  ", 1), (", ,  ", 0), ("  DemoA DemoB,DemoA  ", 2), ("", 0)]:
        app.hashes_var.set(raw)
        _settle(app)
        assert app.hashes_var.get() == raw and app.scope_var.get() == "po"
        summary = app._advanced_toggle_var.get()
        assert bool(app.clear_authors_button.winfo_ismapped()) == bool(count)
        if count:
            assert app._selected_authors.cget("text") == f"已选 {count} 位作者"
            assert f"{count} 位作者" in summary and "Demo" not in summary
        else:
            assert "已选" not in summary and "已启用" not in summary


def test_collapsed_range_summary_shows_page_limit_and_errors(app: gui.App) -> None:
    app.max_pages_var.set("100")
    app.until_thread_var.set("7001")
    _settle(app)
    summary = app._advanced_toggle_var.get()
    assert "截止串号 7001" in summary and "最多 100 页" in summary
    assert "已启用 页数" not in summary
    app.until_thread_var.set("bad")
    assert "截止串号无效" in app._advanced_toggle_var.get() and "最多 100 页" in app._advanced_toggle_var.get()
    app.max_pages_var.set("bad")
    assert "无效" in app._advanced_toggle_var.get() and "最多 100 页" not in app._advanced_toggle_var.get()
    app.until_thread_var.set("")
    app.max_pages_var.set("0")
    assert "最多 0 页" not in app._advanced_toggle_var.get() and "已启用" not in app._advanced_toggle_var.get()


def test_post_limit_summary_and_inputs_survive_theme_change(app: gui.App) -> None:
    app.until_floor_var.set("#3210")
    assert "#3210" in app._advanced_toggle_var.get()
    app.until_floor_var.set("")
    app.until_post_id_var.set("No.12345678")
    assert "No.12345678" in app._advanced_toggle_var.get()
    app.until_floor_var.set("#3210")
    app.toggle_advanced_options()
    app.switch_theme("dark", persist=False)
    _settle(app)
    assert app.until_floor_entry.get() == "#3210" and app.until_post_id_entry.get() == "No.12345678"
    assert "主帖" in app.range_hint.cget("text") and "先到先停" in app.range_hint.cget("text")


def test_settings_focus_follows_keyboard_traversal(compact_app: gui.App) -> None:
    app = compact_app
    canvas = scroll_canvas(app)
    assert not app.root.tk.getboolean(canvas.master.cget("takefocus"))
    for target in (app._output_entry, app.urls_text):
        target.event_generate("<FocusIn>")
        # 焦点事件触发滚动，等待 Tk 处理完再测量控件位置。
        app.root.update()
        offset = target.winfo_rooty() - canvas.winfo_rooty()
        assert 0 <= offset <= canvas.winfo_height() - target.winfo_height()


@pytest.mark.parametrize("system_scale", (1.25, 1.5))
def test_form_reflows_at_large_system_and_app_scale(app: gui.App, system_scale: float) -> None:
    """低分屏同时放大系统和字号后，顶栏、格式、图片和范围控件仍有足够宽度。"""
    root = app.root
    scaling = root.tk.call("tk", "scaling")
    dpi, font = theme.dpi_scale(), theme.font_scale()
    try:
        root.tk.call("tk", "scaling", system_scale * 96 / 72)
        theme.set_dpi_scale(system_scale)
        app.settings.userhash = "TESTHASH"
        app.switch_font_scale(1.5, persist=False)
        root.minsize(984, 688)
        root.geometry("984x688")
        app.toggle_advanced_options()
        _settle(app)
        for widget in (
            app.status_pill, app.format_box, app.image_mode_box, app._font_scale_box,
            app.until_floor_entry, app.until_post_id_entry,
        ):
            assert widget.winfo_ismapped(), widget
            assert widget.winfo_width() >= widget.winfo_reqwidth(), widget
        assert app.image_mode_box.winfo_rooty() > app.format_box.winfo_rooty()
        for label in _widgets(scroll_canvas(app)):
            if label in (app._selected_authors, app.clear_authors_button):
                assert not label.winfo_ismapped()
                continue
            if isinstance(label, (ttk.Label, ttk.Checkbutton, ttk.Radiobutton, ttk.Button)):
                assert label.winfo_ismapped() and label.winfo_width() >= label.winfo_reqwidth(), label
        app.format_box.current(app._format_keys.index("txt"))
        app._sync_image_mode()
        _settle(app)
        assert not app.image_mode_box.winfo_ismapped()
        app.format_box.current(app._format_keys.index("html"))
        app._sync_image_mode()
        _settle(app)
        assert app.image_mode_box.winfo_width() >= app.image_mode_box.winfo_reqwidth()
    finally:
        # 共享根窗口的 Tk 缩放与主题的两项缩放需分别恢复。
        root.tk.call("tk", "scaling", scaling)
        theme.set_dpi_scale(dpi)
        theme.set_font_scale(font)


def test_thread_input_shortcut_only_starts_nonempty_idle_jobs(app: gui.App, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(app, "start", lambda: calls.append("start"))
    for sequence in ("<Tab>", "<Shift-Tab>", "<Control-Return>"):
        assert app.urls_text.bind(sequence)
    app._start_from_input()
    app.urls_text.insert("1.0", "12345")
    app._exporting = True
    app._start_from_input()
    assert not calls
    app._exporting = False
    app._start_from_input()
    assert calls == ["start"]


def test_settings_scroll_does_not_change_format_or_steal_text_scroll(compact_app: gui.App) -> None:
    app = compact_app
    canvas = scroll_canvas(app)
    original = app.current_format()
    app.format_box.event_generate("<MouseWheel>", delta=-120)
    app.root.update()
    assert app.current_format() == original
    assert canvas.yview()[0] > 0

    canvas.yview_moveto(0)
    app.urls_text.insert("1.0", "12345\n" * 32)
    app.urls_text.yview_moveto(0)
    app.root.update()
    app.urls_text.event_generate("<MouseWheel>", delta=-120)
    app.root.update()
    assert app.urls_text.yview()[0] > 0
    assert canvas.yview()[0] == 0


def test_form_counts_nonblank_lines_and_keeps_them_after_a_theme_change(app: gui.App) -> None:
    app.urls_text.insert("1.0", "12345\n  \n67890\n")
    app.root.update()
    assert "2 行" in app._input_hint.get()
    app.switch_theme("dark", persist=False)
    app.root.update()
    assert "2 行" in app._input_hint.get()
    app.urls_text.delete("1.0", "end")
    app.root.update()
    assert "每行" in app._input_hint.get()


def test_thread_input_uses_spare_height_without_scrolling_the_form(app: gui.App) -> None:
    app.root.geometry("1060x760")
    _settle(app)
    app.urls_text.insert("1.0", "12345\n" * 4 + "67890")
    _settle(app)
    assert app.urls_text.yview() == (0.0, 1.0)
    assert not app._scroll_needed


@pytest.mark.parametrize("font_scale", [1.0, 1.3])
def test_thread_input_fits_remaining_space_without_moving_the_filter_toggle(app: gui.App, font_scale: float) -> None:
    scale = theme.font_scale()
    try:
        app.switch_font_scale(font_scale, persist=False)
        app.cache_info_var.set("缓存：3 个串 · 42 张图片 · 8.6 MB\n演示目录")
        app.root.minsize(940, 680)
        for size in ("940x680", "1320x900", "940x680"):
            app.root.geometry(size)
            _settle(app)
            canvas = scroll_canvas(app)
            field = app.urls_text.master.master
            lines = int(app.urls_text.cget("height"))
            assert 4 <= lines <= 12
            spare = canvas.winfo_height() - canvas.winfo_children()[0].winfo_reqheight()
            if lines > 4:
                assert not app._scroll_needed
            if lines < 12:
                assert spare < field.winfo_reqheight() / lines + theme.gap(2)
            toggle_y = app._advanced_toggle.winfo_rooty()
            for _ in range(2):
                app.toggle_advanced_options()
                _settle(app)
                assert app._advanced_toggle.winfo_rooty() == toggle_y
                assert int(app.urls_text.cget("height")) == lines
    finally:
        theme.set_font_scale(scale)


def test_opening_filters_does_not_shrink_input_when_scrollbar_wraps_fields(app: gui.App) -> None:
    scale = theme.font_scale()
    try:
        app.switch_font_scale(1.5, persist=False)
        app.cache_info_var.set("缓存：3 个串 · 42 张图片 · 8.6 MB\n演示目录")
        app.root.minsize(940, 680)
        app.root.geometry("965x830")
        _settle(app)
        before = app.urls_text.winfo_height()
        app.toggle_advanced_options()
        _settle(app)
        assert app.urls_text.winfo_height() == before
    finally:
        theme.set_font_scale(scale)


def test_input_height_settles_after_switching_font_with_open_filters(compact_app, monkeypatch):
    from xdao.widgets import FlatText

    app = compact_app
    app.root.geometry("984x841")
    app.cache_info_var.set("缓存 3 个串，共 4 MB\n" + "C:\\Xdao\\演示目录\\" * 3)
    _settle(app)
    heights = []
    original = FlatText.fit_height

    def fit(field, height, *, max_lines):
        # 布局循环时停止继续调整，让 Tk 退出事件处理并报告失败。
        if len(heights) < 32:
            before = field.text.cget("height")
            original(field, height, max_lines=max_lines)
            if field.text.cget("height") != before:
                heights.append(height)

    monkeypatch.setattr(FlatText, "fit_height", fit)
    app.switch_font_scale(1.3, persist=False)
    _settle(app)
    assert len(heights) < 32, f"输入区高度反复变化：{heights}"


@pytest.mark.parametrize(
    ("sequence", "event_kwargs", "direction"),
    [
        ("<MouseWheel>", {"delta": -120}, 1),
        ("<Button-4>", {}, -1),
        ("<Button-5>", {}, 1),
    ],
)
def test_scroll_area_mouse_wheel_works_over_its_content(
    compact_app: gui.App, sequence: str, event_kwargs: dict, direction: int
) -> None:
    """指针悬停在左栏子控件上时，滚轮仍可滚动左栏。"""
    app = compact_app

    canvas = scroll_canvas(app)
    assert app._scroll_needed is True  # noqa: SLF001
    if direction < 0:
        canvas.yview_moveto(1)
        app.root.update_idletasks()
        app.root.update()
    before = canvas.yview()

    app._advanced_toggle.event_generate(sequence, **event_kwargs)
    app.root.update_idletasks()
    app.root.update()

    moved = canvas.yview()
    assert moved[0] < before[0] if direction < 0 else moved[0] > before[0]

    # 相邻区域的滚轮事件应留在各自的控件内。
    app.log_text.event_generate("<MouseWheel>", delta=-120)
    app.root.update_idletasks()
    app.root.update()
    assert canvas.yview() == moved


def test_layout_fits_at_the_minimum_window_size(app: gui.App) -> None:
    """940×680 下默认内容无需滚动，展开高级选项后能滚到缓存行，进度条始终可见。"""
    app.root.geometry("940x680")
    for _ in range(3):
        app.root.update_idletasks()
        app.root.update()
    bar = app.progress_bar
    bottom = bar.winfo_rooty() - app.root.winfo_rooty() + bar.winfo_height()
    assert bar.winfo_ismapped()
    assert bottom <= app.root.winfo_height(), (
        f"最小尺寸下进度条底边 {bottom} 超出了窗口高度 {app.root.winfo_height()}"
    )
    canvas = scroll_canvas(app)
    assert app._scroll_needed is False  # noqa: SLF001
    app.toggle_advanced_options()
    for _ in range(4):
        app.root.update_idletasks()
        app.root.update()
    assert app.range_hint.winfo_ismapped()
    app.max_pages_var.set("5")
    hint_bottom = app.range_hint.winfo_rooty() + app.range_hint.winfo_height()
    canvas_bottom = canvas.winfo_rooty() + canvas.winfo_height()
    assert hint_bottom <= canvas_bottom, "展开的高级选项必须在最小窗口内可见"
    region = [int(float(part)) for part in str(canvas.cget("scrollregion")).split()]
    assert region[3] >= canvas.winfo_height(), f"滚动区没覆盖全部内容：{region}"
    canvas.yview_moveto(1)
    app.root.update_idletasks()
    assert app.cache_label.winfo_rooty() + app.cache_label.winfo_height() <= canvas_bottom
    app.toggle_advanced_options()
    app.root.update_idletasks()
    assert "最多 5 页" in app._advanced_toggle_var.get()
    assert not app._scroll_needed


def test_footer_does_not_cover_the_scroll_area(app: gui.App) -> None:
    """940×680 下固定操作栏位于滚动区下方，允许边界有 1 像素误差。"""
    app.root.geometry("940x680")
    for _ in range(3):
        app.root.update_idletasks()
        app.root.update()
    canvas = scroll_canvas(app)
    footer = _grid_child(_grid_child(app.root.winfo_children()[0], 1, 0), 1, 0)
    canvas_bottom = canvas.winfo_rooty() - app.root.winfo_rooty() + canvas.winfo_height()
    footer_top = footer.winfo_rooty() - app.root.winfo_rooty()
    assert footer_top >= canvas_bottom - 1, (
        f"底部按钮区顶边 {footer_top} 压在了滚动区底边 {canvas_bottom} 上"
    )


# 底部操作栏


def test_start_button_and_progress_are_inside_the_window(app: gui.App) -> None:
    """操作按钮和进度条的底边应位于窗口客户区内。"""
    outer = app.root.winfo_children()[0]
    footer = outer.grid_slaves(row=1, column=0)[0].winfo_children()[-1]
    bottom = footer.winfo_rooty() - app.root.winfo_rooty() + footer.winfo_height()
    assert bottom <= app.root.winfo_height(), (
        f"按钮区底边 {bottom} 超过了窗口高度 {app.root.winfo_height()}"
    )


def test_progress_bar_is_visible(app: gui.App) -> None:
    assert app.progress_bar.winfo_ismapped()
    assert app.progress_bar.winfo_width() > 100
    assert app.progress_bar.winfo_height() <= theme.gap(2)


def test_start_button_spans_the_column(app: gui.App) -> None:
    assert wait_visible(app.start_button), "开始按钮一直没被映射出来"
    assert app.start_button.winfo_width() >= 250


# 日志区和字体


def _widget_font(widget: tk.Misc) -> tuple[str, int]:
    """按 Tcl 列表解析字体族名和字号，保留族名中的空格。"""
    parts = widget.tk.splitlist(str(widget.cget("font")))
    return str(parts[0]), int(parts[1])


def test_log_text_is_read_only_and_monospace(app: gui.App) -> None:
    assert str(app.log_text.cget("state")) == "disabled"
    # 可用字体随系统变化，以窗口初始化后主题选定的字体为准。
    family, size = _widget_font(app.log_text)
    assert family == theme.FONT_MONO, (
        f"日志字体 {family!r} 与主题认定的 {theme.FONT_MONO!r} 不一致"
    )
    assert family in set(theme.MONO_FONT_CANDIDATES) | {theme.FALLBACK_MONO_FONT}
    assert len(family) <= 16, f"字体名 {family!r} 不像是真的"
    assert size == theme.SIZE_SMALL
    assert wait_visible(app.log_text, width=400), "日志框宽度一直不到 400"
    assert app.log_text.winfo_width() > 400


# 子进程中可重试的 Tk 初始化错误。
_TK_UNAVAILABLE_MARKERS = ("Can't find a usable", "no display name", "no $DISPLAY")


def _tk_broke_in_child(stderr: str) -> bool:
    """检查子进程的错误输出是否符合已知的 Tk 初始化错误。"""
    return any(marker in stderr for marker in _TK_UNAVAILABLE_MARKERS)


def _run_in_fresh_process(script: str) -> subprocess.CompletedProcess[str]:
    """先在子进程中探测 Tk，再用新解释器执行脚本。只有已知的 Tk 初始化错误才重试或跳过。"""
    probe = (
        "import tkinter as tk;"
        "root = tk.Tk();root.withdraw();root.destroy();print('tk ok')"
    )
    ready = False
    last: subprocess.CompletedProcess[str] | None = None
    for _ in range(3):
        last = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", probe],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        if last.returncode == 0:
            ready = True
            break
        if not _tk_broke_in_child(last.stderr):
            break
        time.sleep(0.5)
    if not ready:
        detail = (last.stderr if last else "").strip()[-300:]
        if last is not None and _tk_broke_in_child(last.stderr):
            pytest.skip(f"没有可用的显示环境（子进程里 Tk 起不来）：{detail}")
        raise AssertionError(f"子进程里的 Tk 探测以非预期方式失败：{detail}")

    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(Path(__file__).resolve().parents[1]),
    )


def test_widget_fonts_match_the_theme_after_startup() -> None:
    """在新进程中按启动顺序导入界面再创建窗口，避免其他用例的字体缓存影响结果。"""
    script = (
        "import tkinter as tk;"
        "from xdao import gui, theme;"
        "import_at_import = gui.MONO_FONT[0];"
        "root = tk.Tk();root.geometry('900x700+3000+3000');"
        "from xdao.settings import AppSettings;"
        "app = gui.App(root, settings=AppSettings(), maintenance=False);"
        "root.update_idletasks();root.update();"
        "log = str(app.log_text.cget('font'));"
        "log_family = str(root.tk.splitlist(log)[0]);"
        "print('|'.join([import_at_import, theme.FONT_MONO, gui.MONO_FONT[0], log, log_family]));"
        "root.destroy()"
    )
    proc = _run_in_fresh_process(script)
    assert proc.returncode == 0, f"子进程启动失败：{proc.stderr[-800:]}"
    at_import, theme_mono, module_mono, log_font, log_family = (
        proc.stdout.strip().split("|")
    )
    assert module_mono == theme_mono, (
        f"模块级 MONO_FONT={module_mono!r} 与 theme.FONT_MONO={theme_mono!r} 分叉"
    )
    # 字体列表由创建控件的子进程解析，父进程无需另建 Tcl 解释器。
    assert log_family == theme_mono, (
        f"日志控件字体 {log_font!r} 与主题 {theme_mono!r} 不一致"
    )
    # 导入时尚未枚举系统字体，候选值可与窗口初始化后的结果不同。
    assert at_import in set(theme.MONO_FONT_CANDIDATES)


def test_module_font_aliases_follow_the_theme(app: gui.App) -> None:
    """初始化样式后，gui 的字体别名应与主题一致。"""
    assert gui.MONO_FONT[0] == theme.FONT_MONO
    assert gui.BODY_FONT[0] == theme.FONT_UI
    assert gui.SMALL_FONT[0] == theme.FONT_UI
    assert gui.SECTION_FONT[0] == theme.FONT_UI
    assert _widget_font(app.log_text)[0] == theme.FONT_MONO


def test_log_widget_is_wired_to_the_log_method(app: gui.App) -> None:
    app.log("测试用的一行日志")
    app.root.update_idletasks()
    content = app.log_text.get("1.0", "end")
    assert "测试用的一行日志" in content
    for message, tone in (
        ("导出成功：示例", "ok"),
        ("提示：接口限流", "warn"),
        ("导出失败：示例", "danger"),
    ):
        app.log(message)
        ranges = app.log_text.tag_ranges(tone)
        assert message in app.log_text.get(ranges[-2], ranges[-1])
        assert app.log_text.tag_cget(tone, "foreground") == getattr(theme.PALETTE, tone)
    app.log_text.configure(state="normal")
    app.log_text.insert("end", "示例日志\n" * 100)
    app.log_text.configure(state="disabled")
    app.root.update_idletasks()
    app.log_text.yview_moveto(0)
    app.log("阅读旧日志时保留滚动位置")
    assert app.log_text.yview()[0] == 0
    app.log_text.yview_moveto(1)
    assert app.locate_next_error() is True
    assert app.log_text.get("sel.first", "sel.last").endswith("导出失败：示例")
    app.log("导出失败：第二条")
    assert app.locate_next_error()
    assert app.log_text.get("sel.first", "sel.last").endswith("导出失败：第二条")
    assert app.locate_next_error()
    assert app.log_text.get("sel.first", "sel.last").endswith("导出失败：示例")


# 图片选项随导出格式切换，纯文本隐藏整行。


def test_image_row_follows_the_format(app: gui.App) -> None:
    for key in ("html", "pdf", "epub", "markdown"):
        app.format_box.current(app._format_keys.index(key))  # noqa: SLF001
        app._sync_image_mode()  # noqa: SLF001
        app.root.update_idletasks()
        assert app.image_mode_frame.winfo_ismapped(), key
        assert app.current_format() == key

    for key in ("txt",):
        app.format_box.current(app._format_keys.index(key))  # noqa: SLF001
        app._sync_image_mode()  # noqa: SLF001
        app.root.update_idletasks()
        assert not app.image_mode_frame.winfo_ismapped(), key


# 导出目录选择与回退


def _stub_export_thread(monkeypatch) -> None:
    """替换导出线程和队列轮询，单独测试启动前的准备工作。"""
    monkeypatch.setattr(
        gui.threading, "Thread", lambda *a, **k: type("T", (), {"start": lambda self: None})()
    )
    monkeypatch.setattr(gui.App, "_poll_export", lambda self: None)


def test_start_wires_the_resolved_directory_into_the_progress(
    app: gui.App, monkeypatch, tmp_path: Path
) -> None:
    """开始导出时在日志中记录实际使用的目录。"""
    chosen = tmp_path / "导出"
    chosen.mkdir()
    app.output_var.set(str(chosen))
    app.settings.userhash = "TESTHASH"
    monkeypatch.setattr(gui, "ensure_writable", lambda *a, **k: chosen)
    monkeypatch.setattr(gui, "choose_writable_dir", lambda path, **k: _keep(path))
    _stub_export_thread(monkeypatch)

    app.start(["https://www.nmbxd1.com/t/12345678"])

    assert app._exporting is True  # noqa: SLF001
    content = app.log_text.get("1.0", "end")
    assert f"导出目录：{chosen}" in content
    assert "开始导出" in content
    app._exporting = False  # noqa: SLF001


def _keep(path: str):
    from xdao.exporters._shared import DirChoice

    return DirChoice(Path(path), [], False)


def test_start_moves_to_a_writable_directory(app: gui.App, monkeypatch, tmp_path: Path) -> None:
    """默认目录不可写时切换到可写目录，并更新输入框、提示和日志。"""
    from xdao.exporters._shared import DirChoice

    fallback_dir = tmp_path / "兜底" / "导出"
    blocked = tmp_path / "桌面" / "被拦的新文件夹"
    blocked.mkdir(parents=True)
    app.output_var.set(str(blocked))
    app.settings.userhash = "TESTHASH"
    note = f"导出目录 {blocked} 写不进去，已自动改用 {fallback_dir}。"

    def fake_choose(requested, *, kind="导出", allow_fallback=True, probe=None):
        assert allow_fallback is True  # 未手动指定目录时允许自动回退。
        return DirChoice(fallback_dir, [note], True)

    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(gui, "choose_writable_dir", fake_choose)
    monkeypatch.setattr(gui, "ensure_writable", lambda *a, **k: blocked)
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda title, msg: shown.append((title, msg)))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, msg: shown.append((title, msg)))

    resolved = app.prepare_export_dir()

    assert resolved == str(fallback_dir)
    assert app.output_var.get() == str(fallback_dir)
    assert fallback_dir.is_dir(), "兜底目录要当场建出来，否则第一次导出就写不进去"
    assert shown and shown[0][0] == "已自动切换导出目录"
    assert str(fallback_dir) in shown[0][1]
    assert str(fallback_dir) in app.log_text.get("1.0", "end")


def test_start_keeps_a_user_chosen_directory(app: gui.App, monkeypatch, tmp_path: Path) -> None:
    """用户手动指定的目录不可写时保留原路径并记录错误。"""
    from xdao.exporters._shared import DirChoice

    blocked = tmp_path / "用户选的目录"
    app.output_var.set(str(blocked))
    app.settings.userhash = "TESTHASH"
    app._dir_pinned = True  # noqa: SLF001  —— 等价于用户点过「更改…」

    captured: dict[str, bool] = {}

    def fake_choose(requested, *, kind="导出", allow_fallback=True, probe=None):
        captured["allow_fallback"] = allow_fallback
        return DirChoice(blocked, [f"{kind}目录 {blocked} 写不进去。"], False)

    monkeypatch.setattr(gui, "choose_writable_dir", fake_choose)
    monkeypatch.setattr(gui, "ensure_writable", lambda *a, **k: blocked)
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda title, msg: None)

    resolved = app.prepare_export_dir()

    assert captured["allow_fallback"] is False
    assert resolved == str(blocked)
    assert app.output_var.get() == str(blocked), "用户选的目录不能被偷偷改掉"
    assert str(blocked) in app.log_text.get("1.0", "end")


def test_prepare_export_dir_stops_when_the_directory_cannot_be_created(
    app: gui.App, monkeypatch
) -> None:
    """创建目录失败时返回 None，阻止导出启动。"""
    from xdao.exporters._shared import OutputDirNotWritable

    warnings: list[tuple[str, str]] = []

    def refuse(path):
        raise OutputDirNotWritable("导出目录不可用：权限拒绝")

    monkeypatch.setattr(gui, "ensure_writable", refuse)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, msg: warnings.append((title, msg)))

    assert app.prepare_export_dir() is None
    assert warnings and warnings[0][0] == "导出目录不可用"


# 导出完成后的目录提示


def test_finish_reports_the_directory_without_a_local_output_dir(
    app: gui.App, monkeypatch
) -> None:
    """导出完成回调从实例读取实际目录，此时 start 的局部变量已离开作用域。"""
    dialogs: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, msg: dialogs.append((title, msg))
    )
    monkeypatch.setattr(
        gui.messagebox, "showinfo", lambda title, msg: dialogs.append((title, msg))
    )
    app._output_dir = r"<盘符>\X岛备份"  # noqa: SLF001

    app._finish(0, 1, ["https://www.nmbxd1.com/t/12345678"], 18.4, [])  # noqa: SLF001

    assert dialogs, "导出失败时必须弹提示"
    assert dialogs[0][0] == "导出失败"
    assert r"<盘符>\X岛备份" in dialogs[0][1]
    assert app._exporting is False  # noqa: SLF001
    assert app._last_failed == ["https://www.nmbxd1.com/t/12345678"]  # noqa: SLF001


def test_finish_falls_back_to_the_output_box_when_the_instance_value_is_missing(
    app: gui.App, monkeypatch
) -> None:
    """实例未记录导出目录时，使用输入框中的路径。"""
    app.output_var.set(r"<盘符>\某人选的目录")
    app._output_dir = ""  # noqa: SLF001

    assert app._resolved_output_dir() == r"<盘符>\某人选的目录"  # noqa: SLF001


# 主题切换


def test_theme_switch_repaints_and_keeps_what_the_user_typed(
    app: gui.App, monkeypatch
) -> None:
    """切换主题时更新控件和日志标签配色，保留输入内容、日志及标签范围。"""
    requests: list[tuple[str, str, object]] = []
    monkeypatch.setattr(
        gui.messagebox, "showinfo", lambda title, msg: requests.append((title, msg, None))
    )
    app.urls_text.insert("1.0", "https://www.nmbxd1.com/t/12345678")
    app.log("切主题之前的一行日志")
    app.log("导出失败：切换主题前")
    tagged = tuple(str(index) for index in app.log_text.tag_ranges("danger"))
    app.root.update_idletasks()
    light_card = gui.CARD
    light_log_bg = app.log_text.cget("bg")

    changed = app.switch_theme("dark")
    app.root.update_idletasks()

    assert changed is True
    assert app._theme_name == "dark"  # noqa: SLF001
    assert app.settings.theme_name == "dark"
    assert theme.PALETTE.name == "dark"
    assert gui.CARD == theme.DARK.surface
    assert gui.CARD != light_card
    assert app.log_text.cget("bg") == theme.DARK.surface_sunken
    assert app.log_text.cget("bg") != light_log_bg
    assert tuple(str(index) for index in app.log_text.tag_ranges("danger")) == tagged
    assert app.log_text.tag_cget("danger", "foreground") == theme.DARK.danger
    assert app.style.lookup("TFrame", "background") == theme.DARK.bg
    assert "切主题之前的一行日志" in app.log_text.get("1.0", "end")
    assert "https://www.nmbxd1.com/t/12345678" in app.urls_text.get("1.0", "end")
    assert app._theme_var.get() == "dark"  # noqa: SLF001
    assert "深色" in app.log_text.get("1.0", "end")

    # 根窗口在用例间共享，切回浅色以免影响后续断言。
    assert app.switch_theme("light") is True
    app.root.update_idletasks()
    assert gui.CARD == theme.LIGHT.surface
    assert not requests, "没在忙，不该弹「任务进行中」"


def test_appearance_keeps_an_empty_folder_and_its_cache_location(app: gui.App) -> None:
    _wait_cache_cleanup(app)
    app.settings.cache_dir = ""
    app.output_var.set("")
    location = app._cache_location()
    app.cache_info_var.set(str(location[1]))
    app.switch_theme("dark")
    _settle(app)
    assert app.output_var.get() == ""
    assert app._cache_location() == location
    assert app.cache_info_var.get() == str(location[1])


@pytest.mark.parametrize("change", ["theme", "font"])
def test_appearance_keeps_reading_position_and_selection(compact_app: gui.App, change: str) -> None:
    app = compact_app
    app.urls_text.insert("1.0", "\n".join(str(i) for i in range(7001, 7101)))
    for i in range(100):
        app.log(f"导出失败：第 {i} 项")
    app.progress_var.set("导出完成，有缺页")
    _settle(app)
    app.urls_text.mark_set("insert", "32.2")
    app.urls_text.tag_add("sel", "31.0", "31.4")
    app.urls_text.yview("30.0")
    app.log_text.yview("59.0")
    scroll_canvas(app).yview_moveto(1)
    _settle(app)
    first_url = app.urls_text.index("@0,0")
    first_log = app.log_text.index("@0,0")
    assert first_url == "30.0" and first_log == "59.0"
    assert scroll_canvas(app).yview()[0] > 0

    if change == "theme":
        app.switch_theme("dark")
    else:
        app.switch_font_scale(1.3)
    _settle(app)
    assert app.urls_text.index("insert") == "32.2"
    assert tuple(map(str, app.urls_text.tag_ranges("sel"))) == ("31.0", "31.4")
    assert app.urls_text.index("@0,0") == first_url
    assert app.log_text.index("@0,0") == first_log
    assert scroll_canvas(app).yview()[1] == 1
    assert app.progress_var.get() == "导出完成，有缺页"


def test_theme_switch_is_skipped_for_the_same_palette(app: gui.App) -> None:
    """重复应用同一配色时返回 False。"""
    app.switch_theme("light")

    assert app.switch_theme("light") is False
    assert app._theme_name == "light"  # noqa: SLF001


def test_theme_selector_refuses_to_switch_while_exporting(app: gui.App, monkeypatch) -> None:
    """导出期间切换主题时提示任务进行中，将下拉框恢复到原配色。"""
    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showinfo", lambda title, msg: notices.append((title, msg))
    )
    before = gui.CARD
    app._exporting = True  # noqa: SLF001
    app._theme_var.set("dark")  # noqa: SLF001

    app._on_theme_selected()  # noqa: SLF001

    assert notices and notices[0][0] == "任务进行中"
    assert app._theme_name == "light"  # noqa: SLF001
    assert app._theme_var.get() == "light"  # noqa: SLF001
    assert gui.CARD == before
    app._exporting = False  # noqa: SLF001


def test_open_dialogs_follow_the_theme(app: gui.App, monkeypatch) -> None:
    """已打开的对话框不随主界面重建，原生控件仍需同步配色。"""
    dialog = tk.Toplevel(app.root)
    frame = tk.Frame(dialog, bg=theme.LIGHT.surface)
    frame.pack()
    app.root.update_idletasks()
    try:
        app.switch_theme("dark")
        app.root.update_idletasks()

        assert frame.cget("bg") == theme.DARK.surface
    finally:
        dialog.destroy()
        app.switch_theme("light")


# 窄窗口下的文字换行与按钮布局


def _widgets(widget: tk.Misc):
    """深度优先遍历整棵控件树。"""
    yield widget
    for child in widget.winfo_children():
        yield from _widgets(child)


def _settle(app: gui.App, rounds: int = 4) -> None:
    """等待 Configure 事件更新布局和换行宽度。"""
    for _ in range(rounds):
        app.root.update_idletasks()
        app.root.update()


def _holder(app: gui.App, width: int, height: int = 200) -> tk.Frame:
    """关闭尺寸传播，防止子控件撑宽用于测试窄布局的容器。"""
    holder = tk.Frame(app.root, width=width, height=height)
    holder.pack_propagate(False)
    holder.pack()
    _settle(app)
    return holder


def test_wrap_to_width_follows_the_label(app: gui.App) -> None:
    """标签的换行宽度随实际宽度更新。"""
    holder = _holder(app, 300)
    try:
        label = ttk.Label(holder, text="一" * 60)
        label.pack(fill="x")
        gui.wrap_to_width(label, minimum=60)
        _settle(app)
        assert int(str(label.cget("wraplength"))) == 300 - theme.gap(1)

        holder.configure(width=560)
        _settle(app)
        assert int(str(label.cget("wraplength"))) == 560 - theme.gap(1)
    finally:
        holder.destroy()


def test_wrap_to_width_keeps_a_floor_for_collapsed_windows(app: gui.App) -> None:
    """为窄窗口保留最小换行宽度，Tk 会将 wraplength=0 解释为禁用换行。"""
    holder = _holder(app, 30)
    try:
        label = ttk.Label(holder, text="一" * 60)
        label.pack(fill="x")
        gui.wrap_to_width(label, minimum=120)
        _settle(app)
        assert int(str(label.cget("wraplength"))) == 120
    finally:
        holder.destroy()


def test_fold_buttons_when_narrow_keeps_the_primary_row_on_top(app: gui.App) -> None:
    """宽度不足时将次要按钮移到第二行，主按钮保留在首行。"""
    holder = _holder(app, 700)
    row = ttk.Frame(holder)
    row.pack(fill="x")
    primary = [ttk.Button(row, text=text) for text in ("重新自检", "检查联网", "测试浏览器")]
    secondary = [ttk.Button(row, text=text) for text in ("复制结果", "关闭")]
    try:
        gui.fold_buttons_when_narrow(row, primary, secondary)
        _settle(app)
        assert len({button.winfo_y() for button in (*primary, *secondary)}) == 1

        holder.configure(width=400)
        _settle(app)
        assert len({button.winfo_y() for button in primary}) == 1, "主按钮该在同一行"
        assert len({button.winfo_y() for button in secondary}) == 1, "次要按钮该在同一行"
        assert min(b.winfo_y() for b in secondary) > max(
            b.winfo_y() for b in primary
        ), "次要按钮该在主按钮下面"
        for button in (*primary, *secondary):
            assert button.winfo_width() + 1 >= button.winfo_reqwidth(), button.cget("text")
    finally:
        holder.destroy()


def test_buttons_stay_inside_their_parent_in_the_main_window(app: gui.App) -> None:
    """窗口缩至最小宽度时，可见按钮均应位于父容器内。"""
    app.root.geometry("940x682")
    _settle(app)

    checked = 0
    for widget in _widgets(app.root):
        if widget.winfo_class() != "TButton" or not widget.winfo_ismapped():
            continue
        parent = widget.nametowidget(widget.winfo_parent())
        assert widget.winfo_x() + widget.winfo_width() <= parent.winfo_width() + 1, (
            f"{widget.cget('text')} 跑到 {parent} 外面（x={widget.winfo_x()}）"
        )
        assert widget.winfo_y() + widget.winfo_height() <= parent.winfo_height() + 1, (
            f"{widget.cget('text')} 掉到 {parent} 下面（y={widget.winfo_y()}）"
        )
        checked += 1
    assert checked > 5, "没量到几个按钮，用例本身可能坏了"


def test_selftest_intro_wraps_at_the_minimum_size(app: gui.App) -> None:
    """自检窗口缩至 520×460 时，说明文字自动换行，按钮保持完整可见。"""
    app.open_selftest()
    dialog = app._selftest_dialog  # noqa: SLF001
    assert dialog is not None
    try:
        dialog.geometry("520x460")
        _settle(app)

        intro = dialog.intro  # noqa: SLF001
        description = str(intro.cget("text"))
        assert "不联网、不修改设置" in description
        assert "「检查联网」会访问 X 岛" in description
        assert "临时资料目录" in description and "不影响原有登录状态" in description
        assert int(str(intro.cget("wraplength"))) <= intro.winfo_width() + 1
        assert intro.winfo_height() > 30, "说明文字应自动换行"
        for widget in _widgets(dialog):
            if widget.winfo_class() != "TButton" or not widget.winfo_ismapped():
                continue
            assert widget.winfo_width() + 1 >= widget.winfo_reqwidth(), widget.cget("text")
            assert (
                widget.winfo_rooty() + widget.winfo_height()
                <= dialog.winfo_rooty() + dialog.winfo_height() + 1
            ), f"{widget.cget('text')} 被窗口下沿切掉了"
    finally:
        dialog.destroy()


def test_selftest_minimum_size_fits_the_folded_buttons(app: gui.App) -> None:
    """自检窗口最小尺寸为 520×460，给换行后的按钮留出高度。"""
    app.open_selftest()
    dialog = app._selftest_dialog  # noqa: SLF001
    assert dialog is not None
    try:
        assert dialog.minsize() == (520, 460)
        dialog.geometry("520x300")  # 请求低于最小高度的窗口。
        _settle(app)
        assert dialog.winfo_height() >= 460
    finally:
        dialog.destroy()


# 粘贴饼干对话框


def test_paste_dialog_picks_the_value_out_of_a_whole_cookie_string(app: gui.App) -> None:
    """粘贴完整 Cookie 字符串时提取 userhash。"""
    dialog = gui.PasteCookieDialog(app.root)
    try:
        dialog.text.insert("1.0", "other=1; userhash=ABCD1234; sid=xyz; theme=dark")
        dialog._confirm()  # noqa: SLF001

        assert dialog.userhash == "ABCD1234"
    finally:
        if dialog.winfo_exists():
            dialog.destroy()


def test_paste_dialog_keeps_the_window_open_when_there_is_no_userhash(
    app: gui.App, monkeypatch
) -> None:
    """输入缺少 userhash 时提示错误，保留窗口供用户修改。"""
    warnings: list[tuple] = []
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warnings.append(a))

    dialog = gui.PasteCookieDialog(app.root)
    try:
        dialog.text.insert("1.0", "我复制了一段别的东西")
        dialog._confirm()  # noqa: SLF001

        assert dialog.userhash is None
        assert warnings, "解析失败要弹一次提示"
        assert "userhash" in warnings[0][1]
        assert dialog.winfo_exists(), "窗口要留着，让人重新粘一次"
    finally:
        dialog.destroy()


def test_paste_dialog_explains_itself_at_the_minimum_size(app: gui.App) -> None:
    """最小尺寸下两段说明都应完整可读。"""
    dialog = gui.PasteCookieDialog(app.root)
    try:
        dialog.geometry("560x430")
        _settle(app)

        labels = [
            widget
            for widget in _widgets(dialog)
            if widget.winfo_class() == "Label" and str(widget.cget("text")).strip()
        ]
        texts = "\n".join(str(label.cget("text")) for label in labels)
        assert "不会读取日常浏览器" in texts and "请勿分享" in texts
        assert "F12" in texts and "应用程序 / Application" in texts
        for label in labels:
            assert int(str(label.cget("wraplength"))) <= label.winfo_width() + 1, str(
                label.cget("text")
            )[:24]
    finally:
        if dialog.winfo_exists():
            dialog.destroy()


def test_ask_pasted_cookie_returns_what_the_window_collected(app: gui.App, monkeypatch) -> None:
    """wait_window 结束后返回对话框收集的值。"""
    made: list[gui.PasteCookieDialog] = []

    class Spy(gui.PasteCookieDialog):
        def __init__(self, master) -> None:
            super().__init__(master)
            made.append(self)
            self.after(50, self._finish)

        def _finish(self) -> None:
            self.userhash = "ABCD1234"
            self.destroy()

    monkeypatch.setattr(gui, "PasteCookieDialog", Spy)

    assert gui.ask_pasted_cookie(app.root) == "ABCD1234"
    assert len(made) == 1


def test_ask_pasted_cookie_returns_none_when_the_window_is_closed(
    app: gui.App, monkeypatch
) -> None:
    """未提交就关闭对话框时返回 None。"""

    class Spy(gui.PasteCookieDialog):
        def __init__(self, master) -> None:
            super().__init__(master)
            self.after(50, self.destroy)

    monkeypatch.setattr(gui, "PasteCookieDialog", Spy)

    assert gui.ask_pasted_cookie(app.root) is None


# 打开导出目录


def test_open_folder_falls_back_to_explorer(app: gui.App, monkeypatch, tmp_path: Path) -> None:
    """os.startfile 失败时改用资源管理器打开目录，成功后记录日志。"""
    folder = tmp_path / "X岛备份"
    app.output_var.set(str(folder))
    attempts: list[list[str]] = []
    shown: list[tuple[str, str]] = []

    def refuse(*args, **kwargs):
        raise OSError(31, "连到系统上的设备没有发挥作用")

    monkeypatch.setattr(gui.os, "startfile", refuse, raising=False)
    monkeypatch.setattr(gui, "_spawn", lambda command: attempts.append(command))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, msg: shown.append((title, msg)))

    app.open_folder()

    assert attempts and attempts[0][0] == "explorer"
    assert str(folder) in attempts[0][1]
    assert shown == [], "备用方式成功时不该再弹提示框"
    assert folder.is_dir(), "打开之前要先把目录建出来"
    assert f"已打开目录：{folder}" in app.log_text.get("1.0", "end")


def test_open_folder_says_why_when_every_way_fails(
    app: gui.App, monkeypatch, tmp_path: Path
) -> None:
    """三种打开方式均失败时，日志和提示框分别列出各次失败的原因。"""
    folder = tmp_path / "X岛备份"
    app.output_var.set(str(folder))
    shown: list[tuple[str, str]] = []

    def refuse(*args, **kwargs):
        raise OSError(5, "拒绝访问")

    monkeypatch.setattr(gui.os, "startfile", refuse, raising=False)
    monkeypatch.setattr(gui, "_spawn", refuse)
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, msg: shown.append((title, msg)))

    app.open_folder()

    assert shown and shown[0][0] == "无法打开目录"
    assert str(folder) in shown[0][1]
    assert "拒绝访问" in shown[0][1]
    log = app.log_text.get("1.0", "end")
    for label in ("os.startfile", "explorer", "explorer /select,"):
        assert f"{label}：" in shown[0][1]
        assert f"{label}：" in log


def test_open_folder_reports_a_directory_it_cannot_create(
    app: gui.App, monkeypatch, tmp_path: Path
) -> None:
    """创建目录失败时显示原因，避免异常中断 Tk 回调。"""
    folder = tmp_path / "打不开的目录" / "X岛备份"
    app.output_var.set(str(folder))
    errors: list[tuple[str, str]] = []
    spawned: list[list[str]] = []
    real_mkdir = Path.mkdir

    def fake_mkdir(self, *args, **kwargs):
        if str(self).startswith(str(tmp_path)):
            raise PermissionError(13, "Permission denied")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fake_mkdir)
    monkeypatch.setattr(gui, "_spawn", lambda command: spawned.append(command))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, msg: errors.append((title, msg)))

    app.open_folder()

    assert spawned == [], "目录都建不出来就不该再去拉资源管理器"
    assert errors and errors[0][0] == "无法打开目录"
    assert "Permission denied" in errors[0][1]
    assert "无法创建目录" in app.log_text.get("1.0", "end")


def test_open_folder_asks_for_a_directory_first(app: gui.App, monkeypatch) -> None:
    """未填目录时提示用户选择路径。"""
    app.output_var.set("")
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, msg: warnings.append((title, msg))
    )

    app.open_folder()

    assert warnings and warnings[0][0] == "提示"

# 导出和饼干选择的队列轮询


def test_poll_export_yields_to_tk_and_preserves_log_order(app: gui.App, monkeypatch) -> None:
    from xdao.ui.export import EVENT_BATCH_SIZE

    scheduled = []
    monkeypatch.setattr(app.root, "after", lambda delay, callback: scheduled.append((delay, callback)))
    app._exporting = True
    try:
        for number in range(EVENT_BATCH_SIZE + 1):
            app._export_queue.put(("log", f"日志 {number:03d}"))
        app._poll_export()
        assert app._export_queue.qsize() == 1
        delay, resume = scheduled.pop()
        assert 0 < delay < 50
        resume()
        assert app._export_queue.empty()
        records = app.log_text.get("1.0", "end-1c").splitlines()
        assert [line[-3:] for line in records if "日志 " in line] == [
            f"{number:03d}" for number in range(EVENT_BATCH_SIZE + 1)
        ]
    finally:
        app._exporting = False


def test_poll_export_shows_progress_and_writes_logs(app: gui.App) -> None:
    """轮询导出队列，将后台消息同步到进度条和日志。"""
    app._exporting = True  # noqa: SLF001
    app._export_queue.put(("progress", (3, 10, "正在抓第 4 页")))  # noqa: SLF001
    app._export_queue.put(("log", "这一行应该出现在日志里"))  # noqa: SLF001
    try:
        app._poll_export()  # noqa: SLF001
        app.root.update_idletasks()
        assert "正在抓第 4 页（3/10）" == app.progress_var.get()
        assert "这一行应该出现在日志里" in app.log_text.get("1.0", "end-1c")
        assert app._activity_metric.cget("text") == "30%"
        assert app._activity_detail.cget("text") == "正在抓第 4 页"
        assert app._activity_pill._tone == "accent"
        app._export_queue.put(("progress", (4, 10, "正在写入成品", 125)))
        app._poll_export()
        assert app._activity_metric.cget("text") == "40%"
        assert "2 分 5 秒" in app._activity_eta.cget("text")
    finally:
        app._exporting = False  # noqa: SLF001
        while not app._export_queue.empty():  # noqa: SLF001
            app._export_queue.get_nowait()  # noqa: SLF001


def test_poll_cookies_says_when_the_first_page_has_nothing_to_pick(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showinfo", lambda title, body, **kw: shown.append((title, body))
    )
    app._cookie_queue.put(("ok", []))  # noqa: SLF001

    app._poll_cookies()  # noqa: SLF001

    assert shown == [("提示", "首页没有可选的饼干。")]
    assert str(app.pick_cookie_button.cget("state")) == "normal"



# 登录对话框的验证码与登录结果轮询


class _FakeForm:
    """模拟登录表单中对话框需要的字段。"""

    def __init__(self, captcha_bytes: bytes = b"", hash_value: str = "abc123") -> None:
        self.captcha_bytes = captcha_bytes
        self.hash_value = hash_value


_GIF_1X1 = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01"
    b"\x00\x00\x02\x02D\x01\x00;"
)


def _login_dialog(root_window: tk.Tk) -> gui.LoginDialog:
    """用模拟客户端构造登录对话框，由用例直接向队列写入消息。"""
    return gui.LoginDialog(root_window, object())  # type: ignore[arg-type]


def test_login_dialog_puts_the_captcha_on_the_button(root_window: tk.Tk) -> None:
    dialog = _login_dialog(root_window)
    try:
        dialog._result_queue.put(("form", _FakeForm(_GIF_1X1)))  # noqa: SLF001
        dialog._poll_form()  # noqa: SLF001

        assert str(dialog.captcha_button.cget("state")) == "normal"
        assert dialog._captcha_image is not None  # noqa: SLF001
        assert dialog._busy is False  # noqa: SLF001
    finally:
        dialog.destroy()


def test_login_dialog_falls_back_to_a_refresh_button_for_a_broken_captcha(
    root_window: tk.Tk,
) -> None:
    """验证码图片损坏时恢复刷新按钮。"""
    dialog = _login_dialog(root_window)
    try:
        dialog._result_queue.put(("form", _FakeForm(b"not an image")))  # noqa: SLF001
        dialog._poll_form()  # noqa: SLF001

        assert str(dialog.captcha_button.cget("state")) == "normal"
        assert str(dialog.captcha_button.cget("text")) == "刷新"
    finally:
        dialog.destroy()


def test_login_dialog_reports_why_the_captcha_did_not_load(
    root_window: tk.Tk, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, body, **kw: shown.append((title, body))
    )
    dialog = _login_dialog(root_window)
    try:
        dialog._result_queue.put(("form_error", "网络断了"))  # noqa: SLF001
        dialog._poll_form()  # noqa: SLF001

        assert shown == [("加载验证码失败", "网络断了")]
        assert str(dialog.captcha_button.cget("text")) == "刷新"
    finally:
        dialog.destroy()


def test_login_dialog_demands_all_three_fields(
    root_window: tk.Tk, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, body, **kw: warned.append((title, body))
    )
    dialog = _login_dialog(root_window)
    try:
        dialog.email_var.set("a@b.c")  # noqa: SLF001
        dialog.password_var.set("")  # noqa: SLF001
        dialog.verify_var.set("1234")  # noqa: SLF001

        dialog._do_login()  # noqa: SLF001

        assert warned == [("登录信息不完整", "请填写邮箱、密码和验证码。")]
    finally:
        dialog.destroy()


def test_login_dialog_waits_until_the_captcha_is_loaded(
    root_window: tk.Tk, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, body, **kw: warned.append((title, body))
    )
    dialog = _login_dialog(root_window)
    try:
        dialog.email_var.set("a@b.c")  # noqa: SLF001
        dialog.password_var.set("pw")  # noqa: SLF001
        dialog.verify_var.set("1234")  # noqa: SLF001
        dialog.form = None  # noqa: SLF001

        dialog._do_login()  # noqa: SLF001

        assert warned == [("验证码未就绪", "请等待验证码加载完成，或点击「刷新」重试。")]
    finally:
        dialog.destroy()


def test_login_dialog_takes_the_userhash_and_closes(root_window: tk.Tk) -> None:
    dialog = _login_dialog(root_window)
    dialog._busy = True  # noqa: SLF001
    dialog._result_queue.put(("ok", "hash-abc"))  # noqa: SLF001

    dialog._poll_login()  # noqa: SLF001

    assert dialog.userhash == "hash-abc"
    assert not dialog.winfo_exists()


def test_login_dialog_explains_a_failed_login_and_refreshes_the_captcha(
    root_window: tk.Tk, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown: list[tuple[str, str]] = []
    refreshed: list[int] = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, body, **kw: shown.append((title, body))
    )
    dialog = _login_dialog(root_window)
    try:
        monkeypatch.setattr(dialog, "_refresh_captcha", lambda: refreshed.append(1))
        dialog._busy = True  # noqa: SLF001
        dialog._result_queue.put(("fail", "密码错了"))  # noqa: SLF001

        dialog._poll_login()  # noqa: SLF001

        assert len(shown) == 1
        assert "密码错了" in shown[0][1]
        assert refreshed == [1]
        assert str(dialog.login_button.cget("text")) == "登录"
    finally:
        if dialog.winfo_exists():
            dialog.destroy()

def test_login_dialog_keeps_waiting_while_the_captcha_is_on_its_way(
    root_window: tk.Tk,
) -> None:
    """验证码仍在加载时，空队列只表示结果尚未到达，需继续轮询。"""
    dialog = _login_dialog(root_window)
    scheduled: list[tuple[int, object]] = []
    try:
        dialog._busy = True  # noqa: SLF001
        dialog.after = lambda delay, func=None: scheduled.append((delay, func))  # type: ignore[method-assign]  # noqa: SLF001

        dialog._poll_form()  # noqa: SLF001

        assert scheduled and scheduled[0][0] == 50
        assert dialog._busy is True  # noqa: SLF001
    finally:
        dialog.destroy()


def test_login_dialog_keeps_waiting_while_the_login_is_on_its_way(
    root_window: tk.Tk,
) -> None:
    dialog = _login_dialog(root_window)
    scheduled: list[tuple[int, object]] = []
    try:
        dialog._busy = True  # noqa: SLF001
        dialog.after = lambda delay, func=None: scheduled.append((delay, func))  # type: ignore[method-assign]  # noqa: SLF001

        dialog._poll_login()  # noqa: SLF001

        assert scheduled and scheduled[0][0] == 50
    finally:
        dialog.destroy()

# 缓存管理、更新提示、联网检查和监控条件


def test_clear_cache_says_there_is_nothing_to_clear(
    app: gui.App, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showinfo", lambda title, body, **kw: said.append((title, body))
    )
    app.settings.cache_dir = str(tmp_path / "missing")

    app.clear_cache()

    assert said == [("提示", "当前没有缓存。")]


def test_clear_cache_does_nothing_when_the_user_says_no(
    app: gui.App, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "keep.txt").write_text("x", encoding="utf-8")
    app.settings.cache_dir = str(cache_dir)
    cache = ThreadCache(cache_dir, 123)
    cache.save()
    prompts = []
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda title, text: prompts.append(text) or False)
    refreshed: list[int] = []
    monkeypatch.setattr(app, "refresh_cache_info", lambda: refreshed.append(1))

    app.clear_cache()

    assert "可识别的串信息、分页" in prompts[0]
    assert "保留导出文件、监控记录" in prompts[0]
    assert str(cache_dir) in prompts[0]
    assert "重新下载" in prompts[0]
    assert (cache_dir / "keep.txt").exists()
    assert cache.path.exists()
    assert refreshed == []


def _wait_cache_cleanup(app: gui.App) -> None:
    """清理结束后，等待后台统计通过 Tk 轮询更新界面。"""
    deadline = time.monotonic() + 5
    while (app.is_busy() or app._cache_scan) and time.monotonic() < deadline:
        app.root.update()
        time.sleep(0.01)
    assert not app.is_busy()
    assert app._cache_scan is None


def test_cache_refreshes_once_when_the_edited_output_directory_is_committed(app, artifacts_dir, monkeypatch):
    from xdao.ui import files

    _wait_cache_cleanup(app)
    scans = []

    def summarize(requested, actual):
        scans.append(actual)
        return str(actual)

    monkeypatch.setattr(files, "_cache_summary", summarize)
    entry = app._output_entry
    assert entry.bind("<Return>")
    app.output_var.set(str(artifacts_dir / "fixed"))
    entry.event_generate("<FocusOut>")  # 独立缓存目录不随导出目录变化。
    assert app._cache_scan is None

    app.settings.cache_dir = ""
    for name in ("n", "ne", "new"):
        app.output_var.set(str(artifacts_dir / name))
    assert app._cache_scan is None
    # 连续失焦只提交一次最终路径。
    entry.event_generate("<FocusOut>")
    entry.event_generate("<FocusOut>")
    _wait_cache_cleanup(app)
    assert app.cache_info_var.get() == str(artifacts_dir / "new" / ".cache")
    entry.event_generate("<FocusOut>")
    assert app._cache_scan is None
    monkeypatch.setattr(app, "_closing", True)
    app.output_var.set(str(artifacts_dir / "closed"))
    entry.event_generate("<FocusOut>")
    assert app._cache_scan is None
    assert scans == [artifacts_dir / "new" / ".cache"]


def test_old_cache_result_does_not_trigger_scans_for_half_typed_paths(app, artifacts_dir, monkeypatch):
    _wait_cache_cleanup(app)
    entry = app._output_entry
    monkeypatch.setattr(entry, "focus_get", lambda: entry)
    app.settings.cache_dir = ""
    app.output_var.set(str(artifacts_dir / "old"))
    app.refresh_cache_info()
    # 旧扫描返回时输入框仍有焦点，等待编辑结束再扫描新路径。
    app.output_var.set(str(artifacts_dir / "half"))
    _wait_cache_cleanup(app)
    assert "回车" in app.cache_info_var.get()
    app.output_var.set(str(artifacts_dir / "finished"))
    entry.event_generate("<FocusOut>")
    _wait_cache_cleanup(app)
    assert str(artifacts_dir / "finished" / ".cache") in app.cache_info_var.get()


@pytest.mark.parametrize("flag", ["_exporting", "_watching", "_watch_stopping", "_clearing_cache"])
def test_clear_cache_is_refused_while_busy(app, monkeypatch, flag):
    notices = []
    monkeypatch.setattr(app, flag, True)
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, body: notices.append(title))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a: pytest.fail("任务中不应再弹确认"))
    app.clear_cache()
    assert notices == ["任务进行中"]


def test_clear_cache_rechecks_busy_after_confirmation(app, artifacts_dir, monkeypatch):
    app.settings.cache_dir = str(artifacts_dir)
    cache = ThreadCache(artifacts_dir, 123)
    cache.save()
    notices = []

    def confirm(*args):
        monkeypatch.setattr(app, "_watching", True)
        return True

    monkeypatch.setattr(gui.messagebox, "askyesno", confirm)
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, body: notices.append(title))
    app.clear_cache()
    assert notices == ["任务进行中"]
    assert not app._clearing_cache and cache.path.exists()


def test_clear_cache_uses_only_the_displayed_fallback(app, artifacts_dir, monkeypatch):
    original = ThreadCache(artifacts_dir / "original", 123)
    fallback = ThreadCache(artifacts_dir / "fallback", 123)
    original.save()
    fallback.save()
    app.settings.cache_dir = str(original.cache_dir)
    monkeypatch.setattr(gui, "resolve_cache_dir", lambda _: (fallback.cache_dir, "写入失败"))
    assert app.current_cache_dir() == fallback.cache_dir
    monkeypatch.setattr(gui, "resolve_cache_dir", lambda _: pytest.fail("统计或清理时不能重新探测目录"))
    app.refresh_cache_info()
    _wait_cache_cleanup(app)
    assert str(fallback.cache_dir) in app.cache_info_var.get()
    assert "已自动切换目录" in app.cache_info_var.get()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda title, body: str(fallback.cache_dir) in body)
    app.clear_cache()
    _wait_cache_cleanup(app)
    assert original.path.exists() and not fallback.path.exists()
    assert "0 个串" in app.cache_info_var.get() and str(fallback.cache_dir) in app.cache_info_var.get()


def test_export_reports_the_actual_cache_and_clears_only_the_confirmed_path(app, artifacts_dir, monkeypatch):
    from xdao import cache

    original = ThreadCache(artifacts_dir / "original", 123)
    fallback = ThreadCache(artifacts_dir / "fallback", 123)
    original.save()
    fallback.save()
    app.settings.cache_dir = str(original.cache_dir)
    app.settings.userhash = "TESTHASH"
    app.use_cache_var.set(True)
    monkeypatch.setattr(cache, "resolve_cache_dir", lambda _: (fallback.cache_dir, "写入失败"))
    monkeypatch.setattr(gui.CachedThreadFetcher, "fetch", lambda *a, **kw: _FetchResult())
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **kw: _FakeExporter())
    monkeypatch.setattr(gui, "resolve_cache_dir", lambda _: pytest.fail("统计或清理时不能重新探测目录"))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **kw: None)
    app.start(["12345678"])
    _wait_cache_cleanup(app)
    assert app.client.image_cache_dir == fallback.cache_dir / "images"
    assert str(fallback.cache_dir) in app.cache_info_var.get()
    assert "已自动切换目录" in app.cache_info_var.get()

    def confirm(title, body):
        assert str(fallback.cache_dir) in body
        app.settings.cache_dir = str(artifacts_dir / "other")
        return True

    monkeypatch.setattr(gui.messagebox, "askyesno", confirm)
    app.clear_cache()
    _wait_cache_cleanup(app)
    assert original.path.exists() and not fallback.path.exists()
    assert str(artifacts_dir / "other") in app.cache_info_var.get()
    assert not (artifacts_dir / "other").exists()


def test_clear_cache_preserves_the_directory_and_logs_removed_count(
    app: gui.App, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    (cache_dir / "images").mkdir(parents=True)
    (cache_dir / "images" / "a.bin").write_bytes(b"x")
    cache = ThreadCache(cache_dir, 123)
    cache.save()
    app.settings.cache_dir = str(cache_dir)
    app.refresh_cache_info()
    _wait_cache_cleanup(app)
    assert "1 个串" in app.cache_info_var.get()
    prompts = []
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda title, body: not prompts.append(body))
    monkeypatch.setattr(gui, "resolve_cache_dir", lambda _: pytest.fail("清理时不能重新探测目录"))

    app.clear_cache()
    assert app.is_busy() and "清理缓存" in app._busy_reason()
    refusals = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, body: refusals.append(body))
    app.start()
    app.check_watch_once()
    assert len(refusals) == 2 and all("正在清理缓存" in body for body in refusals)
    _wait_cache_cleanup(app)

    assert "监控记录" in prompts[0] and str(cache_dir) in prompts[0]
    assert (cache_dir / "images" / "a.bin").read_bytes() == b"x"
    assert not cache.path.exists()
    assert "已清理 1 个缓存文件" in app.log_text.get("1.0", "end-1c")
    assert "0 个串" in app.cache_info_var.get()


@pytest.mark.parametrize("busy_image", [False, True])
def test_clear_cache_reports_a_failure_instead_of_pretending(
    app: gui.App, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, busy_image: bool
) -> None:
    cache_dir = tmp_path / "cache"
    app.settings.cache_dir = str(cache_dir)
    blocked = ThreadCache(cache_dir, 123)
    if busy_image:
        from tests import SAMPLE_JPEG
        from xdao.sites.base import ThreadPage

        post = make_post(123, img="busy", ext=".jpg")
        blocked.store_page(1, ThreadPage(123, "", "", 0, 1, [post]).to_payload())
        app.client.image_cache_dir = cache_dir / "images"
        busy_path = app.client._cache_path(app.client.image_url("busy", ".jpg"))
        assert busy_path is not None
        busy_path.parent.mkdir(parents=True, exist_ok=True)
        busy_path.write_bytes(SAMPLE_JPEG)
    else:
        blocked.save()
        busy_path = blocked.path
    other = ThreadCache(cache_dir, 456)
    other.save()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(app, "refresh_cache_info", lambda: None)
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, body, **kw: shown.append((title, body))
    )

    unlink = Path.unlink

    def boom(path: Path, *args, **kwargs) -> None:
        if path == busy_path:
            raise OSError("文件被占用")
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", boom)

    app.clear_cache()
    _wait_cache_cleanup(app)

    assert busy_path.exists() and not other.path.exists()
    assert len(shown) == 1 and shown[0][0] == "未能完成清理"
    assert "已清理 1 个缓存文件。" in shown[0][1] and "文件被占用" in shown[0][1]
    assert "重试" in shown[0][1]
    if busy_image:
        assert blocked.page_path(1).exists()
        assert "保留关联分页" in shown[0][1] and "无法确认来源" not in shown[0][1]


class _FakeCheck:
    def __init__(self, text: str) -> None:
        self._text = text

    def line(self) -> str:
        return self._text


class _StateStub:
    """记录 ttk 控件的状态变更调用。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def state(self, *args: object) -> None:
        # 将状态列表和独立参数统一记录为元组。
        flat: list[str] = []
        for item in args:
            if isinstance(item, (list, tuple)):
                flat.extend(str(name) for name in item)
            else:
                flat.append(str(item))
        self.calls.append(tuple(flat))


def _selftest_dialog(app: gui.App) -> gui.SelftestDialog:
    """构造记录联网检查结果和按钮状态的自检对话框替身。"""
    dialog = object.__new__(gui.SelftestDialog)
    dialog.tk = app.root.tk  # update_idletasks 需要 Tk 解释器。
    dialog.app = app
    dialog.net_button = _StateStub()
    dialog.status_var = tk.StringVar(master=app.root)
    dialog.lines = []
    dialog._append = dialog.lines.append
    return dialog


def test_run_network_reports_each_check(app: gui.App, monkeypatch: pytest.MonkeyPatch) -> None:
    from xdao import preflight

    monkeypatch.setattr(
        preflight, "run_network_checks", lambda: [_FakeCheck("[行] 一是通的"), _FakeCheck("[行] 二也通")]
    )
    dialog = _selftest_dialog(app)

    dialog._run_network()

    assert dialog.lines[:2] == ["", "[行] 一是通的"]
    assert "[行] 二也通" in dialog.lines
    assert dialog.status_var.get() == ""
    assert dialog.net_button.calls == [("disabled",), ("!disabled",)]
    assert "联网检查已结束" in app.log_text.get("1.0", "end-1c")


def test_run_network_does_not_hide_its_own_failure(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xdao import preflight

    def boom() -> list[object]:
        raise RuntimeError("探针自己炸了")

    monkeypatch.setattr(preflight, "run_network_checks", boom)
    dialog = _selftest_dialog(app)

    dialog._run_network()

    assert any("[失败] 联网检查出错" in line and "探针自己炸了" in line for line in dialog.lines)


def test_offer_download_opens_the_page_when_the_user_agrees(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xdao import updater

    monkeypatch.setattr(
        updater, "plan_upgrade", lambda: type("P", (), {"possible": False, "reason": ""})()
    )
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    opened: list[str] = []
    monkeypatch.setattr(app, "_open_download_page", opened.append)

    class _Result:
        url = "https://example.invalid/dl"
        asset_url = ""
        asset_size = 0

        def line(self) -> str:
            return "有新版本"

    app._offer_download(_Result())

    assert opened == ["https://example.invalid/dl"]


def test_offer_download_writes_the_page_into_the_log_when_the_browser_cannot_open(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(app, "_open_download_page", lambda url: app.log(f"下载页：{url}"))

    class _Result:
        url = "https://example.invalid/dl"
        asset_url = ""
        asset_size = 0

        def line(self) -> str:
            return "有新版本"

    app._offer_download(_Result())

    assert "https://example.invalid/dl" in app.log_text.get("1.0", "end-1c")


def test_start_watching_refuses_without_targets(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, body, **kw: warned.append((title, body))
    )

    app.start_watching(300)

    assert warned == [("提示", "请先添加要监控的串。")]
    assert app._watching is False  # noqa: SLF001


def test_start_watching_refuses_without_an_output_directory(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xdao.watcher import WatchTarget

    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, body, **kw: warned.append((title, body))
    )
    app.watch_targets = [WatchTarget("50000001")]  # noqa: SLF001
    app.output_var.set("")  # noqa: SLF001

    app.start_watching(300)

    assert warned == [("提示", "请先选择导出目录。")]
    assert app._watching is False  # noqa: SLF001

# 监控任务的启动、停止和结果通知


def _drain_watch(app: gui.App, rounds: int = 40) -> None:
    """测试未启动 Tk 主循环，手动轮询监控队列直到任务结束或达到轮次上限。"""
    for _ in range(rounds):
        app._poll_watch()  # noqa: SLF001
        if app.watch_queue.empty() and not app._watching:  # noqa: SLF001
            return
        time.sleep(0.05)


@pytest.mark.parametrize("once", [False, True])
def test_watch_holds_busy_until_worker_acknowledges_stop(app, monkeypatch, tmp_path, once):
    app.watch_targets = [gui.WatchTarget("50000001")]
    app.output_var.set(str(tmp_path))
    app.notify_var.set(False)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    stops = []

    def blocked(*args, **kwargs):
        from xdao.watcher import WatchResult

        stops.append(kwargs.get("stop_event"))
        started.set()
        release.wait(5)
        finished.set()
        return WatchResult(target=app.watch_targets[0], reason="一轮结果")

    monkeypatch.setattr(gui, "check_once" if once else "watch_forever", blocked)
    try:
        app.check_watch_once() if once else app.start_watching(30)
        assert started.wait(3)
        assert app.is_busy()
        app.stop_watching()
        assert stops[0].is_set()
        assert app.is_busy() and not app._watching
    finally:
        release.set()
        assert finished.wait(3)
    for _ in range(40):
        app._poll_watch()
        if not app.is_busy():
            break
        time.sleep(0.02)
    assert not app.is_busy() and app._watch_stop is None


def test_single_watch_check_polls_until_the_delayed_result_arrives(app, monkeypatch, tmp_path):
    from xdao.watcher import WatchResult

    app.watch_targets = [gui.WatchTarget("50000001")]
    app.output_var.set(str(tmp_path))
    scheduled, workers = [], []

    class Deferred:
        def __init__(self, target, daemon):
            self.worker = target

        def start(self):
            workers.append(self.worker)

    monkeypatch.setattr(gui.threading, "Thread", Deferred)
    monkeypatch.setattr(app.root, "after", lambda delay, fn, *args: scheduled.append(fn))
    monkeypatch.setattr(gui, "check_once", lambda *a, **kw: WatchResult(app.watch_targets[0], reason="延迟返回"))
    app.check_watch_once()
    assert app._poll_watch in scheduled and app.is_busy()
    workers[0]()
    scheduled[scheduled.index(app._poll_watch)]()
    assert not app.is_busy() and "延迟返回" in app.log_text.get("1.0", "end-1c")


def test_single_watch_start_failure_leaves_the_window_idle(app, monkeypatch, tmp_path):
    app.watch_targets = [gui.WatchTarget("50000001")]
    app.output_var.set(str(tmp_path))

    def fail(thread):
        raise RuntimeError("线程未启动")

    monkeypatch.setattr(gui.threading.Thread, "start", fail)
    assert app.check_watch_once() is False
    assert not app.is_busy() and app._watch_stop is None
    assert "线程未启动" in app.log_text.get("1.0", "end-1c")


def test_classic_watch_notifies_once_on_the_ui_thread(app, monkeypatch, tmp_path):
    from xdao import watcher

    target = gui.WatchTarget("50000001")
    app.watch_targets = [target]
    app.output_var.set(str(tmp_path))
    app.notify_var.set(True)
    calls = []

    class Recorder:
        def __init__(self, min_interval):
            pass

        def available(self):
            return True

        def notify(self, *args, **kwargs):
            calls.append(threading.current_thread())
            return True

    def one_update(*args, **kwargs):
        kwargs["stop_event"].set()
        return watcher.WatchResult(target, changed=True, new_posts=1, total_posts=3)

    monkeypatch.setattr(gui, "Notifier", Recorder)
    monkeypatch.setattr(watcher, "check_once", one_update)
    app.start_watching(30)
    _drain_watch(app)
    assert calls == [threading.current_thread()]


def test_start_watching_runs_the_loop_and_reports_results(
    app: gui.App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from xdao.watcher import WatchResult, WatchTarget

    target = WatchTarget("50000001")
    app.watch_targets = [target]  # noqa: SLF001
    app.output_var.set(str(tmp_path))  # noqa: SLF001
    app.notify_var.set(False)  # noqa: SLF001

    done = threading.Event()
    seen: dict[str, object] = {}

    def fake_loop(client, targets, output_dir, interval, **kwargs):  # noqa: ANN001, ANN003
        seen.update(
            targets=list(targets),
            output_dir=Path(output_dir),
            interval=interval,
            verify_cached=kwargs.get("verify_cached"),
            notifier=kwargs.get("notifier"),
        )
        kwargs["on_result"](
            WatchResult(
                target=target,
                changed=True,
                new_posts=4,
                edited_posts=0,
                total_posts=12,
                exported=tmp_path / "50000001.html",
                first_run=True,
                reason="第一次导出",
                error="",
            )
        )
        done.set()

    monkeypatch.setattr(gui, "watch_forever", fake_loop)

    app.start_watching(45.0, verify_cached=True)
    assert done.wait(5.0)
    _drain_watch(app)

    assert seen["targets"] == [target]
    assert seen["output_dir"] == tmp_path
    assert seen["interval"] == 45.0
    assert seen["verify_cached"] is True
    assert seen["notifier"] is None

    text = app.log_text.get("1.0", "end-1c")  # noqa: SLF001
    assert "监控已启动：每 45 秒检查 1 个串。" in text
    assert "监控 No.50000001：首次导出 → 50000001.html" in text
    # 工作线程发出结束标记后，界面应解除监控状态。
    assert app._watching is False  # noqa: SLF001


def test_stop_watching_asks_the_loop_to_end_and_clears_the_flags(
    app: gui.App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from xdao.watcher import WatchTarget

    target = WatchTarget("50000001")
    app.watch_targets = [target]  # noqa: SLF001
    app.output_var.set(str(tmp_path))  # noqa: SLF001
    app.notify_var.set(False)  # noqa: SLF001

    started = threading.Event()
    outcome: dict[str, bool] = {}

    def fake_loop(client, targets, output_dir, interval, **kwargs):  # noqa: ANN001, ANN003
        stop_event = kwargs["stop_event"]
        started.set()
        outcome["stopped"] = stop_event.wait(5.0)

    monkeypatch.setattr(gui, "watch_forever", fake_loop)

    app.start_watching(30.0)
    assert started.wait(5.0)
    assert app._watching is True  # noqa: SLF001

    app.stop_watching()

    assert app._watching is False  # noqa: SLF001
    assert app._watch_stop is None  # noqa: SLF001
    _drain_watch(app)
    assert outcome["stopped"] is True
    assert "已请求停止监控。" in app.log_text.get("1.0", "end-1c")  # noqa: SLF001


def test_poll_watch_writes_every_kind_of_result(
    app: gui.App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from xdao.watcher import WatchResult, WatchTarget

    target = WatchTarget("50000001")
    app.watch_queue.put("监控已启动，每 30 秒检查一次（1 个串）。")  # noqa: SLF001
    app.watch_queue.put(  # noqa: SLF001
        WatchResult(
            target=target,
            changed=False,
            new_posts=0,
            edited_posts=0,
            total_posts=0,
            exported=None,
            first_run=False,
            reason="",
            error="网络错误",
        )
    )
    app.watch_queue.put(  # noqa: SLF001
        WatchResult(
            target=target,
            changed=True,
            new_posts=2,
            edited_posts=0,
            total_posts=14,
            exported=tmp_path / "50000001.html",
            first_run=False,
            reason="新增 2 楼",
            error="",
        )
    )
    app.watch_queue.put(  # noqa: SLF001
        WatchResult(
            target=target,
            changed=False,
            new_posts=0,
            edited_posts=0,
            total_posts=14,
            exported=None,
            first_run=False,
            reason="没有新楼",
            error="",
        )
    )
    monkeypatch.setattr(gui, "notify_result", lambda notifier, item: True)

    app._poll_watch()  # noqa: SLF001

    text = app.log_text.get("1.0", "end-1c")  # noqa: SLF001
    assert "监控已启动，每 30 秒检查一次（1 个串）。" in text
    assert "监控 No.50000001：出错 网络错误" in text
    assert "监控 No.50000001：新增 2 楼 → 50000001.html" in text
    assert "监控 No.50000001：没有新楼" in text
    assert text.count("↳ 已发送桌面通知（No.50000001）") == 3
    assert app.watch_queue.empty()  # noqa: SLF001

# 保存日志


def _clear_log(app: gui.App) -> None:
    """临时解除日志框的只读状态。Tk 会忽略只读框的删除操作，残留文本会触发保存对话框。"""
    app.log_text.config(state="normal")  # noqa: SLF001
    app.log_text.delete("1.0", "end")  # noqa: SLF001
    app.log_text.config(state="disabled")  # noqa: SLF001


def test_save_log_says_there_is_nothing_to_save(app: gui.App, monkeypatch: pytest.MonkeyPatch) -> None:
    said: list[tuple[str, str]] = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, body, **kw: said.append((title, body)))
    opened: list[dict] = []
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kw: opened.append(kw) or "")
    _clear_log(app)

    app.save_log()

    assert said == [("提示", "暂无可保存的日志。")]
    assert opened == []


def test_save_log_does_nothing_when_the_user_cancels(
    app: gui.App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app.log("一行日志")
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kw: "")
    written: list[Path] = []
    monkeypatch.setattr(
        gui.Path, "write_text", lambda self, *a, **kw: written.append(self)
    )

    app.save_log()

    assert written == []


def test_save_log_writes_the_log_and_says_where(
    app: gui.App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app.log("要留下来的那行")
    target = tmp_path / "xdao-export.log"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kw: str(target))

    app.save_log()

    assert target.read_text(encoding="utf-8").strip().endswith("要留下来的那行")
    assert f"日志已保存：{target}" in app.log_text.get("1.0", "end-1c")  # noqa: SLF001


def test_save_log_reports_a_failure_instead_of_pretending(
    app: gui.App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app.log("随便一行")
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kw: str(tmp_path / "x.log"))
    wrong: list[tuple[str, str]] = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, body, **kw: wrong.append((title, body)))

    def refuse(self, *args, **kwargs):  # noqa: ANN001, ANN003
        raise OSError("磁盘满了")

    monkeypatch.setattr(gui.Path, "write_text", refuse)

    app.save_log()

    assert wrong and wrong[0][0] == "保存失败"
    assert "磁盘满了" in wrong[0][1]

# 浏览器登录任务的失败处理


def _login_shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """登录工作线程通过队列通知界面，测试只需初始化线程依赖的属性。"""
    import queue as queue_module
    from types import SimpleNamespace

    dialog = object.__new__(gui.BrowserLoginDialog)
    dialog._queue = queue_module.Queue()
    dialog._stop = threading.Event()
    dialog._browser = None
    dialog._session = None
    dialog._stamp = ""
    dialog._log = None
    dialog.settings = SimpleNamespace(proxy="", config_path=str(tmp_path / "config.json"))
    return dialog


def _drain(dialog) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    while True:
        try:
            items.append(dialog._queue.get_nowait())
        except Exception:
            return items


def test_login_worker_says_what_to_use_when_the_component_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dialog = _login_shell(monkeypatch, tmp_path)

    def boom():
        raise ImportError("没有 browser_login")

    monkeypatch.setattr(gui, "_load_browser_login", boom)

    dialog._worker()

    kind, text = _drain(dialog)[0]
    assert kind == "error"
    assert "缺少浏览器登录组件" in text
    assert "直接粘贴饼干登录" in text


def test_login_worker_explains_a_browser_lookup_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dialog = _login_shell(monkeypatch, tmp_path)
    monkeypatch.setattr(gui, "_load_browser_login", lambda: object())

    def boom(_settings):  # noqa: ANN001
        raise RuntimeError("注册表读不出来")

    monkeypatch.setattr(gui, "_find_login_browser", boom)

    dialog._worker()

    kind, text = _drain(dialog)[0]
    assert kind == "error"
    assert "查找浏览器失败。\n注册表读不出来" in text


def test_login_worker_says_what_to_do_when_no_browser_is_installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dialog = _login_shell(monkeypatch, tmp_path)
    monkeypatch.setattr(gui, "_load_browser_login", lambda: object())
    monkeypatch.setattr(gui, "_find_login_browser", lambda _settings: None)

    dialog._worker()

    kind, text = _drain(dialog)[0]
    assert kind == "error"
    assert "未找到可用的浏览器" in text
    assert "不支持 Firefox" in text


def test_login_worker_does_not_open_a_browser_after_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    dialog = _login_shell(monkeypatch, tmp_path)
    monkeypatch.setattr(gui, "_load_browser_login", lambda: object())
    monkeypatch.setattr(
        gui, "_find_login_browser", lambda _settings: SimpleNamespace(name="Edge", path="C:/edge.exe")
    )
    dialog._stop.set()  # 查找浏览器期间取消。
    started: list[int] = []
    fake = SimpleNamespace(
        user_data_dir=lambda _base: tmp_path / "profile",
        LoginBrowser=lambda *a, **k: started.append(1),
    )
    monkeypatch.setattr(gui, "_load_browser_login", lambda: fake)

    dialog._worker()

    items = _drain(dialog)
    assert any(kind == "browser" for kind, _ in items)
    assert started == []
    assert not any(kind == "error" for kind, _ in items)


def test_login_worker_releases_the_browser_and_writes_the_notes_when_start_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    dialog = _login_shell(monkeypatch, tmp_path)
    stopped: list[int] = []

    class FakeBrowser:
        census_note = "开窗前普查：没探到活着的程序窗口"
        attempt_notes = ("第 1 扇没成：端口没出来",)
        profile_note = ""
        browser_note = ""
        handoff_note = ""

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("端口没起来")

        def stop(self) -> None:
            stopped.append(1)

    fake = SimpleNamespace(
        user_data_dir=lambda _base: tmp_path / "profile",
        LoginBrowser=FakeBrowser,
    )
    monkeypatch.setattr(gui, "_load_browser_login", lambda: fake)
    monkeypatch.setattr(
        gui, "_find_login_browser", lambda _settings: SimpleNamespace(name="Edge", path="C:/edge.exe")
    )

    dialog._worker()

    items = _drain(dialog)
    assert stopped == [1]
    assert ("census", "开窗前普查：没探到活着的程序窗口") in items
    assert ("note", "第 1 扇没成：端口没出来") in items
    kinds = [kind for kind, _ in items]
    assert "error" in kinds
    error = next(text for kind, text in items if kind == "error")
    assert "打开浏览器失败，请检查浏览器设置。\n端口没起来" in error
    assert "ready" not in kinds

def test_login_worker_stops_the_browser_when_cancel_lands_during_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """启动后、连接前收到取消时，主线程可能已清空浏览器字段，工作线程需用局部引用关闭窗口。"""
    from types import SimpleNamespace

    dialog = _login_shell(monkeypatch, tmp_path)
    stopped: list[int] = []
    dialog._stop_marker = None

    class FakeBrowser:
        census_note = ""
        attempt_notes = ()
        profile_note = ""
        browser_note = ""
        handoff_note = ""

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self) -> None:
            dialog._stop.set()  # 在 start 返回前取消。

        def stop(self) -> None:
            stopped.append(1)

    fake = SimpleNamespace(
        user_data_dir=lambda _base: tmp_path / "profile",
        LoginBrowser=FakeBrowser,
    )
    monkeypatch.setattr(gui, "_load_browser_login", lambda: fake)
    monkeypatch.setattr(
        gui, "_find_login_browser", lambda _settings: SimpleNamespace(name="Edge", path="C:/edge.exe")
    )

    dialog._worker()

    items = _drain(dialog)
    assert stopped == [1]
    assert "ready" not in [kind for kind, _ in items]


# 登录和设置对话框关闭后的状态


def _stub_dialog(monkeypatch, name: str, **attrs) -> dict:
    """用指定属性构造对话框替身，记录创建次数。"""
    record: dict = {"made": 0}
    record.update(attrs)

    class _Stub:
        def __init__(self, *args, **kwargs):
            record["made"] += 1
            self.__dict__.update(record)

        def destroy(self) -> None:
            pass

    monkeypatch.setattr(gui, name, _Stub)
    return record


def test_open_login_saves_the_new_cookie(app: gui.App, monkeypatch) -> None:
    """登录成功后将 userhash 写入设置并记录日志。"""
    record = _stub_dialog(monkeypatch, "LoginDialog", userhash="abcdef",
                          remember_var=tk.BooleanVar(app.root, True))
    monkeypatch.setattr(app.root, "wait_window", lambda _w: None)
    saved: list[bool] = []
    monkeypatch.setattr(app, "save_settings", lambda loud=False: saved.append(loud) or True)
    monkeypatch.setattr(app, "show_login_state", lambda: None)

    app.open_login()

    assert record["userhash"] == "abcdef"
    assert app.settings.userhash == "abcdef"
    assert saved == [True]
    assert "登录配置已保存。" in app.log_text.get("1.0", "end-1c")


@pytest.mark.parametrize("saved", [None, "previous"])
def test_temporary_login_survives_preferences_without_replacing_saved_login(app, monkeypatch, saved):
    import json

    app.settings.userhash = saved
    old_client = app.client
    _stub_dialog(monkeypatch, "LoginDialog", userhash="temporary",
                 remember_var=tk.BooleanVar(app.root, False))
    monkeypatch.setattr(app.root, "wait_window", lambda _w: None)
    app.open_login()
    assert app.client is not old_client
    assert app.settings.userhash == saved
    assert app.status_var.get() == "本次登录"
    app.switch_font_scale(1.25)
    app.persist_prefs()
    assert app.status_pill._text == "本次登录"
    assert json.loads(app.settings.config_path.read_text(encoding="utf-8")).get("userhash") == saved
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a: pytest.fail("不应重复询问登录"))
    monkeypatch.setattr(app, "prepare_export_dir", lambda: None)
    app.start(["50000001"])
    _stub_dialog(monkeypatch, "LoginDialog", userhash="remembered",
                 remember_var=tk.BooleanVar(app.root, True))
    app.open_login()
    assert app.status_var.get() == "已配置登录"
    assert app.settings.userhash == "remembered"


def test_cancelled_login_keeps_the_active_client(app, monkeypatch):
    app.settings.userhash = "saved"
    old_client = app.client
    candidates = []

    def dialog(root, client, settings, **kw):
        candidates.append((client, settings.userhash))
        return type("Cancelled", (), {"userhash": None})()

    monkeypatch.setattr(gui, "LoginDialog", dialog)
    monkeypatch.setattr(app.root, "wait_window", lambda _w: None)
    app.open_login()
    assert candidates[0][0] is not old_client and candidates[0][1] is None
    assert app.client is old_client
    assert app.settings.userhash == "saved"


@pytest.mark.parametrize("busy", ["_exporting", "_watching", "_watch_stopping"])
def test_busy_window_keeps_active_login(app, monkeypatch, busy):
    setattr(app, busy, True)
    current = app.client
    notices = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, text: notices.append(text))
    monkeypatch.setattr(gui, "LoginDialog", lambda *a, **kw: pytest.fail("任务运行期间不能切换登录"))
    app.open_login()
    assert app.client is current
    assert len(notices) == 1 and "切换登录" in notices[0]


def test_failed_login_save_does_not_leak_into_future_preferences(app, monkeypatch):
    import json

    app.settings.userhash = "previous"
    app.persist_prefs()
    original = app.client
    _stub_dialog(monkeypatch, "LoginDialog", userhash="unsaved",
                 remember_var=tk.BooleanVar(app.root, True))
    monkeypatch.setattr(app.root, "wait_window", lambda _w: None)
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **kw: None)
    with monkeypatch.context() as block:
        block.setattr(app, "save_settings", lambda loud=False: False)
        app.open_login()
    assert app.client is not original and app.status_var.get() == "本次登录"
    app.persist_prefs()
    assert json.loads(app.settings.config_path.read_text(encoding="utf-8"))["userhash"] == "previous"


def test_open_login_warns_when_the_cookie_cannot_be_saved(app: gui.App, monkeypatch) -> None:
    """登录凭据已生效但保存配置失败时，向用户显示警告。"""
    _stub_dialog(monkeypatch, "LoginDialog", userhash="abcdef",
                 remember_var=tk.BooleanVar(app.root, True))
    monkeypatch.setattr(app.root, "wait_window", lambda _w: None)
    monkeypatch.setattr(app, "save_settings", lambda loud=False: False)
    monkeypatch.setattr(app, "show_login_state", lambda: None)
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, text, **k: warned.append((title, text))
    )

    app.open_login()

    assert warned and "未能保存登录配置" in warned[0][0]
    assert "abcdef" not in warned[0][1]


def test_open_login_reports_a_build_error_with_its_own_title(app: gui.App, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise gui.XdaoError("找不到浏览器")

    monkeypatch.setattr(gui, "LoginDialog", boom)
    errors: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, text, **k: errors.append((title, text))
    )

    app.open_login()

    assert errors == [("无法打开登录页", "找不到浏览器")]


def test_open_login_reports_an_unexpected_error(app: gui.App, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("窗都没了")

    monkeypatch.setattr(gui, "LoginDialog", boom)
    errors: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, text, **k: errors.append((title, text))
    )

    app.open_login()

    assert errors == [("登录出错", "窗都没了")]


def test_open_settings_logs_what_was_saved(app: gui.App, monkeypatch) -> None:
    _stub_dialog(monkeypatch, "SettingsDialog", saved=True)
    monkeypatch.setattr(app.root, "wait_window", lambda _w: None)
    applied: list[int] = []
    monkeypatch.setattr(app, "apply_settings_to_client", lambda: applied.append(1))
    monkeypatch.setattr(app, "refresh_cache_info", lambda: applied.append(2))

    app.open_settings()

    assert applied == [1, 2]
    assert "设置已保存" in app.log_text.get("1.0", "end-1c")


def test_open_settings_falls_back_to_a_loud_save_when_the_dialog_did_not_save(
    app: gui.App, monkeypatch
) -> None:
    _stub_dialog(monkeypatch, "SettingsDialog", saved=False)
    monkeypatch.setattr(app.root, "wait_window", lambda _w: None)
    louds: list[bool] = []

    def _save(*, loud: bool = False) -> bool:
        louds.append(loud)
        return True

    monkeypatch.setattr(app, "save_settings", _save)

    app.open_settings()

    assert louds == [True]


# 饼干选择对话框


def _open_picker(root, target: str, counter: dict, po_hash: str = ""):
    """构造饼干选择窗口，跳过要求窗口已映射的 grab_set。"""
    var = tk.StringVar(value=target)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tk.Toplevel, "grab_set", lambda self: None)
        picker = gui.CookiePicker(root, counter, po_hash, var)
    root.update_idletasks()
    return picker, var


def _checkbutton_labels(widget) -> list[str]:
    labels: list[str] = []
    for child in widget.winfo_children():
        if isinstance(child, tk.Checkbutton):
            labels.append(str(child.cget("text")))
        labels.extend(_checkbutton_labels(child))
    return labels


def test_cookie_picker_prechecks_the_cookies_already_in_the_box(
    app: gui.App
) -> None:
    picker, _var = _open_picker(app.root, "aaa bbb", {"aaa": 2, "bbb": 1, "ccc": 5})
    try:
        assert picker.vars["aaa"].get() is True
        assert picker.vars["bbb"].get() is True
        assert picker.vars["ccc"].get() is False
    finally:
        picker.destroy()


def test_cookie_picker_lists_the_busiest_cookie_first_and_marks_the_po(app: gui.App) -> None:
    picker, _var = _open_picker(app.root, "", {"aaa": 2, "po1": 1, "ccc": 5}, po_hash="po1")
    try:
        assert list(picker.vars) == ["ccc", "aaa", "po1"]
        labels = _checkbutton_labels(picker)
        assert any("← PO" in label for label in labels)
        assert sum("← PO" in label for label in labels) == 1
    finally:
        picker.destroy()


def test_cookie_picker_apply_writes_the_chosen_cookies_back(app: gui.App) -> None:
    picker, var = _open_picker(app.root, "aaa", {"aaa": 2, "bbb": 1, "ccc": 5})
    picker.vars["ccc"].set(True)
    picker.vars["aaa"].set(False)

    picker._apply()

    assert var.get() == "ccc"
    assert picker.winfo_exists() == 0, "应用之后窗口要关掉"


def test_cookie_picker_apply_with_nothing_ticked_leaves_the_box_empty(app: gui.App) -> None:
    """未勾选任何项时，应用后的输入框为空。"""
    picker, var = _open_picker(app.root, "", {"aaa": 2, "bbb": 1})

    picker._apply()

    assert var.get() == ""


def test_cookie_picker_set_all_toggles_every_box(app: gui.App) -> None:
    picker, _var = _open_picker(app.root, "", {"aaa": 2, "bbb": 1, "ccc": 5})
    try:
        picker._set_all(True)
        assert all(v.get() for v in picker.vars.values())
        picker._set_all(False)
        assert not any(v.get() for v in picker.vars.values())
    finally:
        picker.destroy()


# 从串中选择饼干


def _picker_stub(monkeypatch) -> list[tuple]:
    """用记录调用参数的替身代替 CookiePicker。"""
    calls: list[tuple] = []

    class _Stub:
        def __init__(self, master, counter, po_hash, target_var) -> None:
            calls.append((dict(counter), po_hash, target_var.get()))

    monkeypatch.setattr(gui, "CookiePicker", _Stub)
    return calls


def test_pick_cookies_warns_without_a_url(app: gui.App, monkeypatch) -> None:
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, text, **k: warned.append((title, text))
    )

    app.pick_cookies()

    assert warned == [("提示", "请先输入串网址或串号。")]
    assert str(app.pick_cookie_button.cget("state")) == "normal"


def test_pick_cookies_warns_when_the_first_url_has_no_thread_id(
    app: gui.App, monkeypatch
) -> None:
    app.urls_text.insert("1.0", "不是一个网址")
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, text, **k: warned.append((title, text))
    )

    app.pick_cookies()

    assert warned == [("提示", "无法识别第一项的串号。")]
    assert str(app.pick_cookie_button.cget("state")) == "normal"


def test_poll_cookies_opens_the_picker_with_what_the_first_page_holds(
    app: gui.App, monkeypatch
) -> None:
    calls = _picker_stub(monkeypatch)
    posts = [
        make_post(1, "一楼", user_hash="aaa"),
        make_post(2, "二楼", user_hash="aaa"),
        make_post(3, "PO 发言", user_hash="po1", is_po=True),
        make_post(4, "没有饼干", user_hash=""),
    ]
    app._cookie_queue.put(("ok", posts))

    app._poll_cookies()

    assert calls == [({"aaa": 2, "po1": 1}, "po1", app.hashes_var.get())]
    assert str(app.pick_cookie_button.cget("state")) == "normal"


def test_poll_cookies_shows_why_reading_failed(app: gui.App, monkeypatch) -> None:
    errors: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, text, **k: errors.append((title, text))
    )
    app._cookie_queue.put(("fail", "网络错误"))

    app._poll_cookies()

    assert errors == [("读取失败", "网络错误")]
    assert str(app.pick_cookie_button.cget("state")) == "normal"


def test_poll_cookies_says_when_the_first_page_has_no_cookies(
    app: gui.App, monkeypatch
) -> None:
    info: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showinfo", lambda title, text, **k: info.append((title, text))
    )
    app._cookie_queue.put(("ok", [make_post(1, "匿名", user_hash="")]))

    app._poll_cookies()

    assert info == [("提示", "首页没有可选的饼干。")]


def test_poll_cookies_keeps_waiting_while_the_queue_is_empty(
    app: gui.App, monkeypatch
) -> None:
    again: list[int] = []
    monkeypatch.setattr(app.root, "after", lambda delay, func=None: again.append(delay) or "id")

    app._poll_cookies()

    assert again == [80]

# 一键升级


class _UpgradeJob(list):
    """模拟升级结果队列，收到 confirm 后立即回复以解除工作线程的等待。"""

    def __init__(self, agree: bool = True) -> None:
        super().__init__()
        self.agree = agree

    def put(self, item) -> None:  # noqa: ANN001 - 照 queue.Queue.put 的形状
        self.append(item)
        if item[0] == "confirm":
            item[1][1].put(self.agree)


def _upgrade_result(latest: str = "9.9.9", asset: str = "https://example.invalid/x.zip"):
    """构造升级所需的新版本信息。"""
    from types import SimpleNamespace

    return SimpleNamespace(
        url="https://example.invalid/release",
        asset_url=asset,
        asset_size=1024 * 1024,
        latest=SimpleNamespace(display_version=latest),
        line=lambda: "发现新版本 9.9.9",
    )


def _upgrade_plan(possible: bool = True, reason: str = "") -> object:
    from types import SimpleNamespace

    return SimpleNamespace(possible=possible, reason=reason)


def test_start_upgrade_marks_busy_and_schedules_polling(app: gui.App, monkeypatch) -> None:
    """开始升级后更新按钮和忙碌状态，安排 120 毫秒后首次轮询进度。"""
    started: list[dict] = []
    scheduled: list[tuple] = []

    class _FakeThread:
        def __init__(self, **kwargs) -> None:  # noqa: ANN003
            started.append(kwargs)

        def start(self) -> None:
            return None

    monkeypatch.setattr(gui.threading, "Thread", _FakeThread)
    monkeypatch.setattr(app.root, "after", lambda *args: scheduled.append(args))

    app._start_upgrade(_upgrade_result())

    assert app._upgrading is True
    assert app._update_button.cget("text") == "升级中…"
    assert started[0]["target"] == app._upgrade_worker
    assert started[0]["daemon"] is True
    assert scheduled and scheduled[0][0] == 120
    assert "开始下载新版本" in app.log_text.get("1.0", "end-1c")
    app._upgrading = False


def test_start_upgrade_is_ignored_while_one_is_running(app: gui.App, monkeypatch) -> None:
    """升级期间重复点击只保留原任务，避免并发替换文件。"""
    app._upgrading = True
    started: list[object] = []

    class _FakeThread:
        def __init__(self, **kwargs) -> None:  # noqa: ANN003
            started.append(kwargs)

        def start(self) -> None:
            return None

    monkeypatch.setattr(gui.threading, "Thread", _FakeThread)
    try:
        app._start_upgrade(_upgrade_result())
    finally:
        app._upgrading = False

    assert started == []


def test_poll_upgrade_writes_the_download_percentage(app: gui.App, monkeypatch) -> None:
    """下载总大小已知时，按钮显示进度百分比。"""
    import queue as _queue

    app._upgrade_queue = _queue.Queue()
    app._upgrade_queue.put(("progress", (512, 1024)))
    monkeypatch.setattr(app.root, "after", lambda *args: None)

    app._poll_upgrade()

    assert app._update_button.cget("text") == "升级中 50%"


def test_poll_upgrade_writes_kilobytes_when_the_size_is_unknown(app: gui.App, monkeypatch) -> None:
    """下载总大小未知时，按钮显示已下载的 KB 数。"""
    import queue as _queue

    app._upgrade_queue = _queue.Queue()
    app._upgrade_queue.put(("progress", (4096,)))
    monkeypatch.setattr(app.root, "after", lambda *args: None)

    app._poll_upgrade()

    assert app._update_button.cget("text") == "升级中 4 KB"


def test_poll_upgrade_asks_before_replacing_and_remembers_the_answer(app, monkeypatch) -> None:
    """替换文件前请求确认，用户同意后将 True 传给工作线程。"""
    import queue as _queue

    asked: list[tuple] = []
    monkeypatch.setattr(
        gui.messagebox, "askyesno", lambda title, text: asked.append((title, text)) or True
    )
    decision: _queue.Queue = _queue.Queue()

    keep = app._upgrade_progress("confirm", ("9.9.9", decision))

    assert keep is True
    assert asked and asked[0][0] == "确认升级"
    assert "9.9.9" in asked[0][1]
    assert decision.get_nowait() is True


def test_poll_upgrade_logs_it_when_the_user_says_no(app, monkeypatch) -> None:
    """用户拒绝升级时向工作线程返回 False 并记录取消。"""
    import queue as _queue

    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args: False)
    decision: _queue.Queue = _queue.Queue()

    app._upgrade_progress("confirm", ("9.9.9", decision))

    assert decision.get_nowait() is False
    assert "已取消升级" in app.log_text.get("1.0", "end-1c")


def test_poll_upgrade_finish_on_failure_says_why(app, monkeypatch) -> None:
    """升级失败后恢复空闲状态和按钮文字，显示失败原因。"""
    errors: list[tuple] = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, text: errors.append((title, text))
    )
    app._upgrading = True

    keep = app._upgrade_progress("finish", (False, "自检没过", ""))

    assert keep is False
    assert app._upgrading is False
    assert app._update_button.cget("text") == "有新版本"
    assert errors and errors[0][1] == "自检没过"


def test_poll_upgrade_finish_on_success_hands_the_seat_over(app, monkeypatch) -> None:
    """升级准备就绪后退出进程，避免模态框阻塞重启。"""
    exited: list[bool] = []
    monkeypatch.setattr(app, "_end_self_for_upgrade", lambda: exited.append(True))
    app._upgrading = True

    keep = app._upgrade_progress("finish", (True, "新版本就位", "exit"))

    assert keep is False
    assert app._upgrading is False
    assert app._update_button.cget("text") == "准备重启"
    assert exited == [True]


def test_upgrade_worker_stops_when_this_copy_cannot_upgrade(app, monkeypatch) -> None:
    """当前安装方式不支持原地升级时，报告原因并清理暂存目录。"""
    from xdao import updater

    discarded: list[object] = []
    monkeypatch.setattr(updater, "plan_upgrade", lambda: _upgrade_plan(False, "便携版请手工覆盖"))
    monkeypatch.setattr(updater, "default_staging_root", lambda: pathlib.Path("staging"))
    monkeypatch.setattr(updater, "discard_staging", lambda root: discarded.append(root))

    job = _UpgradeJob()
    gui.App._upgrade_worker(app, _upgrade_result(), job)

    assert job[-1] == ("finish", (False, "便携版请手工覆盖", ""))
    assert discarded


def test_upgrade_worker_reports_a_release_without_the_portable_package(app, monkeypatch) -> None:
    """发布缺少免安装包时报告原因。"""
    from xdao import updater

    monkeypatch.setattr(updater, "plan_upgrade", lambda: _upgrade_plan())
    monkeypatch.setattr(updater, "default_staging_root", lambda: pathlib.Path("staging"))
    monkeypatch.setattr(updater, "discard_staging", lambda root: None)

    job = _UpgradeJob()
    gui.App._upgrade_worker(app, _upgrade_result(asset=""), job)

    assert job[-1][0] == "finish"
    assert "没有免安装包" in job[-1][1][1]


def test_upgrade_worker_does_not_swap_when_the_selftest_fails(app, monkeypatch) -> None:
    """新版自检失败时保留当前安装。"""
    from xdao import updater

    monkeypatch.setattr(updater, "plan_upgrade", lambda: _upgrade_plan())
    monkeypatch.setattr(updater, "default_staging_root", lambda: pathlib.Path("staging"))
    monkeypatch.setattr(updater, "detect_proxy", lambda: "")
    monkeypatch.setattr(updater, "download_asset", lambda url, path, proxy, progress: None)
    monkeypatch.setattr(updater, "remove_quietly", lambda path: None)
    monkeypatch.setattr(updater, "extract_payload", lambda archive, out: pathlib.Path("payload"))
    monkeypatch.setattr(updater, "payload_launcher", lambda payload: pathlib.Path("exe"))
    monkeypatch.setattr(updater, "run_selftest", lambda launcher: (False, "打不开主窗口"))
    switched: list[object] = []
    monkeypatch.setattr(updater, "spawn_helper", lambda plan, payload: switched.append(plan))
    monkeypatch.setattr(updater, "discard_staging", lambda root: None)

    job = _UpgradeJob()
    gui.App._upgrade_worker(app, _upgrade_result(), job)

    assert job[-1] == ("finish", (False, "新版本自检失败，已保留当前版本。\n打不开主窗口", ""))
    assert switched == []


def test_upgrade_worker_aborts_when_the_user_backs_out_at_the_last_step(app, monkeypatch) -> None:
    """自检通过后取消升级时清理暂存目录，保留当前安装。"""
    from xdao import updater

    discarded: list[object] = []
    monkeypatch.setattr(updater, "plan_upgrade", lambda: _upgrade_plan())
    monkeypatch.setattr(updater, "default_staging_root", lambda: pathlib.Path("staging"))
    monkeypatch.setattr(updater, "detect_proxy", lambda: "")
    monkeypatch.setattr(updater, "download_asset", lambda url, path, proxy, progress: None)
    monkeypatch.setattr(updater, "remove_quietly", lambda path: None)
    monkeypatch.setattr(updater, "extract_payload", lambda archive, out: pathlib.Path("payload"))
    monkeypatch.setattr(updater, "payload_launcher", lambda payload: pathlib.Path("exe"))
    monkeypatch.setattr(updater, "run_selftest", lambda launcher: (True, "自检通过"))
    switched: list[object] = []
    monkeypatch.setattr(updater, "spawn_helper", lambda plan, payload: switched.append(plan))
    monkeypatch.setattr(updater, "discard_staging", lambda root: discarded.append(root))

    job = _UpgradeJob(agree=False)
    gui.App._upgrade_worker(app, _upgrade_result(), job)

    assert job[-1] == ("finish", (False, "已取消升级，已保留当前版本。", ""))
    assert switched == []
    assert discarded


def test_upgrade_worker_swaps_and_leaves_the_staging_for_the_helper(app, monkeypatch) -> None:
    """更新助手启动后还要读取新版文件，因此保留暂存目录。"""
    from xdao import updater

    discarded: list[object] = []
    switched: list[object] = []
    monkeypatch.setattr(updater, "plan_upgrade", lambda: _upgrade_plan())
    monkeypatch.setattr(updater, "default_staging_root", lambda: pathlib.Path("staging"))
    monkeypatch.setattr(updater, "detect_proxy", lambda: "")
    monkeypatch.setattr(updater, "download_asset", lambda url, path, proxy, progress: progress(10, 10))
    monkeypatch.setattr(updater, "remove_quietly", lambda path: None)
    monkeypatch.setattr(updater, "extract_payload", lambda archive, out: pathlib.Path("payload"))
    monkeypatch.setattr(updater, "payload_launcher", lambda payload: pathlib.Path("exe"))
    monkeypatch.setattr(updater, "run_selftest", lambda launcher: (True, "自检通过"))
    monkeypatch.setattr(updater, "spawn_helper", lambda plan, payload: switched.append(payload))
    monkeypatch.setattr(updater, "discard_staging", lambda root: discarded.append(root))

    app._upgrade_spawned = False
    job = _UpgradeJob(agree=True)
    gui.App._upgrade_worker(app, _upgrade_result(), job)

    ok, message, action = job[-1][1]
    assert (ok, action) == (True, "exit")
    assert "9.9.9" in message
    assert switched
    assert discarded == []
    assert app._upgrade_spawned is True
    assert ("progress", (10, 10)) in job


def test_upgrade_worker_turns_an_unexpected_error_into_a_message(app, monkeypatch) -> None:
    """工作线程将未预期的异常转换为 finish 消息。"""
    from xdao import updater

    monkeypatch.setattr(updater, "plan_upgrade", lambda: _upgrade_plan())
    monkeypatch.setattr(updater, "default_staging_root", lambda: pathlib.Path("staging"))
    monkeypatch.setattr(updater, "detect_proxy", lambda: "")
    monkeypatch.setattr(updater, "discard_staging", lambda root: None)

    def boom(*args, **kwargs) -> None:  # noqa: ANN002, ANN003
        raise OSError("磁盘满了")

    monkeypatch.setattr(updater, "download_asset", boom)

    job = _UpgradeJob()
    gui.App._upgrade_worker(app, _upgrade_result(), job)

    assert job[-1][0] == "finish"
    assert job[-1][1][0] is False
    assert "磁盘满了" in job[-1][1][1]

# 登录状态预判


def test_jar_with_only_the_anonymous_session_is_not_logged_in() -> None:
    """匿名访问也会产生 PHPSESSID，单独存在时不足以判定已登录。"""
    assert gui._jar_holds_a_session([{"name": "PHPSESSID", "value": "abc"}]) is False


def test_jar_with_a_member_cookie_counts_as_logged_in() -> None:
    """存在 PHPSESSID 以外的非空饼干时，登录状态预判为真。"""
    cookies = [
        {"name": "PHPSESSID", "value": "abc"},
        {"name": "memberUserspapapa", "value": "xyz"},
    ]
    assert gui._jar_holds_a_session(cookies) is True


def test_jar_cookie_names_are_case_insensitive_and_values_must_be_non_empty() -> None:
    """比较饼干名时忽略大小写，排除空白值。"""
    assert gui._jar_holds_a_session([{"name": "phpsessid", "value": "abc"}]) is False
    assert gui._jar_holds_a_session([{"name": "PhpSessId", "value": "abc"}]) is False
    # 仅排除完整匹配的 PHPSESSID，多一个 S 的名称仍参与判定。
    assert gui._jar_holds_a_session([{"name": "PHPSSESSID", "value": "abc"}]) is True
    assert gui._jar_holds_a_session([{"name": "memberUserspapapa", "value": "  "}]) is False


def test_jar_ignores_junk_entries_and_missing_arguments() -> None:
    """缺失列表、空列表和无效条目均不构成登录依据。"""
    assert gui._jar_holds_a_session(None) is False
    assert gui._jar_holds_a_session([]) is False
    assert gui._jar_holds_a_session(["junk", 42, None]) is False

# 登录工作线程的取消和失败处理


def _bare_login_dialog(stop: bool = False):
    """只初始化工作线程依赖的对话框属性，省去窗口和进程。"""
    import queue as _queue
    import threading as _threading
    from types import SimpleNamespace

    dialog = object.__new__(gui.BrowserLoginDialog)
    dialog._queue = _queue.Queue()
    dialog._stop = _threading.Event()
    if stop:
        dialog._stop.set()
    dialog._browser = None
    dialog.settings = SimpleNamespace(proxy="", config_path=str(_WINDOW_LAYOUT / "config.json"))
    return dialog

def test_worker_says_so_when_the_browser_component_is_missing(monkeypatch) -> None:
    """缺少浏览器登录组件时直接提示用户。"""
    dialog = _bare_login_dialog()

    def boom():
        raise ImportError("没有 cdp")

    monkeypatch.setattr(gui, "_load_browser_login", boom)
    dialog._worker()

    items = _drain(dialog)
    assert items and items[0][0] == "error"
    assert "缺少浏览器登录组件" in items[0][1]


def test_worker_reports_why_no_browser_could_be_found(monkeypatch) -> None:
    """查找浏览器失败时保留原始错误信息。"""
    from types import SimpleNamespace

    dialog = _bare_login_dialog()
    monkeypatch.setattr(gui, "_load_browser_login", lambda: SimpleNamespace())

    def boom(settings):  # noqa: ANN001
        raise RuntimeError("注册表读不出来")

    monkeypatch.setattr(gui, "_find_login_browser", boom)
    dialog._worker()

    items = _drain(dialog)
    assert items and items[0][0] == "error"
    assert items[0][1] == "查找浏览器失败。\n注册表读不出来"


def test_worker_suggests_the_paste_route_when_no_browser_is_installed(monkeypatch) -> None:
    """未找到支持的浏览器时，提示可以直接粘贴饼干。"""
    from types import SimpleNamespace

    dialog = _bare_login_dialog()
    monkeypatch.setattr(gui, "_load_browser_login", lambda: SimpleNamespace())
    monkeypatch.setattr(gui, "_find_login_browser", lambda settings: None)
    dialog._worker()

    items = _drain(dialog)
    assert items and items[0][0] == "error"
    assert "未找到可用的浏览器" in items[0][1]
    assert "直接粘贴饼干" in items[0][1]


def test_worker_stops_before_launching_when_cancelled_while_searching(monkeypatch) -> None:
    """查找浏览器期间收到取消请求时，跳过启动。"""
    from types import SimpleNamespace

    dialog = _bare_login_dialog(stop=True)
    launched: list[object] = []

    class _Backend:
        @staticmethod
        def user_data_dir(_base):  # noqa: ANN001
            return "profile"

        @staticmethod
        def LoginBrowser(*args, **kwargs):  # noqa: ANN002, ANN003
            launched.append(args)
            return object()

    monkeypatch.setattr(gui, "_load_browser_login", lambda: _Backend())
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: SimpleNamespace(name="Edge", path="C:\\edge.exe"),
    )
    dialog._worker()

    items = _drain(dialog)
    assert [item[0] for item in items] == ["browser"]
    assert launched == []


def test_worker_closes_the_window_it_opened_when_starting_fails(monkeypatch) -> None:
    """浏览器启动失败时关闭已打开的窗口并报告原因。"""
    from types import SimpleNamespace

    dialog = _bare_login_dialog()
    stopped: list[bool] = []

    class _Browser:
        process = None
        census_note = "开窗前普查：探到 1 扇"
        attempt_notes = ["第 1 扇没成：端口没起来"]
        profile_note = ""
        browser_note = ""
        handoff_note = ""
        port = None

        def start(self) -> None:
            raise RuntimeError("端口文件没出现")

        def stop(self) -> None:
            stopped.append(True)

    class _Backend:
        @staticmethod
        def user_data_dir(_base):  # noqa: ANN001
            return "profile"

        @staticmethod
        def LoginBrowser(*args, **kwargs):  # noqa: ANN002, ANN003
            return _Browser()

    monkeypatch.setattr(gui, "_load_browser_login", lambda: _Backend())
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: SimpleNamespace(name="Edge", path="C:\\edge.exe"),
    )
    dialog._worker()

    items = _drain(dialog)
    kinds = [item[0] for item in items]
    assert stopped == [True]
    assert dialog._browser is None
    assert kinds.count("census") == 1  # 启动失败时仍需提供一次检查结果。
    notes = "".join(str(item[1]) for item in items if item[0] == "note")
    assert "第 1 扇没成" in notes
    errors = [item for item in items if item[0] == "error"]
    assert errors and "打开浏览器失败" in errors[0][1]
    assert "端口文件没出现" in errors[0][1]


def test_worker_closes_the_window_when_cancelled_mid_start(monkeypatch) -> None:
    """启动期间取消时用局部引用关闭窗口，跳过错误提示。"""
    from types import SimpleNamespace

    dialog = _bare_login_dialog()
    stopped: list[bool] = []

    class _Browser:
        process = None
        census_note = ""
        attempt_notes = []
        profile_note = ""
        browser_note = ""
        handoff_note = ""
        used_profile = ""
        port = None
        browser_ws_url = "ws://127.0.0.1:1/devtools/page/x"

        def start(self) -> None:
            dialog._stop.set()  # 模拟启动期间取消。

        def stop(self) -> None:
            stopped.append(True)

    class _Backend:
        @staticmethod
        def user_data_dir(_base):  # noqa: ANN001
            return "profile"

        @staticmethod
        def LoginBrowser(*args, **kwargs):  # noqa: ANN002, ANN003
            return _Browser()

    monkeypatch.setattr(gui, "_load_browser_login", lambda: _Backend())
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: SimpleNamespace(name="Edge", path="C:\\edge.exe"),
    )
    dialog._worker()

    items = _drain(dialog)
    assert stopped == [True]
    assert dialog._browser is None
    assert all(item[0] != "error" for item in items)

# 导出和监控的启动条件


def test_start_offers_to_log_in_instead_of_blocking_export(app: gui.App, monkeypatch) -> None:
    """可选择现在登录或继续导出公开串，实际能读取的页数以抓取结果为准。"""
    asked: list[tuple] = []
    opened: list[bool] = []
    monkeypatch.setattr(
        gui.messagebox, "askyesno", lambda *a, **k: asked.append(a) or True
    )
    monkeypatch.setattr(app, "open_login", lambda: opened.append(True))
    app.settings.userhash = ""

    app.start(["50000001"])

    assert asked and asked[0][0] == "还没登录"
    assert "公开串" in asked[0][1] and "可能受限" in asked[0][1] and "前 100 页" not in asked[0][1]
    assert opened == [True]


def test_start_exports_anyway_when_the_user_declines_to_log_in(
    app: gui.App, monkeypatch
) -> None:
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: False)
    warned: list[tuple] = []
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warned.append(a))
    monkeypatch.setattr(
        app, "open_login", lambda: pytest.fail("选了「否」就不该再开登录窗")
    )
    prepared = []
    monkeypatch.setattr(app, "prepare_export_dir", lambda: prepared.append(True))
    app.settings.userhash = ""

    app.start(["50000001"])

    log = app.log_text.get("1.0", "end")
    assert "未登录" in log and "可能受限" in log and "前 100 页" not in log
    assert prepared == [True] and not warned


def test_start_asks_for_at_least_one_url(app: gui.App, monkeypatch) -> None:
    app.settings.userhash = "x" * 40
    monkeypatch.setattr(app, "_collect_urls", lambda: [])
    warned: list[tuple] = []
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warned.append(a))

    app.start()

    assert warned == [("提示", "请至少输入一个串网址或串号。")]


def test_start_explains_when_the_until_cut_hides_everything(app: gui.App, monkeypatch) -> None:
    """所有串号都超过截止串号时，指出筛选结果为空的原因。"""
    app.settings.userhash = "x" * 40
    monkeypatch.setattr(app, "_collect_urls", lambda: ["12345678"])
    monkeypatch.setattr(app, "until_thread_id", lambda: 1234567)
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui.messagebox, "showwarning", lambda title, body, **k: warned.append((title, body))
    )

    app.start()

    assert warned and warned[0][0] == "没有要导出的串"
    assert "所有串号均大于截止串号" in warned[0][1]
    assert app._exporting is False


def test_start_stops_when_the_export_directory_cannot_be_prepared(
    app: gui.App, monkeypatch
) -> None:
    app.settings.userhash = "x" * 40
    monkeypatch.setattr(app, "_collect_urls", lambda: ["50000001"])
    monkeypatch.setattr(app, "until_thread_id", lambda: None)
    monkeypatch.setattr(app, "prepare_export_dir", lambda: None)

    app.start()

    assert app._exporting is False, "目录都没准备好就不该把导出标记成进行中"


def test_start_watching_returns_early_when_it_is_already_running(
    app: gui.App, tmp_path
) -> None:
    app._watching = True
    app.watch_targets = [gui.WatchTarget("50000001")]
    app.output_var.set(str(tmp_path))

    app.start_watching(30)

    assert app._watching is True


def test_start_watching_says_when_notifications_are_unavailable(
    app: gui.App, tmp_path, monkeypatch
) -> None:
    """系统通知不可用时提示用户。"""
    app.watch_targets = [gui.WatchTarget("50000001")]
    app.output_var.set(str(tmp_path))
    app.notify_var.set(True)

    class _DeadNotifier:
        def __init__(self, min_interval: float = 0.0) -> None:
            self.min_interval = min_interval

        def available(self) -> bool:
            return False

    monkeypatch.setattr(gui, "Notifier", _DeadNotifier)
    monkeypatch.setattr(gui, "watch_forever", lambda *a, **k: None)

    app.start_watching(30)
    _drain_watch(app)

    assert "提示：桌面通知不可用" in app.log_text.get("1.0", "end-1c")


def test_start_watching_reports_a_loop_failure(app: gui.App, tmp_path, monkeypatch) -> None:
    """监控循环异常退出时将原因写入日志。"""
    app.watch_targets = [gui.WatchTarget("50000001")]
    app.output_var.set(str(tmp_path))

    def boom(*args, **kwargs):
        raise RuntimeError("炸了")

    monkeypatch.setattr(gui, "watch_forever", boom)

    app.start_watching(30)
    _drain_watch(app)

    assert "监控出错：RuntimeError: 炸了" in app.log_text.get("1.0", "end-1c")

# 导出工作线程


class _Meta:
    def __init__(self, thread_id: int = 12345678, title: str = "测试串", po_hash: str = "") -> None:
        self.thread_id = thread_id
        self.title = title
        self.po_hash = po_hash


class _FetchResult:
    def __init__(
        self,
        *,
        thread_id: int = 12345678,
        posts: int = 3,
        reason: str = "全部楼层已抓完",
        retry_note: str = "",
        cache_warning: str = "",
    ) -> None:
        from tests import make_post

        self.meta = _Meta(thread_id)
        self.posts = [make_post(i + 1, f"正文{i}") for i in range(posts)]
        self.reason = reason
        self.retry_note = retry_note
        self.cache_warning = cache_warning


class _FakeFetcher:
    """模拟 CachedThreadFetcher，按预设顺序返回结果或抛出异常。"""

    def __init__(self, plan) -> None:
        self.plan = list(plan)
        self.calls: list[str] = []

    def fetch(self, url: str, max_pages: int = 0):
        self.calls.append(url)
        item = self.plan.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _FakeExporter:
    supports_merge = True

    def __init__(
        self, *, save_error: BaseException | None = None, many_error: BaseException | None = None
    ) -> None:
        self.save_error = save_error
        self.many_error = many_error
        self.saved: list[str] = []
        self.many: list[list] = []

    def save(self, thread, scope, output_dir, include_hashes=()):  # noqa: ANN001
        if self.save_error is not None:
            raise self.save_error
        self.saved.append(thread.title)
        return pathlib.Path(output_dir) / f"{thread.thread_id}.html"

    def save_many(self, threads, scope, output_dir, include_hashes=()):  # noqa: ANN001
        self.many.append(list(threads))
        if self.many_error is not None:
            raise self.many_error
        return pathlib.Path(output_dir) / "合并.html"


class _ImmediateThread:
    """模拟线程，调用 start 时在当前线程执行任务。"""

    def __init__(self, target=None, **kwargs) -> None:  # noqa: ANN001
        self._target = target

    def start(self) -> None:
        assert self._target is not None
        self._target()


class _AlreadyCancelled:
    """模拟任务启动前已设置的取消事件。"""

    def is_set(self) -> bool:
        return True

    def set(self) -> None:
        return None

    def wait(self, timeout: float | None = None) -> bool:
        return True


def _run_export(
    app: gui.App,
    monkeypatch: pytest.MonkeyPatch,
    plan: list,
    *,
    exporter: _FakeExporter | None = None,
    merge: bool = False,
    cancelled: bool = False,
    urls: list[str] | None = None,
) -> tuple[_FakeFetcher, _FakeExporter]:
    """同步运行导出任务，返回抓取器和导出器替身。"""
    fetcher = _FakeFetcher(plan)
    fake_exporter = exporter or _FakeExporter()
    monkeypatch.setattr(gui, "CachedThreadFetcher", lambda *a, **k: fetcher)
    monkeypatch.setattr(gui, "create_exporter", lambda *a, **k: fake_exporter)
    monkeypatch.setattr(gui.threading, "Thread", _ImmediateThread)
    if cancelled:
        monkeypatch.setattr(gui.threading, "Event", _AlreadyCancelled)
    monkeypatch.setattr(gui.App, "_poll_export", lambda self: None)
    app.settings.userhash = "TESTHASH"
    app.settings.merge_export = merge
    app.start(urls or ["https://www.nmbxd1.com/t/12345678"])
    app._exporting = False  # noqa: SLF001 —— 别让 fixture 收尾时以为还在导
    return fetcher, fake_exporter


def _drained(app: gui.App) -> tuple[list[str], list[object]]:
    """读完导出队列，分别返回日志和 done 消息的内容。"""
    logs: list[str] = []
    done: list[object] = []
    while not app._export_queue.empty():  # noqa: SLF001
        kind, payload = app._export_queue.get_nowait()  # noqa: SLF001
        if kind == "log":
            logs.append(str(payload))
        elif kind == "done":
            done.append(payload)
    return logs, done


def test_export_worker_logs_incomplete_and_cache_warnings(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """页数上限和缓存警告均写入日志，只有页数上限计入不完整列表。"""
    _run_export(
        app,
        monkeypatch,
        [_FetchResult(retry_note="撞上页数上限（5 页）", cache_warning="缓存目录写不进去")],
    )

    logs, done = _drained(app)
    text = "\n".join(logs)
    assert "注意：撞上页数上限（5 页）" in text
    assert "提示：缓存目录写不进去" in text

    assert done, "worker 必须发一条 done"
    succeeded, total, failed, _elapsed, incomplete, cancelled = done[-1]
    assert (succeeded, total, failed, cancelled) == (1, 1, [], False)
    assert incomplete == ["12345678：撞上页数上限（5 页）"]


def test_export_worker_stops_before_the_first_thread_when_cancelled(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动前已取消时跳过抓取，在 done 消息中标记取消。"""
    fetcher, _exporter = _run_export(app, monkeypatch, [_FetchResult()], cancelled=True)

    assert fetcher.calls == []
    _logs, done = _drained(app)
    assert done and done[-1][5] is True


def test_export_worker_counts_a_cancel_raised_by_the_fetcher_as_cancelled(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """抓取器抛出 ExportCancelled 时终止后续任务，当前串按取消处理。"""
    from xdao.cancel import ExportCancelled

    fetcher, _exporter = _run_export(
        app,
        monkeypatch,
        [_FetchResult(), ExportCancelled("用户点了取消")],
        urls=["https://www.nmbxd1.com/t/12345678", "https://www.nmbxd1.com/t/50577215"],
    )

    assert len(fetcher.calls) == 2, "第一个串抓成功、第二个在抓取时抛取消"
    logs, done = _drained(app)
    assert "已取消，当前串未完成导出" in "\n".join(logs)
    assert done[-1][5] is True


def test_export_worker_separates_xdao_errors_from_unexpected_ones(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保存失败时，日志区分 XdaoError 和未预期异常。"""
    from xdao.client import XdaoError

    _run_export(
        app,
        monkeypatch,
        [_FetchResult()],
        exporter=_FakeExporter(save_error=XdaoError("站点说没有这个串")),
    )
    logs, done = _drained(app)
    assert "失败：站点说没有这个串" in "\n".join(logs)
    assert done[-1][2] == ["https://www.nmbxd1.com/t/12345678"]

    _run_export(
        app,
        monkeypatch,
        [_FetchResult()],
        exporter=_FakeExporter(save_error=RuntimeError("磁盘满了")),
    )
    logs, _done = _drained(app)
    text = "\n".join(logs)
    assert "失败：" in text and "磁盘满了" in text


def test_export_worker_reports_a_failed_merge(app: gui.App, monkeypatch: pytest.MonkeyPatch) -> None:
    """合并写入失败时记录合并错误。"""
    from xdao.client import XdaoError

    exporter = _FakeExporter(many_error=XdaoError("目标文件被占用"))
    _fetcher, fake = _run_export(app, monkeypatch, [_FetchResult()], exporter=exporter, merge=True)

    assert len(fake.many) == 1 and len(fake.many[0]) == 1
    logs, done = _drained(app)
    assert done[-1][:3] == (0, 1, ["https://www.nmbxd1.com/t/12345678"])
    text = "\n".join(logs)
    assert "已加入合并队列" in text
    assert "合并失败：目标文件被占用" in text


def test_export_worker_marks_a_cancelled_merge(app: gui.App, monkeypatch: pytest.MonkeyPatch) -> None:
    """取消合并保存时，日志提示未生成文件，done 消息标记取消。"""
    from xdao.cancel import ExportCancelled

    exporter = _FakeExporter(many_error=ExportCancelled("取消"))
    _run_export(app, monkeypatch, [_FetchResult()], exporter=exporter, merge=True)

    logs, done = _drained(app)
    assert "已取消，未生成合并文件" in "\n".join(logs)
    assert done[-1][:3] == (0, 1, [])
    assert done[-1][5] is True


def test_cancel_during_fetch_does_not_save_a_partial_merge(app, monkeypatch):
    from xdao.cancel import ExportCancelled

    urls = ["https://www.nmbxd1.com/t/12345678", "https://www.nmbxd1.com/t/50577215"]
    _, fake = _run_export(app, monkeypatch, [_FetchResult(retry_note="缺页"), ExportCancelled()],
                          urls=urls, merge=True)
    logs, done = _drained(app)
    assert not fake.many and not any("缺页/缺图的清单" in line for line in logs)
    assert done[-1][:3] == (0, 2, []) and done[-1][4:] == ([], True)


def test_merge_io_error_keeps_retry_order_and_drops_unwritten_notes(app, monkeypatch):
    urls = ["https://www.nmbxd1.com/t/12345678", "https://www.nmbxd1.com/t/50577215"]
    exporter = _FakeExporter(many_error=OSError("磁盘满了"))
    _run_export(app, monkeypatch, [_FetchResult(retry_note="缺页"), OSError("抓取失败")],
                exporter=exporter, urls=urls, merge=True)
    logs, done = _drained(app)
    assert done[-1][:3] == (0, 2, urls) and done[-1][4:] == ([], False)
    assert any("合并失败" in line and "磁盘满了" in line for line in logs)
    assert not any("缺页/缺图的清单" in line for line in logs)


def test_clear_log_empties_the_read_only_box(app: gui.App) -> None:
    """Tk 会忽略只读框的删除操作，清空后应恢复只读状态。"""
    app.log("第一行")
    assert app.log_text.get("1.0", "end").strip()

    app.clear_log()

    assert app.log_text.get("1.0", "end").strip() == ""
    assert str(app.log_text.cget("state")) == "disabled"


def test_open_selftest_raises_the_existing_window(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自检窗口已打开时，将已有窗口置顶并聚焦。"""
    calls: list[str] = []

    class _Dialog:
        def winfo_exists(self) -> bool:
            return True

        def lift(self) -> None:
            calls.append("lift")

        def focus_set(self) -> None:
            calls.append("focus")

    app._selftest_dialog = _Dialog()  # noqa: SLF001
    app.open_selftest()

    assert calls == ["lift", "focus"]


def test_setup_style_applies_theme_and_fonts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(gui, "apply_theme", lambda root: calls.append("theme") or "style")
    monkeypatch.setattr(gui, "refresh_fonts", lambda root: calls.append("fonts"))

    assert gui.setup_style(object()) == "style"  # type: ignore[arg-type]
    assert calls == ["theme", "fonts"]


def test_paste_dialog_has_a_right_click_menu(app: gui.App) -> None:
    """检查右键菜单绑定，避免实际弹出菜单。"""
    dialog = gui.PasteCookieDialog(app.root)
    try:
        assert dialog.text.bind("<Button-3>"), "右键要绑上菜单"
    finally:
        dialog.destroy()


def test_jar_dump_is_skipped_when_the_backend_lacks_it() -> None:
    """后端缺少摘要接口时跳过写入。"""
    assert gui.BrowserLoginDialog._write_jar_dump(object(), object(), object(), "S", "") is None


def test_jar_dump_survives_a_broken_backend() -> None:
    """后端无法列出地址或生成摘要时返回 None。"""

    class _Backend:
        def jar_dump(self, session, **kwargs):  # noqa: ANN001, ANN003
            raise OSError("读不到饼干")

        def write_jar_dump(self, data, *, stamp):  # noqa: ANN001, ANN003
            return "path"

        def cookie_urls_for(self, session):  # noqa: ANN001
            raise OSError("列不出地址")

    assert gui.BrowserLoginDialog._write_jar_dump(_Backend(), object(), object(), "S", "") is None


def test_jar_dump_falls_back_when_profile_path_is_rejected() -> None:
    """旧后端拒绝 profile_path 参数时，去掉该参数重试。"""
    seen: list[dict] = []

    class _Backend:
        def jar_dump(self, session, **kwargs):  # noqa: ANN001, ANN003
            seen.append(kwargs)
            if "profile_path" in kwargs:
                raise TypeError("unexpected keyword argument")
            return {"ok": True}

        def write_jar_dump(self, data, *, stamp):  # noqa: ANN001, ANN003
            return f"dump-{stamp}.json"

        def cookie_urls_for(self, session):  # noqa: ANN001
            return ["https://www.nmbxd1.com/"]

    dumped = gui.BrowserLoginDialog._write_jar_dump(_Backend(), object(), object(), "S", "C:/p")
    assert dumped == "dump-S.json"
    assert "profile_path" in seen[0] and "profile_path" not in seen[1]


def test_try_leaf_cookie_reports_a_backend_failure() -> None:
    class _Backend:
        def fetch_leaf_cookie(self, session, **kwargs):  # noqa: ANN001, ANN003
            raise RuntimeError("端口断了")

    value, detail, navigated = gui.BrowserLoginDialog._try_leaf_cookie(
        _Backend(), object(), navigate=False, waiting_for_login=False
    )
    assert value is None and "端口断了" in detail and navigated is False


def test_try_leaf_cookie_rejects_a_value_of_the_wrong_shape() -> None:
    class _Result:
        value = "abc"
        detail = "在饼干页读到的"
        navigated = True

    class _Backend:
        def fetch_leaf_cookie(self, session, **kwargs):  # noqa: ANN001, ANN003
            return _Result()

        def looks_like_userhash(self, value: str) -> bool:
            return False

    value, detail, navigated = gui.BrowserLoginDialog._try_leaf_cookie(
        _Backend(), object(), navigate=True, waiting_for_login=False
    )
    assert value is None and "userhash 格式无效" in detail and navigated is True


def test_try_leaf_cookie_accepts_a_good_value() -> None:
    class _Result:
        value = "  GOODHASH  "
        detail = "拿到了"
        navigated = True

    class _Backend:
        def fetch_leaf_cookie(self, session, **kwargs):  # noqa: ANN001, ANN003
            return _Result()

        def looks_like_userhash(self, value: str) -> bool:
            return value.startswith("GOOD")

    value, detail, _navigated = gui.BrowserLoginDialog._try_leaf_cookie(
        _Backend(), object(), navigate=True, waiting_for_login=False
    )
    assert value == "GOODHASH" and detail == "拿到了"


def test_carry_browser_jar_gives_up_on_a_client_without_importer() -> None:
    """客户端缺少导入接口时跳过当前批次。"""
    dialog = object.__new__(gui.BrowserLoginDialog)
    dialog._session_jar_carried = False  # noqa: SLF001
    dialog.client = object()  # type: ignore[attr-defined]
    dialog._queue = []  # type: ignore[attr-defined]
    gui.BrowserLoginDialog._carry_browser_jar(dialog, object(), object())
    assert dialog._session_jar_carried is False  # noqa: SLF001
    assert dialog._queue == []  # type: ignore[attr-defined]


def test_carry_browser_jar_swallows_reader_and_importer_errors() -> None:
    class _Backend:
        def read_site_cookies(self, session):  # noqa: ANN001
            raise OSError("读不到")

    dialog = object.__new__(gui.BrowserLoginDialog)
    dialog._session_jar_carried = False  # noqa: SLF001
    dialog._queue = []  # type: ignore[attr-defined]
    dialog.client = type("C", (), {"import_cookies": lambda self, items: 3})()  # type: ignore[attr-defined]
    gui.BrowserLoginDialog._carry_browser_jar(dialog, _Backend(), object())
    assert dialog._session_jar_carried is False  # noqa: SLF001

    class _Backend2:
        def read_site_cookies(self, session):  # noqa: ANN001
            return [{"name": "PHPSESSID"}]

    def _boom(self, items):  # noqa: ANN001
        raise ValueError("坏了")

    dialog.client = type("C", (), {"import_cookies": _boom})()  # type: ignore[attr-defined]
    gui.BrowserLoginDialog._carry_browser_jar(dialog, _Backend2(), object())
    assert dialog._session_jar_carried is False  # noqa: SLF001


def test_manual_userhash_warns_when_the_client_rejects_it(
    app: gui.App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """客户端拒绝饼干时显示登录错误，并保留窗口。"""
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(gui, "ask_pasted_cookie", lambda parent: "USERHASH")
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda title, msg, **k: shown.append((title, msg))
    )
    dialog = gui.LoginDialog(app.root, app.client)
    try:
        def _boom(value: str):  # noqa: ANN001
            raise ValueError("这不像一块饼干")

        monkeypatch.setattr(dialog.client, "set_userhash", _boom)  # type: ignore[attr-defined]
        dialog._manual_userhash()  # noqa: SLF001
        assert shown and shown[0][0] == "饼干登录失败"
        assert "这不像一块饼干" in shown[0][1]
        assert dialog.winfo_exists()
    finally:
        dialog.destroy()

# 浏览器登录的连接与导航


def _login_backend(browser, *, session=None, stop_on_connect=False, stop_on_navigate=False,
                   navigate_error: Exception | None = None, connect_error: Exception | None = None):
    """为登录工作线程提供模拟浏览器后端。"""
    from types import SimpleNamespace

    class _Session:
        def __init__(self) -> None:
            self.retargeted = 0
            self.closed = 0

        def connect(self) -> None:
            if connect_error is not None:
                raise connect_error
            if stop_on_connect:
                browser.dialog._stop.set()

        def retarget(self) -> bool:
            self.retargeted += 1
            return True

        def current_url(self) -> str:
            return "https://www.nmbxd1.com/Member/User/Index/index.html"

        def close(self) -> None:
            self.closed += 1

    state = SimpleNamespace(session=session or _Session(), browsers=[], profiles=0)

    class _Backend:
        @staticmethod
        def user_data_dir(_base):  # noqa: ANN001
            state.profiles += 1
            return "profile"

        @staticmethod
        def LoginBrowser(*args, **kwargs):  # noqa: ANN002, ANN003
            state.browsers.append(browser)
            for name, fallback in (
                ("devtools_failure_hint", ""),
                ("census_note", ""),
                ("profile_note", ""),
                ("browser_note", ""),
                ("handoff_note", ""),
                ("attempt_notes", ()),
                ("used_profile", ""),
                ("port", None),
            ):
                if not hasattr(browser, name):
                    setattr(browser, name, fallback)
            return browser

        @staticmethod
        def _new_session(ws_url, failure_hint="", **kwargs):  # noqa: ANN001, ANN003
            return state.session

        @staticmethod
        def ensure_login_page(session):  # noqa: ANN001
            if navigate_error is not None:
                raise navigate_error
            if stop_on_navigate:
                browser.dialog._stop.set()

        @staticmethod
        def ensure_watch_banner(*args, **kwargs):  # noqa: ANN002, ANN003
            return None

    return _Backend(), state


def _login_browser(dialog, *, alive: bool = True):  # noqa: ANN001
    class _Process:
        def poll(self):  # noqa: ANN201
            return None if alive else 0

    class _Browser:
        process = _Process()
        census_note = ""
        attempt_notes = []
        profile_note = ""
        browser_note = ""
        handoff_note = ""
        used_profile = "C:/tmp/browser-profile"
        port = 61000
        browser_ws_url = "ws://127.0.0.1:61000/devtools/page/x"

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

    browser = _Browser()
    browser.dialog = dialog
    return browser


def test_worker_notes_a_failed_login_page_navigation(monkeypatch) -> None:
    """自动打开登录页失败时提示用户，保留登录流程。"""
    dialog = _bare_login_dialog()
    browser = _login_browser(dialog, alive=False)  # 首次轮询即报告窗口已关闭。
    backend, _state = _login_backend(browser, navigate_error=RuntimeError("Page.navigate 失败"))

    monkeypatch.setattr(gui, "_load_browser_login", lambda: backend)
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: __import__("types").SimpleNamespace(name="Edge", path="C:\\edge.exe"),
    )
    dialog._worker()

    items = _drain(dialog)
    notes = "".join(str(item[1]) for item in items if item[0] == "note")
    assert "打开登录页失败" in notes
    assert any(kind == "notice" and "登录页未能自动打开" in text for kind, text in items)
    assert "Page.navigate 失败" in notes
    kinds = [item[0] for item in items]
    assert "ready" in kinds, "导航失败不该掐掉整条登录流程"
    assert "browser_closed" in kinds


def test_worker_closes_the_window_when_cancel_lands_during_the_handshake(monkeypatch) -> None:
    """建立连接期间取消时，通过局部引用关闭窗口，跳过错误提示。"""
    dialog = _bare_login_dialog()
    stopped: list[bool] = []

    class _Browser:
        process = None
        census_note = ""
        attempt_notes = []
        profile_note = ""
        browser_note = ""
        handoff_note = ""
        used_profile = ""
        port = None
        browser_ws_url = "ws://127.0.0.1:1/devtools/page/x"

        def start(self) -> None:
            return None

        def stop(self) -> None:
            stopped.append(True)

    browser = _Browser()
    browser.dialog = dialog
    backend, _state = _login_backend(browser, stop_on_connect=True)

    monkeypatch.setattr(gui, "_load_browser_login", lambda: backend)
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: __import__("types").SimpleNamespace(name="Edge", path="C:\\edge.exe"),
    )
    dialog._worker()

    items = _drain(dialog)
    assert stopped == [True]
    assert dialog._browser is None
    assert all(item[0] != "error" for item in items), "取消时后台不该再报错"
    assert all(item[0] != "ready" for item in items)


def test_worker_reports_a_session_that_cannot_connect(monkeypatch) -> None:
    """会话连接失败时报告错误并关闭浏览器窗口。"""
    dialog = _bare_login_dialog()
    stopped: list[bool] = []

    class _Browser:
        process = None
        census_note = ""
        attempt_notes = []
        profile_note = ""
        browser_note = ""
        handoff_note = ""
        used_profile = ""
        port = None
        browser_ws_url = "ws://127.0.0.1:1/devtools/page/x"

        def start(self) -> None:
            return None

        def stop(self) -> None:
            stopped.append(True)

    browser = _Browser()
    browser.dialog = dialog
    backend, _state = _login_backend(browser, connect_error=OSError("调试端口没人接"))

    monkeypatch.setattr(gui, "_load_browser_login", lambda: backend)
    monkeypatch.setattr(
        gui,
        "_find_login_browser",
        lambda settings: __import__("types").SimpleNamespace(name="Edge", path="C:\\edge.exe"),
    )
    dialog._worker()

    items = _drain(dialog)
    errors = [str(item[1]) for item in items if item[0] == "error"]
    assert errors and "打开浏览器失败" in errors[0] and "调试端口没人接" in errors[0]
    assert stopped == [True]
    assert dialog._browser is None

# 登录状态的补充读取


def _cookie_backend(*, url_value="", merged=None, merged_error: Exception | None = None,
                    named=None):
    """为登录状态读取测试提供模拟后端和会话。"""
    class _Backend:
        @staticmethod
        def cookie_urls_for(session):  # noqa: ANN001
            return ["https://www.nmbxd1.com/"]

        @staticmethod
        def userhash_from_cookies(cookies):  # noqa: ANN001
            for item in cookies or []:
                if item.get("name") == "userhash":
                    return str(item.get("value") or "")
            return ""

        @staticmethod
        def read_site_cookies(session, urls):  # noqa: ANN001
            if merged_error is not None:
                raise merged_error
            return merged or []

        @staticmethod
        def named_userhash_entries(cookies):  # noqa: ANN001
            if named is not None:
                return named
            return [item for item in cookies or [] if item.get("name") == "userhash"]

    class _Session:
        @staticmethod
        def read_cookies(urls):  # noqa: ANN001
            if url_value:
                return [{"name": "userhash", "value": url_value, "domain": ".nmbxd1.com", "path": "/"}]
            return []

    return _Backend(), _Session()


def test_read_userhash_swallows_a_failed_whole_jar_read() -> None:
    """按地址查询无结果且补充读取失败时，返回空结果。"""
    backend, session = _cookie_backend(merged_error=OSError("罐读不出来"))

    assert gui.BrowserLoginDialog._read_userhash(backend, session) == (None, "")


def test_read_userhash_notes_a_hidden_cookie_without_where_it_was() -> None:
    """补充读取的条目缺少域名和路径时，提示中省略位置信息。"""
    merged = [{"name": "userhash", "value": "ABCDEF", "domain": "", "path": ""}]
    backend, session = _cookie_backend(merged=merged, named=[])

    value, note = gui.BrowserLoginDialog._read_userhash(backend, session)

    assert value == "ABCDEF"
    assert note == "已从站点饼干中补充读取 userhash。"


def test_read_userhash_prefers_the_address_read() -> None:
    """按地址查询成功时直接返回结果，附加说明为空。"""
    backend, session = _cookie_backend(url_value="FROMURL")

    assert gui.BrowserLoginDialog._read_userhash(backend, session) == ("FROMURL", "")



# 顶栏选项和启动检查


def test_theme_selector_ignores_a_missing_variable(app: gui.App) -> None:
    """界面构造期间，主题变量可能尚未初始化。"""
    app._theme_var = None
    app._on_theme_selected()


def test_theme_selector_does_nothing_when_the_theme_is_unchanged(app: gui.App, monkeypatch) -> None:
    """重复选择当前主题时跳过界面重建。"""
    calls: list[str] = []
    monkeypatch.setattr(app, "switch_theme", lambda name: calls.append(name))
    app._theme_var.set(app._theme_name)
    app._on_theme_selected()
    assert calls == []


def test_theme_selector_switches_when_a_different_palette_is_picked(app: gui.App, monkeypatch) -> None:
    names = [theme.palette(key).name for key in theme.PALETTES]
    other = next(name for name in names if name != app._theme_name)
    calls: list[str] = []
    monkeypatch.setattr(app, "switch_theme", lambda name: calls.append(name))
    app._theme_var.set(other)
    app._on_theme_selected()
    assert calls == [other]


def test_font_selector_ignores_a_missing_variable(app: gui.App) -> None:
    app._font_scale_var = None
    app._on_font_scale_selected()


def test_font_selector_does_nothing_when_the_step_is_unchanged(app: gui.App, monkeypatch) -> None:
    calls: list[float] = []
    monkeypatch.setattr(app, "switch_font_scale", lambda scale: calls.append(scale))
    app._font_scale_var.set(theme.font_scale_label())
    app._on_font_scale_selected()
    assert calls == []


def test_font_selector_switches_when_another_step_is_picked(app: gui.App, monkeypatch) -> None:
    label = next(
        text for text, _ in theme.FONT_SCALE_CHOICES if text != theme.font_scale_label()
    )
    calls: list[float] = []
    monkeypatch.setattr(app, "switch_font_scale", lambda scale: calls.append(scale))
    app._font_scale_var.set(label)
    app._on_font_scale_selected()
    assert calls == [theme.font_scale_for_label(label)]


def test_format_box_falls_back_to_html_when_the_text_is_unknown(app: gui.App) -> None:
    """下拉框的格式名称未知时回退到 HTML。"""
    app.format_box.set("不认识的格式")
    assert app.format_box.current() == -1
    assert app.current_format() == "html"


def test_image_mode_box_falls_back_to_embed_when_the_text_is_unknown(app: gui.App) -> None:
    app.image_mode_box.set("不认识的图片处理")
    assert app.image_mode_box.current() == -1
    assert app.current_image_mode() == "embed"


def test_export_dir_is_refused_when_the_field_is_empty(app: gui.App, monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: calls.append(a))
    app.output_var.set("   ")
    assert app.prepare_export_dir() is None
    assert calls and calls[0][0] == "提示"
    assert "请选择导出目录" in calls[0][1]


def test_delayed_update_ignores_destroyed_controls(app: gui.App, monkeypatch) -> None:
    def fail_thread(*args, **kwargs):
        pytest.fail("窗口已经拆除，不能再启动更新线程")

    monkeypatch.setattr(gui.threading, "Thread", fail_thread)
    app._update_button.destroy()
    app.check_update(silent=True)
    assert not app._checking_update

    # 销毁前已经启动的检查也不应再刷新原来的日志控件。
    app._checking_update = True
    app._update_queue.put(object())
    app._poll_update()
    assert not app._checking_update
    assert not app._update_queue.empty()


def test_closing_stops_update_polling(app: gui.App, monkeypatch) -> None:
    app._checking_update = True
    app._closing = True
    monkeypatch.setattr(app.root, "after", lambda *args: pytest.fail("关闭后不应继续轮询"))
    app._poll_update()
    assert not app._checking_update
    app.check_update(silent=True)
    assert not app._checking_update


def test_check_update_does_nothing_while_one_is_already_running(app: gui.App) -> None:
    app._checking_update = True
    app.check_update()
    assert app._checking_update is True


def test_check_update_offers_the_download_page_when_a_newer_version_is_known(
    app: gui.App, monkeypatch
) -> None:
    class _Result:
        newer = True

        def line(self) -> str:
            return "有新版本"

    result = _Result()
    app._update_result = result
    offered: list[object] = []
    monkeypatch.setattr(app, "_offer_download", lambda item: offered.append(item))
    app.check_update()
    assert offered == [result]


def test_poll_update_does_nothing_without_a_queue(app: gui.App) -> None:
    app._update_queue = None
    app._poll_update()


def test_poll_update_waits_when_the_worker_has_not_finished(app: gui.App, monkeypatch) -> None:
    import queue as _queue

    app._update_queue = _queue.Queue()
    scheduled: list[tuple] = []
    monkeypatch.setattr(app.root, "after", lambda ms, fn=None, *a: scheduled.append((ms, fn)))
    app._poll_update()
    assert scheduled and scheduled[0][0] == 120


def test_update_done_writes_one_line_when_the_check_failed(app: gui.App) -> None:
    class _Result:
        newer = False
        ok = False
        from_cache = False

        def line(self) -> str:
            return "没查到新版本（可能是没网）"

    app._update_done(_Result())
    text = app.log_text.get("1.0", "end-1c")
    assert "没查到新版本" in text


# 登录对话框的提前返回和取消


def test_http_note_ignores_empty_text() -> None:
    """忽略空白结果，避免显示空标签。"""
    dialog = _bare_login_dialog()
    dialog._set_http_note("")


def test_start_does_nothing_after_the_dialog_began_closing() -> None:
    dialog = _bare_login_dialog()
    dialog._closing = True
    dialog._thread = None
    dialog.start()
    assert dialog._thread is None


@pytest.mark.parametrize("busy", [True, False], ids=["still_busy", "saved_during_join"])
def test_cancel_does_not_compete_with_worker_diagnostics(monkeypatch, busy) -> None:
    """等待超时或后台已写完摘要时，关闭窗口不再读取同一会话。"""
    dialog = _bare_login_dialog()
    dialog._browser = object()
    dialog._session = object()
    dialog._jar_dump_written = False
    dialog._stamp = dialog._jar_path = ""
    messages = []
    dialog._log = messages.append

    class Worker:
        joined = False

        def is_alive(self):
            return not self.joined or busy

        def join(self, timeout):
            assert dialog._stop.is_set()
            assert timeout == gui.BROWSER_CANCEL_DUMP_WAIT
            self.joined = True
            dialog._jar_dump_written = not busy

    dialog._thread = Worker()
    monkeypatch.setattr(gui, "_load_browser_login", lambda: pytest.fail("不应再次读取登录状态"))
    dialog._dump_jar_before_close()
    assert dialog._thread.joined
    assert dialog._jar_dump_written is (not busy)
    assert bool(messages) is busy


def test_restart_cleans_up_before_starting_again() -> None:
    dialog = _bare_login_dialog()
    calls: list[str] = []
    dialog._shutdown = lambda: calls.append("shutdown")  # type: ignore[method-assign]
    dialog.start = lambda: calls.append("start")  # type: ignore[method-assign]
    dialog._restart()
    assert calls == ["shutdown", "start"]


def _paste_ready_dialog(monkeypatch) -> gui.BrowserLoginDialog:
    dialog = _bare_login_dialog()
    dialog.grab_release = lambda: None  # type: ignore[method-assign]
    dialog.grab_set = lambda: None  # type: ignore[method-assign]
    dialog.winfo_exists = lambda: True  # type: ignore[method-assign]
    return dialog


def test_manual_paste_returns_quietly_when_nothing_was_pasted(monkeypatch) -> None:
    dialog = _paste_ready_dialog(monkeypatch)
    monkeypatch.setattr(gui, "ask_pasted_cookie", lambda master: None)
    dialog._manual_userhash()


def test_manual_paste_reports_a_bad_cookie(monkeypatch) -> None:
    dialog = _paste_ready_dialog(monkeypatch)
    monkeypatch.setattr(gui, "ask_pasted_cookie", lambda master: "userhash=坏的")
    calls: list[tuple] = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: calls.append(a))

    class _Client:
        def import_userhash(self, text: str) -> str:
            raise ValueError("认不出这段饼干")

    dialog.client = _Client()  # type: ignore[assignment]
    dialog._manual_userhash()
    assert calls and calls[0][0] == "设置失败"
    assert "认不出这段饼干" in calls[0][1]


# 右键菜单、任务结束和升级轮询


def _quiet_menus(monkeypatch) -> list[tuple[int, int]]:
    """记录菜单调用，避免弹出菜单干扰后续用例。"""
    shown: list[tuple[int, int]] = []
    monkeypatch.setattr(tk.Menu, "tk_popup", lambda self, x, y, *a: shown.append((x, y)))
    monkeypatch.setattr(tk.Menu, "grab_release", lambda self: None)
    return shown


def test_log_text_has_a_right_click_menu(app: gui.App, monkeypatch) -> None:
    shown = _quiet_menus(monkeypatch)
    app.log_text.event_generate("<Button-3>", x=8, y=8)
    app.root.update()
    assert shown, "右键没有弹出菜单"


def test_paste_cookie_box_has_a_right_click_menu(root_window: tk.Tk, monkeypatch) -> None:
    shown = _quiet_menus(monkeypatch)
    dialog = gui.PasteCookieDialog(root_window)
    try:
        assert wait_visible(dialog.text), "粘贴框应先完成映射"
        dialog.text.event_generate("<Button-3>", x=8, y=8)
        root_window.update()
        assert shown, "右键没有弹出菜单"
    finally:
        dialog.destroy()
        root_window.update()


def test_image_mode_sync_returns_early_before_the_window_is_ready(app: gui.App) -> None:
    """界面构造期间可能先触发图片模式同步，此时滚动区尚未初始化。"""
    del app._scroll_needed
    app._sync_image_mode()


def test_settings_save_failure_is_reported_once(app: gui.App, monkeypatch) -> None:
    monkeypatch.setattr(app.settings, "save", lambda: False)
    app._settings_save_warned = False
    assert app.save_settings() is False
    app.save_settings()
    text = app.log_text.get("1.0", "end-1c")
    assert text.count("无法保存设置至") == 1


def test_settings_save_failure_is_repeated_when_it_is_loud(app: gui.App, monkeypatch) -> None:
    monkeypatch.setattr(app.settings, "save", lambda: False)
    app._settings_save_warned = True
    assert app.save_settings(loud=True) is False
    text = app.log_text.get("1.0", "end-1c")
    assert text.count("无法保存设置至") == 1


def test_upgrade_poll_does_nothing_without_a_queue(app: gui.App) -> None:
    app._upgrade_queue = None
    app._poll_upgrade()


def test_upgrade_progress_writes_notes_to_the_log(app: gui.App) -> None:
    assert app._upgrade_progress("note", "正在下载新版本") is True
    assert "正在下载新版本" in app.log_text.get("1.0", "end-1c")


def test_upgrade_progress_ignores_unknown_kinds(app: gui.App) -> None:
    assert app._upgrade_progress("没见过的类型", None) is True


def test_export_poll_finishes_when_the_worker_says_done(app: gui.App, monkeypatch) -> None:
    import queue as _queue

    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: None)
    app._export_queue = _queue.Queue()
    app._export_queue.put(("done", (1, 1, [], 3.0, [], False)))
    app._exporting = True
    app._poll_export()
    assert app._exporting is False
    assert "全部处理完毕：成功 1 / 1 个" in app.log_text.get("1.0", "end-1c")
    assert app._activity_metric.cget("text") == "100%"
    assert app._activity_pill._tone == "ok"
    assert app.progress_bar._tone == "ok"


def test_close_does_nothing_when_it_already_began_closing(app: gui.App, monkeypatch) -> None:
    scheduled: list[tuple] = []
    monkeypatch.setattr(app.root, "after", lambda ms, fn=None, *a: scheduled.append((ms, fn)))
    app._closing = True
    app.on_close()
    assert scheduled == []


def test_fit_log_height_gives_up_when_the_metrics_are_odd(app: gui.App, monkeypatch) -> None:
    monkeypatch.setattr(app.log_text.master, "winfo_height", lambda: "高")
    app._fit_log_height()


# 自检、登录和窗口清理


def test_dialog_colors_do_nothing_without_a_mapping(root_window: tk.Tk) -> None:
    """颜色映射为空时跳过对话框控件更新。"""
    gui._sync_dialog_colors(root_window, theme.PALETTE, theme.PALETTE)


def test_login_error_explains_a_missing_account() -> None:
    title, text = gui.describe_login_failure("账号不存在")
    assert title == "账号信息有误"
    assert "请确认邮箱地址" in text


def test_login_error_explains_an_empty_cookie_jar() -> None:
    title, text = gui.describe_login_failure("饼干列表是空的")
    assert title == "当前账号暂无饼干"
    assert "领取并应用一块饼干" in text


def test_captcha_refresh_is_ignored_while_one_is_loading(root_window: tk.Tk) -> None:
    dialog = _login_dialog(root_window)
    dialog._busy = True
    dialog._refresh_captcha()
    assert dialog._busy is True


def test_load_form_kicks_off_the_captcha_fetch(root_window: tk.Tk, monkeypatch) -> None:
    dialog = _login_dialog(root_window)
    calls: list[str] = []
    monkeypatch.setattr(dialog, "_refresh_captcha", lambda: calls.append("refresh"))
    dialog._load_form()
    assert calls == ["refresh"]


def test_browser_cookie_check_flags_a_stale_cookie_on_the_jump_page(monkeypatch) -> None:
    """即使 HTTP 状态码为 200，返回登录跳转页也应提示重新登录。"""

    class _Client:
        SITE = "https://www.nmbxd1.com"

        def __init__(self) -> None:
            self.userhash = ""

        def import_userhash(self, value: str) -> str:
            self.userhash = value
            return value

        def _request_following_jumps(self, url, timeout=15.0):  # noqa: ANN001
            return b"<html>login</html>", url

        def jump_page_url(self, text: str) -> str:
            return f"{self.SITE}/Member/User/Index/login.html"

    message = gui.verify_userhash_live(_Client(), "abc123")
    assert message == gui.BROWSER_STALE_COOKIE_MESSAGE


def test_selftest_browser_check_is_ignored_while_one_is_running(app: gui.App) -> None:
    dialog = object.__new__(gui.SelftestDialog)
    dialog._browser_busy = True
    dialog._run_browser_check()


def test_selftest_browser_poll_does_nothing_when_not_busy(app: gui.App) -> None:
    dialog = object.__new__(gui.SelftestDialog)
    dialog._browser_busy = False
    dialog._poll_browser_check()


def test_selftest_reports_when_every_browser_fails(app: gui.App) -> None:
    import queue as _queue
    from types import SimpleNamespace

    class _Report:
        ok = False

        def render(self) -> str:
            return "[失败] 浏览器均未通过测试"

        def first_ok(self):
            return None

    dialog = object.__new__(gui.SelftestDialog)
    dialog.app = app
    dialog._browser_busy = True
    dialog._browser_queue = _queue.Queue()
    dialog._browser_queue.put(("report", _Report()))
    dialog.browser_button = _StateStub()
    dialog.status_var = tk.StringVar(master=app.root)
    lines: list[str] = []
    dialog._append = lines.append
    dialog.text = SimpleNamespace(see=lambda *a: None)

    dialog._poll_browser_check()

    assert dialog._browser_busy is False
    assert lines and "[失败]" in lines[0]
    assert "没有浏览器通过测试" in app.log_text.get("1.0", "end-1c")


def test_selftest_copy_does_nothing_when_the_text_is_empty(app: gui.App) -> None:
    from types import SimpleNamespace

    dialog = object.__new__(gui.SelftestDialog)
    dialog.app = app
    dialog.status_var = tk.StringVar(master=app.root)
    dialog.text = SimpleNamespace(get=lambda *a: "   ")

    def boom() -> None:  # pragma: no cover - 不该走到
        raise AssertionError("空文本不该碰剪贴板")

    dialog.clipboard_clear = boom
    dialog._copy()
    assert dialog.status_var.get() == ""


def test_cleanup_old_backups_swallows_errors(app: gui.App, monkeypatch) -> None:
    from xdao import updater

    def boom() -> None:
        raise OSError("删不掉")

    monkeypatch.setattr(updater, "cleanup_backups", boom)
    app._cleanup_old_backups()


def test_staging_cleanup_swallows_errors(app: gui.App, monkeypatch) -> None:
    from xdao import updater

    def boom() -> None:
        raise OSError("删不掉")

    monkeypatch.setattr(updater, "cleanup_staging_leftovers_at_startup", boom)
    app._cleanup_staging_leftovers()


def test_upgrade_poll_stops_at_the_finish_event(app: gui.App, monkeypatch) -> None:
    import queue as _queue

    finished: list[tuple] = []
    monkeypatch.setattr(
        app, "_upgrade_finish", lambda ok, message, action: finished.append((ok, message, action))
    )
    app._upgrade_queue = _queue.Queue()
    app._upgrade_queue.put(("finish", (True, "换好了", "exit")))
    app._poll_upgrade()
    assert finished == [(True, "换好了", "exit")]


def test_watch_check_points_the_client_at_the_image_cache(app: gui.App, monkeypatch, tmp_path) -> None:
    """启用本地缓存后，单次监控检查使用当前缓存目录下的图片子目录。"""
    from types import SimpleNamespace

    app.watch_targets = [gui.WatchTarget("50000001", format_key="html")]
    result = SimpleNamespace(
        target=app.watch_targets[0],
        error="",
        exported=None,
        reason="无更新",
        first_run=False,
        new_posts=0,
    )
    monkeypatch.setattr(gui, "check_once", lambda *a, **k: result)
    app.output_var.set(str(tmp_path))
    app.use_cache_var.set(True)
    app.check_watch_once()
    assert app.client.image_cache_dir is not None
    assert app.client.image_cache_dir.parent == app.current_cache_dir()

def test_image_mode_options_hide_the_folder_mode_for_pdf_and_epub() -> None:
    """只有 HTML 和 Markdown 支持将图片保存到同名目录。"""
    for key in ("html", "markdown"):
        keys, labels = gui.image_mode_options(key)
        assert keys == ["embed", "url", "drop", "folder"]
        assert labels[-1] == "存到同名目录"
    for key in ("pdf", "epub", "txt"):
        keys, labels = gui.image_mode_options(key)
        assert keys == ["embed", "url", "drop"]
        assert "存到同名目录" not in labels


def test_the_image_box_hides_the_folder_mode_when_the_format_is_epub(app: gui.App) -> None:
    """从同名目录模式切换到 EPUB 后，移除该选项并恢复内嵌图片。"""
    app.format_box.current(app._format_keys.index("html"))
    app._sync_image_mode()
    app.image_mode_box.current(app._image_mode_keys.index("folder"))

    app.format_box.current(app._format_keys.index("epub"))
    app._sync_image_mode()

    assert list(app.image_mode_box.cget("values")) == ["内嵌图片", "仅保留链接", "丢弃图片"]
    assert app.current_image_mode() == "embed"
