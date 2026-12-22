"""EPUB 导出器的测试：离线生成后重新读回校验结构。"""

from __future__ import annotations

import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from tests import FakeClient, SAMPLE_JPEG, SAMPLE_PNG, data_uri_bytes, make_post, sample_thread
from xdao.client import PostImage
from xdao.exporters._shared import ThreadData
from xdao.exporters.epub import EpubBuilder

OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
XHTML_NS = "http://www.w3.org/1999/xhtml"
CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"


def build_epub(artifacts_dir: Path, thread: ThreadData | None = None, **kwargs) -> Path:
    """生成一个 epub 并返回路径。

    产物写进 ``artifacts_dir``（工作区内已存在的目录，沙箱下可写）。
    """
    thread = thread or sample_thread()
    scope = kwargs.pop("scope", "all")
    return EpubBuilder(kwargs.pop("client", FakeClient()), progress=kwargs.pop("progress", None)).build(
        thread, scope, artifacts_dir / "out.epub", **kwargs
    )


def picture_thread() -> ThreadData:
    """2 楼、1 张正文假图片 + 1 张附件假图片。"""
    main = make_post(
        2001,
        '正文第一行<br>第二行<img src="/image/inline.jpg">',
        user_hash="POCOOKIE",
        img="attach",
        ext=".jpg",
        is_po=True,
    )
    reply = make_post(2002, "回复一", user_hash="other999", name="路人乙", admin=1)
    return ThreadData(thread_id=2001, title="图片串", po_hash="POCOOKIE", posts=[main, reply])


def escaped_thread() -> ThreadData:
    """正文含中文与 < & 等字符，用来验证 XHTML 转义。"""
    main = make_post(
        3001,
        "5 &lt; 6 &amp; 7 &gt; 4 是数学<br>还有「引号」与 <b>标签</b>",
        user_hash="POCOOKIE",
        is_po=True,
    )
    return ThreadData(thread_id=3001, title="转义串", po_hash="POCOOKIE", posts=[main])


# ---------- 文件与第一个条目 ----------


def test_build_writes_epub_file(artifacts_dir: Path):
    path = build_epub(artifacts_dir)
    assert path == artifacts_dir / "out.epub"
    assert path.exists()
    assert zipfile.is_zipfile(path)


def test_mimetype_is_first_entry_and_stored(artifacts_dir: Path):
    path = build_epub(artifacts_dir)
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        data = archive.read("mimetype")
        assert data == b"application/epub+zip"
        assert b"\n" not in data
        assert not data.startswith(b"\xef\xbb\xbf")


def test_required_entries_exist(artifacts_dir: Path):
    with zipfile.ZipFile(build_epub(artifacts_dir)) as archive:
        names = archive.namelist()
    for required in (
        "mimetype",
        "META-INF/container.xml",
        "OEBPS/content.opf",
        "OEBPS/toc.ncx",
        "OEBPS/nav.xhtml",
        "OEBPS/text/post-0001.xhtml",
        "OEBPS/text/post-0002.xhtml",
    ):
        assert required in names, f"缺少条目 {required}"


# ---------- container / opf ----------


def test_container_xml_points_to_opf(artifacts_dir: Path):
    with zipfile.ZipFile(build_epub(artifacts_dir)) as archive:
        root = ET.fromstring(archive.read("META-INF/container.xml"))
    rootfiles = root.find(f"{{{CONTAINER_NS}}}rootfiles")
    assert rootfiles is not None
    rootfile = list(rootfiles)[0]
    assert rootfile.get("full-path") == "OEBPS/content.opf"
    assert rootfile.get("media-type") == "application/oebps-package+xml"


