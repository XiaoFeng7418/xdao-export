"""任务摘要、进度和可定位的运行日志。"""

from __future__ import annotations

import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .. import theme
from ..human import duration as human_duration
from ..theme import font
from ..widgets import Card, ModernProgress, StatusPill

_LOG_FILTERS = {
    "全部日志": ("info", "ok", "warn", "danger"),
    "警告与错误": ("warn", "danger"),
    "仅错误": ("danger",),
}


class ActivityView:
    """任务摘要、进度和可定位的运行日志。"""

    def _build_activity_card(self, parent: ttk.Frame) -> None:
        """进度区按内容调整高度，日志占用右栏剩余空间。"""
        from .. import gui

        column = ttk.Frame(parent)
        column.grid(row=1, column=1, sticky="nsew")
        column.grid_propagate(False)
        column.columnconfigure(0, weight=1)
        column.rowconfigure(1, weight=1)
        activity = Card(column, padding=theme.gap(3))
        activity.grid(row=0, column=0, sticky="ew", pady=(0, theme.gap(2)))
        head = ttk.Frame(activity.body, style="Card.TFrame")
        head.pack(fill="x", pady=(0, theme.gap(1.5)))
        head.columnconfigure(1, weight=1)
        self._activity_title = ttk.Label(head, text="导出进度", style="CardHeading.TLabel")
        self._activity_pill = StatusPill(head, "", bg=gui._PAL.surface)
        self._activity_pill.grid(row=0, column=2, sticky="e")
        self._activity_metric = ttk.Label(head, style="CardMetric.TLabel")
        self._activity_eta = ttk.Label(head, style="CardMuted.TLabel", justify="right")
        self._activity_compact = None
        self.progress_bar = ModernProgress(activity.body)
        self.progress_bar.configure(bg=gui._PAL.surface)
        self.progress_bar.pack(fill="x")
        if not hasattr(self, "progress_var"):
            self.progress_var = tk.StringVar(master=self.root, value="等待开始")
        self._activity_detail = ttk.Label(activity.body, style="CardFaint.TLabel", justify="left")
        self._activity_detail.pack(fill="x", pady=(theme.gap(1.5), 0))
        self._activity_detail.bind("<Button-1>", self._show_activity_detail)
        self._activity_detail.bind("<Return>", self._show_activity_detail)
        state = getattr(self, "_activity_state", None)
        if state is None or state[0] == "待命":
            self._show_input_activity()
        else:
            self._present_activity(*state, percent=self._activity_percent)
        if self._activity_percent is not None:
            self.progress_bar.set_value(self._activity_percent, 100)
        else:
            self.progress_bar.set_value(*self._activity_state[3:5])

        card = Card(column, stretch=True, padding=theme.gap(3))
        card.grid(row=1, column=0, sticky="nsew")
        card.pack_propagate(False)
        linespace = int(column.tk.call("font", "metrics", gui.SMALL_FONT, "-linespace"))

        def fit(event) -> None:
            # 高度以当前字体的行高衡量，系统 DPI 与界面字号都会影响可用行数。
            compact = event.height < linespace * 20
            if self._activity_compact != compact:
                self._activity_compact = compact
                for body in (activity.body, card.body):
                    body.configure(pady=theme.gap(0.5 if compact else 3))
                head.pack_configure(pady=(0, theme.gap(1 if compact else 1.5)))
                self._activity_detail.pack_configure(pady=(theme.gap(1 if compact else 1.5), 0))
                if compact:
                    self._activity_title.grid_remove()
                    self._activity_metric.configure(style="CardHeading.TLabel")
                    self._activity_metric.grid(row=0, column=0, sticky="w", pady=0)
                else:
                    self._activity_title.grid(row=0, column=0, columnspan=2, sticky="w")
                    self._activity_metric.configure(style="CardMetric.TLabel")
                    self._activity_metric.grid(row=1, column=0, sticky="sw", pady=(theme.gap(1), 0))
                    lift = gui._baseline_lift(head, font(theme.SIZE_METRIC, bold=True), gui.SMALL_FONT)
                    self._activity_eta.grid(row=1, column=1, columnspan=2, sticky="se", padx=0, pady=(0, lift))
                self._fit_activity()

        column.bind("<Configure>", fit)
        head.bind("<Configure>", self._fit_activity)
        self._build_log_toolbar(card.body)
        log_body = ttk.Frame(card.body, style="Card.TFrame")
        log_body.pack(fill="both", expand=True)
        scrollbar = ttk.Scrollbar(log_body, orient="vertical", style="Card.Vertical.TScrollbar")
        scrollbar.pack(side="right", fill="y", padx=(theme.gap(1), 0))
        self.log_text = tk.Text(
            log_body, height=1, width=1, state="disabled",
            background=gui._PAL.surface_sunken, fg=gui._PAL.text,
            relief="flat", borderwidth=0, highlightthickness=1,
            highlightbackground=gui._PAL.border, highlightcolor=gui._PAL.accent, font=gui.MONO_FONT,
            padx=theme.gap(2), pady=theme.gap(1.5),
            spacing1=theme.gap(0.5), spacing3=theme.gap(0.5),
            selectbackground=gui._PAL.accent_soft, selectforeground=gui._PAL.text,
            takefocus=True, wrap="char", yscrollcommand=scrollbar.set,
        )
        scrollbar.configure(command=self.log_text.yview)
        # 降低时间戳对比度，突出日志正文。
        for tag, color in (
            ("time", gui._PAL.faint), ("info", gui._PAL.text), ("ok", gui._PAL.ok),
            ("warn", gui._PAL.warn), ("danger", gui._PAL.danger),
        ):
            self.log_text.tag_configure(tag, foreground=color)
        self.log_text.pack(fill="both", expand=True)
        self._log_empty = tk.Label(
            self.log_text, bg=gui._PAL.surface_sunken, fg=gui._PAL.muted, font=gui.SMALL_FONT,
        )
        self._apply_log_filter()
        self._add_context_menu(self.log_text)
        log_body.bind("<Configure>", lambda _e: self._fit_log_height())
        if state is None:
            # 首次排版后显示最新日志，重建时保留阅读位置。
            self.log_text.after_idle(self.log_text.see, "end")

    def _build_log_toolbar(self, parent: tk.Frame) -> None:
        """工具栏按功能分组换行，适应窄窗口和升级时的按钮宽度变化。"""
        from .. import gui

        head = ttk.Frame(parent, style="Card.TFrame")
        head.pack(fill="x", pady=(0, theme.gap(1.5)))
        head.columnconfigure(0, weight=1)
        title = ttk.Label(head, text="运行日志", style="CardHeading.TLabel")
        title.grid(row=0, column=0, sticky="w")
        filters = ttk.Frame(head, style="Card.TFrame")
        if not hasattr(self, "_log_filter_var"):
            self._log_filter_var = tk.StringVar(self.root, value="全部日志")
        self._log_filter = ttk.Combobox(
            filters, values=tuple(_LOG_FILTERS), textvariable=self._log_filter_var,
            width=10, state="readonly", font=gui.SMALL_FONT,
        )
        self._log_filter.pack(side="left")
        self._log_filter.bind("<<ComboboxSelected>>", self._apply_log_filter)
        self._error_label = ttk.Label(filters, style="CardMuted.TLabel", font=gui.SMALL_FONT)
        self._error_label.pack(side="left", padx=(theme.gap(2), 0))
        tools = ttk.Frame(head, style="Card.TFrame")
        actions = ttk.Frame(head, style="Card.TFrame")
        for group, text, command in (
            (tools, "检查更新", self.check_update), (tools, "自检", self.open_selftest),
            (actions, "清空", self.clear_log), (actions, "保存…", self.save_log),
            (actions, "下一错误", self.locate_next_error),
        ):
            button = ttk.Button(group, text=text, style="Card.Ghost.TButton", command=command)
            button.pack(side="left", padx=(theme.gap(0.5), 0))
            if text == "检查更新":
                self._update_button = button
            elif text == "下一错误":
                self._error_button = button

        def fit(_event=None) -> None:
            width = head.winfo_width()
            t, f, u, a = (w.winfo_reqwidth() for w in (title, filters, tools, actions))
            gap = theme.gap(2)
            if t + f + u + a + 2 * gap <= width:
                filters.grid(row=0, column=1, columnspan=1, padx=gap, sticky="w")
                tools.grid(row=0, column=2, sticky="e")
                actions.grid(row=0, column=3, columnspan=1, sticky="e")
            elif max(t, f) + max(u, a) + gap <= width:
                tools.grid(row=0, column=1, sticky="e")
                filters.grid(row=1, column=0, columnspan=1, padx=0, sticky="w")
                actions.grid(row=1, column=1, columnspan=1, sticky="e")
            else:
                extra = int(t + u + gap > width)
                tools.grid(row=extra, column=1 - extra, sticky="e")
                filters.grid(row=1 + extra, column=0, columnspan=2, padx=0, sticky="w")
                actions.grid(row=2 + extra, column=0, columnspan=2, sticky="e")

        head.bind("<Configure>", fit)
        tools.bind("<Configure>", fit)
        filters.bind("<Configure>", fit)
        fit()

    def _apply_log_filter(self, event=None) -> None:
        """通过整条消息的标签筛选，保留时间戳、跨行正文、复制和保存所需的原文。"""
        self._visible_tones = _LOG_FILTERS[self._log_filter_var.get()]
        for tone in _LOG_FILTERS["全部日志"]:
            self.log_text.tag_configure(f"line_{tone}", elide=tone not in self._visible_tones)
        if event is None:
            # 重建后只数正文标签，连续错误的整条消息标签可能被 Tk 合成一段。
            self._show_error_count(len(self.log_text.tag_ranges("danger")) // 2)
        if any(self.log_text.tag_nextrange(tone, "1.0") for tone in self._visible_tones):
            self._log_empty.place_forget()
        else:
            empty = {"全部日志": "暂无运行日志", "警告与错误": "暂无警告或错误", "仅错误": "暂无错误"}
            self._log_empty.configure(text=empty[self._log_filter_var.get()])
            self._log_empty.place(relx=0.5, rely=0.5, anchor="center")

    def _show_error_count(self, count: int) -> None:
        self._error_count = count
        self._error_label.configure(text=f"{count} 条错误", style="CardDanger.TLabel" if count else "CardMuted.TLabel")
        self._error_button.state(["!disabled" if count else "disabled"])

    def _show_input_activity(self) -> None:
        """只说明清单行数，网址与串号留待导出时校验。"""
        if getattr(self, "_input_count", 0):
            detail = "确认格式和导出目录后，点击「开始导出」。"
        else:
            detail = "输入网址或串号，也可从文件导入。"
        self._present_activity("待命", detail, "muted")

    def _present_activity(
        self, phase: str, detail: str, tone: str, done: int = 0, total: int = 0, eta: float = 0,
        *, percent: int | None = None,
    ) -> None:
        self._activity_state = (phase, detail, tone, done, total, eta)
        # 已处理串数只在切换串时增加，百分比还包含当前串的页进度。
        self._activity_percent = percent
        if getattr(self, "_activity_pill", None) is None:
            return
        self._activity_pill.set(phase, tone=tone)
        self._fit_activity()
        self.progress_bar.set_tone(tone)

    def _fit_activity(self, _event=None) -> None:
        """窗口较矮时隐藏标题，详情限一行。计数和剩余时间放不下时另起一行。"""
        from .. import gui

        phase, detail, _, done, total, eta = self._activity_state
        compact = self._activity_compact
        label = self._activity_eta
        available = label.master.winfo_width()

        def measure(value: str, face=gui.SMALL_FONT) -> int:
            return int(label.tk.call("font", "measure", face, value))

        limit = available - theme.gap(1)
        metric = "导出进度" if compact else phase
        if self._activity_percent is not None:
            metric = f"{self._activity_percent}%"
        elif total > 0:
            metric = "100%" if done >= total else f"{min(done / total, 0.99):.0%}"
        elif phase == "待命":
            count = getattr(self, "_input_count", 0)
            metric = f"已输入 {count} 行" if count else "等待输入"
            space = limit - (self._activity_pill.winfo_reqwidth() + theme.gap(4) if compact else 0)
            face = font(theme.SIZE_SUBHEAD if compact else theme.SIZE_METRIC, bold=True)
            if count and 0 < space < measure(metric, face):
                metric = f"{count} 行"
            if measure(detail) > limit:
                detail = "点击「开始导出」。" if count else "输入网址或串号。"
        self._activity_metric.configure(text=metric)
        if available <= 1:
            return
        room = available - self._activity_metric.winfo_reqwidth() - theme.gap(2)
        if compact:
            room -= self._activity_pill.winfo_reqwidth() + theme.gap(3)

        text = f"{done} / {total}" if total > 0 else ""
        if self._activity_percent is not None:
            text = f"已处理 {done}/{total} 串" if total > 1 else ""
        remaining = f"约剩 {human_duration(eta)}" if text and done > 0 and eta > 1 else ""
        separate = False
        if compact:
            # 先收拢斜杠两侧的空格。长状态仍留不下完整计数时，整组另起一行。
            if text and measure(text) > room:
                text = f"已处理{done}/{total}" if self._activity_percent is not None else f"{done}/{total}"
            separate = bool(text) and max(measure(text), measure(remaining.replace(" ", ""))) > room
            if separate:
                label.grid(row=1, column=0, columnspan=3, sticky="e", padx=0, pady=0)
                room = limit
            else:
                label.grid(row=0, column=1, columnspan=1, sticky="e", padx=theme.gap(2), pady=0)
        if remaining:
            line = f"{text}  ·  {remaining}"
            if separate and measure(line) > room:
                short = remaining.replace(" ", "").removeprefix("约").replace("小时", "时")
                line = f"{text} {short}"
            if compact and measure(remaining) > room:
                remaining = remaining.replace(" ", "")
            text = line if measure(line) <= room else f"{text}\n{remaining}"
        label.configure(text=text, wraplength=max(0, room))

        # Tk 的 wraplength 无法限制行数，超长文件名会把下方整张日志卡挤出窗口。
        tail = " ".join(detail.splitlines())
        lines = []
        for last in ([True] if compact else [False, True]):
            if measure(tail) <= limit:
                lines.append(tail)
                tail = ""
                break
            low, high = 0, len(tail)
            suffix = "…" if last else ""
            while low + 1 < high:
                mid = (low + high) // 2
                if measure(tail[:mid] + suffix) <= limit:
                    low = mid
                else:
                    high = mid
            lines.append(tail[:low] + suffix)
            tail = tail[low:]
        self._activity_detail.configure(text="\n".join(lines), cursor="hand2" if tail else "", takefocus=bool(tail))

    def _show_activity_detail(self, _event=None) -> None:
        if self._activity_detail.cget("cursor"):
            messagebox.showinfo("导出进度", self._activity_state[1], parent=self.root)

    def _fit_log_height(self) -> None:
        """把日志文本的请求行数对齐实际视口。"""
        from .. import gui

        try:
            available = self.log_text.master.winfo_height() - theme.gap(3)
            linespace = int(self.log_text.tk.call("font", "metrics", gui.MONO_FONT, "-linespace"))
        except (tk.TclError, TypeError, ValueError):
            return
        if available > 0 and linespace > 0:
            # 进度区增高时，先记住日志是否在底部，避免视口收窄后误以为用户上滚。
            if self.log_text.yview()[1] >= 0.999:
                self.log_text.after_idle(self.log_text.see, "end")
            lines = max(1, available // (linespace + 2 * theme.gap(0.5)))
            if int(self.log_text.cget("height")) != lines:
                self.log_text.configure(height=lines)

    def _add_context_menu(self, widget: tk.Text) -> None:
        from .. import gui

        menu = gui._dialog_menu(widget)
        if str(widget.cget("state")) != "disabled":
            menu.add_command(label="剪切", command=lambda: widget.event_generate("<<Cut>>"))
            menu.add_command(label="粘贴", command=lambda: widget.event_generate("<<Paste>>"))
        menu.add_command(label="复制", command=lambda: widget.event_generate("<<Copy>>"))
        menu.add_separator()
        menu.add_command(label="全选", command=lambda: widget.event_generate("<<SelectAll>>"))

        def show(event: tk.Event) -> None:
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        widget.bind("<Button-3>", show)

    def locate_next_error(self) -> bool:
        """在日志中循环定位下一条错误，并选中整行便于复制或继续排查。"""
        ranges = self.log_text.tag_nextrange("danger", self._error_cursor) or self.log_text.tag_nextrange(
            "danger", "1.0"
        )
        if not ranges:
            self.log("当前没有可定位的错误。")
            return False
        start, end = map(str, ranges)
        line_start = self.log_text.index(f"{start} linestart")
        line_end = self.log_text.index(f"{end} -1c lineend")
        self.log_text.tag_remove("sel", "1.0", "end")
        self.log_text.tag_add("sel", line_start, line_end)
        self.log_text.see(line_start)
        self.log_text.focus_set()
        self._error_cursor = end
        return True

    def clear_log(self) -> None:
        self._error_cursor = "1.0"
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")
        self._apply_log_filter()

    def save_log(self) -> None:
        content = self.log_text.get("1.0", "end").strip()
        if not content:
            messagebox.showinfo("提示", "暂无可保存的日志。")
            return
        path = filedialog.asksaveasfilename(
            title="保存日志",
            defaultextension=".log",
            initialfile="xdao-export.log",
            filetypes=[("日志文件", "*.log"), ("文本文件", "*.txt")],
        )
        if not path:
            return
        try:
            Path(path).write_text(content + "\n", encoding="utf-8")
            self.log(f"日志已保存：{path}")
        except OSError as exc:
            messagebox.showerror("保存失败", str(exc))

    def log(self, message: str) -> None:
        from .. import gui

        follow = self.log_text.yview()[1] >= 0.999
        tone = gui._log_tone(message)
        line = f"line_{tone}"
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{time.strftime('%H:%M:%S')}] ", ("time", line))
        self.log_text.insert("end", message + "\n", (tone, line))
        if tone == "danger":
            self._show_error_count(self._error_count + 1)
        if tone in self._visible_tones:
            self._log_empty.place_forget()
        if follow:
            self.log_text.see("end")
        self.log_text.config(state="disabled")
