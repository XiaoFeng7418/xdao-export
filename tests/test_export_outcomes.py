"""经典版导出结果，在无窗口环境下验证工作线程、进度和最终提示一致。"""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xdao import gui

from .test_gui_entry import _drain, _fake_app, _patch_gui_export_with_note


def test_classic_worker_uses_only_the_options_captured_at_start(artifacts_dir, monkeypatch):
    """点完导出就改设置、关闭窗口，已启动的任务仍能在独立线程完成。"""
    app = _fake_app(artifacts_dir)
    app.settings.userhash = "TESTHASH"
    app.settings.page_workers = 4
    app.settings.merge_export = True
    app.settings.skip_existing = True
    app.settings.pdf_paper = "a4"
    app.settings.pdf_browser = "offline.exe"
    app.settings.filename_template = "原始 {id}"
    app.settings.export_font_size = 18
    app.scope_var.set("po")
    app.use_cache_var.set(True)
    app.current_image_mode = lambda: "drop"
    app.parse_hashes = lambda: ["ABC"]
    client = app.client
    fetcher = Mock(page_workers=2, cache_dir=artifacts_dir / "fallback")
    fetcher.fetch.return_value = SimpleNamespace(
        meta=SimpleNamespace(thread_id=50000001, title="测试串", po_hash="PO"),
        posts=[], reason="测试结束",
    )
    exporter = Mock(supports_merge=True, last_skipped=False)
    exporter.save_many.return_value = artifacts_dir / "合并.pdf"
    monkeypatch.setattr(gui, "CachedThreadFetcher", Mock(return_value=fetcher))
    monkeypatch.setattr(gui, "create_exporter", Mock(return_value=exporter))
    pending = []

    def defer(*, target, daemon):
        return SimpleNamespace(start=lambda: pending.append(threading.Thread(target=target, daemon=daemon)))

    monkeypatch.setattr(gui, "threading", SimpleNamespace(Thread=defer, Event=threading.Event))
    gui.App.start(app, ["50000001", "50000002"])

    # 在线程运行前模拟窗口已销毁，避免依赖调度时序。
    app.scope_var = app.use_cache_var = None
    app.current_format = app.current_image_mode = app.parse_hashes = app.current_cache_dir = None
    app.settings.page_workers = 1
    app.settings.merge_export = False
    app.settings.pdf_paper = "a5"
    app.settings = app.client = None
    worker, = pending
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()
    events = _drain(app)
    assert events[-1][0] == "done" and events[-1][1][:3] == (2, 2, []), events
    assert ("workers_demoted", 2) in events
    args, options = gui.CachedThreadFetcher.call_args
    assert args == (client,) and options["page_workers"] == 4 and options["use_cache"]
    assert options["cache_dir"] == artifacts_dir / ".cache"
    assert client.image_cache_dir == fetcher.cache_dir / "images"
    args, options = gui.create_exporter.call_args
    assert args == ("pdf", client) and options["image_mode"] == "drop"
    assert options["font_size"] == 18 and options["filename_template"] == "原始 {id}"
    assert options["pdf_options"].paper == "a4" and options["browser_path"] == "offline.exe"
    assert options["skip_existing"] and options["batch"]
    args, options = exporter.save_many.call_args
    assert args[1:] == ("po", artifacts_dir) and options["include_hashes"] == ["ABC"]


@pytest.mark.parametrize("truncated", [True, False])
def test_classic_export_distinguishes_repeated_pages_from_recovered_retries(
    artifacts_dir, monkeypatch, truncated
):
    note = "第 101 页重复返回第 100 页的内容。" if truncated else "第 101 页补抓成功。"
    _patch_gui_export_with_note(monkeypatch)
    result = SimpleNamespace(
        meta=SimpleNamespace(thread_id=50000001, title="测试串", po_hash="PO"),
        posts=[], reason="抓取结束", retry_note=note, truncated=truncated,
    )
    monkeypatch.setattr(gui.CachedThreadFetcher, "fetch", lambda *a, **k: result)
    warnings, infos = [], []
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda title, msg: warnings.append(msg))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, msg: infos.append(msg))
    app = _fake_app(artifacts_dir)
    app.settings.userhash = "TESTHASH"
    app._finish = lambda *args: gui.App._finish(app, *args)

    gui.App.start(app, ["50000001"])
    gui.App._poll_export(app)

    logs = "\n".join(app.logs)
    assert note in logs
    if truncated:
        assert "1 个串缺页" in app.progress_var.get()
        assert "成功 1 / 1" not in logs and "成功导出" not in warnings[0]
        assert note in warnings[0] and "多半" not in warnings[0] and not infos
        assert app._activity_state[2:5] == ("warn", 0, 1)
        assert list(artifacts_dir.glob("导出报告-*.txt"))
    else:
        assert f"注意：{note}" not in logs and not warnings
        assert "成功导出 1 / 1" in infos[0]
        assert not list(artifacts_dir.glob("导出报告-*.txt"))


@pytest.mark.parametrize("cancelled", [True, False])
def test_classic_keeps_partial_warning_alongside_other_results(artifacts_dir, monkeypatch, cancelled):
    app = _fake_app(artifacts_dir)
    dialogs = []
    for method in ("showwarning", "showinfo"):
        monkeypatch.setattr(gui.messagebox, method, lambda title, msg: dialogs.append((title, msg)))
    note = "50000001：第 101 页与上一页重复。"
    failed = [] if cancelled else ["7001002"]

    gui.App._finish(app, 2, 3, failed, 15.0, [note], cancelled=cancelled)

    title, detail = dialogs[0]
    assert note in detail and "1 个串缺页" in detail
    assert "1 个串缺页" in app.progress_var.get()
    assert app._last_failed == failed
    if cancelled:
        assert "已取消" in title
    else:
        assert "失败 1 个" in detail and "重试失败项" in detail
