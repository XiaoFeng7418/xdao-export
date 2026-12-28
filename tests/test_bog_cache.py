"""Cross-site cache behavior, with offline HTTP fixtures."""
from __future__ import annotations

import json

import pytest

from xdao.cache import CachedThreadFetcher, ThreadCache, post_fingerprint
from xdao.client import XdaoClient, XdaoError
from tests.test_cache import FakeApi, make_page, make_reply


def bog_page(page=1, count=21):
    return {"type": "OK", "code": 6001, "info": {
        "id": 12345678, "time": 1704153600000, "forum": 1,
        "cookie": "PO", "name": "无名氏", "emoji": "🌙", "admin": None,
        "title": "测试串", "content": "主帖", "images": None,
        "reply_count": count,
        "reply": [{"id": 7001234 + page, "time": 1704153600000,
                   "cookie": "USER", "admin": None, "content": "回复",
                   "images": [{"url": "a", "ext": ".png"}, {"url": "b", "ext": ".png"}]}],
    }}


def bog_client(monkeypatch):
    client = XdaoClient(throttle=0, retries=0)
    calls = []
    def request(url, **kwargs):
        calls.append(url)
        page = int(url.rsplit("/", 1)[1])
        return json.dumps(bog_page(page)).encode()
    monkeypatch.setattr(client, "_request", request)
    return client, calls


def test_bog_refreshes_tail_when_reply_count_changes_within_one_page(artifacts_dir, monkeypatch):
    count = 21
    calls = []
    client = XdaoClient(throttle=0, retries=0)

    def request(url, **kwargs):
        page = int(url.rsplit("/", 1)[1])
        calls.append(page)
        data = bog_page(page, count)
        if count == 22 and page == 2:
            data["info"]["reply"].append(dict(data["info"]["reply"][0], id=7001237, content="新回复"))
        return json.dumps(data).encode()

    monkeypatch.setattr(client, "_request", request)
    fetcher = CachedThreadFetcher(client, cache_dir=artifacts_dir, retry_delay=0)
    fetcher.fetch("12345678", site="bog")
    calls.clear()
    count = 22
    result = fetcher.fetch("12345678", site="bog")
    assert calls == [1, 2] and result.new_posts == 1 and result.posts[-1].content == "新回复"


def test_disk_key_is_separate_from_numeric_id(artifacts_dir):
    x = ThreadCache.load(artifacts_dir, 12345678)
    b = ThreadCache.load(artifacts_dir, 12345678, site="bog")
    assert b.thread_id == x.thread_id == 12345678
    assert x.path.name == "12345678.json"
    assert x.pages_dir.name == "12345678"
    assert b.path.name == "bog_12345678.json"
    assert b.pages_dir.name == "bog_12345678"
    x.reply_count, b.reply_count = 2, 21
    x.save()
    b.save()
    assert ThreadCache.load(artifacts_dir, 12345678).reply_count == 2
    assert ThreadCache.load(artifacts_dir, 12345678, site="bog").reply_count == 21


def test_bog_stops_after_matching_floor(artifacts_dir, monkeypatch):
    client, calls = bog_client(monkeypatch)
    fetcher = CachedThreadFetcher(client, cache_dir=artifacts_dir, page_workers=4)
    result = fetcher.fetch('12345678', site='bog', until_floor=2)
    assert calls == ['https://bog.ac/api/threads/12345678/1']
    assert not result.truncated and [p.id for p in result.posts] == [12345678, 7001235]


def test_bog_stops_on_target_before_invalid_reply_id(artifacts_dir, monkeypatch):
    client = XdaoClient(throttle=0, retries=0)
    calls = []

    def request(url, **kwargs):
        page = int(url.rsplit('/', 1)[1])
        calls.append(page)
        data = bog_page(page)
        if page == 1:
            data['info']['reply'].append({'id': 0, 'content': '无有效编号的回复'})
        return json.dumps(data).encode()

    monkeypatch.setattr(client, '_request', request)
    fetcher = CachedThreadFetcher(client, cache_dir=artifacts_dir, page_workers=4)
    result = fetcher.fetch('12345678', site='bog', until_floor=2)
    assert calls == [1]
    assert not result.truncated and [p.id for p in result.posts] == [12345678, 7001235]


def test_bog_pages_are_normalized_cached_and_reused(artifacts_dir, monkeypatch):
    client, calls = bog_client(monkeypatch)
    fetcher = CachedThreadFetcher(client, cache_dir=artifacts_dir, retry_delay=0)
    result = fetcher.fetch("https://bog.ac/t/12345678/2")
    assert calls == ["https://bog.ac/api/threads/12345678/1", "https://bog.ac/api/threads/12345678/2"]
    assert result.meta.thread_id == 12345678 and result.meta.site == "bog"
    assert result.meta.pages == 2 and len(result.posts) == 3
    assert result.posts[1].now == "2024-01-02 08:00:00"
    assert len(result.posts[1].images) == 2
    disk = json.loads((artifacts_dir / "pages/bog_12345678/2.json").read_text(encoding="utf-8"))
    assert disk["_normalized_page"] == 1
    assert "info" not in disk and "reply" not in disk
    calls.clear()
    again = fetcher.fetch("12345678", site="bog")
    assert calls == ["https://bog.ac/api/threads/12345678/1"]
    assert not again.changed and again.edited_posts == 0
    assert len(again.posts) == 3


