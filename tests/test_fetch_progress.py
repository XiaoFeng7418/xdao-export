"""页级进度按已处理的不同页面计数，单独记录抓取、复用和补抓。"""

import threading

import pytest

from tests.test_cache import (
    FakeApi, FlakyApi, RaiseOnceApi, build_three_page_api, long_thread_pages, make_fetcher,
)
from xdao.cancel import ExportCancelled


@pytest.mark.parametrize("workers", [1, 4])
def test_long_thread_counts_each_page_once_across_boundary(artifacts_dir, workers):
    api = FlakyApi(long_thread_pages(281), {101: 1})
    events = []
    fetcher = make_fetcher(api, artifacts_dir, page_workers=workers, use_cache=False,
                           page_progress=lambda *event: events.append(event))

    result = fetcher.fetch(7001)

    assert len(result.posts) == 5333
    assert sorted(page for _, page in api.requests) == sorted([*range(1, 282), 101])
    stage = "fetch" if workers == 1 else "prefetch"
    assert events == ([(1, 281, "fetch")] + [(n, 281, stage) for n in range(2, 101)]
                      + [(100, 281, "retry"), (101, 281, "retry")]
                      + [(n, 281, stage) for n in range(102, 282)])


def test_parallel_page_progress_runs_before_the_batch_finishes(artifacts_dir):
    second_ready = threading.Event()
    owner = threading.get_ident()
    waited = []

    class WaitingApi(FakeApi):
        def fetch_thread_page(self, thread_id, page=1):
            if page == 3:
                waited.append(second_ready.wait(timeout=3))
            return super().fetch_thread_page(thread_id, page)

    def progress(done, total, stage):
        assert threading.get_ident() == owner
        if done == 2:
            second_ready.set()

    api = WaitingApi(build_three_page_api().pages)
    make_fetcher(api, artifacts_dir, page_workers=2, page_progress=progress).fetch(7001)
    assert waited == [True]


def test_page_totals_reset_between_limited_resumed_and_cached_runs(artifacts_dir):
    api = build_three_page_api()
    events = []
    fetcher = make_fetcher(api, artifacts_dir, page_progress=lambda *event: events.append(event))

    fetcher.fetch(7001, max_pages=2)
    assert events == [(1, 2, "fetch"), (2, 2, "fetch")]
    events.clear()
    fetcher.fetch(7001)
    assert events == [(1, 3, "fetch"), (2, 3, "cache"), (3, 3, "fetch")]
    events.clear()
    fetcher.fetch(7001)
    assert events == [(1, 3, "fetch"), (2, 3, "cache"), (3, 3, "cache")]
    assert [page for _, page in api.requests] == [1, 2, 1, 3, 1]


@pytest.mark.parametrize("failures", [1, 2])
def test_page_gap_and_retries_do_not_advance_past_valid_count(artifacts_dir, failures):
    events = []
    api = FlakyApi(build_three_page_api().pages, {2: failures})
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1, retry_attempts=1,
                           page_progress=lambda *e: events.append(e))
    result = fetcher.fetch(7001)
    assert events[:3] == [(1, 3, "fetch"), (2, 3, "fetch"), (2, 3, "retry")]
    assert events[3:] == ([(3, 3, "retry")] if failures == 1 else [])
    assert result.failed_pages == ([] if failures == 1 else [2])


def test_parallel_fallback_preserves_order_and_retries_only_count_valid_pages(artifacts_dir):
    events = []
    pages = build_three_page_api().pages
    pages[3] = pages[2]
    api = RaiseOnceApi(pages, bad=[2])
    fetcher = make_fetcher(api, artifacts_dir, retry_attempts=1, page_progress=lambda *e: events.append(e))
    result = fetcher.fetch(7001)
    assert result.failed_pages == [3]
    assert events == [(1, 3, "fetch"), (2, 3, "prefetch"), (2, 3, "retry")]
    assert sorted(page for _, page in api.requests) == [1, 2, 2, 3, 3]


def test_failed_early_prefetch_does_not_stall_or_replay_page_progress(artifacts_dir):
    api = RaiseOnceApi(long_thread_pages(10), bad=[2])
    events = []
    fetcher = make_fetcher(api, artifacts_dir, page_progress=lambda *event: events.append(event))
    result = fetcher.fetch(7001)
    assert not result.truncated
    assert sorted(page for _, page in api.requests) == [1, 2, *range(2, 11)]
    assert events == ([(1, 10, "fetch")] + [(n, 10, "prefetch") for n in range(2, 10)]
                      + [(10, 10, "fetch")])


def test_recovering_a_duplicate_during_prefetch_returns_to_fetch(artifacts_dir):
    class RecoveredApi(FakeApi):
        def fetch_thread_page(self, thread_id, page=1):
            raw = super().fetch_thread_page(thread_id, page)
            if page == 2 and self.requests.count((thread_id, page)) == 1:
                return self.pages[1]
            return raw

    events = []
    api = RecoveredApi(long_thread_pages(5))
    fetcher = make_fetcher(api, artifacts_dir, page_progress=lambda *event: events.append(event))
    assert not fetcher.fetch(7001).truncated
    assert events[-3:] == [(1, 5, "retry"), (2, 5, "retry"), (5, 5, "fetch")]


@pytest.mark.parametrize("stage", ["fetch", "cache", "retry"])
def test_cancel_from_page_callback_stops_the_fetch(artifacts_dir, stage):
    stop = threading.Event()
    events = []

    def progress(done, total, current):
        assert not stop.is_set()
        events.append((done, total, current))
        if current == stage:
            stop.set()

    if stage == "cache":
        make_fetcher(build_three_page_api(), artifacts_dir).fetch(7001)
    api = FlakyApi(build_three_page_api().pages, {2: 1})
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1, page_progress=progress, stop=stop)
    with pytest.raises(ExportCancelled):
        fetcher.fetch(7001)
    assert events[-1][2] == stage
    assert [page for _, page in api.requests] == ([1, 2, 3] if stage == "retry" else [1])
