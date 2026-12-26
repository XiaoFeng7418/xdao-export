"""导出器、文件名处理和输出目录选择的离线测试。"""

from __future__ import annotations

import base64
import threading
import urllib.parse

import re
from pathlib import Path

import pytest

from tests import FakeClient, SAMPLE_JPEG, make_post, sample_thread, sample_thread_with_po_reply
from xdao.cancel import ExportCancelled
from xdao.exporters.html import _style_block
from xdao.exporters.markdown import MarkdownBuilder
from xdao.exporters import (
    EXPORTERS,
    HtmlBuilder,
    PdfBuilder,
    ThreadData,
    TxtBuilder,
    create_exporter,
    derive_filename,
    ensure_writable,
    guess_mime,
    iter_post_image_urls,
    output_path,
    plain_text,
    render_filename,
    render_inline_content,
    resolve_image_url,
    sanitize_filename,
)

ARTIFACTS = Path(__file__).resolve().parent.parent / ".test-artifacts"


@pytest.fixture
def out_dir() -> Path:
    import shutil

    path = ARTIFACTS / "exporters"
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------- 文本处理 ----------


def test_plain_text_strips_tags_and_keeps_line_breaks():
    assert plain_text("第一行<br>第二行") == "第一行\n第二行"
    assert plain_text("<b>粗</b>体") == "粗体"
    assert plain_text("a &amp; b &lt;c&gt;") == "a & b <c>"
    assert plain_text("  ") == ""
    assert plain_text("") == ""
    assert plain_text("<b class>粗体</b><a href>链接</a><br class>换行") == "粗体链接\n换行"
    assert plain_text("<span data-kind aria-label>正文</span>") == "正文"
    assert plain_text("<big>大字</big><acronym>缩写</acronym><marquee>滚动</marquee><nobr>不换行</nobr>") == "大字缩写滚动不换行"
    assert plain_text("第一行<br clear>第二行") == "第一行\n第二行"
    assert plain_text("a<b and b>c") == "a<b and b>c"
    assert plain_text("a<br 且 br>c") == "a<br 且 br>c"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("a<b 且 b>c", "a<b 且 b>c"),
        ("a<b && b>c", "a<b && b>c"),
        ("<颜文字> 与 <尖括号>、<int>、<&>", "<颜文字> 与 <尖括号>、<int>、<&>"),
        ('<a href="https://example.com/?a=1&amp;b=2" title="1 > 0">链接</a>', "链接"),
        ('<b class="strong">粗体</b><BR /><img src="x.jpg">下一行', "粗体\n下一行"),
        ("&lt;b&gt;字面标签&lt;/b&gt;", "<b>字面标签</b>"),
        ("<input disabled><span data-kind='x'>文字</span><script>alert(1)</script>", "文字alert(1)"),
    ],
)
def test_plain_text_preserves_literal_angles_while_removing_real_tags(raw, expected):
    assert plain_text(raw) == expected


def test_txt_and_derived_filename_keep_literal_angle_contents():
    thread = sample_thread("无标题")
    thread.posts[0].content = "a<b 且 b>c 与 <颜文字>。<br><b>真实标签</b>"
    text = TxtBuilder(FakeClient()).build(thread, "all")
    assert "a<b 且 b>c 与 <颜文字>。\n真实标签" in text
    assert derive_filename(thread) == "a<b 且 b>c 与 <颜文字>"
    assert sanitize_filename(derive_filename(thread)) == "a_b 且 b_c 与 _颜文字_"


def test_txt_keeps_announcement_destinations_out_of_the_filename():
    client = FakeClient()
    post = make_post(1001, (
        '</span>最<b>新</b>：<a title="1 > 0" href="https://example.org/news?a=1&amp;b=2">'
        '<span>@公告</span></a>。<br>公众号：<a href="https://example.org/code.png">二维码</a>　'
        '<a href="https://example.org/app">https://example.org/app</a><br>a<b 且 b>c'
    ))
    thread = ThreadData(1001, "无标题", "", [post])
    text = TxtBuilder(client).build(thread)
    assert "最新：@公告（https://example.org/news?a=1&b=2）。\n公众号：二维码（https://example.org/code.png）　" in text
    assert text.count("https://example.org/app") == 1
    assert "a<b 且 b>c" in text
    assert derive_filename(thread) == "最新：@公告"
    assert "https://example.org/news" not in plain_text(post.content)
    assert client.downloaded == []


def test_txt_keeps_link_text_for_invalid_and_unclosed_anchors():
    thread = sample_thread()
    thread.posts[0].content = (
        '<a href="jav&#x61;script:bad()">无效</a><a href="//example.org">相对</a>'
        '<a href="https://example.com"><a href="https://example.net">内层</a>外层'
    )
    text = TxtBuilder(FakeClient()).build(thread)
    assert "无效相对内层外层（https://example.com）" in text
    assert "example.net" not in text and "bad()" not in text
    assert "回复正文" in text


def test_literal_angle_title_survives_txt_html_and_epub_metadata(tmp_path):
    import xml.etree.ElementTree as ET
    import zipfile

    thread = sample_thread("<颜文字> a<b 且 b>c")
    assert "标题：<颜文字> a<b 且 b>c" in TxtBuilder(FakeClient()).build(thread, "all")
    html = HtmlBuilder(FakeClient()).build(thread, "all")
    assert "&lt;颜文字&gt; a&lt;b 且 b&gt;c" in html
    path = create_exporter("epub", FakeClient()).save(thread, "all", tmp_path)
    with zipfile.ZipFile(path) as archive:
        package = ET.fromstring(archive.read("OEBPS/content.opf"))
    assert package.find(".//{http://purl.org/dc/elements/1.1/}title").text == thread.title


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("正常标题", "正常标题"),
        ('标题/带:非法*字符?"<>|', "标题_带_非法_字符_____"),
        ("  前后空格  ", "前后空格"),
        ("结尾有点...", "结尾有点"),
        ("", "xdao-thread"),
        ("///", "___"),
    ],
)
def test_sanitize_filename(raw, expected):
    assert sanitize_filename(raw) == expected


def test_sanitize_filename_truncates_long_names():
    assert len(sanitize_filename("标" * 200)) == 80


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("CON", "CON_"),
        ("nul.backup", "nul_.backup"),
        ("NUL.tar.gz", "NUL_.tar.gz"),
        ("prn.txt", "prn_.txt"),
        ("AUX.log", "AUX_.log"),
        ("COM1.log", "COM1_.log"),
        ("LPT9.txt", "LPT9_.txt"),
        ("COM1 .log", "COM1_.log"),
        ("COM¹.txt", "COM¹_.txt"),
        ("LPT².backup", "LPT²_.backup"),
        ("COM³", "COM³_"),
        ("NUL." + "a" * 100, "NUL_." + "a" * 75),
        ("Console", "Console"),
        ("COM10.txt", "COM10.txt"),
        ("file.NUL.txt", "file.NUL.txt"),
    ],
)
def test_sanitize_filename_handles_device_stems_with_extensions(raw, expected):
    assert sanitize_filename(raw) == expected


def test_export_with_a_device_title_creates_a_real_file(out_dir):
    """NUL 即使带有扩展名也是 Windows 设备名，导出时需改名。"""
    exporter = TxtBuilder(FakeClient())
    thread = sample_thread("NUL.backup")
    path = exporter.save(thread, "all", out_dir)

    assert path.name == "NUL_.backup.txt"
    assert path.is_file()
    assert path in out_dir.iterdir()
    assert path.read_text(encoding="utf-8") == exporter.build(thread, "all")


def test_derive_filename_prefers_title():
    assert derive_filename(sample_thread("我的标题")) == "我的标题"


def test_derive_filename_falls_back_to_first_sentence():
    thread = sample_thread("无标题")
    thread.posts[0].content = "这是第一句话。第二句话在这里。<br>第三句"
    assert derive_filename(thread) == "这是第一句话"


def test_derive_filename_handles_half_width_punctuation():
    thread = sample_thread("无标题")
    thread.posts[0].content = "First sentence! Second one?"
    assert derive_filename(thread) == "First sentence"


def test_derive_filename_falls_back_to_thread_id():
    thread = ThreadData(thread_id=4242, title="无标题", po_hash="", posts=[])
    assert derive_filename(thread) == "串4242"


# ---------- 文件名模板 ----------


def test_render_filename_without_template_uses_fallback():
    thread = sample_thread("标题")
    assert render_filename(None, thread, "标题") == "标题"
    assert render_filename("", thread, "标题") == "标题"


def test_render_filename_fills_placeholders():
    thread = sample_thread("我的标题")
    thread.thread_id = 7001
    rendered = render_filename("[{id}] {title}（{count}楼）", thread, "我的标题")
    assert rendered == "[7001] 我的标题（2楼）"


def test_render_filename_bad_template_falls_back():
    thread = sample_thread("标题")
    assert render_filename("{不存在的占位符}", thread, "标题") == "标题"
    assert render_filename("{title", thread, "标题") == "标题"


def test_render_filename_sanitizes_result():
    thread = sample_thread("标/题")
    assert render_filename("{title}", thread, "标/题") == "标_题"


def test_output_path_helper():
    assert output_path(Path("D:/out"), "名/称", ".html") == Path("D:/out") / "名_称.html"


# ---------- 图片地址与 MIME ----------


def test_resolve_image_url():
    client = FakeClient()
    assert resolve_image_url(client, "/image/a.jpg") == "https://image.nmb.best/image/a.jpg"
    assert resolve_image_url(client, "image/a.jpg") == "https://image.nmb.best/image/a.jpg"
    assert resolve_image_url(client, "https://x/b.png") == "https://x/b.png"
    assert resolve_image_url(client, "data:image/png;base64,AAA") == "data:image/png;base64,AAA"
    assert resolve_image_url(client, "") == ""


@pytest.mark.parametrize(("src", "expected"), [
    (" //cdn.example.org/Art/A.JPG?version=B ", "https://cdn.example.org/Art/A.JPG?version=B"),
    ("HtTpS://cdn.example.org/Art/A.JPG", "https://cdn.example.org/Art/A.JPG"),
    ("HTTP://cdn.example.org/path", "http://cdn.example.org/path"),
    ("   ", ""),
    ("//", ""),
    ("//cdn.example.org:bad/a.jpg", ""),
])
def test_inline_image_address_preserves_host_and_path(src, expected):
    assert resolve_image_url(FakeClient(), src) == expected


@pytest.mark.parametrize("format_key", ["html", "epub", "markdown", "txt"])
def test_inline_image_aliases_share_one_destination(format_key, tmp_path):
    import zipfile

    client = FakeClient()
    url = "https://cdn.example.org/Art/A.JPG"
    post = make_post(
        1001,
        '前<IMG SRC="//cdn.example.org/Art/A.JPG"><img src="   ">'
        '<img src="HTTPS://cdn.example.org/Art/A.JPG">后',
    )
    thread = ThreadData(1001, "图片", "", [post])
    path = create_exporter(format_key, client, image_mode="url").save(thread, output_dir=tmp_path)
    if format_key == "epub":
        with zipfile.ZipFile(path) as archive:
            text = archive.read("OEBPS/text/post-0001.xhtml").decode("utf-8")
    else:
        text = path.read_text(encoding="utf-8")
    assert text.count(url) == (1 if format_key == "txt" else 2)
    assert client.cdn_path not in text
    assert client.downloaded == []
    assert iter_post_image_urls(client, post) == [url]


def test_inline_image_preload_and_render_share_normalized_url():
    client = FakeClient()
    post = make_post(
        1001,
        '<img src="//cdn.example.org/a.png"><img src=" ">'
        '<img src="HTTPS://cdn.example.org/a.png">',
    )
    html = HtmlBuilder(client).build(ThreadData(1001, "图片", "", [post]), "all")
    assert client.downloaded == ["https://cdn.example.org/a.png"]
    assert html.count("data:image/jpeg;base64,") == 2


