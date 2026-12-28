"""经典版导出结果，在无窗口环境下验证工作线程、进度和最终提示一致。"""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xdao import gui
from xdao.cache import CachedThread, CachedThreadFetcher, ThreadMeta
from xdao.client import Post
from xdao.settings import AppSettings

from . import make_post
from .test_gui_entry import _SyncThread, _drain, _fake_app, _patch_gui_export_with_note


@pytest.fixture
def partial_export(artifacts_dir, monkeypatch):
    """真实写入本地 TXT，用替身代替网络、窗口、登录。"""
    result = SimpleNamespace(
        meta=SimpleNamespace(thread_id=7001001, title="测试串", po_hash="PO", site="xdao", pages=100),
        posts=[], reason="抓取结束", retry_note="第 101 页与第 100 页的回复完全重复。",
        truncated=True, failed_pages=[101], suggest_login=True,
    )
    fetcher = SimpleNamespace(fetch=Mock(return_value=result))
    monkeypatch.setattr(gui, "CachedThreadFetcher", Mock(return_value=fetcher))
    monkeypatch.setattr(gui.threading, "Thread", _SyncThread)
    for action in ("showinfo", "showwarning", "askyesno"):
        monkeypatch.setattr(gui.messagebox, action, Mock(return_value=False))
    app = _fake_app(artifacts_dir)
    app.settings.userhash = "TESTHASH"
    app.current_format = lambda: "txt"
    app._finish = lambda *args: gui.App._finish(app, *args)
    app.start = Mock()
    app.open_login = Mock()
    return app, result


@pytest.fixture
def filtered_thread():
    return CachedThread(ThreadMeta(7001001, "测试串", "PO", 2), [
        Post(7001001, "PO", "", "", "主帖", "", "", "", 0, is_po=True),
        Post(7001002, "other123", "", "", "回复", "", "", "", 0),
        Post(7001003, "PO", "", "", "补充", "", "", "", 0),
    ])


def test_classic_logs_po_count_in_partial_report(partial_export, artifacts_dir, filtered_thread):
    app, result = partial_export
    result.posts = filtered_thread.posts
    app.scope_var.set("po")
    gui.App.start(app, ["7001001"])
    gui.App._poll_export(app)

    expected = "抓取 3 楼 · 筛选后 2 楼（仅 PO）"
    assert expected in "\n".join(app.logs)
    report, = artifacts_dir.glob("导出报告-*.txt")
    assert expected in report.read_text(encoding="utf-8")
    saved, = artifacts_dir.glob("*（未完整）.txt")
    assert "楼层数：2" in saved.read_text(encoding="utf-8")


def test_desktop_logs_author_count_when_po_scope_is_also_set(tmp_path, monkeypatch, filtered_thread):
    from xdao.desktop import tasks
    from xdao.desktop.service import Task

    monkeypatch.setattr(CachedThreadFetcher, "fetch", lambda *a, **kw: filtered_thread)
    settings = AppSettings(format_key="txt", scope="po", include_hashes="other123", use_cache=False,
                           filename_template="{count}楼")
    task = Task("export", settings)
    tasks.export(settings, ["7001001"], tmp_path, True, task)

    log = "\n".join(event[3] for event in task.snapshot()["events"])
    assert "抓取 3 楼 · 筛选后 1 楼（指定作者）" in log and "other123" not in log
    assert "楼层数：1" in (tmp_path / "3楼.txt").read_text(encoding="utf-8")
    assert not list(tmp_path.glob("导出报告-*.txt"))


def test_cli_logs_zero_matches_without_printing_author(tmp_path, monkeypatch, capsys, filtered_thread):
    from main import main

    monkeypatch.setattr(CachedThreadFetcher, "fetch", lambda *a, **kw: filtered_thread)
    monkeypatch.setattr(AppSettings, "load", lambda: AppSettings(use_cache=False))
    assert main(["7001001", "--hashes", "unknown456", "-f", "txt", "-o", str(tmp_path)]) == 0

    for text in (capsys.readouterr().out, (tmp_path / "xdao-export.log").read_text(encoding="utf-8")):
        assert "抓取 3 楼 · 筛选后 0 楼（指定作者）" in text and "unknown456" not in text
    assert "楼层数：0" in (tmp_path / "测试串.txt").read_text(encoding="utf-8")
    assert not list(tmp_path.glob("导出报告-*.txt"))


@pytest.mark.parametrize("urls", [[], ["7001003"], ["7001003", "https://bog.ac/t/7001001"]])
def test_classic_only_offers_login_for_remaining_xdao_threads(partial_export, urls):
    app, _ = partial_export
    app.settings.userhash = None
    app.until_thread_id = lambda: 7001001
    gui.App.start(app, urls)

    gui.messagebox.askyesno.assert_not_called()
    if len(urls) == 2:
        gui.CachedThreadFetcher.return_value.fetch.assert_called_once_with(urls[1], max_pages=0)
    else:
        gui.messagebox.showwarning.assert_called_once()
        gui.CachedThreadFetcher.assert_not_called()


