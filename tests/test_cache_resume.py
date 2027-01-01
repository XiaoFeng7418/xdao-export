"""取消或进程中断后，核验并续用尚未写入索引的分页。"""

from __future__ import annotations

import threading

import pytest

from xdao.cache import CachedThreadFetcher, PreviousExport, ThreadCache
from xdao.cancel import ExportCancelled
from xdao.sites import get_site_adapter

from .test_bog_cache import bog_client, bog_page
from .test_cache import build_three_page_api, make_page, make_reply, post_limit_api


@pytest.mark.parametrize("workers", [1, 3])
def test_cancelled_first_fetch_reuses_saved_pages(artifacts_dir, monkeypatch, workers):
    api = build_three_page_api()
    stop = threading.Event()
    store_page = ThreadCache.store_page

    def save_then_cancel(cache, page, payload):
        store_page(cache, page, payload)
        if page == 2:
            stop.set()

    with monkeypatch.context() as patch:
        patch.setattr(ThreadCache, "store_page", save_then_cancel)
        fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=workers, stop=stop)
        with pytest.raises(ExportCancelled):
            fetcher.fetch("7001")
    assert (artifacts_dir / "pages/7001/2.json").is_file()
    api.requests.clear()

    result = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1).fetch("7001")

    assert api.requests == [(7001, 1), (7001, 3)]
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104, 105, 106]
    assert result.pages_reused == 1 and not result.truncated


def test_bog_orphan_pages_are_reused_in_the_site_cache(artifacts_dir, monkeypatch):
    client, calls = bog_client(monkeypatch)
    cache = ThreadCache(artifacts_dir, 12345678, site="bog")
    adapter = get_site_adapter("bog")
    cache.store_page(2, adapter.normalize_page(client, bog_page(2), 2))

    result = CachedThreadFetcher(client, cache_dir=artifacts_dir).fetch("12345678", site="bog")

    assert calls == ["https://bog.ac/api/threads/12345678/1"]
    assert [post.id for post in result.posts] == [12345678, 7001235, 7001236]
    assert result.pages_reused == 1 and not result.truncated
    assert ThreadCache.load(artifacts_dir, 12345678, site="bog").pages == 2
    assert not ThreadCache.load(artifacts_dir, 12345678).path.exists()


@pytest.mark.parametrize("verify_cached", [False, True])
def test_orphan_page_recovery_respects_the_requested_floor(artifacts_dir, monkeypatch, verify_cached):
    api = post_limit_api()
    cache = ThreadCache(artifacts_dir, 7001)
    adapter = get_site_adapter("xdao")
    for page in (2, 3):
        cache.store_page(page, adapter.normalize_page(api, api.pages[page], page))
    reads = []
    load_page = ThreadCache.load_page

    def read_page(cache, page):
        reads.append(page)
        return load_page(cache, page)

    monkeypatch.setattr(ThreadCache, "load_page", read_page)
    result = CachedThreadFetcher(api, cache_dir=artifacts_dir).fetch(
        "7001", until_floor=4, verify_cached=verify_cached,
    )

    assert api.requests == [(7001, 1)]
    assert [post.id for post in result.posts] == [7001, 7002, 7003, 7005]
    assert max(reads) == 2 and not result.truncated
    assert ThreadCache.load(artifacts_dir, 7001).pages == 2


@pytest.mark.parametrize("verify_cached", [False, True])
def test_orphan_page_recovery_respects_the_page_cap(artifacts_dir, monkeypatch, verify_cached):
    api = build_three_page_api()
    cache = ThreadCache(artifacts_dir, 7001)
    adapter = get_site_adapter("xdao")
    for page in (2, 3):
        cache.store_page(page, adapter.normalize_page(api, api.pages[page], page))
    reads = []
    load_page = ThreadCache.load_page

    def read_page(cache, page):
        reads.append(page)
        return load_page(cache, page)

    monkeypatch.setattr(ThreadCache, "load_page", read_page)
    result = CachedThreadFetcher(api, cache_dir=artifacts_dir).fetch(
        "7001", max_pages=2, verify_cached=verify_cached,
    )

    assert api.requests == [(7001, 1)]
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104]
    assert max(reads) == 2 and result.truncated
    assert ThreadCache.load(artifacts_dir, 7001).pages == 2


