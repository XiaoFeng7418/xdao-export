"""监控与配置的离线测试。测试文件保存在工作区的 .test-artifacts 目录中。"""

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
    """重建用例目录，防止上次导出的监控记录影响本次增量判断。"""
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
    assert WatchTarget("7001", max_pages=1).rule_label == "No.7001（最多 1 页）"
    assert WatchTarget("https://bog.ac/t/7001").rule_label == "B岛 7001"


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
    assert api.requests == [(7001, 1)]  # 回复数未变时只请求首页
    assert "无更新" in target.state


@pytest.mark.parametrize("fail_refresh", [False, True])
def test_watch_rebuilds_stale_pages_after_reenabling_cache(artifacts_dir, monkeypatch, fail_refresh):
    from tests.test_cache import FlakyApi
    from xdao.cache import CachedThreadFetcher, ThreadCache
    from xdao.watcher import load_export_state

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt")
    first = check_once(api, target, out, cache)
    assert first.ok and first.first_run
    original = {p: p.read_bytes() for folder in ("pages", "threads") for p in (cache / folder).rglob("*.json")}
    assert len(original) == 4

    # 回复数和末页不变，只有中间页的正文被编辑。
    api.pages[2]["Replies"][0]["content"] = "第二页已修订"
    api.requests.clear()
    open_file = Path.open

    def guard_pages(path, *args, **kwargs):
        if cache / "pages" in path.parents or cache / "threads" in path.parents:
            pytest.fail(f"关闭分页缓存后仍访问了 {path}")
        return open_file(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", guard_pages)
        edited = check_once(api, target, out, cache, use_cache=False)
    assert edited.ok and edited.changed and edited.exported == first.exported
    assert edited.edited_posts == 1 and edited.new_posts == 0 and not edited.first_run
    assert sorted(api.requests) == [(7001, 1), (7001, 2), (7001, 3)]
    assert all(p.read_bytes() == data for p, data in original.items())
    assert "第二页已修订" in edited.exported.read_text(encoding="utf-8")
    saved = edited.exported.read_bytes(), edited.exported.stat().st_mtime_ns
    assert load_export_state(cache, target)["exports"] == 2

    if fail_refresh:
        broken = FlakyApi(api.pages, {2: 99})
        restarted = WatchTarget.from_dict(target.to_dict())
        failed = check_once(broken, restarted, out, cache, use_cache=True)
        assert not failed.ok and not failed.changed and failed.exported is None
        assert "第 2 页" in failed.error and broken.failures[2] > 1
        assert load_export_state(cache, restarted)["exports"] == 2
        assert (edited.exported.read_bytes(), edited.exported.stat().st_mtime_ns) == saved

    # 重新启动后应先刷新旧分页，再恢复仅请求首页的增量检查。
    for rebuild in (True, False):
        api.requests.clear()
        restarted = WatchTarget.from_dict(target.to_dict())
        result = check_once(api, restarted, out, cache)
        assert result.ok and not result.changed and result.exported is None
        assert not result.new_posts and not result.edited_posts and restarted.exports == 2
        assert (edited.exported.read_bytes(), edited.exported.stat().st_mtime_ns) == saved
        if rebuild:
            assert (7001, 2) in api.requests
            page = ThreadCache.load(cache, 7001).load_page(2)
            assert page["posts"][1]["content"] == "第二页已修订"
        else:
            assert api.requests == [(7001, 1)]


@pytest.mark.parametrize("growth_while_off", [False, True])
def test_watch_remembers_deletion_when_reply_count_recovers_before_cache_is_reenabled(
    artifacts_dir, monkeypatch, growth_while_off,
):
    from xdao.cache import CachedThreadFetcher

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = build_three_page_api()
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    path = check_once(api, target, out, cache).exported

    # 106 被删除，104 隐藏但仍计入回复数。关闭缓存时已成功导出这次变化。
    api.pages[2]["Replies"].pop()
    api.pages[3]["Replies"].pop()
    for page in api.pages.values():
        page["ReplyCount"] = 5
    deleted = check_once(api, target, out, cache, use_cache=False)
    assert deleted.ok and deleted.exported == path and deleted.total_posts == 5

    api.pages[3]["Replies"].append(make_reply(107))
    for page in api.pages.values():
        page["ReplyCount"] = 6
    target = WatchTarget.from_dict(target.to_dict())
    updated = check_once(api, target, out, cache, use_cache=not growth_while_off)
    assert updated.ok and updated.exported == path and updated.new_posts == 1
    assert updated.total_posts == 6 and target.exports == 3
    if growth_while_off:
        refreshed = check_once(api, target, out, cache)
        assert refreshed.ok and not refreshed.changed and refreshed.total_posts == 6
    api.requests.clear()
    stable = check_once(api, target, out, cache)
    assert stable.ok and not stable.changed and api.requests == [(7001, 1)]


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("remaining", [0, 1])
def test_watch_reenables_cache_after_only_the_main_post_remains(artifacts_dir, legacy, remaining):
    from tests.test_cache import FakeApi
    from xdao.watcher import load_export_state, save_export_state

    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    page = make_page(7001, 1, [make_reply(101), make_reply(102)], reply_count=2, page_count=1)
    api = FakeApi({1: page})
    path = check_once(api, target, out, cache).exported

    # 只剩主帖时，可见回复为零。站点可能仍把隐藏的一楼计入总数。
    page.update(Replies=[], ReplyCount=remaining)
    deleted = check_once(api, target, out, cache, use_cache=False)
    assert deleted.ok and deleted.exported == path and deleted.total_posts == 1
    if legacy:
        receipt = load_export_state(cache, target)["receipt"]
        receipt.pop("tail")
        save_export_state(cache, target, 1, 2, receipt=receipt)

    page.update(Replies=[make_reply(103)], ReplyCount=2)
    target = WatchTarget.from_dict(target.to_dict())
    updated = check_once(api, target, out, cache)
    assert updated.ok and updated.exported == path and updated.new_posts == 1
    assert updated.total_posts == 2 and target.exports == 3
    assert load_export_state(cache, target)["receipt"]["tail"] == [103]


@pytest.mark.parametrize("rule", [{"scope": "po"}, {"include_hashes": ["userA"]}, {}], ids=["po", "author", "legacy"])
def test_watch_keeps_page_counts_when_the_visible_total_is_unknown(artifacts_dir, rule):
    from xdao.watcher import load_export_state, save_export_state

    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt", **rule)
    path = check_once(api, target, out, cache).exported
    assert check_once(api, target, out, cache, use_cache=False).ok
    if not rule:
        receipt = load_export_state(cache, target)["receipt"]
        receipt.pop("floors")
        receipt.pop("tail")
        save_export_state(cache, target, 7, 1, receipt=receipt)
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)

    # 筛选后的记录和缺少楼号的旧记录都不能证明首页本来只有一条回复。
    api.pages[1]["Replies"].pop()
    failed = check_once(api, target, out, cache)
    assert not failed.ok and "第 1 页" in failed.error and failed.exported is None
    assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved


@pytest.mark.parametrize("use_cache", [False, True])
def test_watch_rechecks_a_shorter_page_count_without_stale_page_files(artifacts_dir, use_cache):
    from tests.test_cache import FakeApi, long_thread_pages
    from xdao.watcher import load_export_state

    api = FakeApi(long_thread_pages())
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    first = check_once(api, target, artifacts_dir, cache, use_cache=False)
    assert first.ok and first.total_posts == 1970
    content = first.exported.read_bytes()
    record = load_export_state(cache, target)
    # 首页与第 100 页都只报 100 页，但上次读到了第 104 页，且回复数未减少。
    for page in api.pages.values():
        page["PageCount"] = 100
    api.requests.clear()
    target = WatchTarget.from_dict(target.to_dict())
    failed = check_once(api, target, artifacts_dir, cache, use_cache=use_cache)
    assert not failed.ok and "104" in failed.error and "100" in failed.error
    assert api.requests == [(7001, 1)]
    assert first.exported.read_bytes() == content and load_export_state(cache, target) == record
    target.max_pages = 100
    limited = check_once(api, target, artifacts_dir, cache, use_cache=use_cache)
    assert limited.ok and limited.total_posts == 1901


@pytest.mark.parametrize("limit,use_cache", [(0, True), (102, False)])
def test_watch_keeps_output_when_page_count_drops_to_101(artifacts_dir, limit, use_cache):
    from tests.test_cache import FakeApi, long_thread_pages
    from xdao.watcher import load_export_state

    api = FakeApi(long_thread_pages())
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt", max_pages=limit)
    first = check_once(api, target, artifacts_dir, cache, use_cache=use_cache)
    assert first.ok and first.total_posts == (1939 if limit else 1970)
    path = first.exported
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)

    # 只有首页变为 101 页，第 101 页仍显示共 104 页，回复数也没变。
    api.pages[1]["PageCount"] = 101
    target = WatchTarget.from_dict(target.to_dict())
    failed = check_once(api, target, artifacts_dir, cache, use_cache=use_cache)
    assert not failed.ok and not failed.changed and failed.exported is None
    assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved

    # 删帖后总页数和回复数同时减少，允许更新成品。
    api.pages = long_thread_pages(101)
    updated = check_once(api, target, artifacts_dir, cache, use_cache=use_cache)
    assert updated.ok and updated.exported == path and updated.total_posts == 1913
    assert target.exports == 2 and path.read_bytes() != saved[0]


@pytest.mark.parametrize("use_cache", [False, True])
def test_watch_protects_last_requested_page_of_a_limited_thread(artifacts_dir, monkeypatch, use_cache):
    from tests.test_cache import FakeApi, long_thread_pages
    from xdao.cache import CachedThreadFetcher
    from xdao.watcher import load_export_state

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = FakeApi(long_thread_pages())
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt", max_pages=101)
    first = check_once(api, target, artifacts_dir, cache, use_cache=False)
    assert first.ok and first.total_posts == 1920
    path = first.exported
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)

    replies = api.pages[101]["Replies"]
    api.pages[101]["Replies"] = replies[:1]
    target = WatchTarget.from_dict(target.to_dict())
    failed = check_once(api, target, artifacts_dir, cache, use_cache=use_cache)
    assert not failed.ok and not failed.changed and failed.exported is None
    assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved

    # 新回复出现在限页范围之外，第 101 页内容不变也属正常。
    api.pages[101]["Replies"] = replies
    api.pages[104]["Replies"].append(make_reply(20000))
    for page in api.pages.values():
        page["ReplyCount"] += 1
    recovered = check_once(api, target, artifacts_dir, cache, use_cache=use_cache)
    assert recovered.ok and not recovered.changed and recovered.total_posts == 1920
    assert target.exports == 1 and path.read_bytes() == saved[0]
    assert max(page for _, page in api.requests) == 101


@pytest.mark.parametrize("legacy", [False, True])
def test_watch_checks_first_page_across_receipt_upgrade(artifacts_dir, legacy):
    from xdao.watcher import load_export_state, save_export_state

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt", max_pages=1)
    first = check_once(api, target, artifacts_dir, cache, use_cache=False)
    assert first.ok and first.total_posts == 3
    path = first.exported
    receipt = load_export_state(cache, target)["receipt"]
    assert receipt["tail"] == [101, 102]
    if legacy:
        receipt.pop("tail")
        save_export_state(cache, target, 3, 1, receipt=receipt)
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)

    # 首页少了一楼，但站点的回复计数没有减少。
    reply = api.pages[1]["Replies"].pop()
    target = WatchTarget.from_dict(target.to_dict())
    partial = check_once(api, target, artifacts_dir, cache, use_cache=False)
    assert not partial.ok and not partial.changed and partial.exported is None
    assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved

    api.pages[1]["Replies"].append(reply)
    api.pages[3]["Replies"].append(make_reply(107))
    api.pages[1]["ReplyCount"] += 1
    recovered = check_once(api, target, artifacts_dir, cache, use_cache=False)
    assert recovered.ok and not recovered.changed and recovered.total_posts == 3
    assert target.exports == 1 and (path.read_bytes(), path.stat().st_mtime_ns) == saved[:2]
    assert load_export_state(cache, target)["receipt"]["tail"] == [101, 102]
    assert {page for _, page in api.requests} == {1}


def test_watch_retries_incomplete_legacy_range_with_cache(artifacts_dir):
    from xdao.watcher import load_export_state, save_export_state

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt", max_pages=2)
    first = check_once(api, target, artifacts_dir, cache)
    path = first.exported
    receipt = load_export_state(cache, target)["receipt"]
    receipt.pop("tail")
    save_export_state(cache, target, 5, 1, receipt=receipt)
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)

    reply = api.pages[2]["Replies"].pop()
    partial = check_once(api, target, artifacts_dir, cache)
    assert not partial.ok and partial.exported is None
    assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved

    api.pages[2]["Replies"].append(reply)
    api.requests.clear()
    recovered = check_once(api, target, artifacts_dir, cache)
    assert recovered.ok and not recovered.changed and recovered.total_posts == 5
    assert api.requests == [(7001, 1), (7001, 2)]
    assert load_export_state(cache, target)["receipt"]["tail"] == [103, 104]
    api.requests.clear()
    assert check_once(api, target, artifacts_dir, cache).ok
    assert api.requests == [(7001, 1)]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == saved[:2]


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

    # 两条新回复使总页数增至四页。
    api.pages[1] = make_page(
        7001, 1, [make_reply(101), make_reply(102)], reply_count=8, page_count=4
    )
    api.pages[4] = make_page(
        7001, 4, [make_reply(107), make_reply(108)], reply_count=8, page_count=4
    )

    result = check_once(api, target, out, cache_dir=cache)

    assert result.changed is True
    assert result.new_posts == 2
    assert result.edited_posts == 0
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