@pytest.mark.parametrize("merge", [False, True])
def test_classic_explains_why_an_empty_filter_kept_the_existing_file(
    partial_export, artifacts_dir, filtered_thread, merge
):
    app, _ = partial_export
    app.settings.merge_export = merge
    app.parse_hashes = lambda: ["unknown456"]
    urls = ["7001001", "https://www.nmbxd1.com/t/7001004"] if merge else ["7001001"]
    other = CachedThread(ThreadMeta(7001004, "第二串", "PO", 0), filtered_thread.posts[:1])
    gui.CachedThreadFetcher.return_value.fetch.side_effect = [filtered_thread, other]
    original = artifacts_dir / ("测试串 等 2 个串.txt" if merge else "测试串.txt")
    original.write_bytes(b"keep")

    gui.App.start(app, urls)
    gui.App._poll_export(app)

    gui.messagebox.showwarning.assert_called_once()
    gui.messagebox.showinfo.assert_not_called()
    gui.messagebox.askyesno.assert_not_called()
    title, body = gui.messagebox.showwarning.call_args.args
    assert title == app._activity_state[0] == "导出失败"
    assert f"失败 {len(urls)} 个" in app.progress_var.get()
    assert f"失败 {len(urls)} 个" in body and "重试失败项" in body
    assert "指定作者" in body and "抓取范围" in body and str(artifacts_dir) in body
    for text in (body, app._activity_state[1], "\n".join(app.logs)):
        assert "筛选后没有楼层" in text and "已保留同名文件" in text and "unknown456" not in text
    assert original.read_bytes() == b"keep"
    assert app._last_failed == urls
    assert app.progress_bar.calls[-1] == ("set_value", 0, len(urls))


@pytest.mark.parametrize("outcome", ["success", "partial", "cancelled", "failed"])
def test_classic_keeps_empty_filter_warning_alongside_other_results(
    partial_export, artifacts_dir, filtered_thread, outcome
):
    from xdao.cancel import ExportCancelled

    app, partial = partial_export
    app.scope_var.set("po")
    original = artifacts_dir / "已有.txt"
    original.write_bytes(b"keep")
    first = CachedThread(ThreadMeta(7001004, "已有", "PO", 1), filtered_thread.posts[1:2])
    partial.posts = filtered_thread.posts
    results = {"success": filtered_thread, "partial": partial, "cancelled": ExportCancelled(), "failed": OSError()}
    gui.CachedThreadFetcher.return_value.fetch.side_effect = [first, results[outcome]]
    gui.App.start(app, ["7001004", "7001001"])
    gui.App._poll_export(app)

    failed = ["7001004", "7001001"] if outcome == "failed" else ["7001004"]
    assert app._last_failed == failed and original.read_bytes() == b"keep"
    gui.messagebox.askyesno.assert_not_called()
    assert gui.messagebox.showinfo.call_count + gui.messagebox.showwarning.call_count == 1
    dialog = gui.messagebox.showinfo if outcome == "cancelled" else gui.messagebox.showwarning
    title, body = dialog.call_args.args
    assert f"失败 {len(failed)} 个" in body and body.count("已保留同名文件") == 1
    assert "抓取范围" in body and "重试失败项" in body
    if outcome == "cancelled":
        assert "已取消" in title and app._activity_state[0] == "已取消"
        assert "0 / 2" in body
    elif outcome == "partial":
        assert "1 个串缺页" in body and "第 101 页" in body and app._activity_state[0] == "有缺页"
    elif outcome == "success":
        assert "成功 1 / 2" in body and (artifacts_dir / "测试串.txt").is_file()
    else:
        assert "日志" in body


def test_classic_does_not_infer_empty_filter_from_another_error_message(partial_export):
    from xdao.client import XdaoError
    from xdao.exporters.base import NoMatchingPosts

    app, _ = partial_export
    gui.CachedThreadFetcher.return_value.fetch.side_effect = XdaoError(str(NoMatchingPosts()))
    gui.App.start(app, ["7001001"])
    gui.App._poll_export(app)

    gui.messagebox.showwarning.assert_called_once()
    body = gui.messagebox.showwarning.call_args.args[1]
    assert "请查看日志" in body and "已保留同名文件" not in body
    assert "已保留同名文件" not in app._activity_state[1]


@pytest.mark.parametrize("merge", [False, True])
def test_classic_skips_only_existing_files_and_counts_threads_in_a_merge(partial_export, artifacts_dir, merge):
    app, first = partial_export
    app.settings.skip_existing = True
    app.settings.merge_export = merge
    first.truncated, first.failed_pages, first.retry_note = False, [], ""
    second = SimpleNamespace(
        meta=SimpleNamespace(thread_id=7001002, title="第二串", po_hash="PO"),
        posts=[], reason="抓取完成", truncated=False,
    )
    gui.CachedThreadFetcher.return_value.fetch.side_effect = [first, second, first, second]
    urls = ["7001001", "7001002"]
    gui.App.start(app, urls)
    gui.App._poll_export(app)
    assert "成功导出 2 / 2" in gui.messagebox.showinfo.call_args.args[1]
    original = {p: p.read_bytes() for p in artifacts_dir.glob("*.txt")}
    assert len(original) == (1 if merge else 2)
    if not merge:
        (artifacts_dir / "第二串.txt").write_bytes(b"")
    app.logs.clear()
    gui.App.start(app, urls)
    gui.App._poll_export(app)

    assert {p: p.read_bytes() for p in artifacts_dir.glob("*.txt")} == original
    body = gui.messagebox.showinfo.call_args.args[1]
    for text in (body, app.progress_var.get(), app._activity_state[1], "\n".join(app.logs)):
        assert f"新导出 {0 if merge else 1} 个串" in text
        assert f"跳过已有成品 {2 if merge else 1} 个串" in text
        assert "成功导出 2 / 2" not in text
    assert app.progress_bar.calls[-1] == ("set_value", 2, 2)


