"""输入与格式选择、筛选条件和滚动布局。"""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import ttk

from .. import theme
from ..exporters import EXPORTERS
from ..widgets import Card, Divider, FlatText, SectionHeading
from .scrolling import bind_form_text, bind_scroll_area


def _pair_fields(first: tk.Widget, second: tk.Widget, *, spacing: float = 2) -> None:
    """同一行的两组表单项放不下时，整体换行，避免裁掉下拉框和单位。"""
    row = first.master
    gap = theme.gap(spacing)
    row.columnconfigure(0, weight=1)
    row.columnconfigure(1, weight=1)
    first.grid(row=0, column=0, sticky="ew")
    second.grid(row=0, column=1, sticky="ew", padx=(gap, 0))

    def fit(_event: tk.Event) -> None:
        info = second.grid_info()
        if not info:
            row.columnconfigure(1, weight=0)
            return
        stacked = row.winfo_width() < first.winfo_reqwidth() + second.winfo_reqwidth() + gap
        row.columnconfigure(1, weight=0 if stacked else 1)
        if int(info["row"]) != int(stacked):
            second.grid_configure(
                row=int(stacked), column=0 if stacked else 1,
                padx=0 if stacked else (gap, 0), pady=(theme.gap(1), 0) if stacked else 0,
            )

    row.bind("<Configure>", fit)
    second.bind("<Map>", fit, add="+")
    second.bind("<Unmap>", fit, add="+")


