"""使用标准库生成 EPUB 3 电子书。

    mimetype                     必须第一个写入，且不压缩
    META-INF/container.xml       指向 OEBPS/content.opf
    OEBPS/content.opf            包文档（metadata / manifest / spine）
    OEBPS/nav.xhtml              EPUB 3 目录
    OEBPS/toc.ncx                EPUB 2 兼容目录
    OEBPS/text/post-0001.xhtml   每楼一个文件

内嵌模式将图片以 data URI 写入楼层 XHTML，无需单独打包图片文件。也可保留原链接或忽略图片。
"""

from __future__ import annotations

import datetime as _datetime
import html as html_lib
import uuid
import zipfile
from pathlib import Path

from ..client import Post
from ._inline import InlineImage, inline_parts
from ._embedded import EmbeddedImages, fetch_data_uri
from ._shared import (
    ThreadData,
    attachment_image_urls,
    derive_filename,
    ensure_writable,
    is_data_uri,
    plain_text,
    render_xhtml_parts,
    resolve_image_url,
)
from .base import Exporter, staged_output


# PO 饼干缺失时使用的作者名。
DEFAULT_CREATOR = "X岛"
EPUB_MIMETYPE = "application/epub+zip"
LANGUAGE = "zh-CN"
TEXT_DIR = "OEBPS/text"
IMAGE_DIR = "OEBPS/images"

# 指定 EPUB 包文档的位置。
CONTAINER_XML = """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

STYLE_CSS = """/* 保留阅读器的底色、前景色和默认字号。 */
body { font-family: "Noto Serif CJK SC", "Songti SC", serif; line-height: 1.8; }
h1, .post-title { font-size: 1.25em; line-height: 1.4; font-weight: bold; page-break-after: avoid; }
.post { max-width: 38em; margin: 0 auto 1.5em; overflow-wrap: break-word; }
.post-meta { font-size: .85em; line-height: 1.6; margin-bottom: 1em; padding-bottom: .55em;
  border-bottom: .06em solid currentColor; page-break-after: avoid; }
.post-meta span { margin-right: .55em; }
.badge-po, .badge-admin { border: .08em solid currentColor; border-radius: .25em;
  padding: .05em .35em; font-weight: bold; }