@pytest.mark.parametrize("use_cache", [False, True])
@pytest.mark.parametrize("tail, reported", [([], 6), ([105], 6), ([105, 106], 7), ([105, 107], 7), ([107, 108], 8)])
def test_watch_rejects_a_stale_tail_without_page_files(artifacts_dir, monkeypatch, use_cache, tail, reported):
    from xdao.cache import CachedThreadFetcher
    from xdao.watcher import load_export_state

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = build_three_page_api()
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    path = check_once(api, target, out, cache, use_cache=False).exported
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)
    api.pages[1]["ReplyCount"] = api.pages[3]["ReplyCount"] = reported
    api.pages[3]["Replies"] = [make_reply(pid) for pid in tail]
    target = WatchTarget.from_dict(target.to_dict())
    incomplete = check_once(api, target, out, cache, use_cache=use_cache)
    assert not incomplete.ok and not incomplete.changed and "第 3 页" in incomplete.error
    assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved
    complete = [105, 106, 107, 108] if reported == 8 else [105, 106, 107]
    for page in api.pages.values():
        page["ReplyCount"] = 4 + len(complete)
    api.pages[3]["Replies"] = [make_reply(pid) for pid in complete]
    recovered = check_once(api, target, out, cache, use_cache=use_cache)
    assert recovered.ok and recovered.exported == path and recovered.new_posts == len(complete) - 2
    text = path.read_text(encoding="utf-8")
    assert all(f"回复 {pid}" in text for pid in complete) and target.exports == 2


def _watch_long_pages(total, hidden):
    from tests.test_cache import long_thread_pages

    pages = long_thread_pages(total)
    if hidden:
        # 两次检查都看不到 8003，站点仍将它计入回复总数。
        replies = pages[1]["Replies"]
        pages[1]["Replies"] = [reply for reply in replies if reply["id"] != 8003]
    return pages


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("use_cache", [True, False])
def test_watch_waits_for_growth_on_the_former_last_page(artifacts_dir, monkeypatch, use_cache, legacy, hidden):
    from tests.test_cache import FakeApi
    from xdao.cache import CachedThreadFetcher
    from xdao.watcher import load_export_state, save_export_state

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = FakeApi(_watch_long_pages(3, hidden))
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    first = check_once(api, target, out, cache, use_cache=use_cache)
    assert first.ok and first.total_posts == (50 if hidden else 51)
    path = first.exported
    if legacy:
        record = load_export_state(cache, target)
        record["receipt"].pop("tail")
        save_export_state(cache, target, record["posts"], record["exports"], receipt=record["receipt"])
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)
    api.pages = _watch_long_pages(4, hidden)
    replies = api.pages[3]["Replies"]
    api.pages[3]["Replies"] = replies[:12 if legacy and not hidden else 13]
    for _ in range(2):
        target = WatchTarget.from_dict(target.to_dict())
        result = check_once(api, target, out, cache, use_cache=use_cache)
        assert not result.ok and "第 3 页" in result.error
        assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved
    api.pages[3]["Replies"] = replies
    full = check_once(api, target, out, cache, use_cache=use_cache)
    assert full.ok and full.exported == path and full.new_posts == 19
    assert full.total_posts == (69 if hidden else 70)


@pytest.mark.parametrize("partial_tail", [(105, 108), (108,), (105, 106, 108)])
@pytest.mark.parametrize("pages, limit", [(3, 0), (4, 0), (4, 3)])
def test_watch_rejects_a_shorter_tail_with_new_ids_without_page_files(
    artifacts_dir, monkeypatch, partial_tail, pages, limit,
):
    from xdao.cache import CachedThreadFetcher
    from xdao.watcher import load_export_state

    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)
    api = build_three_page_api()
    api.pages[3]["Replies"].append(make_reply(107))
    for page in api.pages.values():
        page["ReplyCount"] = 7
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt", max_pages=limit)
    path = check_once(api, target, out, cache, use_cache=False).exported
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)
    assert saved[2]["receipt"]["tail"] == [105, 106, 107]

    # 末页混入新回复后，即使数量不变也可能漏楼。
    for page in api.pages.values():
        page.update(ReplyCount=8, PageCount=pages)
    api.pages[3]["Replies"] = [make_reply(pid) for pid in partial_tail]
    if pages == 4:
        # 第四页返回另一条旧回复，避免重复页检查掩盖第三页缺楼。
        api.pages[4] = make_page(7001, 4, [make_reply(107)], reply_count=8, page_count=4)
    target = WatchTarget.from_dict(target.to_dict())
    incomplete = check_once(api, target, out, cache, use_cache=False)
    assert not incomplete.ok and not incomplete.changed and incomplete.exported is None
    assert "第 3 页" in incomplete.error
    assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved

    api.pages[3]["Replies"] = [make_reply(pid) for pid in (105, 106, 107)]
    if pages == 4:
        api.pages[4]["Replies"] = [make_reply(108)]
    else:
        api.pages[3]["Replies"].append(make_reply(108))
    recovered = check_once(api, target, out, cache, use_cache=False)
    assert recovered.ok and not target.last_error
    if limit:
        assert not recovered.changed and recovered.new_posts == 0 and target.exports == 1
        assert recovered.total_posts == 8 and recovered.exported is None
        assert (path.read_bytes(), path.stat().st_mtime_ns) == saved[:2]
        assert max(page for _, page in api.requests) == limit
    else:
        assert recovered.exported == path and recovered.new_posts == 1 and target.exports == 2
        assert recovered.total_posts == 9 and "回复 108" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("legacy", [False, True])
def test_watch_rejects_a_shorter_middle_page_even_with_new_replies(artifacts_dir, legacy):
    from xdao.watcher import load_export_state, save_export_state

    api = build_three_page_api()
    api.pages[2]["Replies"] = [make_reply(pid) for pid in (103, 104, 105, 106)]
    api.pages[3]["Replies"] = [make_reply(107)]
    for page in api.pages.values():
        page["ReplyCount"] = 7
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    first = check_once(api, target, out, cache, use_cache=False)
    assert first.ok and first.total_posts == 8
    path = first.exported
    receipt = load_export_state(cache, target)["receipt"]
    assert receipt["tail"] == [107]
    if legacy:
        receipt.pop("tail")
        save_export_state(cache, target, 8, 1, receipt=receipt)
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)

    # 末页保留所有旧楼又多出一楼，只有第二页漏返旧楼。
    for page in api.pages.values():
        page["ReplyCount"] = 9
    api.pages[2]["Replies"] = [make_reply(103), make_reply(108)]
    api.pages[3]["Replies"].append(make_reply(109))
    target = WatchTarget.from_dict(target.to_dict())
    incomplete = check_once(api, target, out, cache, use_cache=False)
    assert not incomplete.ok and not incomplete.changed and incomplete.exported is None
    assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved

    api.pages[2]["Replies"] = [make_reply(pid) for pid in (103, 104, 105, 106)]
    api.pages[3]["Replies"] = [make_reply(pid) for pid in (107, 108, 109)]
    recovered = check_once(api, target, out, cache, use_cache=False)
    assert recovered.ok and recovered.exported == path and recovered.total_posts == 10
    assert recovered.new_posts == 2 and target.exports == 2 and not target.last_error
    assert load_export_state(cache, target)["receipt"]["tail"] == [107, 108, 109]


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("mode,missing", [("legacy", 1), ("reenable", 18), ("off", 18)])
def test_watch_keeps_old_floors_when_new_replies_mask_a_gap(artifacts_dir, mode, missing, hidden):
    from tests.test_cache import FakeApi
    from xdao.cache import ThreadCache
    from xdao.watcher import load_export_state

    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    first = check_once(FakeApi(_watch_long_pages(3, hidden)), target, out, cache, use_cache=mode == "legacy")
    assert first.ok and first.total_posts == (50 if hidden else 51)
    path = first.exported
    saved = path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)
    if mode == "legacy":
        index = ThreadCache.load(cache, 7001).path
        data = json.loads(index.read_text(encoding="utf-8"))
        for key in ("page_replies", "indexed_reply_count", "recheck_tail", "recheck_gap"):
            data.pop(key, None)
        index.write_text(json.dumps(data), encoding="utf-8")

    # 新增 19 楼，即使中间页漏返 18 楼，可见总数仍比上次多。
    api = FakeApi(_watch_long_pages(4, hidden))
    replies = api.pages[2]["Replies"]
    api.pages[2]["Replies"] = replies[:-missing]
    for _ in range(2):
        target = WatchTarget.from_dict(target.to_dict())
        failed = check_once(api, target, out, cache, use_cache=mode != "off")
        assert not failed.ok and not failed.changed and failed.exported is None
        assert (path.read_bytes(), path.stat().st_mtime_ns, load_export_state(cache, target)) == saved

    api.pages[2]["Replies"] = replies
    api.requests.clear()
    target = WatchTarget.from_dict(target.to_dict())
    recovered = check_once(api, target, out, cache, use_cache=mode != "off")
    assert recovered.ok and recovered.exported == path and recovered.total_posts == (69 if hidden else 70)
    assert recovered.new_posts == 19 and target.exports == 2 and (7001, 2) in api.requests
    assert "回复 8037" in path.read_text(encoding="utf-8")
    if mode != "off":
        api.requests.clear()
        stable = check_once(api, target, out, cache)
        assert stable.ok and not stable.changed and api.requests == [(7001, 1)]


