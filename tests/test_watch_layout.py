"""用临时内存数据检查监控和饼干对话框的大字号、小屏布局。"""

from __future__ import annotations

import tkinter as tk
from tkinter import font, ttk
from types import SimpleNamespace

import pytest

from xdao import gui, theme

from .conftest import make_root


@pytest.fixture(params=[theme.LIGHT, theme.DARK], ids=["light", "dark"])
def app(request):
    root = make_root()
    previous = theme.PALETTE, theme.font_scale(), theme.dpi_scale()
    try:
        root.geometry("940x680+3000+3000")
        root.tk.call("tk", "scaling", 96 / 72)
        theme.set_dpi_scale(1.0)
        theme.set_font_scale(1.5)
        gui.apply_theme(root, request.param)
        gui.refresh_fonts(root)
        gui.refresh_colors()
        root.update()
        yield SimpleNamespace(
            root=root,
            settings=SimpleNamespace(watch_interval=300, verify_cached=False),
            _watching=False,
            watch_targets=[
                gui.WatchTarget("https://bog.ac/t/7001001", max_pages=245, include_hashes=["demo"]),
                gui.WatchTarget("8001002"),
            ],
        )
    finally:
        theme.set_palette(previous[0])
        theme.set_font_scale(previous[1])
        theme.set_dpi_scale(previous[2])
        gui.refresh_colors()
        gui.refresh_fonts(root)
        root.destroy()


def _minimum_size(dialog):
    width, height = dialog.minsize()
    assert width <= 984 and height <= 688
    dialog.geometry(f"{width}x{height}+3000+3000")
    dialog.update()
    return list(gui.Card._walk(dialog))


def _assert_visible(dialog, widget):
    assert widget.winfo_ismapped(), widget
    assert widget.winfo_width() >= widget.winfo_reqwidth()
    assert widget.winfo_height() >= widget.winfo_reqheight()
    assert widget.winfo_rootx() + widget.winfo_width() <= dialog.winfo_rootx() + dialog.winfo_width()
    assert widget.winfo_rooty() + widget.winfo_height() <= dialog.winfo_rooty() + dialog.winfo_height()


def test_watch_editor_keeps_save_and_cancel_visible(app):
    listing = gui.WatchDialog(app)
    editor = gui.WatchEditDialog(listing, app.watch_targets[0])
    widgets = _minimum_size(editor)
    buttons = [w for w in widgets if isinstance(w, ttk.Button)]
    assert {w.cget("text") for w in buttons} == {"保存", "取消"}
    for widget in buttons + [w for w in widgets if isinstance(w, ttk.Label)]:
        _assert_visible(editor, widget)
    for widget in (w for w in widgets if isinstance(w, ttk.Entry)):
        assert font.Font(root=editor, font=widget.cget("font")).actual("size") >= theme.scaled(theme.SIZE_SMALL)


def test_watch_list_shows_thread_and_page_cap_without_clipping(app):
    listing = gui.WatchDialog(app)
    widgets = _minimum_size(listing)
    tree = listing.tree
    item = tree.get_children()[0]
    assert tree.set(item, "thread") == "B岛 7001001"
    face = font.Font(root=listing, font=gui.BODY_FONT)
    for key in ("thread", "scope", "format", "state", "checked"):
        assert tree.column(key, "width") >= face.measure(tree.set(item, key)) + theme.gap(1)
    assert tree.set(item, "state") == "待检查"
    for widget in widgets:
        if isinstance(widget, (ttk.Button, ttk.Checkbutton, ttk.Entry)):
            _assert_visible(listing, widget)
    assert tree.winfo_height() >= theme.gap(22)
    horizontal = next(w for w in widgets if isinstance(w, ttk.Scrollbar) and str(w.cget("orient")) == "horizontal")
    if tree.xview()[1] < 1:
        assert horizontal.winfo_ismapped()
        tree.xview_moveto(1)
        listing.update()
        assert tree.xview()[0] > 0
    tree.selection_set(item)
    tree.focus(item)
    before = tree.xview()
    app.watch_targets[0].state = "无更新"
    listing._refresh()
    listing.update()
    assert tree.set(item, "state") == "无更新"
    assert tree.xview() == before
    assert tree.selection() == (item,) and tree.focus() == item