def test_same_id_sites_never_overwrite_pages(artifacts_dir, monkeypatch):
    api = FakeApi({1: make_page(12345678, 1, [make_reply(101)], reply_count=1, page_count=1)})
    x = CachedThreadFetcher(api, cache_dir=artifacts_dir).fetch("12345678")
    client, _ = bog_client(monkeypatch)
    CachedThreadFetcher(client, cache_dir=artifacts_dir).fetch("https://bog.ac/t/12345678")
    again = CachedThreadFetcher(api, cache_dir=artifacts_dir).fetch("12345678")
    assert [p.id for p in again.posts] == [p.id for p in x.posts]
    assert (artifacts_dir / "threads/12345678.json").is_file()
    assert (artifacts_dir / "threads/bog_12345678.json").is_file()


def test_legacy_x_raw_cache_still_reuses_pages(artifacts_dir):
    pages = {n: make_page(12345678, n, [make_reply(100+n)], reply_count=2, page_count=2) for n in (1, 2)}
    cache = ThreadCache.load(artifacts_dir, 12345678)
    cache.pages, cache.reply_count = 2, 2
    for n, payload in pages.items():
        cache.store_page(n, payload)
    cache.save()
    api = FakeApi(pages)
    result = CachedThreadFetcher(api, cache_dir=artifacts_dir).fetch("12345678")
    assert api.requests == [(12345678, 1)]
    assert len(result.posts) == 3


def test_fingerprint_covers_second_image_and_emoji(artifacts_dir, monkeypatch):
    from dataclasses import replace
    from xdao.client import PostImage
    client, _ = bog_client(monkeypatch)
    p = CachedThreadFetcher(client, cache_dir=artifacts_dir).fetch("https://bog.ac/t/12345678").posts[1]
    changed_image = replace(p, images=[p.images[0], PostImage("https://bog.ac/image/large/c.png", ".png")])
    changed_emoji = replace(p, emoji="⭐")
    assert post_fingerprint(p) != post_fingerprint(changed_image)
    assert post_fingerprint(p) != post_fingerprint(changed_emoji)


def test_bog_error_never_creates_a_valid_cache(artifacts_dir, monkeypatch):
    client = XdaoClient(throttle=0)
    monkeypatch.setattr(client, "_request", lambda *a, **k: b'{"type":"error","code":4004,"info":"missing"}')
    with pytest.raises(XdaoError, match="missing"):
        CachedThreadFetcher(client, cache_dir=artifacts_dir).fetch("https://bog.ac/t/12345678")
    assert not (artifacts_dir / "threads/bog_12345678.json").exists()


@pytest.mark.parametrize("action", ["preview", "meta", "fetch"])
def test_bog_rejects_the_wrong_thread_on_the_first_page(artifacts_dir, monkeypatch, action):
    from xdao.desktop.tasks import preview
    from xdao.settings import AppSettings

    wrong = bog_page(count=1)
    wrong["info"].update(id=9002, title="标题 9002", content="正文 9002")
    client = XdaoClient(throttle=0, retries=0)
    monkeypatch.setattr(client, "_request", lambda url: json.dumps(wrong).encode())
    fetcher = CachedThreadFetcher(client, cache_dir=artifacts_dir)
    url = "https://bog.ac/t/1001"
    with pytest.raises(XdaoError, match="串号.*1001"):
        if action == "preview":
            preview(AppSettings(_path=artifacts_dir / "config.json"), url, client=client)
        elif action == "meta":
            fetcher.fetch_meta(1001, site="bog")
        else:
            fetcher.fetch(url)
    cache = ThreadCache.load(artifacts_dir, 1001, site="bog")
    assert not cache.path.exists() and cache.load_page(1) is None


def test_bog_retries_a_wrong_second_page_without_caching_it(artifacts_dir, monkeypatch):
    calls = []
    client = XdaoClient(throttle=0, retries=0)

    def request(url):
        page = int(url.rsplit("/", 1)[1])
        calls.append(page)
        data = bog_page(page)
        data["info"]["id"] = "1001" if page == 1 else 9002
        return json.dumps(data).encode()

    monkeypatch.setattr(client, "_request", request)
    fetcher = CachedThreadFetcher(client, cache_dir=artifacts_dir, retry_attempts=1, retry_delay=0)
    result = fetcher.fetch("https://bog.ac/t/1001")
    assert calls == [1, 2, 2] and result.failed_pages == [2] and result.truncated
    assert "串号" in result.retry_note and [p.id for p in result.posts] == [1001, 7001235]
    assert ThreadCache.load(artifacts_dir, 1001, site="bog").load_page(2) is None


@pytest.mark.parametrize("mismatch", ["id", "main"])
def test_bog_refetches_a_cached_page_with_the_wrong_thread(artifacts_dir, monkeypatch, mismatch):
    client, calls = bog_client(monkeypatch)
    fetcher = CachedThreadFetcher(client, cache_dir=artifacts_dir, retry_delay=0)
    fetcher.fetch("12345678", site="bog")
    cache = ThreadCache.load(artifacts_dir, 12345678, site="bog")
    page = cache.load_page(2)
    if mismatch == "id":
        page["id"] = 9002
    else:
        page["posts"][0]["id"] = 9002
    page["posts"][1]["content"] = "另一串的回复"
    cache.store_page(2, page)
    # 旧版保存错串时，末页指纹同样来自错误的页面。
    cache.last_page_hash = cache.hash_payload(page)
    cache.save()

    calls.clear()
    result = fetcher.fetch("12345678", site="bog")
    assert calls == ["https://bog.ac/api/threads/12345678/1", "https://bog.ac/api/threads/12345678/2"]
    assert not result.truncated and len(result.posts) == 3 and result.posts[-1].content == "回复"
    fixed = cache.load_page(2)
    assert fixed["id"] == fixed["posts"][0]["id"] == 12345678
    calls.clear()
    assert not fetcher.fetch("12345678", site="bog").changed
    assert calls == ["https://bog.ac/api/threads/12345678/1"]