def test_verifying_orphan_pages_refreshes_the_real_tail(artifacts_dir):
    api = build_three_page_api()
    cache = ThreadCache(artifacts_dir, 7001)
    adapter = get_site_adapter("xdao")
    for page in (2, 3):
        cache.store_page(page, adapter.normalize_page(api, api.pages[page], page))
    api.pages[3] = make_page(7001, 3, [make_reply(105), make_reply(106, content="已编辑")],
                             reply_count=6, page_count=3)

    result = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1).fetch(
        "7001", verify_cached=True,
    )

    assert api.requests == [(7001, 1), (7001, 3)]
    assert result.posts[-1].content == "已编辑"
    assert result.pages_reused == 1 and not result.truncated


@pytest.mark.parametrize("verify_cached", [False, True])
def test_orphan_pages_preserve_the_previous_export_tail(artifacts_dir, verify_cached):
    api = build_three_page_api()
    for payload in api.pages.values():
        payload.update(ReplyCount=8, PageCount=4)
    cache = ThreadCache(artifacts_dir, 7001)
    adapter = get_site_adapter("xdao")
    cache.store_page(2, adapter.normalize_page(api, api.pages[2], 2))
    incomplete = make_page(7001, 3, [make_reply(105)], reply_count=8, page_count=4)
    cache.store_page(3, adapter.normalize_page(api, incomplete, 3))
    previous = PreviousExport(
        3, 6, frozenset({105, 106}), 6,
        floor_ids=frozenset(str(post_id) for post_id in [7001, 101, 102, 103, 104, 105, 106]),
    )

    result = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1).fetch(
        "7001", max_pages=3, verify_cached=verify_cached, previous_export=previous,
    )

    # 旧范围无法完整核对时，也须刷新此前接受的孤立中间页。
    assert api.requests == [(7001, 1), (7001, 2), (7001, 3)]
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104, 105, 106]
    assert result.failed_pages == [] and result.meta.pages == 3
    assert result.pages_reused == 0


@pytest.mark.parametrize("verify_cached", [False, True])
@pytest.mark.parametrize("until_floor", [0, 7])
def test_orphan_pages_preserve_the_previous_visible_reply_count(artifacts_dir, verify_cached, until_floor):
    api = build_three_page_api()
    for payload in api.pages.values():
        payload.update(ReplyCount=8, PageCount=4)
    cache = ThreadCache(artifacts_dir, 7001)
    adapter = get_site_adapter("xdao")
    incomplete = make_page(7001, 2, [make_reply(103)], reply_count=8, page_count=4)
    cache.store_page(2, adapter.normalize_page(api, incomplete, 2))
    cache.store_page(3, adapter.normalize_page(api, api.pages[3], 3))
    previous = PreviousExport(
        3, 6, frozenset({105, 106}), 6,
        floor_ids=frozenset(str(post_id) for post_id in [7001, 101, 102, 103, 104, 105, 106]),
    )

    result = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1).fetch(
        "7001", max_pages=3, until_floor=until_floor,
        verify_cached=verify_cached, previous_export=previous,
    )

    assert api.requests == [(7001, 1), (7001, 2), (7001, 3)]
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104, 105, 106]
    assert result.failed_pages == [] and result.meta.pages == 3
    assert result.pages_reused == 0


@pytest.mark.parametrize("verify_cached", [False, True])
def test_orphan_pages_preserve_the_previous_floor_ids(artifacts_dir, verify_cached):
    api = build_three_page_api()
    for payload in api.pages.values():
        payload.update(ReplyCount=8, PageCount=4)
    api.pages[4] = make_page(7001, 4, [make_reply(107), make_reply(108)], reply_count=8, page_count=4)
    cache = ThreadCache(artifacts_dir, 7001)
    adapter = get_site_adapter("xdao")
    changed = make_page(7001, 2, [make_reply(103), make_reply(109)], reply_count=8, page_count=4)
    hidden = make_page(7001, 4, [make_reply(107)], reply_count=8, page_count=4)
    for page, payload in ((2, changed), (3, api.pages[3]), (4, hidden)):
        cache.store_page(page, adapter.normalize_page(api, payload, page))
    previous = PreviousExport(
        3, 6, frozenset({105, 106}), 6,
        floor_ids=frozenset(str(post_id) for post_id in [7001, 101, 102, 103, 104, 105, 106]),
    )

    result = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1).fetch(
        "7001", verify_cached=verify_cached, previous_export=previous,
    )

    assert api.requests == [(7001, 1), (7001, 2), (7001, 3), (7001, 4)]
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104, 105, 106, 107, 108]
    assert result.failed_pages == [] and not result.truncated
    assert result.pages_reused == 0


