"""将串导出为 Markdown 文档。

图片模式未指定或为 embed 时，X 岛沿用外链格式，其他站点内嵌 data URI。
url 保留外链，drop 省略图片，folder 将图片保存到文档旁的同名 .files 目录。
"""

from __future__ import annotations

import datetime as _datetime
import re
from collections.abc import Callable
from pathlib import Path

from ..client import Post
from ._embedded import fetch_data_uri
from ._inline import _BLOCK_START
from ._shared import (
    ImageFolderWriter,
    ThreadData,
    attachment_image_urls,
    iter_post_image_urls,
    markdown_image,
    merged_prefixes,
    plain_text,
    render_inline_content,
)
from .base import Exporter


class MarkdownBuilder(Exporter):
    """把串导出成 Markdown 文档。"""

    key = "markdown"
    supports_merge = True
    display = "Markdown（.md）"
    suffix = ".md"
    save_message = "正在生成 Markdown 文件…"
    # 在 Windows 上也使用 LF 换行。
    lf_newlines = True

    #: embed 按站点单独处理，X 岛沿用外链格式。
    IMAGE_MODES = ("url", "drop", "folder")

    def __init__(
        self,
        client,
        progress=None,
        filename_template: str | None = None,
        **options,
    ) -> None:
        super().__init__(client, progress, filename_template, **options)
        mode = str(options.get("image_mode") or "").strip().lower()
        self._embed_public = mode in ("", "embed")
        if mode == "dir":
            mode = "folder"
        self.image_mode = mode if mode in self.IMAGE_MODES else "url"
        self._embedded: dict[str, str] = {}
        self._images = ImageFolderWriter(self._notify)
        self.saved_images = self._images.saved_files
        self.missing_images = self._images.missing

    def prepare_output(self, path: Path) -> None:
        """在写入文档前根据输出路径初始化图片目录。"""
        if self.image_mode == "folder":
            self._images.prepare(path, watch_path=self.watch_path)

    def _embedded_target(self, url: str) -> str:
        """缓存图片的 data URI，下载失败时记录地址并缓存空字符串。"""
        if url not in self._embedded:
            self.check_cancel()
            value = fetch_data_uri(self._client, url)
            if not value:
                self._images.remember_missing(url, "图片下载失败")
            self._embedded[url] = value
        return self._embedded[url]

    def _image_target(self, url: str) -> str:
        """保存图片并返回相对路径，失败时返回空字符串。"""
        return self._images.write(self._client, url)

    def _preload_images(self, posts: list[Post]) -> None:
        """目录模式下并发预取图片，下载期间检查取消请求。"""
        if self.image_mode != "folder" or not self._images.enabled:
            return
        urls: list[str] = []
        for post in posts:
            urls.extend(iter_post_image_urls(self._client, post, include_data=False))
        self._images.prefetch(self._client, urls, check_cancel=self.check_cancel)

    def _render_post(
        self,
        index: int,
        post: Post,
        thread: ThreadData,
        reference_link: Callable[[int], str],
    ) -> str:
        """渲染楼层标题、作者信息、正文和附件。"""
        is_po = thread.is_po_post(post)
        prefix = "[PO] " if is_po else ""
        cookie = post.user_hash or "未知"
        lines = [f"## {index}. {prefix}{cookie} · {post.now or ''} · No.{post.id}"]

        notes = [f"饼干 `{cookie}`"]
        if post.admin:
            notes.append("红名")
        if getattr(post, "emoji", ""):
            notes.append(post.emoji)
        name = plain_text(post.name or "")
        if name and name != "无名氏":
            notes.append(name)
        title = plain_text(post.title or "")
        if title and title not in ("无标题", ""):
            notes.append(title)
        lines.append("> " + " · ".join(notes))

        embed_public = self._embed_public and thread.site != "xdao"
        embedder = None
        if embed_public:
            embedder = self._embedded_target
        elif self.image_mode == "folder":
            embedder = self._image_target

        body = render_inline_content(
            self._client, post.content,
            image_mode="embed" if embedder else self.image_mode,
            embedder=embedder,
            reference_link=reference_link,
            external_links=thread.site == "xdao",
        )
        if body:
            if "<" in post.content and _BLOCK_START.search(post.content):
                # 保留显式换行和原有列表编号，避免阅读器自动重新编号。
                if re.search(r"<ol\b", post.content, re.IGNORECASE):
                    body = re.sub(r"(?m)^([0-9]{1,9})\. ", r"\1\\. ", body)
                body = re.sub(r"(?<!\n)\n(?!\n)", "  \n", body)
            lines.append("")
            lines.append(body)

        for attachment in attachment_image_urls(self._client, post) if self.image_mode != "drop" else []:
            lines.append("")
            lines.append(markdown_image(attachment, embedder))

        lines.append("")
        lines.append("---")
        return "\n".join(lines)

    def _build(
        self,
        thread: ThreadData,
        scope: str = "all",
        include_hashes: list[str] | None = None,
        *,
        anchor_prefix: str = "",
    ) -> str:
        """生成单串正文，仅为本串已导出的楼层建立内部引用。"""
        export_time = _datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        posts = thread.filter_posts(scope, include_hashes)
        self._preload_images(posts)
        prefix = anchor_prefix or "p"
        targets = {post.id for post in posts}
        linked: set[int] = set()

        def reference_link(post_id: int) -> str:
            if post_id not in targets:
                return ""
            linked.add(post_id)
            return f"#{prefix}{post_id}"

        lines = [
            f"# {thread.title or '无标题'}",
            "",
            f"- 串号:No.{thread.thread_id}",
            f"- PO 饼干:{thread.po_hash or '未知'}",
            f"- 导出楼层:{len(posts)}",
            f"- 导出时间:{export_time}",
            "",
            "---",
            "",
        ]
        # X 岛仅为被引用的楼层添加锚点，其他站点为全部导出楼层添加锚点。
        blocks = []
        for index, post in enumerate(posts, start=1):
            self.check_cancel()
            blocks.append(self._render_post(index, post, thread, reference_link))
        for post, block in zip(posts, blocks, strict=True):
            if thread.site != "xdao" or post.id in linked:
                lines.append(f'<a id="{prefix}{post.id}"></a>')
            lines.extend((block, ""))
        return "\n".join(lines)

    def build(
        self,
        thread: ThreadData,
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ) -> str:
        """按楼层范围和饼干筛选生成单串文档。"""
        self.missing_images.clear()
        try:
            document = self._build(thread, scope, include_hashes)
            self._images.report(embedded=self._embed_public)
            return document
        finally:
            self._embedded.clear()
            self._images.finish()

    def build_many(
        self,
        threads: list[ThreadData],
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ) -> str:
        """用分隔线拼接多个串，为每串分配独立的锚点前缀。"""
        self._notify(f"正在生成合并 Markdown（{len(threads)} 个串）…")
        self.missing_images.clear()
        try:
            blocks = [
                self._build(
                    thread,
                    scope,
                    include_hashes,
                    anchor_prefix=prefix,
                )
                for thread, prefix in zip(threads, merged_prefixes(threads), strict=True)
            ]
            self._images.report(embedded=self._embed_public)
            return "\n\n---\n\n".join(blocks)
        finally:
            self._embedded.clear()
            self._images.finish()


__all__ = ["MarkdownBuilder"]
