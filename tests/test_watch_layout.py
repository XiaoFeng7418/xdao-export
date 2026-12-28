"""检查经典版监控规则的保存和对话框的大字号、小屏布局。"""

from __future__ import annotations

import json
import tkinter as tk
from tkinter import font, ttk
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xdao import gui, theme

from .conftest import make_root


@pytest.fixture
def classic_app(tmp_path, monkeypatch):
    for name in ("resolve_fonts", "apply_theme", "refresh_fonts", "refresh_colors", "XdaoClient"):
        monkeypatch.setattr(gui, name, Mock())
    monkeypatch.setattr(theme, "set_font_scale", lambda scale: scale)
    monkeypatch.setattr(gui.App, "_scaled_window_size", lambda self, w, h: (w, h))
    for name in ("_build_ui", "refresh_cache_info", "log"):
        monkeypatch.setattr(gui.App, name, Mock())

    def open_app(records, *, load_failed=False):
        settings = gui.AppSettings(_path=tmp_path / "config.json", watch_targets=records, load_failed=load_failed)
        return gui.App(Mock(), settings=settings, maintenance=False)

    return open_app


def _stored_records(app):
    return json.loads(app.settings.config_path.read_text(encoding="utf-8"))["watch_targets"]


def test_classic_watch_skips_invalid_records_without_rewriting_or_logging_them(classic_app):
    records = [
        "private-invalid",
        {"thread_id": 7001001, "site": "bog", "hashes": "a，b", "extra": {"color": 1}},
        {"url_or_id": "7001002", "site": "private-site"},
        {"url_or_id": "7001003", "hashes": 123},
        {"url_or_id": "7001004", "max_pages": "old", "include_hashes": ["x"]},
    ]
    app = classic_app(records)
    first, last = app.watch_targets
    assert (first.resolved_site, first.thread_id, first.include_hashes) == ("bog", 7001001, ["a", "b"])
    assert last.max_pages == 0 and last.include_hashes == ["x"]
    logs = "\n".join(call.args[0] for call in app.log.call_args_list)
    assert "跳过 3 条无效监控" in logs and "private" not in logs

    first.state = "已检查"
    last.exports += 1
    assert app.persist_watch_targets()
    assert _stored_records(app) == records


def test_classic_watch_edits_and_removes_by_identity_preserving_other_fields(classic_app):
    first = {"url_or_id": "7001001", "include_hashes": ["x"], "tag": "first"}
    last = {**first, "tag": "last"}
    bad = {"url_or_id": "7001002", "site": "other"}
    app = classic_app([None, first, bad, last, 42])
    left, right = app.watch_targets
    assert left == right and left is not right
    right.max_pages = 245
    right.include_hashes.clear()
    added = gui.WatchTarget("7001003")
    app.watch_targets.append(added)
    assert app.persist_watch_targets()
    rows = _stored_records(app)
    assert rows[:3] == [None, first, bad]
    assert rows[3]["tag"] == "last" and rows[3]["max_pages"] == 245
    assert gui.watch_list.saved_target(rows[3]).include_hashes == []
    assert rows[4:] == [42, added.to_dict()]

    app.watch_targets = [right, added]
    assert app.persist_watch_targets()
    assert _stored_records(app) == [None, bad, rows[3], 42, added.to_dict()]
    app.watch_targets.clear()
    assert app.persist_watch_targets()
    assert _stored_records(app) == [None, bad, 42]


def test_classic_watch_save_failure_is_explicit_and_retry_keeps_one_copy(classic_app, monkeypatch):
    app = classic_app(["old"])
    added = gui.WatchTarget("7001003")
    app.watch_targets.append(added)
    with monkeypatch.context() as patch:
        patch.setattr(app.settings, "save", lambda: False)
        assert app.persist_watch_targets() is False
        assert "监控列表" in app.log.call_args.args[0] and "当前窗口" in app.log.call_args.args[0]
    added.max_pages = 7
    assert app.persist_watch_targets()
    assert _stored_records(app) == ["old", added.to_dict()]