@pytest.mark.parametrize("invalid", ["thread", "main", "page", "count", "pages", "duplicate", "legacy", "missing"])
def test_orphan_pages_require_the_same_thread_page_and_snapshot(artifacts_dir, invalid):
    api = build_three_page_api()
    cache = ThreadCache(artifacts_dir, 7001)
    adapter = get_site_adapter("xdao")
    payload = adapter.normalize_page(api, api.pages[2], 2)
    if invalid == "thread":
        payload["id"] = 9001
    elif invalid == "main":
        payload["posts"][0]["id"] = 9001
    elif invalid == "page":
        payload["posts"][-1]["page"] = 3
    elif invalid == "count":
        payload["ReplyCount"] = 5
    elif invalid == "pages":
        payload["PageCount"] = 4
    elif invalid == "duplicate":
        payload = adapter.normalize_page(api, api.pages[1], 2)
    elif invalid == "legacy":
        payload = api.pages[2]
    if invalid != "missing":
        cache.store_page(2, payload)
    cache.store_page(3, adapter.normalize_page(api, api.pages[3], 3))

    result = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1).fetch("7001")

    assert api.requests == [(7001, 1), (7001, 2), (7001, 3)]
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104, 105, 106]
    assert not result.truncated


@pytest.mark.parametrize("cancel_page", [1, 2])
def test_cancelled_limited_refresh_keeps_the_longer_cache(artifacts_dir, monkeypatch, cancel_page):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1)
    fetcher.fetch("7001")
    cache = ThreadCache.load(artifacts_dir, 7001)
    previous_state = cache.path.read_bytes()
    api.pages[2] = make_page(7001, 2, [make_reply(103), make_reply(104, content="已编辑")],
                             reply_count=6, page_count=3)
    stop = threading.Event()
    store_page = ThreadCache.store_page

    def save_then_cancel(cache, page, payload):
        store_page(cache, page, payload)
        if page == cancel_page:
            stop.set()

    with monkeypatch.context() as patch:
        patch.setattr(ThreadCache, "store_page", save_then_cancel)
        cancelled = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1, stop=stop)
        with pytest.raises(ExportCancelled):
            cancelled.fetch("7001", max_pages=2, refresh_pages=True)

    assert cache.path.read_bytes() == previous_state
    api.requests.clear()
    result = fetcher.fetch("7001")
    assert api.requests == [(7001, 1)]
    assert len(result.posts) == 7 and result.posts[4].content == "已编辑"
    assert ThreadCache.load(artifacts_dir, 7001).pages == 3


@pytest.mark.parametrize("existing_cache", [False, True])
def test_cancelled_during_final_page_parse_does_not_save_index(artifacts_dir, monkeypatch, existing_cache):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1)
    cache = ThreadCache(artifacts_dir, 7001)
    if existing_cache:
        fetcher.fetch("7001")
    previous_state = cache.path.read_bytes() if cache.path.exists() else None
    stop = threading.Event()
    adapter = get_site_adapter("xdao")
    parse_thread_page = adapter.parse_thread_page

    def parse_then_cancel(payload, page):
        parsed = parse_thread_page(payload, page)
        stop.set()
        return parsed

    monkeypatch.setattr(adapter, "parse_thread_page", parse_then_cancel)
    cancelled = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1, stop=stop)
    with pytest.raises(ExportCancelled):
        cancelled.fetch("7001", max_pages=1)

    if existing_cache:
        assert cache.path.read_bytes() == previous_state
    else:
        assert not cache.path.exists()