def test_guess_mime_by_magic_number():
    assert guess_mime("whatever", SAMPLE_JPEG) == "image/jpeg"
    assert guess_mime("whatever", b"\x89PNG\r\n\x1a\n" + b"x") == "image/png"
    assert guess_mime("whatever", b"GIF89a" + b"x") == "image/gif"
    assert guess_mime("whatever", b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"


def test_guess_mime_by_extension_fallback():
    assert guess_mime("https://x/a.PNG") == "image/png"
    assert guess_mime("https://x/a.jpeg") == "image/jpeg"
    assert guess_mime("https://x/a") == "image/jpeg"


def test_iter_post_image_urls_collects_both_sources():
    client = FakeClient()
    post = make_post(
        1, '正文<img src="/image/inline.png">再来一张<img src="https://other/x.gif">',
        img="att", ext=".jpg",
    )
    urls = iter_post_image_urls(client, post)
    assert urls == [
        "https://image.nmb.best/image/att.jpg",
        "https://image.nmb.best/image/inline.png",
        "https://other/x.gif",
    ]


@pytest.mark.parametrize("format_key", ["html", "epub", "markdown"])
@pytest.mark.parametrize("mode", ["folder", "drop"])
def test_inline_data_images_respect_mode_without_downloads(format_key, mode, tmp_path):
    import zipfile

    client = FakeClient()
    messages = []
    uri = "data:image/png;base64,iVBORw0KGgo="
    post = make_post(1001, f'前<img src="{uri}">后')
    thread = ThreadData(1001, "图片", "", [post])
    builder = create_exporter(format_key, client, progress=messages.append, image_mode=mode)
    path = builder.save(thread, output_dir=tmp_path)
    if format_key == "epub":
        with zipfile.ZipFile(path) as archive:
            text = archive.read("OEBPS/text/post-0001.xhtml").decode("utf-8")
    else:
        text = path.read_text(encoding="utf-8")
    assert text.count(uri) == (0 if mode == "drop" else 1)
    assert "前" in text and "后" in text
    assert client.downloaded == [] and builder.missing_images == []
    assert not any("下载" in message or uri in message for message in messages)
    assert iter_post_image_urls(client, post) == [uri]


# ---------- 内联内容渲染 ----------


def test_render_inline_content_url_mode():
    client = FakeClient()
    text = render_inline_content(client, "a<br>b<img src=\"/image/x.jpg\">")
    assert "![图片](https://image.nmb.best/image/x.jpg)" in text
    assert "a\nb" in text


def test_render_inline_content_drop_mode():
    client = FakeClient()
    assert "图片" not in render_inline_content(client, "<img src=\"/image/x.jpg\">", "drop")


def test_render_inline_content_embed_mode_uses_embedder():
    client = FakeClient()
    text = render_inline_content(
        client, "<img src=\"/image/x.jpg\">", "embed", embedder=lambda url: "data:image/jpeg;base64,AAA"
    )
    assert "![图片](data:image/jpeg;base64,AAA)" in text


def test_render_inline_content_embed_falls_back_to_url():
    client = FakeClient()
    text = render_inline_content(
        client, "<img src=\"/image/x.jpg\">", "embed", embedder=lambda url: None
    )
    assert "https://image.nmb.best/image/x.jpg" in text


# ---------- 楼层筛选 ----------


def test_filter_posts_scope_all_and_po():
    thread = sample_thread_with_po_reply()
    assert len(thread.filter_posts("all")) == 3
    po_ids = [p.id for p in thread.filter_posts("po")]
    assert po_ids == [1001, 1003]  # 主帖 + 同饼干回复
    assert thread.reply_count == 2


def test_filter_posts_by_hashes_ignores_scope():
    thread = sample_thread_with_po_reply()
    # 指定饼干的优先级高于仅看 PO。
    assert [p.id for p in thread.filter_posts("po", ["other999"])] == [1002]


def test_filter_posts_accepts_multiple_hashes_and_dedupes():
    thread = sample_thread_with_po_reply()
    assert [p.id for p in thread.filter_posts("all", ["other999", "POCOOKIE"])] == [
        1001,
        1002,
        1003,
    ]
    assert [p.id for p in thread.filter_posts("all", ["  ", ""])] == [1001, 1002, 1003]


def test_is_po_post():
    thread = sample_thread_with_po_reply()
    assert thread.is_po_post(thread.posts[0]) is True
    assert thread.is_po_post(thread.posts[1]) is False
    assert thread.is_po_post(thread.posts[2]) is True


# ---------- HTML 导出器 ----------


def test_html_build_contains_meta_and_escapes_body():
    client = FakeClient()
    thread = sample_thread("我的标题")
    thread.posts[0].content = "危险内容 <script>alert(1)</script>"
    html = HtmlBuilder(client).build(thread, "all")

    assert "<title>我的标题</title>" in html
    # 脚本标签转义为可见文本，保留原帖内容。
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert "&lt;/script&gt;" in html
    assert "危险内容" in html
    assert "badge-po" in html
    assert "badge-admin" in html
    assert "饼干 POCOOKIE" in html
    assert "No.1002" in html


def test_html_keeps_unknown_tags_as_visible_text():
    client = FakeClient()
    thread = sample_thread("标题")
    thread.posts[0].content = "代码示例：<div class=\"x\">内容</div>"
    html = HtmlBuilder(client).build(thread, "all")
    assert "&lt;div" in html
    assert "代码示例" in html
    assert "内容" in html


def test_html_renders_announcement_formatting_and_links(artifacts_dir: Path) -> None:
    thread = sample_thread()
    thread.posts[0].content = (
        '<span style=" color: green ">开放注册<br>周末开放</span><br>'
        '最<span style=" color: red "><span style=" font-weight: bold ">新</span></span>'
        '官方　微博：<a href="https://example.com/news">@公告</a>　'
        '微信公众号：<a href="https://example.org/image.png">二维码</a><br>'
        '客户端下载地址：<a href="https://example.net/app?a=1&amp;b=2" target="_blank">下载</a>'
    )
    client = FakeClient()
    path = HtmlBuilder(client).save(thread, "all", artifacts_dir)
    html = path.read_text(encoding="utf-8")

    assert '<span style="color: var(--post-green)">开放注册<br>周末开放</span><br>' in html
    assert '最<span style="color: var(--post-red)"><span style="font-weight: bold">新</span></span>官方　微博：' in html
    for href, label in (
        ("https://example.com/news", "@公告"),
        ("https://example.org/image.png", "二维码"),
        ("https://example.net/app?a=1&amp;b=2", "下载"),
    ):
        assert f'<a href="{href}" target="_blank" rel="noopener noreferrer">{label}</a>' in html
    assert "</a>　微信公众号：" in html
    assert client.downloaded == ["https://image.nmb.best/image/abcdef.jpg"]


def test_html_announcement_colors_follow_reader_theme_and_print():
    style = _style_block(14)
    for selector, dark in (
        (":root {", False),
        ("@media (prefers-color-scheme: dark)", True),
        (':root[data-theme="light"]', False),
        (':root[data-theme="dark"]', True),
        (":root, :root[data-theme]", False),
    ):
        block = style.split(selector, 1)[1].split("}", 1)[0]
        for name, original in (("red", "red"), ("green", "green"), ("quote", "#789922")):
            match = re.search(rf"--post-{name}: ([^;]+);", block)
            assert match, (selector, name)
            assert (match.group(1) != original) == dark


def test_html_renders_legacy_font_color_in_merged_quotes():
    thread = sample_thread()
    thread.posts[1].content = '<font color="#789922" size="7">&gt;&gt;No.50000001</font>'
    html = HtmlBuilder(FakeClient()).build_many([thread], "all")
    assert '<span style="color: var(--post-quote)">&gt;&gt;No.50000001</span>' in html


def test_html_only_emits_text_styles_and_rebuilt_links():
    body = HtmlBuilder(FakeClient()).render_content(
        '<span id="top" class="post" onclick="bad()" '
        'style="COLOR: Red; font-weight: 700; position: fixed; background: url(bad)">公告</span>'
        '<span style="color: url(bad); font-weight: var(--bad)">文字</span>'
        '<a href="https://example.org/" onclick="bad()" target="_self" download>站点</a>',
        "",
    )
    assert body == (
        '<span style="color: var(--post-red); font-weight: 700">公告</span>文字'
        '<a href="https://example.org/" target="_blank" rel="noopener noreferrer">站点</a>'
    )


@pytest.mark.parametrize("href", [
    "javascript:bad()", "jav&#x61;script:bad()", "data:text/html,bad", "file:///local",
    "//example.com/", "https://[bad", "https://:80/", "https://example.org/&#10;bad",
    "https://example.org:invalid/", "https://name@example.org/",
])
def test_html_invalid_links_keep_their_label_only(href):
    source = f'<a href="{href}" onclick="bad()">保留文字</a>'
    assert HtmlBuilder(FakeClient()).render_content(source, "") == "保留文字"


def test_html_keeps_nested_text_formatting_without_copying_tag_attributes():
    source = (
        '<b class="post">强调<em>斜体</em></b><u>下划线</u>'
        '<span style="color:#abc; font-style: italic; text-decoration: line-through">'
        '<span style="display: none">内层</span>外层</span>'
        '<font color="red; position: fixed">原文</font>'
    )
    assert HtmlBuilder(FakeClient()).render_content(source, "") == (
        '<b>强调<em>斜体</em></b><u>下划线</u>'
        '<span style="color: #abc; font-style: italic; text-decoration: line-through">内层外层</span>原文'
    )


def test_html_bounds_malformed_inline_markup_to_one_post():
    thread = sample_thread()
    thread.posts[0].content = (
        '</span><a href="https://example.com"><a href="https://example.org">内层</a>外层'
        '<span style="font-weight:bold">末尾'
    )
    html = HtmlBuilder(FakeClient()).build(thread, "all")
    assert (
        '<div class="content"><a href="https://example.com" target="_blank" '
        'rel="noopener noreferrer">内层外层<span style="font-weight: bold">末尾</span></a>'
        '<img class="post-img"'
    ) in html
    assert '<div class="content">回复正文</div>' in html


def test_html_preserves_literal_angle_brackets_and_escaped_examples():
    source = 'a<b 且 b>c；&lt;span style="color:red"&gt;示例&lt;/span&gt;；&lt;a&gt;'
    body = HtmlBuilder(FakeClient()).render_content(source, "")
    assert body == 'a&lt;b 且 b&gt;c；&lt;span style=&quot;color:red&quot;&gt;示例&lt;/span&gt;；&lt;a&gt;'


def test_html_embeds_images_as_data_uri():
    client = FakeClient()
    html = HtmlBuilder(client).build(sample_thread(), "all")
    assert "data:image/jpeg;base64," in html


def test_html_falls_back_to_link_when_image_fails():
    client = FakeClient(fail_urls={"https://image.nmb.best/image/abcdef.jpg"})
    html = HtmlBuilder(client).build(sample_thread(), "all")
    # 附件下载失败后保留原链接，正文图片仍可内嵌。
    assert "https://image.nmb.best/image/abcdef.jpg" in html
    assert "data:image/jpeg;base64," in html


def test_html_downloads_each_image_once():
    client = FakeClient()
    thread = sample_thread()
    thread.posts[1].img = "abcdef"  # 与主帖同一张图
    thread.posts[1].ext = ".jpg"
    HtmlBuilder(client).build(thread, "all")
    assert client.downloaded.count("https://image.nmb.best/image/abcdef.jpg") == 1


def test_html_scope_po_excludes_others():
    client = FakeClient()
    html = HtmlBuilder(client).build(sample_thread(), "po")
    assert "回复正文" not in html


# ---------- 图片处理模式 ----------


def test_html_image_mode_embed_is_the_default():
    client = FakeClient()
    html = HtmlBuilder(client).build(sample_thread(), "all")
    assert "data:image/jpeg;base64," in html
    assert client.downloaded


def test_html_image_mode_url_keeps_links_without_downloading():
    client = FakeClient()
    html = HtmlBuilder(client, image_mode="url").build(sample_thread(), "all")
    assert client.downloaded == []
    assert "https://image.nmb.best/image/abcdef.jpg" in html
    assert "data:image/jpeg;base64," not in html


def test_html_image_mode_drop_removes_images():
    client = FakeClient()
    html = HtmlBuilder(client, image_mode="drop").build(sample_thread(), "all")
    assert client.downloaded == []
    assert "data:image/jpeg;base64," not in html
    assert "image.nmb.best" not in html


def test_html_image_mode_unknown_value_falls_back_to_embed():
    html = HtmlBuilder(FakeClient(), image_mode="随便写的").build(sample_thread(), "all")
    assert "data:image/jpeg;base64," in html


def test_html_missing_images_summarized_in_one_line():
    # 下载失败时保留所有原链接，逐张记录的日志最多十条。
    messages: list[str] = []
    fail = {f"https://image.nmb.best/image/x{i}.jpg" for i in range(12)}
    client = FakeClient(fail_urls=fail)
    thread = sample_thread()
    thread.posts = [
        make_post(2000 + i, f"第 {i} 楼", img=f"x{i}", ext=".jpg") for i in range(12)
    ]
    html = HtmlBuilder(client, messages.append).build(thread, "all")

    per_image = [m for m in messages if m.startswith("图片下载失败，已保留链接")]
    assert len(per_image) == 10
    summary = [m for m in messages if m.startswith("一共 12 张图片没下到")]
    assert len(summary) == 1
    assert "前三张是" in summary[0]
    assert html.count("https://image.nmb.best/image/x") >= 12


# ---------- 正文字号 ----------


def test_html_font_size_defaults_to_the_modern_reader_css():
    """正文默认 14px，标题、楼层信息和打印正文各有独立字号。"""
    html = HtmlBuilder(FakeClient()).build(sample_thread(), "all")

    assert "h1 { font-size: 22px;" in html
    assert ".sub { color: var(--muted); font-size: 13px;" in html
    assert "font-size: 11px; color: var(--muted);" in html
    assert ".content { margin-top: 3px; font-size: 14px;" in html
    assert "line-height: 1.7; text-rendering: optimizeLegibility;" in html
    assert "body { background: #fff; font-size: 13px; line-height: 1.55;" in html


def test_html_font_size_scales_the_reader_type_hierarchy():
    """标题、楼层信息和打印字号随正文字号按比例缩放。"""
    html = HtmlBuilder(FakeClient(), font_size=20).build(sample_thread(), "all")

    assert ".content { margin-top: 3px; font-size: 20px;" in html
    assert "h1 { font-size: 31px;" in html  # round(20 * 22 / 14)
    assert ".sub { color: var(--muted); font-size: 19px;" in html  # round(20 * 13 / 14)
    assert "font-size: 16px; color: var(--muted);" in html  # round(20 * 11 / 14)
    assert "body { background: #fff; font-size: 19px; line-height: 1.55;" in html
    assert "font-size: 14px" not in html


def test_every_font_size_in_range_produces_a_full_sheet():
    for size in range(10, 29):
        html = HtmlBuilder(FakeClient(), font_size=size).build(sample_thread(), "all")
        assert f".content {{ margin-top: 3px; font-size: {size}px;" in html


def test_bad_font_size_falls_back_to_the_default():
    """无效字号回退到默认的 14px。"""
    for bad in (0, -5, "abc", None, ""):
        html = HtmlBuilder(FakeClient(), font_size=bad).build(sample_thread(), "all")
        assert ".content { margin-top: 3px; font-size: 14px;" in html


def test_create_exporter_passes_font_size_to_the_html_builder():
    exporter = create_exporter("html", FakeClient(), font_size=22)
    assert isinstance(exporter, HtmlBuilder)
    assert exporter.font_size == 22


def test_create_exporter_without_font_size_keeps_the_default():
    assert create_exporter("html", FakeClient()).font_size == 14


def test_pdf_builder_hands_the_font_size_to_its_html():
    """PDF 使用内部 HtmlBuilder 的正文字号。"""
    exporter = create_exporter("pdf", FakeClient(), font_size=18)
    assert exporter._html.font_size == 18


def test_create_exporter_passes_image_mode_to_html_and_pdf():
    assert create_exporter("html", FakeClient(), image_mode="url").image_mode == "url"
    assert create_exporter("html", FakeClient(), image_mode="drop").image_mode == "drop"
    assert create_exporter("pdf", FakeClient(), image_mode="url").image_mode == "url"
    assert create_exporter("html", FakeClient()).image_mode == "embed"


def test_create_exporter_txt_ignores_image_mode():
    exporter = create_exporter("txt", FakeClient(), image_mode="url")
    assert isinstance(exporter, TxtBuilder)
    assert not hasattr(exporter, "image_mode")


def test_html_include_hashes_filters_posts():
    client = FakeClient()
    html = HtmlBuilder(client).build(sample_thread(), "all", include_hashes=["other999"])
    assert "回复正文" in html
    assert "主帖正文" not in html
    assert "指定饼干" in html


def test_html_shows_scope_label():
    client = FakeClient()
    assert "全部发言" in HtmlBuilder(client).build(sample_thread(), "all")
    assert "仅 PO 发言" in HtmlBuilder(client).build(sample_thread(), "po")


def test_html_save_uses_template_and_sanitizes(out_dir):
    client = FakeClient()
    path = HtmlBuilder(client, filename_template="[{id}] {title}").save(
        sample_thread("标/题"), "all", out_dir
    )
    assert path.name == "[1001] 标_题.html"
    assert path.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")


def test_html_progress_receives_messages(out_dir):
    messages: list[str] = []
    HtmlBuilder(FakeClient(), progress=messages.append).save(sample_thread(), "all", out_dir)
    assert any("图片" in m for m in messages)
    assert any("保存" in m for m in messages)


# ---------- TXT 导出器 ----------


def test_txt_build_has_header_and_posts():
    client = FakeClient()
    text = TxtBuilder(client).build(sample_thread("我的标题"), "all")

    assert "串号 No.1001" in text
    assert "标题：我的标题" in text
    assert "PO 饼干：POCOOKIE" in text
    assert "导出范围：全部发言" in text
    assert "楼层数：2" in text
    assert "[PO]" in text
    assert "红名" in text
    assert "No.1002" in text
    assert "[图片] https://image.nmb.best/image/abcdef.jpg" in text


def test_txt_build_scope_and_hashes():
    client = FakeClient()
    assert "回复正文" not in TxtBuilder(client).build(sample_thread(), "po")

    text = TxtBuilder(client).build(sample_thread(), "all", include_hashes=["other999"])
    assert "回复正文" in text
    assert "主帖正文" not in text
    assert "指定饼干：other999" in text


def test_txt_strips_html_from_content():
    client = FakeClient()
    text = TxtBuilder(client).build(sample_thread(), "all")
    assert "<br>" not in text
    assert "<img" not in text


def test_txt_save_uses_template(out_dir):
    client = FakeClient()
    path = TxtBuilder(client, filename_template="串{id}").save(sample_thread("我的标题"), "all", out_dir)
    assert path.name == "串1001.txt"


def test_txt_save_creates_output_dir(out_dir):
    target = out_dir / "新的子目录"
    path = TxtBuilder(FakeClient()).save(sample_thread(), "all", target)
    assert path.parent == target and path.exists()


# ---------- 导出目录可写性预检 ----------


def test_ensure_writable_creates_missing_directory(out_dir):
    target = out_dir / "还没创建" / "更深一层"
    assert ensure_writable(target) == target
    assert target.is_dir()


def test_ensure_writable_reports_directory_creation_failure(tmp_path):
    from xdao.paths import OutputDirNotWritable

    target = tmp_path / "existing.txt"
    target.write_bytes(b"original")
    with pytest.raises(OutputDirNotWritable, match="缓存目录无法创建") as exc:
        ensure_writable(target, kind="缓存")
    assert str(target) in str(exc.value)
    assert target.read_bytes() == b"original"


def _block_probe_writes(monkeypatch, suffixes=(".tmp", ".txt")):
    real_open = Path.open
    attempts = []

    def guarded_open(self, mode="r", *args, **kwargs):
        if mode in ("x", "w") and "xdao-write-test" in self.name:
            attempts.append(self.suffix)
            if self.suffix in suffixes:
                raise PermissionError(13, "Permission denied", str(self))
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    return attempts


@pytest.mark.parametrize("operation", ["ensure", "probe", "fallback"])
def test_write_checks_preserve_existing_files(tmp_path, monkeypatch, operation):
    from xdao.paths import PROBE_ALT_NAME, PROBE_NAME, probe_writable

    original = {PROBE_NAME: b"temporary data\x00", PROBE_ALT_NAME: b"user notes\n"}
    for name, data in original.items():
        (tmp_path / name).write_bytes(data)
    if operation == "fallback":
        _block_probe_writes(monkeypatch, (".tmp",))

    if operation == "ensure":
        assert ensure_writable(tmp_path) == tmp_path
    else:
        assert probe_writable(tmp_path) == (True, "")
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == original


@pytest.mark.parametrize("subdir", [False, True])
def test_probe_does_not_remove_a_file_created_by_another_writer(tmp_path, monkeypatch, subdir):
    from xdao.paths import probe_writable

    real_open = Path.open
    existing = []

    def create_before_open(path, mode="r", *args, **kwargs):
        if mode in ("x", "w") and (path.parent != tmp_path) == subdir:
            path.write_bytes(b"other writer")
            existing.append(path)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", create_before_open)
    ok, why = probe_writable(tmp_path)
    assert not ok and why
    assert len(existing) == 2
    assert all(path.read_bytes() == b"other writer" for path in existing)


def test_probe_cleans_up_partial_writes_and_reports_error(tmp_path, monkeypatch):
    from xdao.paths import probe_writable

    real_open = Path.open

    def fail_on_write(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if mode == "x":
            write = handle.write

            def partial_write(data):
                write(data[:1])
                raise OSError(28, "Disk full")

            handle.write = partial_write
        return handle

    monkeypatch.setattr(Path, "open", fail_on_write)
    ok, why = probe_writable(tmp_path)
    assert not ok and "Disk full" in why
    assert not list(tmp_path.iterdir())


def test_ensure_writable_tolerates_a_failed_probe(out_dir, monkeypatch):
    """目录预检允许试写失败，实际保存时再判断目标文件能否写入。"""
    attempts = _block_probe_writes(monkeypatch)
    assert ensure_writable(out_dir) == out_dir
    assert attempts == [".tmp"]
    assert not list(out_dir.iterdir())


def test_probe_file_looks_like_a_normal_export(out_dir):
    """使用常规扩展名，避免隐藏文件名触发额外的写入限制。"""
    from xdao.exporters._shared import PROBE_NAME

    assert not PROBE_NAME.startswith(".")
    assert PROBE_NAME.endswith((".tmp", ".txt", ".log"))


def test_can_write_dir_probes_a_subdirectory(out_dir, monkeypatch):
    """缓存还要写入下级目录，因此需要同时检查子目录的创建权限。"""
    from xdao.exporters._shared import can_write_dir

    assert can_write_dir(out_dir) is True

    real_mkdir = Path.mkdir

    def fake_mkdir(self, *args, **kwargs):
        # 父目录允许写入，两种试写文件名对应的子目录都禁止创建。
        if ".d" in self.name and self.name.startswith("xdao-write-test."):
            raise PermissionError(13, "Permission denied", str(self))
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fake_mkdir)
    assert can_write_dir(out_dir) is False


def test_can_write_dir_leaves_no_litter(out_dir):
    from xdao.exporters._shared import can_write_dir

    assert can_write_dir(out_dir) is True
    assert list(out_dir.iterdir()) == []


# ---------- 写入重试与错误提示 ----------


def test_can_write_dir_retries_with_a_second_probe_name(out_dir, monkeypatch):
    """文件名可能单独受限，首次试写失败后换名重试。"""
    from xdao.exporters._shared import can_write_dir

    attempts = _block_probe_writes(monkeypatch, (".tmp",))
    assert can_write_dir(out_dir) is True
    assert attempts == [".tmp", ".txt", ".txt"]
    assert not list(out_dir.iterdir())


def test_probe_writable_reports_the_real_reason(out_dir, monkeypatch):
    """两次试写均失败时，保留两个文件名及系统错误消息。"""
    from xdao.exporters._shared import PROBE_ALT_NAME, PROBE_NAME, probe_writable

    _block_probe_writes(monkeypatch)

    ok, why = probe_writable(out_dir)
    assert ok is False
    assert "Permission denied" in why
    assert PROBE_NAME in why and PROBE_ALT_NAME in why


def test_probe_writable_answers_yes_without_a_reason(out_dir):
    from xdao.exporters._shared import probe_writable

    assert probe_writable(out_dir) == (True, "")
    assert list(out_dir.iterdir()) == []


# ---------- 备用导出目录 ----------


def test_choose_writable_dir_keeps_the_requested_directory(tmp_path):
    from xdao.exporters._shared import choose_writable_dir

    choice = choose_writable_dir(tmp_path)
    assert choice.path == tmp_path
    assert choice.notes == []
    assert choice.fallback is False


def test_choose_writable_dir_moves_to_localappdata_when_blocked(tmp_path, monkeypatch):
    """桌面目录受限时优先改用 %LOCALAPPDATA%，并提示原目录和实际保存位置。"""
    from xdao.exporters import _shared

    local = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("TEMP", str(tmp_path / "Temp"))
    blocked = tmp_path / "桌面" / "新建文件夹"

    choice = _shared.choose_writable_dir(blocked, probe=lambda path: path != blocked)

    assert choice.fallback is True
    assert choice.path.parent == local / "xdao-export"
    assert choice.path.name == "导出"
    text = "".join(choice.notes)
    assert str(blocked) in text and str(choice.path) in text
    assert "受控文件夹访问" in text


def test_choose_writable_dir_falls_back_to_temp_when_localappdata_blocked(tmp_path, monkeypatch):
    from xdao.exporters import _shared

    local = tmp_path / "LocalAppData"
    temp = tmp_path / "Temp"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("TEMP", str(temp))

    choice = _shared.choose_writable_dir(
        tmp_path / "blocked", probe=lambda path: str(path).startswith(str(temp))
    )

    assert choice.fallback is True
    assert choice.path == temp / "xdao-export"


def test_choose_writable_dir_never_overwrites_an_earlier_fallback(tmp_path, monkeypatch):
    """备用目录已存在时，新目录名追加序号，避免覆盖先前的导出文件。"""
    from xdao.exporters import _shared

    local = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    first = local / "xdao-export" / "导出"
    first.mkdir(parents=True)

    choice = _shared.choose_writable_dir(
        tmp_path / "blocked", probe=lambda path: path != tmp_path / "blocked"
    )

    assert choice.path.name == "导出-2"


def test_choose_writable_dir_pinned_keeps_the_directory_but_explains(tmp_path):
    """禁用自动切换时，保留指定路径并提示写入失败的原因。"""
    from xdao.exporters._shared import choose_writable_dir

    blocked = tmp_path / "被拦的目录"
    choice = choose_writable_dir(blocked, allow_fallback=False, probe=lambda path: False)

    assert choice.path == blocked
    assert choice.fallback is False
    assert "写不进去" in "".join(choice.notes)


def test_choose_writable_dir_reports_when_everything_fails(tmp_path, monkeypatch):
    """所有候选目录均未通过预检时，提示仍会尝试写入原目录。"""
    from xdao.exporters import _shared

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setenv("TEMP", str(tmp_path / "Temp"))
    blocked = tmp_path / "blocked"

    choice = _shared.choose_writable_dir(blocked, probe=lambda path: False)

    assert choice.path == blocked
    assert choice.fallback is False
    assert "也不行" in "".join(choice.notes)
    assert "仍然写在你选的目录里" in "".join(choice.notes)


def test_choose_writable_dir_pairs_each_failure_with_the_probed_path(tmp_path, monkeypatch):
    from xdao import paths

    target = tmp_path / "原目录"
    first = tmp_path / "备用"
    first.mkdir()
    second = tmp_path / "临时"
    reasons = {target: "无权限", tmp_path / "备用-2": "空间不足", second: "只读"}

    monkeypatch.setattr(paths, "fallback_dirs", lambda: [first, second])
    monkeypatch.setattr(paths, "probe_writable", lambda path: (False, reasons[path]))
    choice = paths.choose_writable_dir(target)
    assert choice.path == target and not choice.fallback
    text = "".join(choice.notes)
    assert f"{target} 写不进去（无权限）" in text
    assert f"{tmp_path / '备用-2'}（空间不足）" in text
    assert f"{second}（只读）" in text


def test_choose_writable_dir_with_no_fallbacks_keeps_the_requested_path(tmp_path, monkeypatch):
    from xdao import paths

    monkeypatch.setattr(paths, "fallback_dirs", lambda: [])
    monkeypatch.setattr(paths, "probe_writable", lambda path: (False, "无权限"))
    choice = paths.choose_writable_dir(tmp_path)
    assert choice.path == tmp_path and not choice.fallback
    text = "".join(choice.notes)
    assert str(tmp_path) in text and "无权限" in text and "仍然写在你选的目录里" in text


def test_choose_writable_dir_puts_the_real_reason_in_the_note(tmp_path, monkeypatch):
    """目录选择提示保留系统返回的错误消息。"""
    from xdao.exporters import _shared

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setenv("TEMP", str(tmp_path / "Temp"))
    _block_probe_writes(monkeypatch)

    choice = _shared.choose_writable_dir(tmp_path / "导出")

    assert choice.path == tmp_path / "导出"
    assert choice.fallback is False
    text = "".join(choice.notes)
    assert "Permission denied" in text
    assert "连备用位置" in text


def test_fallback_dirs_stay_inside_appdata_and_temp(tmp_path, monkeypatch):
    """备用目录依次选自 %LOCALAPPDATA% 和 %TEMP%。"""
    from xdao.exporters._shared import fallback_dirs

    local = tmp_path / "LocalAppData"
    temp = tmp_path / "Temp"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("TEMP", str(temp))

    dirs = fallback_dirs()
    assert dirs[0].parent == local / "xdao-export"
    assert dirs[1] == temp / "xdao-export"


def test_choose_writable_dir_creates_nothing_while_probing(tmp_path):
    """预检可以创建目标目录，结束后只清理试写文件和测试子目录。"""
    from xdao.exporters._shared import choose_writable_dir

    target = tmp_path / "新目录"
    choice = choose_writable_dir(target)
    assert choice.path == target
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("key", ["html", "txt", "markdown", "epub"])
def test_save_creates_missing_directory_and_writes(out_dir, key):
    from xdao.exporters._shared import PROBE_NAME

    target = out_dir / "临时子目录"
    exporter = create_exporter(key, FakeClient())
    path = exporter.save(sample_thread(), "all", target)
    assert path.exists() and path.stat().st_size > 0
    assert ensure_writable(target) == target
    assert not (target / PROBE_NAME).exists()


def test_txt_save_without_template_uses_title(out_dir):
    path = TxtBuilder(FakeClient()).save(sample_thread("我的标题"), "all", out_dir)
    assert path.name == "我的标题.txt"


# ---------- 导出器注册表 ----------


def test_registry_lists_all_formats():
    assert set(EXPORTERS) == {"html", "pdf", "txt", "markdown", "epub"}
    for label, suffix, cls in EXPORTERS.values():
        assert label and suffix.startswith(".") and isinstance(cls, type)
    assert EXPORTERS["pdf"][1] == ".pdf"


def test_create_exporter_returns_right_class_and_falls_back():
    client = FakeClient()
    assert isinstance(create_exporter("txt", client), TxtBuilder)
    assert isinstance(create_exporter("html", client), HtmlBuilder)
    assert isinstance(create_exporter("不存在的格式", client), HtmlBuilder)


def test_create_exporter_keeps_the_pdf_only_arguments():
    """同时传入通用选项和 PDF 专用选项时，核对 PdfBuilder 实际收到的参数。"""
    from xdao.pdf_opts import PdfOptions

    options = PdfOptions(paper="a3", margin="none")
    exporter = create_exporter(
        "pdf",
        FakeClient(),
        filename_template="[{id}] {title}",
        image_mode="embed",
        browser_path="C:/假的浏览器.exe",
        pdf_timeout=123,
        fallback_html=False,
        pdf_options=options,
    )

    assert isinstance(exporter, PdfBuilder)
    assert exporter.browser_path == "C:/假的浏览器.exe"
    assert exporter.timeout == 123
    assert exporter.fallback_html is False
    assert exporter.pdf_options is options
    assert exporter.filename_template == "[{id}] {title}"


@pytest.mark.parametrize("key", ["html", "txt", "markdown", "epub"])
def test_create_exporter_accepts_template_and_saves(out_dir, key):
    """按文件名模板写出非空文件。PDF 依赖浏览器，单独测试。"""
    client = FakeClient()
    exporter = create_exporter(key, client, filename_template="[{id}] {title}")
    thread = sample_thread("模板测试")
    path = exporter.save(thread, "all", out_dir)

    assert re.match(r"\[1001\] 模板测试\.(html|txt|md|epub)$", path.name), path.name
    assert path.stat().st_size > 0


@pytest.mark.parametrize("key", ["html", "txt", "markdown", "epub"])
def test_create_exporter_accepts_include_hashes(out_dir, key):
    client = FakeClient()
    exporter = create_exporter(key, client)
    thread = sample_thread_with_po_reply()
    path = exporter.save(thread, "all", out_dir, include_hashes=["other999"])

    assert path.exists()
    if key in ("txt", "markdown"):
        text = path.read_text(encoding="utf-8")
        assert "回复正文" in text
        assert "主帖正文" not in text


# ---------- 导出器基类 ----------


def test_every_exporter_takes_the_same_construction_signature():
    """各导出器接受相同的通用参数，未识别的关键字参数保留在 options 中。"""
    from xdao.exporters import EpubBuilder, MarkdownBuilder

    client = FakeClient()
    builders = (HtmlBuilder, TxtBuilder, MarkdownBuilder, EpubBuilder, PdfBuilder)
    for cls in builders:
        exporter = cls(client, progress=None, filename_template=None, 没听说过的参数=1)
        assert exporter.options["没听说过的参数"] == 1


def test_registry_display_and_suffix_come_from_the_class():
    """注册表的格式键、显示名和扩展名与导出器类属性一致。"""
    for key, (label, suffix, cls) in EXPORTERS.items():
        assert (cls.key, cls.display, cls.suffix) == (key, label, suffix)


def test_save_uses_the_class_suffix(out_dir):
    from xdao.exporters import MarkdownBuilder

    path = MarkdownBuilder(FakeClient()).save(sample_thread(), "all", out_dir)
    assert path.suffix == MarkdownBuilder.suffix
    assert path.exists()


def test_base_class_covers_every_registered_exporter():
    from xdao.exporters import Exporter

    for _, (_, _, cls) in EXPORTERS.items():
        assert issubclass(cls, Exporter)
        assert cls is not Exporter


# ---------- 图片下载进度与取消操作 ----------


def test_preload_reports_progress_for_many_images(out_dir):
    """批量下载图片时报告总数和已完成数量，进度保持单调不减。"""
    images = {f"img{i}": SAMPLE_JPEG for i in range(12)}
    client = FakeClient(images=images)
    posts = [make_post(7000 + i, f"第 {i} 楼", img=f"img{i}", ext=".jpg") for i in range(12)]
    thread = ThreadData(thread_id=7001, title="测试串", po_hash="", posts=posts)
    messages: list[str] = []
    builder = HtmlBuilder(client, messages.append)

    builder._preload_images(thread, posts)

    assert messages[0] == "正在下载 12 张图片…"
    progress = [m for m in messages if m.startswith("正在下载图片：")]
    assert progress, "至少要报一次进度"
    assert progress[-1] == "正在下载图片：12/12"
    numbers = [int(m.rsplit("：", 1)[1].split("/")[0]) for m in progress]
    assert numbers == sorted(numbers)


def test_html_preload_respects_cache_capacity_and_deduplicates_urls():
    client = FakeClient(images={"a": SAMPLE_JPEG, "b": SAMPLE_JPEG})
    posts = [make_post(7000 + i, "图片", img=name, ext=".jpg") for i, name in enumerate("aab")]
    thread = ThreadData(thread_id=7000, title="测试串", po_hash="", posts=posts)
    builder = HtmlBuilder(client)
    builder.MAX_CACHE_ENTRIES = 1
    builder._preload_images(thread, posts)
    assert len(client.downloaded) == 1
    builder.build(thread, "all")
    assert len(client.downloaded) == 2
    assert len(builder._image_cache) == 1


def test_download_images_accepts_any_iterable_and_keeps_every_url():
    """统计总数时需保留生成器中的全部地址，供后续下载。"""
    from xdao.exporters._shared import download_images

    fetched: list[str] = []
    messages: list[str] = []
    urls = (name for name in ["a.jpg", "b.jpg", "c.jpg"])

    download_images(urls, fetched.append, messages.append)

    assert fetched == ["a.jpg", "b.jpg", "c.jpg"]
    assert messages[0] == "正在下载 3 张图片…"
    assert messages[-1] == "正在下载图片：3/3"


def test_preload_does_nothing_when_images_are_not_embedded(out_dir):
    client = FakeClient(images={"abc": SAMPLE_JPEG})
    posts = [make_post(7001, "带图", img="abc", ext=".jpg")]
    thread = ThreadData(thread_id=7001, title="测试串", po_hash="", posts=posts)
    messages: list[str] = []
    builder = HtmlBuilder(client, messages.append, image_mode="url")

    builder._preload_images(thread, posts)

    assert client.downloaded == []
    assert messages == []


def test_save_refuses_to_write_after_cancel(out_dir):
    import threading

    from xdao.cancel import ExportCancelled

    client = FakeClient(images={"abc": SAMPLE_JPEG})
    thread = sample_thread()
    stop = threading.Event()
    stop.set()
    builder = TxtBuilder(client, stop=stop)

    with pytest.raises(ExportCancelled):
        builder.save(thread, "all", out_dir)

    assert list(out_dir.glob("*.txt")) == []


def test_create_exporter_hands_the_stop_flag_to_the_builder():
    """调用方和导出器共享同一个取消事件。"""
    import threading

    stop = threading.Event()
    exporter = create_exporter("txt", FakeClient(), stop=stop)

    assert exporter.stop is stop


# ---------- 跳过已有文件 ----------


def test_save_skips_an_output_that_already_exists(out_dir):
    """跳过非空文件时保留原修改时间。"""
    thread = sample_thread("断点续跑")
    first = TxtBuilder(FakeClient()).save(thread, "all", out_dir)
    before = first.stat().st_mtime_ns

    again = TxtBuilder(FakeClient(), skip_existing=True)
    result = again.save(thread, "all", out_dir)

    assert result == first
    assert again.last_skipped is True
    assert first.stat().st_mtime_ns == before


def test_save_rebuilds_when_the_switch_is_off(out_dir):
    thread = sample_thread("照旧重导")
    first = TxtBuilder(FakeClient()).save(thread, "all", out_dir)
    before = first.stat().st_mtime_ns

    again = TxtBuilder(FakeClient())
    result = again.save(thread, "all", out_dir)

    assert result == first
    assert again.last_skipped is False
    assert first.stat().st_mtime_ns >= before


def test_save_does_not_skip_an_empty_file(out_dir):
    """启用跳过已有文件后，仍需重建零字节文件。"""
    thread = sample_thread("空文件重做")
    first = TxtBuilder(FakeClient()).save(thread, "all", out_dir)
    first.write_bytes(b"")

    again = TxtBuilder(FakeClient(), skip_existing=True)
    again.save(thread, "all", out_dir)

    assert again.last_skipped is False
    assert first.stat().st_size > 0


def test_html_pdf_and_epub_all_honour_skip_existing(out_dir):
    """自定义保存流程的导出器也遵循 skip_existing 设置。"""
    thread = sample_thread("三种格式")
    for key in ("html", "pdf", "epub"):
        exporter = create_exporter(key, FakeClient(), skip_existing=True)
        path = exporter.target_path(thread, out_dir)
        path.write_bytes(b"already here")

        result = exporter.save(thread, "all", out_dir)

        assert result == path, key
        assert exporter.last_skipped is True, key
        assert path.read_bytes() == b"already here", key


@pytest.mark.parametrize("key", ["txt", "html", "markdown", "epub", "pdf"])
def test_skip_existing_only_applies_to_current_document(key, tmp_path):
    from xdao.export_report import take_missing_images

    exporter = create_exporter(key, FakeClient(), skip_existing=True, browser_path="C:/不存在.exe")
    thread = sample_thread("第一份")
    path = exporter.target_path(thread, tmp_path)
    path.write_bytes(b"old")
    if key != "txt":
        getattr(exporter, "_html", exporter).missing_images.append("https://cdn.example/old.jpg")
    assert exporter.save(thread, output_dir=tmp_path) == path and exporter.last_skipped
    assert take_missing_images(exporter) == ()
    new = exporter.save(sample_thread("第二份"), output_dir=tmp_path)
    assert new.is_file() and new != path and not exporter.last_skipped
    if exporter.supports_merge:
        threads = [thread, thread]
        combined = exporter.merged_path(threads, tmp_path)
        combined.write_bytes(b"old")
        assert exporter.save_many(threads, output_dir=tmp_path) == combined and exporter.last_skipped
        combined.unlink()
        assert exporter.save_many(threads, output_dir=tmp_path).is_file() and not exporter.last_skipped


@pytest.mark.parametrize("merged", [False, True])
def test_a_directory_is_not_an_existing_document(merged, tmp_path):
    exporter = TxtBuilder(FakeClient(), skip_existing=True)
    thread = sample_thread()
    threads = [thread, thread]
    path = exporter.merged_path(threads, tmp_path) if merged else exporter.target_path(thread, tmp_path)
    path.mkdir()
    with pytest.raises(OSError):
        if merged:
            exporter.save_many(threads, output_dir=tmp_path)
        else:
            exporter.save(thread, output_dir=tmp_path)
    assert path.is_dir() and not exporter.last_skipped


def test_create_exporter_hands_the_skip_switch_to_the_builder():
    assert create_exporter("html", FakeClient(), skip_existing=True).skip_existing is True
    assert create_exporter("html", FakeClient()).skip_existing is False

# ---------- 同名图片目录 ----------


def test_html_folder_mode_writes_images_next_to_the_file(out_dir):
    client = FakeClient()
    builder = HtmlBuilder(client, image_mode="folder")
    path = builder.save(sample_thread("图片存目录"), "all", out_dir)

    folder = path.with_name(path.stem + ".files")
    assert folder.is_dir()
    files = sorted(item.name for item in folder.iterdir())
    assert files, "同名目录里应该至少有一张图"
    assert all(item.is_file() for item in folder.iterdir())

    html = path.read_text(encoding="utf-8")
    assert "data:image/" not in html
    folder_uri = urllib.parse.quote(folder.name)
    assert f'src="{folder_uri}/' in html  # 相对地址中的空格和中文需进行 URL 编码。


def test_html_folder_mode_keeps_the_file_name_of_the_image(out_dir):
    """本地图片名保留源地址中的文件名主体。"""
    client = FakeClient()
    path = HtmlBuilder(client, image_mode="folder").save(sample_thread(), "all", out_dir)
    folder = path.with_name(path.stem + ".files")
    names = [item.name for item in folder.iterdir()]
    assert any(name.startswith("abcdef") for name in names), names


def test_html_folder_mode_keeps_the_link_when_the_download_fails(out_dir):
    client = FakeClient(fail_urls={"https://image.nmb.best/image/abcdef.jpg"})
    path = HtmlBuilder(client, image_mode="folder").save(sample_thread(), "all", out_dir)
    html = path.read_text(encoding="utf-8")
    assert "https://image.nmb.best/image/abcdef.jpg" in html


def test_html_folder_mode_falls_back_to_embed_without_a_target_path():
    """内存渲染没有输出目录，图片改用内嵌方式。"""
    html = HtmlBuilder(FakeClient(), image_mode="folder").build(sample_thread(), "all")
    assert "data:image/jpeg;base64," in html


def test_pdf_keeps_the_folder_setting_but_renders_embedded():
    exporter = create_exporter("pdf", FakeClient(), image_mode="folder")
    assert exporter.image_mode == "folder"
    html = exporter._html.build(sample_thread(), "all")
    assert "data:image/jpeg;base64," in html


def test_folder_mode_still_downloads_the_images_once():
    client = FakeClient()
    thread = sample_thread()
    thread.posts[1].img = "abcdef"
    thread.posts[1].ext = ".jpg"
    HtmlBuilder(client, image_mode="folder").build(thread, "all")
    assert client.downloaded.count("https://image.nmb.best/image/abcdef.jpg") == 1


def _folder_images(document: Path) -> list[Path]:
    """按正文中的引用顺序解析本地图片路径。"""
    text = document.read_text(encoding="utf-8")
    pattern = r'<img class="post-img" src="([^"]+)"' if document.suffix == ".html" else r"!\[图片\]\(([^)]+)\)"
    return [document.parent / urllib.parse.unquote(src) for src in re.findall(pattern, text)]


@pytest.mark.parametrize("key", ["html", "markdown"])
def test_folder_batch_keeps_each_document_portable(key, tmp_path):
    exporter = create_exporter(key, FakeClient(), image_mode="folder")
    for title in ("第一 份", "第二 份"):
        doc = exporter.save(sample_thread(title), output_dir=tmp_path)
        images = _folder_images(doc)
        assert len(images) == 2
        assert all(
            image.parent.resolve() == doc.with_suffix(".files").resolve()
            for image in images
        )
        assert [image.read_bytes() for image in images] == [SAMPLE_JPEG, SAMPLE_JPEG]
    assert exporter._images._data == {}


@pytest.mark.parametrize("key", ["html", "markdown"])
def test_folder_keeps_distinct_images_on_case_insensitive_disks(key, tmp_path):
    urls = ["https://cdn.example/a/Photo.jpg", "https://cdn.example/b/photo.jpg", "https://cdn.example/b/photo.jpg?v=2"]
    payloads = [SAMPLE_JPEG + bytes([i]) for i in range(len(urls))]
    client = FakeClient(images=dict(zip(urls, payloads, strict=True)))
    post = make_post(1, "".join(f'<img src="{url}">' for url in urls))
    doc = create_exporter(key, client, image_mode="folder").save(ThreadData(1, "图册", "", [post]), output_dir=tmp_path)
    images = _folder_images(doc)
    assert len({image.name.casefold() for image in images}) == 3
    assert [image.read_bytes() for image in images] == payloads
    reversed_post = make_post(1, "".join(f'<img src="{url}">' for url in reversed(urls)))
    refreshed = create_exporter(key, client, image_mode="folder").save(
        ThreadData(1, "图册", "", [reversed_post]), output_dir=tmp_path
    )
    assert _folder_images(refreshed) == images[::-1]
    assert len(list(images[0].parent.iterdir())) == 3


@pytest.mark.parametrize("key", ["html", "markdown"])
def test_folder_retries_missing_image_only_in_next_document(key, tmp_path):
    from xdao.export_report import take_missing_images

    url = "https://cdn.example/shared.jpg"
    client = FakeClient(fail_urls={url})
    exporter = create_exporter(key, client, image_mode="folder")
    thread = ThreadData(1, "断线", "", [make_post(1, f'<img src="{url}">' * 2)])
    first = exporter.save(thread, output_dir=tmp_path)
    assert first.read_text(encoding="utf-8").count(url) == 2
    assert take_missing_images(exporter) == (url,)
    client.fail_urls.clear()
    thread.title = "恢复"
    second = exporter.save(thread, output_dir=tmp_path)
    assert client.downloaded == [url, url]
    assert take_missing_images(exporter) == ()
    assert [image.read_bytes() for image in _folder_images(second)] == [SAMPLE_JPEG, SAMPLE_JPEG]


@pytest.mark.parametrize("key", ["html", "markdown"])
def test_folder_merge_shares_images_within_one_output_only(key, tmp_path):
    client = FakeClient()
    exporter = create_exporter(key, client, image_mode="folder")
    first, second = sample_thread("甲"), sample_thread("乙")
    second.thread_id = 2001
    exporter.save(first, output_dir=tmp_path)
    client.downloaded.clear()
    merged = exporter.save_many([first, second], output_dir=tmp_path)
    images = _folder_images(merged)
    assert len(images) == 4 and images[:2] == images[2:]
    assert set(images) == set(merged.with_suffix(".files").glob("*.jpg"))
    assert len(client.downloaded) == 2


def test_folder_reuses_identical_image_across_formats(tmp_path):
    url = "https://cdn.example/1/pic.jpg"
    thread = ThreadData(1, "同名", "", [make_post(1, f'<img src="{url}">')])
    html = create_exporter("html", FakeClient(images={url: SAMPLE_JPEG}), image_mode="folder")
    markdown = create_exporter(
        "markdown", FakeClient(images={url: SAMPLE_JPEG}), image_mode="folder"
    )

    html_doc = html.save(thread, output_dir=tmp_path)
    markdown_doc = markdown.save(thread, output_dir=tmp_path)
    html_image, = _folder_images(html_doc)
    markdown_image, = _folder_images(markdown_doc)

    assert markdown_image == html_image
    assert markdown_image.read_bytes() == SAMPLE_JPEG
    assert len(list(markdown_image.parent.iterdir())) == 1


@pytest.mark.parametrize("key", ["html", "markdown"])
def test_folder_refresh_reuses_identical_files_but_keeps_changed_image_content(key, tmp_path):
    url = "https://cdn.example/Photo.jpg"
    client = FakeClient(images={url: SAMPLE_JPEG})
    exporter = create_exporter(key, client, image_mode="folder")
    thread = ThreadData(1, "监控更新", "", [make_post(1, f'<img src="{url}">')])

    first_doc = exporter.save(thread, output_dir=tmp_path)
    first_image, = _folder_images(first_doc)
    second_doc = exporter.save(thread, output_dir=tmp_path)
    assert _folder_images(second_doc) == [first_image]
    assert len(list(first_image.parent.iterdir())) == 1

    client.images[url] = SAMPLE_JPEG + b"changed"
    updated_doc = exporter.save(thread, output_dir=tmp_path)
    updated_image, = _folder_images(updated_doc)
    assert updated_image != first_image
    assert updated_image.read_bytes() == SAMPLE_JPEG + b"changed"
    assert first_image.read_bytes() == SAMPLE_JPEG
    for _ in range(3):
        assert _folder_images(exporter.save(thread, output_dir=tmp_path)) == [updated_image]
    assert len(list(first_image.parent.iterdir())) == 2


def test_folder_preserves_different_images_with_the_same_name_across_formats(tmp_path):
    """同名 HTML 和 Markdown 共用目录时，内容不同的图片必须各自保留。"""
    def export(key, url, data):
        thread = ThreadData(1, "同名", "", [make_post(1, f'<img src="{url}">')])
        client = FakeClient(images={url: data})
        doc = create_exporter(key, client, image_mode="folder").save(thread, output_dir=tmp_path)
        image, = _folder_images(doc)
        return image

    first = export("html", "https://cdn.example/1/pic.jpg", SAMPLE_JPEG)
    second = export("markdown", "https://cdn.example/2/pic.jpg", SAMPLE_JPEG + b"2")
    assert first.read_bytes() == SAMPLE_JPEG
    assert second.read_bytes() == SAMPLE_JPEG + b"2"
    assert first != second
    assert export("html", "https://cdn.example/3/PIC.jpg", SAMPLE_JPEG + b"2") == second
    assert len(list(first.parent.iterdir())) == 2


def test_folder_refresh_handles_numbered_originals_gaps_and_changed_order(tmp_path):
    folder = tmp_path / "图册.files"
    folder.mkdir()
    (folder / "pic-7.jpg").write_bytes(SAMPLE_JPEG + b"a")
    (folder / "pic-7-9.jpg").write_bytes(SAMPLE_JPEG + b"b")
    urls = ["https://cdn.example/pic.jpg", "https://cdn.example/pic-7.jpg"]
    client = FakeClient(images={urls[0]: SAMPLE_JPEG + b"a", urls[1]: SAMPLE_JPEG + b"b"})
    for order in (urls, urls[::-1]):
        post = make_post(1, "".join(f'<img src="{url}">' for url in order))
        doc = create_exporter("html", client, image_mode="folder").save(
            ThreadData(1, "图册", "", [post]), output_dir=tmp_path
        )
        assert [image.read_bytes() for image in _folder_images(doc)] == [client.images[u] for u in order]
        assert len(list(folder.iterdir())) == 2


def test_folder_refresh_with_unnamed_images_does_not_depend_on_directory_size(tmp_path):
    from xdao.exporters._shared import ImageFolderWriter

    writer = ImageFolderWriter(lambda _: None)
    client = FakeClient()
    url = "https://cdn.example/?id=123"
    writer.prepare(tmp_path / "图册.html")
    first = writer.write(client, url)
    writer.finish()
    assert first
    writer.prepare(tmp_path / "图册.md")
    assert writer.write(client, url) == first
    assert len(list((tmp_path / "图册.files").iterdir())) == 1


def test_folder_write_failure_removes_only_the_partial_image(tmp_path, monkeypatch):
    from xdao.exporters._shared import ImageFolderWriter

    writer = ImageFolderWriter(lambda _: None)
    url = "https://cdn.example/test.jpg"
    folder = tmp_path / "图册.files"
    folder.mkdir()
    old = folder / "test.jpg"
    old.write_bytes(b"existing")
    writer.prepare(tmp_path / "图册.html")
    original_open = Path.open

    class BrokenFile:
        def __enter__(self):
            return self

        def write(self, data):
            self.handle.write(data[:3])
            raise OSError("disk full")

        def __exit__(self, *exc):
            self.handle.close()

    def patched_open(path, mode="r", *args, **kwargs):
        handle = original_open(path, mode, *args, **kwargs)
        if mode == "xb":
            broken = BrokenFile()
            broken.handle = handle
            return broken
        return handle

    monkeypatch.setattr(Path, "open", patched_open)
    assert not writer.write(FakeClient(), url)
    assert writer.missing == [url]
    assert old.read_bytes() == b"existing"
    assert list(folder.iterdir()) == [old]


# ---------- 合并导出 ----------


def _two_threads():
    first = ThreadData(
        thread_id=8001,
        title="第一个串的标题",
        po_hash="POcookie",
        posts=[make_post(1, "第一串正文", user_hash="POcookie", is_po=True)],
    )
    second = ThreadData(
        thread_id=8002,
        title="第二个串的标题",
        po_hash="POcookie2",
        posts=[make_post(2, "第二串正文", user_hash="Cookie2")],
    )
    return first, second


def test_txt_merge_writes_one_file_with_every_thread(tmp_path: Path) -> None:
    first, second = _two_threads()
    exporter = TxtBuilder(FakeClient())

    path = exporter.save_many([first, second], "all", tmp_path)

    assert path.suffix == ".txt"
    assert "等 2 个串" in path.name
    assert [item.name for item in tmp_path.glob("*.txt")] == [path.name]
    content = path.read_text(encoding="utf-8")
    assert "No.8001" in content and "No.8002" in content
    assert "第一串正文" in content and "第二串正文" in content


def test_markdown_merge_separates_the_threads(tmp_path: Path) -> None:
    first, second = _two_threads()
    exporter = MarkdownBuilder(FakeClient())

    path = exporter.save_many([first, second], "all", tmp_path)
    content = path.read_text(encoding="utf-8")

    assert path.suffix == ".md"
    assert content.count("# ") >= 2
    assert "\n\n---\n\n" in content
    assert "No.8001" in content and "No.8002" in content


def test_html_merge_puts_each_thread_in_its_own_section() -> None:
    first, second = _two_threads()
    builder = HtmlBuilder(FakeClient())

    document = builder.build_many([first, second], "all")

    assert document.count('<section class="thread"') == 2
    assert "第一个串的标题" in document and "第二个串的标题" in document
    assert "共 2 个串" in document
    assert "等 2 个串" in document


def test_html_merge_keeps_the_style_block_identical_to_single_export() -> None:
    """单串和合并导出使用相同的 CSS。"""
    first, _second = _two_threads()
    builder = HtmlBuilder(FakeClient())

    single = builder.build(first, "all")
    merged = builder.build_many([first], "all")

    assert _style_block(14) in single
    assert _style_block(14) in merged
    assert single.split("<style>")[1].split("</style>")[0] == merged.split("<style>")[1].split("</style>")[0]
    assert f'href="#t{first.thread_id}"' in merged
    assert f'id="t{first.thread_id}"' in merged
    for document in (single, merged):
        assert ':root[data-theme]' in document and '@media print' in document
        assert 'prefers-reduced-motion' in document
        assert 'scope.querySelectorAll("article.post")' in document
        assert 'ArrowLeft' in document and 'ArrowRight' in document


def test_html_merge_reports_missing_images_only_once() -> None:
    """合并导出最多记录十条缺图明细，并对整份文档汇总一次。"""
    posts = [make_post(index, f"第 {index} 楼", img=f"img{index}", ext=".jpg") for index in range(1, 13)]
    thread = ThreadData(thread_id=8003, title="缺图串", po_hash="p", posts=posts)
    urls = {f"https://image.nmb.best/image/img{index}.jpg" for index in range(1, 13)}
    messages: list[str] = []

    HtmlBuilder(FakeClient(fail_urls=urls), progress=messages.append).build_many([thread], "all")

    assert sum("没下到" in message for message in messages) == 1
    assert sum("图片下载失败" in message for message in messages) == 10


def test_pdf_merge_renders_the_merged_html_once(tmp_path: Path) -> None:
    first, second = _two_threads()
    builder = PdfBuilder(FakeClient())
    seen: list[str] = []

    def fake_render(html, output_dir, target, html_writer=None) -> Path:
        # 从暂存文件核对合并结果，确保渲染器使用流式写入接口。
        assert html is None and html_writer is not None
        staged = target.with_suffix('.staged.html')
        html_writer(staged)
        seen.append(staged.read_text(encoding='utf-8'))
        target.write_bytes(b"%PDF-1.4 fake")
        return target

    builder.render_pdf = fake_render  # type: ignore[method-assign]
    path = builder.save_many([first, second], "all", tmp_path)

    assert len(seen) == 1
    assert '<section class="thread"' in seen[0]
    assert path.suffix == ".pdf"
    assert path.read_bytes().startswith(b"%PDF")


def test_merge_is_opt_in_and_single_export_is_unchanged(tmp_path: Path) -> None:
    first, second = _two_threads()
    exporter = TxtBuilder(FakeClient())

    exporter.save(first, "all", tmp_path)
    exporter.save(second, "all", tmp_path)

    assert len(list(tmp_path.glob("*.txt"))) == 2
    assert exporter.supports_merge is True


def test_merge_respects_skip_existing(tmp_path: Path) -> None:
    first, second = _two_threads()
    exporter = TxtBuilder(FakeClient(), skip_existing=True)
    path = exporter.save_many([first, second], "all", tmp_path)
    path.write_text("已经导出过", encoding="utf-8")

    exporter.last_skipped = False
    again = exporter.save_many([first, second], "all", tmp_path)

    assert again == path
    assert exporter.last_skipped is True
    assert path.read_text(encoding="utf-8") == "已经导出过"


def test_epub_does_not_support_merge() -> None:
    from xdao.exporters import create_exporter

    assert create_exporter("epub", FakeClient()).supports_merge is False



# ---------- 流式写入 ----------


@pytest.mark.parametrize("key,site", [("html", "xdao"), ("markdown", "bog")])
@pytest.mark.parametrize("merged", [False, True])
def test_embed_retries_and_refreshes_between_documents(key, site, merged, tmp_path):
    from xdao.export_report import take_missing_images

    url = "https://cdn.example/shared.jpg"
    client = FakeClient(fail_urls={url})
    exporter = create_exporter(key, client, image_mode="embed")
    threads = [
        ThreadData(i, f"图{i}", "", [make_post(i, f'<img src="{url}">' * 2)], site=site)
        for i in (1, 2)
    ]

    def save():
        if merged:
            return exporter.save_many(threads, output_dir=tmp_path).read_bytes()
        return exporter.save(threads[0], output_dir=tmp_path).read_bytes()

    for _ in range(2):
        assert url.encode() in save()
        assert take_missing_images(exporter) == (url,)
    client.fail_urls.clear()
    for data in (SAMPLE_JPEG, SAMPLE_JPEG + b"new"):
        client.images[url] = data
        assert save().count(base64.b64encode(data)) == (4 if merged else 2)
        assert take_missing_images(exporter) == ()
    assert client.downloaded == [url] * 4
    assert not (exporter._image_cache if key == "html" else exporter._embedded)


def test_html_stream_releases_written_images_and_preserves_shared_ones(tmp_path, monkeypatch):
    from xdao.exporters._shared import IMAGE_WORKERS

    client = FakeClient()
    builder = HtmlBuilder(client)
    posts = [make_post(i, f'<img src="https://cdn.example/{i}.jpg">') for i in range(30)]
    first = ThreadData(1, "第一串", "", posts)
    second = ThreadData(2, "第二串", "", [posts[0]])
    original = builder._article_html
    sizes = []

    def observe(*args, **kwargs):
        sizes.append(len(builder._image_cache))
        return original(*args, **kwargs)

    monkeypatch.setattr(builder, "_article_html", observe)
    path = builder.save_many([first, second], output_dir=tmp_path)
    assert max(sizes) <= IMAGE_WORKERS + 1
    assert not builder._image_cache
    assert len(client.downloaded) == 30
    assert path.read_bytes() == HtmlBuilder(FakeClient()).build_many([first, second]).encode()


def test_html_stream_releases_images_on_cancel(tmp_path, monkeypatch):
    builder = HtmlBuilder(FakeClient())

    def cancel(*args, **kwargs):
        assert builder._image_cache
        raise ExportCancelled()

    monkeypatch.setattr(builder, "_article_html", cancel)
    with pytest.raises(ExportCancelled):
        builder.save(sample_thread(), output_dir=tmp_path)
    assert not builder._image_cache
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("key,site", [("html", "xdao"), ("markdown", "bog")])
def test_embed_memory_build_starts_a_fresh_missing_report(key, site):
    url = "https://cdn.example/a.jpg"
    client = FakeClient(fail_urls={url})
    exporter = create_exporter(key, client, image_mode="embed")
    thread = ThreadData(1, "测试", "", [make_post(1, f'<img src="{url}">')], site=site)
    assert url in exporter.build(thread)
    assert exporter.missing_images == [url]
    client.fail_urls.clear()
    assert "data:image/jpeg;base64," in exporter.build_many([thread])
    assert not exporter.missing_images


def test_embedded_markdown_reports_many_failures_once_for_the_whole_merge():
    urls = [f"https://cdn.example/{i}.jpg" for i in range(12)]
    messages = []
    client = FakeClient(fail_urls=set(urls))
    exporter = MarkdownBuilder(client, progress=messages.append, image_mode="embed")
    posts = [make_post(i, f'<img src="{url}">') for i, url in enumerate(urls)]
    thread = ThreadData(1, "图册", "", posts, site="bog")
    exporter.build_many([thread, thread])
    assert exporter.missing_images == urls
    assert client.downloaded == urls
    assert sum("图片下载失败" in line for line in messages) == 10
    assert sum("一共 12 张图片没下到" in line for line in messages) == 1
    assert not any("没存进目录" in line for line in messages)


def test_html_stream_large_floor_preserves_images_beyond_cache_capacity(tmp_path):
    urls = [f"https://cdn.example/{i}.jpg" for i in range(15)]
    client = FakeClient(images={url: SAMPLE_JPEG + bytes([i]) for i, url in enumerate(urls)})
    exporter = HtmlBuilder(client)
    exporter.MAX_CACHE_ENTRIES = 7
    post = make_post(1, "".join(f'<img src="{url}">' for url in urls))
    document = exporter.save(ThreadData(1, "大图册", "", [post]), output_dir=tmp_path)
    content = document.read_bytes()
    assert sorted(client.downloaded) == sorted(urls)
    positions = [content.index(base64.b64encode(client.images[url])) for url in urls]
    assert positions == sorted(positions)
    assert not exporter._image_cache


def test_html_parallel_failures_follow_post_order_and_log_on_the_writer_thread(tmp_path):
    urls = [f"https://cdn.example/{i}.jpg" for i in range(2)]
    released = threading.Event()

    class OutOfOrderClient(FakeClient):
        def download_image(self, url):
            if url == urls[0]:
                released.wait(3)
            else:
                released.set()
            raise OSError("offline")

    reports = []

    def notify(line):
        if "图片下载失败" in line:
            reports.append((threading.get_ident(), line))

    exporter = HtmlBuilder(OutOfOrderClient(), progress=notify)
    posts = [make_post(i, f'<img src="{url}">') for i, url in enumerate(urls)]
    exporter.save(ThreadData(1, "缺图", "", posts), output_dir=tmp_path)
    assert exporter.missing_images == urls
    assert [tid for tid, _ in reports] == [threading.get_ident()] * len(urls)


def test_html_save_writes_exactly_what_build_returns(tmp_path: Path) -> None:
    """流式写入的字节应与 build() 返回值的 UTF-8 编码一致。"""
    thread = sample_thread()
    client = FakeClient()

    built = HtmlBuilder(client).build(thread, "all", None).encode("utf-8")
    path = HtmlBuilder(client).save(thread, "all", tmp_path)

    assert path.read_bytes() == built


def test_merged_html_save_writes_exactly_what_build_many_returns(tmp_path: Path) -> None:
    first, second = _two_threads()
    client = FakeClient()

    built = HtmlBuilder(client).build_many([first, second], "all", None).encode("utf-8")
    path = HtmlBuilder(client).save_many([first, second], "all", tmp_path)

    assert path.read_bytes() == built


@pytest.mark.parametrize(
    "key,method",
    [(key, method) for key in ("txt", "markdown", "html", "pdf") for method in ("save", "save_many")]
    + [("epub", "save"), ("epub", "build")],
)
def test_interrupted_export_protects_existing_files(tmp_path, monkeypatch, key, method):
    from xdao.exporters.pdf import PdfError

    merged = method == "save_many"
    builder = create_exporter(key, FakeClient())
    thread = sample_thread()
    threads = [thread, thread]
    path = builder.merged_path(threads, tmp_path) if merged else builder.target_path(thread, tmp_path)
    if key == "pdf":
        # PDF 渲染失败后改存 HTML，写入中断时需保留已有的 HTML 文件。
        def unavailable(*args, **kwargs):
            raise PdfError("offline")

        monkeypatch.setattr(builder, "render_pdf", unavailable)
        path = path.with_suffix(".html")
    path.write_bytes(b"previous")
    other = path.with_name(path.name + ".part")
    other.write_bytes(b"other task")

    def interrupt(*args, **kwargs):
        raise OSError("disk full")

    if key in ("html", "pdf"):
        monkeypatch.setattr(HtmlBuilder, "_article_html", interrupt)
    elif key == "epub":
        monkeypatch.setattr(builder, "_render_post_xhtml", interrupt)
    else:
        def partial(target, text):
            target.write_bytes(b"partial")
            interrupt()

        monkeypatch.setattr(builder, "write_text", partial)
    with pytest.raises(OSError, match="disk full"):
        if method == "build":
            builder.build(thread, "all", path)
        elif merged:
            builder.save_many(threads, output_dir=tmp_path)
        else:
            builder.save(thread, output_dir=tmp_path)
    assert path.read_bytes() == b"previous"
    assert other.read_bytes() == b"other task"
    assert set(tmp_path.iterdir()) == {path, other}


def test_cancel_after_write_leaves_previous_product_intact(tmp_path, monkeypatch):
    stop = threading.Event()
    builder = TxtBuilder(FakeClient(), stop=stop)
    thread = sample_thread()
    old = builder.target_path(thread, tmp_path)
    old.write_bytes(b"previous")
    write = builder.write_text

    def cancel_after_write(path, text):
        write(path, text)
        stop.set()

    monkeypatch.setattr(builder, "write_text", cancel_after_write)
    with pytest.raises(ExportCancelled):
        builder.save(thread, output_dir=tmp_path)
    assert old.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [old]


def test_pdf_staging_cleans_up_after_cancelled_html(tmp_path):
    from xdao.exporters.pdf import _prepare_staging

    def cancelled(source):
        source.write_bytes(b"partial")
        raise ExportCancelled()

    with pytest.raises(ExportCancelled):
        _prepare_staging(None, tmp_path / "book.pdf", None, cancelled)
    assert not list(tmp_path.iterdir())


def test_pdf_replace_failure_preserves_old_file(tmp_path, monkeypatch):
    import os
    import shutil

    from xdao.exporters.pdf import _check_and_move

    old = tmp_path / "book.pdf"
    old.write_bytes(b"%PDF-old")
    new = tmp_path / "rendered.pdf"
    rendered = b"%PDF-1.4\n%new\nstartxref\n9\n%%EOF\n"
    new.write_bytes(rendered)

    def fail(*args, **kwargs):
        raise PermissionError("locked")

    monkeypatch.setattr(os, "replace", fail)
    monkeypatch.setattr(shutil, "move", fail)
    with pytest.raises(PermissionError, match="locked"):
        _check_and_move(new, old)
    assert old.read_bytes() == b"%PDF-old"
    assert new.read_bytes() == rendered
    assert set(tmp_path.iterdir()) == {old, new}


def test_html_save_leaves_no_part_file_behind(tmp_path: Path) -> None:
    HtmlBuilder(FakeClient()).save(sample_thread(), "all", tmp_path)

    assert not list(tmp_path.glob("*.part"))


def test_cancelled_html_save_writes_no_product(tmp_path: Path) -> None:
    """取消后清理本次导出的临时文件和未完成的成品。"""
    stop = threading.Event()
    stop.set()

    with pytest.raises(ExportCancelled):
        HtmlBuilder(FakeClient(), stop=stop).save(sample_thread(), "all", tmp_path)

    assert list(tmp_path.iterdir()) == []


def test_pdf_build_streams_the_html_into_staging(tmp_path: Path) -> None:
    """PDF 渲染器通过 html_writer 将 HTML 写入暂存文件。"""
    thread = sample_thread()
    builder = PdfBuilder(FakeClient())
    seen: list[str] = []

    def fake_render(html, output_dir, target, html_writer=None) -> Path:
        assert html is None and html_writer is not None
        staged = target.with_suffix(".staged.html")
        html_writer(staged)
        seen.append(staged.read_text(encoding="utf-8"))
        target.write_bytes(b"%PDF-1.4 fake")
        return target

    builder.render_pdf = fake_render  # type: ignore[method-assign]
    path = builder.save(thread, "all", tmp_path)

    assert len(seen) == 1
    assert '<article class="post' in seen[0]
    assert path.read_bytes().startswith(b"%PDF")


@pytest.mark.parametrize(("first", "second"), [
    ("a:b", "a?b"), ("日记", "日记. "), ("NOTE", "note"),
    ("长" * 80 + "甲", "长" * 80 + "乙"), ("CON", "CON_"), ("é", "e\u0301"),
])
def test_batch_collision_after_sanitizing(first, second, tmp_path):
    exporter = create_exporter("txt", FakeClient(), batch=True)
    a, b = ThreadData(1, first, "", []), ThreadData(2, second, "", [])
    # 只查询路径不会占用文件名。
    assert exporter.target_path(b, tmp_path).stem == sanitize_filename(second)
    one = exporter.save(a, output_dir=tmp_path)
    before = one.read_bytes()
    two = exporter.save(b, output_dir=tmp_path)
    assert one.stem == sanitize_filename(first) and one.read_bytes() == before
    assert two.stem.startswith("No.2 ") and len(two.stem) <= 80
    assert exporter.save(b, output_dir=tmp_path) == two
    assert exporter.save(b, output_dir=tmp_path / "other").stem == sanitize_filename(second)


def test_batch_collision_cross_site_and_preoccupied_prefix(tmp_path):
    exporter = create_exporter("txt", FakeClient(), batch=True, skip_existing=True)
    threads = [ThreadData(1, "B.No.2 同名", "", []), ThreadData(2, "同名", "", []),
               ThreadData(2, "同名", "", [], site="bog")]
    paths = [exporter.save(t, output_dir=tmp_path) for t in threads]
    assert len(set(paths)) == 3 and "B.No.2" in paths[-1].stem
    assert not exporter.last_skipped
    assert exporter.save(threads[-1], output_dir=tmp_path) == paths[-1]
    assert exporter.last_skipped


def test_batch_collision_reserves_name_even_when_write_fails(tmp_path, monkeypatch):
    exporter = create_exporter("txt", FakeClient(), batch=True)
    first, second = (ThreadData(i, "同名", "", []) for i in (1, 2))
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("disk full")

        patch.setattr(exporter, "write_text", fail)
        with pytest.raises(OSError, match="disk full"):
            exporter.save(first, output_dir=tmp_path)
    assert exporter.save(second, output_dir=tmp_path).stem == "No.2 同名"
    assert exporter.save(first, output_dir=tmp_path).stem == "同名"


@pytest.mark.parametrize("key", ["html", "markdown"])
def test_batch_collision_folder_images_follow_their_document(key, tmp_path):
    exporter = create_exporter(key, FakeClient(), batch=True, image_mode="folder")
    first, second = sample_thread("同名"), sample_thread("同名")
    second.thread_id = first.thread_id + 1
    docs = [exporter.save(thread, output_dir=tmp_path) for thread in (first, second)]
    assert docs[0] != docs[1]
    for doc in docs:
        images = _folder_images(doc)
        assert len(images) == 2
        assert all(p.parent == doc.with_suffix(".files") and p.read_bytes() == SAMPLE_JPEG for p in images)


def test_batch_collision_pdf_fallback_uses_its_own_html(tmp_path, monkeypatch):
    from xdao.exporters import PdfError

    def fail(*args, **kwargs):
        raise PdfError("offline")

    exporter = create_exporter("pdf", FakeClient(), batch=True, skip_existing=True, fallback_html=True)
    monkeypatch.setattr(exporter, "render_pdf", fail)
    first, second = (ThreadData(i, "同名", "", []) for i in (1, 2))
    original = exporter.save(first, output_dir=tmp_path)
    original.write_bytes(b"keep")
    assert exporter.save(second, output_dir=tmp_path).name == "No.2 同名.html"
    assert not exporter.last_skipped and original.read_bytes() == b"keep"


@pytest.mark.parametrize(("before", "after"), [
    ("pdf", "html"), ("html", "pdf"), ("html", "markdown"), ("markdown", "html"),
])
@pytest.mark.parametrize("skip", [False, True])
def test_retry_reserves_pdf_fallback_and_shared_image_folders(before, after, skip, tmp_path, monkeypatch):
    from xdao.exporters import ExportBatch, PdfBuilder, PdfError

    def cannot_print(*args, **kwargs):
        raise PdfError("offline")

    monkeypatch.setattr(PdfBuilder, "render_pdf", cannot_print)
    batch = ExportBatch()
    first, second = sample_thread("同名"), sample_thread("同名")
    second.thread_id += 1
    mode = "embed" if "pdf" in (before, after) else "folder"
    original = create_exporter(before, FakeClient(), image_mode=mode, batch=batch).save(first, output_dir=tmp_path)
    files = [original, *_folder_images(original)] if mode == "folder" else [original]
    assert len(files) == (3 if mode == "folder" else 1)
    saved = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}

    retry = create_exporter(after, FakeClient(), image_mode=mode, batch=batch, skip_existing=skip)
    result = retry.save(second, output_dir=tmp_path)
    assert result.stem == f"No.{second.thread_id} 同名" and not retry.last_skipped
    if mode == "folder":
        assert len(_folder_images(result)) == 2 and result.with_suffix(".files") != original.with_suffix(".files")
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == saved