def test_classic_unreadable_config_warns_at_startup_and_never_writes(classic_app, monkeypatch):
    app = classic_app([], load_failed=True)
    warning = app.log.call_args.args[0]
    assert all(word in warning for word in ("读取失败", "未覆盖", "备份", "修复", "重启"))
    save = Mock()
    monkeypatch.setattr(app.settings, "save", save)
    app.watch_targets.append(gui.WatchTarget("7001003"))
    assert app.persist_watch_targets() is False
    assert app.save_settings(loud=True) is False
    assert "读取失败" in app.log.call_args.args[0] and "权限" not in app.log.call_args.args[0]
    save.assert_not_called()


def test_classic_unreadable_config_explains_why_login_is_temporary(classic_app, monkeypatch):
    app = classic_app([], load_failed=True)
    app.status_var, app.status_pill = Mock(), Mock()
    dialog = Mock(userhash="private-value")
    dialog.remember_var.get.return_value = True
    monkeypatch.setattr(gui, "LoginDialog", Mock(return_value=dialog))
    warning = Mock()
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args: pytest.fail("不应弹出登录错误"))
    app.open_login()
    assert app._temporary_login and app.settings.userhash is None
    text = warning.call_args.args[1]
    assert "当前窗口" in text and "读取失败" in text and "权限" not in text and "private-value" not in text
    assert not app.settings.config_path.exists()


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
            until_floor_var=tk.StringVar(root), until_post_id_var=tk.StringVar(root),
            _watching=False,
            persist_watch_targets=Mock(),
            refresh_watch_status=Mock(),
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
    app.watch_targets[0].include_hashes = [f"author{i}" for i in range(50)]
    listing = gui.WatchDialog(app)
    editor = gui.WatchEditDialog(listing, app.watch_targets[0])
    widgets = _minimum_size(editor)
    buttons = [w for w in widgets if isinstance(w, ttk.Button)]
    assert {w.cget("text") for w in buttons} == {"保存", "取消", "从主窗口复制"}
    for widget in buttons + [w for w in widgets if isinstance(w, ttk.Label)]:
        _assert_visible(editor, widget)
    _assert_visible(editor, editor.hashes_entry)
    assert editor.hashes_entry.instate(["readonly"])
    assert editor.hashes_entry.get().endswith("author49")
    editor.hashes_entry.xview_moveto(1)
    assert editor.hashes_entry.xview()[0] > 0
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


def test_watch_cache_choice_applies_on_next_start_and_unlocks_after_shutdown(app):
    app.settings.verify_cached = True
    cache = app.use_cache_var = tk.BooleanVar(app.root, True)
    app.check_watch_once = lambda: setattr(app, "_watching", True)

    def stop():
        app._watching = False
        app._watch_stopping = True

    app.stop_watching = stop
    listing = gui.WatchDialog(app)
    _minimum_size(listing)
    verify = listing._verify_button
    listing._check_now()
    assert verify.instate(["disabled", "selected"])
    assert "下次" in verify.cget("text")
    cache.set(False)
    listing.update()
    _assert_visible(listing, verify)
    assert "下次" in verify.cget("text")
    verify.invoke()
    assert listing.verify_var.get()

    listing._stop()
    cache.set(True)
    assert verify.instate(["disabled", "selected"])
    assert "下次" in verify.cget("text")
    app._watch_stopping = False
    listing._poll()
    assert verify.instate(["!disabled", "selected"])
    assert "下次" not in verify.cget("text")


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
    assert "添加输入框中的串" in listing._empty.cget("text")
    _assert_visible(listing, listing._empty)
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