def test_opf_metadata_and_manifest(artifacts_dir: Path):
    with zipfile.ZipFile(build_epub(artifacts_dir, picture_thread())) as archive:
        names = set(archive.namelist())
        raw = archive.read("OEBPS/content.opf")
        root = ET.fromstring(raw)

    assert root.tag == f"{{{OPF_NS}}}package"
    assert root.get("version") == "3.0"
    assert root.get("unique-identifier") == "bookid"

    metadata = root.find(f"{{{OPF_NS}}}metadata")
    assert metadata is not None
    identifier = metadata.find(f"{{{DC_NS}}}identifier")
    assert identifier is not None and identifier.text.startswith("urn:uuid:")
    assert identifier.get("id") == "bookid"
    assert metadata.find(f"{{{DC_NS}}}title").text == "图片串"
    assert metadata.find(f"{{{DC_NS}}}language").text == "zh-CN"
    assert metadata.find(f"{{{DC_NS}}}creator").text == "POCOOKIE"
    modified = metadata.find(f"{{{OPF_NS}}}meta[@property='dcterms:modified']")
    assert modified is not None
    assert len(modified.text) == 20 and modified.text.endswith("Z") and "T" in modified.text

    # manifest 里每一项都必须真实存在。
    manifest = root.find(f"{{{OPF_NS}}}manifest")
    items = list(manifest)
    assert items
    hrefs = [item.get("href") for item in items]
    assert "nav.xhtml" in hrefs
    assert "toc.ncx" in hrefs
    for item in items:
        href = "OEBPS/" + item.get("href")
        assert item.get("media-type")
        assert href in names, f"manifest 指向了不存在的文件：{item.get('href')}"

    # spine 按顺序引用全部楼层。
    spine = root.find(f"{{{OPF_NS}}}spine")
    assert spine is not None
    idrefs = [item.get("idref") for item in spine]
    assert "post-0001" in idrefs and "post-0002" in idrefs
    assert idrefs.index("post-0001") < idrefs.index("post-0002")
    assert spine.get("toc") == "ncx"


def test_nav_and_ncx_parse_and_have_one_entry_per_post(artifacts_dir: Path):
    with zipfile.ZipFile(build_epub(artifacts_dir, picture_thread())) as archive:
        nav = ET.fromstring(archive.read("OEBPS/nav.xhtml"))
        ncx = ET.fromstring(archive.read("OEBPS/toc.ncx"))

    assert nav.tag == f"{{{XHTML_NS}}}html"
    links = [
        element
        for element in nav.iter(f"{{{XHTML_NS}}}a")
    ]
    assert len(links) == 2
    assert links[0].get("href") == "text/post-0001.xhtml"

    points = ncx.findall(".//{http://www.daisy.org/z3986/2005/ncx/}navPoint")
    assert len(points) == 2
    assert points[0].get("playOrder") == "1"


# ---------- 楼层 XHTML ----------


def test_all_post_pages_are_well_formed_xhtml(artifacts_dir: Path):
    with zipfile.ZipFile(build_epub(artifacts_dir, picture_thread())) as archive:
        pages = [name for name in archive.namelist() if name.startswith("OEBPS/text/")]
        assert len(pages) == 2
        for name in pages:
            raw = archive.read(name)
            assert raw.startswith(b'<?xml version="1.0" encoding="utf-8"?>')
            root = ET.fromstring(raw)  # 不合法会直接抛异常
            assert root.tag == f"{{{XHTML_NS}}}html"
            assert root.get("{http://www.w3.org/XML/1998/namespace}lang") == "zh-CN"
            text = "".join(root.itertext())
            assert "No." in text


def test_post_page_contains_meta_and_body(artifacts_dir: Path):
    with zipfile.ZipFile(build_epub(artifacts_dir, picture_thread())) as archive:
        raw = archive.read("OEBPS/text/post-0001.xhtml").decode("utf-8")
        reply = archive.read("OEBPS/text/post-0002.xhtml").decode("utf-8")
    assert "饼干 POCOOKIE" in raw
    assert "No.2001" in raw
    assert "[PO]" in raw
    assert "正文第一行" in raw and "第二行" in raw
    assert "红名" not in raw
    # 非 PO 楼层没有 PO 标记，但有红名标记。
    assert "[PO]" not in reply
    assert "红名" in reply
    assert "No.2002" in reply


def test_special_characters_stay_valid_and_readable(artifacts_dir: Path):
    with zipfile.ZipFile(build_epub(artifacts_dir, escaped_thread())) as archive:
        root = ET.fromstring(archive.read("OEBPS/text/post-0001.xhtml"))
    text = "".join(root.itertext())
    assert "5 < 6 & 7 > 4 是数学" in text
    assert "「引号」" in text
    # <b> 标签只保留文字内容。
    assert "标签" in text


