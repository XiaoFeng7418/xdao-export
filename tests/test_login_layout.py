"""登录窗口的缩放、键盘与关闭时的回归检查，不读取配置或访问网络。"""

from __future__ import annotations

import gc
import tkinter as tk
import weakref
from tkinter import ttk
from types import SimpleNamespace

import pytest

from xdao import gui, theme
from xdao.settings import AppSettings

from .conftest import make_root


@pytest.fixture(params=[theme.LIGHT, theme.DARK], ids=["light", "dark"])
def large_root(request, monkeypatch):
    root = make_root()
    previous = theme.PALETTE, theme.font_scale()
    monkeypatch.setattr(gui.LoginDialog, "_load_form", lambda self: None)
    try:
        root.geometry("940x680+3000+3000")
        theme.set_font_scale(1.5)
        gui.apply_theme(root, request.param)
        gui.refresh_fonts(root)
        gui.refresh_colors()
        root.update()
        yield root
    finally:
        theme.set_palette(previous[0])
        theme.set_font_scale(previous[1])
        gui.refresh_colors()
        gui.refresh_fonts(root)
        root.destroy()


def _visible(dialog, widget):
    assert widget.winfo_ismapped()
    x = widget.winfo_rootx() - dialog.winfo_rootx()
    y = widget.winfo_rooty() - dialog.winfo_rooty()
    assert 0 <= x <= dialog.winfo_width() - widget.winfo_width()
    assert 0 <= y <= dialog.winfo_height() - widget.winfo_height()
    assert widget.winfo_height() >= widget.winfo_reqheight()
    if not isinstance(widget, (ttk.Entry, tk.Text)):
        assert widget.winfo_width() >= widget.winfo_reqwidth()


def test_login_renders_account_fields_and_distinct_actions(large_root, tmp_path):
    dialog = gui.LoginDialog(large_root, object(), AppSettings(_path=tmp_path / "config.json"))
    dialog.geometry("+3000+3000")
    large_root.update()
    assert dialog.winfo_width() <= 984
    assert dialog.winfo_height() <= 688
    widgets = list(gui.Card._walk(dialog))
    fields = [w for w in widgets if isinstance(w, ttk.Entry)]
    assert len(fields) == 3
    assert fields[1].cget("show")
    for field in fields:
        _visible(dialog, field)
        assert int(field.tk.call("font", "actual", field.cget("font"), "-size")) == gui.BODY_FONT[1]
    for widget in widgets:
        if isinstance(widget, (ttk.Button, ttk.Checkbutton)):
            _visible(dialog, widget)
    assert dialog.browser_button.winfo_rooty() < fields[0].winfo_rooty()
    assert dialog.remember_var.get()
    assert dialog.userhash is None


def test_login_fields_and_captcha_belong_to_the_dialog(monkeypatch, tmp_path):
    monkeypatch.setattr(gui.LoginDialog, "_load_form", lambda self: None)
    first = make_root()
    first.withdraw()
    try:
        root = make_root()
        root.withdraw()
        try:
            dialog = gui.LoginDialog(root, object(), AppSettings(_path=tmp_path / "config.json"))
            fields = [w for w in gui.Card._walk(dialog) if isinstance(w, ttk.Entry)]
            for entry, variable in zip(fields, [dialog.email_var, dialog.password_var, dialog.verify_var], strict=True):
                entry.insert(0, "sample")
                assert variable.get() == "sample"
            assert dialog.remember_var.get()
            image = b"P6\n1 1\n255\nabc"
            dialog._result_queue.put(("form", SimpleNamespace(captcha_bytes=image)))
            dialog._poll_form()
            assert dialog.captcha_button.cget("image")
            assert dialog.verify_var.get() == ""
        finally:
            root.destroy()
    finally:
        first.destroy()


def test_small_paste_window_keeps_input_and_actions_visible(large_root):
    dialog = gui.PasteCookieDialog(large_root)
    dialog.geometry("560x430+3000+3000")
    large_root.update()
    _visible(dialog, dialog.text)
    assert isinstance(dialog.text.tk_focusNext(), ttk.Button)
    assert isinstance(dialog.text.tk_focusPrev(), (ttk.Button, ttk.Scrollbar))
    for shortcut in ("<Tab>", "<Shift-Tab>", "<Control-Return>"):
        assert dialog.text.bind(shortcut)
    for widget in gui.Card._walk(dialog):
        if isinstance(widget, ttk.Button):
            _visible(dialog, widget)
    scroll = next(w for w in gui.Card._walk(dialog) if isinstance(w, ttk.Scrollbar))
    assert scroll.winfo_ismapped()
    steps = next(w for w in gui.Card._walk(dialog) if isinstance(w, tk.Label) and "F12" in w.cget("text"))
    steps.event_generate("<MouseWheel>", delta=-120)
    large_root.update()
    assert scroll.get()[0] > 0
    dialog.geometry("900x680+3000+3000")
    large_root.update()
    assert not scroll.winfo_ismapped()
    _visible(dialog, dialog.text)


@pytest.mark.parametrize("action", ["_refresh_captcha", "_do_login"])
def test_worker_does_not_keep_closed_login_window_alive(monkeypatch, action):
    """后台请求仍在排队时关闭窗口，最后一个 Tk 引用必须能留在主线程释放。"""
    workers = []

    def capture(*, target, daemon):
        return SimpleNamespace(start=lambda: workers.append(target))

    monkeypatch.setattr(gui, "threading", SimpleNamespace(Thread=capture))
    dialog = gui.LoginDialog.__new__(gui.LoginDialog)
    dialog.client = object()
    dialog._result_queue = object()
    dialog._busy = False
    dialog.captcha_button = dialog.login_button = SimpleNamespace(config=lambda **kw: None)
    dialog.email_var = dialog.password_var = dialog.verify_var = SimpleNamespace(get=lambda: "test")
    dialog.form = SimpleNamespace(hash_value="stub")
    dialog.update_idletasks = lambda: None
    dialog.after = lambda *args: None
    getattr(dialog, action)()
    assert len(workers) == 1
    ref = weakref.ref(dialog)
    del dialog
    gc.collect()
    assert ref() is None
