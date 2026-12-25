"""经典版设置对话框的字号、滚动与可访问性。"""

from __future__ import annotations

import json
import tkinter as tk
from tkinter import ttk

import pytest

from xdao import gui, theme
from xdao.settings import AppSettings

from .conftest import make_root


@pytest.fixture(params=[theme.LIGHT, theme.DARK], ids=["light", "dark"])
def dialog(request, tmp_path):
    root = make_root()
    previous = theme.PALETTE, theme.font_scale()
    try:
        root.geometry("940x680+3000+3000")
        root.update()
        theme.set_font_scale(1.5)
        gui.apply_theme(root, request.param)
        gui.refresh_fonts(root)
        gui.refresh_colors()
        settings = AppSettings(_path=tmp_path / "settings.json")
        window = gui.SettingsDialog(root, settings)
        window.geometry("+3000+3000")
        root.update()
        yield window
    finally:
        theme.set_palette(previous[0])
        theme.set_font_scale(previous[1])
        gui.refresh_colors()
        gui.refresh_fonts(root)
        root.destroy()


def _widgets(parent, kind):
    return [widget for widget in gui.Card._walk(parent) if isinstance(widget, kind)]


def _tab(dialog, index):
    notebook, = _widgets(dialog, ttk.Notebook)
    notebook.select(index)
    dialog.update()
    return notebook.nametowidget(notebook.select())


@pytest.fixture
def cache_app(artifacts_dir):
    root = make_root()
    previous = theme.PALETTE, theme.font_scale()
    try:
        root.geometry("+3000+3000")
        settings = AppSettings(
            _path=artifacts_dir / "settings.json", output_dir=str(artifacts_dir),
            cache_dir=str(artifacts_dir / "cache"), use_cache=True,
        )
        yield gui.App(root, settings=settings, maintenance=False)
    finally:
        theme.set_palette(previous[0])
        theme.set_font_scale(previous[1])
        gui.refresh_colors()
        gui.refresh_fonts(root)
        root.destroy()


def test_cancel_settings_preserves_unsaved_cache_choice(cache_app, monkeypatch):
    app = cache_app
    app.use_cache_var.set(False)

    def cancel(dialog):
        assert not dialog.use_cache_var.get()
        dialog.use_cache_var.set(True)
        button, = [item for item in _widgets(dialog, ttk.Button) if item["text"] == "取消"]
        button.invoke()

    monkeypatch.setattr(app.root, "wait_window", cancel)
    app.open_settings()
    assert not app.use_cache_var.get()
    assert app.settings.use_cache
    assert not app.settings.config_path.exists()


@pytest.mark.parametrize("enabled", [True, False])
def test_saved_cache_setting_survives_export_preferences(cache_app, monkeypatch, enabled):
    app = cache_app
    app.use_cache_var.set(not enabled)

    def save(dialog):
        checkbox, = [item for item in _widgets(dialog, ttk.Checkbutton) if item["text"] == "启用本地缓存"]
        assert checkbox.instate(["selected"]) is not enabled
        checkbox.invoke()
        dialog._save()

    monkeypatch.setattr(app.root, "wait_window", save)
    app.open_settings()
    assert app.use_cache_var.get() is enabled
    app.persist_prefs()
    assert app.settings.use_cache is enabled
    assert json.loads(app.settings.config_path.read_text(encoding="utf-8"))["use_cache"] is enabled


def test_cache_setting_applies_to_current_window_if_save_fails(cache_app, monkeypatch):
    app = cache_app

    def save(dialog):
        dialog.use_cache_var.set(False)
        dialog._save()

    monkeypatch.setattr(app.settings, "save", lambda: False)
    monkeypatch.setattr(app.root, "wait_window", save)
    app.open_settings()
    assert not app.use_cache_var.get() and not app.settings.use_cache
    assert "本次更改仅在当前窗口有效" in app.log_text.get("1.0", "end-1c")