def test_watch_add_compares_settings_and_deduplicates_each_batch(app, monkeypatch):
    app.watch_targets = [gui.WatchTarget("8001002")]
    app._collect_urls = lambda: ["8001002", "https://www.nmbxd1.com/t/8001002", "https://bog.ac/t/8001002"]
    app.scope_var = tk.StringVar(app.root, "all")
    app.current_format = lambda: "html"
    app.current_image_mode = lambda: "embed"
    app.parse_hashes = lambda: []
    app.max_pages_limit = lambda: 0
    app.until_thread_id = lambda: None
    info = Mock()
    monkeypatch.setattr(gui.messagebox, "showinfo", info)
    listing = gui.WatchDialog(app)
    listing._add_from_input()
    assert [item.resolved_site for item in app.watch_targets] == ["xdao", "bog"]

    app._collect_urls = lambda: ["8001002", "https://www.nmbxd1.com/t/8001002"]
    app.max_pages_limit = lambda: 4
    listing._add_from_input()
    app.current_format = lambda: "markdown"
    listing._add_from_input()
    app.current_image_mode = lambda: "url"
    listing._add_from_input()
    app.parse_hashes = lambda: ["demo1", "demo2"]
    listing._add_from_input()
    app.parse_hashes = lambda: ["demo2", "demo1"]
    listing._add_from_input()
    assert len(app.watch_targets) == 6
    assert app.watch_targets[2].max_pages == 4
    assert app.watch_targets[3].format_key == "markdown"
    assert app.watch_targets[4].image_mode == "url"
    assert app.watch_targets[5].include_hashes == ["demo1", "demo2"]
    assert app.persist_watch_targets.call_count == 5
    assert app.refresh_watch_status.call_count == 5
    assert "相同" in info.call_args.args[1]


@pytest.mark.parametrize("value", ["#3210", "#", "00"])
def test_watch_add_ignores_manual_export_limit(app, monkeypatch, value):
    app._collect_urls = lambda: ["7001001"]
    app.scope_var = tk.StringVar(app.root, "all")
    app.current_format = lambda: "html"
    app.current_image_mode = lambda: "embed"
    app.parse_hashes = lambda: []
    app.max_pages_limit = lambda: 0
    app.until_thread_id = lambda: None
    app.until_floor_var.set(value)
    info = Mock()
    monkeypatch.setattr(gui.messagebox, "showinfo", info)
    listing = gui.WatchDialog(app)
    listing._add_from_input()
    assert app.watch_targets[-1].thread_id == 7001001
    if value == "00":
        info.assert_not_called()
    else:
        assert "监控不使用截止楼层和截止回复号" in info.call_args.args[1]


def test_watch_add_applies_cutoff_only_to_new_entries(app, monkeypatch):
    existing = list(app.watch_targets)
    app._collect_urls = lambda: ["7000", "https://bog.ac/t/7001", "https://www.nmbxd1.com/t/7002"]
    app.scope_var = tk.StringVar(app.root, "all")
    app.current_format = lambda: "html"
    app.current_image_mode = lambda: "embed"
    app.parse_hashes = lambda: []
    app.max_pages_limit = lambda: 4
    app.until_thread_id = lambda: 7001
    info, warning = Mock(), Mock()
    monkeypatch.setattr(gui.messagebox, "showinfo", info)
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    listing = gui.WatchDialog(app)
    listing._add_from_input()
    assert app.watch_targets[:2] == existing
    assert [(t.thread_id, t.max_pages) for t in app.watch_targets[2:]] == [(7000, 4), (7001, 4)]
    assert "跳过 1" in info.call_args.args[1] and "7001" in info.call_args.args[1]
    app.until_thread_id = lambda: 6999
    listing._add_from_input()
    assert "截止串号" in warning.call_args.args[1] and "6999" in warning.call_args.args[1]
    assert len(app.watch_targets) == 4
    app.persist_watch_targets.assert_called_once()


@pytest.mark.parametrize("pages, until, field", [("2页", "", "最多页数"), ("4", "7001串", "截止串号")])
def test_watch_add_rejects_invalid_main_range(app, monkeypatch, pages, until, field):
    app._collect_urls = lambda: ["7000"]
    app.max_pages_var = tk.StringVar(app.root, pages)
    app.until_thread_var = tk.StringVar(app.root, until)
    app.max_pages_limit = lambda: gui.App.max_pages_limit(app)
    app.until_thread_id = lambda: gui.App.until_thread_id(app)
    warning = Mock()
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    listing = gui.WatchDialog(app)
    listing._add_from_input()
    assert field in warning.call_args.args[1] and warning.call_args.kwargs["parent"] is listing
    assert len(app.watch_targets) == 2
    app.persist_watch_targets.assert_not_called()


