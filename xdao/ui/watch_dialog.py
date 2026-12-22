"""监控列表和单条监控编辑窗口。"""

from __future__ import annotations

import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import TYPE_CHECKING

from .. import theme, watch_list
from ..cache import parse_thread_id
from ..exporters import EXPORTERS
from ..watcher import WatchTarget
from ..widgets import Card

if TYPE_CHECKING:
    from .. import gui


class WatchDialog(tk.Toplevel):
    """监控串更新：列表管理 + 开关。"""

    def __init__(self, app: "gui.App") -> None:
        from .. import gui

        super().__init__(app.root)
        gui._set_dialog_appearance(self)
        self.app = app
        self.title("监控串更新")
        # 高度要装下「列表 + 一行添加/间隔/校验 + 一行导入导出 + 一行开始监控」。
        # 2026-10-01 加了导入/导出那一行之后必须同步加高，否则底下的按钮被裁掉
        # （截图才看得出来：控件都在，就是看不见）。
        self.geometry(f"{theme.gap(190)}x{theme.gap(130)}")
        self.minsize(theme.gap(165), theme.gap(115))
        self.transient(app.root)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(2)))
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="监控列表", style="Section.TLabel").pack(
            anchor="w", pady=(0, theme.gap(2))
        )
        footer = ttk.Frame(outer)
        footer.pack(side="bottom", fill="x", pady=(theme.gap(2), 0))
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)
        ttk.Label(
            card.body,
            text="定时检查这些串：有新回复就自动导出；没有新回复只花一次请求。",
            style="CardMuted.TLabel",
            justify="left",
        ).pack(anchor="w")

        list_frame = ttk.Frame(card.body, style="Card.TFrame")
        list_frame.pack(fill="both", expand=True, pady=(theme.gap(2), 0))
        columns = ("thread", "scope", "format", "state", "checked")
        self.tree = ttk.Treeview(list_frame, columns=columns, show="headings", height=6)
        for key, text, width in (
            ("thread", "串号", 95),
            ("scope", "范围", 105),
            ("format", "格式", 60),
            ("state", "状态", 180),
            ("checked", "最近检查", 95),
        ):
            self.tree.heading(key, text=text)
            self.tree.column(
                key, width=theme.gap(width / 4), minwidth=theme.gap(12),
                anchor="w", stretch=key == "state",
            )
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        # 双击一行也能改：列表里的条目常常是加完之后才发现格式/页数选错了。
        self.tree.bind("<Double-1>", lambda _event: self._edit_selected())
        self.tree.bind("<Return>", lambda _event: self._edit_selected())

        controls = ttk.Frame(footer)
        controls.pack(fill="x")
        add_button = ttk.Button(
            controls, text="添加输入框中的串", style="Secondary.TButton", command=self._add_from_input
        )
        remove_button = ttk.Button(
            controls, text="移除选中", style="Secondary.TButton", command=self._remove_selected
        )
        edit_button = ttk.Button(
            controls, text="编辑选中", style="Secondary.TButton", command=self._edit_selected
        )
        list_io = ttk.Frame(footer)
        list_io.pack(fill="x", pady=(theme.gap(1.5), 0))
        export_button = ttk.Button(
            list_io, text="导出列表", style="Secondary.TButton", command=self._export_list
        )
        import_button = ttk.Button(
            list_io, text="导入列表", style="Secondary.TButton", command=self._import_list
        )
        for index, button in enumerate((add_button, remove_button, edit_button)):
            button.pack(side="left", padx=(theme.gap(1.5) if index else 0, 0))
        for button in (export_button, import_button):
            button.pack(side="right", padx=(theme.gap(1.5), 0))
            button.lift()
        schedule = ttk.Frame(footer)
        schedule.pack(fill="x", pady=(theme.gap(1.5), 0))
        ttk.Label(schedule, text="检查间隔（秒）", style="Muted.TLabel").pack(
            side="left", padx=(0, theme.gap(1))
        )
        self.interval_var = tk.StringVar(value=str(int(self.app.settings.watch_interval)))
        ttk.Entry(schedule, textvariable=self.interval_var, width=7).pack(side="left")
        self.verify_var = tk.BooleanVar(value=self.app.settings.verify_cached)
        ttk.Checkbutton(
            schedule,
            text="校验老楼层改动（每轮多一次请求）",
            variable=self.verify_var,
        ).pack(side="left", padx=(theme.gap(2.5), 0))

        ttk.Separator(footer).pack(fill="x", pady=(theme.gap(2), theme.gap(1.5)))
        actions = ttk.Frame(footer)
        actions.pack(fill="x")
        self.toggle_button = ttk.Button(actions, text="开始监控", command=self._toggle)
        self.toggle_button.pack(side="left")
        self.status_var = tk.StringVar()
        self.status_label = ttk.Label(actions, textvariable=self.status_var, style="Muted.TLabel")
        ttk.Button(
            actions, text="立即检查一次", style="Secondary.TButton", command=self._check_now
        ).pack(side="right")
        ttk.Button(actions, text="关闭", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(0, theme.gap(1.5))
        )

        self.status_label.pack(side="left", fill="x", expand=True, padx=theme.gap(2))
        self.bind("<Escape>", lambda _event: self.destroy())
        self._sync_toggle()
        self._poll()

    # ---------- 列表维护 ----------

    def _refresh(self) -> None:
        selection = self.tree.selection()
        focused = self.tree.focus()
        scroll_start, _ = self.tree.yview()
        self.tree.delete(*self.tree.get_children())
        for target in self.app.watch_targets:
            _, ext, _ = EXPORTERS.get(target.format_key, EXPORTERS["html"])
            if target.include_hashes:
                scope = "指定饼干"
            elif target.scope == "po":
                scope = "仅 PO"
            else:
                scope = "全部"
            if target.max_pages:
                # 页数上限跟着这一条走（跟「最多页数」输入框同一套语义，0＝不限）。
                scope += f" · 最多 {target.max_pages} 页"
            checked = (
                time.strftime("%H:%M:%S", time.localtime(target.last_check))
                if target.last_check
                else "—"
            )
            self.tree.insert(
                "",
                "end",
                iid=str(id(target)),
                values=(f"No.{target.label}", scope, ext.lstrip("."), target.state, checked),
            )
        self.tree.selection_set(*(iid for iid in selection if self.tree.exists(iid)))
        if focused and self.tree.exists(focused):
            self.tree.focus(focused)
        self.tree.yview_moveto(scroll_start)

    def _add_from_input(self) -> None:
        urls = self.app._collect_urls()
        if not urls:
            messagebox.showwarning("提示", "请先在主窗口的输入框里填写串网址。", parent=self)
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
                    # 这一条以后每轮都按当前「最多页数」抓（0＝不限）；想改就删了重加。
                    max_pages=self.app.max_pages_limit(),
                )
            )
            added += 1
        self.app.persist_watch_targets()
        self._refresh()
        if not added:
            messagebox.showinfo("提示", "没有新增（可能已存在，或网址无法识别）。", parent=self)

    def _edit_selected(self) -> None:
        """改选中那一条的设置（串号本身不能改，见 WatchEditDialog 的说明）。"""
        from .. import gui

        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("提示", "请先选中一条要修改的监控。", parent=self)
            return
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
            messagebox.showinfo("提示", "监控列表是空的，没有可导出的内容。", parent=self)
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
            # 追加、不是替换：用户手上这份列表是他自己攒的，导入只做「并进来」。
            self.app.watch_targets.extend(result.added)
            self.app.persist_watch_targets()
            self._refresh()
        self.status_var.set(f"导入完成：{result.summary}。")
        lines = [f"文件里有 {result.total} 条，{result.summary}。"]
        if result.skipped:
            shown = result.skipped[:10]
            lines.append("")
            lines.append("跳过的条目：")
            lines.extend(f"· {who}：{reason}" for reason, who in shown)
            if len(result.skipped) > len(shown):
                lines.append(f"…另有 {len(result.skipped) - len(shown)} 条。")
        if not result.added and not result.skipped:
            lines.append("")
            lines.append("（文件里一条都没有。）")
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
        if self.app.check_watch_once() is False:
            return
        self._sync_toggle()
        self.status_var.set("已触发一次检查，结果见主窗口日志。")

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
        self._sync_toggle()
        if self.app._watching:
            self.status_var.set(f"监控进行中（{len(self.app.watch_targets)} 个串）")
        self._refresh()
        self.after(1500, self._poll)


