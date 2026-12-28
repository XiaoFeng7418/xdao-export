"""离线测试分页抓取、缓存校验和断点续传。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from xdao.cache import (
    DEFAULT_PAGE_WORKERS,
    PAGE_WORKERS_MAX,
    CachedThreadFetcher,
    PreviousExport,
    SAFETY_MAX_PAGES,
    ThreadCache,
    cache_dir_candidates,
    default_cache_dir,
    filter_until_thread_id,
    parse_reply_count,
    normalize_page_workers,
    parse_thread_id,
    post_fingerprint,
    resolve_cache_dir,
    until_thread_text,
)
from xdao.cancel import ExportCancelled
from xdao.client import Post, XdaoError

PO_HASH = "POCOOKIE"


def make_page(
    thread_id: int,
    page: int,
    replies: list[dict],
    *,
    reply_count: int,
    page_count: int,
    title: str = "测试串标题",
) -> dict:
    """模拟分页响应。各页重复同一主帖，避免页码变化被误判为正文编辑。"""
    return {
        "id": thread_id,
        "fid": 4,
        "ReplyCount": reply_count,
        "PageCount": page_count,
        "title": title,
        "user_hash": PO_HASH,
        "name": "无名氏",
        "now": "2026-09-23 12:00",
        "content": "主帖正文",
        "img": "",
        "ext": "",
        "admin": 0,
        "Replies": replies,
    }


def make_reply(post_id: int, cookie: str = "userA", content: str | None = None) -> dict:
    return {
        "id": post_id,
        "user_hash": cookie,
        "name": "无名氏",
        "title": "",
        "content": content if content is not None else f"回复 {post_id}",
        "now": "2026-09-23 12:01",
        "img": "",
        "ext": "",
        "admin": 0,
    }


class FakeApi:
    """按页码返回预设数据，并记录每次请求的串号和页码。"""

    def __init__(self, pages: dict[int, dict]) -> None:
        self.pages = pages
        self.requests: list[tuple[int, int]] = []
        self.last_page_count = 1
        self.last_page_index = 1
        self.cdn_path = "https://image.nmb.best/"
        # 沿用 XdaoClient 的分页解析逻辑。
        from xdao.client import XdaoClient

        self._real = XdaoClient()
        self._real.cdn_path = self.cdn_path

    def fetch_thread_page(self, thread_id: int, page: int = 1) -> dict:
        self.requests.append((thread_id, page))
        payload = self.pages.get(page)
        if payload is None:
            # 未预设的页返回空回复列表。
            payload = make_page(thread_id, page, [], reply_count=0, page_count=1)
        self.last_page_count = int(payload.get("PageCount") or 1)
        self.last_page_index = page
        return payload

    def parse_thread_page(self, payload: dict, page: int | None = None) -> dict:
        return self._real.parse_thread_page(payload, page or self.last_page_index)

    def image_url(self, img: str, ext: str, thumb: bool = False) -> str:
        return f"{self.cdn_path}image/{img}{ext}"


def build_three_page_api() -> FakeApi:
    """模拟三页数据，每页两条回复，含主帖共七楼。"""
    return FakeApi(
        {
            1: make_page(7001, 1, [make_reply(101), make_reply(102)], reply_count=6, page_count=3),
            2: make_page(7001, 2, [make_reply(103), make_reply(104)], reply_count=6, page_count=3),
            3: make_page(7001, 3, [make_reply(105), make_reply(106)], reply_count=6, page_count=3),
        }
    )


def post_limit_api() -> FakeApi:
    return FakeApi({
        page: make_page(7001, page, [make_reply(i) for i in ids], reply_count=6, page_count=3)
        for page, ids in enumerate(((7002, 7003), (7005, 7006), (7007, 7008)), 1)
    })


@pytest.mark.parametrize('limits,expected,page', [
    ({'until_floor': 1}, [7001], 1),
    ({'until_post_id': 7001}, [7001], 1),
    ({'until_floor': 3}, [7001, 7002, 7003], 1),
    ({'until_post_id': 7004}, [7001, 7002, 7003], 2),
    ({'until_floor': 4, 'until_post_id': 7008}, [7001, 7002, 7003, 7005], 2),
    ({'until_floor': 6, 'until_post_id': 7005}, [7001, 7002, 7003, 7005], 2),
    ({'until_post_id': 7006}, [7001, 7002, 7003, 7005, 7006], 2),
])
def test_post_limit_stops_without_prefetch(limits, expected, page):
    api = post_limit_api()
    progress = []
    fetcher = CachedThreadFetcher(api, use_cache=False, page_workers=6,
                                  page_progress=lambda done, total, stage: progress.append((done, total)))
    result = fetcher.fetch('7001', **limits)
    assert [p.id for p in result.posts] == expected
    assert api.requests == [(7001, n) for n in range(1, page + 1)]
    assert not result.truncated and not result.failed_pages and not result.retry_note
    assert f'No.{expected[-1]}' in result.limit_note and f'第 {len(expected)} 楼' in result.limit_note
    assert result.meta.pages == page and progress[-1] == (page, page)
    assert result.new_posts == len(expected) and fetcher.page_workers == 6


def test_post_limit_counts_unique_posts_and_does_not_shorten_cache(artifacts_dir, monkeypatch):
    api = post_limit_api()
    api.pages[2]['Replies'][:0] = [make_reply(7003), make_reply(7003)]
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, retry_delay=0)
    limited = fetcher.fetch('7001', until_floor=4)
    assert [p.id for p in limited.posts] == [7001, 7002, 7003, 7005]
    cache = ThreadCache.load(artifacts_dir, 7001)
    assert cache.pages == 2 and cache.declared_pages == 3
    assert cache.load_page(2)['posts'][-1]['id'] == 7006
    api.requests.clear()
    full = fetcher.fetch('7001')
    assert [p.id for p in full.posts] == [7001, 7002, 7003, 7005, 7006, 7007, 7008]
    assert api.requests == [(7001, 1), (7001, 3)] and not full.limit_note
    reads = []
    original_load = ThreadCache.load_page

    def read(cache, number):
        reads.append(number)
        return original_load(cache, number)

    monkeypatch.setattr(ThreadCache, 'load_page', read)
    api.requests.clear()
    again = fetcher.fetch('7001', until_post_id=7005, verify_cached=True)
    assert api.requests == [(7001, 1)] and max(reads) == 2
    assert again.posts == limited.posts and not again.truncated
    assert ThreadCache.load(artifacts_dir, 7001).pages == 3
    assert fetcher.fetch('7001').posts == full.posts
    assert api.requests == [(7001, 1), (7001, 1)]


@pytest.mark.parametrize('retry', [0, 1])
def test_post_limit_waits_for_missing_page(monkeypatch, retry):
    api = post_limit_api()
    fetch = api.fetch_thread_page

    def flaky(thread_id, page):
        data = fetch(thread_id, page)
        if page == 2 and len(api.requests) == 2:
            raise XdaoError('断线')
        return data

    monkeypatch.setattr(api, 'fetch_thread_page', flaky)
    result = CachedThreadFetcher(api, use_cache=False, retry_attempts=retry, retry_delay=0).fetch(
        '7001', until_floor=4)
    assert api.requests == [(7001, 1)] + [(7001, 2)] * (retry + 1)
    assert result.posts[-1].id == (7005 if retry else 7003)
    assert result.truncated == (not retry)
    assert result.failed_pages == ([] if retry else [2])
    assert ('补抓成功' if retry else '断线') in result.retry_note


@pytest.mark.parametrize('floor,missing', [(4, False), (5, True)])
def test_post_limit_checks_only_the_known_prefix_on_overlapping_pages(artifacts_dir, floor, missing):
    api = post_limit_api()
    fetcher = make_fetcher(api, artifacts_dir)
    full = fetcher.fetch(7001)
    api.pages[2]['Replies'] = [make_reply(7003), make_reply(7005)]
    api.requests.clear()
    result = fetcher.fetch(7001, refresh_pages=True, until_floor=floor)
    assert result.truncated == missing and result.failed_pages == ([2] if missing else [])
    assert [p.id for p in result.posts] == [p.id for p in full.posts[:3 if missing else 4]]
    assert ('未达到' in result.limit_note) == missing
    assert '页数上限' not in result.retry_note
    if not missing:
        assert api.requests == [(7001, 1), (7001, 2)]
        assert fetcher.fetch(7001).posts == full.posts


@pytest.mark.parametrize('total', [4, 5])
def test_post_limit_never_counts_past_an_unconfirmed_former_tail(artifacts_dir, total):
    api = FakeApi(long_thread_pages(3))
    fetcher = make_fetcher(api, artifacts_dir, page_workers=6)
    fetcher.fetch(7001)
    api.pages = long_thread_pages(total)
    api.requests.clear()
    complete = api.pages[3]['Replies']
    api.pages[3]['Replies'] = complete[:13]
    partial = fetcher.fetch(7001, until_floor=55)
    assert partial.truncated and partial.failed_pages == [3] and '未达到' in partial.limit_note
    assert [p.id for p in partial.posts] == [7001, *range(8000, 8038)]
    assert '页数上限' not in partial.retry_note and max(p for _, p in api.requests) <= 4
    api.pages[3]['Replies'] = complete
    api.requests.clear()
    fixed = fetcher.fetch(7001, until_floor=55)
    assert [p.id for p in fixed.posts] == [7001, *range(8000, 8054)]
    assert not fixed.truncated and api.requests == [(7001, 1), (7001, 3)]


def test_post_limit_after_page_100_skips_later_pages_even_with_six_workers():
    api = FakeApi(long_thread_pages())
    result = CachedThreadFetcher(api, use_cache=False, page_workers=6).fetch(7001, until_floor=1902)
    assert api.requests == [(7001, i) for i in range(1, 102)]
    assert result.posts[-1].id == 9900 and len(result.posts) == 1902 and not result.truncated


def test_post_limit_uses_known_prefix_when_homepage_underreports(artifacts_dir):
    api = FakeApi(long_thread_pages())
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    full = fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    snapshot = cache.path.read_bytes(), cache.load_page(1)
    api.pages[1]['PageCount'] = 100
    api.requests.clear()

    prefix = fetcher.fetch(7001, until_floor=120)
    assert prefix.posts == full.posts[:120] and not prefix.truncated
    assert api.requests == [(7001, 1)]

    short = fetcher.fetch(7001, until_floor=1902)
    assert short.truncated and short.posts == full.posts[:1901]
    assert all(s in short.retry_note for s in ('100', '104', '不一致'))
    assert '页数上限' not in short.retry_note and '未达到' in short.limit_note
    assert api.requests == [(7001, 1), (7001, 1)]
    assert (cache.path.read_bytes(), cache.load_page(1)) == snapshot

    with pytest.raises(XdaoError, match='首页只显示 100 页'):
        fetcher.fetch(7001)
    api.pages[1]['PageCount'] = 104
    api.requests.clear()
    assert fetcher.fetch(7001).posts == full.posts and api.requests == [(7001, 1)]


def test_post_limit_ignores_page_count_disagreement_after_reaching_target():
    api = FakeApi(long_thread_pages())
    api.pages[1]['PageCount'] = 100
    fetcher = CachedThreadFetcher(api, use_cache=False, page_workers=6)
    prefix = fetcher.fetch(7001, until_floor=120)
    assert [p.id for p in prefix.posts] == [7001, *range(8000, 8119)]
    assert not prefix.truncated and api.requests == [(7001, n) for n in range(1, 8)]

    api.requests.clear()
    short = fetcher.fetch(7001, until_floor=1902)
    assert short.truncated and len(short.posts) == 1901 and '未达到' in short.limit_note
    assert all(s in short.retry_note for s in ('100', '104', '不一致'))
    assert api.requests == [(7001, n) for n in range(1, 101)]


def test_post_limit_distinguishes_short_thread_from_page_cap():
    fetcher = CachedThreadFetcher(post_limit_api(), use_cache=False)
    capped = fetcher.fetch('7001', max_pages=1, until_floor=5)
    assert capped.truncated and '页数上限' in capped.retry_note and '未达到' in capped.limit_note
    short = fetcher.fetch('7001', until_post_id=7010)
    assert not short.truncated and short.posts[-1].id == 7008 and '未达到' in short.limit_note
    with pytest.raises(XdaoError, match='截止回复号'):
        fetcher.fetch('7001', until_post_id=6999)


# 串号解析


@pytest.mark.parametrize(
    "value,expected",
    [
        ("7001", 7001),
        (7001, 7001),
        ("https://www.nmbxd1.com/t/7001", 7001),
        ("https://www.nmbxd1.com/Forum/po/id/7001/page/4.html", 7001),
        ("https://www.nmbxd1.com/m/t/7001?page=64", 7001),
        ("  https://www.nmbxd1.com/thread/7001  ", 7001),
        ("https://bog.ac/t/9/2", 9),
        ("bog.ac/t/9/2", 9),
        ("other.example/t/789", None),
        ("123.5", None),
        ("https://bog.ac/t/7001/0", None),
        ("https://bog.ac.evil.example/t/7001", None),
        ("https://[broken/t/7001", None),
        ("/t/7001", 7001),
        ("7001串", 7001),
        ("²", None),
        ("不是网址", None),
        ("", None),
        (None, None),
        (True, None),  # bool 是 int 的子类，仍需排除
        (0, None),
        ("0", None),
        ("12345abc", None),  # 不能将数字前缀识别为串号
        ("abcdef12345", None),
    ],
)
def test_parse_thread_id(value, expected):
    assert parse_thread_id(value) == expected


def test_parse_reply_count_tolerates_bad_values():
    assert parse_reply_count({"ReplyCount": 12}) == 12
    assert parse_reply_count({"ReplyCount": "12"}) == 12
    assert parse_reply_count({"ReplyCount": None}) == 0
    assert parse_reply_count({"ReplyCount": "abc"}) == 0
    assert parse_reply_count({}) == 0


# 缓存状态文件


def test_cache_round_trip(artifacts_dir):
    cache = ThreadCache.load(artifacts_dir, 7001)
    assert cache.pages == 0
    cache.reply_count = 6
    cache.pages = 3
    cache.last_fetch_at = 1700000000.0
    cache.fingerprints["101"] = "abc"
    cache.save()

    again = ThreadCache.load(artifacts_dir, 7001)
    assert again.reply_count == 6
    assert again.pages == 3
    assert again.fingerprints["101"] == "abc"
    assert again.last_fetch_at == 1700000000.0
    assert "3 页" in again.describe()


def test_cache_ignores_corrupt_state(artifacts_dir):
    path = artifacts_dir / "threads" / "7001.json"
    path.parent.mkdir(parents=True)
    path.write_text("{ 这不是合法 JSON", encoding="utf-8")
    cache = ThreadCache.load(artifacts_dir, 7001)
    assert cache.pages == 0


def test_cache_ignores_an_overflowing_declared_page_count(artifacts_dir):
    cache = ThreadCache.load(artifacts_dir, 7001)
    cache.pages = 3
    cache.save()
    record = json.loads(cache.path.read_text(encoding="utf-8"))
    record["declared_pages"] = float("inf")
    cache.path.write_text(json.dumps(record), encoding="utf-8")
    loaded = ThreadCache.load(artifacts_dir, 7001)
    assert loaded.pages == 3 and loaded.declared_pages == 0


@pytest.mark.parametrize("invalid", [None, {}, [1, 2], [[True]], [[-1]], [[1], [1]], [[1], [], [], []]])
def test_invalid_page_replies_do_not_discard_the_cache(artifacts_dir, invalid):
    cache = ThreadCache(artifacts_dir, 7001, pages=3, declared_pages=3, reply_count=6)
    cache.save()
    record = json.loads(cache.path.read_text(encoding="utf-8"))
    record["page_replies"] = invalid
    cache.path.write_text(json.dumps(record), encoding="utf-8")
    loaded = ThreadCache.load(artifacts_dir, 7001)
    assert loaded.pages == 3 and loaded.page_replies == []


def test_cache_ignores_old_version(artifacts_dir):
    path = artifacts_dir / "threads" / "7001.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 0, "pages": 9}), encoding="utf-8")
    assert ThreadCache.load(artifacts_dir, 7001).pages == 0


def test_page_store_and_load(artifacts_dir):
    cache = ThreadCache.load(artifacts_dir, 7001)
    payload = make_page(7001, 1, [], reply_count=0, page_count=1)
    cache.store_page(1, payload)
    assert cache.load_page(1) == payload
    assert cache.load_page(2) is None
    cache.clear()
    assert cache.load_page(1) is None


def test_default_cache_dir_uses_appdata(artifacts_dir, monkeypatch):
    monkeypatch.setenv("APPDATA", str(artifacts_dir))
    assert default_cache_dir() == artifacts_dir / "xdao-export" / ".cache"
    assert default_cache_dir(artifacts_dir / "out") == artifacts_dir / "out" / ".cache"


def test_post_fingerprint_changes_with_content():
    base = Post(
        id=1, user_hash="u", name="n", title="t", content="正文", now="now",
        img="", ext="", admin=0,
    )
    same = Post(
        id=1, user_hash="u", name="n", title="t", content="正文", now="now",
        img="", ext="", admin=0,
    )
    edited = Post(
        id=1, user_hash="u", name="n", title="t", content="改过的正文", now="now",
        img="", ext="", admin=0,
    )
    assert post_fingerprint(base) == post_fingerprint(same)
    assert post_fingerprint(base) != post_fingerprint(edited)


# 首次抓取、缓存复用与增量更新


def test_first_fetch_pages_through_and_deduplicates(artifacts_dir):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)

    result = fetcher.fetch(7001)

    # 各页都包含主帖，合并后只保留一次。
    assert len(result.posts) == 7
    assert len({p.id for p in result.posts}) == 7
    assert result.meta.reply_count == 6
    assert result.meta.pages == 3
    assert result.meta.po_hash == PO_HASH
    assert result.pages_fetched == 2  # pages_fetched 不含首页
    assert result.from_cache is False
    assert [p.page for p in result.posts if not p.is_po] == [1, 1, 2, 2, 3, 3]
    assert api.requests == [(7001, 1), (7001, 2), (7001, 3)]


def test_second_fetch_reuses_cache_with_one_request(artifacts_dir):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)
    fetcher.fetch(7001)
    request_count = len(api.requests)

    api.requests.clear()
    result = fetcher.fetch(7001)

    assert api.requests == [(7001, 1)]
    assert len(result.posts) == 7
    assert result.pages_fetched == 0
    assert result.from_cache is True
    assert result.changed is False
    assert request_count == 3


def test_cache_disabled_always_pages_through(artifacts_dir):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, use_cache=False)
    fetcher.fetch(7001)
    api.requests.clear()
    fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 2), (7001, 3)]


def test_incremental_fetch_only_downloads_missing_pages(artifacts_dir):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)
    fetcher.fetch(7001)

    # 新增两条回复，串从三页增至四页。
    api.pages[1] = make_page(
        7001, 1, [make_reply(101), make_reply(102)], reply_count=8, page_count=4
    )
    api.pages[4] = make_page(
        7001, 4, [make_reply(107), make_reply(108)], reply_count=8, page_count=4
    )
    api.requests.clear()

    result = fetcher.fetch(7001)

    assert api.requests == [(7001, 1), (7001, 4)]
    assert result.pages_fetched == 1
    # 每轮刷新首页检查新回复，只复用第 2、3 页。
    assert result.pages_reused == 2
    assert len(result.posts) == 9
    assert result.new_posts == 2
    assert result.edited_posts == 0
    assert result.changed is True
    assert "增量更新" in result.reason


def test_more_replies_on_same_last_page_refresh_only_that_page(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[1]["ReplyCount"] = 7
    api.pages[3] = make_page(7001, 3, [make_reply(i) for i in (105, 106, 107)], reply_count=7, page_count=3)
    api.requests.clear()
    update = fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 3)]
    assert update.new_posts == 1 and update.posts[-1].id == 107
    api.requests.clear()
    same = make_fetcher(api, artifacts_dir).fetch(7001)
    assert api.requests == [(7001, 1)] and not same.changed and same.posts[-1].id == 107


@pytest.mark.parametrize("workers", [1, 2])
def test_short_old_tail_is_completed_when_new_page_appears(artifacts_dir, workers):
    api = build_three_page_api()
    api.pages[1]["ReplyCount"] = 5
    api.pages[3] = make_page(7001, 3, [make_reply(105)], reply_count=5, page_count=3)
    fetcher = make_fetcher(api, artifacts_dir, page_workers=workers)
    fetcher.fetch(7001)
    api.pages[1].update(PageCount=4, ReplyCount=7)
    api.pages[3] = make_page(7001, 3, [make_reply(105), make_reply(106)], reply_count=7, page_count=4)
    api.pages[4] = make_page(7001, 4, [make_reply(107)], reply_count=7, page_count=4)
    api.requests.clear()
    result = fetcher.fetch(7001)
    assert sorted(api.requests) == [(7001, 1), (7001, 3), (7001, 4)]
    assert result.new_posts == 2 and [p.id for p in result.posts[-2:]] == [106, 107]


@pytest.mark.parametrize("workers", [1, 4])
def test_short_first_page_does_not_hide_growth_on_old_tail(artifacts_dir, workers):
    api = FakeApi(long_thread_pages(3))
    del api.pages[1]["Replies"][12:]
    fetcher = make_fetcher(api, artifacts_dir, page_workers=workers)
    fetcher.fetch(7001)
    api.pages = long_thread_pages(4)
    del api.pages[1]["Replies"][12:]
    api.requests.clear()
    full = fetcher.fetch(7001)
    assert not full.truncated and sorted(p for _, p in api.requests) == [1, 3, 4]
    assert [p.id for p in full.posts] == [7001, *range(8000, 8012), *range(8019, 8069)]


@pytest.mark.parametrize("growth,second", [(True, [104, 105, 106]), (False, [104]), (False, [104, 105])])
def test_old_replies_can_move_to_earlier_pages(artifacts_dir, growth, second):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    total = 6 + int(growth)
    for page, ids in enumerate(([101, 102, 103], second, range(second[-1] + 1, 101 + total)), 1):
        api.pages[page].update(ReplyCount=total, Replies=[make_reply(i) for i in ids])
    for refresh in (True, False):
        api.requests.clear()
        full = fetcher.fetch(7001, refresh_pages=refresh)
        assert not full.truncated and [p.id for p in full.posts] == [7001, *range(101, 101 + total)]
        assert sorted(p for _, p in api.requests) == ([1, 2, 3] if refresh else [1])


@pytest.mark.parametrize("returned", [12, 13, 18])
@pytest.mark.parametrize("limit", [0, 2, 3])
def test_partial_growth_on_former_last_page_is_retried(artifacts_dir, returned, limit):
    api = FakeApi(long_thread_pages(3))
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    old_tail = cache.page_path(3).read_bytes()
    api.pages = long_thread_pages(4)
    replies = api.pages[3]["Replies"]
    api.pages[3]["Replies"] = replies[:returned]
    if limit:
        fetcher.fetch(7001, max_pages=limit)
    for _ in range(2):
        api.requests.clear()
        short = fetcher.fetch(7001)
        assert short.failed_pages == [3] and short.truncated and not short.suggest_login
        assert api.requests.count((7001, 3)) == 3 and cache.page_path(3).read_bytes() == old_tail
    api.pages[3]["Replies"] = replies
    api.requests.clear()
    full = fetcher.fetch(7001)
    assert not full.truncated and [p.id for p in full.posts] == [7001, *range(8000, 8069)]
    assert sorted(p for _, p in api.requests) == [1, 3, 4]
    api.requests.clear()
    assert len(fetcher.fetch(7001).posts) == 70 and api.requests == [(7001, 1)]


def test_recheck_cached_page_when_reply_count_matches_but_ids_changed(artifacts_dir):
    api = FakeApi(long_thread_pages(3))
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    # 分页文件先于索引写入，回复数不变但最后一楼与新末页重复。
    page = cache.load_page(2)
    page["posts"][-1]["id"] = 8068
    cache.store_page(2, page)
    api.pages = long_thread_pages(4)
    api.requests.clear()
    recovered = fetcher.fetch(7001)
    assert (7001, 2) in api.requests
    assert [p.id for p in recovered.posts] == [7001, *range(8000, 8069)]
    api.requests.clear()
    assert len(fetcher.fetch(7001).posts) == 70 and api.requests == [(7001, 1)]


def test_watch_repairs_a_shared_cache_that_lost_a_previous_reply(artifacts_dir):
    api = FakeApi(long_thread_pages(3))
    fetcher = make_fetcher(api, artifacts_dir)
    old = fetcher.fetch(7001, max_pages=0)
    previous = PreviousExport(
        3, 50, frozenset(p.id for p in old.posts if p.page == 3), 50,
        floor_ids=frozenset(str(p.id) for p in old.posts),
    )
    # 另一任务首次抓取时少读了一楼。新增的 19 楼使总数仍超过监控记录。
    api.pages = long_thread_pages(4)
    lost = api.pages[2]["Replies"].pop()
    shared = make_fetcher(api, artifacts_dir / "shared")
    assert len(shared.fetch(7001).posts) == 69
    api.pages[2]["Replies"].append(lost)
    api.requests.clear()
    repaired = shared.fetch(7001, previous_export=previous)
    assert (7001, 2) in api.requests and [p.id for p in repaired.posts] == [7001, *range(8000, 8069)]
    api.requests.clear()
    assert len(shared.fetch(7001).posts) == 70 and api.requests == [(7001, 1)]


@pytest.mark.parametrize("returned", [13, 18])
def test_former_tail_with_an_existing_hidden_reply(artifacts_dir, returned):
    api = FakeApi(long_thread_pages(3))
    api.pages[1]["Replies"].pop(3)
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    assert len(fetcher.fetch(7001).posts) == 50
    api.pages = long_thread_pages(4)
    api.pages[1]["Replies"].pop(3)
    replies = api.pages[3]["Replies"]
    api.pages[3]["Replies"] = replies[:returned]
    partial = fetcher.fetch(7001)
    assert partial.failed_pages == [3] and partial.truncated
    api.pages[3]["Replies"] = replies
    api.requests.clear()
    assert len(fetcher.fetch(7001).posts) == 69 and [p for _, p in api.requests] == [1, 3, 4]
    api.requests.clear()
    assert len(fetcher.fetch(7001).posts) == 69 and api.requests == [(7001, 1)]


def test_former_last_page_catches_up_during_retry(artifacts_dir):
    class DelayedApi(FakeApi):
        def fetch_thread_page(self, thread_id, page=1):
            raw = super().fetch_thread_page(thread_id, page)
            if page == 3 and len(self.pages) == 4 and self.requests.count((7001, 3)) == 1:
                return dict(raw, Replies=raw["Replies"][:13])
            return raw

    api = DelayedApi(long_thread_pages(3))
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    fetcher.fetch(7001)
    api.requests.clear()
    api.pages = long_thread_pages(4)
    full = fetcher.fetch(7001)
    assert [p for _, p in api.requests] == [1, 3, 4, 3]
    assert "补抓成功" in full.retry_note and not full.truncated
    assert [p.id for p in full.posts] == [7001, *range(8000, 8069)]
    api.requests.clear()
    assert len(fetcher.fetch(7001).posts) == 70 and api.requests == [(7001, 1)]


def test_short_old_tail_can_stay_short_if_growth_is_on_the_new_page(artifacts_dir):
    api = FakeApi(long_thread_pages(3))
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages = long_thread_pages(4)
    api.pages[4]["Replies"][:0] = api.pages[3]["Replies"][12:]
    del api.pages[3]["Replies"][12:]
    full = fetcher.fetch(7001)
    assert not full.truncated and [p.id for p in full.posts] == [7001, *range(8000, 8069)]


def test_tail_change_outside_page_limit_is_found_when_limit_is_lifted(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[1]["ReplyCount"] = 7
    api.pages[3] = make_page(7001, 3, [make_reply(i) for i in (105, 106, 107)], reply_count=7, page_count=3)
    api.requests.clear()
    limited = fetcher.fetch(7001, max_pages=2, verify_cached=True)
    assert limited.meta.pages == 2 and api.requests == [(7001, 1)]
    api.requests.clear()
    full = fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 3)] and full.posts[-1].id == 107


def test_page_limit_preserves_the_full_tail_fingerprint(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    full = ThreadCache.load(artifacts_dir, 7001)
    original = full.page_path(3).read_bytes()
    api.pages[3]["Replies"][-1]["content"] = "末页修订"
    fetcher.fetch(7001, verify_cached=True)
    verified = ThreadCache.load(artifacts_dir, 7001)

    fetcher.fetch(7001, max_pages=2)
    limited = ThreadCache.load(artifacts_dir, 7001)
    assert limited.pages == limited.last_page_count == 3
    assert limited.last_page_hash == verified.last_page_hash

    full.page_path(3).write_bytes(original)  # 模拟末页文件回退但指纹未变
    api.requests.clear()
    assert fetcher.fetch(7001).posts[-1].content == "末页修订"
    assert api.requests == [(7001, 1), (7001, 3)]


@pytest.mark.parametrize("new_page", [False, True])
def test_repeated_tail_refresh_keeps_previous_snapshot_and_retries(artifacts_dir, new_page):
    api = build_three_page_api()
    api.pages[1]["ReplyCount"] = 5
    api.pages[3] = make_page(7001, 3, [make_reply(105)], reply_count=5, page_count=3)
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    files = (cache.path, cache.page_path(1), cache.page_path(3))
    original = [path.read_bytes() for path in files]

    total = 4 if new_page else 3
    replies = 7 if new_page else 6
    api.pages[1].update(ReplyCount=replies, PageCount=total)
    api.pages[3] = api.pages[2]
    result = fetcher.fetch(7001)
    assert result.failed_pages == [3] and result.meta.pages == 2 and result.truncated
    assert [path.read_bytes() for path in files] == original

    api.pages[3] = make_page(7001, 3, [make_reply(105), make_reply(106)], reply_count=replies, page_count=total)
    if new_page:
        api.pages[4] = make_page(7001, 4, [make_reply(107)], reply_count=7, page_count=4)
    api.requests.clear()
    recovered = fetcher.fetch(7001)
    assert [p for _, p in api.requests] == ([1, 3, 4] if new_page else [1, 3])
    assert not recovered.truncated and len(recovered.posts) == replies + 1


@pytest.mark.parametrize("attempts", [0, 2])
def test_overlap_can_move_the_last_reply_to_the_next_page(artifacts_dir, attempts):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir, retry_attempts=attempts)
    original = fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    cache.page_path(2).unlink()
    api.pages[2]["Replies"] = [make_reply(102), make_reply(103)]
    api.pages[3]["Replies"] = [make_reply(i) for i in (104, 105, 106)]
    result = fetcher.fetch(7001)
    assert not result.truncated and [p.id for p in result.posts] == [p.id for p in original.posts]
    assert ThreadCache.load(artifacts_dir, 7001).page_replies == [[101, 102], [103], [104, 105, 106]]
    api.requests.clear()
    assert not fetcher.fetch(7001).truncated and api.requests == [(7001, 1)]


@pytest.mark.parametrize("limit,tail", [(2, [104, 105, 106]), (0, [105, 106, 107]), (0, [104, 106])])
def test_overlap_needs_all_old_replies_in_the_requested_range(artifacts_dir, limit, tail):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    cache.page_path(2).unlink()
    api.pages[2]["Replies"] = [make_reply(102), make_reply(103)]
    api.pages[3]["Replies"] = [make_reply(i) for i in tail]
    api.requests.clear()
    failed = fetcher.fetch(7001, max_pages=limit)
    assert failed.truncated and failed.failed_pages == [2]
    if limit:
        assert (7001, 3) not in api.requests
    assert not cache.page_path(2).exists()
    api.pages[3]["Replies"] = [make_reply(i) for i in (104, 105, 106)]
    restored = fetcher.fetch(7001)
    assert not restored.truncated and [p.id for p in restored.posts] == [7001, *range(101, 107)]


@pytest.mark.parametrize("missing", [1, 2, 3])
@pytest.mark.parametrize("limit", [0, 2])
def test_index_protects_old_tail_after_cache_loss(artifacts_dir, missing, limit):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    for page in api.pages.values():
        page["ReplyCount"] = 7
    if limit:
        fetcher.fetch(7001, max_pages=limit)
    ThreadCache.load(artifacts_dir, 7001).page_path(missing).unlink()
    api.pages[3]["Replies"] = [make_reply(106), make_reply(107)]
    for _ in range(2):
        assert fetcher.fetch(7001).failed_pages == [3]
    api.pages[3]["Replies"].insert(0, make_reply(105))
    assert [p.id for p in fetcher.fetch(7001).posts] == [7001, *range(101, 108)]


@pytest.mark.parametrize("pages", [1, 3])
def test_same_page_growth_cannot_replace_the_only_old_reply(artifacts_dir, pages):
    api = build_three_page_api()
    for payload in api.pages.values():
        payload.update(ReplyCount=pages * 2 - 1, PageCount=pages)
    api.pages[pages]["Replies"].pop(0)
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    saved = cache.page_path(pages).read_bytes()
    for payload in api.pages.values():
        payload["ReplyCount"] += 1
    present = api.pages[pages]["Replies"].pop()
    api.pages[pages]["Replies"] = [make_reply(107)]
    if pages == 1:
        with pytest.raises(XdaoError, match="第 1 页"):
            fetcher.fetch(7001)
    else:
        assert fetcher.fetch(7001).failed_pages == [pages]
    assert cache.page_path(pages).read_bytes() == saved
    api.pages[pages]["Replies"].insert(0, present)
    recovered = fetcher.fetch(7001)
    assert not recovered.truncated and [p.id for p in recovered.posts[-2:]] == [present["id"], 107]


def test_legacy_snapshot_protects_the_old_tail_when_a_new_page_appears(artifacts_dir):
    api = FakeApi(long_thread_pages(3))
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    record = json.loads(cache.path.read_text(encoding="utf-8"))
    record.pop("page_replies")
    cache.path.write_text(json.dumps(record), encoding="utf-8")
    original = cache.page_path(3).read_bytes()

    api.pages = long_thread_pages(4)
    replies = api.pages[3]["Replies"]
    api.pages[3]["Replies"] = replies[:1]
    failed = fetcher.fetch(7001)
    assert failed.failed_pages == [3] and failed.truncated
    assert cache.page_path(3).read_bytes() == original
    api.pages[3]["Replies"] = replies
    restored = fetcher.fetch(7001)
    assert not restored.truncated and len(restored.posts) == restored.meta.reply_count + 1
    assert list(map(len, ThreadCache.load(artifacts_dir, 7001).page_replies)) == [19, 19, 19, 12]


@pytest.mark.parametrize("old_ids", [(105,), (104, 105), (107,)])
def test_verified_tail_subset_does_not_replace_the_full_page(artifacts_dir, old_ids):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    original = cache.page_path(3).read_bytes()
    api.pages[3]["Replies"] = [make_reply(i) for i in old_ids]

    result = fetcher.fetch(7001, verify_cached=True)
    assert "校验失败" in result.reason and not result.changed
    assert cache.page_path(3).read_bytes() == original
    assert result.posts[-1].id == fetcher.fetch(7001).posts[-1].id == 106


@pytest.mark.parametrize("old_ids", [(105,), (105, 106), (106, 105), (104, 105), (106, 107), (107, 108)])
def test_growth_after_limited_export_requires_a_new_tail_id(artifacts_dir, old_ids):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[1]["ReplyCount"] = 7
    fetcher.fetch(7001, max_pages=2)
    cache = ThreadCache.load(artifacts_dir, 7001)
    files = (cache.path, cache.page_path(1), cache.page_path(3))
    original = [path.read_bytes() for path in files]
    api.pages[3] = make_page(7001, 3, [make_reply(i) for i in old_ids], reply_count=7, page_count=3)
    api.requests.clear()
    failed = fetcher.fetch(7001)
    assert failed.truncated and failed.failed_pages == [3]
    assert api.requests == [(7001, 1)] + [(7001, 3)] * 3
    assert [path.read_bytes() for path in files] == original

    api.pages[3]["Replies"] = [make_reply(i) for i in (105, 106, 107)]
    api.requests.clear()
    recovered = fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 3)]
    assert not recovered.truncated and recovered.new_posts == 1 and recovered.posts[-1].id == 107


@pytest.mark.parametrize("remaining,limit,refresh", [([], 0, False), ([101], 1, False), ([], 0, True), ([107], 0, False)])
def test_missing_first_page_replies_preserve_cached_snapshot(artifacts_dir, remaining, limit, refresh):
    api = build_three_page_api()
    original = make_fetcher(api, artifacts_dir).fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    files = [cache.path, cache.page_path(1), cache.page_path(3)]
    snapshot = [p.read_bytes() for p in files]
    replies = api.pages[1]["Replies"]
    api.pages[1]["Replies"] = [make_reply(i) for i in remaining]
    api.requests.clear()

    with pytest.raises(XdaoError, match="第 1 页"):
        make_fetcher(api, artifacts_dir).fetch(7001, max_pages=limit, refresh_pages=refresh)
    assert api.requests == [(7001, 1)]
    assert [p.read_bytes() for p in files] == snapshot

    api.pages[1]["Replies"] = replies
    api.requests.clear()
    restored = make_fetcher(api, artifacts_dir).fetch(7001)
    assert not restored.truncated and [p.id for p in restored.posts] == [p.id for p in original.posts]
    assert api.requests == [(7001, 1)]


def test_cache_hit_remembers_newly_visible_first_page_replies(artifacts_dir):
    api = build_three_page_api()
    replies = api.pages[1]["Replies"]
    api.pages[1]["Replies"] = []
    hidden = make_fetcher(api, artifacts_dir).fetch(7001)
    assert not hidden.truncated and len(hidden.posts) == 5

    api.requests.clear()
    api.pages[1]["Replies"] = replies
    visible = make_fetcher(api, artifacts_dir).fetch(7001)
    assert len(visible.posts) == 7 and api.requests == [(7001, 1)]

    api.pages[1]["Replies"] = []
    with pytest.raises(XdaoError, match="第 1 页"):
        make_fetcher(api, artifacts_dir).fetch(7001)


def test_fewer_replies_allow_the_first_page_to_lose_visible_posts(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[1].update(ReplyCount=1, PageCount=1, Replies=[make_reply(101)])
    result = fetcher.fetch(7001)
    assert not result.truncated and [p.id for p in result.posts] == [7001, 101]


def test_main_post_edit_is_not_reported_again_from_old_middle_pages(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[1]["content"] = "更新后的主帖"
    assert fetcher.fetch(7001).edited_posts == 1
    api.requests.clear()
    same = fetcher.fetch(7001)
    assert same.posts[0].content == "更新后的主帖" and not same.changed
    assert api.requests == [(7001, 1)]


def test_retry_note_belongs_to_current_fetch_only(artifacts_dir):
    api = FlakyApi(build_three_page_api().pages, {2: 1})
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    assert "补抓成功" in fetcher.fetch(7001).retry_note
    assert not fetcher.fetch(7001).retry_note


def test_verified_tail_edit_survives_an_ordinary_cache_read(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[3]["Replies"][-1]["content"] = "修订正文"
    verified = fetcher.fetch(7001, verify_cached=True)
    assert verified.edited_posts == 1
    api.requests.clear()
    ordinary = make_fetcher(api, artifacts_dir).fetch(7001)
    assert api.requests == [(7001, 1)] and ordinary.posts[-1].content == "修订正文"
    assert ordinary.edited_posts == 0 and not ordinary.changed


def test_shrunk_thread_does_not_resurrect_deleted_pages(artifacts_dir):
    api = build_three_page_api()
    make_fetcher(api, artifacts_dir).fetch(7001)
    api.pages[1].update(ReplyCount=2, PageCount=1)
    for verify in (False, False, True):
        result = make_fetcher(api, artifacts_dir).fetch(7001, verify_cached=verify)
        assert [p.id for p in result.posts] == [7001, 101, 102]
        assert ThreadCache.load(artifacts_dir, 7001).pages == 1
    # 页数和回复数恢复后，已删除页面的缓存仍应失效。
    api.pages[1].update(ReplyCount=6, PageCount=3)
    for page in (2, 3):
        api.pages[page]["Replies"] = [make_reply(200 + 2 * page + i) for i in (0, 1)]
    make_fetcher(api, artifacts_dir).fetch(7001, max_pages=1)
    result = make_fetcher(api, artifacts_dir).fetch(7001)
    assert [p.id for p in result.posts] == [7001, 101, 102, 204, 205, 206, 207]


def test_deletion_moves_replies_between_pages_even_when_page_count_is_unchanged(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    for page, ids in enumerate(((101, 103), (104, 105), (106,)), 1):
        api.pages[page] = make_page(7001, page, [make_reply(i) for i in ids], reply_count=5, page_count=3)
    fetcher.fetch(7001, max_pages=1)
    assert [p.id for p in fetcher.fetch(7001).posts] == [7001, 101, 103, 104, 105, 106]


def test_limited_fetch_reads_only_selected_pages_once(artifacts_dir, monkeypatch):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    read = []
    load = ThreadCache.load_page

    def track(cache, page):
        read.append(page)
        return load(cache, page)

    monkeypatch.setattr(ThreadCache, "load_page", track)
    fetcher.fetch(7001, max_pages=2)
    assert read.count(2) == 1 and set(read) <= {1, 2}
    api.requests.clear()
    assert len(fetcher.fetch(7001).posts) == 7
    assert api.requests == [(7001, 1)]


@pytest.mark.parametrize("damage", [b"\xff", b'{"_normalized_page":1,"posts":42}', b'[]'])
def test_corrupt_tail_is_refetched(artifacts_dir, damage):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    cache.page_path(3).write_bytes(damage)
    api.requests.clear()
    assert len(fetcher.fetch(7001).posts) == 7
    assert api.requests == [(7001, 1), (7001, 3)]


def test_old_tail_with_newer_saved_hash_is_repaired(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    tail = ThreadCache.load(artifacts_dir, 7001).page_path(3)
    old = tail.read_bytes()
    api.pages[3]["Replies"][-1]["content"] = "修订正文"
    fetcher.fetch(7001, verify_cached=True)
    tail.write_bytes(old)  # 模拟指纹已更新但页文件仍为旧内容
    api.requests.clear()
    assert fetcher.fetch(7001).posts[-1].content == "修订正文"
    assert api.requests == [(7001, 1), (7001, 3)]


def test_failed_optional_verification_preserves_cached_tail(artifacts_dir):
    api = build_three_page_api()
    make_fetcher(api, artifacts_dir).fetch(7001)
    flaky = FlakyApi(api.pages, {3: 1})
    result = make_fetcher(flaky, artifacts_dir).fetch(7001, verify_cached=True)
    assert "校验失败" in result.reason and not result.failed_pages
    assert not result.changed and result.posts[-1].id == 106


def test_verify_cached_detects_edited_post(artifacts_dir):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)
    fetcher.fetch(7001)

    # 编辑末页的回复，保持回复总数不变。
    api.pages[3] = make_page(
        7001, 3, [make_reply(105), make_reply(106, content="被编辑过的回复")],
        reply_count=6, page_count=3,
    )
    api.requests.clear()

    result = fetcher.fetch(7001, verify_cached=True)

    assert api.requests == [(7001, 1), (7001, 3)]
    assert result.edited_posts == 1
    assert result.changed is True
    assert "变化" in result.reason


def test_verify_cached_reports_no_change(artifacts_dir):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)
    fetcher.fetch(7001)
    api.requests.clear()

    result = fetcher.fetch(7001, verify_cached=True)

    assert result.changed is False
    assert result.edited_posts == 0
    assert "一致" in result.reason


def test_fetch_meta_is_cheap(artifacts_dir):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)

    meta = fetcher.fetch_meta(7001)

    assert api.requests == [(7001, 1)]
    assert meta.reply_count == 6
    assert meta.title == "测试串标题"
    assert meta.po_hash == PO_HASH


def test_invalid_url_raises(artifacts_dir):
    fetcher = CachedThreadFetcher(FakeApi({}), cache_dir=artifacts_dir)
    with pytest.raises(XdaoError):
        fetcher.fetch("这不是网址")


def test_api_error_payload_raises(artifacts_dir):
    class ErrorApi(FakeApi):
        def fetch_thread_page(self, thread_id: int, page: int = 1) -> dict:
            return {"success": False, "error": "该串不存在"}

    fetcher = CachedThreadFetcher(ErrorApi({}), cache_dir=artifacts_dir)
    with pytest.raises(XdaoError, match="该串不存在"):
        fetcher.fetch(7001)


def test_tips_post_is_filtered_out(artifacts_dir):
    api = FakeApi(
        {
            1: make_page(
                7001,
                1,
                [
                    make_reply(101),
                    {"id": 9999999, "user_hash": "Tips", "content": "Tips 酱提示", "name": "Tips"},
                    make_reply(102, cookie="Tips"),
                ],
                reply_count=2,
                page_count=1,
            )
        }
    )
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)
    result = fetcher.fetch(7001)
    assert [p.id for p in result.posts] == [7001, 101]


def test_cache_survives_short_page(artifacts_dir):
    """第 2 页只有主帖时停止翻页，将该页标记为缺页且不缓存。"""
    api = FakeApi(
        {
            1: make_page(7001, 1, [make_reply(101)], reply_count=99, page_count=9),
            2: make_page(7001, 2, [], reply_count=99, page_count=9),
        }
    )
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, page_workers=1)
    result = fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 2)]
    assert len(result.posts) == 2
    assert result.truncated and result.failed_pages == [2] and result.meta.pages == 1
    assert "第 2 页" in result.retry_note and "未返回回复" in result.retry_note
    assert "页数上限" not in result.retry_note
    assert ThreadCache.load(artifacts_dir, 7001).load_page(2) is None


def test_corrupt_page_file_falls_back_to_download(artifacts_dir):
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)
    fetcher.fetch(7001)

    (artifacts_dir / "pages" / "7001" / "2.json").unlink()
    api.requests.clear()
    result = fetcher.fetch(7001)

    assert (7001, 2) in api.requests
    assert len(result.posts) == 7


# 缓存目录与写入错误


def test_cache_write_failure_is_reported_not_swallowed(artifacts_dir, monkeypatch):
    """缓存写入失败时保留抓取结果并报告错误。"""
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)

    from pathlib import Path as _Path

    real_write_text = _Path.write_text

    def fake_write_text(self, *args, **kwargs):
        if self.suffix == ".json" and "pages" in str(self):
            raise PermissionError(13, "Permission denied")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(_Path, "write_text", fake_write_text)
    result = fetcher.fetch(7001)

    assert "PermissionError" in result.cache_warning
    assert len(result.posts) == 7


def test_cache_falls_back_to_a_writable_place(artifacts_dir, monkeypatch):
    """首选缓存目录不可写时改用可写目录，并提示新旧路径。"""
    import xdao.cache as cache_module

    blocked = artifacts_dir / "blocked-cache"
    good = artifacts_dir / "good-cache"

    def fake_can_write(directory):
        return Path(directory) != blocked

    monkeypatch.setattr(cache_module, "can_write_dir", fake_can_write)
    monkeypatch.setattr(cache_module, "cache_dir_candidates", lambda preferred=None: [blocked, good])

    fetcher = CachedThreadFetcher(build_three_page_api(), cache_dir=blocked)
    assert fetcher.cache_dir == good
    assert str(blocked) in fetcher.cache_note and str(good) in fetcher.cache_note

    result = fetcher.fetch(7001)
    assert len(result.posts) == 7
    assert str(blocked) in result.cache_warning
    assert (good / "threads" / "7001.json").exists()


def test_cache_keeps_the_requested_dir_when_it_is_writable(artifacts_dir):
    """首选目录可写时直接使用，不显示切换提示。"""
    import xdao.cache as cache_module

    fetcher = CachedThreadFetcher(build_three_page_api(), cache_dir=artifacts_dir)
    assert fetcher.cache_dir == artifacts_dir
    assert fetcher.cache_note == ""
    assert isinstance(cache_module.can_write_dir(artifacts_dir), bool)


def test_cache_dir_candidates_are_ordered_and_unique(artifacts_dir):
    """候选目录按首选路径、用户配置目录、系统临时目录的顺序去重。"""
    preferred = artifacts_dir / "wanted"
    candidates = cache_dir_candidates(preferred)
    assert candidates[0] == preferred
    assert len(candidates) == len(set(candidates))
    assert len(candidates) >= 2
    assert all(isinstance(c, Path) for c in candidates)


def test_cache_dir_candidates_survive_a_broken_temp_dir(artifacts_dir, monkeypatch):
    """tempfile.gettempdir() 失败时仍保留首选目录和用户配置目录。"""
    import tempfile

    def boom() -> str:
        raise FileNotFoundError(
            2,
            "No usable temporary directory found in ['C:\\\\Temp', 'C:\\\\tmp']",
        )

    monkeypatch.setattr(tempfile, "gettempdir", boom)
    monkeypatch.setenv("LOCALAPPDATA", str(artifacts_dir / "local"))
    monkeypatch.setenv("APPDATA", str(artifacts_dir / "roaming"))

    preferred = artifacts_dir / "wanted"
    candidates = cache_dir_candidates(preferred)

    assert candidates[0] == preferred
    assert str(artifacts_dir / "local") in [str(item.parent.parent) for item in candidates]
    assert str(artifacts_dir / "roaming") in [str(item.parent.parent) for item in candidates]
    assert all("Temp" not in str(item) for item in candidates)
    assert len(candidates) == 3


def test_cache_dir_candidates_keep_the_temp_dir_when_it_works(artifacts_dir, monkeypatch):
    """系统临时目录可用时将其列入候选。"""
    import tempfile

    from xdao.cache import DEFAULT_CACHE_DIRNAME

    temp_root = artifacts_dir / "Temp"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_root))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)

    preferred = artifacts_dir / "wanted"
    candidates = cache_dir_candidates(preferred)

    assert candidates == [preferred, temp_root / "xdao-export" / DEFAULT_CACHE_DIRNAME]


def test_resolve_cache_dir_returns_note_only_when_it_moves(artifacts_dir, monkeypatch):
    """仅在切换缓存目录时记录原路径和新路径。"""
    import xdao.cache as cache_module

    preferred = artifacts_dir / "preferred"
    resolved, note = resolve_cache_dir(preferred)
    assert resolved == preferred and note == ""

    blocked = artifacts_dir / "blocked"
    good = artifacts_dir / "good"
    monkeypatch.setattr(cache_module, "can_write_dir", lambda d: Path(d) != blocked)
    monkeypatch.setattr(cache_module, "cache_dir_candidates", lambda preferred=None: [blocked, good])
    resolved, note = resolve_cache_dir(blocked)
    assert resolved == good
    assert str(blocked) in note and str(good) in note


def test_cache_warning_explains_an_unwritable_cache_dir(artifacts_dir, monkeypatch):
    """无法写入分页缓存时，提示对断点续传的影响和设置入口。"""
    import xdao.cache as cache_module

    def refuse(self, page, payload):
        # 模拟缓存目录可写但 pages 子目录无法创建。
        detail = f"PermissionError: [Errno 13] Permission denied: '{self.pages_dir}'"
        self.write_error = detail
        self.fetch_error = detail

    monkeypatch.setattr(cache_module.ThreadCache, "store_page", refuse)

    fetcher = CachedThreadFetcher(build_three_page_api(), cache_dir=artifacts_dir)
    result = fetcher.fetch(7001)
    assert len(result.posts) == 7
    warning = result.cache_warning
    assert "PermissionError" in warning
    assert str(artifacts_dir) in warning
    assert "断点续传" in warning and "设置 → 缓存" in warning


def test_fetch_stops_early_when_no_cache_dir_is_writable(artifacts_dir, monkeypatch):
    """所有缓存目录均不可写时，在发出请求前报错。"""
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)

    import xdao.cache as cache_module
    from xdao.exporters._shared import OutputDirNotWritable

    def boom(*args, **kwargs):
        raise OutputDirNotWritable("缓存目录不可写（测试）")

    monkeypatch.setattr(cache_module, "ensure_writable", boom)
    # 限制候选目录，避免回退到用户配置目录。
    monkeypatch.setattr(
        cache_module, "cache_dir_candidates", lambda preferred=None: [artifacts_dir]
    )
    with pytest.raises(XdaoError, match="缓存"):
        fetcher.fetch(7001)
    assert api.requests == []


def test_fetch_without_cache_skips_the_check(artifacts_dir, monkeypatch):
    """禁用缓存时跳过目录可写性检查。"""
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, use_cache=False)

    import xdao.cache as cache_module
    from xdao.exporters._shared import OutputDirNotWritable

    def boom(*args, **kwargs):
        raise OutputDirNotWritable("不该被调用")

    monkeypatch.setattr(cache_module, "ensure_writable", boom)
    result = fetcher.fetch(7001)
    assert len(result.posts) == 7


# 补抓缺页与长串分页


class FlakyApi(FakeApi):
    """按页模拟指定次数的网络错误，之后恢复正常响应。"""

    def __init__(self, pages: dict[int, dict], flaky: dict[int, int]) -> None:
        super().__init__(pages)
        self._flaky = dict(flaky)
        self.failures: dict[int, int] = {}

    def fetch_thread_page(self, thread_id: int, page: int = 1) -> dict:
        if self._flaky.get(page, 0) > 0:
            self._flaky[page] -= 1
            self.failures[page] = self.failures.get(page, 0) + 1
            self.requests.append((thread_id, page))
            return "网络错误：连接被重置（测试）"
        return super().fetch_thread_page(thread_id, page)


def always_fail_api(pages: dict[int, dict], bad: set[int]) -> FlakyApi:
    """让指定页在测试的重试次数内持续失败。"""
    return FlakyApi(pages, {page: 99 for page in bad})


def make_fetcher(api, artifacts_dir, **kwargs) -> CachedThreadFetcher:
    """创建测试抓取器，默认补抓两次，间隔为零。"""
    kwargs.setdefault("retry_delay", 0.0)
    kwargs.setdefault("retry_attempts", 2)
    return CachedThreadFetcher(api, cache_dir=artifacts_dir, **kwargs)


def long_thread_pages(total=104):
    """每页 19 条回复，尾页 12 条。281 页时首页报告 5332 条回复。"""
    return {
        page: make_page(
            7001, page,
            [make_reply(8000 + (page - 1) * 19 + i) for i in range(12 if page == total else 19)],
            reply_count=19 * (total - 1) + 12, page_count=total,
        )
        for page in range(1, total + 1)
    }


@pytest.mark.parametrize("first_limit", [0, 100])
def test_page_count_dropping_to_100_without_deletions_protects_the_snapshot(artifacts_dir, first_limit):
    api = FakeApi(long_thread_pages())
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    fetcher.fetch(7001, max_pages=first_limit)
    cache = ThreadCache.load(artifacts_dir, 7001)
    snapshot = cache.path.read_bytes()
    api.pages[1]["PageCount"] = 100
    api.requests.clear()

    with pytest.raises(XdaoError, match="100"):
        fetcher.fetch(7001)
    assert api.requests == [(7001, 1)] and cache.path.read_bytes() == snapshot
    limited = fetcher.fetch(7001, max_pages=100)
    assert limited.meta.pages == 100 and limited.truncated and not limited.failed_pages
    assert ThreadCache.load(artifacts_dir, 7001).pages == (first_limit or 104)

    api.pages[1]["PageCount"] = 104
    api.requests.clear()
    recovered = fetcher.fetch(7001)
    assert not recovered.truncated and len(recovered.posts) == 1970
    assert [page for _, page in api.requests] == ([1, 101, 102, 103, 104] if first_limit else [1])


def test_raising_page_limit_preserves_the_known_length_for_unlimited_export(artifacts_dir):
    api = FakeApi(long_thread_pages(104))
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    first = fetcher.fetch(7001, max_pages=99)
    assert first.truncated and first.meta.pages == 99

    for payload in api.pages.values():
        payload["PageCount"] = 100
    limited = fetcher.fetch(7001, max_pages=100)
    assert limited.truncated and limited.meta.pages == 100 and not limited.failed_pages

    api.requests.clear()
    with pytest.raises(XdaoError, match="104"):
        make_fetcher(api, artifacts_dir).fetch(7001, max_pages=0)
    assert api.requests == [(7001, 1)]


def test_fewer_replies_allow_a_long_thread_to_shrink_to_100_pages(artifacts_dir):
    api = FakeApi(long_thread_pages(104))
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    fetcher.fetch(7001, max_pages=99)
    api.pages = long_thread_pages(100)
    result = fetcher.fetch(7001, max_pages=0)
    assert result.meta.pages == 100 and not result.truncated
    assert len(result.posts) == result.meta.reply_count + 1 == 1894


def test_conflicting_page_counts_above_100_without_cache(artifacts_dir):
    pages = long_thread_pages(104)
    pages[1]["PageCount"] = 101
    api = FakeApi(pages)
    result = make_fetcher(api, artifacts_dir, page_workers=1, use_cache=False).fetch(7001, max_pages=0)
    assert result.truncated and result.meta.pages == 101 and not result.failed_pages
    assert all(text in result.retry_note for text in ("101", "104", "不一致"))
    assert max(page for _, page in api.requests) == 101


@pytest.mark.parametrize("workers,use_cache", [(1, False), (4, True)])
def test_conflicting_last_page_count_cannot_finish_a_long_thread(artifacts_dir, workers, use_cache):
    pages = long_thread_pages(281)
    pages[1]["PageCount"] = 100
    api = FakeApi(pages)
    fetcher = make_fetcher(api, artifacts_dir, page_workers=workers, use_cache=use_cache)
    result = fetcher.fetch(7001, max_pages=0)
    assert result.truncated and result.meta.pages == 100 and len(result.posts) == 1901
    assert not result.failed_pages and not result.suggest_login
    assert all(text in result.retry_note for text in ("100", "281", "不一致", "跳过已有"))
    assert "页数上限" not in result.retry_note
    assert max(p for _, p in api.requests) == 100

    if use_cache:
        api.requests.clear()
        assert fetcher.fetch(7001, max_pages=0).truncated
        assert api.requests == [(7001, 1), (7001, 100)]
    pages[1]["PageCount"] = 281
    api.requests.clear()
    recovered = fetcher.fetch(7001, max_pages=0)
    assert not recovered.truncated and len(recovered.posts) == 5333
    assert len({post.id for post in recovered.posts}) == 5333
    if use_cache:
        assert sorted(p for _, p in api.requests) == [1, *range(101, 282)]


@pytest.mark.parametrize("source", [99, 100])
def test_conflicting_count_survives_a_subsequent_matching_short_response(artifacts_dir, source):
    api = FakeApi(long_thread_pages(104))
    for number, payload in api.pages.items():
        if number != source:
            payload["PageCount"] = 100
    first = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=0)
    assert first.truncated and first.meta.pages == 100

    for payload in api.pages.values():
        payload["PageCount"] = 100
    api.requests.clear()
    second = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=0)
    assert api.requests == ([(7001, 1), (7001, 100)] if source == 100 else [(7001, 1)])
    assert second.truncated and not second.failed_pages and not second.suggest_login
    assert "104" in second.retry_note and "100" in second.retry_note

    limited = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=99)
    assert limited.truncated and limited.meta.pages == 99
    assert make_fetcher(api, artifacts_dir).fetch(7001, max_pages=0).truncated

    api.pages = long_thread_pages(104)
    api.requests.clear()
    recovered = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=0)
    assert not recovered.truncated and len(recovered.posts) == 1970
    assert sorted(page for _, page in api.requests) == [1, 101, 102, 103, 104]


def test_deletions_can_resolve_a_previous_page_count_conflict(artifacts_dir):
    api = FakeApi(long_thread_pages(104))
    api.pages[1]["PageCount"] = 100
    assert make_fetcher(api, artifacts_dir).fetch(7001, max_pages=0).truncated
    api.pages = long_thread_pages(100)
    result = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=0)
    assert not result.truncated and len(result.posts) == 1894


def test_matching_100_page_count_allows_hidden_replies(artifacts_dir):
    pages = long_thread_pages(100)
    for payload in pages.values():
        payload["ReplyCount"] = 2050
    result = make_fetcher(FakeApi(pages), artifacts_dir).fetch(7001, max_pages=0)
    assert not result.truncated and result.meta.pages == 100


@pytest.mark.parametrize("hidden", [0, 1])
@pytest.mark.parametrize("expand", [False, True])
def test_tail_rechecked_after_growth_until_new_replies_become_visible(artifacts_dir, expand, hidden):
    api = FakeApi(long_thread_pages(3))
    del api.pages[1]["Replies"][:hidden]
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    fetcher.fetch(7001)
    if expand:
        api.pages = long_thread_pages(4)
        del api.pages[1]["Replies"][:hidden]
    else:
        for page in api.pages.values():
            page["ReplyCount"] += 2
        api.pages[3]["Replies"].extend(make_reply(i) for i in (8050, 8051))
    last = len(api.pages)
    delayed = api.pages[last]["Replies"].pop()
    partial = fetcher.fetch(7001)
    assert not partial.truncated and len(partial.posts) == partial.meta.reply_count - hidden
    api.requests.clear()
    same = fetcher.fetch(7001)
    assert not same.changed and [p for _, p in api.requests] == [1, last]
    # 新楼暂时顶替了原有楼层，仍应使用上次的末页。
    original = api.pages[last]["Replies"][0]
    api.pages[last]["Replies"][0] = delayed
    verified = fetcher.fetch(7001)
    assert not verified.changed and [p.id for p in verified.posts] == [p.id for p in partial.posts]
    api.pages[last]["Replies"][0] = original
    fetcher.fetch(7001, max_pages=2)
    api.pages[last]["Replies"].append(delayed)
    api.requests.clear()
    full = make_fetcher(api, artifacts_dir).fetch(7001)
    assert [p for _, p in api.requests] == [1, last]
    assert full.new_posts == full.pages_fetched == 1 and full.posts[-1].id == delayed["id"]
    assert len(full.posts) == full.meta.reply_count + 1 - hidden
    api.requests.clear()
    assert not fetcher.fetch(7001).changed and api.requests == [(7001, 1)]


def test_new_empty_tail_can_fill_after_the_first_response(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[1].update(PageCount=4, ReplyCount=7)
    api.pages[4] = make_page(7001, 4, [], reply_count=7, page_count=4)
    empty = fetcher.fetch(7001)
    assert not empty.truncated and not empty.failed_pages

    api.pages[4]["Replies"] = [make_reply(107)]
    api.requests.clear()
    recovered = fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 4)]
    assert recovered.changed and recovered.new_posts == 1 and recovered.posts[-1].id == 107
    api.requests.clear()
    assert fetcher.fetch(7001).posts[-1].id == 107 and api.requests == [(7001, 1)]


def test_empty_tail_without_missing_replies_still_costs_one_request(artifacts_dir):
    api = build_three_page_api()
    api.pages[1]["ReplyCount"] = 4
    api.pages[3] = make_page(7001, 3, [], reply_count=4, page_count=3)
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.requests.clear()
    result = fetcher.fetch(7001)
    assert not result.truncated and not result.changed and api.requests == [(7001, 1)]


@pytest.mark.parametrize("workers,use_cache", [(1, False), (4, True)])
def test_repeated_page_100_stops_before_requesting_the_rest(artifacts_dir, workers, use_cache):
    pages = long_thread_pages(281)
    for page in range(101, 282):
        pages[page] = pages[100]
    api = FakeApi(pages)
    fetcher = make_fetcher(api, artifacts_dir, page_workers=workers, use_cache=use_cache)

    result = fetcher.fetch(7001, max_pages=0)

    assert result.meta.reply_count == 5332 and len(result.posts) == 1901
    assert result.truncated and result.failed_pages == [101]
    assert result.suggest_login and "同一窗口" in result.retry_note
    assert result.meta.pages == 100
    assert "重复" in result.retry_note and "100" in result.retry_note and "101" in result.retry_note
    assert "281" in result.retry_note and "应用内" in result.retry_note and "登录" in result.retry_note
    assert "跳过已有" in result.retry_note and "过期" not in result.retry_note
    assert ("保留缓存" in result.retry_note) == use_cache
    assert max(p for _, p in api.requests) == 101
    if use_cache:
        cache = ThreadCache.load(artifacts_dir, 7001)
        assert cache.pages == 100 and cache.load_page(101) is None


@pytest.mark.parametrize("kind", ["reversed", "subset", "mixed", "wrong_thread", "missing_id", "main_as_reply"])
def test_invalid_page_101_never_counts_as_progress(artifacts_dir, kind):
    pages = long_thread_pages()
    old = pages[100]["Replies"]
    if kind == "wrong_thread":
        pages[101]["id"] = 7002
    elif kind in ("missing_id", "main_as_reply"):
        pages[101]["Replies"] = [dict(reply) for reply in old]
        if kind == "missing_id":
            del pages[101]["Replies"][2]["id"]
        else:
            pages[101]["Replies"][2]["id"] = 7001
    else:
        pages[101]["Replies"] = {
            "reversed": old[::-1], "subset": old[:-1], "mixed": pages[99]["Replies"][:1] + old[1:],
        }[kind]
    api = FakeApi(pages)
    result = make_fetcher(api, artifacts_dir, page_workers=4).fetch(7001)
    assert result.truncated and result.failed_pages == [101]
    assert result.meta.pages == 100 and len(result.posts) == 1901
    error = {"wrong_thread": "串号", "missing_id": "回复编号", "main_as_reply": "回复编号"}.get(kind, "重复")
    assert error in result.retry_note
    assert result.suggest_login == (error == "重复")
    assert api.requests.count((7001, 101)) == 3 and max(p for _, p in api.requests) == 101
    cache = ThreadCache.load(artifacts_dir, 7001)
    assert cache.pages == 100 and cache.load_page(101) is None


@pytest.mark.parametrize("kind", ["raw_id", "normalized_id", "main_id", "reply_id", "reversed", "subset"])
def test_untrustworthy_cache_is_refetched_from_bad_page(artifacts_dir, kind):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir, page_workers=1)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    bad = cache.load_page(2)
    if kind == "raw_id":
        bad = dict(api.pages[2], id=7002)
    elif kind == "normalized_id":
        bad["id"] = 7002
    elif kind == "main_id":
        bad["posts"][0]["id"] = 7002
    elif kind == "reply_id":
        bad["posts"][1]["id"] = 0
    else:
        old = cache.load_page(1)["posts"][1:]
        bad["posts"][1:] = old[::-1] if kind == "reversed" else old[:1]
    cache.store_page(2, bad)
    api.requests.clear()
    result = fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 2), (7001, 3)]
    assert not result.truncated and [p.id for p in result.posts] == [7001, 101, 102, 103, 104, 105, 106]
    api.requests.clear()
    fetcher.fetch(7001)
    assert api.requests == [(7001, 1)]


def test_wrong_first_page_cannot_define_the_requested_thread(artifacts_dir):
    api = build_three_page_api()
    api.pages[1]["id"] = 7002
    fetcher = make_fetcher(api, artifacts_dir)
    with pytest.raises(XdaoError, match="串号"):
        fetcher.fetch_meta(7001)
    with pytest.raises(XdaoError, match="串号"):
        fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 1)]
    assert ThreadCache.load(artifacts_dir, 7001).load_page(1) is None


@pytest.mark.parametrize("kind", ["wrong_thread", "mixed"])
def test_invalid_verification_page_preserves_the_original_tail(artifacts_dir, kind):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    if kind == "wrong_thread":
        api.pages[3]["id"] = 7002
    else:
        api.pages[3]["Replies"] = [make_reply(101), make_reply(104)]
    result = fetcher.fetch(7001, verify_cached=True)
    assert "校验失败" in result.reason and not result.changed
    assert result.posts[-1].id == 106
    api.requests.clear()
    assert fetcher.fetch(7001).posts[-1].id == 106
    assert api.requests == [(7001, 1)]


def test_repeated_pages_in_old_cache_are_replaced_from_first_duplicate(artifacts_dir):
    from xdao.sites import get_site_adapter

    pages = long_thread_pages()
    api = FakeApi(pages)
    cache = ThreadCache(artifacts_dir, 7001, reply_count=1969, pages=104, last_page_count=104)
    for number in pages:
        payload = get_site_adapter("xdao").normalize_page(api, pages[min(number, 100)], number)
        cache.store_page(number, payload)
    cache.last_page_hash = cache.hash_payload(payload)
    cache.save()
    fetcher = make_fetcher(api, artifacts_dir, page_workers=4)

    result = fetcher.fetch(7001)

    assert len(result.posts) == 1970 and not result.truncated
    assert sorted(p for _, p in api.requests) == [1, 101, 102, 103, 104]
    assert result.posts[-1].page == 104
    api.requests.clear()
    assert len(fetcher.fetch(7001).posts) == 1970
    assert api.requests == [(7001, 1)]


@pytest.mark.parametrize("case", ["page-101", "same-tail", "new-page", "delayed-growth", "empty-tail"])
def test_partial_refresh_preserves_export_and_retries(artifacts_dir, monkeypatch, case):
    from xdao.desktop import tasks
    from xdao.desktop.service import Task
    from xdao.settings import AppSettings

    api = FakeApi(long_thread_pages(102 if case == "page-101" else 3))
    cache_dir = artifacts_dir / "cache"
    settings = AppSettings(
        format_key="txt", filename_template="{id}", use_cache=True, max_pages=0,
        cache_dir=str(cache_dir), _path=artifacts_dir / "config.json",
    )
    monkeypatch.setattr(tasks, "make_client", lambda settings: api)
    monkeypatch.setattr(CachedThreadFetcher, "RETRY_DELAY", 0)

    def export():
        task = Task("export", settings)
        tasks.export(settings, ["7001"], artifacts_dir, True, task)
        return task.snapshot()

    assert not export()["warning"]
    output = artifacts_dir / "7001.txt"
    original = output.read_bytes()
    page = 101 if case == "page-101" else 3
    if case == "page-101":
        cache = ThreadCache.load(cache_dir, 7001)
        cache.store_page(101, cache.load_page(100))
        # 补抓结果混入前一页的回复，只含第 101 页的首条回复。
        partial = api.pages[100]["Replies"][1:] + api.pages[101]["Replies"][:1]
    elif case == "same-tail":
        for payload in api.pages.values():
            payload["ReplyCount"] += 1
        replies = api.pages[3]["Replies"]
        replies.append(make_reply(replies[-1]["id"] + 1))
        partial = [replies[0], replies[-1]]
    elif case in ("new-page", "delayed-growth"):
        api.pages = long_thread_pages(4)
        partial = api.pages[3]["Replies"][:1 if case == "new-page" else 13]
    else:
        ThreadCache.load(cache_dir, 7001).page_path(3).unlink()
        partial = []

    complete = api.pages[page]["Replies"]
    api.pages[page]["Replies"] = partial
    api.requests.clear()
    limited = make_fetcher(api, cache_dir).fetch(7001, max_pages=page - 1)
    assert limited.meta.pages == page - 1 and not limited.failed_pages
    assert (7001, page) not in api.requests
    failed = export()
    assert (7001, page) in api.requests
    assert failed["warning"] and (failed["incomplete"] or failed["failed"])
    assert output.read_bytes() == original

    if case == "page-101":
        # 页首重叠一条，但该页所有回复都已返回。
        complete = api.pages[100]["Replies"][-1:] + complete
    api.pages[page]["Replies"] = complete
    api.requests.clear()
    assert not export()["warning"]
    assert (7001, page) in api.requests
    lines = output.read_text(encoding="utf-8-sig").splitlines()
    ids = [int(line.split("No.")[-1]) for line in lines if line.startswith("#")]
    assert ids == [7001, *range(8000, 8000 + api.pages[1]["ReplyCount"])]


def test_repeated_boundary_is_retried_before_parallel_download_resumes(artifacts_dir):
    class RecoveredApi(FakeApi):
        def fetch_thread_page(self, thread_id, page=1):
            if page == 101 and (thread_id, page) not in self.requests:
                self.requests.append((thread_id, page))
                return self.pages[100]
            return super().fetch_thread_page(thread_id, page)

    api = RecoveredApi(long_thread_pages())
    result = make_fetcher(api, artifacts_dir, page_workers=4).fetch(7001)
    assert len(result.posts) == 1970 and not result.truncated
    assert [p for _, p in api.requests if p > 100][:2] == [101, 101]
    assert "补抓成功" in result.retry_note


def test_repeated_page_in_cache_respects_limit_and_recovers_after_failure(artifacts_dir):
    api = FakeApi(long_thread_pages())
    fetcher = make_fetcher(api, artifacts_dir, page_workers=4, retry_attempts=0)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    cache.store_page(101, cache.load_page(100))  # 仅第 101 页的缓存重复
    good = api.pages[101]
    api.pages[101] = api.pages[100]
    api.requests.clear()

    limited = fetcher.fetch(7001, max_pages=100)
    assert api.requests == [(7001, 1)] and not limited.failed_pages
    assert limited.truncated and "重复" not in limited.retry_note

    api.requests.clear()
    blocked = fetcher.fetch(7001)
    assert api.requests == [(7001, 1), (7001, 101)]
    assert blocked.failed_pages == [101] and blocked.meta.pages == 100
    assert blocked.posts[-1].page == 100 and len(blocked.posts) == 1901
    assert ThreadCache.load(artifacts_dir, 7001).pages == 100

    api.pages[101] = good
    api.requests.clear()
    recovered = fetcher.fetch(7001)
    assert sorted(p for _, p in api.requests) == [1, 101, 102, 103, 104]
    assert len(recovered.posts) == 1970 and not recovered.truncated and not recovered.retry_note


def test_cancel_during_page_101_does_not_start_later_downloads(artifacts_dir):
    stop = threading.Event()

    class CancelApi(FakeApi):
        def fetch_thread_page(self, thread_id, page=1):
            result = super().fetch_thread_page(thread_id, page)
            if page == 101:
                stop.set()
            return result

    api = CancelApi(long_thread_pages())
    fetcher = make_fetcher(api, artifacts_dir, page_workers=4, stop=stop, use_cache=False)
    with pytest.raises(ExportCancelled):
        fetcher.fetch(7001)
    assert max(p for _, p in api.requests) == 101


def test_duplicate_detected_during_retry_trims_unverified_tail(artifacts_dir):
    pages = build_three_page_api().pages
    pages[2] = pages[1]
    api = FlakyApi(pages, {2: 1})
    result = make_fetcher(api, artifacts_dir, page_workers=1).fetch(7001)
    assert result.failed_pages == [2] and result.truncated and "重复" in result.retry_note
    assert result.meta.pages == 1 and result.pages_fetched == 0
    assert [post.id for post in result.posts] == [7001, 101, 102]


def test_repeated_page_during_verification_never_replaces_valid_tail(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[3] = api.pages[1]

    result = fetcher.fetch(7001, verify_cached=True)

    assert result.posts[-1].id == 106 and not result.changed
    assert "重复" in result.reason and "校验失败" in result.reason
    api.requests.clear()
    assert fetcher.fetch(7001).posts[-1].id == 106
    assert api.requests == [(7001, 1)]


def test_empty_verification_result_does_not_erase_cached_replies(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    api.pages[3]["Replies"] = []
    result = fetcher.fetch(7001, verify_cached=True)
    assert "校验失败" in result.reason and not result.truncated
    assert result.posts[-1].id == 106
    api.requests.clear()
    assert fetcher.fetch(7001).posts[-1].id == 106
    assert api.requests == [(7001, 1)]


def test_growing_thread_cannot_replace_a_cached_tail_with_an_empty_page(artifacts_dir):
    api = build_three_page_api()
    fetcher = make_fetcher(api, artifacts_dir)
    fetcher.fetch(7001)
    cache = ThreadCache.load(artifacts_dir, 7001)
    previous_tail = cache.load_page(3)
    api.pages[1]["ReplyCount"] = 7
    api.pages[3] = make_page(7001, 3, [], reply_count=7, page_count=3)
    result = fetcher.fetch(7001)
    assert result.truncated and result.failed_pages == [3] and result.meta.pages == 2
    assert cache.load_page(3) == previous_tail
    assert ThreadCache.load(artifacts_dir, 7001).reply_count == 6
    api.pages[3]["Replies"] = [make_reply(i) for i in (105, 106, 107)]
    assert fetcher.fetch(7001).posts[-1].id == 107


def test_repeated_page_after_a_gap_only_reports_pages_actually_attempted(artifacts_dir):
    pages = build_four_page_api().pages
    pages[3] = pages[1]
    api = always_fail_api(pages, {2})
    result = make_fetcher(api, artifacts_dir, page_workers=1).fetch(7002)
    assert (7002, 4) not in api.requests
    assert result.failed_pages == [2, 3] and result.meta.pages == 1
    assert "第 2 页" in result.retry_note and "第 3 页" in result.retry_note
    assert "重复" in result.retry_note


def test_duplicate_reply_ids_on_nonadjacent_pages_are_not_accepted(artifacts_dir):
    api = build_three_page_api()
    api.pages[3]["Replies"] = [make_reply(101, content="已编辑"), make_reply(102)]
    result = make_fetcher(api, artifacts_dir).fetch(7001)
    assert result.truncated and result.failed_pages == [3]
    assert "重复" in result.retry_note
    assert "登录" not in result.retry_note


def test_partial_overlap_and_empty_tail_stay_valid(artifacts_dir):
    api = build_three_page_api()
    api.pages[2]["Replies"] = [make_reply(102), make_reply(103)]
    api.pages[3]["Replies"] = []
    result = make_fetcher(api, artifacts_dir).fetch(7001)
    assert not result.truncated and not result.failed_pages
    assert [post.id for post in result.posts] == [7001, 101, 102, 103]


def test_flaky_page_is_retried_and_recovered(artifacts_dir):
    """补抓成功后按页序恢复回复，并记录补抓结果。"""
    api = FlakyApi(
        {
            1: make_page(7001, 1, [make_reply(101)], reply_count=4, page_count=3),
            2: make_page(7001, 2, [make_reply(102)], reply_count=4, page_count=3),
            3: make_page(7001, 3, [make_reply(103)], reply_count=4, page_count=3),
        },
        flaky={2: 1},
    )
    fetcher = make_fetcher(api, artifacts_dir)
    result = fetcher.fetch(7001)

    assert api.requests == [(7001, 1), (7001, 2), (7001, 3), (7001, 2)]
    assert [post.id for post in result.posts] == [7001, 101, 102, 103]
    assert result.failed_pages == []
    assert "补抓成功" in result.retry_note
    assert (artifacts_dir / "pages" / "7001" / "2.json").exists()


def test_all_retries_failing_reports_the_missing_page(artifacts_dir):
    """补抓失败时报告缺页，同时保留后续成功抓取的回复。"""
    api = always_fail_api(
        {
            1: make_page(7001, 1, [make_reply(101)], reply_count=6, page_count=4),
            2: make_page(7001, 2, [make_reply(102)], reply_count=6, page_count=4),
            3: make_page(7001, 3, [make_reply(103)], reply_count=6, page_count=4),
            4: make_page(7001, 4, [make_reply(104)], reply_count=6, page_count=4),
        },
        bad={3},
    )
    fetcher = make_fetcher(api, artifacts_dir)
    result = fetcher.fetch(7001)

    assert api.failures[3] == 3  # 首次请求和两次补抓
    assert (7001, 4) in api.requests
    assert result.failed_pages == [3]
    assert result.truncated is True
    assert "第 3 页" in result.retry_note
    assert "2 次" in result.retry_note
    assert "重新导出" in result.retry_note and "跳过已有" in result.retry_note
    assert [post.id for post in result.posts] == [7001, 101, 102, 104]
    assert result.meta.pages == 4 and result.posts[-1].page == 4
    assert "第 4 页" in result.retry_note and "保留" in result.retry_note
    assert "不会出现在成品里" not in result.retry_note and "只会补缺" not in result.retry_note
    cache = ThreadCache.load(artifacts_dir, 7001)
    assert cache.pages == cache.last_page_count == 2
    assert cache.last_page_hash == cache.hash_payload(cache.load_page(2))


def test_missing_page_and_explicit_limit_are_both_reported_on_cache_failure(artifacts_dir, monkeypatch):
    def fail_write(cache, page, payload):
        cache.write_error = "无法保存缓存页"

    monkeypatch.setattr(ThreadCache, "store_page", fail_write)
    api = always_fail_api(build_four_page_api().pages, {2})
    result = make_fetcher(api, artifacts_dir, page_workers=1).fetch(7002, max_pages=3)
    assert result.truncated and result.failed_pages == [2] and result.meta.pages == 3
    assert "第 2 页" in result.retry_note and "页数上限为 3 页" in result.retry_note
    assert result.cache_warning and "保留缓存" not in result.retry_note


def test_retry_can_be_switched_off(artifacts_dir):
    """retry_attempts=0 时仅发出首次请求。"""
    api = always_fail_api(
        {
            1: make_page(7001, 1, [make_reply(101)], reply_count=4, page_count=3),
            2: make_page(7001, 2, [make_reply(102)], reply_count=4, page_count=3),
            3: make_page(7001, 3, [make_reply(103)], reply_count=4, page_count=3),
        },
        bad={2},
    )
    fetcher = make_fetcher(api, artifacts_dir, retry_attempts=0)
    result = fetcher.fetch(7001)

    assert api.failures[2] == 1
    assert result.failed_pages == [2]
    assert "0 次" in result.retry_note


def test_missing_page_warning_says_which_pages_never_got_tried(artifacts_dir):
    """多页抓取失败时，缺页提示包含全部失败页码或缺页总数。"""
    pages = {
        page: make_page(7001, page, [make_reply(100 + page)], reply_count=100, page_count=8)
        for page in range(1, 9)
    }
    api = always_fail_api(pages, bad={2, 3, 4, 5, 6})
    fetcher = make_fetcher(api, artifacts_dir)
    result = fetcher.fetch(7001)

    assert result.failed_pages == [2, 3, 4, 5, 6]
    assert "等 5 页" in result.retry_note or "第 2、3、4、5、6 页" in result.retry_note


def test_failed_page_is_refetched_before_the_cached_ones(artifacts_dir):
    """再次抓取时刷新首页，复用已缓存的中间页并补抓缺页。"""
    pages = {
        1: make_page(7001, 1, [make_reply(101)], reply_count=6, page_count=4),
        2: make_page(7001, 2, [make_reply(102)], reply_count=6, page_count=4),
        3: make_page(7001, 3, [make_reply(103)], reply_count=6, page_count=4),
        4: make_page(7001, 4, [make_reply(104)], reply_count=6, page_count=4),
    }
    first_api = always_fail_api(pages, bad={4})
    first = make_fetcher(first_api, artifacts_dir).fetch(7001)
    assert first.failed_pages == [4]

    again = FlakyApi(pages, flaky={})
    result = make_fetcher(again, artifacts_dir).fetch(7001)

    assert again.requests == [(7001, 1), (7001, 4)]
    assert result.failed_pages == []
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104]


def test_thread_with_more_pages_than_the_cache_fetches_the_tail(artifacts_dir):
    """总页数增加时复用中间页，抓取新增的尾页。"""
    three = {
        page: make_page(7001, page, [make_reply(100 + page)], reply_count=6, page_count=3)
        for page in range(1, 4)
    }
    first = make_fetcher(FakeApi(three), artifacts_dir).fetch(7001)
    assert first.failed_pages == []
    assert first.truncated is False

    four = dict(three)
    four[4] = make_page(7001, 4, [make_reply(104)], reply_count=8, page_count=4)
    # 同步更新首页等已有页面的回复总数，触发增量抓取。
    for page in range(1, 4):
        four[page] = make_page(
            7001, page, [make_reply(100 + page)], reply_count=8, page_count=4
        )
    api = FakeApi(four)
    result = make_fetcher(api, artifacts_dir).fetch(7001)

    assert (7001, 4) in api.requests
    assert (7001, 2) not in api.requests and (7001, 3) not in api.requests
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104]
    assert result.failed_pages == []
    assert result.truncated is False


def test_page_cap_marks_the_result_incomplete(artifacts_dir):
    """达到页数上限时说明截断位置，未请求的页不计入失败。"""
    pages = {
        page: make_page(7001, page, [make_reply(100 + page)], reply_count=6, page_count=4)
        for page in range(1, 5)
    }
    api = FakeApi(pages)
    result = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=1)

    assert (7001, 3) not in api.requests
    assert result.truncated is True
    assert result.failed_pages == []
    assert "只抓到第" in result.retry_note
    assert "页数上限" in result.retry_note
    assert "指定页码" not in result.retry_note and "最多页数" in result.retry_note
    assert "0" in result.retry_note and "跳过已有" in result.retry_note


def test_max_pages_is_the_total_page_limit(artifacts_dir):
    """max_pages 包含首页。达到上限时停止请求并标记结果不完整。"""
    # 使用独立缓存，确保能观察到第 2 页的请求。
    cache_dir = artifacts_dir / "cap-fresh"
    cache_dir.mkdir(parents=True, exist_ok=True)
    api = build_three_page_api()
    result = make_fetcher(api, cache_dir).fetch(7001, max_pages=2)

    assert (7001, 2) in api.requests
    assert (7001, 3) not in api.requests
    assert result.meta.pages == 2
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104]
    assert result.truncated is True
    assert result.failed_pages == []
    assert "只抓到第" in result.retry_note


def test_page_limit_reuses_cache_without_trimming_the_product(artifacts_dir):
    """缩小页数上限后只刷新首页，结果排除超出上限的缓存页。"""
    full = build_three_page_api()
    first = make_fetcher(full, artifacts_dir).fetch(7001)
    assert first.truncated is False

    api = build_three_page_api()
    result = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=2)

    assert api.requests == [(7001, 1)]
    assert result.meta.pages == 2
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104]
    assert result.truncated is True
    assert "只抓到第" in result.retry_note


def test_user_page_limit_beats_the_safety_valve(artifacts_dir):
    """用户指定的页数低于安全上限时，按指定值停止抓取。"""
    api = FakeApi(
        {
            page: make_page(7001, page, [make_reply(100 + page)], reply_count=6, page_count=3)
            for page in range(1, 4)
        }
    )
    result = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=1)

    assert [page for _, page in api.requests] == [1]
    assert result.truncated is True
    assert SAFETY_MAX_PAGES > 1


def test_safety_valve_applies_only_when_no_user_limit(artifacts_dir):
    """未指定页数时，仍按 SAFETY_MAX_PAGES 限制请求并报告截断。"""
    total_pages = SAFETY_MAX_PAGES + 1

    class HugeApi(FakeApi):
        def fetch_thread_page(self, thread_id: int, page: int = 1) -> dict:
            self.requests.append((thread_id, page))
            # 每页保留一条回复，避免空页导致抓取提前结束。
            payload = make_page(
                thread_id, page, [make_reply(200 + page)], reply_count=0, page_count=total_pages
            )
            self.last_page_count = total_pages
            self.last_page_index = page
            return payload

    api = HugeApi({})
    fetcher = CachedThreadFetcher(
        api, cache_dir=artifacts_dir, use_cache=False, retry_delay=0.0, retry_attempts=0
    )
    result = fetcher.fetch(7001)

    assert (7001, SAFETY_MAX_PAGES + 1) not in api.requests
    assert (7001, SAFETY_MAX_PAGES) in api.requests
    assert len(api.requests) == SAFETY_MAX_PAGES
    assert result.truncated is True
    assert "只抓到第" in result.retry_note
    assert "安全上限" in result.retry_note and str(total_pages) in result.retry_note
    assert "设为 0" not in result.retry_note and "保留缓存" not in result.retry_note


def test_zero_max_pages_means_no_limit(artifacts_dir):
    """max_pages=0 时完整抓取未超过安全上限的串。"""
    api = build_three_page_api()
    result = make_fetcher(api, artifacts_dir).fetch(7001, max_pages=0)

    assert (7001, 3) in api.requests
    assert result.truncated is False
    assert result.retry_note == ""
    assert [post.id for post in result.posts] == [7001, 101, 102, 103, 104, 105, 106]


# 截止串号


def test_until_thread_id_covers_short_bog_urls():
    values = ["https://bog.ac/t/23/1", "10", "https://bog.ac/t/9"]
    kept, skipped = filter_until_thread_id(values, 10)
    assert kept == values[1:] and skipped == values[:1]


def test_until_thread_id_preserves_invalid_inputs_for_error_reporting():
    invalid = ["²", "9" * 5000, "https://example.org/t/7001", "https://bog.ac/t/7001/0"]
    values = [invalid[0], "https://bog.ac/t/23/1", *invalid[1:], "https://bog.ac/t/9"]
    kept, skipped = filter_until_thread_id(values, 10)
    assert kept == [*invalid, "https://bog.ac/t/9"]
    assert skipped == ["https://bog.ac/t/23/1"]


def test_oversized_cutoff_is_rejected_instead_of_removing_the_limit():
    for value in ("9" * 5000, 10**5000, "https://bog.ac/t/9/" + "9" * 5000):
        with pytest.raises(ValueError, match="截止串号"):
            until_thread_text(value)


def test_until_thread_id_keeps_the_cutoff_thread_itself():
    """保留等于截止串号的条目。"""
    threads = [
        "https://www.nmbxd1.com/t/7001",
        "https://www.nmbxd1.com/t/7003",
        "https://www.nmbxd1.com/t/7005",
    ]
    kept, skipped = filter_until_thread_id(threads, 7003)

    assert kept == threads[:2]
    assert skipped == threads[2:]


def test_until_thread_id_without_the_cutoff_thread_keeps_everything_below():
    """截止串号不在列表中时，仍按串号大小筛选。"""
    threads = [
        "https://www.nmbxd1.com/t/7001",
        "https://www.nmbxd1.com/t/7003",
        "https://www.nmbxd1.com/t/7011",
    ]
    kept, skipped = filter_until_thread_id(threads, 7007)

    assert kept == threads[:2]
    assert skipped == threads[2:]


def test_until_thread_id_keeps_the_list_order_and_plain_ids():
    """混合输入数字串号和网址时保留原有顺序。"""
    threads = ["7001", "https://www.nmbxd1.com/t/7003", "7005"]
    kept, skipped = filter_until_thread_id(threads, 7003)

    assert kept == threads[:2]
    assert skipped == threads[2:]


def test_until_thread_id_is_a_numeric_limit_even_in_an_unsorted_list():
    threads = ["7005", "7003", "7001", "7004", "7002"]
    kept, skipped = filter_until_thread_id(threads, 7003)
    assert kept == ["7003", "7001", "7002"]
    assert skipped == ["7005", "7004"]


def test_until_thread_id_keeps_unparseable_entries():
    """保留无法解析串号的条目，供调用方报告输入错误。"""
    threads = ["7001", "无效条目", ""]
    kept, skipped = filter_until_thread_id(threads, 7001)

    assert kept == threads
    assert skipped == []


def test_no_cutoff_keeps_every_thread():
    """未指定截止串号时返回完整列表的副本。"""
    threads = ["7001", "7002"]
    kept, skipped = filter_until_thread_id(threads, None)

    assert kept == threads
    assert skipped == []
    assert kept is not threads


def test_until_thread_id_can_skip_every_thread():
    """所有串号都大于截止值时跳过全部条目。"""
    threads = ["https://www.nmbxd1.com/t/7003"]
    kept, skipped = filter_until_thread_id(threads, 7001)

    assert kept == []
    assert skipped == threads


def test_fatal_api_error_still_raises(artifacts_dir):
    """首页返回「该串不存在」时抛出 XdaoError。"""
    fetcher = make_fetcher(FakeApi({}), artifacts_dir)

    class MissingApi(FakeApi):
        def fetch_thread_page(self, thread_id: int, page: int = 1) -> dict:
            return {"success": False, "error": "该串不存在"}

    missing = CachedThreadFetcher(MissingApi({}), cache_dir=artifacts_dir, retry_delay=0.0)
    with pytest.raises(XdaoError, match="该串不存在"):
        missing.fetch(7001)
    assert fetcher is not None


# 取消抓取


def test_stop_already_set_drops_the_fetch_before_any_request(artifacts_dir):
    """抓取前已取消时，直接抛出 ExportCancelled，跳过所有请求。"""
    api = build_three_page_api()
    stop = threading.Event()
    stop.set()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, stop=stop)

    with pytest.raises(ExportCancelled):
        fetcher.fetch(7001)

    assert api.requests == [], "停止位已经举起，一个请求都不该发"


def test_cancel_between_pages_stops_the_page_loop(artifacts_dir):
    """收到首页后取消抓取时，停止请求后续页面。"""
    api = build_three_page_api()
    stop = threading.Event()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir, stop=stop)
    real_fetch = api.fetch_thread_page

    def fetch_and_cancel(thread_id: int, page: int = 1) -> dict:
        data = real_fetch(thread_id, page)
        if page == 1:
            stop.set()
        return data

    api.fetch_thread_page = fetch_and_cancel  # type: ignore[method-assign]

    with pytest.raises(ExportCancelled):
        fetcher.fetch(7001)

    assert api.requests == [(7001, 1)], "取消之后不该再请求第 2 页"


def test_cancel_during_page_101_retry_wait_stops_prefetch(artifacts_dir, monkeypatch):
    stop = threading.Event()
    api = FlakyApi(long_thread_pages(), {101: 1})

    def cancel_during_wait(timeout):
        assert timeout == 2.5
        stop.set()
        return True

    monkeypatch.setattr(stop, "wait", cancel_during_wait)
    monkeypatch.setattr("xdao.cache.time.sleep", lambda delay: pytest.fail("补抓等待应能被取消信号唤醒"))
    fetcher = make_fetcher(api, artifacts_dir, page_workers=4, use_cache=False, stop=stop, retry_delay=2.5)
    with pytest.raises(ExportCancelled):
        fetcher.fetch(7001)
    assert sorted(page for _, page in api.requests) == list(range(1, 102))


@pytest.mark.parametrize("failures", [{2: 1, 3: 1}, {2: 1}])
def test_cancel_when_retry_is_cached_stops_before_next_page_or_assembly(artifacts_dir, monkeypatch, failures):
    stop = threading.Event()
    api = FlakyApi(build_three_page_api().pages, failures)
    store_page = ThreadCache.store_page
    after_cancel = []

    def save(cache, page, payload):
        store_page(cache, page, payload)
        if page == 2:
            stop.set()

    def progress(message):
        if stop.is_set():
            after_cancel.append(message)

    monkeypatch.setattr(ThreadCache, "store_page", save)
    fetcher = make_fetcher(api, artifacts_dir, page_workers=2, stop=stop, progress=progress, retry_attempts=1)
    with pytest.raises(ExportCancelled):
        fetcher.fetch(7001)
    assert not after_cancel
    assert sorted(page for _, page in api.requests) == [1, 2, 2, 3]


def test_fetch_without_stop_still_works(artifacts_dir):
    """未传入停止信号时正常抓取。"""
    api = build_three_page_api()
    fetcher = CachedThreadFetcher(api, cache_dir=artifacts_dir)

    result = fetcher.fetch(7001)

    assert len(result.posts) == 7
# 并发抓页


def build_four_page_api(page_count: int = 4) -> FakeApi:
    """构造指定页数的串，每页两条回复。"""
    pages = {}
    for page in range(1, page_count + 1):
        pages[page] = make_page(
            7002,
            page,
            [make_reply(200 + page * 2), make_reply(201 + page * 2)],
            reply_count=(page_count - 1) * 2,
            page_count=page_count,
        )
    return FakeApi(pages)


class BarrierApi(FakeApi):
    """首页之后的请求须有 parties 个线程同时到达屏障，串行调用会超时。"""

    def __init__(self, pages: dict[int, dict], parties: int, timeout: float = 5.0) -> None:
        super().__init__(pages)
        self._barrier = threading.Barrier(parties, timeout=timeout)

    def fetch_thread_page(self, thread_id: int, page: int = 1) -> dict:
        if page > 1:
            self._barrier.wait()
        return super().fetch_thread_page(thread_id, page)


class RaiseOnceApi(FakeApi):
    """首次请求指定页时抛出 OSError，后续请求恢复正常。"""

    def __init__(self, pages: dict[int, dict], bad: list[int], message: str = "网络错误：连接被重置（测试）") -> None:
        super().__init__(pages)
        self._bad = list(bad)
        self._message = message

    def fetch_thread_page(self, thread_id: int, page: int = 1) -> dict:
        if page in self._bad:
            self._bad.remove(page)
            self.requests.append((thread_id, page))
            raise OSError(self._message)
        return super().fetch_thread_page(thread_id, page)


def test_normalize_page_workers_clamps_and_falls_back():
    # 无法解析时使用默认并发数，非正整数按单线程处理。
    assert normalize_page_workers(None) == DEFAULT_PAGE_WORKERS
    assert normalize_page_workers("") == DEFAULT_PAGE_WORKERS
    assert normalize_page_workers("abc") == DEFAULT_PAGE_WORKERS
    assert normalize_page_workers([]) == DEFAULT_PAGE_WORKERS
    assert normalize_page_workers(0) == 1
    assert normalize_page_workers(-3) == 1
    assert normalize_page_workers(1) == 1
    assert normalize_page_workers(4) == 4
    assert normalize_page_workers("5") == 5
    assert normalize_page_workers(PAGE_WORKERS_MAX) == PAGE_WORKERS_MAX
    assert normalize_page_workers(PAGE_WORKERS_MAX + 1) == PAGE_WORKERS_MAX
    assert DEFAULT_PAGE_WORKERS == 2


def test_page_workers_default_to_two_lanes(artifacts_dir):
    """默认最多同时抓取两页，并在进度中显示并发数。"""
    api = build_four_page_api()
    messages: list[str] = []
    fetcher = make_fetcher(api, artifacts_dir, progress=messages.append)

    result = fetcher.fetch(7002)

    assert fetcher.page_workers == DEFAULT_PAGE_WORKERS == 2
    assert result.posts[0].is_po is True
    assert sorted(page for _, page in api.requests) == [1, 2, 3, 4]
    assert "并行抓取 3 页（最多 2 路）…" in messages


def test_page_workers_downloads_pages_concurrently(artifacts_dir):
    """第 2 至 4 页并发抓取，每页只请求一次。"""
    api = BarrierApi(build_four_page_api().pages, parties=3)
    messages: list[str] = []
    fetcher = make_fetcher(api, artifacts_dir, page_workers=3, progress=messages.append)

    result = fetcher.fetch(7002)

    assert fetcher.page_workers == 3
    assert "并行抓取 3 页（最多 3 路）…" in messages
    # 首页由主循环抓取，其余三页并发预取。
    assert sorted(page for _, page in api.requests) == [1, 2, 3, 4]
    assert result.posts[0].is_po is True


def test_page_workers_produce_the_same_result_as_serial(artifacts_dir, tmp_path):
    """不同并发设置下的楼层顺序、内容和抓取说明一致。"""
    parallel_dir = artifacts_dir / "parallel"
    serial_dir = artifacts_dir / "serial"
    parallel_dir.mkdir()
    serial_dir.mkdir()

    serial_fetcher = make_fetcher(build_four_page_api(), serial_dir, page_workers=1)
    parallel_fetcher = make_fetcher(build_four_page_api(), parallel_dir, page_workers=4)

    serial = serial_fetcher.fetch(7002)
    parallel = parallel_fetcher.fetch(7002)

    assert [(post.id, post.content) for post in parallel.posts] == [
        (post.id, post.content) for post in serial.posts
    ]
    assert parallel.reason == serial.reason


def test_prefetch_failure_falls_back_to_fetching_that_page(artifacts_dir):
    """预取失败后，主循环会重新请求该页。"""
    api = RaiseOnceApi(build_four_page_api().pages, bad=[3])
    fetcher = make_fetcher(api, artifacts_dir, page_workers=3, retry_attempts=0)

    result = fetcher.fetch(7002)

    page3_requests = [page for _, page in api.requests if page == 3]
    assert len(page3_requests) == 2
    assert result.failed_pages == []
    assert result.posts[0].is_po is True


def test_rate_limit_during_prefetch_falls_back_to_serial(artifacts_dir):
    """预取遇到 HTTP 429 时，剩余页面改为逐页抓取并提示原因。"""
    api = RaiseOnceApi(
        build_four_page_api().pages, bad=[2], message="HTTP 429：请求过于频繁"
    )
    messages: list[str] = []
    fetcher = make_fetcher(api, artifacts_dir, page_workers=3, progress=messages.append)

    fetcher.fetch(7002)

    assert fetcher.page_workers == 1
    assert "服务器已限流，剩余页面将逐页抓取。" in messages


def test_page_workers_never_exceeds_the_page_count(artifacts_dir):
    """首页之后只剩一页时，不显示并行抓取提示。"""
    api = BarrierApi(build_four_page_api(page_count=2).pages, parties=1)
    messages: list[str] = []
    fetcher = make_fetcher(api, artifacts_dir, page_workers=6, progress=messages.append)

    fetcher.fetch(7002)

    assert not any("并行抓取 1 页" in message for message in messages)
    assert [page for _, page in api.requests] == [1, 2]


def test_page_workers_cancel_before_fetch_touches_nothing(artifacts_dir):
    """抓取前已取消时，跳过首页请求和后续预取。"""
    api = build_four_page_api()
    stop = threading.Event()
    stop.set()
    fetcher = make_fetcher(api, artifacts_dir, page_workers=4, stop=stop)

    with pytest.raises(ExportCancelled):
        fetcher.fetch(7002)
    assert api.requests == []


def test_page_workers_only_pages_within_the_limit_are_prefetched(artifacts_dir):
    """并发预取同样受页数上限约束。"""
    api = BarrierApi(build_four_page_api().pages, parties=1)
    fetcher = make_fetcher(api, artifacts_dir, page_workers=3)

    result = fetcher.fetch(7002, max_pages=2)

    assert [page for _, page in api.requests] == [1, 2]
    assert result.truncated
    assert all(page <= 2 for _, page in api.requests)
