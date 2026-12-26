"""经典版的页进度、串数和最终结果分别计量。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xdao import gui
from xdao.cache import CachedThread, ThreadMeta
from xdao.ui import export

from .test_activity_layout import full_app as full_app
from .test_gui_entry import _SyncThread, _fake_app


@pytest.mark.parametrize("merge", [False, True])
def test_page_updates_coalesce_and_keep_batch_counts(artifacts_dir, monkeypatch, merge):
    app = _fake_app(artifacts_dir)
    app.settings.userhash = "TESTHASH"
    app.settings.merge_export = merge
    app._finish = lambda *args: gui.App._finish(app, *args)
    monkeypatch.setattr(gui.messagebox, "showinfo", Mock())
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(export, "time", SimpleNamespace(time=lambda: clock.now))
    snapshots = []

    def capture():
        pending = app._export_queue.qsize()
        gui.App._poll_export(app)
        snapshots.append((app._activity_state, app.progress_bar.calls[-1], pending))

    class Fetcher:
        def __init__(self, *args, page_progress=None, **kwargs):
            self.update = page_progress or (lambda *args: None)

        def fetch(self, url, **kwargs):
            if url == "7001001":
                for page in range(1, 2001):
                    self.update(page, 4000, "cache")
                capture()
                clock.now = 125
            else:
                self.update(140, 281, "fetch")
                capture()
                self.update(280, 281, "retry")
                capture()
            return CachedThread(ThreadMeta(int(url), "测试串", "PO", 0), [])

    def save(*args, **kwargs):
        capture()
        return artifacts_dir / "测试串.html"

    monkeypatch.setattr(gui, "CachedThreadFetcher", Fetcher)
    exporter = SimpleNamespace(supports_merge=True, save=save, save_many=save)
    monkeypatch.setattr(gui, "create_exporter", lambda *args, **kwargs: exporter)
    gui.App.start(app, ["7001001", "7001002"])
    first = snapshots[0]
    fetching, retrying, writing = snapshots[-3:]
    state, (_, value, maximum), pending = first
    assert pending < 10
    assert "读取缓存" in state[1] and "2000/4000 页" in state[1]
    assert state[3:5] == (0, 2) and 0 < value < maximum / 2
    state, (_, value, maximum), _ = fetching
    assert "140/281 页" in state[1] and "7001002" in state[1]
    assert state[3:] == (1, 2, 125) and maximum / 2 < value < maximum
    assert "补抓" in retrying[0][1] and "280/281 页" in retrying[0][1]
    state, (_, value, maximum), _ = writing
    expected = "正在写入合并文件" if merge else "正在写入文件"
    assert expected in state[1] and value < maximum
    gui.App._poll_export(app)
    assert app._activity_state[0] == "已完成"
    assert app.progress_bar.calls[-1] == ("set_value", 2, 2)


def test_queued_progress_cannot_replace_cancelling_state(artifacts_dir):
    app = _fake_app(artifacts_dir)
    app._export_stop = gui.threading.Event()
    app._exporting = True
    app._export_queue.put(("progress", (0, 1, "正在抓取", 0)))
    app._export_queue.put(("progress", (0, 1, "280/281 页 · 补抓中", 0, 99)))
    gui.App.cancel_export(app)
    gui.App._poll_export(app)
    assert app.progress_var.get() == "正在取消…"
    assert app._activity_state[0] == "正在取消"
    assert not app.progress_bar.calls


@pytest.mark.parametrize("full_app", ["large"], indirect=True)
def test_single_thread_pages_survive_rebuilding_classic_window(full_app):
    app = full_app
    detail = "140/281 页 · 抓取中 · No.7001001"
    app._export_queue.put(("progress", (0, 1, detail, 0, 50)))
    app._poll_export()
    for rebuild in (False, True):
        if rebuild:
            app._rebuild_ui("窗口缩放")
        app.root.update()
        assert app._activity_metric.cget("text") == "50%"
        assert not app._activity_eta.cget("text")
        assert "140/281 页" in app._activity_detail.cget("text")
        assert (app.progress_bar._value, app.progress_bar._maximum) == (50, 100)
        assert app._activity_state[3:5] == (0, 1)
    app._export_queue.put(("progress", (1, 3, detail, 125, 50)))
    app._poll_export()
    counter = app._activity_eta.cget("text").replace(" ", "")
    assert "已处理1/3" in counter and "剩" in counter
    app._present_activity("已取消", "已停止", "warn", 0, 1)
    assert app._activity_metric.cget("text") == "0%"