def test_epub_announcement_links_are_real_xhtml_not_image_downloads(artifacts_dir: Path):
    post = make_post(1001, (
        '最<span>新</span>　<a href="https://example.org/p(a)?a=1&amp;b=2" onclick="bad()">'
        '<b>公告</b> &amp; 说明</a>　<a href="https://example.org/code.png">二维码</a><br>'
        '<a href="data:text/plain,bad">无效</a><a href="https://example.org/app">下载'
    ))
    client = FakeClient()
    path = build_epub(artifacts_dir, ThreadData(1001, "标题", "", [post]), client=client)
    with zipfile.ZipFile(path) as archive:
        page = ET.fromstring(archive.read("OEBPS/text/post-0001.xhtml"))
    assert [(a.attrib, a.text) for a in page.iter(f"{{{XHTML_NS}}}a")] == [
        ({"href": "https://example.org/p(a)?a=1&b=2"}, "公告 & 说明"),
        ({"href": "https://example.org/code.png"}, "二维码"),
        ({"href": "https://example.org/app"}, "下载"),
    ]
    assert "最新　公告 & 说明　二维码" in "".join(page.itertext())
    assert "无效" in "".join(page.itertext())
    assert client.downloaded == []


def test_epub_does_not_download_markdown_examples_in_post_text(artifacts_dir: Path):
    example = "![图片](https://example.org/example.png)"
    post = make_post(1001, f'示例<br>{example}<br><img src="https://example.org/real(1).png">尾行')
    client = FakeClient()
    path = build_epub(artifacts_dir, ThreadData(1001, "示例", "", [post]), client=client)
    with zipfile.ZipFile(path) as archive:
        page = ET.fromstring(archive.read("OEBPS/text/post-0001.xhtml"))
    assert example in "".join(page.itertext())
    assert client.downloaded == ["https://example.org/real(1).png"]
    assert len(list(page.iter(f"{{{XHTML_NS}}}img"))) == 1


# ---------- 图片 ----------


def test_embed_mode_inlines_images_and_does_not_store_them_twice(artifacts_dir: Path):
    """embed 模式只把图内联进 XHTML 一处，不再往 OEBPS/images/ 存第二份。

    v0.22.1 之前同一张图既写进 OEBPS/images/img-NNNN.ext，又编码成 data URI 塞进
    正文 —— 电子书体积是实际内容的 2.01 倍。
    """
    client = FakeClient(
        images={
            "https://image.nmb.best/image/attach.jpg": SAMPLE_JPEG,
            "https://image.nmb.best/image/inline.jpg": SAMPLE_PNG,
        }
    )
    path = build_epub(artifacts_dir, picture_thread(), client=client, image_mode="embed")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        page = ET.fromstring(archive.read("OEBPS/text/post-0001.xhtml"))
        srcs = [element.get("src") for element in page.iter(f"{{{XHTML_NS}}}img")]
        # 正文内图片在前，附件图在后。
        assert len(srcs) == 2
        assert all(src.startswith("data:image/") for src in srcs)
        assert srcs[0].startswith("data:image/png;base64,")
        assert srcs[1].startswith("data:image/jpeg;base64,")
        # data URI 里必须是真实图片字节。
        assert data_uri_bytes(srcs[0]) == SAMPLE_PNG
        assert data_uri_bytes(srcs[1]) == SAMPLE_JPEG

        stored = [name for name in names if name.startswith("OEBPS/images/")]
        assert stored == [], f"embed 模式不该再存图片文件：{stored}"
        # OPF 里也不能挂这些图片（挂了就不是合法 EPUB：文件根本不存在）。
        opf = ET.fromstring(archive.read("OEBPS/content.opf"))
        assert not [
            item for item in opf.findall(f"{{{OPF_NS}}}manifest/{{{OPF_NS}}}item")
            if item.get("media-type", "").startswith("image/")
        ]


