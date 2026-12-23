"""监控与配置的测试（全部离线）。

产物统一写到工作区内已提交的 ``.test-artifacts``：
受限环境下运行时新建的目录不可写，所以这里显式建目录并复用，
不依赖 pytest 的 ``tmp_path``。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from tests.test_cache import build_three_page_api, make_page, make_reply
from xdao.client import XdaoError
from xdao.settings import (
    DEFAULT_RETRIES,
    DEFAULT_THROTTLE,
    DEFAULT_TIMEOUT,
    DEFAULT_WATCH_INTERVAL,
    AppSettings,
)
from xdao.watcher import WatchTarget, check_once, describe_targets, watch_forever

ARTIFACTS = Path(__file__).resolve().parent.parent / ".test-artifacts"


def workspace_dir(name: str) -> Path:
    """给一个用例准备干净的产物目录。

    每次调用都清空该目录：监控会往缓存里写"上次导出状态"，
    若沿用上一次运行的残留，用例之间会互相干扰。
    """
    import shutil

    base = ARTIFACTS / name
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True, exist_ok=True)
    return base


def prepare_dirs(name: str) -> tuple[Path, Path, Path]:
    """返回 (根目录, 导出目录, 缓存目录)，三者都已存在。"""
    base = workspace_dir(name)
    out = base / "out"
    cache = base / "cache"
    out.mkdir(exist_ok=True)
    cache.mkdir(exist_ok=True)
    return base, out, cache


# ---------- WatchTarget ----------


def test_watch_target_parses_thread_id():
    assert WatchTarget("https://www.nmbxd1.com/t/7001").thread_id == 7001
    assert WatchTarget("7001").thread_id == 7001
    assert WatchTarget("乱七八糟").thread_id is None
    assert WatchTarget("https://www.nmbxd1.com/t/7001").label == "7001"


def test_watch_target_round_trip():
    target = WatchTarget(
        url_or_id="https://www.nmbxd1.com/t/7001",
        scope="po",
        format_key="markdown",
        include_hashes=["abc", "def"],
    )
    again = WatchTarget.from_dict(target.to_dict())
    assert again.url_or_id == target.url_or_id
    assert again.scope == "po"
    assert again.format_key == "markdown"
    assert again.include_hashes == ["abc", "def"]
    assert again.thread_id == 7001


def test_watch_target_from_dict_defaults():
    target = WatchTarget.from_dict({})
    assert target.scope == "all"
    assert target.format_key == "html"
    assert target.include_hashes == []
    assert target.state == "unknown"


def test_describe_targets():
    assert describe_targets([]) == "未添加监控串"
    text = describe_targets([WatchTarget("7001"), WatchTarget("7002", format_key="epub")])
    assert "2 个串" in text
    assert "No.7001.html" in text
    assert "No.7002.epub" in text


# ---------- check_once ----------


def test_first_check_exports_and_writes_file():
    _, out, cache = prepare_dirs("watcher-first")
    api = build_three_page_api()
    target = WatchTarget("7001")

    result = check_once(api, target, out, cache_dir=cache)

    assert result.ok
    assert result.changed is True
    assert result.first_run is True
    assert result.total_posts == 7
    assert result.exported is not None and result.exported.exists()
    assert result.exported.suffix == ".html"
    assert target.exports == 1
    assert "已导出" in target.state


def test_second_check_costs_one_request_and_writes_nothing():
    _, out, cache = prepare_dirs("watcher-second")
    api = build_three_page_api()
    target = WatchTarget("7001")
    check_once(api, target, out, cache_dir=cache)

    api.requests.clear()
    result = check_once(api, target, out, cache_dir=cache)

    assert result.changed is False
    assert result.exported is None
    assert api.requests == [(7001, 1)]  # 没有新回复时只花一次请求
    assert "无更新" in target.state


def test_watch_restores_a_receipt_without_private_paths_or_post_bodies(artifacts_dir):
    from xdao.watcher import load_export_state

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    first = check_once(api, target, artifacts_dir, cache)
    again = WatchTarget.from_dict(target.to_dict())
    api.requests.clear()
    second = check_once(api, again, artifacts_dir, cache)
    assert second.ok and not second.changed and second.exported is None
    assert again.last_export_path == str(first.exported) and again.exports == 1
    assert api.requests == [(7001, 1)]
    state = json.dumps(load_export_state(cache, again), ensure_ascii=False)
    assert artifacts_dir.name not in state and "主帖正文" not in state and "测试串标题" not in state
    assert "last_export_path" not in again.to_dict()


@pytest.mark.parametrize("change", ["remove", "truncate", "directory"])
def test_watch_repairs_missing_output_without_claiming_new_replies(artifacts_dir, change):
    from xdao.watcher import notify_result

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    output = artifacts_dir
    first = check_once(api, target, output, cache)
    if change == "remove":
        first.exported.unlink()
    elif change == "truncate":
        first.exported.write_bytes(b"")
    else:
        output = artifacts_dir / "other"
    repaired = check_once(api, target, output, cache)
    assert repaired.ok and repaired.changed and repaired.exported.parent == output
    assert "回复 106" in repaired.exported.read_text(encoding="utf-8")
    assert repaired.new_posts == 0 and not repaired.first_run and "新增" not in target.state
    assert not notify_result(object(), repaired)
    assert not check_once(api, target, output, cache).changed


def test_watch_does_not_overwrite_another_scope_or_local_changes(artifacts_dir):
    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    full = WatchTarget("7001", format_key="txt")
    po = WatchTarget("7001", scope="po", format_key="txt")
    first = check_once(api, full, artifacts_dir, cache)
    other = check_once(api, po, artifacts_dir, cache)
    assert first.exported != other.exported
    assert "回复 101" in first.exported.read_text(encoding="utf-8")
    assert "回复 101" not in other.exported.read_text(encoding="utf-8")
    first.exported.write_bytes(b"my edited copy")
    rebuilt = check_once(api, full, artifacts_dir, cache)
    assert rebuilt.changed and first.exported.read_bytes() == b"my edited copy"
    assert rebuilt.exported not in {first.exported, other.exported}
    for target in (full, po):
        assert not check_once(api, WatchTarget.from_dict(target.to_dict()), artifacts_dir, cache).changed


def test_watch_each_format_detects_edits_already_in_shared_cache(artifacts_dir):
    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    targets = [WatchTarget("7001", format_key=key) for key in ("html", "txt")]
    for target in targets:
        assert check_once(api, target, artifacts_dir, cache).ok
    api.pages[1]["content"] = "更正后的主帖"
    for target in targets:
        updated = check_once(api, target, artifacts_dir, cache)
        assert updated.ok and updated.changed and updated.edited_posts == 1
        assert "更正后的主帖" in updated.exported.read_text(encoding="utf-8")
        assert updated.new_posts == 0 and "新增" not in target.state


def test_watch_filtered_out_reply_does_not_trigger_rewrite(artifacts_dir):
    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", scope="po")
    assert check_once(api, target, artifacts_dir, cache).changed
    api.pages[1]["Replies"][0]["content"] = "路人编辑"
    second = check_once(api, target, artifacts_dir, cache)
    assert second.ok and not second.changed and not second.edited_posts
    api.pages[1]["title"] = "更正标题"
    assert check_once(api, target, artifacts_dir, cache).changed


def test_watch_retries_edit_after_save_failed_and_cache_advanced(artifacts_dir, monkeypatch):
    from xdao.exporters import TxtBuilder

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    first = check_once(api, target, artifacts_dir, cache)
    api.pages[1]["content"] = "校订后"

    def fail(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(TxtBuilder, "save", fail)
        assert not check_once(api, target, artifacts_dir, cache).ok
    assert target.exports == 1 and "校订后" not in first.exported.read_text(encoding="utf-8")
    retry = check_once(api, target, artifacts_dir, cache)
    assert retry.ok and retry.edited_posts == 1 and retry.exported == first.exported
    assert "校订后" in first.exported.read_text(encoding="utf-8")


@pytest.mark.parametrize("key,redo", [("html", True), ("epub", True), ("txt", False)])
def test_watch_rebuilds_only_for_relevant_layout_changes(artifacts_dir, key, redo):
    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key=key)
    assert check_once(api, target, artifacts_dir, cache, font_size=14).ok
    second = check_once(api, target, artifacts_dir, cache, font_size=17)
    assert second.ok and second.changed is redo and not second.new_posts
    assert not check_once(api, target, artifacts_dir, cache, font_size=17).changed


@pytest.mark.parametrize("existing_html", [True, False])
def test_watch_pdf_fallback_is_not_a_successful_pdf(artifacts_dir, monkeypatch, existing_html):
    from xdao.exporters import pdf
    from xdao.pdf_opts import PdfOptions

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="pdf")
    html = artifacts_dir / "测试串标题.html"
    if existing_html:
        html.write_bytes(b"keep html")

    def render(html, output_pdf, **kwargs):
        if not ready:
            raise pdf.PdfError("not ready")
        Path(output_pdf).write_bytes(b"%PDF-1.4")
        return Path(output_pdf)

    monkeypatch.setattr(pdf, "render_html_to_pdf", render)
    ready = False
    failed = check_once(api, target, artifacts_dir, cache)
    assert not failed.ok and not failed.changed and target.exports == 0
    if existing_html:
        assert html.read_bytes() == b"keep html"
    else:
        assert html.is_file()
    ready = True
    retry = check_once(api, target, artifacts_dir, cache)
    assert retry.ok and retry.first_run and retry.exported.suffix == ".pdf"
    assert not check_once(api, target, artifacts_dir, cache, pdf_options=PdfOptions()).changed
    assert check_once(api, target, artifacts_dir, cache, pdf_options=PdfOptions(paper="a3")).changed


@pytest.mark.parametrize("broken", [b"\xff", b'{"posts":[],"exports":"bad"}'])
def test_corrupt_receipt_cannot_block_future_checks(artifacts_dir, broken):
    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    assert check_once(api, target, artifacts_dir, cache).ok
    next((cache / "watch").glob("*.json")).write_bytes(broken)
    assert check_once(api, target, artifacts_dir, cache).ok
    assert not check_once(api, target, artifacts_dir, cache).changed


def test_first_watch_never_notifies_even_with_a_cold_cache(artifacts_dir):
    from xdao.watcher import notify_result

    first = check_once(build_three_page_api(), WatchTarget("7001"), artifacts_dir, artifacts_dir / "cache")
    assert first.first_run and first.total_posts == 7
    first.new_posts = 7  # 旧调用方也可能把冷缓存的全部楼层报为新增。
    assert not notify_result(object(), first)


def test_watch_reuses_in_memory_receipt_when_state_cannot_be_written(artifacts_dir):
    cache = artifacts_dir / "cache"
    cache.mkdir()
    (cache / "watch").write_bytes(b"not a directory")
    target = WatchTarget("7001", format_key="txt")
    api = build_three_page_api()
    first = check_once(api, target, artifacts_dir, cache)
    assert first.ok and not check_once(api, target, artifacts_dir, cache).changed
    target.scope = "po"
    other = check_once(api, target, artifacts_dir, cache)
    assert other.first_run and other.exported != first.exported
    assert "回复 101" in first.exported.read_text(encoding="utf-8")


def test_watch_keeps_old_file_when_upgrading_a_legacy_record(artifacts_dir):
    from xdao.watcher import save_export_state

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    save_export_state(cache, target, 7, 4)
    old = artifacts_dir / "测试串标题.txt"
    old.write_bytes(b"previous export")
    upgraded = check_once(api, target, artifacts_dir, cache)
    assert upgraded.ok and not upgraded.first_run and not upgraded.new_posts
    assert target.exports == 5 and upgraded.exported != old and old.read_bytes() == b"previous export"
    assert not check_once(api, target, artifacts_dir, cache).changed


def test_watch_both_formats_count_new_posts_after_first_cache_refresh(artifacts_dir):
    from unittest.mock import Mock

    from xdao.watcher import notify_result

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    targets = [WatchTarget("7001", format_key=key) for key in ("html", "txt")]
    notifier = Mock()
    for target in targets:
        assert check_once(api, target, artifacts_dir, cache).ok
    api.pages[1]["ReplyCount"] = api.pages[3]["ReplyCount"] = 7
    api.pages[3]["Replies"].append(make_reply(107))
    for target in targets:
        updated = check_once(api, target, artifacts_dir, cache)
        assert updated.new_posts == 1 and notify_result(notifier, updated)
        assert not notify_result(notifier, check_once(api, target, artifacts_dir, cache))
    assert notifier.notify.call_count == 2


def test_watch_receipt_is_atomic_even_if_replacement_fails(artifacts_dir, monkeypatch):
    from xdao.watcher import load_export_state, save_export_state

    target = WatchTarget("7001")
    save_export_state(artifacts_dir, target, 7, 1)
    old = load_export_state(artifacts_dir, target)

    def fail(*args):
        raise OSError("locked")

    monkeypatch.setattr("os.replace", fail)
    save_export_state(artifacts_dir, target, 8, 2)
    assert load_export_state(artifacts_dir, WatchTarget("7001")) == old
    assert not list((artifacts_dir / "watch").glob("*.part"))


def test_check_detects_new_replies_and_reexports():
    _, out, cache = prepare_dirs("watcher-new")
    api = build_three_page_api()
    target = WatchTarget("7001")
    check_once(api, target, out, cache_dir=cache)

    # 服务器上多了 2 条回复 → 出现第 4 页
    api.pages[1] = make_page(
        7001, 1, [make_reply(101), make_reply(102)], reply_count=8, page_count=4
    )
    api.pages[4] = make_page(
        7001, 4, [make_reply(107), make_reply(108)], reply_count=8, page_count=4
    )

    result = check_once(api, target, out, cache_dir=cache)

    assert result.changed is True
    assert result.new_posts == 2
    assert result.edited_posts == 0  # 老楼层没被改，不应误报
    assert result.first_run is False
    assert result.total_posts == 9
    assert result.exported is not None
    assert target.exports == 2
    assert "新增" in target.state


def test_missing_page_preserves_previous_export_until_recovered(artifacts_dir, monkeypatch):
    from tests.test_cache import FlakyApi
    from xdao.cache import CachedThreadFetcher
    from xdao.watcher import load_export_state, notify_result

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt")
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    first = check_once(api, target, out, cache_dir=cache)
    original = first.exported.read_bytes()
    previous = load_export_state(cache, target)
    api.pages[1].update(PageCount=5, ReplyCount=10)
    for n in (4, 5):
        api.pages[n] = make_page(7001, n, [make_reply(99 + n * 2), make_reply(100 + n * 2)], reply_count=10, page_count=5)
    failed = check_once(FlakyApi(api.pages, {4: 99}), target, out, cache_dir=cache)
    assert not failed.ok and "第 4 页" in failed.error and "未导出" in failed.error
    assert not failed.changed and not failed.exported and not notify_result(object(), failed)
    assert first.exported.read_bytes() == original and target.exports == 1
    assert load_export_state(cache, target) == previous
    result = check_once(api, target, out, cache_dir=cache)
    assert result.ok and result.changed and target.exports == 2 and not target.last_error
    assert "回复 107" in result.exported.read_text(encoding="utf-8")
    assert "回复 110" in result.exported.read_text(encoding="utf-8")


def test_failed_tail_refresh_retries_even_after_cache_count_advanced(artifacts_dir, monkeypatch):
    from tests.test_cache import FlakyApi
    from xdao.cache import CachedThreadFetcher, ThreadCache

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt")
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    path = check_once(api, target, out, cache_dir=cache).exported
    page = ThreadCache.load(cache, 7001).page_path(3)
    original, old_page = path.read_bytes(), page.read_bytes()
    api.pages[1]["ReplyCount"] = 7
    api.pages[3]["ReplyCount"] = 7
    api.pages[3]["Replies"].append(make_reply(107))
    failure = check_once(FlakyApi(api.pages, {3: 99}), target, out, cache_dir=cache)
    assert not failure.ok and "第 3 页" in failure.error
    assert path.read_bytes() == original and page.read_bytes() == old_page
    api.requests.clear()
    success = check_once(api, target, out, cache_dir=cache)
    assert api.requests == [(7001, 1), (7001, 3)] and success.new_posts == 1
    assert success.ok and success.changed and "回复 107" in success.exported.read_text(encoding="utf-8")
    assert target.exports == 2


def test_watch_preserves_the_last_export_while_tail_data_lags(artifacts_dir, monkeypatch):
    from xdao.cache import CachedThreadFetcher

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = build_three_page_api()
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    path = check_once(api, target, out, cache_dir=cache).exported
    original = path.read_bytes()

    api.pages[3]["Replies"] = [make_reply(105)]
    verified = check_once(api, target, out, cache_dir=cache, verify_cached=True)
    assert verified.ok and not verified.changed and verified.total_posts == 7
    assert path.read_bytes() == original and target.exports == 1

    api.pages[1]["ReplyCount"] = api.pages[3]["ReplyCount"] = 7
    api.pages[3]["Replies"].append(make_reply(106))
    stale = check_once(api, target, out, cache_dir=cache)
    assert not stale.ok and "第 3 页" in stale.error
    assert path.read_bytes() == original and target.exports == 1

    api.pages[3]["Replies"].append(make_reply(107))
    recovered = check_once(api, target, out, cache_dir=cache)
    assert recovered.ok and recovered.new_posts == 1 and target.exports == 2
    assert "回复 107" in path.read_text(encoding="utf-8")


def test_first_incomplete_watch_does_not_publish_a_partial_file(artifacts_dir, monkeypatch):
    from tests.test_cache import FlakyApi
    from xdao.cache import CachedThreadFetcher

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = FlakyApi(build_three_page_api().pages, {2: 99})
    target = WatchTarget("7001", format_key="txt")
    result = check_once(api, target, artifacts_dir, cache_dir=artifacts_dir / "cache")
    assert not result.ok and "第 2 页" in result.error and not result.changed
    assert not list(artifacts_dir.glob("*.txt")) and not target.exports
    assert not (artifacts_dir / "cache/watch").exists()


def test_watch_retries_unexpected_early_end_instead_of_publishing(artifacts_dir):
    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt")
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    replies = api.pages[2].pop("Replies")
    failed = check_once(api, target, out, cache_dir=cache, page_workers=1)
    assert not failed.ok and not failed.exported and "未导出" in failed.error
    api.pages[2]["Replies"] = replies
    recovered = check_once(api, target, out, cache_dir=cache, page_workers=1)
    assert recovered.ok and recovered.total_posts == 7 and recovered.first_run


def test_explicit_page_limit_is_not_a_watch_failure(artifacts_dir):
    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt", max_pages=2)
    result = check_once(api, target, artifacts_dir, cache_dir=artifacts_dir / "cache")
    assert result.ok and result.exported.is_file() and result.total_posts == 5
    assert api.requests == [(7001, 1), (7001, 2)]


def test_check_respects_format_and_scope():
    _, out, cache = prepare_dirs("watcher-format")
    api = build_three_page_api()
    target = WatchTarget("7001", scope="po", format_key="markdown")

    result = check_once(api, target, out, cache_dir=cache)

    assert result.exported is not None
    assert result.exported.suffix == ".md"
    text = result.exported.read_text(encoding="utf-8")
    # 只抓 PO：主帖在内，普通回复不在
    assert "主帖正文" in text
    assert "回复 101" not in text


def test_check_reports_api_error():
    base = workspace_dir("watcher-error")
    api = build_three_page_api()

    def boom(thread_id: int, page: int = 1):
        raise XdaoError("接口挂了")

    api.fetch_thread_page = boom  # type: ignore[method-assign]
    target = WatchTarget("7001")

    result = check_once(api, target, base / "out", cache_dir=base / "cache")

    assert result.ok is False
    assert "接口挂了" in result.error
    assert target.state == "出错"
    assert target.last_error == "接口挂了"
    assert target.exports == 0


def test_check_reports_empty_scope_without_exporting():
    base = workspace_dir("watcher-empty")
    out = base / "out"
    out.mkdir(exist_ok=True)
    api = build_three_page_api()
    target = WatchTarget("7001", include_hashes=["不存在的饼干"])

    result = check_once(api, target, out, cache_dir=base / "cache")

    assert result.ok is False
    assert "没有楼层" in result.error
    assert result.exported is None
    assert target.state == "无内容"


# ---------- watch_forever ----------


def test_cancel_watch_during_first_page_stops_before_next_request(artifacts_dir, monkeypatch):
    api = build_three_page_api()
    original = api.fetch_thread_page
    stopped = threading.Event()
    results = []
    target = WatchTarget("7001")

    def fetch(*args, **kwargs):
        page = original(*args, **kwargs)
        stopped.set()
        return page

    monkeypatch.setattr(api, "fetch_thread_page", fetch)
    watch_forever(api, [target], artifacts_dir, interval=15, cache_dir=artifacts_dir / "cache",
                  stop_event=stopped, on_result=results.append, page_workers=1)
    assert api.requests == [(7001, 1)]
    assert not results and not list(artifacts_dir.glob("*.html"))
    assert target.exports == 0 and target.last_error == "" and target.last_check == 0


def test_cancel_one_check_before_start_does_not_touch_cache_or_network(artifacts_dir):
    from xdao.cancel import ExportCancelled

    api = build_three_page_api()
    stopped = threading.Event()
    stopped.set()
    with pytest.raises(ExportCancelled):
        check_once(api, WatchTarget("7001"), artifacts_dir, cache_dir=artifacts_dir / "cache", stop_event=stopped)
    assert not api.requests and not list(artifacts_dir.iterdir())


def test_cancel_watch_during_save_keeps_previous_export_state(artifacts_dir, monkeypatch):
    from xdao import cancel, watcher

    api = build_three_page_api()
    stopped = threading.Event()
    target = WatchTarget("7001", exports=3)
    cache = artifacts_dir / "cache"
    watcher.save_export_state(cache, target, 6, 3)
    received = []

    class Exporter:
        def save(self, *args, **kwargs):
            stopped.set()
            cancel.check(stopped)

    def exporter(*args, **kwargs):
        received.append(kwargs.get("stop"))
        return Exporter()

    monkeypatch.setattr(watcher, 'create_exporter', exporter)
    with pytest.raises(cancel.ExportCancelled):
        check_once(api, target, artifacts_dir, cache_dir=cache, stop_event=stopped)
    assert received == [stopped]
    assert target.exports == 3 and not target.last_error
    assert watcher.load_export_state(cache, target)["posts"] == 6


def test_watch_forever_returns_immediately_when_stopped():
    base = workspace_dir("watcher-stopped")
    api = build_three_page_api()
    event = threading.Event()
    event.set()
    results: list = []

    watch_forever(
        api,
        [WatchTarget("7001")],
        base / "out",
        interval=15,
        stop_event=event,
        cache_dir=base / "cache",
        on_result=results.append,
    )

    assert results == []
    assert api.requests == []  # 已停止时不发请求


def test_watch_forever_calls_back_per_target():
    _, out, cache = prepare_dirs("watcher-loop")
    api = build_three_page_api()
    event = threading.Event()
    results: list = []

    def on_result(result) -> None:
        results.append(result)
        if len(results) >= 2:
            event.set()  # 两个串各检查一次后收工

    watch_forever(
        api,
        [WatchTarget("7001"), WatchTarget("7001", format_key="txt")],
        out,
        interval=15,
        stop_event=event,
        cache_dir=cache,
        on_result=on_result,
    )

    assert len(results) == 2
    assert {r.exported.suffix for r in results if r.exported} == {".html", ".txt"}


def test_watch_forever_survives_callback_exception():
    _, out, cache = prepare_dirs("watcher-callback")
    api = build_three_page_api()
    event = threading.Event()

    def bad_callback(_result) -> None:
        event.set()
        raise RuntimeError("回调炸了")

    # 回调异常不应冒泡出来中断监控
    watch_forever(
        api,
        [WatchTarget("7001")],
        out,
        interval=15,
        stop_event=event,
        cache_dir=cache,
        on_result=bad_callback,
    )
    assert event.is_set()


# ---------- AppSettings ----------


def make_settings(name: str) -> AppSettings:
    base = workspace_dir("settings")
    path = base / f"{name}.json"
    path.unlink(missing_ok=True)
    return AppSettings(_path=path)


def test_settings_round_trip():
    settings = make_settings("round-trip")
    settings.userhash = "abc123"
    settings.output_dir = "D:/导出"
    settings.proxy = "http://127.0.0.1:7890"
    settings.timeout = 33.0
    settings.retries = 5
    settings.throttle = 0.5
    settings.format_key = "epub"
    settings.scope = "po"
    settings.filename_template = "[{id}] {title}"
    settings.include_hashes = "aaa bbb"
    settings.use_cache = False
    settings.cache_dir = "D:/cache"
    settings.watch_interval = 120.0
    settings.verify_cached = True
    settings.watch_targets = [WatchTarget("7001").to_dict()]
    settings.save()

    # 用同一份文件重新加载
    again = AppSettings(_path=settings.config_path)
    again._apply(json.loads(settings.config_path.read_text(encoding="utf-8")))

    assert again.userhash == "abc123"
    assert again.output_dir == "D:/导出"
    assert again.proxy == "http://127.0.0.1:7890"
    assert again.timeout == 33.0
    assert again.retries == 5
    assert again.throttle == 0.5
    assert again.format_key == "epub"
    assert again.scope == "po"
    assert again.filename_template == "[{id}] {title}"
    assert again.include_hashes == "aaa bbb"
    assert again.use_cache is False
    assert again.cache_dir == "D:/cache"
    assert again.watch_interval == 120.0
    assert again.verify_cached is True
    assert again.watch_targets == [WatchTarget("7001").to_dict()]


def test_settings_load_ignores_corrupt_file():
    settings = make_settings("corrupt")
    settings.config_path.write_text("{ 坏掉的 JSON", encoding="utf-8")

    loaded = AppSettings(_path=settings.config_path)
    loaded._apply({})  # 模拟 load() 在解析失败后的行为

    assert loaded.timeout == DEFAULT_TIMEOUT
    assert loaded.userhash is None


def test_settings_apply_rejects_bad_values():
    settings = make_settings("bad-values")
    settings._apply(
        {
            "timeout": "abc",
            "retries": -3,
            "throttle": 0,
            "watch_interval": None,
            "watch_targets": "不是列表",
        }
    )
    assert settings.timeout == DEFAULT_TIMEOUT
    assert settings.retries == DEFAULT_RETRIES
    assert settings.throttle == DEFAULT_THROTTLE
    assert settings.watch_interval == DEFAULT_WATCH_INTERVAL
    assert settings.watch_targets == []


def test_settings_round_trips_the_theme():
    settings = make_settings("theme")
    settings.theme_name = "dark"
    settings.save()

    again = AppSettings(_path=settings.config_path)
    again._apply(json.loads(settings.config_path.read_text(encoding="utf-8")))

    assert again.theme_name == "dark"


def test_settings_rejects_an_unknown_theme():
    """写了不认识的名字就当没写：界面上不该出现一个空白选项。"""
    settings = make_settings("theme-bad")
    settings._apply({"theme": "彩虹色"})

    assert settings.theme_name == "light"
    # 缺字段时也要给默认值（老配置文件里没有 theme 这一项）
    settings._apply({})
    assert settings.theme_name == "light"



def test_settings_save_is_quiet_on_failure():
    # 指向一个不可能的路径，save() 不应抛异常
    settings = AppSettings(_path=Path("Z:/不存在的盘/xdao/config.json"))
    settings.save()


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", []),
        ("aaa", ["aaa"]),
        ("aaa bbb", ["aaa", "bbb"]),
        ("aaa,bbb", ["aaa", "bbb"]),
        ("aaa, bbb\nccc", ["aaa", "bbb", "ccc"]),
        ("aaa aaa", ["aaa"]),
        ("  ", []),
    ],
)
def test_parse_hashes(raw, expected):
    assert make_settings("parse").parse_hashes(raw) == expected


def test_resolved_cache_dir_prefers_explicit_setting():
    settings = make_settings("cache-dir")
    assert settings.resolved_cache_dir("D:/out") == Path("D:/out") / ".cache"
    settings.cache_dir = "D:/mycache"
    assert settings.resolved_cache_dir("D:/out") == Path("D:/mycache")


# ---------- PDF 选项要一路传到监控用的导出器 ----------
#
# 起因：v0.8.0 给 PDF 加了纸张/边距设置，但串监控那条路没接上 ——
# 用户在设置里选了 A3、无边距，手动导出对、后台监控导出的却还是默认纸张。
# 这类「只有一条路接上了」的漏洞靠查看不出来，所以用契约断言钉住。


def test_check_once_hands_pdf_options_and_browser_to_the_exporter(monkeypatch):
    """监控导出 PDF 时，设置里的纸张/边距与浏览器路径必须传下去。

    渲染换成假件：真渲染要**启动浏览器**，而这条用例验的是「设置有没有一路传到渲染层」，
    与浏览器起不起得来无关。运行环境渲染由 `tests/test_pdf_render.py` 在
    `XDAO_PDF_TEST=1` 时单独跑（2026-10-02：这条用例在 CI 上因为浏览器起不来红过一次，
    日志是 `CdpError: 等了 60 秒还没等到 Chrome 的调试端口`）。
    """
    import xdao.watcher as watcher_module
    from xdao.exporters import pdf as pdf_module
    from xdao.pdf_opts import PdfOptions

    _, out, cache = prepare_dirs("watcher-pdf-options")
    api = build_three_page_api()
    target = WatchTarget("7001", format_key="pdf")
    options = PdfOptions(paper="a3", margin="none")
    seen: list[dict] = []
    rendered: list[dict] = []
    real_create = watcher_module.create_exporter

    def spy_create(*args, **kwargs):
        seen.append(kwargs)
        return real_create(*args, **kwargs)

    def fake_render(html, output_pdf, **kwargs):
        rendered.append(kwargs)
        Path(output_pdf).write_bytes(b"%PDF-1.4 fake\n")
        return Path(output_pdf)

    monkeypatch.setattr(watcher_module, "create_exporter", spy_create)
    monkeypatch.setattr(pdf_module, "render_html_to_pdf", fake_render)

    result = check_once(
        api,
        target,
        out,
        cache_dir=cache,
        browser_path="C:/假的浏览器.exe",
        pdf_options=options,
    )

    assert result.ok, result.error
    assert len(seen) == 1, "监控没有走到导出那一步"
    assert seen[0]["browser_path"] == "C:/假的浏览器.exe"
    assert seen[0]["pdf_options"] is options
    assert rendered and rendered[0]["browser_path"] == "C:/假的浏览器.exe"
    assert rendered[0]["options"] is options


def test_check_once_defaults_keep_the_old_behaviour(monkeypatch):
    """不传这两项时不能凭空多出参数 —— 老调用方（含测试）必须照常工作。"""
    import xdao.watcher as watcher_module

    _, out, cache = prepare_dirs("watcher-pdf-default")
    api = build_three_page_api()
    seen: list[dict] = []
    real_create = watcher_module.create_exporter

    def spy_create(*args, **kwargs):
        seen.append(kwargs)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(watcher_module, "create_exporter", spy_create)

    check_once(api, WatchTarget("7001"), out, cache_dir=cache)

    assert seen[0]["browser_path"] is None
    assert seen[0]["pdf_options"] is None


def test_check_once_passes_target_max_pages_to_the_fetcher(monkeypatch):
    """监控的「最多页数」以前没接上：勾了 2 页，后台每轮还是把整串抓完。

    现在每个目标自己记着页数上限（0＝不限），check_once 必须把它交给抓取层。
    """
    import xdao.watcher as watcher_module

    _, out, cache = prepare_dirs("watcher-max-pages")
    api = build_three_page_api()
    calls: list[dict] = []
    real_fetcher = watcher_module.CachedThreadFetcher

    class SpyFetcher(real_fetcher):
        def fetch(self, *args, **kwargs):
            calls.append(kwargs)
            return super().fetch(*args, **kwargs)

    monkeypatch.setattr(watcher_module, "CachedThreadFetcher", SpyFetcher)

    assert check_once(api, WatchTarget("7001", max_pages=2), out, cache_dir=cache).ok
    assert calls[0]["max_pages"] == 2

    # 老目标（没设过上限）＝ 0，抓取层按「不限」处理，不会凭空截断整串
    assert check_once(api, WatchTarget("7001"), out, cache_dir=cache).ok
    assert calls[1]["max_pages"] == 0


def test_watch_target_max_pages_roundtrips_through_dict():
    """页数上限要跟着列表一起存盘/读回，重开程序不能丢。"""
    target = WatchTarget("7001", max_pages=3)
    again = WatchTarget.from_dict(target.to_dict())
    assert again.max_pages == 3


def test_watch_forever_passes_pdf_options_into_every_check(monkeypatch):
    """后台循环的每一轮检查都要带上 PDF 选项与浏览器路径。"""
    import xdao.watcher as watcher_module
    from xdao.pdf_opts import PdfOptions

    base = workspace_dir("watcher-loop-pdf")
    empty = watcher_module.WatchResult(target=WatchTarget("7001"))
    calls: list[dict] = []
    event = threading.Event()

    def fake_check(*args, **kwargs):
        calls.append(kwargs)
        event.set()  # 检查一次就收工
        return empty

    monkeypatch.setattr(watcher_module, "check_once", fake_check)
    options = PdfOptions(paper="a4", scale=1.2)

    watch_forever(
        build_three_page_api(),
        [WatchTarget("7001", format_key="pdf")],
        base / "out",
        interval=15,
        stop_event=event,
        cache_dir=base / "cache",
        browser_path="D:/浏览器.exe",
        pdf_options=options,
    )

    assert calls, "监控一轮都没跑"
    assert all(call["browser_path"] == "D:/浏览器.exe" for call in calls)
    assert all(call["pdf_options"] is options for call in calls)


# ---------- Site namespaces and legacy watch records ----------


def test_watch_target_keeps_the_legacy_xdao_record_and_key() -> None:
    from xdao.watcher import target_key

    target = WatchTarget("12345678")
    assert target.to_dict() == {
        "url_or_id": "12345678", "scope": "all", "format_key": "html",
        "hashes": [], "image_mode": "embed", "max_pages": 0,
    }
    assert target_key(target) == "12345678-all-html-embed--"
    assert target.resolved_site == "xdao"


def test_watch_target_isolates_bog_and_xdao_with_the_same_id() -> None:
    from xdao.watcher import target_key

    xdao = WatchTarget("12345678")
    bog = WatchTarget("https://bog.ac/t/12345678/2")
    assert bog.thread_id == xdao.thread_id == 12345678
    assert bog.resolved_site == "bog"
    assert bog.label != xdao.label
    assert "12345678" in bog.label
    assert target_key(bog) == "bog_12345678-all-html-embed--"
    assert target_key(bog) != target_key(xdao)


def test_watch_target_roundtrips_an_explicit_bog_numeric_id() -> None:
    target = WatchTarget("12345678", site="bog")
    record = target.to_dict()
    assert record["site"] == "bog"
    restored = WatchTarget.from_dict(json.loads(json.dumps(record)))
    assert restored.thread_id == 12345678
    assert restored.resolved_site == "bog"
    assert restored.site == "bog"


def test_watch_export_states_are_isolated_by_site(tmp_path: Path) -> None:
    from xdao.watcher import load_export_state, save_export_state

    xdao = WatchTarget("12345678")
    bog = WatchTarget("12345678", site="bog")
    save_export_state(tmp_path, xdao, posts=4, exports=1)
    save_export_state(tmp_path, bog, posts=8, exports=2)
    assert load_export_state(tmp_path, xdao)["posts"] == 4
    assert load_export_state(tmp_path, bog)["posts"] == 8
    assert (tmp_path / "watch" / "12345678-all-html-embed--.json").is_file()
    assert (tmp_path / "watch" / "bog_12345678-all-html-embed--.json").is_file()


def test_check_once_preserves_bog_site_into_fetching_and_exporting(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    import xdao.watcher as watcher_module
    from xdao.client import Post

    calls = []
    seen = []
    post = Post(12345678, "PO", "name", "title", "content", "now", "", "", 0)

    class Fetcher:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, value, **kwargs):
            calls.append((value, kwargs))
            return SimpleNamespace(
                meta=SimpleNamespace(thread_id=12345678, title="title", po_hash="PO", site="bog"),
                posts=[post], new_posts=1, edited_posts=0, reason="new", changed=True,
            )

    class Exporter:
        def save(self, thread, *args, **kwargs):
            seen.append(thread)
            return tmp_path / "bog.html"

    monkeypatch.setattr(watcher_module, "CachedThreadFetcher", Fetcher)
    monkeypatch.setattr(watcher_module, "create_exporter", lambda *args, **kwargs: Exporter())
    target = WatchTarget("12345678", site="bog")
    result = check_once(object(), target, tmp_path, cache_dir=tmp_path / "cache")
    assert result.ok, result.error
    assert calls[0][1]["site"] == "bog"
    assert seen[0].site == "bog"
