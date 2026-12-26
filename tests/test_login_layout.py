"""离线检查登录窗口的布局、键盘操作和关闭行为，配置仅用临时文件。"""

from __future__ import annotations

import gc
import tkinter as tk
import weakref
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xdao import gui, theme
from xdao.settings import AppSettings

from .conftest import make_root
from .test_settings import load_config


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


@pytest.fixture
def small_screen(large_root, monkeypatch):
    previous = theme.dpi_scale()
    previous_scaling = large_root.tk.call("tk", "scaling")
    monkeypatch.setattr(tk.Misc, "winfo_screenwidth", lambda self: 1280)
    monkeypatch.setattr(tk.Misc, "winfo_screenheight", lambda self: 720)
    try:
        large_root.tk.call("tk", "scaling", 1.5 * 96 / 72)
        theme.set_dpi_scale(1.5)
        gui.apply_theme(large_root, theme.PALETTE)
        gui.refresh_fonts(large_root)
        yield large_root
    finally:
        large_root.tk.call("tk", "scaling", previous_scaling)
        theme.set_dpi_scale(previous)


def test_high_dpi_login_keeps_footer_visible_and_scrolls_to_focus(small_screen, tmp_path):
    dialog = gui.LoginDialog(small_screen, object(), AppSettings(_path=tmp_path / "config.json"))
    dialog.geometry("+3000+3000")
    dialog.update()
    assert dialog.winfo_height() <= 640
    assert dialog.winfo_width() <= 1240
    widgets = list(gui.Card._walk(dialog))
    cancel = next(w for w in widgets if isinstance(w, ttk.Button) and w.cget("text") == "取消")
    remember = next(w for w in widgets if isinstance(w, ttk.Checkbutton))
    footer = [remember, dialog.paste_button, cancel]
    positions = [w.winfo_rooty() for w in footer]
    for widget in footer:
        _visible(dialog, widget)
    assert remember.winfo_rooty() + remember.winfo_height() <= min(positions[1:])
    assert dialog.remember_var.get()
    remember.invoke()
    assert remember.tk_focusNext() is dialog.paste_button
    dialog._result_queue.put(("form", SimpleNamespace(captcha_bytes=b"P6\n1 1\n255\nabc")))
    dialog._poll_form()
    dialog.update()
    assert dialog.login_button.tk_focusNext() is remember
    for target in (dialog.login_button, dialog.browser_button):
        target.event_generate("<FocusIn>")
        dialog.update()
        _visible(dialog, target)
        assert target.winfo_rooty() + target.winfo_height() <= min(positions)
        assert positions == [w.winfo_rooty() for w in footer]
        assert not dialog.remember_var.get()


@pytest.mark.parametrize("dpi", [1.5, 2.0])
def test_high_dpi_paste_actions_stay_reachable_after_shrinking(small_screen, dpi):
    small_screen.tk.call("tk", "scaling", dpi * 96 / 72)
    theme.set_dpi_scale(dpi)
    gui.apply_theme(small_screen, theme.PALETTE)
    gui.refresh_fonts(small_screen)
    dialog = gui.PasteCookieDialog(small_screen)
    dialog.geometry("+3000+3000")
    dialog.update()
    why = next(w for w in gui.Card._walk(dialog) if isinstance(w, tk.Label) and "登录凭据" in w.cget("text"))
    scroll = next(w for w in gui.Card._walk(dialog) if isinstance(w, ttk.Scrollbar))
    line_height = int(dialog.tk.call("font", "metrics", why.cget("font"), "-linespace"))
    for height in (490, 430):
        dialog.geometry(f"560x{height}")
        dialog.update()
        assert scroll.winfo_height() >= 2 * line_height
        _visible(dialog, dialog.text)
    assert why.cget("text").index("请勿分享") < why.cget("text").index("资料目录")
    why.event_generate("<MouseWheel>", delta=-120)
    dialog.update()
    assert scroll.get()[0] > 0
    buttons = [w for w in gui.Card._walk(dialog) if isinstance(w, ttk.Button)]
    for button in buttons:
        _visible(dialog, button)
    assert dialog.text.tk_focusNext() in buttons
    assert dialog.text.tk_focusPrev() in buttons
    dialog.geometry("980x640")
    dialog.update()
    heading = next(w for w in gui.Card._walk(dialog) if isinstance(w, ttk.Label) and "粘贴" in w.cget("text"))
    _visible(dialog, heading)


