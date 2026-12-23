"""清理下载缓存的离线回归。所有文件（包括链接目标）都在当次隔离目录内。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests import SAMPLE_JPEG, make_post
from xdao.cache import ThreadCache
from xdao.client import PostImage, XdaoClient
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
