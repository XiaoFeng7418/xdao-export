"""经典版监控窗口的清单反馈、规则展示和间隔校验。"""

from __future__ import annotations

import tkinter as tk
from tkinter import font
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xdao import gui, theme

from .conftest import make_root


@pytest.fixture(params=[theme.LIGHT, theme.DARK], ids=["light", "dark"])
def dialog(request, monkeypatch):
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
        app = SimpleNamespace(
            root=root,
            settings=SimpleNamespace(watch_interval=float("inf"), verify_cached=False),
            _watching=False,
            persist_watch_targets=Mock(),
            refresh_watch_status=Mock(),
            watch_targets=[gui.WatchTarget("7001")],
            scope_var=tk.StringVar(root, "all"),
            current_format=lambda: "html",
            current_image_mode=lambda: "embed",
            parse_hashes=lambda: [],
            max_pages_limit=lambda: 0,
            until_thread_id=lambda: None,
            until_floor_var=tk.StringVar(root),
            until_post_id_var=tk.StringVar(root),
        )
        monkeypatch.setattr(gui.messagebox, "showinfo", Mock())
        window = gui.WatchDialog(app)
        width, height = window.minsize()
        window.geometry(f"{width}x{height}+3000+3000")
        window.update()
        yield window
    finally:
        theme.set_palette(previous[0])
        theme.set_font_scale(previous[1])
        theme.set_dpi_scale(previous[2])
        gui.refresh_colors()
        gui.refresh_fonts(root)
        root.destroy()


def test_add_reports_unrecognized_lines_without_showing_their_contents(dialog):
    dialog.app._collect_urls = lambda: ["7001", "7002", "7002", "private", "???"]
    dialog._add_from_input()
    dialog._poll()
    dialog.update()
    gui.messagebox.showinfo.assert_not_called()
    assert [item.thread_id for item in dialog.app.watch_targets] == [7001, 7002]
    note = dialog._list_note
    assert note.cget("text") == "已添加 1 项 · 未识别 2 项 · 重复 2 项"
    assert note.winfo_ismapped() and note.winfo_width() >= note.winfo_reqwidth()
    assert note.winfo_height() >= note.winfo_reqheight()
    assert dialog.tree.winfo_height() >= theme.gap(22)

    dialog._add_from_input()
    message = gui.messagebox.showinfo.call_args.args[1]
    assert note.cget("text") == "已添加 0 项 · 未识别 2 项 · 重复 3 项"
    assert "未识别 2 项" in message and "private" not in message
    dialog.app.persist_watch_targets.assert_called_once()


def test_add_distinguishes_cutoff_and_invalid_entries_when_saving_fails(dialog):
    dialog.app._collect_urls = lambda: ["7002", "???", "7003"]
    dialog.app.until_thread_id = lambda: 7002
    dialog.app.until_post_id_var.set("No.12345678")
    dialog.app.persist_watch_targets.return_value = False
    dialog._add_from_input()
    dialog._poll()
    dialog.update()
    message = gui.messagebox.showinfo.call_args.args[1]
    assert "未识别 1 项" in message and "跳过 1 项" in message and "当前窗口" in message
    assert "监控不使用截止楼层和截止回复号" in message
    note = dialog._list_note
    assert "当前窗口" in note.cget("text")
    assert note.winfo_height() >= note.winfo_reqheight()
    assert dialog.tree.winfo_height() >= theme.gap(22)
    dialog.app.persist_watch_targets.return_value = True
    dialog.app.start_watching = Mock()
    dialog._start()
    assert "当前窗口" not in note.cget("text")


def test_table_distinguishes_image_and_author_rules_at_minimum_width(dialog):
    authors = [f"author{i}" for i in range(50)]
    dialog.app.watch_targets = [
        gui.WatchTarget("7001", include_hashes=["first"]),
        gui.WatchTarget("7001", include_hashes=["first"], image_mode="folder"),
        gui.WatchTarget("7001", include_hashes=authors, image_mode="folder"),
    ]
    dialog._refresh()
    dialog.update()
    tree = dialog.tree
    first, second, third = tree.get_children()
    assert tree.set(first, "image") == "内嵌图片"
    assert tree.set(second, "image") == "存到同名目录"
    assert tree.set(second, "hashes") == "first"
    assert tree.set(third, "hashes") == ", ".join(authors)
    face = font.Font(root=dialog, font=gui.BODY_FONT)
    for key in ("image", "hashes"):
        assert tree.column(key, "width") >= face.measure(tree.set(third, key)) + theme.gap(1)
    tree.see(third)
    tree.xview_moveto(1)
    dialog.update()
    x, _, width, _ = tree.bbox(third, "hashes")
    assert 0 < x + width <= tree.winfo_width()
    tree.selection_set(third)
    dialog._remove_selected()
    dialog.update()
    assert tree.column("hashes", "width") < width
    assert tree.xview()[1] == 1.0
    dialog.app.watch_targets = [gui.WatchTarget("7001", format_key="txt")]
    dialog._refresh()
    dialog.update()
    assert "hashes" not in tree.cget("displaycolumns")
    assert "不适用" in tree.set(tree.get_children()[0], "image")


def test_normalized_interval_is_visible_before_start_and_readonly_while_running(dialog):
    assert dialog.interval_var.get() == "300"
    for raw, seconds in [("2", 15), ("半小时", 300), ("1e999", 300), ("31.25", 31.25), ("1e10", 31_536_000)]:
        def start(value, verify, seconds=seconds):
            assert value == seconds == dialog.app.settings.watch_interval
            assert dialog.interval_var.get() == str(seconds)
            dialog.app._watching = True

        dialog.app.start_watching = start
        dialog.interval_var.set(raw)
        dialog._start()
        dialog.update()
        assert dialog._interval_entry.instate(["readonly"])
        assert dialog._interval_entry.xview() == (0.0, 1.0)
        dialog.app._watching = False
        dialog._poll()
        assert dialog._interval_entry.instate(["!readonly"])


@pytest.mark.parametrize("value, seconds", [(float("inf"), 300), (45.0, 45), (45.5, 45.5)])
def test_controller_normalizes_before_starting_worker(tmp_path, monkeypatch, value, seconds):
    app = Mock(settings=gui.AppSettings(_path=tmp_path / "config.json"), watch_targets=[gui.WatchTarget("7001")])
    app._watching = False
    app._refuse_when_busy.return_value = False
    app.output_var.get.return_value = str(tmp_path)
    app.current_cache_dir.return_value = tmp_path
    app.notify_var.get.return_value = False
    loop = Mock()
    monkeypatch.setattr(gui, "watch_forever", loop)

    def thread(*, target, daemon):
        assert app.settings.watch_interval == seconds
        return SimpleNamespace(start=target)

    monkeypatch.setattr(gui.threading, "Thread", thread)
    gui.App.start_watching(app, value)
    assert loop.call_args.args[3] == seconds
    app.log.assert_called_once_with(f"监控已启动：每 {seconds} 秒检查 1 个串。")
