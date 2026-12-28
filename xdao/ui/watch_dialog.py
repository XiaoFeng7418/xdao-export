"""监控列表和单条监控编辑窗口。"""

from __future__ import annotations

import time
import tkinter as tk
from dataclasses import fields
from tkinter import filedialog, font, messagebox, ttk
from typing import TYPE_CHECKING

from .. import theme, watch_list
from ..cache import SAFETY_MAX_PAGES, filter_until_thread_id
from ..exporters import EXPORTERS
from ..post_limit import parse_post_limit
from ..settings import normalize_watch_interval
from ..watcher import WatchTarget, target_key
from ..widgets import Card, Divider
from .settings import _max_pages_text
from .watch import interval_text

if TYPE_CHECKING:
    from .. import gui


def _thread_label(target: WatchTarget) -> str:
    """带站点的串号已经有前缀，避免显示为「No.B岛 …」。"""
    label = target.label
    return f"No.{label}" if label.isdecimal() else label


class WatchDialog(tk.Toplevel):
    """管理监控列表及检查间隔。"""

    _SAVE_FAILED = "保存失败，修改仅在当前窗口有效。"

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
        self._image_names = dict(zip(gui.IMAGE_MODE_KEYS, gui.IMAGE_MODE_LABELS, strict=True))
        self._columns = ("thread", "scope", "format", "image", "state", "checked", "hashes")
        self._show_hashes = False
        self.tree = ttk.Treeview(
            self._table, columns=self._columns, displaycolumns=self._columns[:-1], show="headings", height=6
        )
        self._cell_font = font.Font(root=self, font=gui.BODY_FONT)
        heading_font = font.Font(root=self, font=theme.font(theme.SIZE_SMALL, bold=True))
        self._row_widths: dict[str, tuple[int, ...]] = {}
        self._heading_widths = {}
        headings = ("串号", "范围", "格式", "图片设置", "状态", "最近检查", "指定饼干")
        for key, text in zip(self._columns, headings, strict=True):
            width = heading_font.measure(text) + theme.gap(6)
            self._heading_widths[key] = width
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
            card.body,
            text="暂无监控串\n在主窗口输入网址或串号，回到这里点「添加输入框中的串」。\n已有监控列表可直接导入。",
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
        self._unsaved = False
        self._list_note = ttk.Label(list_io, style="CardMuted.TLabel")
        self._show_list_note()
        self._list_note.pack(side="left", fill="x", expand=True)
        gui.wrap_to_width(self._list_note, minimum=theme.gap(20))
        schedule = ttk.Frame(footer)
        schedule.pack(fill="x")
        ttk.Label(schedule, text="检查间隔（秒）", style="Muted.TLabel").pack(
            side="left", padx=(0, theme.gap(1))
        )
        interval = normalize_watch_interval(self.app.settings.watch_interval)
        self.interval_var = tk.StringVar(master=self, value=interval_text(interval))
        self._interval_entry = ttk.Entry(schedule, textvariable=self.interval_var, width=9, font=gui.BODY_FONT)
        self._interval_entry.pack(side="left")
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
        locked = self.app._watching or getattr(self.app, "_watch_stopping", False)
        use_cache = var.get() if var is not None else getattr(self.app.settings, "use_cache", True)
        enabled = use_cache and not locked
        if locked:
            text = "缓存设置在下次启动监控时生效"
        else:
            text = "校验缓存末页（可能多一次请求）" if enabled else "缓存已关，每次重抓所选页"
        if self._verify_button.cget("text") != text:
            self._verify_button.configure(text=text, state="normal" if enabled else "disabled")

    # ---------- 列表维护 ----------

    def _sync_selection(self, _event=None) -> None:
        count = len(self.tree.selection())
        self._edit_button.configure(state="normal" if count == 1 else "disabled")
        self._remove_button.configure(state="normal" if count else "disabled")

    def _refresh(self) -> None:
        from .. import gui

        # 只更新有变化的行。整表删掉重建会打断键盘选择，并让横向滚动位置跳回开头。
        stale = set(self.tree.get_children())
        changed = False
        show_hashes = False
        self._heading.set(f"监控列表 · {len(self.app.watch_targets)} 项")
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
                show_hashes = True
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
            image = self._image_names.get(target.image_mode, target.image_mode)
            if target.format_key not in gui.IMAGE_MODE_FORMATS:
                image = f"不适用（{image}）"
            hashes = ", ".join(target.include_hashes) or "—"
            values = (_thread_label(target), scope, ext.lstrip("."), image, state, checked, hashes)
            iid = str(id(target))
            if iid in stale:
                stale.remove(iid)
                if self.tree.item(iid, "values") == values:
                    continue
                self.tree.item(iid, values=values)
            else:
                self.tree.insert("", "end", iid=iid, values=values)
            changed = True
            self._row_widths[iid] = tuple(self._cell_font.measure(value) + theme.gap(4) for value in values)
        if stale:
            self.tree.delete(*stale)
            for iid in stale:
                self._row_widths.pop(iid, None)
        if show_hashes != self._show_hashes:
            self._show_hashes = show_hashes
            self.tree.configure(displaycolumns=self._columns if show_hashes else self._columns[:-1])
        if changed or stale:
            # 删除或编辑长饼干列表后收回空白列宽，未变化的行沿用已测量的字宽。
            for index, key in enumerate(self._columns):
                widest = max((row[index] for row in self._row_widths.values()), default=0)
                width = max(widest, self._heading_widths[key])
                if width != self.tree.column(key, "minwidth"):
                    self.tree.column(key, width=width, minwidth=width)
        self._sync_selection()

    def _show_list_note(self, note: str = "") -> None:
        if self._unsaved:
            note = (note + "。" if note else "") + self._SAVE_FAILED
        self._list_note.configure(text=note or "有新回复时自动导出。")

    def _save_list(self, note: str = "") -> bool:
        self._unsaved = self.app.persist_watch_targets() is False
        self._show_list_note(note)
        self.app.refresh_watch_status()
        self._refresh()
        return not self._unsaved

    def _list_locked(self, parent: tk.Misc) -> bool:
        # 后台使用启动时复制的列表，列表中的对象仍与界面共享。
        if getattr(self.app, "_watch_stopping", False):
            text = "监控正在停止，请稍后再修改列表。"
        elif self.app._watching:
            text = "请先停止监控或等本次检查结束，再修改列表。"
        else:
            return False
        messagebox.showinfo("监控列表", text, parent=parent)
        return True

    def _add_from_input(self) -> None:
        from .. import gui

        if self._list_locked(self):
            return
        urls = self.app._collect_urls()
        if not urls:
            messagebox.showwarning("提示", "请先在主窗口输入串网址或串号。", parent=self)
            return
        limits = gui.App.validate_export_range(self.app, parent=self)
        if limits is None:
            return
        max_pages, until = limits
        urls, skipped = filter_until_thread_id(urls, until)
        if not urls:
            messagebox.showwarning(
                "没有可添加的串",
                f"所有串号均大于截止串号 {until}。请在主窗口调大或清空「截止串号」后重试。",
                parent=self,
            )
            return
        skipped_note = f"按截止串号 {until} 跳过 {len(skipped)} 项。" if skipped else ""
        known = {target_key(item) for item in self.app.watch_targets}
        added = []
        duplicates = 0
        invalid = 0
        scope = self.app.scope_var.get()
        format_key = self.app.current_format()
        hashes = self.app.parse_hashes()
        image_mode = self.app.current_image_mode()
        for url in urls:
            target = WatchTarget(
                url_or_id=url, scope=scope, format_key=format_key,
                include_hashes=list(hashes), image_mode=image_mode, max_pages=max_pages,
            )
            if target.thread_id is None:
                invalid += 1
                continue
            key = target_key(target)
            if key in known:
                duplicates += 1
                continue
            known.add(key)
            added.append(target)
        parts = [f"已添加 {len(added)} 项"]
        if invalid:
            parts.append(f"未识别 {invalid} 项")
        if duplicates:
            parts.append(f"重复 {duplicates} 项")
        note = " · ".join(parts)
        if not added:
            self._show_list_note(note)
            text = "列表中已有相同设置的监控项。" if duplicates else "未识别出串号，请检查主窗口中的输入。"
            if invalid and (duplicates or skipped):
                text = f"{'，'.join(parts)}。请检查主窗口中的输入。"
            messagebox.showinfo("提示", skipped_note + text, parent=self)
            return
        self.app.watch_targets.extend(added)
        saved = self._save_list(note)
        try:
            manual_limit = parse_post_limit(self.app.until_floor_var.get(), floor=True) or parse_post_limit(
                self.app.until_post_id_var.get(), floor=False,
            )
        except ValueError:
            manual_limit = True
        if manual_limit:
            skipped_note += "监控不使用截止楼层和截止回复号，仍会检查后续更新。"
        if skipped_note:
            message = f"{'，'.join(parts)}。{skipped_note}"
            messagebox.showinfo("监控列表", message if saved else message + self._SAVE_FAILED, parent=self)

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
        if not selected:
            return
        remaining = [t for t in self.app.watch_targets if str(id(t)) not in selected]
        if not remaining and self.app._watching:
            self._stop()
        elif self._list_locked(self):
            return
        self.app.watch_targets = remaining
        self._save_list()

    # ---------- 列表的导入 / 导出 ----------

    def _export_list(self) -> None:
        if self.app.settings.load_failed:
            messagebox.showerror(
                "无法导出监控列表",
                "配置文件读取失败，当前列表可能不完整。请先备份并修复配置文件，再重启程序。",
                parent=self,
            )
            return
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
            written = watch_list.export_targets(
                self.app.watch_targets, chosen, config_path=self.app.settings.config_path,
            )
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
        if self._list_locked(self):
            return
        chosen = filedialog.askopenfilename(
            title="导入监控列表",
            parent=self,
            filetypes=[("监控列表", f"*{watch_list.FILE_SUFFIX}"), ("所有文件", "*.*")],
        )
        if not chosen or self._list_locked(self):
            return
        try:
            result = watch_list.import_targets(self.app.watch_targets, chosen)
        except watch_list.WatchListError as exc:
            messagebox.showerror("导入失败", str(exc), parent=self)
            return
        lines = [f"文件共 {result.total} 条，{result.summary}。"]
        if result.added:
            # 保留已有监控及其检查记录。
            self.app.watch_targets.extend(result.added)
            if not self._save_list():
                lines.append(self._SAVE_FAILED)
        self.status_var.set(f"导入完成：{result.summary}。")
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
        interval = normalize_watch_interval(self.interval_var.get())
        self.interval_var.set(interval_text(interval))
        self._interval_entry.xview_moveto(0)
        self.app.settings.watch_interval = interval
        self.app.settings.verify_cached = bool(self.verify_var.get())
        self._unsaved = self.app.persist_watch_targets() is False
        self._show_list_note()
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
        self._sync_verify_state()
        watching = self.app._watching
        stopping = getattr(self.app, "_watch_stopping", False)
        self._interval_entry.configure(state="readonly" if watching or stopping else "normal")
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
        # 主窗口读取共享队列并记录日志，监控窗口只刷新显示。
        if not self.winfo_exists():
            return
        self._sync_toggle()
        if self.app._watching:
            self.status_var.set(f"监控进行中（{len(self.app.watch_targets)} 项）")
        self._refresh()
        if self._pending_poll:
            self.after_cancel(self._pending_poll)
        self._pending_poll = self.after(1500, self._poll)


