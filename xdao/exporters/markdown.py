"""Markdown 导出器：生成便于二次编辑、粘贴到博客的纯文本。

文本处理、文件名推导、图片解析都复用 ``._shared``，与其它导出器保持一致。
图片处理方式（``image_mode``）与 HTML 对齐：``url`` 只留链接、``drop`` 丢掉、
``folder`` 存到成品旁边的同名目录。Markdown 是纯文本，嵌 base64 只会把文件
撑成几兆的文本，所以 X 岛的 ``embed`` 仍按 ``url`` 处理；
归一化多图站点的 ``embed`` 则内嵌完整图片，便于离线留存。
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
    #: 合并导出：多个串共用一个 .md，串与串之间用 ``---`` 隔开。
    supports_merge = True
    display = "Markdown（.md）"
    suffix = ".md"
    save_message = "正在生成 Markdown 文件…"
    # 固定用 \n，避免在 Windows 上写出 CRLF。
    lf_newlines = True

    #: 既有 X 岛输出的图片模式；embed 继续按 url 处理，以保持旧输出一致。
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
        self.missing_images = self._images.missing

    def prepare_output(self, path: Path) -> None:
        """「存到同名目录」需要先知道成品落在哪（基类 ``save()`` 建 build 之前调）。"""
        if self.image_mode == "folder":
            self._images.prepare(path)

    def _embedded_target(self, url: str) -> str:
        """Embed normalized public-site images; legacy Markdown remains URL-only."""
        if url not in self._embedded:
            self.check_cancel()
            value = fetch_data_uri(self._client, url)
            if not value:
                self._images.remember_missing(url, "图片下载失败")
            self._embedded[url] = value
        return self._embedded[url]

    def _image_target(self, url: str) -> str:
        """目录模式：下载并写盘，返回正文里该用的相对路径（失败返回空串）。"""
        return self._images.write(self._client, url)

    def _preload_images(self, posts: list[Post]) -> None:
        """「存到同名目录」时先把图片并发下完，再逐楼渲染。

        不预取也能出成品，但每楼渲染时一张张串行下，图多的串会像卡住，
        而且中途点取消要等当前那张下完才响应。
        """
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
        """单楼渲染。"""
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
                # 单换行在 Markdown 中通常只显示为空格。保留段落，明确换行；
                # 避免阅读器把有跳号的有序列表自动重排成连续数字。
                if re.search(r"<ol\b", post.content, re.IGNORECASE):
                    body = re.sub(r"(?m)^([0-9]{1,9})\. ", r"\1\\. ", body)
                body = re.sub(r"(?<!\n)\n(?!\n)", "  \n", body)
            lines.append("")
            lines.append(body)

        # 正文之外的附件图单独附在正文后面。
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
        """Render a thread with references scoped to the exported posts."""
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
        # 先收集实际引用，再给目标楼层加锚点，普通 X 岛正文仍保持纯 Markdown。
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
        """scope: 'all' 导出全部楼层，'po' 只导出 PO（主帖始终保留）。"""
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
        """多个串拼一份：每串仍用 :meth:`build` 生成，之间用分隔线隔开。"""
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