def test_watch_edit_checks_duplicates_before_changing_settings_or_status(app, monkeypatch):
    target = gui.WatchTarget(
        "8001002", state="出错", last_check=123, last_error="旧错误",
        exports=2, last_export_path="old.html",
    )
    other = gui.WatchTarget("https://www.nmbxd1.com/t/8001002", scope="po", max_pages=3)
    app.watch_targets = [target, other]
    warning = Mock()
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    listing = gui.WatchDialog(app)
    row = str(id(target))
    listing.tree.selection_set(row)
    editor = gui.WatchEditDialog(listing, target)
    editor.scope_box.current(1)
    editor.pages_var.set("3")
    editor._save()
    assert "相同" in warning.call_args.args[1]
    assert editor.winfo_exists()
    app.persist_watch_targets.assert_not_called()
    assert (target.scope, target.max_pages, target.state, target.last_check) == ("all", 0, "出错", 123)

    editor.pages_var.set("4")
    editor._save()
    app.persist_watch_targets.assert_called_once()
    app.refresh_watch_status.assert_called_once()
    assert target == gui.WatchTarget("8001002", scope="po", max_pages=4)
    assert listing.tree.selection() == (row,)
    assert listing.tree.set(row, "state") == "待检查"
    assert listing.tree.set(row, "checked") == "—"


def test_watch_edit_without_changes_keeps_last_check(app):
    target = app.watch_targets[0]
    target.scope = "po"
    target.state, target.last_check = "无更新", 123
    app.parse_hashes = Mock(return_value=["other"])
    listing = gui.WatchDialog(app)
    editor = gui.WatchEditDialog(listing, target)
    editor._save()
    assert (target.state, target.last_check) == ("无更新", 123)
    assert target.scope == "po" and target.include_hashes == ["demo"]
    app.parse_hashes.assert_not_called()
    app.persist_watch_targets.assert_not_called()
    assert not editor.winfo_exists()


def test_watch_edit_page_limit_keeps_rule_authors_when_main_is_empty(app, monkeypatch):
    target = app.watch_targets[0]
    target.include_hashes = ["authorA", "authorB"]
    app.parse_hashes = Mock(return_value=[])
    warning = Mock()
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    listing = gui.WatchDialog(app)
    editor = gui.WatchEditDialog(listing, target)
    assert editor.hashes_entry.get() == "authorA, authorB"
    editor.pages_var.set("12")
    editor._save()
    warning.assert_not_called()
    app.parse_hashes.assert_not_called()
    assert target.max_pages == 12 and target.include_hashes == ["authorA", "authorB"]
    app.persist_watch_targets.assert_called_once()


def test_watch_edit_copies_only_when_requested_and_checks_duplicates(app, monkeypatch):
    target = app.watch_targets[0]
    other = gui.WatchTarget(target.url_or_id, include_hashes=["new"], max_pages=target.max_pages)
    app.watch_targets.append(other)
    authors = []
    app.parse_hashes = Mock(return_value=authors)
    warning = Mock()
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    listing = gui.WatchDialog(app)
    editor = gui.WatchEditDialog(listing, target)
    editor.copy_button.invoke()
    assert "主窗口" in warning.call_args.args[1]
    assert editor.hashes_entry.get() == "demo"
    authors.append("new")
    editor.copy_button.invoke()
    assert editor.hashes_entry.get() == "new"
    assert target.include_hashes == ["demo"]
    authors.append("changed")
    editor._save()
    assert "相同" in warning.call_args.args[1]
    assert target.include_hashes == ["demo"]
    app.persist_watch_targets.assert_not_called()
    editor.pages_var.set("3")
    editor._save()
    assert target.include_hashes == ["new"] and target.max_pages == 3
    assert app.parse_hashes.call_count == 2
    app.persist_watch_targets.assert_called_once()