@pytest.mark.parametrize("site", ["xdao", "bog"])
@pytest.mark.parametrize("mode", ["embed", "url", "drop"])
def test_single_and_multi_image_packages_store_each_payload_once(tmp_path: Path, site: str, mode: str):
    """X 岛单图 / B 岛单楼多图均无第二份文件或悬空图片 manifest。"""
    first = "https://image.nmb.best/image/single.jpg"
    second = "https://bog.ac/image/large/second.png"
    post = make_post(9001, "正文", img="single", ext=".jpg", is_po=True)
    urls = [first]
    payloads = [SAMPLE_JPEG]
    if site == "bog":
        first = "https://bog.ac/image/large/first.jpg"
        # 归一化多图优先于旧 img/ext；重复附件 URL 也不能多存一遍。
        post.images = [PostImage(first, ".jpg"), PostImage(second, ".png"), PostImage(first, ".jpg")]
        urls = [first, second]
        payloads = [SAMPLE_JPEG, SAMPLE_PNG]
    thread = ThreadData(9001, "图片存储验证", post.user_hash, [post], site=site)
    client = FakeClient(images=dict(zip(urls, payloads, strict=True)))
    path = EpubBuilder(client, image_mode=mode).save(thread, output_dir=tmp_path)

    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert archive.read("mimetype") == b"application/epub+zip"
        assert len(archive.namelist()) == len(set(archive.namelist()))
        assert not any(name.startswith("OEBPS/images/") for name in archive.namelist())
        sources = []
        for name in archive.namelist():
            if name.endswith(".xhtml"):
                page = ET.fromstring(archive.read(name))
                sources.extend(image.get("src") for image in page.iter(f"{{{XHTML_NS}}}img"))
        opf = ET.fromstring(archive.read("OEBPS/content.opf"))
        items = opf.findall(f"{{{OPF_NS}}}manifest/{{{OPF_NS}}}item")
        assert not any(item.get("media-type", "").startswith("image/") for item in items)
        assert all("OEBPS/" + item.get("href") in archive.namelist() for item in items)

    if mode == "embed":
        assert [data_uri_bytes(source) for source in sources] == payloads
        assert sorted(client.downloaded) == sorted(urls)
    elif mode == "url":
        assert sources == urls
        assert client.downloaded == []
    else:
        assert sources == []
        assert client.downloaded == []


def test_url_mode_keeps_absolute_urls(artifacts_dir: Path):
    path = build_epub(artifacts_dir, picture_thread(), image_mode="url")
    with zipfile.ZipFile(path) as archive:
        page = ET.fromstring(archive.read("OEBPS/text/post-0001.xhtml"))
        names = archive.namelist()
    srcs = [element.get("src") for element in page.iter(f"{{{XHTML_NS}}}img")]
    assert "https://image.nmb.best/image/attach.jpg" in srcs
    assert "https://image.nmb.best/image/inline.jpg" in srcs
    assert not [name for name in names if name.startswith("OEBPS/images/")]


def test_image_download_failure_is_silently_skipped(artifacts_dir: Path):
    failed = "https://image.nmb.best/image/attach.jpg"
    client = FakeClient(fail_urls={failed})
    path = build_epub(artifacts_dir, picture_thread(), client=client, image_mode="embed")
    with zipfile.ZipFile(path) as archive:
        assert archive.read("OEBPS/text/post-0001.xhtml")  # 页面照样生成
    assert path.exists()


class ParallelClient(FakeClient):
    """记录「同时正在下载几张图」：开了线程池就应该大于 1。"""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._inflight = 0
        self.max_inflight = 0
        self.calls = 0

    def download_image(self, url: str) -> bytes:
        with self._lock:
            self._inflight += 1
            self.max_inflight = max(self.max_inflight, self._inflight)
            self.calls += 1
        try:
            time.sleep(0.02)  # 放大重叠窗口，串行实现下这个值永远是 1
            return super().download_image(url)
        finally:
            with self._lock:
                self._inflight -= 1


def many_image_thread(count: int = 8) -> ThreadData:
    posts = [
        make_post(
            5000 + i,
            f'第 {i} 楼<br><img src="/image/in{i}.jpg">',
            user_hash="POCOOKIE",
            is_po=True,
        )
        for i in range(count)
    ]
    return ThreadData(thread_id=5000, title="多图串", po_hash="POCOOKIE", posts=posts)


def test_epub_each_book_retries_images_and_resets_missing_report(tmp_path):
    url = "https://cdn.example/photo.jpg"
    client = FakeClient(fail_urls={url})
    book = EpubBuilder(client)
    thread = ThreadData(1, "图册", "", [make_post(1, f'<img src="{url}">' * 2)])
    for data in (None, None, SAMPLE_JPEG, SAMPLE_PNG):
        if data:
            client.fail_urls.clear()
            client.images[url] = data
        path = book.save(thread, output_dir=tmp_path)
        with zipfile.ZipFile(path) as archive:
            page = ET.fromstring(archive.read("OEBPS/text/post-0001.xhtml"))
            images = [data_uri_bytes(img.get("src")) for img in page.iter(f"{{{XHTML_NS}}}img")]
        assert images == ([data, data] if data else [])
        assert book.missing_images == ([] if data else [url])
    assert client.downloaded == [url] * 4


