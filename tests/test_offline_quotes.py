"""离线引用以本串实际导出的楼层为准，保留正文里的普通链接。"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from tests import FakeClient, sample_thread, sample_thread_with_po_reply
from xdao.exporters import EpubBuilder, HtmlBuilder, MarkdownBuilder, PdfBuilder


@pytest.mark.parametrize("builder", [HtmlBuilder, MarkdownBuilder])
@pytest.mark.parametrize("label", [">>No.1001", "&gt;&gt;Po.1001"])
def test_local_quote_and_external_link_can_coexist(builder, label):
    thread = sample_thread()
    thread.posts[1].content = (
        f'<font color="#789922">{label}</font><br>'
        '<a href="https://example.org/help">帮助</a> &gt;&gt;No.9000'
    )
    text = builder(FakeClient(), image_mode="drop").build(thread)
    assert 'id="p1001"' in text and "#p9000" not in text
    if builder is HtmlBuilder:
        assert '<a class="quote" href="#p1001">&gt;&gt;' in text
        assert '<a href="https://example.org/help" target="_blank" rel="noopener noreferrer">帮助</a>' in text
        assert "&gt;&gt;No.9000" in text
    else:
        assert ".1001](#p1001)" in text and "[帮助](https://example.org/help)" in text


@pytest.mark.parametrize("builder", [HtmlBuilder, MarkdownBuilder])
def test_filtered_quote_never_links_to_another_thread(builder):
    thread = sample_thread_with_po_reply()
    thread.posts[2].content = ">>No.1002 >>No.1001"
    other = sample_thread()
    other.thread_id = other.posts[0].id = 1002
    text = builder(FakeClient(), image_mode="drop").build_many([thread, other], scope="po")
    assert "No.1002" in text and "#p1002" not in text and "#p1001" in text


@pytest.mark.parametrize("builder", [HtmlBuilder, MarkdownBuilder])
def test_explicit_link_label_is_not_a_nested_quote(builder):
    thread = sample_thread()
    thread.posts[1].content = '<a href="https://example.org/help">&gt;&gt;No.1001</a> >>No.1001'
    text = builder(FakeClient(), image_mode="drop").build(thread)
    assert text.count("#p1001") == 1 and text.count("https://example.org/help") == 1
    if builder is HtmlBuilder:
        assert 'rel="noopener noreferrer">&gt;&gt;No.1001</a>' in text
    else:
        assert "[&gt;&gt;No.1001](https://example.org/help)" in text


@pytest.mark.parametrize("builder", [HtmlBuilder, MarkdownBuilder])
def test_repeated_thread_keeps_its_own_targets(builder):
    thread = sample_thread()
    thread.posts[1].content = ">>No.1001"
    text = builder(FakeClient(), image_mode="drop").build_many([thread, thread])
    ids = re.findall(r'\bid="([^"]+)"', text)
    assert len(ids) == len(set(ids))
    if builder is HtmlBuilder:
        targets = re.findall(r'<li><a href="#([^"]+)">', text)
        assert len(set(targets)) == 2 and targets[0] == "t1001"
        assert targets == re.findall(r'<section class="thread" id="([^"]+)"', text)
        links = re.findall(r'class="quote" href="#([^"]+)"', text)
    else:
        links = re.findall(r'\[>>No.1001\]\(#([^)]+)\)', text)
    assert len(set(links)) == 2 and links[0] == "p1001"
    assert all(target in ids for target in links)


def test_epub_links_to_the_actual_filtered_page(artifacts_dir: Path):
    thread = sample_thread_with_po_reply()
    thread.posts[0].content = '>>No.1003 >>No.1002 <a href="https://example.org">原文</a>'
    path = EpubBuilder(FakeClient(), image_mode="drop").save(thread, scope="po", output_dir=artifacts_dir)
    with zipfile.ZipFile(path) as archive:
        first = ET.fromstring(archive.read("OEBPS/text/post-0001.xhtml"))
        second = ET.fromstring(archive.read("OEBPS/text/post-0002.xhtml"))
    target = second.find(".//{*}section").get("id")
    assert [a.get("href") for a in first.findall(".//{*}a")] == [f"post-0002.xhtml#{target}", "https://example.org"]
    assert ">>No.1002" in "".join(first.itertext())


def test_pdf_print_source_contains_offline_quotes(monkeypatch, artifacts_dir: Path):
    thread = sample_thread()
    thread.posts[1].content = "&gt;&gt;No.1001"
    pdf = PdfBuilder(FakeClient(), image_mode="drop")

    def render(html, work_dir, output_pdf, html_writer):
        source = artifacts_dir / "print.html"
        html_writer(source)
        assert 'class="quote" href="#p1001"' in source.read_text(encoding="utf-8")
        output_pdf.write_bytes(b"%PDF-1.4 offline")
        return output_pdf

    monkeypatch.setattr(pdf, "render_pdf", render)
    pdf.save(thread, output_dir=artifacts_dir)


@pytest.mark.parametrize("builder", [HtmlBuilder, MarkdownBuilder])
def test_long_numeric_text_is_not_a_post_number(builder):
    thread = sample_thread()
    thread.posts[1].content = ">>No." + "9" * 5000 + " >>No.1001"
    text = builder(FakeClient(), image_mode="drop").build(thread)
    assert "9" * 5000 in text and "#p1001" in text


@pytest.mark.parametrize("punctuation,escaped", [("!", r"\!"), ("\\", "\\\\")])
def test_markdown_quote_is_not_an_image_or_literal(punctuation, escaped):
    thread = sample_thread()
    thread.posts[1].content = punctuation + ">>No.1001"
    text = MarkdownBuilder(FakeClient(), image_mode="drop").build(thread)
    assert escaped + "[>>No.1001](#p1001)" in text


def test_plain_markdown_has_no_extra_anchors():
    text = MarkdownBuilder(FakeClient(), image_mode="drop").build(sample_thread())
    assert '<a id=' not in text


@pytest.mark.parametrize("builder", [HtmlBuilder, MarkdownBuilder])
def test_cross_site_quote_cannot_link_to_other_site(builder):
    xdao = sample_thread()
    xdao.posts[1].content = ">>No.2001"
    bog = sample_thread()
    bog.site = "bog"
    bog.thread_id = bog.posts[0].id = 2001
    bog.posts[1].content = ">>No.1001"
    text = builder(FakeClient(), image_mode="drop").build_many([xdao, bog])
    assert "#bog-2-2001" not in text and "#p1001" not in text


def test_incomplete_external_link_does_not_affect_next_post():
    thread = sample_thread()
    thread.posts[0].content = '<a href="https://example.org">>>No.1002'
    thread.posts[1].content = '>>No.1001'
    text = HtmlBuilder(FakeClient(), image_mode="drop").build(thread)
    assert "#p1002" not in text and 'href="#p1001"' in text
    assert '&gt;&gt;No.1002</a></div></article>' in text