class ExportForm:
    """输入与格式选择、筛选条件和滚动布局。"""

    def _build_settings_column(self, parent: ttk.Frame) -> None:
        """左栏：输入串 → 抓取选项 → 导出目录 → 开始按钮 → 进度。

        窗口太矮时左栏可以滚动（小屏笔记本上 1366x768 很常见），
        所以内容放在 :meth:`_scroll_area` 里，而不是直接挂在 ``parent`` 上。
        """
        from .. import gui

        preferred = theme.settings_column_width()
        column = ttk.Frame(parent, width=preferred)
        column.grid(row=1, column=0, sticky="nsew", padx=(0, theme.gap(2)))
        column.grid_propagate(False)
        column.columnconfigure(0, weight=1)
        column.rowconfigure(0, weight=1)

        def fit_columns(event: tk.Event) -> None:
            # 两侧内边距和中间间隔共 10 档。小屏大字时仍给日志留出至少 44%。
            available = max(1, event.width - theme.gap(10))
            width = min(preferred, round(available * 0.56))
            if width != int(column.cget("width")):
                column.configure(width=width)

        parent.bind("<Configure>", fit_columns, add="+")

        inner = self._scroll_area(column)
        inner.columnconfigure(0, weight=1)

        # 输入和抓取范围
        input_card = Card(inner, padding=theme.gap(3))
        input_card.grid(row=0, column=0, sticky="ew")
        # 文件导入与数量提示归到标题行，长网址可以用满卡片宽度。
        heading = ttk.Frame(input_card.body, style="Card.TFrame")
        heading.pack(fill="x")
        self.load_list_button = ttk.Button(
            heading,
            text="从文件…",
            style="Secondary.TButton",
            command=self.load_thread_list,
        )
        self.load_list_button.pack(side="right")
        SectionHeading(heading, "输入串").pack(side="left")
        self._input_hint = tk.StringVar(master=self.root, value="每行一个网址或串号")
        hint = ttk.Label(heading, textvariable=self._input_hint, style="CardMuted.TLabel")
        hint.pack(side="left", fill="x", expand=True, padx=theme.gap(2))
        gui.wrap_to_width(hint, minimum=80)
        urls_field = FlatText(input_card.body, height=4, font=gui.BODY_FONT)
        urls_field.pack(fill="x", pady=(theme.gap(1.5), 0))
        self.urls_text = urls_field.text
        self.urls_text.bind("<<Modified>>", self._update_input_hint)
        bind_form_text(self.urls_text, self._start_from_input)
        self._add_context_menu(self.urls_text)

        # 高频选择留在首屏；指定饼干与精细范围收进可展开区域。
        fields = ttk.Frame(input_card.body, style="Card.TFrame")
        fields.pack(fill="x", pady=(theme.gap(2.5), 0))
        fields.columnconfigure(1, weight=1)

        def field(parent: ttk.Frame, row: int, text: str) -> ttk.Frame:
            pady = (theme.gap(1), 0) if row else (0, 0)
            ttk.Label(parent, text=text, style="Card.TLabel").grid(
                row=row, column=0, sticky="w", padx=(0, theme.gap(2)), pady=pady
            )
            holder = ttk.Frame(parent, style="Card.TFrame")
            holder.grid(row=row, column=1, sticky="ew", pady=pady)
            return holder

        scope_row = field(fields, 0, "抓取范围")
        self.scope_var = tk.StringVar(master=self.root, value=self.settings.scope or "all")
        everyone = ttk.Radiobutton(
            scope_row, text="所有人发言", variable=self.scope_var, value="all",
            style="Segment.TRadiobutton",
        )
        author = ttk.Radiobutton(
            scope_row, text="只抓 PO 发言", variable=self.scope_var, value="po",
            style="Segment.TRadiobutton",
        )
        _pair_fields(everyone, author, spacing=0.5)

        Divider(fields).grid(
            row=1, column=0, columnspan=2, sticky="ew",
            pady=(theme.gap(1.5), theme.gap(0.5)),
        )
        format_row = field(fields, 2, "导出格式")
        self._format_keys = list(EXPORTERS.keys())
        self.format_box = ttk.Combobox(
            format_row,
            state="readonly",
            font=gui.SMALL_FONT,
            width=14,
            values=[name for name, _, _ in EXPORTERS.values()],
        )
        self.format_box.current(
            self._format_keys.index(self.settings.format_key)
            if self.settings.format_key in self._format_keys
            else 0
        )
        self.format_box.bind("<<ComboboxSelected>>", lambda _e: self._sync_image_mode())

        # 图片处理方式优先与导出格式并列，系统缩放和字号叠加时自动换行。
        self.image_mode_frame = ttk.Frame(format_row, style="Card.TFrame")
        ttk.Label(self.image_mode_frame, text="图片", style="Card.TLabel").pack(side="left")
        self._image_mode_keys = ["embed", "url", "drop", "folder"]
        self.image_mode_box = ttk.Combobox(
            self.image_mode_frame,
            state="readonly",
            font=gui.SMALL_FONT,
            width=11,
            values=list(gui.IMAGE_MODE_LABELS),
        )
        self.image_mode_box.pack(side="left", fill="x", expand=True, padx=(theme.gap(1), 0))
        self.image_mode_box.current(
            self._image_mode_keys.index(self.settings.image_mode)
            if self.settings.image_mode in self._image_mode_keys
            else 0
        )
        _pair_fields(self.format_box, self.image_mode_frame)
        self._sync_image_mode()

        option_row = ttk.Frame(input_card.body, style="Card.TFrame")
        option_row.pack(fill="x", pady=(theme.gap(1), 0))
        self.use_cache_var = tk.BooleanVar(master=self.root, value=self.settings.use_cache)
        cache_checkbox = ttk.Checkbutton(
            option_row,
            text="本地缓存（断点续传）",
            variable=self.use_cache_var,
            style="Card.TCheckbutton",
        )
        self.notify_var = tk.BooleanVar(master=self.root, value=self.settings.notify)
        notify_checkbox = ttk.Checkbutton(
            option_row,
            text="监控通知",
            variable=self.notify_var,
            style="Card.TCheckbutton",
        )
        _pair_fields(cache_checkbox, notify_checkbox)

        self._advanced_toggle_var = tk.StringVar(master=self.root)
        self._advanced_toggle = ttk.Button(
            fields,
            textvariable=self._advanced_toggle_var,
            style="Card.Ghost.TButton",
            command=self.toggle_advanced_options,
        )
        self._advanced_toggle.grid(row=3, column=0, columnspan=2, sticky="w", pady=(theme.gap(0.5), 0))
        advanced = ttk.Frame(fields, style="Card.TFrame")
        advanced.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(theme.gap(0.5), 0))
        advanced.columnconfigure(1, weight=1)

        cookie_row = field(advanced, 0, "指定饼干")
        self.hashes_var = tk.StringVar(master=self.root, value=self.settings.include_hashes)
        cookie_entry = ttk.Entry(cookie_row, textvariable=self.hashes_var, font=gui.SMALL_FONT, width=10)
        self.pick_cookie_button = ttk.Button(
            cookie_row,
            text="从串中挑选…",
            style="Secondary.TButton",
            command=self.pick_cookies,
        )
        _pair_fields(cookie_entry, self.pick_cookie_button, spacing=1)

        range_row = field(advanced, 1, "最多页数")
        page_group = ttk.Frame(range_row, style="Card.TFrame")
        until_group = ttk.Frame(range_row, style="Card.TFrame")
        self.max_pages_var = tk.StringVar(master=self.root, value=str(self.settings.max_pages or ""))
        ttk.Entry(page_group, textvariable=self.max_pages_var, font=gui.SMALL_FONT, width=5).pack(
            side="left", fill="x", expand=True, padx=(0, theme.gap(0.5))
        )
        ttk.Label(page_group, text=gui.MAX_PAGES_UNIT, style="Card.TLabel").pack(side="left")
        until_label = ttk.Label(until_group, text="截止串号" + gui.UNTIL_THREAD_ID_UNIT, style="Card.TLabel")
        self.until_thread_var = tk.StringVar(master=self.root, value=self.settings.until_thread_id or "")
        until_entry = ttk.Entry(until_group, textvariable=self.until_thread_var, font=gui.SMALL_FONT, width=9)
        _pair_fields(until_label, until_entry, spacing=0.5)
        _pair_fields(page_group, until_group)
        self.range_hint = ttk.Label(
            advanced,
            text=gui.MAX_PAGES_HINT + gui.UNTIL_THREAD_ID_HINT,
            style="CardFaint.TLabel",
            justify="left",
        )
        self.range_hint.grid(row=2, column=1, sticky="ew", pady=(theme.gap(0.5), 0))
        gui.wrap_to_width(self.range_hint, minimum=200)
        self._advanced_panel = advanced
        for var in (self.hashes_var, self.max_pages_var, self.until_thread_var):
            var.trace_add("write", self._update_filter_label)
        self._sync_advanced_options()

        # 输出目录和缓存操作
        folder_card = Card(inner, padding=theme.gap(3))
        folder_card.grid(row=1, column=0, sticky="ew", pady=(theme.gap(2), 0))
        SectionHeading(folder_card.body, "导出目录").pack(fill="x")
        self.output_var = tk.StringVar(
            master=self.root, value=self.settings.output_dir or str(Path.home() / "Documents" / "X岛备份")
        )
        folder_row = ttk.Frame(folder_card.body, style="Card.TFrame")
        folder_row.pack(fill="x", pady=(theme.gap(1.25), 0))
        self._output_entry = ttk.Entry(folder_row, textvariable=self.output_var, font=gui.SMALL_FONT)
        ttk.Button(
            folder_row, text="更改…", style="Secondary.TButton", command=self.choose_folder
        ).pack(side="right", padx=(theme.gap(1), 0))
        self._output_entry.pack(side="left", fill="x", expand=True)

        cache_row = ttk.Frame(folder_card.body, style="Card.TFrame")
        cache_row.pack(fill="x", pady=(theme.gap(1), 0))
        cache_info = self.cache_info_var.get() if hasattr(self, "cache_info_var") else ""
        self.cache_info_var = tk.StringVar(master=self.root, value=cache_info)
        # 按钮先 pack：右边那块位置先占住。这一行在窄窗口里放不下「整句缓存信息
        # + 两个按钮」，要是先放标签，它会吃掉整行，把两个按钮挤到卡片外面
        # （实际运行环境 940 宽时就是这样，「打开目录」「清空缓存」都看不见、点不到）。
        cache_buttons = ttk.Frame(cache_row, style="Card.TFrame")
        cache_buttons.pack(side="right")
        ttk.Button(
            cache_buttons, text="打开目录", style="Secondary.TButton", command=self.open_folder
        ).pack(side="right")
        ttk.Button(
            cache_buttons,
            text="清空缓存",
            style="Card.Ghost.TButton",
            command=self.clear_cache,
        ).pack(side="right", padx=(0, theme.gap(1)))
        # 剩下的宽度才是标签的：给它一个保守的初始换行宽度，再跟着实际宽度走，
        # 缓存目录再长也能整个看到（换行，而不是被切掉）。
        self.cache_label = ttk.Label(
            cache_row,
            textvariable=self.cache_info_var,
            style="CardFaint.TLabel",
            justify="left",
            wraplength=theme.gap(50),
        )
        self.cache_label.pack(side="left", fill="x", expand=True)
        gui.wrap_to_width(self.cache_label, minimum=80)

        def fit_input(_event: tk.Event) -> None:
            # 卡片和内嵌画布依次更新尺寸，避免拿新输入框与旧表单的高度相减。
            if urls_field.winfo_height() != urls_field.winfo_reqheight():
                return
            # 按收起筛选时的其余控件高度计算，展开仅增加滚动范围，不推移开关。
            # grid_bbox 包括筛选行的外边距，收起时该行高度自动变为零。
            extra = fields.grid_bbox(0, 4, 1, 4)[3]
            rest = inner.winfo_reqheight() - urls_field.winfo_reqheight() - extra
            available = inner.master.winfo_height() - rest - theme.gap(2)
            urls_field.fit_height(available, max_lines=12)

        inner.bind("<Configure>", fit_input, add="+")
        inner.master.bind("<Configure>", fit_input, add="+")
        bind_scroll_area(inner.master)

        # 固定操作栏独立于滚动区。
        footer = ttk.Frame(column)
        footer.grid(row=1, column=0, sticky="ew", pady=(theme.gap(2), 0))
        button_row = ttk.Frame(footer)
        button_row.pack(fill="x")
        self.start_button = ttk.Button(button_row, text="开始导出", command=self.start)
        self.start_button.pack(side="left", fill="x", expand=True)
        self.retry_button = ttk.Button(
            button_row,
            text="重试失败项",
            style="Secondary.TButton",
            command=self.retry_failed,
            state="normal" if self._last_failed else "disabled",
        )
        self.retry_button.pack(side="left", padx=(theme.gap(1), 0))

    def _update_input_hint(self, event: tk.Event) -> None:
        """与实际导出使用相同的非空行规则，避免把无效行数误称为有效串数。"""
        if event.widget.edit_modified():
            event.widget.edit_modified(False)
            count = len(self._collect_urls())
            self._input_hint.set(f"已输入 {count} 行 · Ctrl+Enter 导出" if count else "每行一个网址或串号")

    def _start_from_input(self) -> None:
        if not self.is_busy() and self._collect_urls():
            self.start()

    def _scroll_area(self, parent: ttk.Frame) -> ttk.Frame:
        """造一个"装不下就滚动"的纵向容器，返回可往里塞内容的内层 Frame。

        用法：``inner = self._scroll_area(column)``，然后往 ``inner`` 里 grid 内容。

        画布高度写死（不跟着内容走）是关键：``tk.Canvas`` 的"请求高度"会跟着
        内嵌窗口的实际高度跑，一旦跟着内容长高，父容器就会被撑成内容那么高，
        左边栏不再滚动、右边日志栏还会被挤成一条缝。高度固定后行为才可预期。

        用 ``grid`` 不用 ``pack``：调用方（左栏）的底部按钮区也是 ``grid`` 进来的，
        同一个容器里两种布局管理器各画各的 —— 曾经因此在最小窗口下把
        「开始导出」压在导出目录卡片上，缓存那一行永远看不到。``row=0`` 配
        ``column.rowconfigure(0, weight=1)`` 才能让滚动区真的让出底部按钮的高度。
        """
        from .. import gui

        holder = ttk.Frame(parent)
        holder.grid(row=0, column=0, sticky="nsew")
        canvas = tk.Canvas(
            holder,
            bg=gui._PAL.bg,
            highlightthickness=0,
            borderwidth=0,
            takefocus=False,
            width=theme.settings_column_width(),
            height=theme.SETTINGS_VIEWPORT_HEIGHT,
        )
        scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        # 留出滚动条位置，避免显示滚动条时字段换行、输入框变矮又触发滚动条消失。
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        holder.columnconfigure(1, minsize=scroll.winfo_reqwidth() + theme.gap(1))
        canvas.grid(row=0, column=0, sticky="nsew")
        inner = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, anchor="nw", window=inner)
        canvas.configure(yscrollcommand=scroll.set)
        self._scroll_needed = False

        def sync(_event=None) -> None:
            width = canvas.winfo_width()
            height = canvas.winfo_height()
            content = inner.winfo_reqheight()
            if width > 1:
                canvas.itemconfigure(window, width=width)
            # 不给内容锁死高度，否则折叠区展开后 Tk 不会再发 Configure。
            # 画布只负责视口，额外空白用 scrollregion 补齐。
            canvas.configure(scrollregion=(0, 0, width, max(content, height)))
            needed = height > 1 and content > height + 1
            if needed != self._scroll_needed:
                self._scroll_needed = needed
                if needed:
                    scroll.grid(row=0, column=1, sticky="nse")
                else:
                    scroll.grid_remove()

        inner.bind("<Configure>", sync)
        canvas.bind("<Configure>", sync)

        return inner

    # ---------- 配置读写 ----------

    def current_format(self) -> str:
        index = self.format_box.current()
        if 0 <= index < len(self._format_keys):
            return self._format_keys[index]
        return "html"

    def current_image_mode(self) -> str:
        index = self.image_mode_box.current()
        if 0 <= index < len(self._image_mode_keys):
            return self._image_mode_keys[index]
        return "embed"

    def _log_image_mode_note(self) -> None:
        """「存到同名目录」只有 HTML 与 Markdown 能真落盘：其它格式按内嵌处理，日志里说一句。

        下拉框里四个选项对所有带图格式都露着（不按格式变来变去，好理解），
        所以选错了不报错，只在开跑时告诉用户这一次实际是怎么处理的。
        """
        if self.current_image_mode() == "folder" and self.current_format() not in (
            "html",
            "markdown",
        ):
            self.log("「存到同名目录」只对 HTML 与 Markdown 生效，这次按内嵌处理。")

    def _sync_advanced_options(self) -> None:
        """同步精细筛选区的可见状态与可读展开提示。"""
        panel = getattr(self, "_advanced_panel", None)
        if panel is None:
            return
        self._update_filter_label()
        if self._advanced_options_open:
            panel.grid()
        else:
            panel.grid_remove()

    def _update_filter_label(self, *_args) -> None:
        if self._advanced_options_open:
            label = "−  收起筛选与范围"
        else:
            active = [title for title, var in (
                ("指定饼干", self.hashes_var), ("页数", self.max_pages_var), ("截止串号", self.until_thread_var),
            ) if var.get().strip() not in ("", "0")]
            hint = "已启用 " + "、".join(active) if active else "指定饼干、页数、截止串号"
            label = f"+  筛选与范围  ·  {hint}"
        self._advanced_toggle_var.set(label)

    def toggle_advanced_options(self) -> None:
        """展开或收起低频筛选项；换肤或字号重绘时保留用户当前选择。"""
        self._advanced_options_open = not self._advanced_options_open
        self._sync_advanced_options()

    def _sync_image_mode(self) -> None:
        """图片模式对 HTML / PDF / EPUB 有意义：选它们时露出来，其它格式收起来。

        「存到同名目录」只在 HTML 与 Markdown 下露出来（见 :func:`image_mode_options`）：
        这两种格式真的能落盘同名目录，PDF 在内存里渲染、EPUB 是 zip，露出来也是白选。
        """
        from .. import gui

        format_key = self.current_format()
        enabled = format_key in gui.IMAGE_MODE_FORMATS
        keys, labels = gui.image_mode_options(format_key)
        current = self.current_image_mode()
        if current not in keys:
            # 换到不认「同名目录」的格式时自动退回「内嵌图片」，别留一个选中却不生效的值。
            current = "embed"
        self._image_mode_keys = keys
        self.image_mode_box.configure(values=labels, state="readonly" if enabled else "disabled")
        self.image_mode_box.current(keys.index(current))
        if not hasattr(self, "_scroll_needed"):
            return  # 界面还没搭完（构造过程中会调用一次）
        if enabled:
            self.image_mode_frame.grid()
        else:
            self.image_mode_frame.grid_remove()
