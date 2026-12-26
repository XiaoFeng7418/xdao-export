"""缺页时保留已有成品，完整重试仍用原名。"""

from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from main import main
from xdao import gui
from xdao.exporters import PdfError, ThreadData, create_exporter
from xdao.exporters.base import NoMatchingPosts

from . import FakeClient, sample_thread
from .test_cli import patch_offline
from .test_gui_entry import _SyncThread, _fake_app


@pytest.mark.parametrize("fmt", ["html", "markdown", "txt", "epub", "pdf"])
def test_empty_filter_preserves_existing_output_and_images(fmt, artifacts_dir, monkeypatch):
    builder = create_exporter(fmt, FakeClient(), image_mode="folder", batch=True)
    if fmt == "pdf":
        monkeypatch.setattr(builder, "render_pdf", lambda *a, **kw: pytest.fail("不应启动打印"))
    thread = sample_thread()
    original = builder.target_path(thread, artifacts_dir)
    original.write_bytes(b"keep")
    modified = original.stat().st_mtime_ns
    folder = original.with_suffix(".files")
    folder.mkdir()
    (folder / "old.jpg").write_bytes(b"photo")
    with pytest.raises(NoMatchingPosts, match="已保留同名文件"):
        builder.save(thread, output_dir=artifacts_dir, include_hashes=["absent"])
    assert not builder.last_skipped
    assert original.read_bytes() == b"keep" and original.stat().st_mtime_ns == modified
    assert [p.read_bytes() for p in folder.iterdir()] == [b"photo"]
    assert builder.target_path(replace(thread, thread_id=2), artifacts_dir) != original
    builder.skip_existing = True
    assert builder.save(thread, output_dir=artifacts_dir, include_hashes=["absent"]) == original
    assert builder.last_skipped


@pytest.mark.parametrize("fmt", ["html", "markdown", "txt", "pdf"])
def test_merged_filter_checks_all_threads(fmt, artifacts_dir, monkeypatch):
    builder = create_exporter(fmt, FakeClient(), image_mode="drop")
    thread = sample_thread()
    threads = [replace(thread, posts=thread.posts[:1]), replace(thread, thread_id=2, posts=thread.posts[1:])]
    original = builder.merged_path(threads, artifacts_dir)
    original.write_bytes(b"keep")
    if fmt == "pdf":
        def render(html, work, output, **kwargs):
            output.write_bytes(b"%PDF-offline")
            return output

        monkeypatch.setattr(builder, "render_pdf", render)
    with pytest.raises(NoMatchingPosts):
        builder.save_many(threads, output_dir=artifacts_dir, include_hashes=["absent"])
    assert original.read_bytes() == b"keep"
    assert builder.save_many(threads, output_dir=artifacts_dir, include_hashes=["other999"]) == original
    assert original.read_bytes() != b"keep" and not builder.last_skipped


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("rendered", [False, True])
def test_empty_filter_protects_pdf_fallback_only_if_needed(artifacts_dir, monkeypatch, merged, rendered):
    builder = create_exporter("pdf", FakeClient(), fallback_html=True)
    thread = sample_thread()
    data = [thread, thread] if merged else thread
    output = builder.merged_path(data, artifacts_dir) if merged else builder.target_path(data, artifacts_dir)
    save = builder.save_many if merged else builder.save
    fallback = output.with_suffix(".html")
    fallback.write_bytes(b"old page")

    def render(html, work, output, html_writer):
        if rendered:
            output.write_bytes(b"%PDF-offline")
            return output
        raise PdfError("offline")

    monkeypatch.setattr(builder, "render_pdf", render)
    if rendered:
        assert save(data, output_dir=artifacts_dir, include_hashes=["absent"]) == output
        assert output.is_file()
    else:
        with pytest.raises(NoMatchingPosts):
            save(data, output_dir=artifacts_dir, include_hashes=["absent"])
        assert not output.exists()
        builder.skip_existing = True
        assert save(data, output_dir=artifacts_dir, include_hashes=["absent"]) == fallback
        assert builder.last_skipped
    assert fallback.read_bytes() == b"old page"


def test_po_filter_keeps_nonempty_file_but_allows_new_and_partial_files(artifacts_dir):
    builder = create_exporter("txt", FakeClient())
    thread = sample_thread()
    thread.posts = thread.posts[1:]
    original = builder.target_path(thread, artifacts_dir)
    original.touch()
    assert builder.save(thread, "po", artifacts_dir) == original
    assert "楼层数：0" in original.read_text(encoding="utf-8")
    original.write_bytes(b"keep")
    with pytest.raises(NoMatchingPosts):
        builder.save(thread, "po", artifacts_dir)
    partial = builder.save(replace(thread, has_failed_pages=True), "po", artifacts_dir)
    assert partial.stem.endswith("（未完整）") and original.read_bytes() == b"keep"
    assert builder.save(thread, "all", artifacts_dir) == original
    assert "回复正文" in original.read_text(encoding="utf-8")