def test_watch_edit_invalid_pages_and_cancel_preserve_saved_authors(app, monkeypatch):
    target = app.watch_targets[0]
    app.parse_hashes = lambda: ["new"]
    warning = Mock()
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    listing = gui.WatchDialog(app)
    editor = gui.WatchEditDialog(listing, target)
    editor.copy_button.invoke()
    editor.pages_var.set("1_0")
    editor._save()
    assert "页数上限无效" in warning.call_args.args[1]
    assert editor.hashes_entry.get() == "new"
    cancel = next(w for w in gui.Card._walk(editor) if isinstance(w, ttk.Button) and w.cget("text") == "取消")
    cancel.invoke()
    assert not editor.winfo_exists()
    assert target.include_hashes == ["demo"] and target.max_pages == 245
    app.persist_watch_targets.assert_not_called()


@pytest.mark.parametrize("index, scope", [(0, "all"), (1, "po")])
def test_watch_edit_scope_switch_clears_authors_only_on_save(app, index, scope):
    target = app.watch_targets[0]
    listing = gui.WatchDialog(app)
    editor = gui.WatchEditDialog(listing, target)
    _minimum_size(editor)
    editor.scope_box.current(index)
    editor.scope_box.event_generate("<<ComboboxSelected>>")
    editor.update()
    assert not editor.hashes_entry.winfo_ismapped()
    assert target.include_hashes == ["demo"]
    editor._save()
    assert target.scope == scope and not target.include_hashes

    app.parse_hashes = Mock(return_value=["new"])
    editor = gui.WatchEditDialog(listing, target)
    _minimum_size(editor)
    editor.scope_box.current(2)
    editor.scope_box.event_generate("<<ComboboxSelected>>")
    editor.update()
    _assert_visible(editor, editor.copy_button)
    app.parse_hashes.assert_not_called()
    editor.copy_button.invoke()
    editor._save()
    assert target.include_hashes == ["new"]


def test_watch_edit_from_an_old_window_cannot_overwrite_the_new_settings(app, monkeypatch):
    warning = Mock()
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    listing = gui.WatchDialog(app)
    target = app.watch_targets[1]
    older = gui.WatchEditDialog(listing, target)
    newer = gui.WatchEditDialog(listing, target)
    newer.pages_var.set("3")
    newer._save()
    older.pages_var.set("4")
    older._save()
    warning.assert_called_once()
    assert target.max_pages == 3
    app.persist_watch_targets.assert_called_once()


def test_watch_edit_rejects_a_stale_author_selection(app, monkeypatch):
    target = app.watch_targets[0]
    app.parse_hashes = Mock(side_effect=[["first"], ["second"]])
    warning = Mock()
    monkeypatch.setattr(gui.messagebox, "showwarning", warning)
    listing = gui.WatchDialog(app)
    older = gui.WatchEditDialog(listing, target)
    newer = gui.WatchEditDialog(listing, target)
    older.copy_button.invoke()
    newer.copy_button.invoke()
    newer._save()
    older._save()
    assert "移除或修改" in warning.call_args.args[1]
    assert target.include_hashes == ["second"]
    app.persist_watch_targets.assert_called_once()


def test_watch_running_or_stopping_protects_the_active_list(app, monkeypatch):
    app._collect_urls = Mock(return_value=[])
    target = app.watch_targets[1]
    listing = gui.WatchDialog(app)
    listing.tree.selection_set(str(id(target)))
    editor = gui.WatchEditDialog(listing, target)
    editor.pages_var.set("3")
    prompt = Mock()
    monkeypatch.setattr(gui.messagebox, "showinfo", prompt)
    monkeypatch.setattr(gui.messagebox, "showwarning", prompt)
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **kw: pytest.fail("监控期间不应打开导入窗口"))
    for watching, stopping in ((True, False), (False, True)):
        app._watching, app._watch_stopping = watching, stopping
        listing._add_from_input()
        listing._import_list()
        listing._remove_selected()
        editor._save()
        assert len(app.watch_targets) == 2
        assert target.max_pages == 0 and editor.winfo_exists()
        app.persist_watch_targets.assert_not_called()
        app._collect_urls.assert_not_called()
        assert "停止" in prompt.call_args.args[1]
    app._watch_stopping = False
    editor._save()
    assert target.max_pages == 3
    app.persist_watch_targets.assert_called_once()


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
