"""HTML 导出器：把串渲染成单文件、可离线打开与打印的网页。"""

from __future__ import annotations

import base64
import html as html_lib
import os
import urllib.parse
from pathlib import Path

from ..client import Post, XdaoClient
from ..paths import ensure_writable
from ._shared import (
    ThreadData,
    attachment_image_urls,
    download_images,
    fetch_image,
    guess_mime,
    iter_post_image_urls,
    plain_text,
    resolve_image_url,
    render_reference_html,
    sanitize_filename,
)
from .base import Exporter

#: 正文默认字号（px）。老配置没有 ``font_size`` 时继续使用 14px；阅读器布局可独立演进。
DEFAULT_FONT_SIZE = 14


def _font_size(value, fallback: int = DEFAULT_FONT_SIZE) -> int:
    """认一下传进来的字号；非数字、0、负数一律回落默认。"""
    try:
        size = int(value)
    except (TypeError, ValueError):
        return fallback
    return size if size > 0 else fallback


def _font_px(font_size: int, base: int) -> int:
    """按正文默认字号比例缩放标题、元信息和打印样式。

    分母固定为 14，因此默认字号下保留各自的当前设计值；正文则直接使用用户字号。
    """
    return max(1, int(round(font_size * base / DEFAULT_FONT_SIZE)))


#: 正文里图片的处理方式：内嵌 / 只留链接 / 丢掉 / 存到成品旁边的同名目录。
#: ``folder`` 是 HTML 独有的：图片写成 ``<成品名>.files/`` 下的文件，正文用相对路径引用。
IMAGE_MODES = ("embed", "url", "drop", "folder")


def _image_mode(value, fallback: str = "embed") -> str:
    """认一下图片处理方式；认不出就回落默认（内嵌）。"""
    mode = str(value or "").strip().lower()
    if mode == "dir":
        mode = "folder"
    return mode if mode in IMAGE_MODES else fallback


