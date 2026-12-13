"""全局设置和输入值校验。"""

from __future__ import annotations

import tkinter as tk
from tkinter import filedialog, ttk

from .. import pdf_opts, theme
from ..cache import PAGE_WORKERS_MAX, parse_thread_id
from ..settings import EXPORT_FONT_SIZE_MAX, EXPORT_FONT_SIZE_MIN, AppSettings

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
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        notebook = ttk.Notebook(outer)
        notebook.pack(fill="both", expand=True)
        notebook.enable_traversal()

        def page(title: str) -> ttk.Frame:
            frame = ttk.Frame(notebook, style="Card.TFrame", padding=theme.gap(4))
            notebook.add(frame, text=title)
            return frame

        net = page("网络")
        net.columnconfigure(1, weight=1)

        ttk.Label(net, text="代理地址", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=theme.gap(1)
        )
        self.proxy_var = tk.StringVar(value=settings.proxy)
        ttk.Entry(net, textvariable=self.proxy_var).grid(
            row=0, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1)
        )
        # 说明文字用「初始 wraplength + 跟着格子宽度换行」两层：
        # 初始值让卡片知道要多宽（不设的话会按整句宽度把窗口撑开），
        # wrap_to_width 再按实际格子宽度收窄，免得 320 比格子还宽、右侧被切。
        proxy_hint = ttk.Label(
            net,
            text="例如 http://127.0.0.1:7890；留空则读取系统环境变量，仍为空表示直连。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        proxy_hint.grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, theme.gap(1))
        )

        # 三个数字项排成一行，省一层高度（小屏上更友好）
        self.timeout_var = tk.StringVar(value=f"{settings.timeout:g}")
        self.retries_var = tk.StringVar(value=str(settings.retries))
        self.throttle_var = tk.StringVar(value=f"{settings.throttle:g}")
        self.page_workers_var = tk.StringVar(value=str(settings.page_workers))
        numbers = ttk.Frame(net, style="Card.TFrame")
        numbers.grid(row=2, column=0, columnspan=2, sticky="w", pady=theme.gap(1))
        for column, (text, variable) in enumerate(
            (
                ("请求超时（秒）", self.timeout_var),
                ("失败重试次数", self.retries_var),
                ("请求间隔（秒）", self.throttle_var),
            )
        ):
            group = ttk.Frame(numbers, style="Card.TFrame")
            group.grid(row=0, column=column, sticky="w", padx=(0, theme.gap(3)))
            ttk.Label(group, text=text, style="Card.TLabel").pack(anchor="w")
            ttk.Entry(group, textvariable=variable, width=10).pack(
                anchor="w", pady=(theme.gap(0.5), 0)
            )
        # 并发抓页跟上面三个网络项排同一行：都是「网络」这一卡片的旋钮
        workers_group = ttk.Frame(numbers, style="Card.TFrame")
        workers_group.grid(row=0, column=3, sticky="w", padx=(0, theme.gap(3)))
        ttk.Label(workers_group, text="同时抓页数", style="Card.TLabel").pack(anchor="w")
        ttk.Spinbox(
            workers_group,
            from_=1,
            to=PAGE_WORKERS_MAX,
            textvariable=self.page_workers_var,
            width=4,
        ).pack(anchor="w", pady=(theme.gap(0.5), 0))
        throttle_hint = ttk.Label(
            net,
            text="请求过密会被限流（429）；抓很长的串时把间隔调到 0.3～0.5 更稳。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        throttle_hint.grid(row=3, column=0, columnspan=2, sticky="ew")
        workers_hint = ttk.Label(
            net,
            text="同时抓页数默认 2（两页一起下，长串快将近一倍）；填 1 就是一页一页抓。"
            "真撞上限流会自动退回一页一页抓，并把这次退回记进配置。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        workers_hint.grid(row=4, column=0, columnspan=2, sticky="ew")

        cache = page("缓存")
        cache.columnconfigure(1, weight=1)

        self.use_cache_var = tk.BooleanVar(value=settings.use_cache)
        ttk.Checkbutton(
            cache,
            text="启用本地缓存（断点续传、跳过重复下载）",
            variable=self.use_cache_var,
            style="Card.TCheckbutton",
        ).grid(row=0, column=0, columnspan=2, sticky="w")

        ttk.Label(cache, text="缓存目录", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=(theme.gap(1.5), 0)
        )
        cache_row = ttk.Frame(cache, style="Card.TFrame")
        cache_row.grid(
            row=1, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=(theme.gap(1.5), 0)
        )
        self.cache_var = tk.StringVar(value=settings.cache_dir)
        ttk.Entry(cache_row, textvariable=self.cache_var).pack(side="left", fill="x", expand=True)
        ttk.Button(
            cache_row, text="…", style="Secondary.TButton", width=3, command=self._choose_cache
        ).pack(side="left", padx=(theme.gap(1), 0))
        cache_hint = ttk.Label(
            cache,
            text="留空表示放在导出目录下的 .cache，随导出目录一起迁移。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        cache_hint.grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(theme.gap(1), 0)
        )

        export = page("导出")
        export.columnconfigure(1, weight=1)

        ttk.Label(export, text="文件名模板", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=theme.gap(1)
        )
        self.template_var = tk.StringVar(value=settings.filename_template)
        ttk.Entry(export, textvariable=self.template_var).grid(
            row=0, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1)
        )
        template_hint = ttk.Label(
            export,
            text=(
                "占位符：{title} 标题、{id} 串号、{date} 导出日期、{po} PO 饼干、{count} 楼层数。\n"
                "例：[{id}] {title}。留空表示用标题，无标题时取第一句话。"
            ),
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        template_hint.grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, theme.gap(1))
        )

        ttk.Label(export, text="PDF 浏览器", style="Card.TLabel").grid(
            row=2, column=0, sticky="w", pady=theme.gap(1)
        )
        browser_row = ttk.Frame(export, style="Card.TFrame")
        browser_row.grid(row=2, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1))
        self.browser_var = tk.StringVar(value=settings.pdf_browser)
        ttk.Entry(browser_row, textvariable=self.browser_var).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(
            browser_row, text="…", style="Secondary.TButton", width=3, command=self._choose_browser
        ).pack(side="left", padx=(theme.gap(1), 0))
        browser_hint = ttk.Label(
            export,
            text="导出 PDF 和「用浏览器登录」时调用的浏览器（PDF 用无头模式渲染）。"
            "留空表示跟随系统默认浏览器，认不出来再找 Chrome 或 Edge。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        browser_hint.grid(row=3, column=0, columnspan=2, sticky="ew")

        # 导出成品使用 CSS 像素。界面字号由顶栏控制，纯文本成品没有字号设置。
        font_row = ttk.Frame(export, style="Card.TFrame")
        font_row.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(theme.gap(2), 0))
        ttk.Label(font_row, text="正文字号（CSS 像素）", style="Card.TLabel").pack(side="left")
        self.export_font_var = tk.StringVar(value=str(settings.export_font_size))
        ttk.Spinbox(
            font_row,
            from_=EXPORT_FONT_SIZE_MIN,
            to=EXPORT_FONT_SIZE_MAX,
            textvariable=self.export_font_var,
            width=4,
        ).pack(side="left", padx=(theme.gap(2), 0))
        ttk.Label(font_row, text="px", style="Card.TLabel").pack(
            side="left", padx=(theme.gap(0.5), 0)
        )
        font_hint = ttk.Label(
            export,
            text=(
                f"导出成品的正文字号（{EXPORT_FONT_SIZE_MIN}~{EXPORT_FONT_SIZE_MAX}，默认 14）。"
                "只影响 HTML / PDF / EPUB；TXT 与 Markdown 是纯文本，没有字号。"
            ),
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        font_hint.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(theme.gap(1), 0))

        # 批量断点续跑：一次贴很多串、跑到一半断了，重跑时别把前面的重做一遍。
        # 只看「同名成品已存在且非空」；监控那条路不受影响（每轮本来就要重导新回复）。
        self.skip_existing_var = tk.BooleanVar(value=settings.skip_existing)
        skip_row = ttk.Frame(export, style="Card.TFrame")
        skip_row.grid(row=6, column=0, columnspan=2, sticky="w", pady=(theme.gap(1.5), 0))
        ttk.Checkbutton(
            skip_row,
            text="成品已存在就跳过（批量断点续跑）",
            variable=self.skip_existing_var,
            style="Card.TCheckbutton",
        ).pack(side="left")

        # 合并导出：默认关闭 —— 不勾就是一个串一份文件（与旧版一致）。
        self.merge_export_var = tk.BooleanVar(value=settings.merge_export)
        merge_row = ttk.Frame(export, style="Card.TFrame")
        merge_row.grid(row=7, column=0, columnspan=2, sticky="w", pady=(theme.gap(1), 0))
        ttk.Checkbutton(
            merge_row,
            text="把这次导出的串合并成一个文件（HTML / TXT / Markdown / PDF）",
            variable=self.merge_export_var,
            style="Card.TCheckbutton",
        ).pack(side="left")

        # PDF 页面：默认「跟随网页样式」，导出效果与浏览器打印完全一致 ——
        # 老配置（没有这几个键）升级后行为不变，靠的就是这个默认值。
        pdf = page("PDF 页面")
        pdf_row = ttk.Frame(pdf, style="Card.TFrame")
        pdf_row.pack(fill="x")
        self._paper_keys = list(pdf_opts.PAPER_LABELS)
        self._orientation_keys = list(pdf_opts.ORIENTATION_LABELS)
        self._margin_keys = list(pdf_opts.MARGIN_PRESETS)

        self.pdf_paper_var = tk.StringVar(
            value=_choice_text(
                pdf_opts.PAPER_LABELS, settings.pdf_paper, pdf_opts.PAPER_LABELS["default"]
            )
        )
        self.pdf_orientation_var = tk.StringVar(
            value=_choice_text(
                pdf_opts.ORIENTATION_LABELS,
                settings.pdf_orientation,
                pdf_opts.ORIENTATION_LABELS["portrait"],
            )
        )
        self.pdf_margin_var = tk.StringVar(
            value=_choice_text(
                pdf_opts.MARGIN_PRESETS, settings.pdf_margin, pdf_opts.MARGIN_PRESETS["default"]
            )
        )
        for column, (text, variable, keys, labels, width) in enumerate(
            (
                ("纸张", self.pdf_paper_var, self._paper_keys, pdf_opts.PAPER_LABELS, 22),
                (
                    "方向",
                    self.pdf_orientation_var,
                    self._orientation_keys,
                    pdf_opts.ORIENTATION_LABELS,
                    8,
                ),
                ("页边距", self.pdf_margin_var, self._margin_keys, pdf_opts.MARGIN_PRESETS, 22),
            )
        ):
            group = ttk.Frame(pdf_row, style="Card.TFrame")
            group.grid(
                row=column // 2, column=column % 2, sticky="w",
                padx=(0, theme.gap(3)), pady=(theme.gap(1), 0),
            )
            ttk.Label(group, text=text, style="Card.TLabel").pack(anchor="w")
            ttk.Combobox(
                group,
                textvariable=variable,
                values=[labels[key] for key in keys],
                state="readonly",
                width=width,
            ).pack(anchor="w", pady=(theme.gap(0.5), 0))

        self.pdf_margin_mm_var = tk.StringVar(value=str(settings.pdf_margin_mm or ""))
        mm_group = ttk.Frame(pdf_row, style="Card.TFrame")
        mm_group.grid(row=1, column=1, sticky="w", pady=(theme.gap(1), 0))
        ttk.Label(mm_group, text="自定义边距（毫米）", style="Card.TLabel").pack(anchor="w")
        ttk.Entry(mm_group, textvariable=self.pdf_margin_mm_var, width=10).pack(
            anchor="w", pady=(theme.gap(0.5), 0)
        )

        page_row = ttk.Frame(pdf, style="Card.TFrame")
        page_row.pack(fill="x", pady=(theme.gap(1.5), 0))
        scale_group = ttk.Frame(page_row, style="Card.TFrame")
        scale_group.grid(row=0, column=0, sticky="w", padx=(0, theme.gap(3)))
        ttk.Label(
            scale_group,
            text=f"缩放（{pdf_opts.SCALE_MIN:g}～{pdf_opts.SCALE_MAX:g}）",
            style="Card.TLabel",
        ).pack(anchor="w")
        self.pdf_scale_var = tk.StringVar(value=_scale_text(settings.pdf_scale))
        ttk.Entry(scale_group, textvariable=self.pdf_scale_var, width=10).pack(
            anchor="w", pady=(theme.gap(0.5), 0)
        )

        pages_group = ttk.Frame(page_row, style="Card.TFrame")
        pages_group.grid(row=0, column=1, sticky="w")
        ttk.Label(pages_group, text="页码范围", style="Card.TLabel").pack(anchor="w")
        self.pdf_pages_var = tk.StringVar(value=str(settings.pdf_page_ranges or ""))
        ttk.Entry(pages_group, textvariable=self.pdf_pages_var, width=18).pack(
            anchor="w", pady=(theme.gap(0.5), 0)
        )

        self.pdf_background_var = tk.BooleanVar(value=bool(settings.pdf_background))
        ttk.Checkbutton(
            pdf,
            text="打印背景（网页底色与图片背景会印出来）",
            variable=self.pdf_background_var,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=(theme.gap(1.5), 0))
        pdf_hint = ttk.Label(
            pdf,
            text=(
                "「跟随网页样式」＝与浏览器打印效果一致；自定义边距留空时用左边的预设，"
                "填了以它为准；页码范围留空表示全部页。这些设置只在导出 PDF 时生效。"
            ),
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        pdf_hint.pack(fill="x", pady=(theme.gap(1), 0))

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(theme.gap(3), 0))
        ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(theme.gap(1), 0)
        )
        ttk.Button(buttons, text="保存设置", command=self._save).pack(side="right")
        self.bind("<Escape>", lambda _event: self.destroy())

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