@pytest.mark.parametrize("fmt", ["html", "markdown", "txt", "epub", "pdf"])
def test_partial_files_and_their_images_are_separate(fmt, artifacts_dir, monkeypatch):
    builder = create_exporter(fmt, FakeClient(), image_mode="folder", filename_template="备份 {id}")
    if fmt == "pdf":
        def render(html, work, output, **kwargs):
            output.write_bytes(b"%PDF-offline")
            return output

        monkeypatch.setattr(builder, "render_pdf", render)
    thread = sample_thread()
    original = builder.target_path(thread, artifacts_dir)
    original.write_bytes(b"keep")
    images = original.with_suffix(".files")
    images.mkdir()
    (images / "old.jpg").write_bytes(b"original")

    partial = builder.save(replace(thread, has_failed_pages=True), output_dir=artifacts_dir)

    assert partial.stem == "备份 1001（未完整）" and partial.stat().st_size
    assert original.read_bytes() == b"keep"
    assert [p.read_bytes() for p in images.iterdir()] == [b"original"]
    if fmt in {"html", "markdown"}:
        folder = partial.with_suffix(".files")
        assert len(list(folder.iterdir())) == 2
        assert folder.name in unquote(partial.read_text(encoding="utf-8"))
    assert builder.save(thread, output_dir=artifacts_dir) == original
    assert original.read_bytes() != b"keep" and partial.is_file()


@pytest.mark.parametrize("fmt", ["html", "markdown", "txt", "pdf"])
def test_partial_later_thread_protects_merged_file_including_pdf_fallback(fmt, artifacts_dir, monkeypatch):
    builder = create_exporter(fmt, FakeClient(), image_mode="drop")
    if fmt == "pdf":
        def offline(*args, **kwargs):
            raise PdfError("offline")

        monkeypatch.setattr(builder, "render_pdf", offline)
    threads = [sample_thread("合订"), ThreadData(2, "后半册", "", [], has_failed_pages=True)]
    suffix = ".html" if fmt == "pdf" else builder.suffix
    original = artifacts_dir / ("合订 等 2 个串" + suffix)
    original.write_bytes(b"keep")

    result = builder.save_many(threads, output_dir=artifacts_dir)

    assert result.name == f"合订 等 2 个串（未完整）{suffix}"
    assert result.stat().st_size and original.read_bytes() == b"keep"


@pytest.mark.parametrize("merged", [False, True])
def test_skip_existing_reuses_normal_file_but_partial_does_not_block_retry(artifacts_dir, merged):
    builder = create_exporter("txt", FakeClient(), skip_existing=True)
    thread = sample_thread("正文")
    partial = replace(thread, has_failed_pages=True)

    def save(value):
        if merged:
            return builder.save_many([thread, value], output_dir=artifacts_dir)
        return builder.save(value, output_dir=artifacts_dir)

    first = save(partial)
    assert first.stem.endswith("（未完整）") and not builder.last_skipped
    first.write_bytes(b"previous partial")
    again = save(partial)
    assert again != first and again.stem.endswith("（未完整）") and not builder.last_skipped
    assert first.read_bytes() == b"previous partial"
    full = save(thread)
    assert not builder.last_skipped and full != first
    full.write_bytes(b"keep")
    assert save(partial) == full and builder.last_skipped and full.read_bytes() == b"keep"


@pytest.mark.parametrize("title", ["同名", "长" * 100, "长" * 75 + "（未完整）"])
def test_partial_batch_reserves_both_names_even_after_truncation(title, artifacts_dir):
    builder = create_exporter("txt", FakeClient(), batch=True)
    thread = sample_thread(title)
    normal = builder.target_path(thread, artifacts_dir)
    normal.write_bytes(b"keep")
    first = builder.save(replace(thread, has_failed_pages=True), output_dir=artifacts_dir)
    second = builder.save(replace(thread, thread_id=2), output_dir=artifacts_dir)
    third = builder.save(replace(thread, thread_id=3, title=first.stem), output_dir=artifacts_dir)
    assert normal.read_bytes() == b"keep"
    assert first.stem.endswith("（未完整）") and len(first.stem) <= 80
    assert second.stem.startswith("No.2 ") and third.stem.startswith("No.3 ")
    assert builder.save(thread, output_dir=artifacts_dir) == normal