@pytest.mark.parametrize("outcome", ["partial", "failed", "cancelled"])
def test_classic_preserves_skip_counts_with_other_outcomes(partial_export, artifacts_dir, outcome):
    from xdao.cancel import ExportCancelled

    app, partial = partial_export
    app.settings.skip_existing = True
    original = artifacts_dir / "已有.txt"
    original.write_bytes(b"keep")
    first = SimpleNamespace(meta=SimpleNamespace(thread_id=7001002, title="已有", po_hash="PO"),
                            posts=[], reason="抓取完成", truncated=False)
    second = {"partial": partial, "failed": OSError(), "cancelled": ExportCancelled()}[outcome]
    gui.CachedThreadFetcher.return_value.fetch.side_effect = [first, second]
    gui.App.start(app, ["7001002", "7001001"])
    gui.App._poll_export(app)

    assert original.read_bytes() == b"keep"
    assert app._last_failed == (["7001001"] if outcome == "failed" else [])
    dialog = gui.messagebox.showinfo if outcome == "cancelled" else gui.messagebox.showwarning
    body = dialog.call_args.args[1]
    for text in (body, app.progress_var.get(), "\n".join(app.logs)):
        assert "跳过已有成品 1 个串" in text
        if outcome == "partial":
            assert "1 个串缺页" in text
        else:
            assert "新导出 0 个串" in text
    if outcome == "partial":
        report, = artifacts_dir.glob("导出报告-*.txt")
        assert "已有.txt" not in report.read_text(encoding="utf-8")


@pytest.mark.parametrize("merge", [False, True])
@pytest.mark.parametrize("accept", [False, True])
@pytest.mark.parametrize("skip", [False, True])
def test_classic_offers_login_once_after_writing_a_partial_file(
    partial_export, artifacts_dir, merge, accept, skip
):
    app, result = partial_export
    app.settings.merge_export = merge
    app.settings.skip_existing = skip
    gui.messagebox.askyesno.return_value = accept

    def check_idle():
        assert not app._exporting and app._export_stop is None

    app.open_login.side_effect = check_idle
    urls = ["7001001"]
    gui.App.start(app, urls)
    gui.messagebox.askyesno.assert_not_called()
    app.open_login.assert_not_called()
    saved, = artifacts_dir.glob("*（未完整）.txt")
    before = saved.read_bytes()
    assert before
    gui.App._poll_export(app)

    gui.messagebox.askyesno.assert_called_once()
    (_, message), options = gui.messagebox.askyesno.call_args
    assert result.retry_note in message and str(artifacts_dir) in message
    assert "登录" in message and "开始导出" in message
    assert ("跳过已有的非空文件" in message) == skip
    assert options["default"] == gui.messagebox.NO and options["parent"] is app.root
    gui.messagebox.showwarning.assert_not_called()
    gui.messagebox.showinfo.assert_not_called()
    assert app.open_login.call_count == int(accept)
    assert not app._exporting and app._export_stop is None
    assert app._activity_state[2:5] == ("warn", 0, 1)
    app.start.assert_not_called()
    assert saved.read_bytes() == before and urls == ["7001001"] and app.settings.userhash == "TESTHASH"


@pytest.mark.parametrize("case", [
    "ordinary", "bog", "batch", "cutoff", "skipped", "failed", "merge-skipped", "merge-failed",
    "cancel", "closing",
])
def test_classic_does_not_offer_login_for_other_outcomes(partial_export, artifacts_dir, case, monkeypatch):
    app, result = partial_export
    urls = ["7001001"]
    if case == "ordinary":
        result.suggest_login = False
    elif case == "bog":
        result.meta.site = "bog"
    elif case in ("batch", "cutoff"):
        urls.append("7001003")
        if case == "cutoff":
            app.until_thread_id = lambda: 7001001
    elif case == "skipped":
        app.settings.skip_existing = True
        (artifacts_dir / "测试串.txt").write_text("已存在", encoding="utf-8")
    elif case in ("failed", "merge-skipped", "merge-failed"):
        app.settings.merge_export = case.startswith("merge-")
        exporter = Mock(supports_merge=True, last_skipped=case == "merge-skipped")
        if case == "merge-skipped":
            exporter.save_many.return_value = artifacts_dir / "已有文件.txt"
        else:
            exporter.save.side_effect = exporter.save_many.side_effect = OSError("写入失败")
        monkeypatch.setattr(gui, "create_exporter", Mock(return_value=exporter))
    elif case == "closing":
        app._closing = True
    gui.App.start(app, urls)
    if case == "cancel":
        gui.App.cancel_export(app)  # 工作线程已写盘，主线程还没收到 done。
    gui.App._poll_export(app)

    gui.messagebox.askyesno.assert_not_called()
    app.open_login.assert_not_called()
    app.start.assert_not_called()
    if case in ("skipped", "merge-skipped"):
        gui.messagebox.showinfo.assert_called_once()
        assert not list(artifacts_dir.glob("*（未完整）.txt"))
    elif case != "closing":
        gui.messagebox.showwarning.assert_called_once()


@pytest.mark.parametrize("limit, missing, expected_success", [
    (100, [], True), (0, [], False), (200, [], False), (100, [30], False),
])
def test_classic_only_treats_the_requested_page_range_as_complete(
    partial_export, artifacts_dir, limit, missing, expected_success
):
    app, result = partial_export
    app.max_pages_limit = lambda: limit
    result.failed_pages = missing
    result.suggest_login = not missing  # 无实际缺页，哪怕抓取层误标也不应弹登录。
    result.retry_note = "第 30 页抓取失败。" if missing else "本次页数上限为 100 页。"
    gui.App.start(app, ["7001001"])
    gui.App._poll_export(app)

    gui.messagebox.askyesno.assert_not_called()
    assert bool(list(artifacts_dir.glob('*（未完整）.txt'))) is not expected_success
    if expected_success:
        gui.messagebox.showinfo.assert_called_once()
        gui.messagebox.showwarning.assert_not_called()
        logs = "\n".join(app.logs)
        assert "前 100 页" in logs and "缺页" not in logs
        assert "筛选后" not in logs
        assert app._activity_state[2:5] == ("ok", 1, 1)
        assert not list(artifacts_dir.glob("导出报告-*.txt"))
    else:
        gui.messagebox.showwarning.assert_called_once()
        assert app._activity_state[2:5] == ("warn", 0, 1)
        assert list(artifacts_dir.glob("导出报告-*.txt"))