def test_narrow_login_wraps_browser_and_temporary_login_notices(small_screen, monkeypatch, tmp_path):
    monkeypatch.setattr(tk.Misc, "winfo_screenwidth", lambda self: 1024)
    small_screen.tk.call("tk", "scaling", 2 * 96 / 72)
    theme.set_dpi_scale(2)
    gui.apply_theme(small_screen, theme.PALETTE)
    gui.refresh_fonts(small_screen)
    settings = AppSettings(_path=tmp_path / "config.json", load_failed=True)
    dialog = gui.LoginDialog(small_screen, object(), settings)
    dialog.geometry("+3000+3000")
    dialog.update()
    assert dialog.winfo_width() <= 984
    assert dialog.winfo_height() <= 640
    remember = next(w for w in gui.Card._walk(dialog) if isinstance(w, ttk.Checkbutton))
    _visible(dialog, remember)
    assert remember.instate(["disabled"]) and not dialog.remember_var.get()
    for widget in gui.Card._walk(dialog):
        if isinstance(widget, ttk.Label):
            assert widget.winfo_width() >= widget.winfo_reqwidth(), widget.cget("text")
            if "读取失败" in widget.cget("text"):
                _visible(dialog, widget)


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
    remember = next(w for w in widgets if isinstance(w, ttk.Checkbutton))
    assert remember.instate(["!disabled"])
    assert dialog.remember_var.get()
    remember.invoke()
    assert not dialog.remember_var.get()
    assert dialog.userhash is None


@pytest.mark.parametrize("result", [None, "sample"], ids=["cancel", "success"])
def test_unreadable_config_only_allows_temporary_login(large_root, tmp_path, result):
    path = tmp_path / "config.json"
    path.write_bytes(b'{"broken":')
    dialog = gui.LoginDialog(large_root, object(), load_config(path))
    dialog.geometry("+3000+3000")
    large_root.update()
    widgets = list(gui.Card._walk(dialog))
    remember = next(w for w in widgets if isinstance(w, ttk.Checkbutton))
    assert remember.instate(["disabled"])
    remember.invoke()
    assert not dialog.remember_var.get()
    notice = next(w for w in widgets if isinstance(w, ttk.Label) and "读取失败" in w.cget("text"))
    assert "配置" in notice.cget("text") and "本次" in notice.cget("text")
    _visible(dialog, remember)
    _visible(dialog, notice)
    assert dialog.winfo_width() <= 984 and dialog.winfo_height() <= 688
    if result is None:
        next(w for w in widgets if isinstance(w, ttk.Button) and w.cget("text") == "取消").invoke()
    else:
        dialog._result_queue.put(("ok", result))
        dialog._poll_login()
    assert not dialog.winfo_exists() and dialog.userhash == result
    assert not dialog.remember_var.get()
    assert path.read_bytes() == b'{"broken":'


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


@pytest.fixture
def login_flow(monkeypatch, tmp_path):
    """使用隐藏控件、可手动推进的计时器和模拟请求，不依赖窗口焦点。"""
    workers, pending, returns = [], {}, {}
    client = Mock()
    client.fetch_login_form.return_value = SimpleNamespace(captcha_bytes=b"P6\n1 1\n255\nabc", hash_value="first")
    client.login.return_value = "sample"
    bind = ttk.Entry.bind

    def capture_return(entry, sequence, func, *args, **kwargs):
        if sequence == "<Return>":
            returns[str(entry.cget("textvariable"))] = func
        return bind(entry, sequence, func, *args, **kwargs)

    def schedule(self, delay, callback):
        token = object()
        pending[token] = callback
        return token

    def tick():
        assert len(pending) == 1
        pending.popitem()[1]()

    def finish():
        assert len(workers) == 1
        workers.pop()()
        tick()

    def capture(*, target, daemon):
        return SimpleNamespace(start=lambda: workers.append(target))

    monkeypatch.setattr(gui, "threading", SimpleNamespace(Thread=capture))
    monkeypatch.setattr(gui.messagebox, "showwarning", Mock())
    monkeypatch.setattr(gui.messagebox, "showerror", Mock())
    monkeypatch.setattr(ttk.Entry, "bind", capture_return)
    monkeypatch.setattr(gui.LoginDialog, "after", schedule)
    monkeypatch.setattr(gui.LoginDialog, "after_cancel", lambda self, token: pending.pop(token, None))
    root = make_root()
    root.withdraw()
    try:
        dialog = gui.LoginDialog(root, client, AppSettings(_path=tmp_path / "config.json"))
        dialog.email_var.set("example@example.invalid")
        dialog.password_var.set("example")
        yield SimpleNamespace(dialog=dialog, client=client, workers=workers, pending=pending,
                              enter=lambda: returns[str(dialog.verify_var)](None), tick=tick, finish=finish)
    finally:
        root.destroy()