class WatchEditDialog(tk.Toplevel):
    """改一条监控的设置：范围、导出格式、图片处理、页数上限。

    串号本身不给改：换串就是另一条监控 —— 删了重加比"原地换地址"清楚。
    原地换地址还会把上一次的 ``state`` / ``last_check`` / ``exports`` 带过去，
    列表里看起来像新串"已经检查过了"，反而误导。
    """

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
        self.title(f"编辑监控 · No.{target.label}")
        self.geometry("560x340")
        self.minsize(520, 320)
        self.transient(dialog)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)
        body = card.body

        # 串号：只读。label 是"从网址里认出来的串号"，不是用户输入。
        header = ttk.Frame(body, style="Card.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text=f"No.{target.label}", style="CardHeading.TLabel").pack(side="left")
        ttk.Label(
            header,
            text="串号不能在这里改（换串请移除后重加）",
            style="CardMuted.TLabel",
        ).pack(side="left", padx=(theme.gap(1.5), 0))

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
            values=list(gui.IMAGE_MODE_LABELS),
        )
        self.image_box.grid(row=2, column=1, sticky="ew", pady=(0, theme.gap(1.25)))
        self.image_box.current(
            self.IMAGE_KEYS.index(target.image_mode)
            if target.image_mode in self.IMAGE_KEYS
            else 0
        )

        label(3, "最多抓几页")
        self.pages_var = tk.StringVar(value=str(target.max_pages) if target.max_pages else "")
        pages_row = ttk.Frame(form, style="Card.TFrame")
        pages_row.grid(row=3, column=1, sticky="ew")
        ttk.Entry(pages_row, textvariable=self.pages_var, width=8).pack(side="left")
        ttk.Label(
            pages_row, text=gui.MAX_PAGES_HINT, style="CardMuted.TLabel"
        ).pack(side="left", padx=(theme.gap(1.5), 0))

        note = ttk.Label(
            body,
            text="「指定饼干」用的是主窗口「只看指定饼干」里那串号；监控每隔一段检查一次，"
            "检查间隔在主窗口的监控页里调。",
            style="CardMuted.TLabel",
            justify="left",
            wraplength=theme.gap(84),
        )
        note.pack(fill="x", pady=(theme.gap(2), 0))
        gui.wrap_to_width(note, minimum=theme.gap(60))

        buttons = ttk.Frame(body, style="Card.TFrame")
        buttons.pack(fill="x", pady=(theme.gap(2), 0))
        ttk.Button(buttons, text="保存", command=self._save).pack(side="right")
        ttk.Button(
            buttons, text="取消", style="Secondary.TButton", command=self.destroy
        ).pack(side="right", padx=(0, theme.gap(1.5)))

        self.bind("<Escape>", lambda _event: self.destroy())
        self._sync_image_mode()

    # ---------- 内部 ----------

    def _sync_image_mode(self) -> None:
        """按格式给选项：TXT 灰掉整框；PDF / EPUB 不露「存到同名目录」。"""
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
                "「指定饼干」要用主窗口「只看指定饼干」里填的串号。\n"
                "先在那里填好，再回来选这一项。",
                parent=self,
            )
            return

        raw_pages = self.pages_var.get().strip()
        try:
            max_pages = int(raw_pages) if raw_pages else 0
        except ValueError:
            messagebox.showwarning(
                "提示", f"页数上限认不出：{raw_pages}（只能是 0 或正整数；0 表示不限）", parent=self
            )
            return
        if max_pages < 0:
            messagebox.showwarning("提示", "页数上限不能是负数（0 表示不限）。", parent=self)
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