def test_settings_fields_use_the_dialog_root(tmp_path, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda _self: None)
    first = make_root()
    first.withdraw()
    try:
        root = make_root()
        root.withdraw()
        try:
            settings = AppSettings(_path=tmp_path / "settings.json")
            dialog = gui.SettingsDialog(root, settings)
            dialog.withdraw()
            option, = [
                item for item in _widgets(dialog, ttk.Checkbutton) if item["text"] == "启动时优先打开经典版"
            ]
            option.invoke()
            proxy, = [
                item for item in _widgets(dialog, ttk.Entry) if str(item["textvariable"]) == str(dialog.proxy_var)
            ]
            proxy.delete(0, "end")
            proxy.insert(0, "http://localhost:1234")
            dialog._save()
            assert settings.extra["prefer_classic"] is True
            assert settings.proxy == "http://localhost:1234"
        finally:
            root.destroy()
    finally:
        first.destroy()


def test_settings_dialog_saves_classic_preference_without_losing_other_options(dialog):
    root = dialog.master
    settings = dialog.settings
    settings.extra["desktop_follow_system"] = True
    for enabled in (True, False):
        dialog.geometry("624x400")
        _tab(dialog, 3)
        option, = [
            item for item in _widgets(dialog, ttk.Checkbutton) if item["text"] == "启动时优先打开经典版"
        ]
        assert option.winfo_ismapped()
        assert option.winfo_width() >= option.winfo_reqwidth()
        assert option.instate(["selected"]) is not enabled
        option.invoke()
        assert option.instate(["selected"]) is enabled
        assert settings.extra.get("prefer_classic", False) is not enabled
        dialog._save()
        assert dialog.saved
        data = json.loads(settings.config_path.read_text(encoding="utf-8"))
        assert data["extra"] == {"desktop_follow_system": True, "prefer_classic": enabled}
        if enabled:
            settings = AppSettings(_path=settings.config_path)
            settings._apply(data)
            dialog = gui.SettingsDialog(root, settings)
            dialog.geometry("+3000+3000")


def test_settings_dialog_scales_all_fields_and_wraps_hints(dialog):
    assert dialog.winfo_height() < 680
    assert all(dialog.resizable())
    for width in (660, 880):
        dialog.geometry(f"{width}x480")
        for index in range(4):
            page = _tab(dialog, index)
            for field in _widgets(page, ttk.Entry):
                assert int(field.tk.splitlist(field.cget("font"))[1]) >= theme.scaled(theme.SIZE_SMALL)
            for label in _widgets(page, (ttk.Label, ttk.Button, ttk.Checkbutton)):
                assert label.winfo_ismapped()
                assert label.winfo_width() + 1 >= label.winfo_reqwidth(), label.cget("text")
                assert label.winfo_rootx() + label.winfo_width() <= page.winfo_rootx() + page.winfo_width()
                if str(label.cget("style")) == "CardMuted.TLabel":
                    assert abs(int(label.cget("wraplength")) - label.winfo_width()) <= theme.gap(2)


def test_settings_dialog_scroll_and_focus_leave_footer_in_place(dialog):
    dialog.geometry("660x400")
    export = _tab(dialog, 2)
    canvas, = _widgets(export, tk.Canvas)
    assert canvas.yview()[1] < 1
    footer = [button for button in _widgets(dialog, ttk.Button) if button["text"] in ("保存设置", "取消")]
    assert len(footer) == 2
    positions = [button.winfo_rooty() for button in footer]
    for button in footer:
        assert button.winfo_ismapped()
        assert button.winfo_rooty() >= canvas.winfo_rooty() + canvas.winfo_height()
        assert button.winfo_rooty() + button.winfo_height() <= dialog.winfo_rooty() + dialog.winfo_height()

    size, = _widgets(export, ttk.Spinbox)
    original = dialog.export_font_var.get()
    size.event_generate("<MouseWheel>", delta=-120)
    dialog.update()
    assert dialog.export_font_var.get() == original
    assert canvas.yview()[0] > 0

    merge = _widgets(export, ttk.Checkbutton)[-1]
    merge.event_generate("<FocusIn>")
    dialog.update()
    assert canvas.winfo_rooty() <= merge.winfo_rooty()
    assert merge.winfo_rooty() + merge.winfo_height() <= canvas.winfo_rooty() + canvas.winfo_height()
    assert positions == [button.winfo_rooty() for button in footer]
    cache = _tab(dialog, 1)
    other, = _widgets(cache, tk.Canvas)
    assert other.yview() == (0.0, 1.0)
    _tab(dialog, 2)
    assert canvas.yview()[0] > 0
    assert not dialog.saved