@pytest.mark.parametrize("limits", [
    {"until_floor": 2}, {"until_post_id": 7001002}, {"until_floor": 2, "until_post_id": 7001003},
])
def test_classic_post_limit_saves_separately_without_a_missing_page_warning(
    partial_export, artifacts_dir, limits
):
    from .test_cache import FakeApi, make_page, make_reply

    app, _ = partial_export
    for field, value in limits.items():
        setattr(app.settings, field, value)
        getattr(app, field + "_var").set(f"#{value}" if field == "until_floor" else f"No.{value}")
    api = FakeApi({
        1: make_page(7001001, 1, [make_reply(7001002), make_reply(7001003)],
                     reply_count=3, page_count=2, title="测试串"),
        2: make_page(7001001, 2, [make_reply(7001004)], reply_count=3, page_count=2, title="测试串"),
    })
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, use_cache=False, page_workers=1)
    fetch = gui.CachedThreadFetcher.return_value.fetch
    fetch.side_effect = fetcher.fetch
    full = artifacts_dir / "测试串.txt"
    full.write_bytes(b"full")

    gui.App.start(app, ["7001001"])
    gui.App._poll_export(app)

    fetch.assert_called_once_with("7001001", max_pages=0, **limits)
    assert api.requests == [(7001001, 1)]
    logs = "\n".join(app.logs)
    assert "第 2 楼（No.7001002）" in logs and "缺页" not in logs
    assert app._activity_state[2:5] == ("ok", 1, 1)
    gui.messagebox.showwarning.assert_not_called()
    gui.messagebox.askyesno.assert_not_called()
    assert full.read_bytes() == b"full"
    limited, = (path for path in artifacts_dir.glob("*.txt") if path != full)
    assert "未完整" not in limited.name
    text = limited.read_text(encoding="utf-8")
    assert "楼层数：2" in text and "No.7001002" in text and "No.7001003" not in text


def test_classic_post_limit_does_not_hide_an_interrupted_fetch(partial_export, artifacts_dir, filtered_thread):
    app, result = partial_export
    app.settings.until_floor = 3210
    app.until_floor_var.set("#3210")
    result.posts = filtered_thread.posts
    result.limit_note = "尚未到达指定的第 3210 楼。"
    result.suggest_login = False

    gui.App.start(app, ["7001001"])
    gui.App._poll_export(app)

    logs = "\n".join(app.logs)
    assert result.limit_note in logs and result.retry_note in logs
    gui.messagebox.showwarning.assert_called_once()
    assert app._activity_state[2:5] == ("warn", 0, 1)
    assert list(artifacts_dir.glob("*（未完整）.txt"))
    report, = artifacts_dir.glob("导出报告-*.txt")
    assert result.retry_note in report.read_text(encoding="utf-8")


@pytest.mark.parametrize("skip", [False, True])
def test_classic_page_limit_keeps_the_missing_images_report(partial_export, artifacts_dir, monkeypatch, skip):
    app, result = partial_export
    app.settings.skip_existing = skip
    app.max_pages_limit = lambda: 100
    result.failed_pages = []
    exporter = Mock(last_skipped=False, missing_images=["missing.jpg"])
    exporter.save.return_value = artifacts_dir / "测试串.html"
    monkeypatch.setattr(gui, "create_exporter", Mock(return_value=exporter))

    gui.App.start(app, ["7001001"])
    gui.App._poll_export(app)

    gui.messagebox.askyesno.assert_not_called()
    gui.messagebox.showinfo.assert_not_called()
    gui.messagebox.showwarning.assert_called_once()
    title, body = gui.messagebox.showwarning.call_args.args
    assert "缺图" in title and "缺页" not in body
    assert ("跳过已有的非空文件" in body) == skip
    report, = artifacts_dir.glob("导出报告-*.txt")
    text = report.read_text(encoding="utf-8")
    assert "missing.jpg" in text and "缺页：" not in text
    assert report.name in body and "测试串.html" in body
    assert app._activity_state[2:5] == ("warn", 0, 1)
    for value in [body, app.progress_var.get(), app._activity_state[1], "\n".join(app.logs)]:
        assert "缺图 1 张" in value and "成功 1 / 1" not in value


def _retry_thread(number, title="同名", site="xdao"):
    post = make_post(number, f"{site} 正文 {number}", user_hash=str(number), is_po=True)
    return CachedThread(ThreadMeta(number, title, post.user_hash, 0, site=site), [post])


@pytest.fixture
def retry_export(partial_export):
    app, _ = partial_export
    app.start = lambda urls=None, **kwargs: gui.App.start(app, urls, **kwargs)
    fetch = gui.CachedThreadFetcher.return_value.fetch

    def run(*results, urls=None, fetched=None):
        fetch.reset_mock()
        fetch.side_effect = results
        if fetched is None:
            fetched = list(app._last_failed) if urls is None else urls
        if urls is None:
            gui.App.retry_failed(app)
        else:
            app.start(urls)
        gui.App._poll_export(app)
        assert [call.args[0] for call in fetch.call_args_list] == fetched
        assert not app._exporting

    return app, run