def _style_block(body_px: int) -> str:
    """阅读器样式：舒适行宽、清晰楼层层级、自动/手动主题与打印排版。"""
    h1_px = _font_px(body_px, 22)
    sub_px = _font_px(body_px, 13)
    meta_px = _font_px(body_px, 11)
    print_px = _font_px(body_px, 13)
    return f"""  :root {{
    color-scheme: light dark;
    --page: #f3f4f6; --surface: #ffffff; --surface-alt: #f8f9fb;
    --line: #e1e4e9; --text: #1b1f24; --muted: #596372;
    --accent: #005fb8; --accent-soft: #e8f1fb; --po: #a45a08; --po-soft: #fff5e8;
    --link: #005fb8; --shadow: 0 1px 2px rgb(16 24 40 / 5%), 0 8px 24px rgb(16 24 40 / 4%);
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --page: #1e2024; --surface: #282b30; --surface-alt: #22252a;
      --line: #3a3e46; --text: #e8eaed; --muted: #aeb5bf;
      --accent: #9bbcff; --accent-soft: #263550; --po: #f0bd78; --po-soft: #382e22;
      --link: #a8c5ff; --shadow: 0 1px 2px rgb(0 0 0 / 20%), 0 8px 24px rgb(0 0 0 / 14%); }}
  }}
  :root[data-theme="light"] {{ color-scheme: light; --page: #f3f4f6; --surface: #fff;
    --surface-alt: #f8f9fb; --line: #e1e4e9; --text: #1b1f24; --muted: #596372;
    --accent: #005fb8; --accent-soft: #e8f1fb; --po: #a45a08; --po-soft: #fff5e8;
    --link: #005fb8; --shadow: 0 1px 2px rgb(16 24 40 / 5%), 0 8px 24px rgb(16 24 40 / 4%); }}
  :root[data-theme="dark"] {{ color-scheme: dark; --page: #1e2024; --surface: #282b30;
    --surface-alt: #22252a; --line: #3a3e46; --text: #e8eaed; --muted: #aeb5bf;
    --accent: #9bbcff; --accent-soft: #263550; --po: #f0bd78; --po-soft: #382e22;
    --link: #a8c5ff; --shadow: 0 1px 2px rgb(0 0 0 / 20%), 0 8px 24px rgb(0 0 0 / 14%); }}
  * {{ box-sizing: border-box; }}
  html {{ scroll-behavior: smooth; scroll-padding-top: 76px; }}
  body {{ margin: 0; background: var(--page); color: var(--text);
    font-family: "Segoe UI", "Microsoft YaHei UI", "Noto Sans CJK SC", system-ui, sans-serif;
    line-height: 1.7; text-rendering: optimizeLegibility; }}
  .wrap {{ max-width: 980px; margin: 0 auto; padding: 28px 22px 64px; }}
  h1 {{ font-size: {h1_px}px; line-height: 1.3; letter-spacing: -.025em;
    margin: 12px 0 6px; word-break: break-word; }}
  .sub {{ color: var(--muted); font-size: {sub_px}px; margin: 0 0 22px; overflow-wrap: anywhere; }}
  .reader-tools {{ position: sticky; top: 10px; z-index: 5; display: flex; flex-wrap: wrap;
    justify-content: space-between; align-items: center; gap: 8px 14px; padding: 9px 11px;
    border: 1px solid var(--line); border-radius: 12px; background: var(--surface); background: color-mix(in srgb, var(--surface) 92%, transparent);
    box-shadow: var(--shadow); backdrop-filter: blur(14px); }}
  .tool-group {{ display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }}
  .reader-tools label, .reader-tools .brand {{ color: var(--muted); font-size: {meta_px}px; }}
  .reader-tools .brand {{ margin-right: 4px; font-weight: 700; letter-spacing: .08em; }}
  button, .reader-tools a {{ min-height: 32px; border: 1px solid var(--line); border-radius: 8px;
    padding: 5px 10px; background: var(--surface); color: var(--text); font: inherit;
    font-size: {meta_px}px; text-decoration: none; cursor: pointer; }}
  button:hover, .reader-tools a:hover {{ border-color: var(--accent); color: var(--accent); }}
  button:focus-visible, a:focus-visible, input:focus-visible, img.post-img:focus-visible {{
    outline: 2px solid var(--accent); outline-offset: 2px; }}
  .reader-tools input {{ width: 84px; min-height: 32px; padding: 4px 7px; border: 1px solid var(--line);
    border-radius: 8px; background: var(--surface-alt); color: var(--text); font: inherit; }}
  .thread-index {{ margin: 18px 0 22px; padding: 12px 16px; border: 1px solid var(--line);
    border-radius: 12px; background: var(--surface); }}
  .thread-index h2 {{ margin: 0 0 8px; font-size: {sub_px}px; }}
  .thread-index ol {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(220px, 100%), 1fr));
    gap: 5px 18px; margin: 0; padding-left: 22px; }}
  a {{ color: var(--link); overflow-wrap: anywhere; }}
  .thread-title, h1 {{ overflow-wrap: anywhere; }}
  .content .quote {{ padding: .12em .45em; border-radius: .35em; background: var(--accent-soft);
    font-variant-numeric: tabular-nums; text-decoration: none; }}
  .content .quote:hover {{ text-decoration: underline; }}
  .post:target, .post:focus {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
  .thread-title {{ font-size: {h1_px}px; line-height: 1.35; margin: 28px 0 4px; }}
  section.thread + section.thread {{ border-top: 1px solid var(--line); padding-top: 10px; margin-top: 26px; }}
  article.post {{ background: var(--surface); border: 1px solid var(--line); border-left: 3px solid #aeb7c4;
    border-radius: 11px; padding: 12px 16px; margin: 9px 0; box-shadow: var(--shadow);
    break-inside: avoid; overflow-wrap: anywhere; }}
  article.post.po {{ border-left-color: var(--po); background: var(--po-soft); }}
  .meta {{ display: flex; flex-wrap: wrap; gap: 5px 9px; align-items: center;
    font-size: {meta_px}px; color: var(--muted); }}
  .floor {{ color: var(--muted); font-family: Consolas, monospace; font-variant-numeric: tabular-nums;
    padding: 1px 6px; border-radius: 5px; background: var(--surface-alt); }}
  .cookie {{ font-weight: 650; color: var(--accent); font-family: Consolas, monospace; }}
  .aname, .ptitle {{ font-weight: 600; }}
  .badge-po, .badge-admin, .badge-sage {{ display: inline-block; padding: 1px 7px; border-radius: 5px;
    color: #fff; font-weight: 700; font-size: {meta_px}px; }}
  .badge-po {{ background: #a45a08; }} .badge-admin {{ background: #b42318; }} .badge-sage {{ background: #5558a6; }}
  .time, .no {{ color: var(--muted); }}
  .content {{ margin-top: 3px; font-size: {body_px}px; word-break: break-word; white-space: normal;
    line-height: 1.85; }}
  .content br {{ display: block; content: ""; margin: .35em 0; }}
  .content blockquote {{ margin: 10px 0; padding: 7px 14px; border-left: 3px solid var(--accent);
    border-radius: 0 8px 8px 0; background: var(--accent-soft); color: var(--muted); }}
  .post-img {{ max-width: min(100%, 720px); max-height: 72vh; height: auto; display: block;
    margin: 12px 0 0; border: 1px solid var(--line); border-radius: 9px; cursor: zoom-in; }}
  dialog.lightbox {{ width: min(94vw, 1200px); max-width: 94vw; max-height: 94vh; padding: 42px 12px 12px;
    border: 1px solid var(--line); border-radius: 14px; background: var(--surface); color: var(--text); }}
  dialog.lightbox::backdrop {{ background: rgb(8 12 20 / 78%); backdrop-filter: blur(3px); }}
  .lightbox img {{ display: block; max-width: 100%; max-height: calc(94vh - 64px); margin: auto; object-fit: contain; }}
  .lightbox-close {{ position: absolute; top: 8px; right: 8px; }}
  .gallery {{ position: absolute; top: 8px; left: 8px; }}
  .gallery output {{ padding: 0 .5em; font-variant-numeric: tabular-nums; }}
  @media (max-width: 580px) {{
    html {{ scroll-padding-top: 120px; }}
    .reader-tools {{ top: 0; gap: 6px; }}
    .reader-tools .brand {{ display: none; }}
    article.post {{ padding: 10px 12px; }}
  }}
  @media (prefers-reduced-motion: reduce) {{ html {{ scroll-behavior: auto; }} }}
  @media print {{
    @page {{ margin: 16mm; }}
    :root, :root[data-theme] {{ color-scheme: light; --accent: #005fb8; --link: #005fb8;
      --accent-soft: #edf4ff; --po: #a45a08; --page: #fff; --surface: #fff; --surface-alt: #fff;
      --line: #d5d9df; --text: #1b1f24; --muted: #4a5361; --po-soft: #fff8ef; }}
    body {{ background: #fff; font-size: {print_px}px; line-height: 1.55; print-color-adjust: exact; }}
    .content {{ font-size: {print_px}px; line-height: 1.6; }}
    .reader-tools, .lightbox {{ display: none !important; }}
    .wrap {{ max-width: none; padding: 0; }}
    .thread-index {{ break-inside: avoid; }}
    article.post {{ box-shadow: none; margin: 5px 0; padding: 8px 10px; }}
    .post-img {{ max-height: 190mm; }}
  }}"""