def test_epub_releases_images_as_pages_are_written(tmp_path, monkeypatch):
    from xdao.exporters._shared import IMAGE_WORKERS

    client = FakeClient()
    book = EpubBuilder(client)
    posts = [make_post(i, f'<img src="https://cdn.example/{i}.jpg">') for i in range(24)]
    posts.append(make_post(25, '<img src="https://cdn.example/0.jpg">'))
    sizes = []
    render = book._render_post_xhtml

    def observe(*args, **kwargs):
        page = render(*args, **kwargs)
        sizes.append(len(book._uri_cache))
        return page

    monkeypatch.setattr(book, "_render_post_xhtml", observe)
    book.save(ThreadData(1, "图册", "", posts), output_dir=tmp_path)
    assert max(sizes) <= IMAGE_WORKERS + 1
    assert len(client.downloaded) == 24
    assert not book._uri_cache


def test_images_are_downloaded_in_parallel(artifacts_dir: Path):
    # 原来是 for 循环逐张下：图多的时候比 HTML（早就 6 线程）慢好几倍。
    client = ParallelClient()
    build_epub(artifacts_dir, many_image_thread(8), client=client, image_mode="embed")
    assert client.calls == 8
    assert client.max_inflight > 1, "图片下载还是串行的"


class NumberedClient(ParallelClient):
    """每张图给不同的字节，用来核对「正文第 i 张就是第 i 张图」。"""

    def download_image(self, url: str) -> bytes:
        index = int(url.rsplit("in", 1)[-1].split(".")[0])
        return super().download_image(url) + f"-{index}".encode("ascii")


def test_parallel_download_keeps_the_original_image_order(artifacts_dir: Path):
    """并发只影响下载快慢：正文里 data URI 的顺序仍按正文出现顺序。

    （v0.22.1 起 embed 模式不再往 OEBPS/images/ 落文件，所以顺序改在正文里看。）
    """
    client = NumberedClient()
    path = build_epub(artifacts_dir, many_image_thread(8), client=client, image_mode="embed")
    with zipfile.ZipFile(path) as archive:
        pages = sorted(
            name for name in archive.namelist() if name.startswith("OEBPS/text/post-")
        )
        srcs: list[str] = []
        for name in pages:
            page = ET.fromstring(archive.read(name))
            srcs.extend(element.get("src") for element in page.iter(f"{{{XHTML_NS}}}img"))
        assert not [name for name in archive.namelist() if name.startswith("OEBPS/images/")]
    assert [data_uri_bytes(src) for src in srcs] == [
        SAMPLE_JPEG + f"-{i}".encode("ascii") for i in range(8)
    ]


def test_missing_images_are_reported_in_one_line(artifacts_dir: Path):
    messages: list[str] = []
    fail = {f"https://image.nmb.best/image/in{i}.jpg" for i in range(5)}
    client = FakeClient(fail_urls=fail)
    build_epub(
        artifacts_dir,
        many_image_thread(5),
        client=client,
        progress=messages.append,
        image_mode="embed",
    )
    notes = [m for m in messages if m.startswith("有 5 张图片没下到")]
    assert len(notes) == 1
    assert "日志只列前三张" in notes[0]
    # 单张失败以前是静默的；现在只在最后汇总一句，绝不逐张刷屏
    assert not [m for m in messages if "失败" in m]


def test_progress_messages_are_reported(artifacts_dir: Path):
    messages: list[str] = []
    build_epub(artifacts_dir, picture_thread(), progress=messages.append, image_mode="embed")
    assert any("下载图片" in message for message in messages)
    assert any("EPUB" in message for message in messages)


def test_progress_none_does_not_break(artifacts_dir: Path):
    assert build_epub(artifacts_dir).exists()


# ---------- 范围与覆盖写入 ----------


def test_po_scope_keeps_main_post(artifacts_dir: Path):
    thread = picture_thread()
    thread.posts.append(make_post(2003, "PO 的补充", user_hash="POCOOKIE"))
    path = build_epub(artifacts_dir, thread, scope="po")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        assert "OEBPS/text/post-0001.xhtml" in names
        assert "OEBPS/text/post-0002.xhtml" in names
        assert "OEBPS/text/post-0003.xhtml" not in names
        first = archive.read("OEBPS/text/post-0001.xhtml").decode("utf-8")
        assert "饼干 POCOOKIE" in first


