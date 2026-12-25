"""监控列表和单条监控编辑窗口。"""

from __future__ import annotations

import time
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk
from typing import TYPE_CHECKING

from .. import theme, watch_list
from ..cache import SAFETY_MAX_PAGES, parse_thread_id
from ..exporters import EXPORTERS
from ..watcher import WatchTarget
from ..widgets import Card, Divider

if TYPE_CHECKING:
    from .. import gui


def _thread_label(target: WatchTarget) -> str:
    """带站点的串号已经有前缀，避免显示为「No.B岛 …」。"""
    label = target.label
    return f"No.{label}" if label.isdecimal() else label


class WatchDialog(tk.Toplevel):
    """管理监控列表及检查间隔。"""

    def __init__(self, app: "gui.App") -> None:
        from .. import gui

        super().__init__(app.root)
        gui._set_dialog_appearance(self)
        self.app = app
        self.title("监控串更新")
        scale = max(1.0, theme.font_scale())
        width = min(self.winfo_screenwidth() - theme.gap(10), theme.gap(190 * scale))
        height = min(self.winfo_screenheight() - theme.gap(20), theme.gap(130 * scale))
        self.geometry(f"{width}x{height}")
        self.minsize(min(width, theme.gap(165)), min(height, theme.gap(115)))
        self.transient(app.root)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(2)))
        outer.pack(fill="both", expand=True)

        self._heading = tk.StringVar(master=self)
        ttk.Label(outer, textvariable=self._heading, style="Section.TLabel").pack(
            anchor="w", pady=(0, theme.gap(2))
        )
        footer = ttk.Frame(outer)
        footer.pack(side="bottom", fill="x", pady=(theme.gap(2), 0))
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)
        controls = ttk.Frame(card.body, style="Card.TFrame")
        controls.pack(fill="x")
        list_io = ttk.Frame(card.body, style="Card.TFrame")
        list_io.pack(side="bottom", fill="x", pady=(theme.gap(2), 0))

        self._table = ttk.Frame(card.body, style="Card.TFrame")
        self._table.columnconfigure(0, weight=1)
        self._table.rowconfigure(0, weight=1)
        columns = ("thread", "scope", "format", "state", "checked")
        self.tree = ttk.Treeview(self._table, columns=columns, show="headings", height=6)
        self._cell_font = font.Font(root=self, font=gui.BODY_FONT)
        heading_font = font.Font(root=self, font=theme.font(theme.SIZE_SMALL, bold=True))
        self._column_widths = {}
        for key, text in zip(columns, ("串号", "范围", "格式", "状态", "最近检查"), strict=True):
            width = heading_font.measure(text) + theme.gap(6)
            self._column_widths[key] = width
            self.tree.heading(key, text=text, anchor="w")
            self.tree.column(key, width=width, minwidth=width, anchor="w", stretch=key == "state")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self._table, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(self._table, orient="horizontal", command=self.tree.xview)

        def horizontal_view(first: str, last: str) -> None:
            horizontal.set(first, last)
            if float(first) > 0 or float(last) < 1:
                horizontal.grid(row=1, column=0, sticky="ew")
            else:
                horizontal.grid_remove()

        self.tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal_view)
        self._empty = ttk.Label(
            card.body, text="暂无监控串\n从主窗口添加串，或导入监控列表。",
            style="CardMuted.TLabel", anchor="center", justify="center",
        )
        self.tree.bind("<Double-1>", lambda event: self.tree.identify_row(event.y) and self._edit_selected())
        self.tree.bind("<Return>", lambda _event: self._edit_selected())

        ttk.Button(
            controls, text="添加输入框中的串", style="Secondary.TButton", command=self._add_from_input
        ).pack(side="left")
        self._remove_button = ttk.Button(
            controls, text="移除选中", style="Card.Ghost.TButton", command=self._remove_selected
        )
        self._remove_button.pack(side="right")
        self._edit_button = ttk.Button(
            controls, text="编辑选中", style="Secondary.TButton", command=self._edit_selected
        )
        self._edit_button.pack(side="right", padx=(0, theme.gap(1.5)))
        self.tree.bind("<<TreeviewSelect>>", self._sync_selection)
        export_button = ttk.Button(
            list_io, text="导出列表", style="Secondary.TButton", command=self._export_list
        )
        import_button = ttk.Button(
            list_io, text="导入列表", style="Secondary.TButton", command=self._import_list
        )
        for button in (export_button, import_button):
            button.pack(side="right", padx=(theme.gap(1.5), 0))
        ttk.Label(
            list_io, text="有新回复时自动导出。", style="CardMuted.TLabel"
        ).pack(side="left")
        schedule = ttk.Frame(footer)
        schedule.pack(fill="x")
        ttk.Label(schedule, text="检查间隔（秒）", style="Muted.TLabel").pack(
            side="left", padx=(0, theme.gap(1))
        )
        self.interval_var = tk.StringVar(master=self, value=str(int(self.app.settings.watch_interval)))
        ttk.Entry(schedule, textvariable=self.interval_var, width=7, font=gui.BODY_FONT).pack(side="left")
        self.verify_var = tk.BooleanVar(master=self, value=self.app.settings.verify_cached)
        self._verify_button = ttk.Checkbutton(schedule, variable=self.verify_var)
        self._verify_button.pack(side="left", padx=(theme.gap(2.5), 0))
        self._cache_trace: tuple[tk.Variable, str] | None = None

        Divider(footer).pack(fill="x", pady=(theme.gap(2), theme.gap(1.5)))
        actions = ttk.Frame(footer)
        actions.pack(fill="x")
        self.toggle_button = ttk.Button(actions, text="开始监控", command=self._toggle)
        self.toggle_button.pack(side="left")
        self.status_var = tk.StringVar(master=self)
        self.status_label = ttk.Label(actions, textvariable=self.status_var, style="Muted.TLabel")
        ttk.Button(
            actions, text="立即检查一次", style="Secondary.TButton", command=self._check_now
        ).pack(side="right")
        ttk.Button(actions, text="关闭", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(0, theme.gap(1.5))
        )

        self.status_label.pack(side="left", fill="x", expand=True, padx=theme.gap(2))
        gui.wrap_to_width(self.status_label, minimum=theme.gap(20))
        self.bind("<Escape>", lambda _event: self.destroy())
        self._pending_poll: str | None = None
        self._poll()

    def destroy(self) -> None:
        if self._pending_poll:
            self.after_cancel(self._pending_poll)
            self._pending_poll = None
        self._remove_cache_trace()
        super().destroy()

    def _remove_cache_trace(self) -> None:
        if self._cache_trace is not None:
            var, token = self._cache_trace
            var.trace_remove("write", token)
            self._cache_trace = None

    def _sync_verify_state(self, *_args) -> None:
        # 切换配色或字号会重建主窗口的缓存开关。
        var = getattr(self.app, "use_cache_var", None)
        if self._cache_trace is not None and self._cache_trace[0] is not var:
            self._remove_cache_trace()
        if self._cache_trace is None and isinstance(var, tk.Variable):
            self._cache_trace = (var, var.trace_add("write", self._sync_verify_state))
        enabled = var.get() if var is not None else getattr(self.app.settings, "use_cache", True)
        text = "校验缓存末页（可能多一次请求）" if enabled else "缓存已关，每次重抓所选页"
        if self._verify_button.cget("text") != text:
            self._verify_button.configure(text=text, state="normal" if enabled else "disabled")

    # ---------- 列表维护 ----------

    def _sync_selection(self, _event=None) -> None:
        count = len(self.tree.selection())
        self._edit_button.configure(state="normal" if count == 1 else "disabled")
        self._remove_button.configure(state="normal" if count else "disabled")

    def _refresh(self) -> None:
        # 只更新有变化的行。整表删掉重建会打断键盘选择，并让横向滚动位置跳回开头。
        stale = set(self.tree.get_children())
        self._heading.set(f"监控列表 · {len(self.app.watch_targets)} 个串")
        # 空列表时把表格和两条滚动条一起隐藏，避免 Tab 仍能进入表格。
        if self.app.watch_targets and not self._table.winfo_manager():
            self._empty.pack_forget()
            self._table.pack(fill="both", expand=True, pady=(theme.gap(2), 0))
        elif not self.app.watch_targets and not self._empty.winfo_manager():
            self._table.pack_forget()
            self._empty.pack(fill="both", expand=True, pady=(theme.gap(2), 0))
        for target in self.app.watch_targets:
            _, ext, _ = EXPORTERS.get(target.format_key, EXPORTERS["html"])
            if target.include_hashes:
                scope = "指定饼干"
            elif target.scope == "po":
                scope = "仅 PO"
            else:
                scope = "全部"
            if target.max_pages:
                scope += f" · 最多 {target.max_pages} 页"
            checked = (
                time.strftime("%H:%M:%S", time.localtime(target.last_check))
                if target.last_check
                else "—"
            )
            state = "待检查" if target.state == "unknown" else target.state
            values = (_thread_label(target), scope, ext.lstrip("."), state, checked)
            iid = str(id(target))
            if iid in stale:
                stale.remove(iid)
                if self.tree.item(iid, "values") == values:
                    continue
                self.tree.item(iid, values=values)
            else:
                self.tree.insert("", "end", iid=iid, values=values)
            # 实际字宽包括 B 岛前缀及「最多 N 页」，窄屏用横向滚动保留完整值。
            for key, value in zip(self._column_widths, values, strict=True):
                width = self._cell_font.measure(value) + theme.gap(4)
                if width > self._column_widths[key]:
                    self._column_widths[key] = width
                    self.tree.column(key, width=width, minwidth=width)
        if stale:
            self.tree.delete(*stale)
        self._sync_selection()

    def _add_from_input(self) -> None:
        urls = self.app._collect_urls()
        if not urls:
            messagebox.showwarning("提示", "请先在主窗口输入串网址或串号。", parent=self)
            return
        added = 0
        for url in urls:
            if parse_thread_id(url) is None:
                continue
            if any(t.url_or_id == url for t in self.app.watch_targets):
                continue
            self.app.watch_targets.append(
                WatchTarget(
                    url_or_id=url,
                    scope=self.app.scope_var.get(),
                    format_key=self.app.current_format(),
                    include_hashes=self.app.parse_hashes(),
                    image_mode=self.app.current_image_mode(),
                    # 新增时沿用主窗口的页数上限，之后可逐条编辑。
                    max_pages=self.app.max_pages_limit(),
                )
            )
            added += 1
        self.app.persist_watch_targets()
        self._refresh()
        if not added:
            messagebox.showinfo("提示", "未添加新串。输入的串已在监控列表中，或无法识别。", parent=self)

    def _edit_selected(self) -> None:
        """编辑所选监控项的设置，保留原串号。"""
        from .. import gui

        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("提示", "请先选择要编辑的监控项。", parent=self)
            return
        if len(selected) > 1:
            return  # 回车操作与禁用的「编辑选中」按钮保持一致。
        chosen = str(selected[0])
        target = next((t for t in self.app.watch_targets if str(id(t)) == chosen), None)
        if target is None:
            return
        gui.WatchEditDialog(self, target)

    def _remove_selected(self) -> None:
        selected = {str(iid) for iid in self.tree.selection()}
        if selected:
            self.app.watch_targets = [
                t for t in self.app.watch_targets if str(id(t)) not in selected
            ]
            self.app.persist_watch_targets()
            self._refresh()
        if not self.app.watch_targets and self.app._watching:
            self._stop()

    # ---------- 列表的导入 / 导出 ----------

    def _export_list(self) -> None:
        if not self.app.watch_targets:
            messagebox.showinfo("提示", "监控列表为空，无法导出。", parent=self)
            return
        chosen = filedialog.asksaveasfilename(
            title="导出监控列表",
            parent=self,
            defaultextension=watch_list.FILE_SUFFIX,
            initialfile=watch_list.suggested_filename(),
            filetypes=[("监控列表", f"*{watch_list.FILE_SUFFIX}"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        try:
            written = watch_list.export_targets(self.app.watch_targets, chosen)
        except watch_list.WatchListError as exc:
            messagebox.showerror("导出失败", str(exc), parent=self)
            return
        self.status_var.set(f"已导出 {len(self.app.watch_targets)} 个监控串。")
        messagebox.showinfo(
            "导出完成",
            f"已导出 {len(self.app.watch_targets)} 个监控串：\n{written}",
            parent=self,
        )

    def _import_list(self) -> None:
        chosen = filedialog.askopenfilename(
            title="导入监控列表",
            parent=self,
            filetypes=[("监控列表", f"*{watch_list.FILE_SUFFIX}"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        try:
            result = watch_list.import_targets(self.app.watch_targets, chosen)
        except watch_list.WatchListError as exc:
            messagebox.showerror("导入失败", str(exc), parent=self)
            return
        if result.added:
            # 保留已有监控及其检查记录。
            self.app.watch_targets.extend(result.added)
            self.app.persist_watch_targets()
            self._refresh()
        self.status_var.set(f"导入完成：{result.summary}。")
        lines = [f"文件共 {result.total} 条，{result.summary}。"]
        if result.skipped:
            shown = result.skipped[:10]
            lines.append("")
            lines.append("跳过的条目：")
            lines.extend(f"· {who}：{reason}" for reason, who in shown)
            if len(result.skipped) > len(shown):
                lines.append(f"…另有 {len(result.skipped) - len(shown)} 条。")
        if not result.added and not result.skipped:
            lines.append("")
            lines.append("文件中没有监控项。")
        messagebox.showinfo("导入完成", "\n".join(lines), parent=self)

    # ---------- 监控开关 ----------

    def _toggle(self) -> None:
        self._stop() if self.app._watching else self._start()

    def _start(self) -> None:
        if not self.app.watch_targets:
            messagebox.showwarning("提示", "请先添加要监控的串。", parent=self)
            return
        try:
            interval = max(15.0, float(self.interval_var.get()))
        except (TypeError, ValueError):
            interval = 300.0
        self.app.settings.watch_interval = interval
        self.app.settings.verify_cached = bool(self.verify_var.get())
        self.app.persist_watch_targets()
        self.app.start_watching(interval, bool(self.verify_var.get()))
        self._sync_toggle()

    def _stop(self) -> None:
        self.app.stop_watching()
        self._sync_toggle()

    def _check_now(self) -> None:
        if not self.app.watch_targets:
            messagebox.showwarning("提示", "请先添加要监控的串。", parent=self)
            return
        self.app.settings.verify_cached = bool(self.verify_var.get())
        if self.app.check_watch_once() is False:
            return
        self._sync_toggle()
        self.status_var.set("正在检查监控列表，结果见主窗口日志。")

    def _sync_toggle(self) -> None:
        if not self.winfo_exists():
            return
        watching = self.app._watching
        stopping = getattr(self.app, "_watch_stopping", False)
        self.toggle_button.config(
            text="正在停止…" if stopping else ("停止监控" if watching else "开始监控"),
            state="disabled" if stopping else "normal",
            style="Secondary.TButton" if watching else "TButton",
        )
        self.status_label.configure(style="Accent.TLabel" if watching else "Muted.TLabel")
        state = "正在停止监控" if stopping else ("监控进行中" if watching else "监控未启动")
        self.status_var.set(state)
        self.title(f"监控串更新 · {state}")

    def _poll(self) -> None:
        # 不消费共享队列：主窗口负责把结果写进日志，这里只刷新状态列。
        if not self.winfo_exists():
            return
        self._sync_verify_state()
        self._sync_toggle()
        if self.app._watching:
            self.status_var.set(f"监控进行中（{len(self.app.watch_targets)} 个串）")
        self._refresh()
        if self._pending_poll:
            self.after_cancel(self._pending_poll)
        self._pending_poll = self.after(1500, self._poll)


class WatchEditDialog(tk.Toplevel):
    """编辑监控设置。串号只读，避免将原串的检查和导出记录关联到其他串。"""

    #: 范围三选一：(scope 字段, include_hashes 是否非空) 的组合。
    SCOPES = (("all", "全部"), ("po", "仅 PO 发言"), ("hashes", "指定饼干"))
    IMAGE_KEYS = ("embed", "url", "drop", "folder")

    def __init__(self, dialog: "WatchDialog", target: WatchTarget) -> None:
        from .. import gui

        super().__init__(dialog)
        gui._set_dialog_appearance(self)
        self.app = dialog.app
        self.list_dialog = dialog
        self.target = target
        thread = _thread_label(target)
        self.title(f"编辑监控 · {thread}")
        # 留出两行提示的位置，按钮和卡片间距只随 DPI 缩放。
        extra = max(0.0, theme.font_scale() - 1.0)
        width = min(self.winfo_screenwidth() - theme.gap(10), theme.gap(140 + 60 * extra))
        height = min(self.winfo_screenheight() - theme.gap(20), theme.gap(86 + 40 * extra))
        self.geometry(f"{width}x{height}")
        self.minsize(min(width, theme.gap(130)), min(height, theme.gap(80 + 40 * extra)))
        self.transient(dialog)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)
        body = card.body

        # 先给保存操作留位，避免大字号说明文本挤掉整行按钮。
        buttons = ttk.Frame(body, style="Card.TFrame")
        buttons.pack(side="bottom", fill="x", pady=(theme.gap(2), 0))
        ttk.Button(buttons, text="保存", command=self._save).pack(side="right")
        ttk.Button(
            buttons, text="取消", style="Secondary.TButton", command=self.destroy
        ).pack(side="right", padx=(0, theme.gap(1.5)))

        # 显示解析出的串号。
        header = ttk.Frame(body, style="Card.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text=thread, style="CardHeading.TLabel").pack(side="left")
        ttk.Label(
            header,
            text="更换串号需移除后重新添加",
            style="CardMuted.TLabel",
        ).pack(side="right")
        Divider(body).pack(fill="x", pady=(theme.gap(2), 0))

        form = ttk.Frame(body, style="Card.TFrame")
        form.pack(fill="x", pady=(theme.gap(2), 0))
        form.columnconfigure(1, weight=1)

        def label(row: int, text: str) -> None:
            ttk.Label(form, text=text, style="Card.TLabel").grid(
                row=row, column=0, sticky="w", padx=(0, theme.gap(2)), pady=(0, theme.gap(1.25))
            )

        label(0, "抓取范围")
        self.scope_box = ttk.Combobox(
            form,
            state="readonly",
            font=gui.BODY_FONT,
            values=[text for _, text in self.SCOPES],
        )
        self.scope_box.grid(row=0, column=1, sticky="ew", pady=(0, theme.gap(1.25)))
        include_hashes = bool(target.include_hashes)
        if include_hashes:
            self.scope_box.current(2)
        elif target.scope == "po":
            self.scope_box.current(1)
        else:
            self.scope_box.current(0)

        label(1, "导出格式")
        self._format_keys = list(EXPORTERS)
        self.format_box = ttk.Combobox(
            form,
            state="readonly",
            font=gui.BODY_FONT,
            values=[EXPORTERS[key][0] for key in self._format_keys],
        )
        self.format_box.grid(row=1, column=1, sticky="ew", pady=(0, theme.gap(1.25)))
        self.format_box.current(
            self._format_keys.index(target.format_key)
            if target.format_key in self._format_keys
            else 0
        )
        self.format_box.bind("<<ComboboxSelected>>", lambda _event: self._sync_image_mode())

        label(2, "图片处理")
        self._image_mode_keys = list(gui.IMAGE_MODE_KEYS)
        self.image_box = ttk.Combobox(
            form,
            state="readonly",
            font=gui.BODY_FONT,
            values=list(gui.IMAGE_MODE_LABELS),
        )
        self.image_box.grid(row=2, column=1, sticky="ew", pady=(0, theme.gap(1.25)))
        self.image_box.current(
            self.IMAGE_KEYS.index(target.image_mode)
            if target.image_mode in self.IMAGE_KEYS
            else 0
        )

        label(3, "最多页数")
        self.pages_var = tk.StringVar(master=self, value=str(target.max_pages) if target.max_pages else "")
        pages_row = ttk.Frame(form, style="Card.TFrame")
        pages_row.grid(row=3, column=1, sticky="ew")
        ttk.Entry(pages_row, textvariable=self.pages_var, width=8, font=gui.BODY_FONT).pack(side="left")
        ttk.Label(
            pages_row, text=f"留空或填 0，最多 {SAFETY_MAX_PAGES} 页", style="CardMuted.TLabel"
        ).pack(side="left", padx=(theme.gap(1.5), 0))

        note = ttk.Label(
            body,
            text="选择「指定饼干」时，将使用主窗口「筛选与范围」中填写的饼干。",
            style="CardMuted.TLabel",
            justify="left",
            wraplength=theme.gap(84),
        )
        note.pack(fill="x", pady=(theme.gap(2), 0))
        gui.wrap_to_width(note, minimum=theme.gap(60))

        self.bind("<Escape>", lambda _event: self.destroy())
        self._sync_image_mode()
        self.scope_box.focus_set()

    # ---------- 内部 ----------

    def _sync_image_mode(self) -> None:
        """按格式更新图片选项。TXT 禁用图片，PDF 和 EPUB 不支持同名目录。"""
        from .. import gui

        index = self.format_box.current()
        format_key = self._format_keys[index] if index >= 0 else "html"
        enabled = format_key in gui.IMAGE_MODE_FORMATS
        keys, labels = gui.image_mode_options(format_key)
        current = self._image_mode_keys[self.image_box.current()] if self.image_box.current() >= 0 else "embed"
        if current not in keys:
            current = "embed"
        self._image_mode_keys = keys
        self.image_box.configure(values=labels, state="readonly" if enabled else "disabled")
        self.image_box.current(keys.index(current))

    def _save(self) -> None:
        scope_key, _ = self.SCOPES[self.scope_box.current()]
        if scope_key == "hashes" and not self.app.parse_hashes():
            messagebox.showwarning(
                "提示",
                "请先在主窗口「筛选与范围」中填写「指定饼干」，然后保存监控设置。",
                parent=self,
            )
            return

        raw_pages = self.pages_var.get().strip()
        try:
            max_pages = int(raw_pages) if raw_pages else 0
        except ValueError:
            messagebox.showwarning(
                "提示", f"页数上限无效：{raw_pages}。请输入非负整数。", parent=self
            )
            return
        if max_pages < 0:
            messagebox.showwarning("提示", f"页数上限不能为负数。填 0 时最多 {SAFETY_MAX_PAGES} 页。", parent=self)
            return

        target = self.target
        target.scope = "po" if scope_key == "po" else "all"
        target.include_hashes = self.app.parse_hashes() if scope_key == "hashes" else []
        target.format_key = self._format_keys[self.format_box.current()]
        choice = self.image_box.current()
        target.image_mode = (
            self._image_mode_keys[choice] if 0 <= choice < len(self._image_mode_keys) else "embed"
        )
        target.max_pages = max_pages
        self.app.persist_watch_targets()
        self.list_dialog._refresh()
        self.destroy()