.badge-admin { border-style: double; }
.cookie { font-family: Consolas, monospace; }
.post-body p { margin: 0 0 .8em; orphans: 2; widows: 2; }
.post-body blockquote { margin: .8em 0; padding-left: 1em; border-left: .2em solid currentColor; }
.post-body img { display: block; max-width: 100%; height: auto; margin: 1em auto; page-break-inside: avoid; }
"""


def _font_size(value, fallback=None):
    """将字号转换为整数。转换失败或结果非正时返回 fallback。"""
    try:
        size = int(value)
    except (TypeError, ValueError):
        return fallback
    return size if size > 0 else fallback


def _style_css(font_size) -> str:
    """仅在指定字号时设置 body 的 font-size，默认由阅读器控制。"""
    if font_size is None:
        return STYLE_CSS
    return STYLE_CSS.replace(
        "body { font-family:", f"body {{ font-size: {font_size}px; font-family:", 1
    )


def _now_utc() -> _datetime.datetime:
    """当前 UTC 时间（秒级）。"""
    return _datetime.datetime.now(_datetime.timezone.utc).replace(microsecond=0)


def _iso_utc(moment: _datetime.datetime) -> str:
    """形如 2026-09-23T12:00:00Z 的时间串。"""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _epub_title(thread: ThreadData) -> str:
    """优先使用串标题作为书名，缺少标题时采用推导出的文件名。"""
    title = plain_text(thread.title)
    if title and title not in ("无标题",):
        return title
    return derive_filename(thread)


class EpubBuilder(Exporter):
    """将单串导出为 EPUB 电子书。"""

    key = "epub"
    display = "EPUB（电子书）"
    suffix = ".epub"
    # build 已报告生成进度，保存时无需重复提示。
    save_message = ""

    def __init__(
        self,
        client,
        progress=None,
        filename_template: str | None = None,
        image_mode: str | None = None,
        **options,
    ) -> None:
        super().__init__(client, progress, filename_template, **options)
        # build 和 save 未指定图片模式时使用此设置。
        self.image_mode = image_mode if image_mode in ("embed", "url", "drop") else "embed"
        self._reference_targets: dict[int, str] = {}
        # 正文字号以像素为单位，None 表示沿用阅读器设置。
        self.font_size = _font_size(options.get("font_size"))
        # 按 URL 缓存 data URI，空串表示下载失败。
        self._uri_cache: dict[str, str] = {}

    def build(
        self,
        thread: ThreadData,
        scope: str,
        output_path: Path,
        *,
        image_mode: str | None = None,
        include_hashes: list[str] | None = None,
    ) -> Path:
        """生成 .epub 文件，返回写入的路径。"""
        image_mode = image_mode or self.image_mode
        if image_mode in ("folder", "dir"):
            image_mode = "embed"
        posts = thread.filter_posts(scope, include_hashes)
        self._reference_targets = {
            post.id: f"post-{index:04d}.xhtml#{self._anchor(thread, post, index)}"
            for index, post in enumerate(posts, start=1)
        }
        self.missing_images.clear()
        self.check_cancel()
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        self._notify("正在生成 EPUB 文件…")
        try:
            with staged_output(output_path, self.stop) as part:
                with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as archive:
                    self._write_epub(archive, thread, posts, image_mode)
        finally:
            self._uri_cache.clear()
        self._report_missing_images()
        return output_path

    def save(
        self,
        thread: ThreadData,
        scope: str = "all",
        output_dir: Path | str = ".",
        *,
        image_mode: str | None = None,
        include_hashes: list[str] | None = None,
    ) -> Path:
        """在 output_dir 下按文件名模板（或推导结果）保存。"""
        # 下载图片和打包前先检查输出目录是否可写。
        self._reset_save_state()
        output_dir = ensure_writable(output_dir)
        path = self._save_path(thread, output_dir)
        if self._check_destination(path, [thread], scope, include_hashes):
            return self.reuse_existing(path)
        return self.build(
            thread,
            scope,
            path,
            image_mode=image_mode,
            include_hashes=include_hashes,
        )

    def _report_missing_images(self) -> None:
        """报告缺图总数，仅列出前三个地址。"""
        count = len(self.missing_images)
        if not count:
            return
        urls = "、".join(self.missing_images[:3])
        tail = "" if count <= 3 else "（日志只列前三张）"
        self._notify(f"有 {count} 张图片没下到，已从电子书里去掉：{urls}{tail}")

    def _remember_embedded(self, url: str, value: str) -> str:
        if not value:
            self.missing_images.append(url)
        self._uri_cache[url] = value
        return value

    def _image_src(self, url: str, image_mode: str) -> str:
        """根据图片模式返回 XHTML 图片地址，空串表示忽略。"""
        if not url or image_mode == "drop":
            return ""
        if is_data_uri(url):
            return url
        if image_mode == "embed":
            if url not in self._uri_cache:
                self._remember_embedded(url, fetch_data_uri(self._client, url))
            return self._uri_cache[url]
        return url

    @staticmethod
    def _anchor(thread: ThreadData, post: Post, index: int) -> str:
        return f"p{post.id}" if thread.site != "xdao" else f"post-{index:04d}"

    def _render_body(self, post: Post, image_mode: str, *, external_links: bool) -> str:
        """直接从原始正文生成 XHTML，避免把文字示例误识别为 Markdown 图片。"""
        parts = inline_parts(post.content or "", links=external_links)
        parts.extend(InlineImage(url) for url in attachment_image_urls(self._client, post))
        return render_xhtml_parts(
            parts,
            lambda src: self._image_src(resolve_image_url(self._client, src), image_mode),
            reference_link=self._reference_targets.get,
        )

    def _render_post_xhtml(
        self, index: int, post: Post, thread: ThreadData, image_mode: str
    ) -> str:
        """为每个楼层生成独立的 XHTML 5 文档。"""
        is_po = thread.is_po_post(post)
        meta: list[str] = []
        if is_po:
            meta.append('<span class="badge-po">[PO]</span>')
        if post.admin:
            meta.append('<span class="badge-admin">[红名]</span>')
        meta.append(f'<span class="cookie">饼干 {html_lib.escape(post.user_hash or "")}</span>')
        name = plain_text(post.name or "")
        if name and name != "无名氏":
            meta.append(f'<span class="aname">{html_lib.escape(name)}</span>')
        title = plain_text(post.title or "")
        if title and title not in ("无标题",):
            meta.append(f'<span class="ptitle">{html_lib.escape(title)}</span>')
        if getattr(post, "emoji", ""):
            meta.append(f'<span class="emoji">{html_lib.escape(post.emoji)}</span>')
        meta.append(f'<span class="time">{html_lib.escape(post.now or "")}</span>')
        meta.append(f'<span class="no">No.{post.id}</span>')

        # 正文与附件图都在这里渲染，正文为空时也会输出图片。
        body = self._render_body(post, image_mode, external_links=thread.site == "xdao")
        anchor = self._anchor(thread, post, index)

        heading = f"第 {index} 楼"
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN" lang="zh-CN">\n'
            "<head>\n"
            '<meta charset="utf-8"/>\n'
            f"<title>{html_lib.escape(heading)}</title>\n"
            '<link rel="stylesheet" type="text/css" href="../style.css"/>\n'
            "</head>\n"
            '<body epub:type="bodymatter" xmlns:epub="http://www.idpf.org/2007/ops">\n'
            f'<section class="post{" po" if is_po else ""}" id="{anchor}">\n'
            f'<h1 class="post-title">{html_lib.escape(heading)}</h1>\n'
            f'<p class="post-meta">{"".join(meta)}</p>\n'
            f'<div class="post-body">\n{body}\n</div>\n'
            "</section>\n"
            "</body>\n"
            "</html>\n"
        )

    @staticmethod
    def _entries(posts: list[Post], thread: ThreadData) -> list[tuple[str, str]]:
        """按楼层顺序返回各目录项的标题和 XHTML 文件名。"""
        items: list[tuple[str, str]] = []
        for index, post in enumerate(posts, start=1):
            label = f"{index}. "
            if thread.is_po_post(post):
                label += "[PO] "
            label += f"饼干{post.user_hash or '未知'} · No.{post.id}"
            items.append((label, f"post-{index:04d}.xhtml"))
        return items

    def _render_nav(self, entries: list[tuple[str, str]]) -> str:
        items = "\n".join(
            f'<li><a href="text/{name}">{html_lib.escape(label)}</a></li>'
            for label, name in entries
        )
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN" lang="zh-CN">\n'
            "<head>\n"
            '<meta charset="utf-8"/>\n'
            "<title>目录</title>\n"
            '<link rel="stylesheet" type="text/css" href="style.css"/>\n'
            "</head>\n"
            "<body>\n"
            '<nav epub:type="toc" id="toc">\n'
            "<h1>目录</h1>\n"
            "<ol>\n"
            f"{items}\n"
            "</ol>\n"
            "</nav>\n"
            "</body>\n"
            "</html>\n"
        )

    def _render_ncx(
        self, thread: ThreadData, entries: list[tuple[str, str]], book_id: str
    ) -> str:
        points = "\n".join(
            "    <navPoint id=\"navPoint-{index}\" playOrder=\"{index}\">\n"
            "      <navLabel><text>{label}</text></navLabel>\n"
            "      <content src=\"text/{name}\"/>\n"
            "    </navPoint>".format(
                index=index, label=html_lib.escape(label), name=name
            )
            for index, (label, name) in enumerate(entries, start=1)
        )
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="zh-CN">\n'
            "  <head>\n"
            f'    <meta name="dtb:uid" content="{html_lib.escape(book_id)}"/>\n'
            '    <meta name="dtb:depth" content="1"/>\n'
            '    <meta name="dtb:totalPageCount" content="0"/>\n'
            '    <meta name="dtb:maxPageNumber" content="0"/>\n'
            "  </head>\n"
            f"  <docTitle><text>{html_lib.escape(_epub_title(thread))}</text></docTitle>\n"
            "  <navMap>\n"
            f"{points}\n"
            "  </navMap>\n"
            "</ncx>\n"
        )

    def _render_opf(
        self,
        thread: ThreadData,
        entries: list[tuple[str, str]],
        book_id: str,
        modified: str,
    ) -> str:
        manifest = [
            '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
            '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
            '    <item id="css" href="style.css" media-type="text/css"/>',
        ]
        for index, (_, name) in enumerate(entries, start=1):
            manifest.append(
                f'    <item id="post-{index:04d}" href="text/{name}" '
                'media-type="application/xhtml+xml"/>'
            )

        spine = ['    <itemref idref="nav"/>']
        for index in range(1, len(entries) + 1):
            spine.append(f'    <itemref idref="post-{index:04d}"/>')

        creator = (thread.po_hash or "").strip() or DEFAULT_CREATOR
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
            'unique-identifier="bookid" xml:lang="zh-CN">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            f'    <dc:identifier id="bookid">{html_lib.escape(book_id)}</dc:identifier>\n'
            f"    <dc:title>{html_lib.escape(_epub_title(thread))}</dc:title>\n"
            f"    <dc:language>{LANGUAGE}</dc:language>\n"
            f"    <dc:creator>{html_lib.escape(creator)}</dc:creator>\n"
            f'    <meta property="dcterms:modified">{modified}</meta>\n'
            "  </metadata>\n"
            "  <manifest>\n"
            + "\n".join(manifest)
            + "\n  </manifest>\n"
            "  <spine toc=\"ncx\">\n" + "\n".join(spine) + "\n  </spine>\n"
            "</package>\n"
        )

    @staticmethod
    def _write(archive: zipfile.ZipFile, name: str, text: str, moment) -> None:
        """以 UTF-8 写入文本条目，同一电子书的各条目共用生成时间。"""
        info = zipfile.ZipInfo(name, date_time=moment.timetuple()[:6])
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o600 << 16
        archive.writestr(info, text.encode("utf-8"))

    def _write_epub(
        self,
        archive: zipfile.ZipFile,
        thread: ThreadData,
        posts: list[Post],
        image_mode: str,
    ) -> None:
        moment = _now_utc()
        book_id = f"urn:uuid:{uuid.uuid4()}"

        # mimetype 必须是第一个条目，且不压缩、内容不含换行。
        info = zipfile.ZipInfo("mimetype", date_time=moment.timetuple()[:6])
        info.compress_type = zipfile.ZIP_STORED
        info.external_attr = 0o600 << 16
        archive.writestr(info, EPUB_MIMETYPE.encode("ascii"))

        self._write(archive, "META-INF/container.xml", CONTAINER_XML, moment)
        self._write(archive, "OEBPS/style.css", _style_css(self.font_size), moment)

        entries = self._entries(posts, thread)

        def write_post(index: int) -> None:
            xhtml = self._render_post_xhtml(index + 1, posts[index], thread, image_mode)
            self._write(archive, f"{TEXT_DIR}/post-{index + 1:04d}.xhtml", xhtml, moment)

        if image_mode == "embed":
            images = EmbeddedImages(
                self._client, self._uri_cache, self._remember_embedded, self._notify, self.check_cancel
            )
            images.write(images.scan(posts), write_post)
        else:
            for index in range(len(posts)):
                self.check_cancel()
                write_post(index)

        self._write(archive, "OEBPS/nav.xhtml", self._render_nav(entries), moment)
        self._write(
            archive,
            "OEBPS/toc.ncx",
            self._render_ncx(thread, entries, book_id),
            moment,
        )
        self._write(
            archive,
            "OEBPS/content.opf",
            self._render_opf(thread, entries, book_id, _iso_utc(moment)),
            moment,
        )


__all__ = ["EpubBuilder"]