def test_all_scope_exports_every_post(artifacts_dir: Path):
    with zipfile.ZipFile(build_epub(artifacts_dir, picture_thread(), scope="all")) as archive:
        pages = [name for name in archive.namelist() if name.startswith("OEBPS/text/")]
    assert len(pages) == 2


def test_build_overwrites_existing_file(artifacts_dir: Path):
    target = artifacts_dir / "out.epub"
    target.write_text("占位的旧内容", encoding="utf-8")
    path = EpubBuilder(FakeClient()).build(sample_thread(), "all", target)
    assert path == target
    with zipfile.ZipFile(path) as archive:
        assert archive.infolist()[0].filename == "mimetype"
        assert archive.read("mimetype") == b"application/epub+zip"
    # 旧内容的痕迹必须消失（覆盖而非追加）。
    assert b"\xe5\x8d\xa0\xe4\xbd\x8d" not in path.read_bytes()


def test_build_twice_same_path_is_consistent(artifacts_dir: Path):
    target = artifacts_dir / "same.epub"
    builder = EpubBuilder(FakeClient())
    first = builder.build(sample_thread(), "all", target)
    second = builder.build(sample_thread(), "all", target)
    assert first == second == target
    with zipfile.ZipFile(target) as archive:
        names = archive.namelist()
        assert names[0] == "mimetype"
        assert "OEBPS/text/post-0002.xhtml" in names
        ET.fromstring(archive.read("OEBPS/content.opf"))


# ---------- save ----------


def test_save_uses_derived_filename(artifacts_dir: Path):
    thread = sample_thread("导出的标题")
    path = EpubBuilder(FakeClient()).save(thread, "all", artifacts_dir)
    assert path == artifacts_dir / "导出的标题.epub"
    assert zipfile.is_zipfile(path)


def test_save_sanitizes_filename_and_creates_dir(artifacts_dir: Path):
    thread = sample_thread('标题/带:非法*字符?')
    target = artifacts_dir / "新建目录"
    path = EpubBuilder(FakeClient()).save(thread, "all", target)
    assert path.parent == target
    assert path.name == "标题_带_非法_字符_.epub"
    assert path.exists()


@pytest.mark.parametrize("scope", ["all", "po"])
@pytest.mark.parametrize("image_mode", ["embed", "url", "drop"])
def test_matrix_of_scope_and_image_mode_stays_valid(artifacts_dir: Path, scope: str, image_mode: str):
    path = build_epub(artifacts_dir, picture_thread(), scope=scope, image_mode=image_mode)
    with zipfile.ZipFile(path) as archive:
        assert archive.infolist()[0].filename == "mimetype"
        ET.fromstring(archive.read("OEBPS/content.opf"))
        for name in archive.namelist():
            if name.endswith(".xhtml"):
                ET.fromstring(archive.read(name))


# ---------- 文件名模板与指定饼干 ----------


def test_save_honours_filename_template(artifacts_dir: Path):
    thread = sample_thread("模板标题")
    builder = EpubBuilder(FakeClient(), filename_template="[{id}] {title}")
    assert builder.output_name(thread) == "[1001] 模板标题"
    path = builder.save(thread, "all", artifacts_dir)
    assert path == artifacts_dir / "[1001] 模板标题.epub"
    assert zipfile.is_zipfile(path)


def test_save_without_template_falls_back_to_derived_name(artifacts_dir: Path):
    path = EpubBuilder(FakeClient()).save(sample_thread("没有模板"), "all", artifacts_dir)
    assert path.name == "没有模板.epub"


def test_bad_template_falls_back():
    """模板写错时不应该让导出失败。"""
    builder = EpubBuilder(FakeClient(), filename_template="{unknown}")
    assert builder.output_name(sample_thread("兜底标题")) == "兜底标题"


def test_include_hashes_filters_posts(artifacts_dir: Path):
    thread = picture_thread()
    thread.posts.append(make_post(2003, "第三楼", user_hash="third777"))
    path = EpubBuilder(FakeClient()).build(
        thread, "all", artifacts_dir / "hashes.epub", include_hashes=["other999"]
    )
    with zipfile.ZipFile(path) as archive:
        pages = [name for name in archive.namelist() if name.startswith("OEBPS/text/")]
        assert len(pages) == 1
        page = archive.read(pages[0]).decode("utf-8")
    assert "other999" in page
    assert "POCOOKIE" not in page