def test_retry_recognizes_the_same_directory_via_parent_reference(tmp_path):
    exporter = create_exporter("txt", FakeClient(), batch=True)
    first, second = (ThreadData(i, "同名", "", []) for i in (1, 2))
    original = exporter.save(first, output_dir=tmp_path)
    before = original.read_bytes()
    alias = tmp_path / "子目录" / ".."
    saved = exporter.save(second, output_dir=alias)
    assert original.read_bytes() == before and saved.name == "No.2 同名.txt"


def test_merged_batch_uses_ordered_members_and_preserves_count(tmp_path):
    exporter = create_exporter("txt", FakeClient(), batch=True)
    first, second, third = (ThreadData(i, "长" * 90, "", []) for i in (1, 2, 3))
    original = exporter.merged_path([first, third], tmp_path)
    assert exporter.save_many([first, second], output_dir=tmp_path) == original
    before = original.read_bytes()
    for members in ([first, third], [second, first]):
        candidate = exporter.merged_path(members, tmp_path)
        assert candidate.stem.startswith(f"No.{members[0].thread_id} ")
        assert candidate.stem.endswith(" 等 2 个串") and len(candidate.stem) <= 80
        assert exporter.save_many(members, output_dir=tmp_path) == candidate
    assert original.read_bytes() == before
    assert exporter.save_many([first, second], output_dir=tmp_path) == original


