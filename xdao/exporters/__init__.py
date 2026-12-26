"""导出格式注册表、导出器工厂及文件处理工具。"""

from __future__ import annotations

from ..paths import (
    DirChoice,
    OutputDirNotWritable,
    choose_writable_dir,
    ensure_writable,
    fallback_dirs,
)
from ._shared import (
    ThreadData,
    derive_filename,
    fetch_image,
    guess_mime,
    iter_post_image_urls,
    markdown_images_to_xhtml,
    mime_to_ext,
    output_path,
    plain_text,
    render_filename,
    render_inline_content,
    resolve_image_url,
    sanitize_filename,
)
from .base import ExportBatch, Exporter
from .epub import EpubBuilder
from .html import HtmlBuilder
from .markdown import MarkdownBuilder
from .pdf import PdfBuilder, PdfError, find_browser, render_html_to_pdf
from .txt import TxtBuilder

# 经典版的格式下拉框沿用注册顺序。
EXPORTERS = {
    cls.key: (cls.display, cls.suffix, cls)
    for cls in (HtmlBuilder, PdfBuilder, TxtBuilder, MarkdownBuilder, EpubBuilder)
}


def create_exporter(
    format_key: str,
    client,
    progress=None,
    filename_template: str | None = None,
    image_mode: str | None = None,
    browser_path: str | None = None,
    pdf_timeout: int | None = None,
    fallback_html: bool | None = None,
    pdf_options=None,
    font_size: int | None = None,
    stop=None,
    skip_existing: bool | None = None,
    batch: bool | ExportBatch | None = None,
):
    """按格式标识创建导出器，未知格式默认使用 HTML。"""
    _, _, cls = EXPORTERS.get(format_key, EXPORTERS["html"])
    options = {
        "progress": progress,
        "filename_template": filename_template,
        "image_mode": image_mode,
        "browser_path": browser_path,
        "pdf_timeout": pdf_timeout,
        "fallback_html": fallback_html,
        "pdf_options": pdf_options,
        "font_size": font_size,
        "stop": stop,
        "skip_existing": skip_existing,
        "batch": batch,
    }
    # 仅省略 None，保留 fallback_html=False 等明确关闭的选项。
    clean = {k: v for k, v in options.items() if v is not None}
    return cls(client, **clean)


__all__ = [
    "EXPORTERS",
    "DirChoice",
    "EpubBuilder",
    "ExportBatch",
    "Exporter",
    "HtmlBuilder",
    "MarkdownBuilder",
    "OutputDirNotWritable",
    "PdfBuilder",
    "PdfError",
    "ThreadData",
    "TxtBuilder",
    "choose_writable_dir",
    "create_exporter",
    "derive_filename",
    "ensure_writable",
    "fallback_dirs",
    "fetch_image",
    "find_browser",
    "guess_mime",
    "iter_post_image_urls",
    "markdown_images_to_xhtml",
    "mime_to_ext",
    "output_path",
    "plain_text",
    "render_filename",
    "render_html_to_pdf",
    "render_inline_content",
    "resolve_image_url",
    "sanitize_filename",
]