_READER_TOOLS = """<nav class="reader-tools" aria-label="阅读工具">
  <form class="tool-group" id="floor-jump-form">
    <label for="floor-jump">跳转楼层</label>
    <input id="floor-jump" type="number" min="1" step="1" required inputmode="numeric" aria-label="楼层序号">
    <button type="submit">跳转</button>
  </form>
  <div class="tool-group"><span class="brand">XDAO ARCHIVE</span>
    <button id="theme-toggle" type="button" title="自动 / 浅色 / 深色">主题</button>
    <a href="#top">回到顶部</a>
  </div>
</nav>"""


_READER_TAIL = """<dialog class="lightbox" id="image-lightbox" aria-label="图片预览">
  <button class="lightbox-close" type="button" aria-label="关闭图片预览">关闭</button>
  <div class="gallery"><button type="button">上一张</button><output></output><button type="button">下一张</button></div>
  <img alt="">
</dialog>
<script>
(() => {
  const root = document.documentElement;
  const themeButton = document.getElementById("theme-toggle");
  const themes = { auto: "跟随系统", light: "浅色", dark: "深色" };
  function applyTheme(theme) {
    if (theme === "auto") delete root.dataset.theme;
    else root.dataset.theme = theme;
    themeButton.textContent = "主题 · " + themes[theme];
  }
  let saved;
  try { saved = localStorage.getItem("xdao-reader-theme"); } catch (_) { /* 本地文件可能禁用存储。 */ }
  applyTheme(saved === "light" || saved === "dark" ? saved : "auto");
  themeButton.addEventListener("click", () => {
    const next = { auto: "light", light: "dark", dark: "auto" }[root.dataset.theme || "auto"];
    applyTheme(next);
    try { localStorage.setItem("xdao-reader-theme", next); } catch (_) { /* 仅影响记忆主题。 */ }
  });
  const floor = document.getElementById("floor-jump");
  floor.addEventListener("input", () => floor.setCustomValidity(""));
  document.getElementById("floor-jump-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const sections = Array.from(document.querySelectorAll("section.thread"));
    const edge = event.currentTarget.closest("nav").getBoundingClientRect().bottom;
    const current = sections.find(section => section.getBoundingClientRect().bottom > edge);
    const scope = current || sections[sections.length - 1] || document;
    const posts = scope.querySelectorAll("article.post");
    const post = posts[floor.valueAsNumber - 1];
    if (!post) {
      floor.setCustomValidity(`本串共 ${posts.length} 楼`);
      floor.reportValidity();
      floor.setCustomValidity("");
      return;
    }
    post.scrollIntoView({ block: "start" });
    post.tabIndex = -1;
    post.focus({ preventScroll: true });
  });
  const dialog = document.getElementById("image-lightbox");
  if (typeof dialog.showModal !== "function") return;
  const preview = dialog.querySelector("img");
  const gallery = dialog.querySelector(".gallery");
  const images = document.querySelectorAll("img.post-img");
  gallery.hidden = images.length < 2;
  let index = 0;
  function show(i) {
    index = (i + images.length) % images.length;
    const image = images[index];
    preview.src = image.currentSrc || image.src;
    preview.alt = image.alt;
    gallery.querySelector("output").textContent = `${index + 1} / ${images.length}`;
  }
  images.forEach((image, i) => {
    image.tabIndex = 0;
    image.setAttribute("role", "button");
    image.setAttribute("aria-label", `打开图片预览 ${i + 1}`);
    image.addEventListener("click", () => { show(i); dialog.showModal(); });
    image.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); image.click(); }
    });
  });
  gallery.firstElementChild.addEventListener("click", () => show(index - 1));
  gallery.lastElementChild.addEventListener("click", () => show(index + 1));
  dialog.addEventListener("keydown", event => {
    if (event.key === "ArrowLeft") show(index - 1);
    if (event.key === "ArrowRight") show(index + 1);
  });
  dialog.querySelector(".lightbox-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", event => { if (event.target === dialog) dialog.close(); });
  dialog.addEventListener("close", () => preview.removeAttribute("src"));
})();
</script>"""