def test_batch_collision_protection_does_not_change_standalone_saves(tmp_path):
    exporter = create_exporter("txt", FakeClient())
    first, second = (ThreadData(i, "同名", "", []) for i in (1, 2))
    assert exporter.save(first, output_dir=tmp_path) == exporter.save(second, output_dir=tmp_path)


def test_batch_collision_checks_actual_pdf_before_rendering(tmp_path, monkeypatch):
    exporter = create_exporter("pdf", FakeClient(), batch=True, skip_existing=True)
    original = tmp_path / "同名.pdf"
    original.write_bytes(b"%PDF-old")
    rendered = []

    def render(html, work_dir, output_pdf, **kwargs):
        rendered.append(output_pdf)
        output_pdf.write_bytes(b"%PDF-new")
        return output_pdf

    monkeypatch.setattr(exporter, "render_pdf", render)
    first, second = (ThreadData(i, "同名", "", []) for i in (1, 2))
    assert exporter.save(first, output_dir=tmp_path) == original and exporter.last_skipped
    target = exporter.save(second, output_dir=tmp_path)
    assert rendered == [target] and target.name == "No.2 同名.pdf"
    assert original.read_bytes() == b"%PDF-old" and not exporter.last_skipped


@pytest.mark.parametrize(('raw', 'expected'), [
    ('<p>前文</p><p>后文</p>', '前文\n\n后文'),
    ('标题\r\n  <div class="lead">第一行</div>', '标题\n第一行'),
    ('标题\n<p>第一段</p>', '标题\n\n第一段'),
    ('<p>甲</p><p><br></p><p>乙</p>', '甲\n\n乙'),
    ('<ol><li>甲</li><ul/><li>乙</li></ol>', '1. 甲\n2. 乙'),
    ('<div class="a">甲</div>\n<div id="b">乙</div>', '甲\n乙'),
    ('<div>甲\n  </div>\n  <div>乙</div>', '甲\n乙'),
    ('<p>甲\r\n</p><p>乙</p>', '甲\n\n乙'),
    ('<P class="lead">前文</P>\r\n    <p>后文</p>', '前文\n\n后文'),
    ('前<div>中</div>后', '前\n中\n后'),
    ('前<div class="notice">中</div>后', '前\n中\n后'),
    ('<div>甲</div><div><b>乙</b><br>丙</div>', '甲\n乙\n丙'),
    ('<div>甲<br></div>\n<div>乙</div>', '甲\n乙'),
    ('<div>甲</div><div><br></div><div>乙</div>', '甲\n\n乙'),
    ('<div><p>甲</p><p>乙</p></div>', '甲\n\n乙'),
    ('<div>一</div><ul><li>甲</li><li>乙</li></ul>', '一\n• 甲\n• 乙'),
    ('<ol><li>甲<ul><li>补充</li></ul></li><li>乙</li></ol>', '1. 甲\n• 补充\n2. 乙'),
    ('<ol start="3"><li>甲</li><li value="6">乙</li><li>丙</li></ol>', '3. 甲\n6. 乙\n7. 丙'),
    ('<ul>\n <li><p>初始</p></li><li><p>次段</p></li></ul>', '• 初始\n\n• 次段'),
    ('\n<div>一</div>\n<div>二</div>', '一\n二'),
    ('<p>甲</p>\n  乙', '甲\n\n乙'),
    ('<p>第一段<p>第二段', '第一段\n\n第二段'),
    ('<p>甲&lt;div&gt;乙</p><div>c<p 且 p>d</div>', '甲<div>乙\n\nc<p 且 p>d'),
    ('<p>甲</p><div>　　保持缩进</div>', '甲\n\n　　保持缩进'),
])
def test_body_blocks_keep_readable_lines(raw, expected):
    assert plain_text(raw) == expected
    assert render_inline_content(FakeClient(), raw) == expected.replace('<div>', '&lt;div&gt;').replace(
        '<p 且 p>', '&lt;p 且 p&gt;'
    )
    html = HtmlBuilder(FakeClient()).render_content(raw, '')
    assert html.replace('<b>', '').replace('</b>', '') == (
        expected.replace('<', '&lt;').replace('>', '&gt;').replace('\n', '<br>')
    )