class WatchEditDialog(tk.Toplevel):
    """编辑监控设置。串号只读，避免将原串的检查和导出记录关联到其他串。"""

    SCOPES = (("all", "全部"), ("po", "仅 PO 发言"), ("hashes", "指定饼干"))
    IMAGE_KEYS = ("embed", "url", "drop", "folder")

    def __init__(self, dialog: "WatchDialog", target: WatchTarget) -> None:
        from .. import gui

        super().__init__(dialog)
        gui._set_dialog_appearance(self)
        self.app = dialog.app
        self.list_dialog = dialog
        self.target = target
        self._original_key = target_key(target)
        thread = _thread_label(target)
        self.title(f"编辑监控 · {thread}")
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

        # 先给保存操作留位，避免大字号时按钮被表单挤出窗口。
        buttons = ttk.Frame(body, style="Card.TFrame")
        buttons.pack(side="bottom", fill="x", pady=(theme.gap(2), 0))
        ttk.Button(buttons, text="保存", command=self._save).pack(side="right")
        ttk.Button(
            buttons, text="取消", style="Secondary.TButton", command=self.destroy
        ).pack(side="right", padx=(0, theme.gap(1.5)))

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

        def label(row: int, text: str) -> ttk.Label:
            widget = ttk.Label(form, text=text, style="Card.TLabel")
            widget.grid(
                row=row, column=0, sticky="w", padx=(0, theme.gap(2)), pady=(0, theme.gap(1.25))
            )
            return widget

        label(0, "抓取范围")
        self.scope_box = ttk.Combobox(
            form,
            state="readonly",
            font=gui.BODY_FONT,
            values=[text for _, text in self.SCOPES],
        )
        self.scope_box.grid(row=0, column=1, sticky="ew", pady=(0, theme.gap(1.25)))
        self._hashes = list(target.include_hashes)
        if self._hashes:
            self.scope_box.current(2)
        elif target.scope == "po":
            self.scope_box.current(1)
        else:
            self.scope_box.current(0)

        self._hashes_label = label(1, "指定饼干")
        self._hashes_row = ttk.Frame(form, style="Card.TFrame")
        self._hashes_row.grid(row=1, column=1, sticky="ew", pady=(0, theme.gap(1.25)))
        self._hashes_text = tk.StringVar(master=self, value=", ".join(self._hashes))
        self.hashes_entry = ttk.Entry(
            self._hashes_row, textvariable=self._hashes_text, font=gui.BODY_FONT, width=6, state="readonly"
        )
        self.hashes_entry.pack(side="left", fill="x", expand=True)
        self.copy_button = ttk.Button(
            self._hashes_row, text="从主窗口复制", style="Secondary.TButton", command=self._copy_hashes
        )
        self.copy_button.pack(side="right", padx=(theme.gap(1.5), 0))
        self.scope_box.bind("<<ComboboxSelected>>", self._sync_hashes)
        self._sync_hashes()

        label(2, "导出格式")
        self._format_keys = list(EXPORTERS)
        self.format_box = ttk.Combobox(
            form,
            state="readonly",
            font=gui.BODY_FONT,
            values=[EXPORTERS[key][0] for key in self._format_keys],
        )
        self.format_box.grid(row=2, column=1, sticky="ew", pady=(0, theme.gap(1.25)))
        self.format_box.current(
            self._format_keys.index(target.format_key)
            if target.format_key in self._format_keys
            else 0
        )
        self.format_box.bind("<<ComboboxSelected>>", lambda _event: self._sync_image_mode())

        label(3, "图片处理")
        self._image_mode_keys = list(gui.IMAGE_MODE_KEYS)
        self.image_box = ttk.Combobox(
            form,
            state="readonly",
            font=gui.BODY_FONT,
            values=list(gui.IMAGE_MODE_LABELS),
        )
        self.image_box.grid(row=3, column=1, sticky="ew", pady=(0, theme.gap(1.25)))
        self.image_box.current(
            self.IMAGE_KEYS.index(target.image_mode)
            if target.image_mode in self.IMAGE_KEYS
            else 0
        )

        label(4, "最多页数")
        self.pages_var = tk.StringVar(master=self, value=str(target.max_pages) if target.max_pages else "")
        pages_row = ttk.Frame(form, style="Card.TFrame")
        pages_row.grid(row=4, column=1, sticky="ew")
        ttk.Entry(pages_row, textvariable=self.pages_var, width=8, font=gui.BODY_FONT).pack(side="left")
        ttk.Label(
            pages_row, text=f"留空或填 0，最多 {SAFETY_MAX_PAGES} 页", style="CardMuted.TLabel"
        ).pack(side="left", padx=(theme.gap(1.5), 0))

        self.bind("<Escape>", lambda _event: self.destroy())
        self._sync_image_mode()
        self.scope_box.focus_set()

    def _sync_hashes(self, _event=None) -> None:
        show = self.SCOPES[self.scope_box.current()][0] == "hashes"
        for widget in (self._hashes_label, self._hashes_row):
            if show:
                widget.grid()
            else:
                widget.grid_remove()

    def _copy_hashes(self) -> None:
        hashes = self.app.parse_hashes()
        if not hashes:
            messagebox.showwarning("未复制", "主窗口未填写「指定饼干」。已保留当前筛选。", parent=self)
            return
        self._hashes = list(hashes)
        self._hashes_text.set(", ".join(self._hashes))
        self.hashes_entry.xview_moveto(0)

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
        if self.list_dialog._list_locked(self):
            return
        target = self.target
        if not any(item is target for item in self.app.watch_targets) or target_key(target) != self._original_key:
            messagebox.showwarning("无法保存", "这项监控已被移除或修改，请回到列表重新选择。", parent=self)
            self.destroy()
            return
        scope_key, _ = self.SCOPES[self.scope_box.current()]
        hashes = self._hashes if scope_key == "hashes" else []
        if scope_key == "hashes" and not hashes:
            messagebox.showwarning(
                "提示",
                "请先在主窗口「筛选与范围」中填写「指定饼干」，再点「从主窗口复制」。",
                parent=self,
            )
            return

        raw_pages = self.pages_var.get().strip()
        if raw_pages.startswith("-") and raw_pages[1:].isdecimal():
            messagebox.showwarning("提示", f"页数上限不能为负数。填 0 时最多 {SAFETY_MAX_PAGES} 页。", parent=self)
            return
        try:
            max_pages = _max_pages_text(raw_pages)
        except ValueError:
            messagebox.showwarning("提示", "页数上限无效。请输入非负整数。", parent=self)
            return

        choice = self.image_box.current()
        # 饼干筛选优先于范围。保留原规则中的 PO 选项，避免仅点保存就重置检查记录。
        if scope_key == "hashes":
            scope_key = target.scope if target.include_hashes else "all"
        candidate = WatchTarget(
            url_or_id=target.url_or_id, site=target.site, thread_id=target.thread_id,
            scope=scope_key, include_hashes=hashes,
            format_key=self._format_keys[self.format_box.current()],
            image_mode=self._image_mode_keys[choice] if 0 <= choice < len(self._image_mode_keys) else "embed",
            max_pages=max_pages,
        )
        key = target_key(candidate)
        if any(item is not target and target_key(item) == key for item in self.app.watch_targets):
            messagebox.showwarning("无法保存", "列表中已有相同设置的监控项。请调整设置或取消编辑。", parent=self)
            return
        if key != self._original_key:
            # 表格以对象标识定位行。保留原对象，用新设置的初始状态替换旧检查结果。
            for field in fields(WatchTarget):
                setattr(target, field.name, getattr(candidate, field.name))
            self.list_dialog._save_list()
        self.destroy()