def test_watch_cache_toggle_keeps_the_verify_choice_and_releases_traces(app):
    app.settings.verify_cached = True
    app.settings.use_cache = True
    cache = app.use_cache_var = tk.BooleanVar(app.root, False)
    listing = gui.WatchDialog(app)
    widgets = _minimum_size(listing)
    verify, = [w for w in widgets if isinstance(w, ttk.Checkbutton)]
    assert verify.instate(["disabled", "selected"])
    assert verify.cget("text") == "缓存已关，每次重抓所选页"
    _assert_visible(listing, verify)
    verify.invoke()
    assert listing.verify_var.get()

    cache.set(True)
    listing.update()
    assert verify.instate(["!disabled", "selected"])
    assert verify.cget("text") == "校验缓存末页（可能多一次请求）"
    _assert_visible(listing, verify)
    verify.invoke()
    cache.set(False)
    assert verify.instate(["disabled", "!selected"])

    # 切换主题后主窗口会重建缓存开关。
    app.use_cache_var = tk.BooleanVar(app.root, True)
    listing._poll()
    assert not cache.trace_info()
    assert verify.instate(["!disabled", "!selected"])
    app.use_cache_var.set(False)
    assert verify.instate(["disabled", "!selected"])
    listing.destroy()
    assert not app.use_cache_var.trace_info()


def test_watch_check_now_uses_current_verify_choice_without_changing_interval(app):
    calls = []
    app.check_watch_once = lambda: calls.append(app.settings.verify_cached)
    listing = gui.WatchDialog(app)
    listing.interval_var.set("90")
    for choice in (True, False):
        listing.verify_var.set(choice)
        listing._check_now()
    assert calls == [True, False]
    assert app.settings.watch_interval == 300


def test_watch_selection_actions_and_empty_hint_follow_live_list(app, monkeypatch):
    targets = app.watch_targets
    app.watch_targets = []
    listing = gui.WatchDialog(app)
    _minimum_size(listing)
    tree = listing.tree
    assert listing._empty.winfo_ismapped() and not tree.winfo_ismapped()
    assert listing._edit_button.instate(["disabled"])
    assert listing._remove_button.instate(["disabled"])

    app.watch_targets = targets
    listing._refresh()
    listing.update()
    assert tree.winfo_ismapped() and not listing._empty.winfo_ismapped()
    tree.selection_set(tree.get_children()[0])
    listing.update()
    assert listing._edit_button.instate(["!disabled"])
    assert listing._remove_button.instate(["!disabled"])
    tree.selection_set(tree.get_children())
    listing.update()
    assert listing._edit_button.instate(["disabled"])
    assert listing._remove_button.instate(["!disabled"])
    monkeypatch.setattr(gui, "WatchEditDialog", lambda *args: pytest.fail("不应编辑多选中的第一条"))
    listing._edit_selected()

    app.watch_targets = []
    listing._refresh()
    listing.update()
    assert listing._empty.winfo_ismapped() and not tree.winfo_ismapped()
    assert listing._remove_button.instate(["disabled"])
    pending = listing._pending_poll
    listing.destroy()
    assert pending not in app.root.tk.call("after", "info")


def test_cookie_picker_uses_the_dialog_root(monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda _self: None)
    first = make_root()
    first.withdraw()
    try:
        root = make_root()
        root.withdraw()
        try:
            target = tk.StringVar(root, "demo")
            picker = gui.CookiePicker(root, {"demo": 5}, "demo", target)
            picker.withdraw()
            widgets = list(gui.Card._walk(picker))
            choice, = [w for w in widgets if isinstance(w, tk.Checkbutton)]
            badge, = [w for w in widgets if isinstance(w, ttk.Label) and str(w["style"]) == "Badge.TLabel"]
            assert badge["text"] == "已选 1 / 1"
            choice.invoke()
            assert badge["text"] == "已选 0 / 1"
            picker._apply()
            assert target.get() == ""
        finally:
            root.destroy()
    finally:
        first.destroy()


def test_cookie_picker_scrolls_over_choices_and_follows_keyboard_focus(app, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda _self: None)
    target = tk.StringVar(app.root, "demo1")
    picker = gui.CookiePicker(app.root, {f"demo{i}": i for i in range(1, 42)}, "demo41", target)
    widgets = _minimum_size(picker)
    choices = [w for w in widgets if isinstance(w, tk.Checkbutton)]
    canvas = choices[0].master.master
    scroll = next(w for w in widgets if isinstance(w, ttk.Scrollbar))
    assert scroll.winfo_ismapped() and scroll.winfo_width() >= scroll.winfo_reqwidth()
    for widget in widgets:
        if isinstance(widget, (ttk.Label, ttk.Button)):
            _assert_visible(picker, widget)
    choices[0].event_generate("<MouseWheel>", delta=-120)
    picker.update()
    assert canvas.yview()[0] > 0
    choices[-1].event_generate("<FocusIn>")
    picker.update()
    bottom = choices[-1].winfo_rooty() + choices[-1].winfo_height()
    assert bottom <= canvas.winfo_rooty() + canvas.winfo_height()
    choices[-1].invoke()
    assert "0 / 41" in picker._count_var.get()
    picker._set_all(True)
    assert "41 / 41" in picker._count_var.get()
    assert target.get() == "demo1"