def test_body_blocks_keep_links_styles_references_and_real_images():
    client = FakeClient()
    html = HtmlBuilder(client, image_mode='url').render_content(
        '<p class="x" style="color:blue">公告<span style="color:red">红字</span></p>'
        '<div><a href="https://example.org" title="<p>">外链</a> &gt;&gt;No.1001</div>'
        '<div><img src="https://example.org/a.jpg"></div>', '', {1001: '#post-0001'}.get,
    )
    assert html.startswith('公告<span style="color: var(--post-red)">红字</span><br><br><a ')
    assert 'href="https://example.org"' in html and 'href="#post-0001"' in html
    assert '<br><img class="post-img" src="https://example.org/a.jpg"' in html
    assert 'color:blue' not in html and '&lt;p' not in html and not client.downloaded


def test_body_blocks_separate_untitled_filename_and_link_destinations():
    raw = '<p>无标题首段</p><p>后续 <a href="https://example.org">链接</a></p>'
    thread = ThreadData(1001, '无标题', '', [make_post(1001, raw)])
    assert derive_filename(thread) == '无标题首段'
    assert '无标题首段\n\n后续 链接（https://example.org）' in TxtBuilder(FakeClient()).build(thread)
    assert '无标题首段\n\n后续 [链接](https://example.org)' in MarkdownBuilder(FakeClient()).build(thread)
    assert '无标题首段<br><br>后续 ' in PdfBuilder(FakeClient())._html.build(thread)
    body = create_exporter('epub', FakeClient())._render_body(thread.posts[0], 'drop', external_links=True)
    assert body == '<p>无标题首段</p>\n<p>后续 <a href="https://example.org">链接</a></p>'