@pytest.mark.parametrize("case", ["complete", "hidden", "limited"])
def test_watch_accepts_a_replaced_floor_when_counts_are_consistent(artifacts_dir, case):
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt", max_pages=3 if case == "limited" else 0)
    api = build_three_page_api()
    if case == "hidden":
        for page in api.pages.values():
            page["ReplyCount"] += 1
    first = check_once(api, target, out, cache, use_cache=False)
    assert first.ok and first.total_posts == 7

    # 删除 104，又新增 107、108。限页时还有一楼在导出范围外。
    api.pages[2]["Replies"][1] = make_reply(107)
    api.pages[3]["Replies"].append(make_reply(108))
    for page in api.pages.values():
        page["ReplyCount"] += 1
        if case == "limited":
            page.update(PageCount=4, ReplyCount=8)
    updated = check_once(api, target, out, cache, use_cache=False)
    assert updated.ok and updated.exported == first.exported and updated.total_posts == 8
    assert updated.new_posts == 2 and "回复 104" not in updated.exported.read_text(encoding="utf-8")
    assert max(page for _, page in api.requests) == 3


def test_watch_accepts_a_shorter_tail_after_a_deletion_without_page_files(artifacts_dir):
    api = build_three_page_api()
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    path = check_once(api, target, out, cache, use_cache=False).exported
    api.pages[1]["ReplyCount"] = api.pages[3]["ReplyCount"] = 5
    api.pages[3]["Replies"].pop()
    updated = check_once(api, target, out, cache, use_cache=False)
    assert updated.ok and updated.exported == path and updated.total_posts == 6
    assert "回复 106" not in path.read_text(encoding="utf-8")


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
    # 只导出 PO 发言时保留主帖，排除其他作者的回复。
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
            event.set()  # 两个监控目标各检查一次后停止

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


@pytest.mark.parametrize("options", [{}, {"use_cache": False}])
def test_watch_forever_preserves_receipts_with_or_without_page_cache(artifacts_dir, options):
    from xdao.watcher import load_export_state

    api = build_three_page_api()
    out, cache = artifacts_dir / "out", artifacts_dir / "cache"
    target = WatchTarget("7001", format_key="txt")
    results = []
    stop = threading.Event()

    def finish(result):
        results.append(result)
        stop.set()

    for _ in range(2):
        stop.clear()
        api.requests.clear()
        target = WatchTarget.from_dict(target.to_dict())
        watch_forever(api, [target], out, interval=15, stop_event=stop, cache_dir=cache,
                      on_result=finish, **options)
        assert results[-1].ok and load_export_state(cache, target)["exports"] == 1
    first, second = results
    assert first.first_run and first.changed and first.exported.is_file()
    assert not second.first_run and not second.changed and second.exported is None
    if options.get("use_cache", True):
        assert api.requests == [(7001, 1)]
    else:
        assert sorted(api.requests) == [(7001, 1), (7001, 2), (7001, 3)]
        assert not list((cache / "pages").rglob("*.json"))
        assert not list((cache / "threads").glob("*.json"))


def test_watch_forever_survives_callback_exception():
    _, out, cache = prepare_dirs("watcher-callback")
    api = build_three_page_api()
    event = threading.Event()

    def bad_callback(_result) -> None:
        event.set()
        raise RuntimeError("回调炸了")

    # 回调异常不应中断监控。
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
    """主题未知或未指定时使用默认浅色主题。"""
    settings = make_settings("theme-bad")
    settings._apply({"theme": "彩虹色"})

    assert settings.theme_name == "light"
    # 兼容缺少主题字段的旧配置。
    settings._apply({})
    assert settings.theme_name == "light"



def test_settings_save_is_quiet_on_failure():
    # 写入失败时，save() 不应抛出异常。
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


# ---------- 监控导出选项 ----------


