"""清理下载缓存的离线回归。所有文件（包括链接目标）都在当次隔离目录内。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests import SAMPLE_JPEG, make_post
from xdao.cache import ThreadCache, post_fingerprint
from xdao.client import PostImage, XdaoClient
from xdao.sites import get_site_adapter
from xdao.sites.base import ThreadPage
from xdao.ui.cache_files import check_cache_dir, clear_download_cache, estimate_cache


def _put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _image(client: XdaoClient, url: str) -> Path:
    path = client._cache_path(url)
    assert path is not None
    return _put(path, SAMPLE_JPEG)


def test_cleanup_keeps_exports_watch_and_unrelated_files(artifacts_dir):
    root = artifacts_dir / "shared"
    client = XdaoClient()
    client.image_cache_dir = root / "images"
    client.cdn_path = "https://offline.invalid/"
    cache = ThreadCache(root, 123)
    cache.save()
    post = make_post(123, '<img src="/inline.jpg">', img="img", ext=".jpg")
    cache.store_page(1, ThreadPage(123, "", "", 0, 1, [post]).to_payload())
    bog = ThreadCache(root, 123, site="bog")
    bog.save()
    bog_post = make_post(123)
    bog_post.images = [PostImage("https://bog.invalid/large/example.jpg"), PostImage("https://bog.invalid/edited.jpg")]
    bog.store_page(1, ThreadPage(123, "", "", 0, 1, [bog_post]).to_payload())
    # 旧版原始页面或中途取消的导出可能还没有对应的串状态文件。
    old = ThreadCache(root, 456)
    old.store_page(1, {"id": "456", "fid": 4, "user_hash": "abc", "content": "", "Replies": [], "ReplyCount": 0})

    owned = [
        cache.path, cache.page_path(1), bog.path, bog.page_path(1), old.page_path(1),
        _image(client, client.image_url("img", ".jpg")),
        _image(client, client.cdn_path + "inline.jpg"),
        _image(client, bog_post.images[0].url),
    ]
    kept = [
        _put(root / "export.html", b"export"),
        _put(root / "watch" / "123.json", b'{"receipt":"watch"}'),
        _put(root / "keep.txt", b"keep"),
        _put(root / "threads" / "456.json", cache.path.read_bytes()),
        _put(root / "threads" / "789.json", b'{"thread_id":789,"version":1}'),
        _put(root / "pages" / "123" / "90.json", b'{"id":123}'),
        _put(root / "pages" / "123" / "91.json", b'{"id":'),
        _put(root / "pages" / "123" / "92.json", old.page_path(1).read_bytes()),
        _put(root / "pages" / "123" / "draft.json", cache.page_path(1).read_bytes()),
        _put(root / "images" / "keep.jpg", SAMPLE_JPEG),
        _put(root / "images" / "ff" / ("a" * 40 + ".jpg"), SAMPLE_JPEG),
        _put(owned[-1].with_suffix(".jpg.1.part"), b"partial"),
        _image(client, "https://other.invalid/unknown.jpg"),
        _put(client._cache_path(bog_post.images[1].url), b"a replacement without an image header"),
    ]
    before = {path: path.read_bytes() for path in kept}
    report = clear_download_cache(root, client.cdn_path)

    assert not report.error and report.removed == len(owned) and report.skipped == 7
    assert all(not path.exists() and path.parent.is_dir() for path in owned)
    assert before == {path: path.read_bytes() for path in kept}
    assert clear_download_cache(root).removed == 0


@pytest.mark.parametrize("level", ["parent", "root", "threads", "pages", "pages/123", "images", "images/aa"])
def test_cache_never_follows_directory_links(artifacts_dir, level):
    root = artifacts_dir / "parent" / "root"
    link = {"parent": root.parent, "root": root}.get(level, root / level)
    link.parent.mkdir(parents=True, exist_ok=True)
    actual = artifacts_dir / "payload" / "root"
    target = {"parent": actual.parent, "root": actual}.get(level, actual / level)
    cache = ThreadCache(actual, 123)
    cache.save()
    cache.store_page(1, ThreadPage(123, "", "", 0, 1, [make_post(123)]).to_payload())
    _put(actual / "images" / "aa" / ("a" * 40 + ".jpg"), SAMPLE_JPEG)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        with pytest.raises(OSError, match="链接"):
            check_cache_dir(link)
        assert estimate_cache(root).size == 0
        assert clear_download_cache(root).removed == 0
        assert cache.path.is_file() and cache.page_path(1).is_file()
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


def test_cleanup_does_not_remove_a_linked_or_changed_file(artifacts_dir, monkeypatch):
    from xdao.ui import cache_files

    root = artifacts_dir / "cache"
    linked = ThreadCache(root, 123)
    linked.save()
    other = artifacts_dir / "another.json"
    other.hardlink_to(linked.path)
    changed = ThreadCache(root, 456)
    changed.save()
    original_check = cache_files._owned_json

    def replace_on_check(path, *args):
        ok = original_check(path, *args)
        if path == changed.path:
            path.write_bytes(b"new")
        return ok

    monkeypatch.setattr(cache_files, "_owned_json", replace_on_check)
    assert not clear_download_cache(root).removed
    assert linked.path.samefile(other)
    assert changed.path.read_bytes() == b"new"


def test_cleanup_validates_thread_state_values_before_removal(artifacts_dir):
    valid = ThreadCache(artifacts_dir, 123, site="bog", reply_count=1, pages=1, last_page_count=1,
                        last_page_hash=ThreadCache.hash_payload({"id": 123}), last_fetch_at=1700000000.5,
                        fingerprints={"123": post_fingerprint(make_post(123))})
    valid.save()
    sample = json.loads(valid.path.read_bytes())
    invalid = [
        dict(reply_count=None, pages=None, last_page_hash=None, last_page_count=None,
             last_fetch_at=None, saved_at=None, fingerprints={}),
        {"version": True}, {"version": 1.0}, {"reply_count": False}, {"pages": True},
        {"last_page_count": True}, {"last_fetch_at": False}, {"last_fetch_at": float("inf")},
        {"last_page_hash": None}, {"last_page_hash": "invalid"}, {"saved_at": "invalid"},
        {"fingerprints": {"123": None}}, {"fingerprints": {"123": "invalid"}},
    ]
    kept = {}
    for number, fields in enumerate(invalid, 200):
        data = json.dumps(dict(sample, thread_id=number, **fields)).encode()
        kept[_put(ThreadCache(artifacts_dir, number).path, data)] = data
    result = clear_download_cache(artifacts_dir)
    assert not result.error and result.removed == 1 and not valid.path.exists()
    assert kept == {path: path.read_bytes() for path in kept}


def test_cleanup_validates_legacy_replies_but_allows_tips(artifacts_dir):
    cache = ThreadCache(artifacts_dir, 123)
    raw = {"id": 123, "fid": "4", "content": "", "user_hash": "abc", "ReplyCount": "1"}
    reply = {"id": "124", "user_hash": "def", "content": ""}
    cache.store_page(1, dict(raw, Replies=[{"id": "9999999"}, {"user_hash": "Tips"}, reply]))
    kept = {}
    for page, invalid in enumerate(({}, {"id": 125}, dict(reply, id=True), dict(reply, content=None)), 2):
        cache.store_page(page, dict(raw, Replies=[reply, invalid]))
        kept[cache.page_path(page)] = cache.page_path(page).read_bytes()
    result = clear_download_cache(artifacts_dir)
    assert not result.error and result.removed == 1 and not cache.page_path(1).exists()
    assert kept == {path: path.read_bytes() for path in kept}


def test_cleanup_validates_original_page_identity_and_payload(artifacts_dir):
    client = XdaoClient()
    client.image_cache_dir = artifacts_dir / "images"
    cache = ThreadCache(artifacts_dir, 123)
    post = make_post(123, img="keep", ext=".jpg")
    copied = ThreadPage(123, "", "", 2000, 101, [post]).to_payload()
    cache.store_page(90, copied)
    cache.store_page(1, dict(copied, posts=[{"id": 123}]))
    cache.store_page(2, dict(copied, posts=[{"id": 123, "page": 2}]))
    old = {"id": 123, "fid": 4, "user_hash": "abc", "content": "", "Replies": [], "ReplyCount": 0}
    cache.store_page(3, dict(old, fid=None, user_hash=None, content=None))
    cache.store_page(4, dict(old, page="1"))
    cache.store_page(5, dict(old, content=None))
    cache.store_page(6, dict(old, fid=False))
    cache.store_page(7, dict(old, user_hash=[]))
    kept = [cache.page_path(i) for i in (*range(1, 8), 90)]
    kept.append(_image(client, client.image_url("keep", ".jpg")))
    expected = {path: path.read_bytes() for path in kept}
    result = clear_download_cache(artifacts_dir)
    assert not result.error and result.removed == 0
    assert expected == {path: path.read_bytes() for path in kept}


def test_cleanup_accepts_both_adapters_after_page_limit_and_raw_legacy_pages(artifacts_dir):
    client = XdaoClient()
    raw = {"id": "123", "fid": "4", "user_hash": "abc", "content": "", "ReplyCount": "1900",
           "PageCount": 100, "Replies": [{"id": "124", "user_hash": "def", "content": "reply"}]}
    bog = {"type": "ok", "info": {"id": 123, "cookie": "abc", "reply_count": 2000,
                                   "reply": [{"id": 124, "cookie": "def", "content": "reply"}]}}
    ThreadCache(artifacts_dir, 123).store_page(1, raw)
    for site, source in (("xdao", raw), ("bog", bog)):
        payload = get_site_adapter(site).normalize_page(client, source, page=101)
        assert payload["PageCount"] == 100
        ThreadCache(artifacts_dir, 123, site=site).store_page(101, payload)
    result = clear_download_cache(artifacts_dir)
    assert not result.error and result.removed == 3 and result.skipped == 0


def test_cleanup_preserves_only_pages_needed_to_retry_a_busy_image(artifacts_dir, monkeypatch):
    root = artifacts_dir / "cache"
    client = XdaoClient()
    client.image_cache_dir = root / "images"
    cache = ThreadCache(root, 123)
    for page, name in enumerate(("shared", "shared", "other"), 1):
        post = make_post(123, img=name, ext=".jpg")
        post.page = page
        cache.store_page(page, ThreadPage(123, "", "", 45, 3, [post]).to_payload())
    busy = _image(client, client.image_url("shared", ".jpg"))
    other = _image(client, client.image_url("other", ".jpg"))
    attempted = []
    unlink = Path.unlink

    def block_image(path, *args, **kwargs):
        if path == busy:
            attempted.append(path)
            raise PermissionError("image in use")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", block_image)
        result = clear_download_cache(root)
    assert "image in use" in result.error and attempted == [busy]
    assert busy.exists() and cache.page_path(1).exists() and cache.page_path(2).exists()
    assert not other.exists() and not cache.page_path(3).exists()
    assert result.removed == 2
    retry = clear_download_cache(root)
    assert not retry.error and retry.removed == 3
    assert not any(path.exists() for path in (busy, cache.page_path(1), cache.page_path(2)))


def test_cleanup_checks_delayed_page_again_after_image_removal(artifacts_dir, monkeypatch):
    client = XdaoClient()
    client.image_cache_dir = artifacts_dir / "images"
    cache = ThreadCache(artifacts_dir, 123)
    post = make_post(123, img="example", ext=".jpg")
    cache.store_page(1, ThreadPage(123, "", "", 0, 1, [post]).to_payload())
    image = _image(client, client.image_url("example", ".jpg"))
    unlink = Path.unlink

    def replace_page(path, *args, **kwargs):
        if path == image:
            cache.page_path(1).write_bytes(b"new")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", replace_page)
        result = clear_download_cache(artifacts_dir)
    assert not result.error and result.removed == 1 and not image.exists()
    assert cache.page_path(1).read_bytes() == b"new"
