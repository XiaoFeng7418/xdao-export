"""全局设置和输入值校验。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import filedialog, ttk

from .. import pdf_opts, theme
from ..cache import PAGE_WORKERS_MAX, parse_thread_id
from ..settings import (
    DEFAULT_EXPORT_FONT_SIZE, DEFAULT_PAGE_WORKERS, EXPORT_FONT_SIZE_MAX, EXPORT_FONT_SIZE_MIN, AppSettings,
)
from .scrolling import bind_scroll_area

_PDF_SCALE_FALLBACK = f"{pdf_opts.SCALE_DEFAULT:g}"


def _choice_key(labels: dict, keys: list, label: str) -> str:
    """把下拉框里选中的中文标签翻回取值键；认不出就取第一项（＝默认）。"""
    for key in keys:
        if labels.get(key) == label:
            return key
    return keys[0]


def _choice_text(labels: dict, key, fallback: str) -> str:
    """配置里的键翻成下拉框要显示的中文标签（配置被手改坏时退回默认项）。"""
    return labels.get(str(key or "").strip().lower(), fallback)


def _scale_text(value) -> str:
    """缩放显示成 ``1``/``0.8`` 这种短写法（配置里存的是字符串，避免浮点误差）。"""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return _PDF_SCALE_FALLBACK


def _pdf_scale_text(raw: str, fallback: str) -> str:
    """缩放：认得出来且落在允许区间就存下来，否则保留原值。

    校验借 pdf_opts 的 ``require_valid_pdf_options`` 走一遍，rules 只有一份。
    """
    text = (raw or "").strip()
    try:
        options = pdf_opts.require_valid_pdf_options(margin="", scale=text)
    except pdf_opts.PdfOptionsError:
        return fallback
    return f"{options.scale:g}"


def _pdf_margin_mm_text(raw: str, fallback: str) -> str:
    """自定义页边距：留空＝不设（用左边预设）；越界或填错则保留原值。"""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        pdf_opts.require_valid_pdf_options(margin="", margin_mm=text)
    except pdf_opts.PdfOptionsError:
        return fallback
    return text


def _pdf_page_ranges_text(raw: str, fallback: str) -> str:
    """页码范围：留空＝全部页；写错则保留原值（不让一次误输入清掉好设置）。"""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        options = pdf_opts.require_valid_pdf_options(margin="", page_ranges=text)
    except pdf_opts.PdfOptionsError:
        return fallback
    return options.page_ranges


def _max_pages_text(raw: str) -> int:
    """页数上限：留空、非数字、负数一律当"不限"（0）。

    解析只在这一处做：界面、持久化、抓取层拿到的都是同一套规则。用户把上限
    填错时不该让整趟导出失败，也不该悄悄改成某个数 —— 回落到"不限"最接近
    "没填"的原意，而且安全阀还在（见 ``xdao/cache.py`` 的 SAFETY_MAX_PAGES）。
    """
    text = str(raw or "").strip()
    if not text:
        return 0
    try:
        value = int(text)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _until_thread_text(raw: str) -> str:
    """串号截止：能解析出串号才留下原文（网址原样存），否则当没填。

    存原文而不是解析后的数字，是为了让"填网址"和"填串号"两种写法在界面上
    原样回显；解析只有 ``cache.parse_thread_id`` 一套规则。
    """
    text = str(raw or "").strip()
    # 「0」不是串号（parse_thread_id 也把 0 当无效）：按没填处理，
    # 免得存下一个 "0"，下次读回来时截止逻辑去比一个不存在的串号。
    if not text or text == "0":
        return ""
    return text if parse_thread_id(text) is not None else ""


class SettingsDialog(tk.Toplevel):
    """网络、缓存与导出设置。"""

    def __init__(self, master: tk.Tk, settings: AppSettings) -> None:
        from .. import gui

        super().__init__(master)
        gui._set_dialog_appearance(self)
        self.settings = settings
        self.saved = False
        self.title("设置")
        self.transient(master)
        self.grab_set()

        # 大字号跟着放宽，给标题栏与任务栏留空间。窗口再缩小时，各页独立滚动。
        scale = theme.font_scale()
        width = min(theme.gap(146 * scale), self.winfo_screenwidth() - theme.gap(16))
        height = min(theme.gap(120 * min(scale, 1.35)), self.winfo_screenheight() - theme.gap(24))
        self.geometry(f"{width}x{height}")
        self.minsize(min(width, theme.gap(104 * scale)), min(height, theme.gap(82)))

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)
        notebook = ttk.Notebook(outer)
        notebook.grid(row=0, column=0, sticky="nsew")
        notebook.enable_traversal()
        self._add_page(notebook, "网络", self._build_network)
        self._add_page(notebook, "缓存", self._build_cache)
        self._add_page(notebook, "导出", self._build_export)
        self._add_page(notebook, "PDF 页面", self._build_pdf)

        buttons = ttk.Frame(outer)
        buttons.grid(row=1, column=0, sticky="ew", pady=(theme.gap(3), 0))
        ttk.Button(buttons, text="保存设置", command=self._save).pack(side="right")
        ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(0, theme.gap(2))
        )
        extra = settings.extra if isinstance(settings.extra, dict) else {}
        self.prefer_classic_var = tk.BooleanVar(master=self, value=extra.get("prefer_classic") is True)
        ttk.Checkbutton(
            buttons, text="启动时优先打开经典版", variable=self.prefer_classic_var,
        ).pack(side="left")
        self.bind("<Control-s>", lambda _event: self._save())
        self.bind("<Escape>", lambda _event: self.destroy())
        notebook.focus_set()

    @staticmethod
    def _add_page(notebook: ttk.Notebook, title: str, build: Callable[[ttk.Frame], None]) -> None:
        from .. import gui

        holder = ttk.Frame(notebook, style="Card.TFrame")
        notebook.add(holder, text=title)
        canvas = tk.Canvas(
            holder, bg=gui._PAL.surface, width=1, height=1,
            highlightthickness=0, borderwidth=0, takefocus=False,
        )
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        page = ttk.Frame(canvas, style="Card.TFrame", padding=theme.gap(4))
        window = canvas.create_window(0, 0, anchor="nw", window=page)

        def sync(_event: tk.Event) -> None:
            width, height = canvas.winfo_width(), canvas.winfo_height()
            if width <= 1 or height <= 1:
                return
            canvas.itemconfigure(window, width=width)
            content = page.winfo_reqheight()
            canvas.configure(scrollregion=(0, 0, width, max(height, content)))
            if content > height:
                if not scrollbar.winfo_manager():
                    scrollbar.pack(side="right", fill="y", before=canvas)
            elif scrollbar.winfo_manager():
                scrollbar.pack_forget()

        build(page)
        page.bind("<Configure>", sync)
        canvas.bind("<Configure>", sync)
        bind_scroll_area(canvas)

    @staticmethod
    def _hint(parent: ttk.Frame, text: str) -> None:
        from .. import gui

        label = ttk.Label(
            parent, text=text, style="CardMuted.TLabel", wraplength=theme.gap(106), justify="left"
        )
        label.pack(fill="x", pady=(theme.gap(1), 0))
        gui.wrap_to_width(label)

    @staticmethod
    def _field(parent: ttk.Frame, row: int, column: int, text: str) -> ttk.Frame:
        """成对排列的输入项，标题在上，输入框与相邻行对齐。"""
        parent.columnconfigure(column, weight=1, uniform="fields")
        group = ttk.Frame(parent, style="Card.TFrame")
        group.grid(
            row=row, column=column, sticky="new",
            padx=(theme.gap(2) if column else 0, 0 if column else theme.gap(2)),
            pady=(theme.gap(2) if row else 0, 0),
        )
        ttk.Label(group, text=text, style="Card.TLabel").pack(anchor="w", pady=(0, theme.gap(1)))
        return group

    @staticmethod
    def _line(
        parent: ttk.Frame, text: str, variable: tk.StringVar, choose: Callable[[], None] | None = None,
    ) -> None:
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="x", pady=(theme.gap(2) if parent.pack_slaves() else 0, 0))
        row.columnconfigure(1, weight=1)
        ttk.Label(row, text=text, width=-11, style="CardHeading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Entry(row, textvariable=variable, font=theme.font(), width=1).grid(
            row=0, column=1, sticky="ew", padx=(theme.gap(3), 0)
        )
        if choose:
            ttk.Button(row, text="浏览…", style="Secondary.TButton", command=choose).grid(
                row=0, column=2, padx=(theme.gap(2), 0)
            )

    def _build_network(self, page: ttk.Frame) -> None:
        settings = self.settings
        self.proxy_var = tk.StringVar(master=self, value=settings.proxy)
        self._line(page, "代理地址", self.proxy_var)
        self._hint(page, "例如 http://127.0.0.1:7890。留空时优先使用环境变量，未设置则直连。")

        self.timeout_var = tk.StringVar(master=self, value=f"{settings.timeout:g}")
        self.retries_var = tk.StringVar(master=self, value=str(settings.retries))
        self.throttle_var = tk.StringVar(master=self, value=f"{settings.throttle:g}")
        self.page_workers_var = tk.StringVar(master=self, value=str(settings.page_workers))
        ttk.Separator(page).pack(fill="x", pady=theme.gap(3))
        numbers = ttk.Frame(page, style="Card.TFrame")
        numbers.pack(fill="x")
        for index, (text, variable) in enumerate(
            (
                ("请求超时（秒）", self.timeout_var),
                ("失败重试次数", self.retries_var),
                ("请求间隔（秒）", self.throttle_var),
            )
        ):
            group = self._field(numbers, index // 2, index % 2, text)
            ttk.Entry(group, textvariable=variable, font=theme.font(), width=1).pack(fill="x")
        workers = self._field(numbers, 1, 1, f"同时抓页数（1～{PAGE_WORKERS_MAX}）")
        ttk.Spinbox(
            workers, from_=1, to=PAGE_WORKERS_MAX, textvariable=self.page_workers_var,
            font=theme.font(), width=1,
        ).pack(fill="x")
        self._hint(page, "长串可将请求间隔调至 0.3～0.5 秒，降低被限流的概率。")
        self._hint(
            page, f"默认同时抓取 {DEFAULT_PAGE_WORKERS} 页。遇到限流时自动改为逐页抓取，并保存这个设置。"
        )

    def _build_cache(self, page: ttk.Frame) -> None:
        self.use_cache_var = tk.BooleanVar(master=self, value=self.settings.use_cache)
        ttk.Checkbutton(
            page, text="启用本地缓存", variable=self.use_cache_var, style="Card.TCheckbutton",
        ).pack(anchor="w")
        self._hint(page, "再次导出时复用已下载的页面和图片，中断后可以续传。")
        ttk.Separator(page).pack(fill="x", pady=(theme.gap(3), theme.gap(1)))
        self.cache_var = tk.StringVar(master=self, value=self.settings.cache_dir)
        self._line(page, "缓存目录", self.cache_var, self._choose_cache)
        self._hint(page, "留空时使用导出目录里的 .cache 文件夹。更换导出目录后，默认缓存位置也会随之改变。")

    def _build_export(self, page: ttk.Frame) -> None:
        settings = self.settings
        self.template_var = tk.StringVar(master=self, value=settings.filename_template)
        self._line(page, "文件名模板", self.template_var)
        self._hint(
            page, "{title} 标题、{id} 串号、{date} 日期、{po} PO 饼干、{count} 楼层数。\n"
            "例如 [{id}] {title}。留空时用标题，无标题时用首句。",
        )
        self.browser_var = tk.StringVar(master=self, value=settings.pdf_browser)
        self._line(page, "PDF 浏览器", self.browser_var, self._choose_browser)
        self._hint(page, "用于导出 PDF 和浏览器登录。留空时先找默认浏览器，再找 Chrome 或 Edge。")
        font_row = ttk.Frame(page, style="Card.TFrame")
        font_row.pack(fill="x", pady=(theme.gap(2), 0))
        ttk.Label(font_row, text="正文字号", width=-11, style="CardHeading.TLabel").pack(side="left")
        self.export_font_var = tk.StringVar(master=self, value=str(settings.export_font_size))
        ttk.Spinbox(
            font_row, from_=EXPORT_FONT_SIZE_MIN, to=EXPORT_FONT_SIZE_MAX,
            textvariable=self.export_font_var, width=4, font=theme.font(),
        ).pack(side="left", padx=(theme.gap(3), theme.gap(1)))
        ttk.Label(font_row, text="px", style="Card.TLabel").pack(side="left")
        self._hint(
            page, f"范围 {EXPORT_FONT_SIZE_MIN}～{EXPORT_FONT_SIZE_MAX} CSS 像素，默认 {DEFAULT_EXPORT_FONT_SIZE}。"
            "仅影响 HTML、PDF 和 EPUB。",
        )

        ttk.Separator(page).pack(fill="x", pady=theme.gap(2))
        ttk.Label(page, text="批量导出", style="CardHeading.TLabel").pack(anchor="w")
        self.skip_existing_var = tk.BooleanVar(master=self, value=settings.skip_existing)
        self.merge_export_var = tk.BooleanVar(master=self, value=settings.merge_export)
        for text, variable in (
            ("跳过已有的非空文件，接着上次的进度导出", self.skip_existing_var),
            ("合并为一个文件（不支持 EPUB）", self.merge_export_var),
        ):
            ttk.Checkbutton(page, text=text, variable=variable, style="Card.TCheckbutton").pack(
                anchor="w", pady=(theme.gap(1), 0)
            )

    def _build_pdf(self, page: ttk.Frame) -> None:
        settings = self.settings
        fields = ttk.Frame(page, style="Card.TFrame")
        fields.pack(fill="x")
        self._paper_keys = list(pdf_opts.PAPER_LABELS)
        self._orientation_keys = list(pdf_opts.ORIENTATION_LABELS)
        self._margin_keys = list(pdf_opts.MARGIN_PRESETS)
        self.pdf_paper_var = tk.StringVar(
            master=self,
            value=_choice_text(pdf_opts.PAPER_LABELS, settings.pdf_paper, pdf_opts.PAPER_LABELS["default"])
        )
        self.pdf_orientation_var = tk.StringVar(
            master=self,
            value=_choice_text(
                pdf_opts.ORIENTATION_LABELS, settings.pdf_orientation, pdf_opts.ORIENTATION_LABELS["portrait"]
            )
        )
        self.pdf_margin_var = tk.StringVar(
            master=self,
            value=_choice_text(pdf_opts.MARGIN_PRESETS, settings.pdf_margin, pdf_opts.MARGIN_PRESETS["default"])
        )
        for index, (text, variable, labels) in enumerate(
            (
                ("纸张", self.pdf_paper_var, pdf_opts.PAPER_LABELS),
                ("方向", self.pdf_orientation_var, pdf_opts.ORIENTATION_LABELS),
                ("页边距", self.pdf_margin_var, pdf_opts.MARGIN_PRESETS),
            )
        ):
            group = self._field(fields, index // 2, index % 2, text)
            ttk.Combobox(
                group, textvariable=variable, values=list(labels.values()), state="readonly",
                width=1, font=theme.font(),
            ).pack(fill="x")

        self.pdf_margin_mm_var = tk.StringVar(master=self, value=str(settings.pdf_margin_mm or ""))
        self.pdf_scale_var = tk.StringVar(master=self, value=_scale_text(settings.pdf_scale))
        self.pdf_pages_var = tk.StringVar(master=self, value=str(settings.pdf_page_ranges or ""))
        for index, (text, variable) in enumerate(
            (
                ("自定义边距（毫米）", self.pdf_margin_mm_var),
                (f"缩放（{pdf_opts.SCALE_MIN:g}～{pdf_opts.SCALE_MAX:g}）", self.pdf_scale_var),
                ("页码范围", self.pdf_pages_var),
            ), start=3,
        ):
            group = self._field(fields, index // 2, index % 2, text)
            ttk.Entry(group, textvariable=variable, width=1, font=theme.font()).pack(fill="x")
        self._hint(page, "自定义边距优先于预设。页码可填 1-3,5，留空表示全部页。")
        ttk.Separator(page).pack(fill="x", pady=theme.gap(2))
        self.pdf_background_var = tk.BooleanVar(master=self, value=bool(settings.pdf_background))
        ttk.Checkbutton(
            page, text="打印网页底色和背景图片", variable=self.pdf_background_var, style="Card.TCheckbutton",
        ).pack(anchor="w")

    def _choose_cache(self) -> None:
        chosen = filedialog.askdirectory(title="选择缓存目录", parent=self)
        if chosen:
            self.cache_var.set(chosen)

    def _choose_browser(self) -> None:
        chosen = filedialog.askopenfilename(
            title="选择浏览器可执行文件",
            parent=self,
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
        )
        if chosen:
            self.browser_var.set(chosen)

    def _save(self) -> None:
        from ..settings import DEFAULT_RETRIES, DEFAULT_THROTTLE, DEFAULT_TIMEOUT

        settings = self.settings
        settings.proxy = self.proxy_var.get().strip()
        if not isinstance(settings.extra, dict):
            settings.extra = {}
        settings.extra["prefer_classic"] = self.prefer_classic_var.get()
        settings.use_cache = bool(self.use_cache_var.get())
        settings.cache_dir = self.cache_var.get().strip()
        settings.filename_template = self.template_var.get().strip()
        settings.pdf_browser = self.browser_var.get().strip()
        # 导出的正文字号：坏值（非数字、越界）保留原值，不把好设置抹掉。
        try:
            wanted = int(float(self.export_font_var.get()))
        except (TypeError, ValueError):
            wanted = settings.export_font_size
        if EXPORT_FONT_SIZE_MIN <= wanted <= EXPORT_FONT_SIZE_MAX:
            settings.export_font_size = wanted
        settings.skip_existing = bool(self.skip_existing_var.get())
        settings.merge_export = bool(self.merge_export_var.get())
        # PDF 页面：写回的都是 pdf_opts 认得的取值键；坏值保留原值（不把好设置抹掉）。
        settings.pdf_paper = _choice_key(
            pdf_opts.PAPER_LABELS, self._paper_keys, self.pdf_paper_var.get()
        )
        settings.pdf_orientation = _choice_key(
            pdf_opts.ORIENTATION_LABELS, self._orientation_keys, self.pdf_orientation_var.get()
        )
        settings.pdf_margin = _choice_key(
            pdf_opts.MARGIN_PRESETS, self._margin_keys, self.pdf_margin_var.get()
        )
        settings.pdf_margin_mm = _pdf_margin_mm_text(
            self.pdf_margin_mm_var.get(), settings.pdf_margin_mm
        )
        settings.pdf_scale = _pdf_scale_text(self.pdf_scale_var.get(), settings.pdf_scale)
        settings.pdf_page_ranges = _pdf_page_ranges_text(
            self.pdf_pages_var.get(), settings.pdf_page_ranges
        )
        settings.pdf_background = bool(self.pdf_background_var.get())

        def _num(raw: str, fallback: float, minimum: float) -> float:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return fallback
            return value if value >= minimum else fallback

        settings.timeout = _num(self.timeout_var.get(), DEFAULT_TIMEOUT, 1.0)
        settings.throttle = _num(self.throttle_var.get(), DEFAULT_THROTTLE, 0.0)
        try:
            settings.retries = max(0, min(10, int(float(self.retries_var.get()))))
        except (TypeError, ValueError):
            settings.retries = DEFAULT_RETRIES
        # 并发抓页：填坏了就沿用原值，不要静默变成 1（用户会以为设置没保存）。
        # 这里不吃 "2.5" 这类写法：Spinbox 里给的就是整数，带小数说明填错了，
        # 静默截成 2 反而让人以为存进去的是 2.5。
        try:
            settings.page_workers = max(
                1, min(PAGE_WORKERS_MAX, int(str(self.page_workers_var.get()).strip()))
            )
        except (TypeError, ValueError):
            pass

        # v0.13.53：把写盘结果记下来 —— 写不进去时外面那句「设置已保存」就是假话。
        self.saved = bool(settings.save())
        self.destroy()