def test_body_blocks_distinguish_literal_div_from_next_block():
    example = '写法：<div class="example">内容</div>。'
    source = example + '<div>下一行</div>'
    assert plain_text(source) == example + '\n下一行'
    html = HtmlBuilder(FakeClient()).render_content(source, '')
    assert html == '写法：&lt;div class=&quot;example&quot;&gt;内容&lt;/div&gt;。<br>下一行'
    assert '&lt;div class="example"&gt;内容&lt;/div&gt;' in render_inline_content(FakeClient(), source)


def test_body_blocks_keep_nested_markup_in_a_code_sample_literal():
    example = '写法：<div class="example"><p>段落</p><div><img src="/sample.jpg"/></div></div>'
    source = example + '<div>下一行</div>'
    client = FakeClient()
    assert plain_text(source) == example + '\n下一行'
    assert iter_post_image_urls(client, make_post(1001, source)) == []
    html = HtmlBuilder(client).render_content(source, '')
    assert '&lt;p&gt;段落&lt;/p&gt;' in html and html.endswith('&lt;/div&gt;<br>下一行')
    assert '<img' not in html and not client.downloaded


def test_body_blocks_tell_code_from_an_image_in_a_real_div():
    source = ('<code><p>示例</p><img src="/sample.jpg"></code>'
              '看图：<div class="photo"><img src="/real.jpg"></div>')
    client = FakeClient(cdn_path='https://example.org/')
    assert plain_text(source) == '<p>示例</p><img src="/sample.jpg">看图：'
    assert iter_post_image_urls(client, make_post(1001, source)) == ['https://example.org/real.jpg']
    html = HtmlBuilder(client, image_mode='url').render_content(source, '')
    assert '&lt;p&gt;示例&lt;/p&gt;' in html and '看图：<br><img class="post-img"' in html
    assert html.count('<img ') == 1 and not client.downloaded


def test_body_blocks_preserve_unknown_self_closing_tag_on_its_own_line():
    source = '<div>甲</div><note/>乙'
    assert plain_text(source) == '甲\n<note/>乙'
    assert HtmlBuilder(FakeClient()).render_content(source, '') == '甲<br>&lt;note/&gt;乙'


def test_body_blocks_keep_self_closing_example_without_inventing_an_end_tag():
    example = '代码示例：<div id="note"/>'
    assert plain_text(example + '<div>下一行</div>') == example + '\n下一行'


def test_body_blocks_markdown_hard_breaks_and_numbering():
    source = '<div>说明</div><ul><li>甲</li><li>乙</li></ul><ol start="3"><li>丙</li><li value="6">丁</li></ol>'
    thread = ThreadData(1001, '标题', '', [make_post(1001, source)])
    assert '说明  \n• 甲  \n• 乙  \n3\\. 丙  \n6\\. 丁' in MarkdownBuilder(FakeClient()).build(thread)