@pytest.mark.parametrize("failed", [0, 1])
@pytest.mark.parametrize("skip", [False, True])
def test_classic_retry_keeps_the_other_threads_file(retry_export, artifacts_dir, failed, skip):
    app, run = retry_export
    app.settings.skip_existing = skip
    original = artifacts_dir / "同名.txt"
    if skip:
        original.write_bytes(b"keep")
    urls = ["7001001", "7001002"]
    results = [_retry_thread(int(url)) for url in urls]
    retry, results[failed] = results[failed], OSError("抓取失败")
    run(*results, urls=urls)
    assert app._last_failed == [urls[failed]]
    before = original.read_bytes()

    run(retry)

    assert original.read_bytes() == before and not app._last_failed
    saved = artifacts_dir / f"No.{urls[failed]} 同名.txt"
    assert retry.posts[0].content in saved.read_text(encoding="utf-8")


@pytest.mark.parametrize("skip", [False, True])
def test_classic_rerun_keeps_names_when_a_different_thread_fails(retry_export, artifacts_dir, skip):
    app, run = retry_export
    app.settings.skip_existing = skip
    urls = ["7001001", "7001002"]
    run(OSError(), _retry_thread(7001002), urls=urls)
    assert app._last_failed == urls[:1]
    original = artifacts_dir / "同名.txt"
    before = original.read_bytes()

    run(_retry_thread(7001001), OSError(), urls=urls)

    assert app._last_failed == urls[1:]
    assert original.read_bytes() == before
    assert "正文 7001001" in (artifacts_dir / "No.7001001 同名.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("skip", [False, True])
def test_classic_rerun_keeps_names_after_lifting_a_cutoff(retry_export, artifacts_dir, skip):
    app, run = retry_export
    app.settings.skip_existing = skip
    urls = ["7001002", "7001001"]
    app.until_thread_id = lambda: 7001001
    run(_retry_thread(7001001), urls=urls, fetched=urls[1:])
    assert not app._last_failed

    app.until_thread_id = lambda: None
    run(_retry_thread(7001002), _retry_thread(7001001), urls=urls)

    assert not app._last_failed
    assert "正文 7001001" in (artifacts_dir / "同名.txt").read_text(encoding="utf-8")
    assert "正文 7001002" in (artifacts_dir / "No.7001002 同名.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("skip", [False, True])
def test_classic_rerun_uses_the_original_list_after_a_successful_retry(retry_export, artifacts_dir, skip):
    app, run = retry_export
    app.settings.skip_existing = skip
    urls = ["7001001", "7001002"]
    run(OSError(), _retry_thread(7001002), urls=urls)
    run(_retry_thread(7001001))
    assert not app._last_failed

    run(_retry_thread(7001001), _retry_thread(7001002), urls=urls)

    assert not app._last_failed
    assert {p.name for p in artifacts_dir.glob("*.txt")} == {"同名.txt", "No.7001001 同名.txt"}
    assert "正文 7001002" in (artifacts_dir / "同名.txt").read_text(encoding="utf-8")
    assert "正文 7001001" in (artifacts_dir / "No.7001001 同名.txt").read_text(encoding="utf-8")


def test_classic_retry_after_save_failure_keeps_the_reserved_name(retry_export, artifacts_dir):
    app, run = retry_export
    second = artifacts_dir / "No.7001002 同名.txt"
    second.write_bytes(b"keep")
    app.parse_hashes = lambda: ["7001001"]
    run(_retry_thread(7001001), _retry_thread(7001002), urls=["7001001", "7001002"])
    assert app._last_failed == ["7001002"] and second.read_bytes() == b"keep"
    first = artifacts_dir / "同名.txt"
    before = first.read_bytes()

    app.parse_hashes = lambda: []
    run(_retry_thread(7001002))

    assert first.read_bytes() == before and not app._last_failed
    assert "正文 7001002" in second.read_text(encoding="utf-8")


def test_classic_retry_remembers_earlier_rounds_and_distinguishes_sites(retry_export, artifacts_dir):
    app, run = retry_export
    urls = ["7001001", "7001002", "https://bog.ac/t/7001001"]
    run(_retry_thread(7001001), OSError(), OSError(), urls=urls)
    assert app._last_failed == urls[1:]
    run(_retry_thread(7001002), OSError())
    assert app._last_failed == urls[2:]
    run(_retry_thread(7001001, site="bog"))

    assert not app._last_failed
    assert "xdao 正文 7001001" in (artifacts_dir / "同名.txt").read_text(encoding="utf-8")
    assert "正文 7001002" in (artifacts_dir / "No.7001002 同名.txt").read_text(encoding="utf-8")
    assert "bog 正文 7001001" in (artifacts_dir / "B.No.7001001 同名.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("retry", [False, True])
def test_classic_start_failure_preserves_the_previous_retry_batch(retry_export, artifacts_dir, monkeypatch, retry):
    app, run = retry_export
    app._set_export_controls = lambda **kw: gui.App._set_export_controls(app, **kw)
    run(_retry_thread(7001001), OSError(), urls=["7001001", "7001002"])
    previous = app._export_batch
    original = artifacts_dir / "同名.txt"
    before = original.read_bytes()
    app.root.after = Mock()
    showerror = Mock()
    monkeypatch.setattr(gui.messagebox, "showerror", showerror)
    app.logs.clear()

    with monkeypatch.context() as patch:
        worker = Mock()
        worker.start.side_effect = RuntimeError("无法创建线程")
        patch.setattr(gui.threading, "Thread", Mock(return_value=worker))
        if retry:
            gui.App.retry_failed(app)
        else:
            app.start(["7001003"])

    assert app._last_failed == ["7001002"] and app._export_batch is previous
    assert not app._exporting and app._export_stop is None
    assert app.start_button.calls[-1][1]["text"] == "开始导出"
    assert app.retry_button.calls[-1][1]["state"] == "normal"
    assert app.progress_bar.calls[-1] == ("set_value", 0, 1)
    assert app._activity_state[2] == "danger"
    app.root.after.assert_not_called()
    assert app._export_queue.empty()
    assert not any(line.startswith(("开始导出", "重试 ")) for line in app.logs)
    showerror.assert_called_once()
    assert "无法创建线程" in showerror.call_args.args[1]
    assert any("启动失败" in line and "无法创建线程" in line for line in app.logs)

    run(_retry_thread(7001002))
    assert not app._last_failed and original.read_bytes() == before
    assert "正文 7001002" in (artifacts_dir / "No.7001002 同名.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("merge", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_classic_report_failure_does_not_reclassify_written_files(
    retry_export, artifacts_dir, monkeypatch, merge, partial,
):
    app, run = retry_export
    app.settings.merge_export = merge
    urls = ["7001001", "7001002", "7001003"]
    run(_retry_thread(7001001), OSError(), OSError(), urls=urls)
    app.until_thread_id = lambda: 7001002
    item = _retry_thread(7001002, title="另一个串")
    if partial:
        item.truncated = True
        item.failed_pages = [101]
    monkeypatch.setattr("xdao.ui.export.write_report", Mock(side_effect=RuntimeError("测试报告异常")))
    app.logs.clear()
    gui.messagebox.showwarning.reset_mock()
    run(item, fetched=urls[1:2])

    assert app._last_failed == urls[2:]
    assert any("正文 7001002" in path.read_text(encoding="utf-8") for path in artifacts_dir.glob("*.txt"))
    assert any("写入失败" in line and "测试报告异常" in line for line in app.logs)
    assert not any("失败清单" in line for line in app.logs)
    dialog = gui.messagebox.showwarning if partial else gui.messagebox.showinfo
    dialog.assert_called_once()
    _, body = dialog.call_args.args
    assert "仍有 1 项待重试" in body and "截止串号" in body
    assert ("第 101 页" in body) == partial
    assert "失败 1 个" not in body and "失败 1 个" not in app.progress_var.get()


@pytest.mark.parametrize("merge", [False, True])
def test_classic_retry_distinguishes_missing_pages_from_pending_inputs(retry_export, merge):
    app, run = retry_export
    app.settings.merge_export = merge
    urls = ["7001001", "7001002", "7001003"]
    run(OSError(), OSError(), OSError(), urls=urls)
    app.until_thread_id = lambda: 7001002
    item = _retry_thread(7001001)
    item.truncated = True
    item.failed_pages = [101]
    run(item, OSError(), fetched=urls[:2])

    assert app._last_failed == urls[1:]
    _, body = gui.messagebox.showwarning.call_args.args
    assert "第 101 页" in body and "失败 1 个" in body and "仍有 2 项待重试" in body
    assert "截止串号" in body and "重试失败项" in body and "开始导出" in body
    assert ("重新导出原来的全部串" if merge else "重新导出对应的串") in body
    assert "不会补齐" in body


@pytest.mark.parametrize("interruption", ["cancel", "cutoff"])
def test_classic_retry_keeps_unfinished_items_and_previous_files(retry_export, artifacts_dir, interruption):
    from xdao.cancel import ExportCancelled

    app, run = retry_export
    urls = ["7001001", "7001002", "7001003", "7001004"]
    run(_retry_thread(7001001), OSError(), OSError(), OSError(), urls=urls)
    if interruption == "cancel":
        run(_retry_thread(7001002), ExportCancelled(), fetched=urls[1:3])
        assert app.progress_bar.calls[-1] == ("set_value", 1, 3)
    else:
        app.until_thread_id = lambda: 7001001
        run(fetched=[])
        assert app._last_failed == urls[1:]
        app.until_thread_id = lambda: 7001002
        run(_retry_thread(7001002), fetched=urls[1:2])
        assert app.progress_bar.calls[-1] == ("set_value", 1, 1)
        app.until_thread_id = lambda: None

    assert app._last_failed == urls[2:]
    title, body = gui.messagebox.showinfo.call_args.args
    assert title == ("已取消导出" if interruption == "cancel" else "还有待重试项")
    assert ("截止串号" in body) == (interruption == "cutoff")
    for text in (body, app.progress_var.get(), app._activity_state[1], "\n".join(app.logs)):
        assert "仍有 2 项待重试" in text and "失败 0 个" not in text
    assert "重试失败项" in body and "开始导出" in body
    run(_retry_thread(7001003), _retry_thread(7001004))

    assert not app._last_failed
    for url in urls:
        name = "同名.txt" if url == urls[0] else f"No.{url} 同名.txt"
        assert f"正文 {url}" in (artifacts_dir / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("first_succeeds", [False, True])
def test_classic_retry_keeps_each_failed_occurrence_in_input_order(retry_export, artifacts_dir, first_succeeds):
    app, run = retry_export
    repeated = "7001002"
    deferred = "https://bog.ac/t/7001006"
    urls = [repeated, deferred, "7001001", "7001003", repeated, "7001005", repeated]
    run(*(OSError() for _ in urls), urls=urls)
    assert app._last_failed == urls

    # 第 2、6 行超过截止串号，第 3 行跳过已有文件。三条重复输入中只有一条成功。
    app.until_thread_id = lambda: 7001003
    app.settings.skip_existing = True
    existing = artifacts_dir / "已有.txt"
    existing.write_bytes(b"keep")
    first, second = OSError(), _retry_thread(7001002)
    if first_succeeds:
        first, second = second, first
    run(
        first, _retry_thread(7001001, "已有"), _retry_thread(7001003), second, OSError(),
        fetched=[repeated, "7001001", "7001003", repeated, repeated],
    )

    assert existing.read_bytes() == b"keep"
    assert app.progress_bar.calls[-1] == ("set_value", 3, 5)
    pending = [deferred, repeated] if first_succeeds else [repeated, deferred]
    assert app._last_failed == [*pending, "7001005", repeated]
    _, body = gui.messagebox.showwarning.call_args.args
    assert "失败 2 个" in body and "仍有 4 项待重试" in body and "截止串号" in body


@pytest.mark.parametrize("stage", ["fetch", "write"])
def test_classic_retry_keeps_all_unsaved_merge_inputs(retry_export, artifacts_dir, monkeypatch, stage):
    from xdao.cancel import ExportCancelled
    from xdao.exporters import TxtBuilder

    app, run = retry_export
    app.settings.merge_export = True
    urls = ["7001001", "https://www.nmbxd1.com/t/7001002", "7001003"]
    threads = [_retry_thread(number) for number in (7001001, 7001002, 7001003)]
    run(OSError(), OSError(), OSError(), urls=urls)
    if stage == "fetch":
        run(threads[0], OSError(), ExportCancelled())
    else:
        write = TxtBuilder.write_text

        def cancel_before_replace(builder, path, text):
            write(builder, path, text)
            app._export_stop.set()

        with monkeypatch.context() as patch:
            patch.setattr(TxtBuilder, "write_text", cancel_before_replace)
            run(*threads)

    assert not list(artifacts_dir.glob("*.txt")) and not list(artifacts_dir.glob("*.part"))
    assert app.progress_bar.calls[-1] == ("set_value", 0, 3)
    assert app._last_failed == urls
    _, body = gui.messagebox.showinfo.call_args.args
    assert "仍有 3 项待重试" in body and "重试失败项" in body
    run(*threads)

    assert not app._last_failed
    merged = (artifacts_dir / "同名 等 3 个串.txt").read_text(encoding="utf-8")
    assert all(thread.posts[0].content in merged for thread in threads)


def test_classic_retry_does_not_carry_old_or_cancelled_items_into_a_new_export(retry_export, artifacts_dir):
    from xdao.cancel import ExportCancelled

    app, run = retry_export
    run(_retry_thread(7001001), OSError(), urls=["7001001", "7001002"])
    assert app._last_failed == ["7001002"]
    run(_retry_thread(7001003), OSError(), ExportCancelled(), urls=["7001003", "7001004", "7001005"])

    assert app._last_failed == ["7001004"]
    assert "正文 7001003" in (artifacts_dir / "同名.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("new_batch", [False, True])
def test_classic_retry_names_are_local_to_the_batch_and_directory(retry_export, artifacts_dir, new_batch):
    app, run = retry_export
    run(_retry_thread(7001001), OSError(), urls=["7001001", "7001002"])
    assert app._last_failed == ["7001002"]
    if new_batch:
        run(_retry_thread(7001002), urls=["7001002"])
    else:
        app._output = artifacts_dir / "另一目录"
        run(_retry_thread(7001002))
        assert "正文 7001001" in (artifacts_dir / "同名.txt").read_text(encoding="utf-8")
    assert "正文 7001002" in (app._output / "同名.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("skip, title", [(False, "同名"), (False, "同名（未完整）"), (True, "同名")])
def test_classic_retry_protects_both_merge_names(retry_export, artifacts_dir, skip, title):
    app, run = retry_export
    app.settings.merge_export = True
    app.settings.skip_existing = skip
    original = artifacts_dir / "同名.txt"
    original.write_bytes(b"keep")
    run(_retry_thread(7001001), OSError(), urls=["7001001", "7001002"])
    assert app._last_failed == ["7001002"]
    partial = artifacts_dir / "同名（未完整）.txt"
    before = partial.read_bytes() if not skip else None

    run(_retry_thread(7001002, title))

    assert original.read_bytes() == b"keep" and not app._last_failed
    assert (partial.read_bytes() if partial.exists() else None) == before
    assert "正文 7001002" in (artifacts_dir / f"No.7001002 {title}.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("skip", [False, True])
def test_classic_retry_does_not_replace_or_reuse_the_batch_report(retry_export, artifacts_dir, skip):
    app, run = retry_export
    app.settings.merge_export = True
    app.settings.skip_existing = skip
    urls = ["7001001", "7001002", "7001003", "7001004"]
    run(OSError(), _retry_thread(7001002), OSError(), _retry_thread(7001004), urls=urls)
    report, = artifacts_dir.glob("导出报告-*.txt")
    before = report.read_bytes()

    app.until_thread_id = lambda: 7001001
    run(_retry_thread(7001001, report.stem), fetched=urls[:1])

    assert report.read_bytes() == before
    saved = artifacts_dir / f"No.7001001 {report.name}"
    assert "正文 7001001" in saved.read_text(encoding="utf-8")
    assert app._last_failed == ["7001003"]


@pytest.mark.parametrize("merge", [False, True])
@pytest.mark.parametrize("skip", [False, True])
def test_classic_retry_hint_uses_current_settings(partial_export, merge, skip):
    app, partial = partial_export
    app.settings.merge_export = merge
    app.settings.skip_existing = not skip
    gui.CachedThreadFetcher.return_value.fetch.side_effect = [partial, OSError("抓取失败")]
    gui.App.start(app, ["7001001", "7001002"])
    app.settings.skip_existing = skip
    gui.App._poll_export(app)

    gui.messagebox.showwarning.assert_called_once()
    _, body = gui.messagebox.showwarning.call_args.args
    assert ("跳过已有的非空文件" in body) == skip
    if skip:
        assert "关闭「跳过已有的非空文件」" in body
    assert ("重新导出原来的全部串" if merge else "重新导出对应的串") in body
    assert "「重试失败项」仅重新导出失败的串" in body


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("has_missing_pages", [False, True])
def test_classic_attributes_missing_images_to_files_without_double_counting(
    partial_export, artifacts_dir, monkeypatch, merged, has_missing_pages
):
    app, result = partial_export
    app.settings.merge_export = merged
    clean = SimpleNamespace(
        meta=SimpleNamespace(thread_id=7001003, title="另一串", po_hash="PO"),
        posts=[], reason="抓取完成", truncated=False,
    )
    gui.CachedThreadFetcher.return_value.fetch.side_effect = [result if has_missing_pages else clean, clean]
    exporter = Mock(supports_merge=True, last_skipped=False, missing_images=["a.jpg", "b.jpg", "a.jpg"])
    exporter.save.side_effect = [artifacts_dir / "第一串.html", artifacts_dir / "第二串.html"]
    exporter.save_many.return_value = artifacts_dir / "合订.html"
    monkeypatch.setattr(gui, "create_exporter", Mock(return_value=exporter))

    gui.App.start(app, ["7001001", "7001003"])
    gui.App._poll_export(app)

    gui.messagebox.askyesno.assert_not_called()
    gui.messagebox.showinfo.assert_not_called()
    gui.messagebox.showwarning.assert_called_once()
    title, body = gui.messagebox.showwarning.call_args.args
    # 合并文件只知道缺图总数。单个文件有缺图和缺页时，只扣一次。
    completed = 2 if merged and not has_missing_pages else 1
    assert app._activity_state[2:5] == ("warn", completed, 2)
    assert app.progress_bar.calls[-1] == ("set_value", completed, 2)
    assert "缺图" in title and ("缺页" in title) == has_missing_pages
    for value in [body, app.progress_var.get(), app._activity_state[1], "\n".join(app.logs)]:
        assert "缺图 2 张" in value and "成功 2 / 2" not in value
        assert ("1 个串缺页" in value) == has_missing_pages
        if merged:
            assert "合并文件缺图" in value and "个串缺图" not in value
    assert ("合订.html" if merged else "第一串.html") in body and "第二串.html" not in body


@pytest.mark.parametrize("cancelled", [False, True])
def test_classic_missing_images_stay_visible_after_other_errors(
    partial_export, artifacts_dir, monkeypatch, cancelled
):
    from xdao.cancel import ExportCancelled

    app, result = partial_export
    result.truncated = False
    result.retry_note = ""
    result.failed_pages = []
    exporter = Mock(last_skipped=False, missing_images=["a.jpg"])
    exporter.save.side_effect = [artifacts_dir / "先前.html", ExportCancelled() if cancelled else OSError()]
    monkeypatch.setattr(gui, "create_exporter", Mock(return_value=exporter))
    monkeypatch.setattr("xdao.ui.export.write_report", Mock(side_effect=OSError("磁盘已满")))
    gui.App.start(app, ["7001001", "7001003"])
    gui.App._poll_export(app)

    gui.messagebox.showwarning.assert_called_once()
    title, body = gui.messagebox.showwarning.call_args.args
    assert "缺图 1 张" in body and "先前.html" in body and "未能写入" in body
    assert app._activity_state[2:5] == ("warn", 0, 2)
    if cancelled:
        assert "已取消" in title and app._last_failed == []
    else:
        assert "失败 1 个" in body and app._last_failed == ["7001003"]


def test_classic_login_offer_includes_missing_images_in_the_same_dialog(
    partial_export, artifacts_dir, monkeypatch
):
    app, result = partial_export
    exporter = Mock(last_skipped=False, missing_images=["缺的图片.jpg"])
    exporter.save.return_value = artifacts_dir / "测试串（未完整）.html"
    monkeypatch.setattr(gui, "create_exporter", Mock(return_value=exporter))
    gui.App.start(app, ["7001001"])
    gui.App._poll_export(app)

    gui.messagebox.askyesno.assert_called_once()
    _, body = gui.messagebox.askyesno.call_args.args
    assert result.retry_note in body and "缺图 1 张" in body and "开始导出" in body
    assert app._activity_state[2:5] == ("warn", 0, 1)
    gui.messagebox.showwarning.assert_not_called()
    gui.messagebox.showinfo.assert_not_called()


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
        meta=SimpleNamespace(thread_id=7001001, title="测试串", po_hash="PO"),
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
    gui.App.start(app, ["7001001", "7001003"])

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
        meta=SimpleNamespace(thread_id=7001001, title="测试串", po_hash="PO"),
        posts=[], reason="抓取结束", retry_note=note, truncated=truncated,
    )
    monkeypatch.setattr(gui.CachedThreadFetcher, "fetch", lambda *a, **k: result)
    warnings, infos = [], []
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda title, msg: warnings.append(msg))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, msg: infos.append(msg))
    app = _fake_app(artifacts_dir)
    app.settings.userhash = "TESTHASH"
    app._finish = lambda *args: gui.App._finish(app, *args)

    gui.App.start(app, ["7001001"])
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
    note = "7001001：第 101 页与上一页重复。"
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
