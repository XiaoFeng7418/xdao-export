"""经典版导出结果，在无窗口环境下验证工作线程、进度和最终提示一致。"""

from types import SimpleNamespace

import pytest

from xdao import gui

from .test_gui_entry import _fake_app, _patch_gui_export_with_note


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