def test_check_once_hands_pdf_options_and_browser_to_the_exporter(monkeypatch):
    """验证监控导出时的纸张、边距和浏览器路径能传递到 PDF 渲染层。

    这里替换渲染函数以避免启动浏览器。实际渲染由 test_pdf_render.py 验证。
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
    """未指定浏览器路径和 PDF 选项时，传给导出器的两个参数均为 None。"""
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
    """每次检查都应将监控目标的页数上限传给抓取器。"""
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

    # 未设置页数上限时传入 0，由抓取器应用默认安全上限。
    assert check_once(api, WatchTarget("7001"), out, cache_dir=cache).ok
    assert calls[1]["max_pages"] == 0


def test_watch_target_max_pages_roundtrips_through_dict():
    """监控目标在保存和加载后应保留页数上限。"""
    target = WatchTarget("7001", max_pages=3)
    again = WatchTarget.from_dict(target.to_dict())
    assert again.max_pages == 3


@pytest.mark.parametrize(("raw", "expected"), [
    (" ０２ ", 2), (True, 0), (2.5, 0), ("1_2", 0), ("+3", 0), (float("inf"), 0),
])
def test_watch_target_uses_saved_page_limit_rules(raw, expected):
    target = WatchTarget.from_dict({"url_or_id": "7001", "max_pages": raw})
    assert target.max_pages == expected


def test_watch_forever_passes_pdf_options_into_every_check(monkeypatch):
    """监控循环应向单次检查传递 PDF 选项和浏览器路径。"""
    import xdao.watcher as watcher_module
    from xdao.pdf_opts import PdfOptions

    base = workspace_dir("watcher-loop-pdf")
    empty = watcher_module.WatchResult(target=WatchTarget("7001"))
    calls: list[dict] = []
    event = threading.Event()

    def fake_check(*args, **kwargs):
        calls.append(kwargs)
        event.set()  # 首次检查后停止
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


# ---------- 站点隔离与旧版监控记录 ----------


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


def test_watch_author_keys_follow_the_case_sensitive_filter():
    from pathlib import PureWindowsPath

    from xdao.watcher import target_key

    def key(*authors):
        return PureWindowsPath(target_key(WatchTarget("7001", include_hashes=list(authors))))

    assert key("abc", "DEF") == key("DEF", " abc ", "", "abc")
    assert key() == key(" ", "")
    assert len({key(), key("-"), key("abc", "def"), key("abc-def"), key("ABC-def")}) == 5


@pytest.mark.parametrize("extra", [[f"user{i:03}" for i in range(50)], ["示例" * 50], ["A/B", r"C\D", "E:F"]])
def test_watch_author_state_uses_a_single_short_filename(artifacts_dir, extra):
    from xdao.watcher import load_export_state, target_key

    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt", include_hashes=["userA", *extra])
    name = target_key(target) + ".json"
    assert len(name.encode("utf-8")) <= 255 and not set('/\\:*?"<>|').intersection(name)
    first = check_once(api, target, artifacts_dir, artifacts_dir)
    assert first.ok and first.first_run and (artifacts_dir / "watch" / name).is_file()
    restarted = WatchTarget.from_dict(target.to_dict())
    assert load_export_state(artifacts_dir, restarted)["hashes"] == ["userA", *extra]
    second = check_once(api, restarted, artifacts_dir, artifacts_dir)
    assert second.ok and not second.changed and restarted.last_export_path == str(first.exported)


def test_watch_migrates_matching_legacy_authors_without_rewriting_document(artifacts_dir):
    from xdao.watcher import load_export_state, target_key

    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt", include_hashes=["userB", "userA"], max_pages=2)
    first = check_once(api, target, artifacts_dir, artifacts_dir)
    assert first.ok and first.first_run
    saved = first.exported.read_bytes(), first.exported.stat().st_mtime_ns
    current = artifacts_dir / "watch" / f"{target_key(target)}.json"
    legacy = current.with_name("7001_p2-all-txt-embed-userA-userB.json")
    record = json.loads(current.read_text(encoding="utf-8"))
    record["include_hashes"] = record.pop("hashes")
    current.unlink()
    legacy.write_text(json.dumps(record), encoding="utf-8")

    again = WatchTarget(
        "https://www.nmbxd1.com/t/7001", format_key="txt", include_hashes=["userA", "userB"], max_pages=2,
    )
    result = check_once(api, again, artifacts_dir, artifacts_dir)
    assert result.ok and not result.changed and again.exports == 1
    assert again.last_export_path == str(first.exported)
    assert (first.exported.read_bytes(), first.exported.stat().st_mtime_ns) == saved
    assert current != legacy and current.is_file() and legacy.is_file()
    legacy.unlink()
    assert load_export_state(artifacts_dir, again)["receipt"] == record["receipt"]


@pytest.mark.parametrize("bad", [
    {"hashes": ["userA-userB"]}, {"hashes": ["UserA", "userB"]}, {"hashes": None},
    {"include_hashes": ["userA-userB"]},
    {"site": "bog"}, {"thread_id": 7002}, {"url_or_id": "7002"}, {"scope": "po"},
    {"format_key": "html"}, {"image_mode": "drop"}, {"max_pages": False},
])
def test_watch_legacy_authors_cannot_claim_another_document(artifacts_dir, bad):
    from xdao.watcher import target_key

    api = build_three_page_api()
    target = WatchTarget("7001", format_key="txt", include_hashes=["userA", "userB"])
    first = check_once(api, target, artifacts_dir, artifacts_dir)
    assert first.ok and first.first_run
    original = first.exported.read_bytes()
    current = artifacts_dir / "watch" / f"{target_key(target)}.json"
    legacy = current.with_name("7001-all-txt-embed-userA-userB.json")
    record = json.loads(current.read_text(encoding="utf-8"))
    record.update(bad)
    current.unlink()
    legacy.write_text(json.dumps(record), encoding="utf-8")

    api.pages[1]["Replies"][0]["content"] = "第一条回复已修改"
    result = check_once(api, WatchTarget.from_dict(target.to_dict()), artifacts_dir, artifacts_dir, use_cache=False)
    assert result.ok and result.first_run and result.exported != first.exported
    assert first.exported.read_bytes() == original
    assert "第一条回复已修改" in result.exported.read_text(encoding="utf-8")
    assert json.loads(legacy.read_text(encoding="utf-8")) == record


def test_watch_unfiltered_rule_cannot_claim_legacy_dash_author(artifacts_dir):
    from xdao.watcher import load_export_state

    api = build_three_page_api()
    api.pages[1]["Replies"][0]["user_hash"] = "-"
    filtered = WatchTarget("7001", format_key="txt", include_hashes=["-"])
    first = check_once(api, filtered, artifacts_dir, artifacts_dir)
    assert first.ok and first.first_run
    original = first.exported.read_bytes()
    legacy = artifacts_dir / "watch" / "7001-all-txt-embed--.json"
    next(legacy.parent.glob("*.json")).replace(legacy)
    full = WatchTarget("7001", format_key="txt")
    assert load_export_state(artifacts_dir, full) == {}
    result = check_once(api, full, artifacts_dir, artifacts_dir)
    assert result.ok and result.first_run and result.exported != first.exported
    assert first.exported.read_bytes() == original


@pytest.mark.parametrize("mode,authors,suffix", [("embed", ["userA"], "userA"), ("url", [], "-"), ("drop", [], "-")])
def test_watch_author_preserves_old_counts_without_an_output_receipt(artifacts_dir, mode, authors, suffix):
    from xdao.watcher import load_export_state

    legacy = artifacts_dir / "watch" / f"7001-all-txt-{mode}-{suffix}.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({
        "thread_id": 7001, "scope": "all", "format_key": "txt", "include_hashes": authors,
        "posts": 7, "exports": 3,
    }), encoding="utf-8")
    old = artifacts_dir / "测试串标题.txt"
    old.write_bytes(b"old export")
    target = WatchTarget("7001", format_key="txt", image_mode=mode, include_hashes=authors)
    result = check_once(build_three_page_api(), target, artifacts_dir, artifacts_dir)
    assert result.ok and not result.first_run and target.exports == 4
    assert result.exported != old and old.read_bytes() == b"old export"
    assert load_export_state(artifacts_dir, target)["exports"] == 4
    if authors:
        assert json.loads(legacy.read_text(encoding="utf-8"))["exports"] == 3


def test_watch_author_ignores_invalid_current_record_even_with_matching_legacy_state(artifacts_dir):
    from xdao.watcher import load_export_state, save_export_state, target_key

    target = WatchTarget("7001", include_hashes=["userA"])
    save_export_state(artifacts_dir, target, 7, 1)
    current = artifacts_dir / "watch" / f"{target_key(target)}.json"
    legacy = current.with_name("7001-all-html-embed-userA.json")
    legacy.write_bytes(current.read_bytes())
    record = json.loads(current.read_text(encoding="utf-8"))
    del record["hashes"]
    current.write_text(json.dumps(record), encoding="utf-8")
    assert load_export_state(artifacts_dir, target) == {}


def test_watch_author_rechecks_unsaved_state_after_case_change(artifacts_dir):
    from xdao.watcher import load_export_state, save_export_state

    (artifacts_dir / "watch").write_bytes(b"not a directory")
    target = WatchTarget("7001", include_hashes=["userA"])
    save_export_state(artifacts_dir, target, 7, 1)
    assert load_export_state(artifacts_dir, target)["exports"] == 1
    target.include_hashes = ["UserA"]
    assert load_export_state(artifacts_dir, target) == {}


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
        def save(self, thread, scope, output_dir, **kwargs):
            seen.append(thread)
            path = output_dir / "title.html"
            path.write_text("test", encoding="utf-8")
            return path

    monkeypatch.setattr(watcher_module, "CachedThreadFetcher", Fetcher)
    monkeypatch.setattr(watcher_module, "create_exporter", lambda *args, **kwargs: Exporter())
    target = WatchTarget("12345678", site="bog")
    result = check_once(object(), target, tmp_path, cache_dir=tmp_path / "cache")
    assert result.ok, result.error
    assert calls[0][1]["site"] == "bog"
    assert seen[0].site == "bog"


def test_watch_page_limits_keep_separate_files_after_restart(artifacts_dir):
    from xdao.watcher import load_export_state, target_key

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    full = WatchTarget("7001", format_key="txt")
    short = WatchTarget("https://www.nmbxd1.com/t/7001", format_key="txt", max_pages=1)
    first = check_once(api, full, artifacts_dir, cache)
    limited = check_once(api, short, artifacts_dir, cache)
    assert first.ok and limited.ok and first.total_posts == 7 and limited.total_posts == 3
    assert first.exported != limited.exported and limited.first_run
    assert target_key(full) == "7001-all-txt-embed--"
    assert len({target_key(WatchTarget("7001", max_pages=n)) for n in (0, 1, 2)}) == 3

    files = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (first.exported, limited.exported)}
    for use_cache in (False, True):
        for rule in (short, full):
            restarted = WatchTarget.from_dict(rule.to_dict())
            result = check_once(api, restarted, artifacts_dir, cache, use_cache=use_cache)
            assert result.ok and not result.changed
            assert load_export_state(cache, restarted)["exports"] == 1
    for path, saved in files.items():
        assert (path.read_bytes(), path.stat().st_mtime_ns) == saved


def test_full_watch_leaves_legacy_limited_export_intact(artifacts_dir):
    from xdao.watcher import load_export_state, target_key

    api = build_three_page_api()
    cache = artifacts_dir / "cache"
    full = WatchTarget("7001", format_key="txt")
    short = WatchTarget("7001", format_key="txt", max_pages=1)
    limited = check_once(api, short, artifacts_dir, cache)
    assert limited.ok and limited.total_posts == 3
    original = limited.exported.read_bytes()
    # 旧版把限页记录保存在全串规则使用的文件名下。
    old_path = cache / "watch" / f"{target_key(full)}.json"
    new_path = cache / "watch" / f"{target_key(short)}.json"
    new_path.replace(old_path)
    assert load_export_state(cache, full) == {}
    result = check_once(api, full, artifacts_dir, cache)
    assert result.ok and result.first_run and result.total_posts == 7
    assert result.exported != limited.exported and limited.exported.read_bytes() == original


def test_watch_import_distinguishes_page_limits_from_author_filters(artifacts_dir):
    from xdao.watch_list import export_targets, import_targets

    full = WatchTarget("7001", include_hashes=["abc"])
    limited = WatchTarget("7001", include_hashes=["abc"], max_pages=2)
    author = WatchTarget("7001", include_hashes=["abc_p2"])
    alias = WatchTarget("https://www.nmbxd1.com/t/7001", include_hashes=["abc"], max_pages=2)
    path = export_targets([limited, author, alias], artifacts_dir / "rules.json")
    result = import_targets([full], path)
    assert result.added == [limited, author]
    assert result.duplicates == []
    assert result.skipped == [("文件中重复的监控规则", "No.7001（最多 2 页）")]


@pytest.mark.parametrize("fmt", ["html", "markdown"])
@pytest.mark.parametrize("damage", ["move", "missing", "short", "unrelated"])
def test_watch_rechecks_local_images_without_claiming_new_posts(artifacts_dir, fmt, damage):
    from tests import SAMPLE_JPEG
    from tests.test_exporters import _folder_images
    from xdao.watcher import load_export_state, notify_result

    api = build_three_page_api()
    api.pages[1]["Replies"][0].update(img="sample-photo", ext=".jpg")
    api.download_image = lambda url: SAMPLE_JPEG
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key=fmt, image_mode="folder")
    first = check_once(api, target, artifacts_dir, cache)
    image, = _folder_images(first.exported)
    assert "sample-photo" not in str(load_export_state(cache, target))
    if damage == "move":
        image.parent.rename(artifacts_dir / "保留原图")
    elif damage == "missing":
        image.unlink()
    elif damage == "short":
        image.write_bytes(b"keep")
    else:
        (image.parent / "笔记.txt").write_text("保留", encoding="utf-8")

    again = check_once(api, WatchTarget.from_dict(target.to_dict()), artifacts_dir, cache)
    assert again.ok and not again.new_posts and not notify_result(object(), again)
    assert again.changed == (damage != "unrelated")
    if again.changed:
        assert again.exported == first.exported
        repaired, = _folder_images(again.exported)
        assert repaired.read_bytes() == SAMPLE_JPEG
    if damage == "short":
        assert image.read_bytes() == b"keep"
    assert not check_once(api, target, artifacts_dir, cache).changed


@pytest.mark.parametrize("fmt", ["html", "markdown"])
def test_watch_image_retry_is_reported_and_throttled(artifacts_dir, fmt, monkeypatch):
    from types import SimpleNamespace

    from tests import SAMPLE_JPEG
    from tests.test_exporters import _folder_images
    from xdao import watcher

    api = build_three_page_api()
    api.pages[1]["Replies"][0].update(img="sample-photo", ext=".jpg")
    downloads = []
    api.download_image = lambda url: downloads.append(url)
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key=fmt, image_mode="folder")
    clock = SimpleNamespace(time=lambda: 100, strftime=watcher.time.strftime)
    monkeypatch.setattr(watcher, "time", clock)
    first = check_once(api, target, artifacts_dir, cache)
    assert first.exported and "缺图 1 张" in target.state
    stamp = first.exported.stat().st_mtime_ns
    retry = check_once(api, target, artifacts_dir, cache)
    assert not retry.ok and "保留原文档" in retry.error
    assert first.exported.stat().st_mtime_ns == stamp and target.exports == 1
    assert len(downloads) == 2
    assert not check_once(api, target, artifacts_dir, cache).changed
    assert len(downloads) == 2 and "缺图 1 张" in target.state
    api.download_image = lambda url: SAMPLE_JPEG
    clock.time = lambda: 2000
    repaired = check_once(api, target, artifacts_dir, cache)
    assert repaired.exported == first.exported and not repaired.new_posts
    assert "缺图" not in target.state
    image, = _folder_images(repaired.exported)
    assert image.read_bytes() == SAMPLE_JPEG
    assert not check_once(api, target, artifacts_dir, cache).changed


@pytest.mark.parametrize("occupied", [False, True])
def test_watch_image_folder_shared_by_html_and_markdown(artifacts_dir, occupied):
    from tests import SAMPLE_JPEG
    from tests.test_exporters import _folder_images

    api = build_three_page_api()
    api.pages[1]["Replies"][0].update(img="pic", ext=".jpg")
    api.download_image = lambda url: SAMPLE_JPEG
    cache = artifacts_dir / "cache"
    folder = artifacts_dir / "测试串标题.files"
    if occupied:
        existing = folder
    else:
        folder.mkdir()
        existing = folder / "pic.jpg"
    existing.write_bytes(b"keep")

    paths = []
    for key in ("html", "markdown"):
        target = WatchTarget("7001", format_key=key, image_mode="folder")
        result = check_once(api, target, artifacts_dir, cache)
        assert result.ok and result.first_run
        assert result.exported.stem == ("No.7001 (1) 测试串标题" if occupied else "测试串标题")
        image, = _folder_images(result.exported)
        assert image.parent == result.exported.with_suffix(".files")
        assert image.read_bytes() == SAMPLE_JPEG
        paths.append(image)
        again = check_once(api, WatchTarget.from_dict(target.to_dict()), artifacts_dir, cache)
        assert again.ok and not again.changed and again.target.last_export_path == str(result.exported)
    assert paths[0] == paths[1] and existing.read_bytes() == b"keep"


@pytest.mark.parametrize("junction", [False, True])
def test_watch_image_folder_skips_links(artifacts_dir, monkeypatch, junction):
    import stat
    from types import SimpleNamespace

    from tests import sample_thread
    from xdao.watch_output import choose_output

    # Windows 普通账户可能无法创建链接，模拟 lstat 返回的链接和目录联接属性。
    thread = sample_thread("图册")
    folder = artifacts_dir / "图册.files"
    lstat = Path.lstat

    def inspect(path):
        if path == folder:
            return SimpleNamespace(st_mode=stat.S_IFDIR if junction else stat.S_IFLNK,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if junction else 0)
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", inspect)
    assert choose_output(thread, artifacts_dir, "html", {}, image_mode="folder")[2] == 1
    assert choose_output(thread, artifacts_dir, "html", {})[2] == 0


def _watch_same_name_images():
    from tests import SAMPLE_JPEG

    api = build_three_page_api()
    first, second = api.pages[1]["Replies"]
    first.update(img="a/pic", ext=".jpg", user_hash="aaa")
    second.update(img="b/pic", ext=".jpg", user_hash="bbb")
    a, b = SAMPLE_JPEG + b"a", SAMPLE_JPEG + b"b"
    api.download_image = lambda url: a if url.endswith("/a/pic.jpg") else b
    return api, a, b


@pytest.mark.parametrize("fmt", ["html", "markdown"])
@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_watch_interrupted_repair_preserves_same_name_images(artifacts_dir, monkeypatch, fmt, outcome):
    from tests.test_exporters import _folder_images
    from xdao.cancel import ExportCancelled
    from xdao.exporters._shared import ImageFolderWriter
    from xdao.watcher import load_export_state

    api, a, b = _watch_same_name_images()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key=fmt, image_mode="folder")
    doc = check_once(api, target, artifacts_dir, cache).exported
    original = doc.read_bytes()
    state = load_export_state(cache, target)
    first, second = _folder_images(doc)
    assert (first.read_bytes(), second.read_bytes()) == (a, b)
    first.parent.rename(artifacts_dir / "保留原图")
    api.download_image = lambda url: None if url.endswith("/a/pic.jpg") else b

    if outcome == "cancelled":
        stop = threading.Event()
        write = ImageFolderWriter.write

        def cancel_after_second_image(writer, client, url):
            result = write(writer, client, url)
            if result and url.endswith("/b/pic.jpg"):
                stop.set()
            return result

        monkeypatch.setattr(ImageFolderWriter, "write", cancel_after_second_image)
        with pytest.raises(ExportCancelled):
            check_once(api, target, artifacts_dir, cache, stop_event=stop)
        assert load_export_state(cache, target) == state
    else:
        retry = check_once(api, target, artifacts_dir, cache)
        assert not retry.ok and "保留原文档" in retry.error

    assert doc.read_bytes() == original and target.exports == 1
    assert not list(artifacts_dir.rglob("*.part"))
    # 原文档仍引用这两个位置。补图可以未完成，但不能让第二张图出现在第一楼。
    assert not first.exists() or first.read_bytes() == a
    assert not second.exists() or second.read_bytes() == b


@pytest.mark.parametrize("fmt,other", [("html", "markdown"), ("markdown", "html")])
def test_watch_shared_folder_repairs_same_name_images_in_reverse_order(artifacts_dir, fmt, other):
    from tests.test_exporters import _folder_images

    api, a, b = _watch_same_name_images()
    cache = artifacts_dir / "cache"
    first = WatchTarget("7001", format_key=fmt, image_mode="folder", include_hashes=["aaa"])
    second = WatchTarget("7001", format_key=other, image_mode="folder", include_hashes=["bbb"])
    doc_a = check_once(api, first, artifacts_dir, cache).exported
    doc_b = check_once(api, second, artifacts_dir, cache).exported
    image_a, = _folder_images(doc_a)
    image_b, = _folder_images(doc_b)
    assert image_a.parent == image_b.parent
    assert (image_a.read_bytes(), image_b.read_bytes()) == (a, b)
    image_a.parent.rename(artifacts_dir / "保留原图")

    # 两图大小相同，先恢复第二份文档也不能占用第一份文档的配图路径。
    assert check_once(api, second, artifacts_dir, cache).exported == doc_b
    assert not image_a.exists() or image_a.read_bytes() == a
    assert check_once(api, first, artifacts_dir, cache).ok
    restored_a, = _folder_images(doc_a)
    restored_b, = _folder_images(doc_b)
    assert (restored_a.read_bytes(), restored_b.read_bytes()) == (a, b)
    for target in (first, second):
        again = check_once(api, target, artifacts_dir, cache)
        assert again.ok and not again.changed


@pytest.mark.parametrize('fmt', ['html', 'markdown'])
def test_watch_preserves_manual_edits_during_image_repair(artifacts_dir, fmt):
    from tests import SAMPLE_JPEG
    from tests.test_exporters import _folder_images
    from xdao.watcher import load_export_state

    api = build_three_page_api()
    api.pages[1]['Replies'][0].update(img='cover', ext='.jpg')
    api.download_image = lambda url: SAMPLE_JPEG
    cache = artifacts_dir / 'cache'
    target = WatchTarget('7001', format_key=fmt, image_mode='folder')
    doc = check_once(api, target, artifacts_dir, cache).exported
    record = load_export_state(cache, target)
    image, = _folder_images(doc)
    image.unlink()

    def download(url):
        doc.write_bytes(b'edited while downloading')
        return SAMPLE_JPEG

    api.download_image = download
    result = check_once(api, target, artifacts_dir, cache)
    assert not result.ok and '已更改' in result.error
    assert doc.read_bytes() == b'edited while downloading'
    assert not result.exported and target.exports == 1 and load_export_state(cache, target) == record
    api.download_image = lambda url: SAMPLE_JPEG
    retry = check_once(api, target, artifacts_dir, cache)
    assert retry.ok and retry.exported != doc and doc.read_bytes() == b'edited while downloading'
    assert not list(artifacts_dir.glob('xdao-watch-*'))


@pytest.mark.parametrize('fmt,ext', [('txt', '.txt'), ('html', '.html'), ('markdown', '.md'),
                                      ('epub', '.epub'), ('pdf', '.pdf'), ('pdf', '.html')])
def test_watch_keeps_files_created_while_rendering(artifacts_dir, fmt, ext, monkeypatch):
    from xdao.exporters import EXPORTERS, pdf

    path = artifacts_dir / ('测试串标题' + ext)
    target = WatchTarget('7001', format_key=fmt, image_mode='drop')
    cls = EXPORTERS[fmt][2]
    original = cls.save

    def render(html, output_pdf, **kwargs):
        if ext == '.html':
            raise pdf.PdfError('unavailable')
        Path(output_pdf).write_bytes(b'%PDF-1.4')
        return Path(output_pdf)

    def create_other_file(exporter, *args, **kwargs):
        path.write_bytes(b'created during export')
        return original(exporter, *args, **kwargs)

    monkeypatch.setattr(pdf, 'render_html_to_pdf', render)
    monkeypatch.setattr(cls, 'save', create_other_file)
    result = check_once(build_three_page_api(), target, artifacts_dir, artifacts_dir / 'cache')
    assert path.read_bytes() == b'created during export'
    assert not result.ok and '已更改' in result.error and not result.exported and not target.exports
    assert not list(artifacts_dir.glob('xdao-watch-*'))


@pytest.mark.parametrize('fmt', ['html', 'markdown'])
def test_watch_rechecks_same_size_image_after_edit(artifacts_dir, fmt):
    import os

    from tests import SAMPLE_JPEG
    from tests.test_exporters import _folder_images

    api = build_three_page_api()
    api.pages[1]['Replies'][0].update(img='cover', ext='.jpg')
    api.download_image = lambda url: SAMPLE_JPEG
    cache = artifacts_dir / 'cache'
    target = WatchTarget('7001', format_key=fmt, image_mode='folder')
    doc = check_once(api, target, artifacts_dir, cache).exported
    image, = _folder_images(doc)
    image.write_bytes(b'x' * len(SAMPLE_JPEG))
    os.utime(image, (1000000000, 1000000000))
    retry = check_once(api, target, artifacts_dir, cache)
    assert retry.ok and retry.exported == doc
    repaired, = _folder_images(doc)
    assert image.read_bytes() == b'x' * len(SAMPLE_JPEG) and repaired.read_bytes() == SAMPLE_JPEG
    assert not check_once(api, target, artifacts_dir, cache).changed


def test_watch_repeated_page_includes_login_guidance(artifacts_dir, monkeypatch):
    from tests.test_cache import FakeApi, long_thread_pages
    from xdao.cache import CachedThreadFetcher

    monkeypatch.setattr(CachedThreadFetcher, 'RETRY_DELAY', 0)
    pages = long_thread_pages()
    pages[101] = pages[100]
    api = FakeApi(pages)
    target = WatchTarget('7001', format_key='txt')
    result = check_once(api, target, artifacts_dir, artifacts_dir / 'cache', use_cache=False)
    assert not result.ok and '第 101 页' in result.error and '重复' in result.error
    assert '应用内' in result.error and '登录' in result.error and '跳过已有' not in result.error
    assert not target.exports and not list(artifacts_dir.glob('*.txt'))


@pytest.mark.parametrize("fmt", ["html", "markdown"])
@pytest.mark.parametrize("available", [True, False])
def test_watch_rechecks_legacy_image_stamps(artifacts_dir, fmt, available):
    from tests.test_exporters import _folder_images
    from xdao.watch_output import file_stamp, image_stamp
    from xdao.watcher import load_export_state, save_export_state

    api, a, b = _watch_same_name_images()
    cache = artifacts_dir / "cache"
    target = WatchTarget("7001", format_key=fmt, image_mode="folder", include_hashes=["aaa"])
    doc = check_once(api, target, artifacts_dir, cache).exported
    image, = _folder_images(doc)
    assert image.read_bytes() == a

    # 旧版只记录名称和大小。另一份文档先补图时，可能将等长的 B 写到 A 的原位置。
    original = image.with_name("pic.jpg")
    image.rename(original)
    document = doc.read_bytes().replace(image.name.encode(), original.name.encode())
    doc.write_bytes(document)
    state = load_export_state(cache, target)
    receipt = state["receipt"]
    receipt.pop("image_mtime", None)
    receipt["images"] = [image_stamp(original.name, len(a))]
    receipt["file"] = file_stamp(doc)
    save_export_state(cache, target, state["posts"], state["exports"], receipt=receipt)
    original.write_bytes(b)
    if not available:
        api.download_image = lambda url: None

    retry = check_once(api, target, artifacts_dir, cache)
    assert original.read_bytes() == b
    after = load_export_state(cache, target)["receipt"]
    if available:
        assert retry.ok and retry.exported == doc and not retry.new_posts
        restored, = _folder_images(doc)
        assert restored.read_bytes() == a and after.get("image_mtime")
        assert not check_once(api, target, artifacts_dir, cache).changed
    else:
        assert not retry.ok and "保留原文档" in retry.error
        assert doc.read_bytes() == document and target.exports == 1
        assert after["file"] == receipt["file"] and not after.get("image_mtime")
        assert after["missing_images"] == 1 and after["image_retry_after"] > 0


@pytest.mark.parametrize("fmt", ["html", "markdown"])
def test_watch_rejects_image_folder_redirected_during_download(artifacts_dir, monkeypatch, fmt):
    import stat
    from types import SimpleNamespace

    from tests import SAMPLE_JPEG

    api = build_three_page_api()
    api.pages[1]["Replies"][0].update(img="photo", ext=".jpg")
    folder = artifacts_dir / "测试串标题.files"
    folder.mkdir()
    redirected = False
    original = Path.lstat

    def inspect(path):
        if redirected and path == folder:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path)

    def download(url):
        nonlocal redirected
        redirected = True
        return SAMPLE_JPEG

    monkeypatch.setattr(Path, "lstat", inspect)
    api.download_image = download
    target = WatchTarget("7001", format_key=fmt, image_mode="folder")
    result = check_once(api, target, artifacts_dir, artifacts_dir / "cache")
    assert redirected and not result.ok and "配图目录" in result.error
    assert not list(folder.iterdir()) and not target.exports and not result.exported


@pytest.mark.parametrize("fmt", ["html", "markdown", "txt", "epub"])
def test_watch_reuses_relative_output_with_long_title(artifacts_dir, monkeypatch, fmt):
    api = build_three_page_api()
    api.pages[1]["title"] = "第一辑.修订版." + "新" * 98
    monkeypatch.chdir(artifacts_dir)
    target = WatchTarget("7001", format_key=fmt, image_mode="drop")
    directory = Path("相对路径")
    first = check_once(api, target, directory, Path("cache"))
    assert first.ok and first.exported.is_file() and first.exported.parent.resolve() == directory.resolve()
    assert first.exported.stem.startswith("第一辑.修订版.") and len(first.exported.stem) <= 80
    again = check_once(api, target, directory, Path("cache"))
    assert again.ok and not again.changed and target.exports == 1