class HtmlBuilder(Exporter):
    """生成单文件 HTML（图片怎么处理由 image_mode 决定）。

    - 图片默认以 data URI 内嵌，导出的文件可以单独转发、离线打开、直接打印成 PDF。
    - ``image_mode="url"`` 只留外链、``"drop"`` 直接丢掉，大图串的体积能降一个量级。
    - ``image_mode="folder"`` 把图片写成成品旁边的 ``.files`` 目录（单文件不再单文件，
      但体积小、打开快，图片还能单独取用）；PDF 在内存里渲染，没有同名成品，退回内嵌。
    - 单张图片失败时退回原始链接，不让整个串导出失败。
    - 同一张图片在多个楼层出现只下载一次。
    """

    key = "html"
    #: 合并导出：多个串写进同一份 HTML，每串一节。
    supports_merge = True
    display = "HTML（单文件）"
    suffix = ".html"
    save_message = "正在整理并保存 HTML 文件…"

    # 内嵌图片的内存缓存上限，超过就丢弃，避免超长串把内存吃满。
    MAX_CACHE_ENTRIES = 2000

    def __init__(
        self,
        client: XdaoClient,
        progress=None,
        filename_template: str | None = None,
        **options,
    ) -> None:
        super().__init__(client, progress, filename_template, **options)
        self._image_cache: dict[str, str] = {}
        # 图片怎么处理：embed＝内嵌（默认）、url＝只留外链、drop＝丢掉、folder＝存到同名目录。
        self.image_mode = _image_mode(options.get("image_mode"))
        # 存到同名目录时要用的两个值：目录本身、目录名（正文里写相对路径用）。
        # 没经过 save()（例如 PDF 在内存里渲染 HTML）时它们是 None/空串，按内嵌处理。
        self._image_dir: Path | None = None
        self._image_rel = ""
        self._folder_names: set[str] = set()
        self._folder_serial = 0
        # 正文字号（px）：用户设的那个值；旧配置未设置时保持 14px。
        self.font_size = _font_size(options.get("font_size"))
        # 没下到的图片地址（按出现顺序）：单张失败只在日志里提一次，
        # 截到 MAX_MISSING_LOGS 条为止，剩下留到 build 结束时汇总成一句。
        self.missing_images: list[str] = []
        # 并发预取期间由 _preload_images 置位：这时进度由它统一报「已下载 x/y」，
        # embed_image 不再逐张刷 URL（六条线程交错打，日志会变成一锅粥）。
        self._preloading = False

    #: 日志里逐张列出失败图片的上限，超过就只报总数（图多的串不至于刷屏）。
    MAX_MISSING_LOGS = 10

    #: 存到目录时按 MIME 给扩展名；认不出就写 .img（浏览器多半也能按内容猜出来）。
    _IMAGE_SUFFIXES = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
    }

    # ---------- 图片 ----------

    def prepare_output(self, path: Path) -> None:
        """记下成品的落盘位置（基类的 ``save()`` 在建 build 之前调）。"""
        if self.image_mode != "folder":
            return
        folder = path.with_name(path.stem + ".files")
        self._image_dir = folder
        self._image_rel = folder.name

    def resolve_image_url(self, src: str) -> str:
        return resolve_image_url(self._client, src)

    def embed_image(self, url: str) -> str:
        """按 image_mode 给出正文里这张图的 src；返回空串表示丢掉。"""
        if not url:
            return ""
        if url.startswith("data:"):
            return url
        if self.image_mode == "drop":
            return ""
        if self.image_mode == "url":
            return url
        # 「存到同名目录」得先有落盘位置；没有（PDF 内存渲染）就退回内嵌。
        folder_mode = self.image_mode == "folder" and self._image_dir is not None
        cached = self._image_cache.get(url)
        if cached is not None:
            return cached

        if not self._preloading:
            self._notify(f"正在下载图片：{url}")
        data = fetch_image(self._client, url)
        value = ""
        if data:
            if folder_mode:
                value = self._write_image_file(url, data)
            else:
                mime = guess_mime(url, data)
                b64 = base64.b64encode(data).decode("ascii")
                value = f"data:{mime};base64,{b64}"
        if not value:
            # 下载失败（或图片存不进目录）时保留原链接；日志里前几张逐条提，再多就汇总。
            if url not in self.missing_images:
                self.missing_images.append(url)
            if len(self.missing_images) <= self.MAX_MISSING_LOGS:
                reason = "图片下载失败" if data is None else "图片存不进目录"
                self._notify(f"{reason}，已保留链接：{url}")
            value = url

        if len(self._image_cache) < self.MAX_CACHE_ENTRIES:
            self._image_cache[url] = value
        return value

    def _image_file_name(self, url: str, data: bytes) -> str:
        """给要落盘的图起个不重名的文件名（保留原名的词根，便于翻找）。"""
        mime = guess_mime(url, data)
        suffix = self._IMAGE_SUFFIXES.get(mime, ".img")
        stem = ""
        try:
            stem = Path(urllib.parse.urlsplit(url).path).stem
        except (TypeError, ValueError):
            stem = ""
        stem = sanitize_filename(stem, fallback="") if stem else ""
        if not stem:
            stem = f"img{len(self._folder_names) + 1:03d}"
        name = f"{stem}{suffix}"
        # 同名不同图（不同域名、带不同参数）会互相覆盖，加序号区分。
        while name in self._folder_names:
            self._folder_serial += 1
            name = f"{stem}-{self._folder_serial}{suffix}"
        self._folder_names.add(name)
        return name

    def _write_image_file(self, url: str, data: bytes) -> str:
        """把图片写进成品旁边的同名目录，返回正文里要用的相对路径；失败返回空串。"""
        if self._image_dir is None:
            return ""
        try:
            self._image_dir.mkdir(parents=True, exist_ok=True)
            name = self._image_file_name(url, data)
            (self._image_dir / name).write_bytes(data)
        except OSError:
            return ""
        # 相对地址一律用正斜杠，空格/中文按 URL 规则转义（浏览器才不会把空格当分隔符）。
        return urllib.parse.quote(f"{self._image_rel}/{name}", safe="/")

    def _report_missing_images(self) -> None:
        """把没下到的图片汇总成一句（失败很多时日志不再逐条刷）。"""
        count = len(self.missing_images)
        if count <= self.MAX_MISSING_LOGS:
            return
        urls = "、".join(self.missing_images[:3])
        self._notify(
            f"一共 {count} 张图片没下到，已保留原链接（逐条日志只列了前 {self.MAX_MISSING_LOGS} 张）；"
            f"前三张是：{urls}"
        )

    # ---------- 正文 ----------

    def render_content(self, content: str, po_hash: str, reference_link=None) -> str:
        """渲染一楼正文：保留换行与图片，丢弃其它标签与样式。"""
        if not content:
            return ""

        from html.parser import HTMLParser
        import re

        class _Renderer(HTMLParser):
            def __init__(self, owner: "HtmlBuilder") -> None:
                super().__init__(convert_charrefs=True)
                self.owner = owner
                self.out: list[str] = []

            def handle_starttag(self, tag, attrs) -> None:
                tag = tag.lower()
                if tag == "a" and reference_link:
                    return
                if tag == "br":
                    self.out.append("<br>")
                elif tag == "img":
                    src = dict(attrs).get("src") or ""
                    url = self.owner.resolve_image_url(src)
                    embedded = self.owner.embed_image(url)
                    if embedded:
                        self.out.append(
                            f'<img class="post-img" src="{html_lib.escape(embedded, quote=True)}" alt="图片" loading="lazy">'
                        )
                else:
                    # 其它标签不保留样式，但标签本身要转义后留作可见文本：
                    # 存档工具不该让正文里写的 <script> 这类片段凭空消失。
                    self.out.append(html_lib.escape(self.get_starttag_text() or f"<{tag}>"))

            def handle_startendtag(self, tag, attrs) -> None:
                tag = tag.lower()
                if tag == "br":
                    self.out.append("<br>")
                elif tag == "img":
                    self.handle_starttag(tag, attrs)
                else:
                    self.out.append(html_lib.escape(self.get_starttag_text() or f"<{tag}/>"))

            def handle_endtag(self, tag) -> None:
                tag = tag.lower()
                if tag in ("br", "img") or (tag == "a" and reference_link):
                    return
                self.out.append(html_lib.escape(f"</{tag}>"))

            def handle_data(self, data: str) -> None:
                self.out.append(
                    render_reference_html(data, reference_link) if reference_link else html_lib.escape(data)
                )

        renderer = _Renderer(self)
        renderer.feed(content)
        renderer.close()
        text = "".join(renderer.out)
        # 连续空行压缩，避免楼层之间出现大片空白。
        return re.sub(r"(?:\s*<br>\s*){3,}", "<br><br>", text).strip()

    def _post_meta_html(self, post: Post, is_po: bool) -> str:
        parts: list[str] = []
        if is_po:
            parts.append('<span class="badge-po">PO</span>')
        if post.admin:
            parts.append('<span class="badge-admin">红名</span>')
        if post.sage:
            parts.append('<span class="badge-sage">SAGE</span>')
        parts.append(f'<span class="cookie" title="user_hash">饼干 {html_lib.escape(post.user_hash)}</span>')
        if post.name and post.name not in ("无名氏", ""):
            parts.append(f'<span class="aname">作者 {html_lib.escape(plain_text(post.name))}</span>')
        if post.title and post.title not in ("无标题",):
            parts.append(f'<span class="ptitle">{html_lib.escape(plain_text(post.title))}</span>')
        if getattr(post, "emoji", ""):
            parts.append(f'<span class="emoji">{html_lib.escape(post.emoji)}</span>')
        parts.append(f'<span class="time">{html_lib.escape(post.now)}</span>')
        parts.append(f'<span class="no">No.{post.id}</span>')
        return "".join(parts)

    def _article_html(
        self,
        thread: ThreadData,
        post: Post,
        floor: int,
        reference_targets: dict[int, int] | None = None,
        anchor_prefix: str = "",
    ) -> str:
        """一楼成品 HTML（单串、合并、流式三条路径共用同一份，输出才对得上）。"""
        is_po = thread.is_po_post(post)
        reference_targets = reference_targets or {}
        anchor_name = f"{anchor_prefix}{post.id}" if anchor_prefix else f"p{post.id}"
        reference_link = (
            lambda post_id: (
                (f"#{anchor_prefix}{post_id}" if anchor_prefix else f"#p{post_id}")
                if post_id in reference_targets
                else ""
            )
        ) if thread.site != "xdao" else None
        body = self.render_content(post.content, thread.po_hash, reference_link)
        for url in attachment_image_urls(self._client, post):
            embedded = self.embed_image(url)
            if embedded:
                body += (
                    f'<img class="post-img" src="{html_lib.escape(embedded, quote=True)}"'
                    ' alt="图片" loading="lazy">'
                )
        cls = "post po" if is_po else "post"
        return (
            f'<article class="{cls}" id="{anchor_name}">'
            f'<header class="meta"><span class="floor">#{floor}</span>'
            f"{self._post_meta_html(post, is_po)}</header>"
            f'<div class="content">{body}</div>'
            "</article>"
        )

    @staticmethod
    def _scope_label(scope: str, include_hashes: list[str] | None) -> str:
        if include_hashes:
            return "指定饼干：" + "、".join(include_hashes)
        return "仅 PO 发言" if scope == "po" else "全部发言"

    @staticmethod
    def _heading_of(thread: ThreadData) -> str:
        title_text = plain_text(thread.title)
        heading = title_text or plain_text(thread.posts[0].content if thread.posts else "")
        return heading or f"串 {thread.thread_id}"

    def _single_head(
        self, thread: ThreadData, total: int, heading: str, scope_label: str
    ) -> str:
        style_block = _style_block(self.font_size)
        return (
            "<!DOCTYPE html>\n"
            '<html lang="zh-CN">\n'
            "<head>\n"
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{html_lib.escape(heading)}</title>\n"
            "<style>\n"
            f"{style_block}\n"
            "</style>\n"
            "</head>\n"
            "<body>\n"
            '<main class="wrap" id="top">\n'
            f"{_READER_TOOLS}\n"
            f"<h1>{html_lib.escape(heading)}</h1>\n"
            f'<div class="sub">串号 No.{thread.thread_id} · 共 {total} 楼 · '
            f'{html_lib.escape(scope_label)} · PO 饼干 '
            f'{html_lib.escape(thread.po_hash or "未知")}</div>\n'
        )

    @staticmethod
    def _single_tail() -> str:
        return f"\n</main>\n{_READER_TAIL}\n</body>\n</html>\n"

    @staticmethod
    def _section_id(thread: ThreadData, index: int) -> str:
        anchor = f"tbog-{index}-{thread.thread_id}" if thread.site == "bog" else f"t{thread.thread_id}"
        return html_lib.escape(anchor, quote=True)

    def _merged_head(self, threads: list[ThreadData], scope_label: str) -> str:
        first = plain_text(threads[0].title) or f"串 {threads[0].thread_id}"
        heading_title = f"{first} 等 {len(threads)} 个串"
        style_block = _style_block(self.font_size)
        return (
            "<!DOCTYPE html>\n"
            '<html lang="zh-CN">\n'
            "<head>\n"
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{html_lib.escape(heading_title)}</title>\n"
            "<style>\n"
            f"{style_block}\n"
            "</style>\n"
            "</head>\n"
            "<body>\n"
            '<main class="wrap" id="top">\n'
            f"{_READER_TOOLS}\n"
            f"<h1>{html_lib.escape(heading_title)}</h1>\n"
            f'<div class="sub">合并导出：共 {len(threads)} 个串 · '
            f'{html_lib.escape(scope_label)}</div>\n'
            '<nav class="thread-index" id="thread-index" aria-label="串目录">'
            '<h2>本次目录</h2><ol>'
            + "".join(
                '<li><a href="#{}">{}</a></li>'.format(
                    self._section_id(thread, index),
                    html_lib.escape(self._heading_of(thread)),
                )
                for index, thread in enumerate(threads, start=1)
            )
            + "</ol></nav>\n"
        )

    @staticmethod
    def _merged_tail() -> str:
        return f"\n</main>\n{_READER_TAIL}\n</body>\n</html>\n"

    def _merged_section(
        self,
        thread: ThreadData,
        index: int,
        scope_label: str,
        scope: str,
        include_hashes: list[str] | None,
    ) -> str:
        posts = thread.filter_posts(scope, include_hashes)
        self._preload_images(thread, posts)
        heading = self._heading_of(thread)
        anchor_prefix = f"bog-{index}-" if thread.site == "bog" else ""
        reference_targets = {post.id: post.id for post in posts}
        rows = [
            self._article_html(
                thread, post, floor, reference_targets, anchor_prefix
            )
            for floor, post in enumerate(posts, start=1)
        ]
        joined = "\n".join(rows)
        section_id = self._section_id(thread, index)
        return (
            f'<section class="thread" id="{section_id}">'
            f'<h2 class="thread-title">{index}. {html_lib.escape(heading)}</h2>'
            f'<div class="sub">串号 No.{thread.thread_id} · 共 {len(rows)} 楼 · '
            f'{html_lib.escape(scope_label)} · PO 饼干 '
            f'{html_lib.escape(thread.po_hash or "未知")}</div>'
            f"{joined}"
            "</section>"
        )

    def build(
        self,
        thread: ThreadData,
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ) -> str:
        """生成完整 HTML 文档。"""
        posts = thread.filter_posts(scope, include_hashes)
        self._preload_images(thread, posts)
        reference_targets = {post.id: post.id for post in posts}
        rows = [
            self._article_html(thread, post, floor, reference_targets)
            for floor, post in enumerate(posts, start=1)
        ]
        document = (
            self._single_head(
                thread, len(rows), self._heading_of(thread), self._scope_label(scope, include_hashes)
            )
            + "\n".join(rows)
            + self._single_tail()
        )
        self._report_missing_images()
        return document

    def build_many(
        self,
        threads: list[ThreadData],
        scope: str = "all",
        include_hashes: list[str] | None = None,
    ) -> str:
        """把多个串写进同一份 HTML（v0.21.0 合并导出）。"""
        if not threads:
            raise ValueError("合并导出至少要有一个串")
        scope_label = self._scope_label(scope, include_hashes)
        sections = [
            self._merged_section(thread, index, scope_label, scope, include_hashes)
            for index, thread in enumerate(threads, start=1)
        ]
        document = self._merged_head(threads, scope_label) + "".join(sections) + self._merged_tail()
        self._report_missing_images()
        return document

    # ---------- 流式写盘（v0.21.16） ----------

    def write_document(
        self,
        thread: ThreadData,
        scope: str,
        include_hashes: list[str] | None,
        path: Path,
    ) -> Path:
        """边渲染边把单串写进文件（与 :meth:`build` 逐字节一致）。

        图片内嵌时成品动辄上百 MB：先拼成一个大字符串再写，内存里会同时留着
        图片缓存、这段字符串、以及写盘时的编码副本（实测峰值 1.4 GB）。这里改成
        「开文件 → 逐楼写」，峰值回落到与图片缓存同量级。
        """
        posts = thread.filter_posts(scope, include_hashes)
        self._preload_images(thread, posts)
        reference_targets = {post.id: post.id for post in posts}
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                self._single_head(
                    thread,
                    len(posts),
                    self._heading_of(thread),
                    self._scope_label(scope, include_hashes),
                )
            )
            for floor, post in enumerate(posts, start=1):
                self.check_cancel()
                if floor > 1:
                    handle.write("\n")
                handle.write(self._article_html(thread, post, floor, reference_targets))
            handle.write(self._single_tail())
        self._report_missing_images()
        return path

    def write_merged(
        self,
        threads: list[ThreadData],
        scope: str,
        include_hashes: list[str] | None,
        path: Path,
    ) -> Path:
        """边渲染边写合并文档（与 :meth:`build_many` 逐字节一致）。"""
        if not threads:
            raise ValueError("合并导出至少要有一个串")
        scope_label = self._scope_label(scope, include_hashes)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(self._merged_head(threads, scope_label))
            for index, thread in enumerate(threads, start=1):
                posts = thread.filter_posts(scope, include_hashes)
                self._preload_images(thread, posts)
                heading = self._heading_of(thread)
                anchor_prefix = f"bog-{index}-" if thread.site == "bog" else ""
                reference_targets = {post.id: post.id for post in posts}
                section_id = self._section_id(thread, index)
                handle.write(
                    f'<section class="thread" id="{section_id}">'
                    f'<h2 class="thread-title">{index}. {html_lib.escape(heading)}</h2>'
                    f'<div class="sub">串号 No.{thread.thread_id} · 共 {len(posts)} 楼 · '
                    f'{html_lib.escape(scope_label)} · PO 饼干 '
                    f'{html_lib.escape(thread.po_hash or "未知")}</div>'
                )
                for floor, post in enumerate(posts, start=1):
                    self.check_cancel()
                    if floor > 1:
                        handle.write("\n")
                    handle.write(
                        self._article_html(
                            thread, post, floor, reference_targets, anchor_prefix
                        )
                    )
                handle.write("</section>")
            handle.write(self._merged_tail())
        self._report_missing_images()
        return path

    def _save_streamed(
        self,
        path: Path,
        write,
    ) -> Path:
        """先写同名 ``.part`` 再换名：取消或中途出错都不留半份成品。"""
        part = path.with_name(path.name + ".part")
        try:
            write(part)
            self.check_cancel()
            os.replace(part, path)
        finally:
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    pass
        return path

    def save(
        self,
        thread: ThreadData,
        scope: str = "all",
        output_dir: Path | str = ".",
        include_hashes: list[str] | None = None,
    ) -> Path:
        output_dir = ensure_writable(output_dir)
        existing = self.existing_output(thread, output_dir)
        if existing is not None:
            return self.reuse_existing(existing)
        if self.save_message:
            self._notify(self.save_message)
        path = self.target_path(thread, output_dir)
        self.prepare_output(path)
        return self._save_streamed(
            path, lambda target: self.write_document(thread, scope, include_hashes, target)
        )

    def save_many(
        self,
        threads: list[ThreadData],
        scope: str = "all",
        output_dir: Path | str = ".",
        include_hashes: list[str] | None = None,
    ) -> Path:
        output_dir = ensure_writable(output_dir)
        path = self.merged_path(threads, output_dir)
        if self.skip_existing and path.exists() and path.stat().st_size > 0:
            return self.reuse_existing(path)
        if self.save_message:
            self._notify(self.save_message)
        self.prepare_output(path)
        return self._save_streamed(
            path, lambda target: self.write_merged(threads, scope, include_hashes, target)
        )

    # ---------- 图片预取 ----------

    def _preload_images(self, thread: ThreadData, posts: list[Post]) -> None:
        """并发预取图片，让后续渲染阶段不必串行等待。"""
        if self.image_mode not in ("embed", "folder"):
            # 只留外链 / 丢掉图片时根本不用下载，省掉整趟网络。
            return
        # 按出现顺序去重。超出缓存容量的图片留到流式写出时处理，避免预取后立即丢弃。
        capacity = self.MAX_CACHE_ENTRIES - len(self._image_cache)
        if capacity <= 0:
            return
        wanted: dict[str, None] = {}
        for post in posts:
            for url in iter_post_image_urls(self._client, post):
                if url and url not in self._image_cache:
                    wanted[url] = None
                    if len(wanted) == capacity:
                        break
            if len(wanted) == capacity:
                break
        if not wanted:
            return

        self._preloading = True
        try:
            download_images(
                wanted,
                self.embed_image,
                self._notify,
                check_cancel=self.check_cancel,
            )
        finally:
            self._preloading = False