@pytest.fixture(params=["construct", "start"])
def failed_thread(request):
    factory = Mock()
    where = factory if request.param == "construct" else factory.return_value.start
    where.side_effect = RuntimeError("cannot start thread")
    return factory


def test_captcha_thread_failure_allows_one_manual_retry(login_flow, failed_thread, monkeypatch):
    flow = login_flow
    dialog = flow.dialog
    with monkeypatch.context() as patch:
        patch.setattr(gui.threading, "Thread", failed_thread)
        flow.tick()
    assert not flow.pending and not flow.workers and not dialog._busy
    assert dialog._pending_poll is None and dialog.form is None
    assert dialog.captcha_button.instate(["!disabled"]) and dialog.login_button.instate(["disabled"])
    gui.messagebox.showerror.assert_called_once()
    dialog.captcha_button.invoke()
    dialog.captcha_button.invoke()
    flow.finish()
    assert dialog.login_button.instate(["!disabled"]) and not flow.pending
    flow.client.fetch_login_form.assert_called_once_with()


def test_login_thread_failure_preserves_form_for_one_manual_retry(login_flow, failed_thread, monkeypatch):
    flow = login_flow
    dialog = flow.dialog
    flow.tick()
    flow.finish()
    dialog.verify_var.set("test")
    with monkeypatch.context() as patch:
        patch.setattr(gui.threading, "Thread", failed_thread)
        flow.enter()
    assert not flow.pending and not flow.workers and not dialog._busy
    assert dialog._pending_poll is None and dialog.userhash is None
    for button in (dialog.captcha_button, dialog.login_button, dialog.browser_button, dialog.paste_button):
        assert button.instate(["!disabled"])
    assert dialog.login_button.cget("text") == "登录"
    gui.messagebox.showerror.assert_called_once()
    flow.client.login.assert_not_called()
    dialog.login_button.invoke()
    flow.enter()
    flow.finish()
    flow.client.fetch_login_form.assert_called_once_with()
    flow.client.login.assert_called_once_with("example@example.invalid", "example", "test", "first")
    assert dialog.userhash == "sample" and not dialog.winfo_exists() and not flow.pending


@pytest.mark.parametrize("early_start", [False, True], ids=["scheduled", "immediate"])
def test_browser_thread_failure_waits_for_manual_retry(failed_thread, monkeypatch, tmp_path, early_start):
    pending = {}

    def schedule(self, delay, callback):
        token = object()
        pending[token] = callback
        return token

    monkeypatch.setattr(gui, "threading", SimpleNamespace(Thread=failed_thread, Event=gui.threading.Event))
    monkeypatch.setattr(gui.BrowserLoginDialog, "after", schedule)
    monkeypatch.setattr(gui.BrowserLoginDialog, "after_cancel", lambda self, token: pending.pop(token, None))
    root = make_root()
    root.withdraw()
    try:
        dialog = gui.BrowserLoginDialog(root, object(), AppSettings(_path=tmp_path / "config.json"))
        if early_start:
            dialog.start()  # 提前启动时须取消预定的回调。
        else:
            pending.popitem()[1]()
        assert not pending and dialog._thread is None and dialog._ui_job is None
        assert dialog.failure and dialog.failure in dialog.status_var.get()
        assert dialog.retry_button.instate(["!disabled"]) and dialog.paste_button.instate(["!disabled"])
        thread = Mock()
        thread.is_alive.return_value = True
        gui.threading.Thread = Mock(return_value=thread)
        dialog.retry_button.invoke()
        dialog.retry_button.invoke()
        dialog.start()
        assert not dialog.failure and dialog.retry_button.instate(["disabled"])
        thread.start.assert_called_once_with()
        assert len(pending) == 1
        dialog._queue.put(("ready", "已打开测试窗口"))
        pending.popitem()[1]()
        assert dialog.status_var.get() == "已打开测试窗口"
        thread.is_alive.return_value = False
        dialog._on_cancel()
        assert not pending
    finally:
        root.destroy()


