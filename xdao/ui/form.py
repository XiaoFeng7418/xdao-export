"""输入与格式选择、筛选条件和滚动布局。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import ttk

from .. import theme
from ..exporters import EXPORTERS
from ..post_limit import parse_post_limit
from ..widgets import Card, Divider, FlatText, SectionHeading
from .scrolling import bind_form_text, bind_scroll_area


def _pair_fields(first: tk.Widget, second: tk.Widget, *, spacing: float = 2) -> Callable[[], None]:
    """同一行的两组表单项放不下时，整体换行，避免裁掉下拉框和单位。"""
    row = first.master
    gap = theme.gap(spacing)
    row.columnconfigure(0, weight=1)
    row.columnconfigure(1, weight=1)
    first.grid(row=0, column=0, sticky="ew")
    second.grid(row=0, column=1, sticky="ew", padx=(gap, 0))

    def fit(_event: tk.Event | None = None) -> None:
        if not first.winfo_manager():
            return  # 同一位置已改为显示另一组控件。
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

    row.bind("<Configure>", fit, add="+")
    second.bind("<Map>", fit, add="+")
    second.bind("<Unmap>", fit, add="+")
    return fit


class ExportForm:
    """输入与格式选择、筛选条件和滚动布局。"""

    def _build_settings_column(self, parent: ttk.Frame) -> None:
        """创建左栏的滚动表单和固定操作栏。"""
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
        self._input_count = 0
        self._input_hint = tk.StringVar(master=self.root, value="每行一个网址或串号")
        hint = ttk.Label(heading, textvariable=self._input_hint, style="CardMuted.TLabel")
        hint.pack(side="left", fill="x", expand=True, padx=theme.gap(2))
        self._input_label = hint
        hint.bind("<Configure>", self._fit_input_hint)
        urls_field = FlatText(input_card.body, height=4, font=gui.BODY_FONT)
        urls_field.pack(fill="x", pady=(theme.gap(1.5), 0))
        self.urls_text = urls_field.text
        self.urls_text.bind("<<Modified>>", self._update_input_hint)
        bind_form_text(self.urls_text, self._start_from_input)
        self._add_context_menu(self.urls_text)

        fields = ttk.Frame(input_card.body, style="Card.TFrame")
        fields.pack(fill="x", pady=(theme.gap(2.5), 0))
        fields.columnconfigure(1, weight=1)

        def field(parent: ttk.Frame, row: int, text: str) -> ttk.Frame:
            pady = (theme.gap(1), 0) if row else (0, 0)
            label = ttk.Label(parent, text=text, style="Card.TLabel")
            label.grid(row=row, column=0, sticky="w", padx=(0, theme.gap(2)), pady=pady)
            holder = ttk.Frame(parent, style="Card.TFrame")
            holder.grid(row=row, column=1, sticky="ew", pady=pady)

            def align_label(_event: tk.Event) -> None:
                # 右边的控件换行时，标签仍对齐第一个输入框。
                first = holder.grid_slaves(row=0, column=0)
                if first and holder.grid_size()[1] > 1:
                    offset = max(0, (first[0].winfo_reqheight() - label.winfo_reqheight()) // 2)
                    label.grid_configure(sticky="nw", pady=(pady[0] + offset, 0))
                else:
                    label.grid_configure(sticky="w", pady=pady)

            holder.bind("<Configure>", align_label)
            return holder

        scope_row = field(fields, 0, "抓取范围")
        if not hasattr(self, "scope_var"):
            self.scope_var = tk.StringVar(master=self.root, value=self.settings.scope or "all")
        everyone = ttk.Radiobutton(
            scope_row, text="所有人发言", variable=self.scope_var, value="all",
            style="Segment.TRadiobutton",
        )
        author = ttk.Radiobutton(
            scope_row, text="仅 PO 发言", variable=self.scope_var, value="po",
            style="Segment.TRadiobutton",
        )
        _pair_fields(everyone, author, spacing=0.5)
        self._scope_buttons = (everyone, author)

        def clear_authors() -> None:
            self.hashes_var.set("")
            selected = author if self.scope_var.get() == "po" else everyone
            selected.after_idle(selected.focus_set)

        self._selected_authors = ttk.Label(scope_row, style="CardAccent.TLabel")
        self.clear_authors_button = ttk.Button(
            scope_row, text="清空作者", style="Card.Ghost.TButton", command=clear_authors,
        )
        self._fit_authors = _pair_fields(self._selected_authors, self.clear_authors_button, spacing=1)
        self._selected_authors.grid_remove()
        self.clear_authors_button.grid_remove()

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
        fields.bind("<Configure>", self._update_filter_label)
        advanced = ttk.Frame(fields, style="Card.TFrame")
        advanced.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(theme.gap(0.5), 0))
        advanced.columnconfigure(1, weight=1)

        # 切换字号或配色时保留尚未通过校验的输入。
        if not hasattr(self, "max_pages_var"):
            self.hashes_var = tk.StringVar(master=self.root, value=self.settings.include_hashes)
            self.max_pages_var = tk.StringVar(master=self.root, value=str(self.settings.max_pages or ""))
            self.until_thread_var = tk.StringVar(master=self.root, value=self.settings.until_thread_id or "")
            self.until_floor_var = tk.StringVar(master=self.root, value=str(self.settings.until_floor or ""))
            self.until_post_id_var = tk.StringVar(master=self.root, value=str(self.settings.until_post_id or ""))
            for var in (
                self.hashes_var, self.max_pages_var, self.until_thread_var,
                self.until_floor_var, self.until_post_id_var,
            ):
                var.trace_add("write", self._update_filter_label)

        cookie_row = field(advanced, 0, "指定饼干")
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
        self.max_pages_entry = ttk.Entry(page_group, textvariable=self.max_pages_var, font=gui.SMALL_FONT, width=5)
        self.max_pages_entry.pack(side="left", fill="x", expand=True, padx=(0, theme.gap(0.5)))
        ttk.Label(page_group, text=gui.MAX_PAGES_UNIT, style="Card.TLabel").pack(side="left")
        until_label = ttk.Label(until_group, text="截止串号" + gui.UNTIL_THREAD_ID_UNIT, style="Card.TLabel")
        self.until_thread_entry = ttk.Entry(until_group, textvariable=self.until_thread_var, font=gui.SMALL_FONT, width=9)
        _pair_fields(until_label, self.until_thread_entry, spacing=0.5)
        _pair_fields(page_group, until_group)
        post_row = field(advanced, 2, "截止楼层")
        self.until_floor_entry = ttk.Entry(post_row, textvariable=self.until_floor_var, font=gui.SMALL_FONT, width=6)
        post_group = ttk.Frame(post_row, style="Card.TFrame")
        post_label = ttk.Label(post_group, text="截止回复号", style="Card.TLabel")
        self.until_post_id_entry = ttk.Entry(
            post_group, textvariable=self.until_post_id_var, font=gui.SMALL_FONT, width=12,
        )
        _pair_fields(post_label, self.until_post_id_entry, spacing=0.5)
        _pair_fields(self.until_floor_entry, post_group)
        self.range_hint = ttk.Label(
            advanced,
            text="页数" + gui.MAX_PAGES_HINT + gui.UNTIL_THREAD_ID_HINT + "\n" + gui.POST_LIMIT_HINT,
            style="CardFaint.TLabel",
            justify="left",
        )
        self.range_hint.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(theme.gap(0.5), 0))
        gui.wrap_to_width(self.range_hint, minimum=80)
        self._advanced_panel = advanced
        self._sync_advanced_options()

        # 输出目录和缓存操作
        card_gap = theme.gap(2)
        folder_card = Card(inner, padding=theme.gap(3))
        folder_card.grid(row=1, column=0, sticky="ew", pady=(card_gap, 0))
        SectionHeading(folder_card.body, "导出目录").pack(fill="x")
        if not hasattr(self, "output_var"):
            default = self.settings.output_dir or str(Path.home() / "Documents" / "X岛备份")
            self.output_var = tk.StringVar(master=self.root, value=default)
        folder_row = ttk.Frame(folder_card.body, style="Card.TFrame")
        folder_row.pack(fill="x", pady=(theme.gap(1.25), 0))
        self._output_entry = ttk.Entry(folder_row, textvariable=self.output_var, font=gui.SMALL_FONT)
        self._output_entry.bind("<FocusOut>", self._on_output_edited)
        self._output_entry.bind("<Return>", self._on_output_edited)
        ttk.Button(
            folder_row, text="更改…", style="Secondary.TButton", command=self.choose_folder
        ).pack(side="right", padx=(theme.gap(1), 0))
        self._output_entry.pack(side="left", fill="x", expand=True)

        cache_row = ttk.Frame(folder_card.body, style="Card.TFrame")
        cache_row.pack(fill="x", pady=(theme.gap(1), 0))
        cache_info = self.cache_info_var.get() if hasattr(self, "cache_info_var") else ""
        self.cache_info_var = tk.StringVar(master=self.root, value=cache_info)
        # 优先为按钮预留空间，避免窄窗口中长路径将按钮挤出可视区域。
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

        def fit_cache(event: tk.Event) -> None:
            # 操作按钮占去一半以上宽度时放到下一行，给缓存路径留出空间。
            stacked = event.width < cache_buttons.winfo_reqwidth() * 2
            side = "bottom" if stacked else "right"
            if cache_buttons.pack_info()["side"] != side:
                cache_buttons.pack_configure(side=side, anchor="e", pady=(theme.gap(1), 0) if stacked else 0)

        cache_row.bind("<Configure>", fit_cache)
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
            # 卡片画布和外层表单的高度会滞后几轮布局，不能用它们减去已更新的输入框高度。
            if urls_field.winfo_height() != urls_field.winfo_reqheight():
                return
            # 排除筛选行及其外边距，展开时只增加滚动范围。卡片之间和底部各留一份间距。
            extra = fields.grid_bbox(0, 4, 1, 4)[3]
            rest = input_card.content_height() - urls_field.winfo_reqheight() - extra
            available = inner.master.winfo_height() - rest - folder_card.content_height() - 2 * card_gap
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
        """按非空行计数，串号的有效性在导出时检查。"""
        if event.widget.edit_modified():
            event.widget.edit_modified(False)
            count = len(self._collect_urls())
            if count == self._input_count:
                return
            self._input_count = count
            self._fit_input_hint()
            # 任务结束后仍保留上次结果，不能只看导出是否正在运行。
            if self._activity_state[0] == "待命":
                self._show_input_activity()

    def _fit_input_hint(self, _event=None) -> None:
        count = self._input_count
        if count:
            options = (f"{count} 行 · Ctrl+Enter 导出", f"{count} 行")
        else:
            options = ("每行一个网址或串号", "每行一串")
        width = self._input_label.winfo_width() - theme.gap(1)
        font = theme.font(theme.SIZE_SMALL)
        text = next(
            (value for value in options if int(self.root.tk.call("font", "measure", font, value)) <= width),
            options[-1],
        )
        if self._input_hint.get() != text:
            self._input_hint.set(text)

    def _start_from_input(self) -> None:
        if not self.is_busy() and self._collect_urls():
            self.start()

    def _scroll_area(self, parent: ttk.Frame) -> ttk.Frame:
        """返回可滚动的表单容器。

        固定画布的请求高度，避免内容撑大窗口。滚动区与底部操作栏共用 grid，
        高度不足时仅缩小滚动区。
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
        self._settings_canvas = canvas
        scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        # 预留滚动条宽度，避免换行引起布局反复变化。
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
            # 内容高度保持自适应，确保展开筛选区时能收到 Configure 事件。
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
        canvas.bind("<Map>", sync)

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
        """旧设置中存在当前格式不支持的图片模式时，说明实际处理方式。"""
        if self.current_image_mode() == "folder" and self.current_format() not in (
            "html",
            "markdown",
        ):
            self.log("「存到同名目录」只对 HTML 与 Markdown 生效，本次将内嵌图片。")

    def _sync_advanced_options(self) -> None:
        """同步筛选区和按钮上的筛选摘要。"""
        panel = getattr(self, "_advanced_panel", None)
        if panel is None:
            return
        self._update_filter_label()
        if self._advanced_options_open:
            panel.grid()
        else:
            panel.grid_remove()

    def _update_filter_label(self, *_args) -> None:
        # 指定作者优先于范围单选。保留原范围和编辑中的分隔符，仅切换可见控件。
        count = len(self.parse_hashes())
        if count:
            text = f"已选 {count} 位作者"
            if text != self._selected_authors.cget("text"):
                self._selected_authors.configure(text=text)
                self._fit_authors()
        if bool(count) != bool(self._selected_authors.winfo_manager()):
            authors = (self._selected_authors, self.clear_authors_button)
            hide, show = (self._scope_buttons, authors) if count else (authors, self._scope_buttons)
            for widget in hide:
                widget.grid_remove()
            for widget in show:
                widget.grid()
        label = "−  收起筛选与范围" if self._advanced_options_open else self._filter_summary(count)
        if label != self._advanced_toggle_var.get():
            self._advanced_toggle_var.set(label)

    def _filter_summary(self, authors: int) -> str:
        """空间不足时优先保留输入错误和页数上限，选中作者数在范围行始终可见。"""
        invalid = []
        try:
            pages = self.max_pages_limit()
        except ValueError:
            pages = 0
            invalid.append("最多页数")
        try:
            until = self.until_thread_id()
        except ValueError:
            until = None
            invalid.append("截止串号")
        targets = []
        for var, floor, name, prefix in (
            (self.until_floor_var, True, "截止楼层", "#"),
            (self.until_post_id_var, False, "截止回复号", "No."),
        ):
            try:
                value = parse_post_limit(var.get(), floor=floor)
            except ValueError:
                invalid.append(name)
            else:
                if value:
                    targets.append(f"{prefix}{value}")
        post_limit = "截止到 " + " 或 ".join(targets) if targets else ""
        error = "、".join(invalid) + "无效" if invalid else ""
        limit = f"最多 {pages} 页" if pages else ""
        cutoff = f"截止串号 {until}" if until else ""
        selected = f"已选 {authors} 位作者" if authors else ""
        bounds = " · ".join(filter(None, (error, limit, post_limit, cutoff)))
        hint = " · ".join(filter(None, (bounds, selected))) or "指定饼干、页数、截止楼层或回复号"
        title = "+  筛选与范围"
        options = [f"{title}  ·  {hint}"]
        if bounds:
            options.extend((f"{title} · {bounds}", f"+ 筛选 · {bounds}"))
        if invalid:
            if limit:
                options.append(f"+ 筛选 · 输入无效 · {limit}")
            options.extend((f"+ 筛选 · {error}", f"{title} · 输入无效"))
        elif post_limit:
            if limit:
                options.append(f"+ 筛选 · {limit} · 已设串内截止")
            options.extend((f"+ 筛选 · {post_limit}", f"{title} · 已设串内截止"))
        elif limit:
            options.extend((f"{title} · {limit}", f"+ 筛选 · {limit}", f"{title} · 已限页"))
        elif cutoff:
            options.append(f"{title} · 已设截止串号")
        elif selected:
            options.append(f"+ 筛选 · {selected}")
        width = self._advanced_toggle.master.winfo_width()
        for text in options:
            needed = self.root.tk.call("font", "measure", theme.font(theme.SIZE_SMALL), text)
            if width <= 1 or int(needed) + theme.gap(6) <= width:
                return text
        return title

    def toggle_advanced_options(self) -> None:
        """切换筛选区，重建窗口时保留展开状态。"""
        self._advanced_options_open = not self._advanced_options_open
        self._sync_advanced_options()

    def _sync_image_mode(self) -> None:
        """按导出格式更新图片选项，仅 HTML 与 Markdown 支持同名目录。"""
        from .. import gui

        format_key = self.current_format()
        enabled = format_key in gui.IMAGE_MODE_FORMATS
        keys, labels = gui.image_mode_options(format_key)
        current = self.current_image_mode()
        if current not in keys:
            # 切换格式后，原选择不可用时改为内嵌图片。
            current = "embed"
        self._image_mode_keys = keys
        self.image_mode_box.configure(values=labels, state="readonly" if enabled else "disabled")
        self.image_mode_box.current(keys.index(current))
        if not hasattr(self, "_scroll_needed"):
            return  # 首次调用时控件可能尚未创建
        if enabled:
            self.image_mode_frame.grid()
        else:
            self.image_mode_frame.grid_remove()