@pytest.mark.parametrize("fmt", ["html", "markdown", "txt", "epub", "pdf"])
def test_shorter_retry_keeps_the_previous_partial_and_its_namesakes(fmt, artifacts_dir, monkeypatch):
    builder = create_exporter(fmt, FakeClient(), image_mode="drop")
    if fmt == "pdf":
        def render(html, work, output, **kwargs):
            output.write_bytes(b"%PDF-offline")
            return output

        monkeypatch.setattr(builder, "render_pdf", render)
    full = builder.save(sample_thread("记录（未完整）"), output_dir=artifacts_dir)
    full.write_bytes(b"complete")
    occupied = artifacts_dir / ("记录 (2)（未完整）" + builder.suffix)
    occupied.mkdir()
    thread = replace(sample_thread("记录"), has_failed_pages=True)
    first = builder.save(thread, output_dir=artifacts_dir)
    first.write_bytes(b"previous partial")
    retry = builder.save(replace(thread, posts=thread.posts[:1]), output_dir=artifacts_dir)

    assert full.read_bytes() == b"complete" and occupied.is_dir()
    assert first.stem == "记录 (3)（未完整）" and first.read_bytes() == b"previous partial"
    assert retry.stem == "记录 (4)（未完整）" and retry.stat().st_size
    assert not builder.last_skipped


@pytest.mark.parametrize("fmt", ["html", "markdown"])
@pytest.mark.parametrize("merged", [False, True])
def test_partial_images_avoid_occupied_folders_and_files(fmt, merged, artifacts_dir):
    builder = create_exporter(fmt, FakeClient(), image_mode="folder")
    thread = replace(sample_thread("图册"), has_failed_pages=True)
    stem = "图册 等 2 个串" if merged else "图册"
    folder = artifacts_dir / (stem + "（未完整）.files")
    folder.mkdir()
    (folder / "original.jpg").write_bytes(b"original")
    occupied = artifacts_dir / (stem + " (2)（未完整）.files")
    occupied.write_bytes(b"keep")

    if merged:
        path = builder.save_many([thread, ThreadData(2, "续", "", [])], output_dir=artifacts_dir)
    else:
        path = builder.save(thread, output_dir=artifacts_dir)

    assert path.stem == stem + " (3)（未完整）"
    assert [item.read_bytes() for item in folder.iterdir()] == [b"original"]
    assert occupied.read_bytes() == b"keep" and not builder.missing_images
    assert len(list(path.with_suffix(".files").iterdir())) == 2
    assert path.with_suffix(".files").name in unquote(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("skip", [False, True])
@pytest.mark.parametrize("merged", [False, True])
def test_partial_pdf_fallback_keeps_both_retries(skip, merged, artifacts_dir, monkeypatch):
    builder = create_exporter("pdf", FakeClient(), skip_existing=skip, image_mode="drop")

    def offline(*args, **kwargs):
        raise PdfError("offline")

    monkeypatch.setattr(builder, "render_pdf", offline)

    def save(thread):
        if merged:
            return builder.save_many([thread, ThreadData(2, "续", "", [])], output_dir=artifacts_dir)
        return builder.save(thread, output_dir=artifacts_dir)

    thread = replace(sample_thread("记录"), has_failed_pages=True)
    first = save(replace(thread, posts=thread.posts[:1]))
    original = first.read_bytes()
    second = save(thread)
    assert not builder.last_skipped and first.read_bytes() == original
    assert second.name.endswith(" (2)（未完整）.html") and "回复正文" in second.read_text(encoding="utf-8")
    assert second.name in builder.fallback_note


@pytest.mark.parametrize("title", ["CON", "日记."])
def test_short_merged_title_can_still_skip_its_existing_file(title, artifacts_dir):
    builder = create_exporter("txt", FakeClient(), skip_existing=True)
    path = artifacts_dir / f"{title} 等 2 个串.txt"
    path.write_bytes(b"original")
    threads = [sample_thread(title), ThreadData(2, "续", "", [], has_failed_pages=True)]
    assert builder.save_many(threads, output_dir=artifacts_dir) == path
    assert builder.last_skipped and path.read_bytes() == b"original"


@pytest.mark.parametrize("count", [2, 12])
def test_long_merged_title_reserves_entire_suffix_on_every_retry(count, artifacts_dir):
    builder = create_exporter("txt", FakeClient())
    thread = sample_thread(" ." + "长" * 100)
    single = builder.save(thread, output_dir=artifacts_dir)
    single.write_bytes(b"single")
    threads = [thread] + [ThreadData(i, "续", "", []) for i in range(1, count)]
    full = builder.save_many(threads, output_dir=artifacts_dir)
    full.write_bytes(b"merged")
    threads[-1].has_failed_pages = True
    first = builder.save_many(threads, output_dir=artifacts_dir)
    first.write_bytes(b"first")
    second = builder.save_many(threads, output_dir=artifacts_dir)

    assert single.read_bytes() == b"single" and full.read_bytes() == b"merged"
    assert first.read_bytes() == b"first" and second.stat().st_size
    for path, tail in [(full, ""), (first, "（未完整）"), (second, " (2)（未完整）")]:
        suffix = f" 等 {count} 个串" + tail
        assert path.stem == "长" * (80 - len(suffix)) + suffix


@pytest.mark.parametrize("classic", [False, True])
@pytest.mark.parametrize("failed", [True, False])
def test_complete_requested_range_keeps_the_output_name(artifacts_dir, monkeypatch, classic, failed):
    limit = 0 if failed else 100

    class Fetcher:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, url, **kwargs):
            assert kwargs["max_pages"] == limit
            return SimpleNamespace(
                meta=SimpleNamespace(thread_id=12345678, title="测试串", po_hash="PO", pages=100),
                posts=[], reason="测试", truncated=True, failed_pages=[101] if failed else [],
                retry_note="第 101 页重复" if failed else "用户限定 100 页",
            )

    if classic:
        app = _fake_app(artifacts_dir)
        app.settings.userhash = "TESTHASH"
        app.current_format = lambda: "txt"
        app.max_pages_limit = lambda: limit
        monkeypatch.setattr(gui, "CachedThreadFetcher", Fetcher)
        monkeypatch.setattr(gui.threading, "Thread", _SyncThread)
        gui.App.start(app, ["12345678"])
    else:
        _, cache = patch_offline(monkeypatch)
        monkeypatch.setattr(cache, "CachedThreadFetcher", Fetcher)
        assert main(["12345678", "--max-pages", str(limit), "-f", "txt", "-o", str(artifacts_dir)]) == 0

    saved = artifacts_dir / ("测试串（未完整）.txt" if failed else "测试串.txt")
    assert saved.is_file()
    if failed:
        report, = artifacts_dir.glob("导出报告-*.txt")
        assert saved.name in report.read_text(encoding="utf-8")
    else:
        assert not list(artifacts_dir.glob("导出报告-*.txt"))