def test_refresh_and_return_cannot_start_overlapping_jobs(login_flow):
    flow = login_flow
    dialog = flow.dialog
    assert dialog.login_button.instate(["disabled"]) and dialog.captcha_button.instate(["disabled"])
    flow.tick()
    flow.finish()
    dialog.verify_var.set("old")
    dialog.captcha_button.invoke()
    assert dialog.form is None and not dialog.verify_var.get() and not dialog.captcha_button.cget("image")
    dialog.verify_var.set("outdated")
    flow.enter()
    dialog.login_button.invoke()
    dialog._do_login()
    flow.tick()  # 新图还没到，一次只留一条轮询。
    flow.client.fetch_login_form.return_value = SimpleNamespace(captcha_bytes=b"P6\n1 1\n255\nabc", hash_value="new")
    flow.finish()
    assert not dialog.verify_var.get()
    dialog.verify_var.set("fresh")
    flow.enter()
    assert dialog.login_button.instate(["disabled"]) and dialog.captcha_button.instate(["disabled"])
    assert dialog.browser_button.instate(["disabled"]) and dialog.paste_button.instate(["disabled"])
    flow.enter()
    dialog._do_login()
    dialog.captcha_button.invoke()
    flow.finish()
    flow.client.login.assert_called_once_with("example@example.invalid", "example", "fresh", "new")
    gui.messagebox.showwarning.assert_not_called()
    assert dialog.userhash == "sample" and not dialog.winfo_exists() and not flow.pending


@pytest.mark.parametrize("image", [None, b"invalid", b""], ids=["offline", "invalid", "empty"])
def test_failed_refresh_drops_old_image_and_allows_retry(login_flow, image):
    flow = login_flow
    dialog = flow.dialog
    flow.tick()
    flow.finish()
    old_form = flow.client.fetch_login_form.return_value
    if image is not None:
        flow.client.fetch_login_form.return_value = SimpleNamespace(captcha_bytes=image)
    else:
        flow.client.fetch_login_form.side_effect = OSError("offline")
    dialog.captcha_button.invoke()
    flow.finish()
    assert dialog.form is None and not dialog.captcha_button.cget("image")
    assert dialog.captcha_button.instate(["!disabled"]) and dialog.login_button.instate(["disabled"])
    flow.enter()
    assert not flow.workers and not flow.pending
    flow.client.fetch_login_form.side_effect = None
    flow.client.fetch_login_form.return_value = old_form
    dialog.captcha_button.invoke()
    flow.finish()
    assert dialog.form is old_form and dialog.login_button.instate(["!disabled"])


def test_failed_login_keeps_submit_disabled_until_next_captcha(login_flow):
    flow = login_flow
    dialog = flow.dialog
    flow.tick()
    flow.finish()
    dialog.verify_var.set("test")
    flow.client.login.side_effect = ValueError("验证码错了")
    dialog.login_button.invoke()
    flow.finish()
    gui.messagebox.showerror.assert_called_once()
    assert dialog.login_button.instate(["disabled"]) and dialog.form is None
    assert dialog.browser_button.instate(["!disabled"]) and dialog.paste_button.instate(["!disabled"])
    flow.enter()
    flow.finish()
    assert not dialog.verify_var.get() and dialog.login_button.instate(["!disabled"])


def test_closing_during_failure_message_does_not_refresh(login_flow):
    flow = login_flow
    dialog = flow.dialog
    flow.tick()
    flow.finish()
    dialog.verify_var.set("test")
    flow.client.login.side_effect = ValueError("登录失败")
    gui.messagebox.showerror.side_effect = lambda *args, **kwargs: dialog.destroy()
    flow.enter()
    flow.finish()
    assert not dialog.winfo_exists() and not flow.pending and not flow.workers


@pytest.mark.parametrize("phase", ["initial", "refresh", "submit"])
def test_cancel_drops_scheduled_login_callback_and_ignores_late_result(login_flow, phase):
    flow = login_flow
    dialog = flow.dialog
    if phase != "initial":
        flow.tick()
        flow.finish()
        if phase == "submit":
            dialog.verify_var.set("test")
            flow.enter()
        else:
            dialog.captcha_button.invoke()
        flow.tick()
    cancel = next(w for w in gui.Card._walk(dialog) if isinstance(w, ttk.Button) and w.cget("text") == "取消")
    cancel.invoke()
    assert not dialog.winfo_exists() and not flow.pending
    assert not dialog._busy and dialog._pending_poll is None
    if phase != "initial":
        flow.workers.pop()()
    assert dialog.userhash is None and not flow.pending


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
    dialog.browser_button = dialog.paste_button = SimpleNamespace(config=lambda **kw: None)
    dialog.email_var = dialog.password_var = dialog.verify_var = SimpleNamespace(get=lambda: "test", set=lambda x: None)
    dialog.form = SimpleNamespace(hash_value="stub")
    dialog.update_idletasks = lambda: None
    dialog.after = lambda *args: None
    getattr(dialog, action)()
    assert len(workers) == 1
    ref = weakref.ref(dialog)
    del dialog
    gc.collect()
    assert ref() is None
