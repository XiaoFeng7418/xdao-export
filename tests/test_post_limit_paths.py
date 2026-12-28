"""指定串内截止位置后，成品和配图不能覆盖或误用全串文件。"""

from dataclasses import replace
from urllib.parse import unquote

import pytest

from xdao.exporters import PdfError, create_exporter
from xdao.exporters._shared import MAX_STEM_LENGTH

from . import FakeClient, sample_thread


@pytest.mark.parametrize("fmt", ["html", "markdown", "txt", "epub", "pdf"])
def test_limit_separates_full_output_and_pictures(artifacts_dir, monkeypatch, fmt):
    exporter = create_exporter(fmt, FakeClient(), filename_template="备份 {id}", image_mode="folder")
    if fmt == "pdf":
        def render(html, work, output, **kwargs):
            output.write_bytes(b"%PDF-offline")
            return output

        monkeypatch.setattr(exporter, "render_pdf", render)
    thread = sample_thread()
    original = exporter.target_path(thread, artifacts_dir)
    original.write_bytes(b"full")
    pictures = original.with_suffix(".files")
    pictures.mkdir()
    (pictures / "old.jpg").write_bytes(b"old")

    limited = replace(thread, posts=thread.posts[:1], limit_suffix="（截至第1楼）")
    saved = exporter.save(limited, output_dir=artifacts_dir)
    assert saved == exporter.target_path(limited, artifacts_dir)
    assert saved.stem == "备份 1001（截至第1楼）" and saved.stat().st_size
    assert original.read_bytes() == b"full"
    assert [item.read_bytes() for item in pictures.iterdir()] == [b"old"]
    if fmt in {"html", "markdown"}:
        folder = saved.with_suffix(".files")
        assert len(list(folder.iterdir())) == 2
        assert folder.name in unquote(saved.read_text(encoding="utf-8"))


@pytest.mark.parametrize("merged", [False, True])
def test_skip_existing_uses_only_matching_reply_limit(artifacts_dir, monkeypatch, merged):
    exporter = create_exporter("pdf", FakeClient(), skip_existing=True, image_mode="drop")

    def offline(*args, **kwargs):
        raise PdfError("offline")

    monkeypatch.setattr(exporter, "render_pdf", offline)
    thread = sample_thread("日记")
    title = "日记 等 2 个串" if merged else "日记"
    full = artifacts_dir / (title + ".html")
    full.write_bytes(b"full")

    def save(post_id):
        limited = replace(thread, limit_suffix=f"（截至No.{post_id}）")
        if merged:
            return exporter.save_many([limited, replace(limited, thread_id=2)], output_dir=artifacts_dir)
        return exporter.save(limited, output_dir=artifacts_dir)

    saved = save(1002)
    assert saved.name == title + "（截至No.1002）.html" and not exporter.last_skipped
    saved.write_bytes(b"limited")
    assert save(1002) == saved and exporter.last_skipped
    assert save(1001) != saved and not exporter.last_skipped
    assert saved.read_bytes() == b"limited" and full.read_bytes() == b"full"


def test_long_merged_title_preserves_limits_on_retry_and_name_conflict(artifacts_dir):
    exporter = create_exporter("txt", FakeClient(), batch=True)
    limit = f"（截至第{10**19 - 1}楼或No.{10**19 - 2}）"
    first = replace(sample_thread("长" * 100), limit_suffix=limit)
    second = replace(first, thread_id=2, has_failed_pages=True)
    expected = " 等 2 个串" + limit
    for tail in ("（未完整）", " (2)（未完整）"):
        saved = exporter.save_many([first, second], output_dir=artifacts_dir)
        assert saved.stem.endswith(expected + tail) and len(saved.stem) == MAX_STEM_LENGTH
    complete = exporter.save_many([first, replace(second, has_failed_pages=False)], output_dir=artifacts_dir)
    other = exporter.save_many([replace(first, thread_id=3), first], output_dir=artifacts_dir)
    assert complete.stem.endswith(expected) and other.stem.endswith(expected)
    assert other.stem.startswith("No.3 ") and len(other.stem) == MAX_STEM_LENGTH


def test_long_title_ending_in_limit_does_not_reuse_the_full_file(artifacts_dir):
    suffix = "（截至第1楼）"
    thread = sample_thread("长" * (MAX_STEM_LENGTH - len(suffix)) + suffix)
    exporter = create_exporter("txt", FakeClient(), skip_existing=True)
    full = exporter.save(thread, output_dir=artifacts_dir)
    limited = exporter.save(replace(thread, limit_suffix=suffix), output_dir=artifacts_dir)
    assert full != limited and not exporter.last_skipped
    assert limited.stem.endswith(suffix) and len(limited.stem) <= MAX_STEM_LENGTH


@pytest.mark.parametrize("title", ["...", "CON", "日记.", "日记（截至第1楼）"])
def test_limit_follows_the_normal_merged_name_for_short_titles(artifacts_dir, title):
    exporter = create_exporter("txt", FakeClient())
    threads = [sample_thread(title), sample_thread("续")]
    full = exporter.merged_path(threads, artifacts_dir)
    limited = [replace(thread, limit_suffix="（截至第1楼）") for thread in threads]
    assert exporter.merged_path(limited, artifacts_dir).stem == full.stem + "（截至第1楼）"