@pytest.mark.parametrize("merged", [False, True])
def test_cli_empty_filter_explains_why_the_file_was_kept(tmp_path, monkeypatch, capsys, merged):
    _, cache = patch_offline(monkeypatch)

    def fetch(self, url, **kw):
        thread = sample_thread("作者测试")
        return SimpleNamespace(meta=replace(thread, thread_id=int(url)), posts=thread.posts, reason="已读取全部页面")

    monkeypatch.setattr(cache.CachedThreadFetcher, "fetch", fetch)
    args = ["7001", "-o", str(tmp_path), "-f", "txt"]
    if merged:
        args[1:1] = ["7002", "--merge"]
    assert main(args) == 0
    original, = tmp_path.glob("*.txt")
    before = original.read_bytes(), original.stat().st_mtime_ns
    capsys.readouterr()
    assert main([*args, "--hashes", "absent"]) == 1
    for text in (capsys.readouterr().err, (tmp_path / "xdao-export.log").read_text(encoding="utf-8")):
        assert "筛选后没有楼层，已保留同名文件" in text and "absent" not in text
    assert (original.read_bytes(), original.stat().st_mtime_ns) == before
    assert list(tmp_path.glob("*.txt")) == [original]
    assert main([*args, "--no-hashes"]) == 0
    assert original.read_bytes() == before[0]


def test_cli_complete_requested_range_has_no_missing_page_report(artifacts_dir, monkeypatch, capsys):
    _, cache = patch_offline(monkeypatch)
    result = SimpleNamespace(
        meta=SimpleNamespace(thread_id=12345678, title="前两页", po_hash="PO", pages=2),
        posts=[], reason="测试", truncated=True, failed_pages=[], retry_note="本次页数上限为 2 页。",
    )
    monkeypatch.setattr(cache.CachedThreadFetcher, "fetch", lambda *a, **kw: result)
    assert main(["12345678", "--max-pages", "2", "-f", "txt", "-o", str(artifacts_dir)]) == 0
    captured = capsys.readouterr()
    assert "前 2 页" in captured.out and "缺页" not in captured.err
    assert (artifacts_dir / "前两页.txt").exists()
    assert not list(artifacts_dir.glob("导出报告-*.txt"))