def test_include_hashes_save_passes_through(artifacts_dir: Path):
    thread = picture_thread()
    path = EpubBuilder(FakeClient()).save(
        thread, "all", artifacts_dir, include_hashes=["POCOOKIE", "other999"]
    )
    with zipfile.ZipFile(path) as archive:
        pages = [name for name in archive.namelist() if name.startswith("OEBPS/text/")]
    assert len(pages) == 2


# ---------- 正文字号 ----------
# EPUB 导出应支持自定义成品字号：
# 阅读器里 EPUB 的字号。默认必须与旧版逐字节一致 —— 老配置里没有这个键。


def test_style_css_without_a_size_is_the_original():
    """没设字号时，返回的就是那份原样常量（升级上来的老配置不该变样）。"""
    from xdao.exporters.epub import STYLE_CSS, _style_css

    assert _style_css(None) is STYLE_CSS
    # 老样式表里 body 没有绝对字号，只有那几条相对单位（em）的。
    assert "body { font-family:" in STYLE_CSS
    assert "px" not in STYLE_CSS


def test_style_css_puts_the_size_on_the_body():
    from xdao.exporters.epub import STYLE_CSS, _style_css

    css = _style_css(20)
    assert "body { font-size: 20px; font-family:" in css
    # 只动 body 这一条：其余三处 em 字号原样保留。
    assert css.count("font-size") == STYLE_CSS.count("font-size") + 1


def test_build_writes_the_size_into_the_packaged_stylesheet(artifacts_dir: Path):
    """字号要真的落进包里的 ``OEBPS/style.css``，不只是构造函数里存着。"""
    path = build_epub(artifacts_dir)
    with zipfile.ZipFile(path) as archive:
        default_css = archive.read("OEBPS/style.css").decode("utf-8")
    assert "body { font-family:" in default_css
    assert "px" not in default_css

    bigger = artifacts_dir / "big.epub"
    from xdao.exporters import create_exporter

    create_exporter("epub", FakeClient(), font_size=22).build(
        sample_thread(), "all", bigger
    )
    with zipfile.ZipFile(bigger) as archive:
        sized_css = archive.read("OEBPS/style.css").decode("utf-8")
    assert "body { font-size: 22px; font-family:" in sized_css


def test_bad_epub_font_size_keeps_the_original_stylesheet(artifacts_dir: Path):
    """坏字号不许把 style.css 写成 ``font-size: 0px``。"""
    from xdao.exporters import create_exporter

    for bad in (0, -5, "abc", None):
        builder = create_exporter("epub", FakeClient(), font_size=bad)
        assert builder.font_size is None

# ---------- 书名兜底（v0.21.15）----------


def test_untitled_thread_falls_back_to_the_derived_file_name(artifacts_dir: Path) -> None:
    """标题空着（或就是「无标题」）时要退回用文件名推导，而不是直接报错。

    v0.21.15 之前这里调了一个没导入的 `derive_filename`，于是「没标题的串导 EPUB」
    每次都挂在 NameError 上——错误只在书名兜底那条路上出现，普通串看不出问题。
    """
    from xdao.exporters._shared import derive_filename

    thread = ThreadData(thread_id=4001, title="", po_hash="", posts=[make_post(4001, "正文")])
    path = build_epub(artifacts_dir, thread)

    with zipfile.ZipFile(path) as archive:
        opf = archive.read("OEBPS/content.opf").decode("utf-8")
    assert derive_filename(thread) in opf


def test_untitled_thread_uses_the_first_post_when_the_title_is_blank(artifacts_dir: Path) -> None:
    """标题是「无标题」时也算没标题：书名退到文件名推导，不抛异常。"""
    from xdao.exporters._shared import derive_filename

    thread = ThreadData(
        thread_id=4002, title="无标题", po_hash="", posts=[make_post(4002, "第一句")]
    )
    path = build_epub(artifacts_dir, thread)

    with zipfile.ZipFile(path) as archive:
        opf = archive.read("OEBPS/content.opf").decode("utf-8")
    assert derive_filename(thread) in opf

