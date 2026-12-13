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


class ActivityView:
    """任务摘要、进度和可定位的运行日志。"""

    def _build_activity_card(self, parent: ttk.Frame) -> None:
        """右栏的任务摘要与日志各有独立高度，日志占满剩余空间。

        进度卡从上到下分四层：标题 + 阶段胶囊 → 大号百分比 + 「已完成 / 总数 · 约剩」→
        进度条 → 这一步在做什么。字号与颜色逐层减弱，扫一眼先看到「做到哪了」。
        两张卡的内边距与左栏卡片同为 ``gap(3)``，左右两栏的标题落在同一条缩进线上。
        """
        from .. import gui

        column = ttk.Frame(parent)
        column.grid(row=1, column=1, sticky="nsew")
        column.grid_propagate(False)
        column.columnconfigure(0, weight=1)
        column.rowconfigure(1, weight=1)
        activity = Card(column, padding=theme.gap(3))
        activity.grid(row=0, column=0, sticky="ew", pady=(0, theme.gap(2)))
        head = ttk.Frame(activity.body, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text="导出进度", style="CardHeading.TLabel").pack(side="left")
        self._activity_pill = StatusPill(head, "", bg=gui._PAL.surface)
        self._activity_pill.pack(side="right")
        metrics = ttk.Frame(activity.body, style="Card.TFrame")
        metrics.pack(fill="x", pady=(theme.gap(1), theme.gap(1.5)))
        self._activity_metric = ttk.Label(metrics, style="CardMetric.TLabel")
        self._activity_metric.pack(side="left", anchor="s")
        # 「已完成 / 总数 · 约剩」落在百分比的基线上，而不是上下居中地飘在右边。
        self._activity_eta = ttk.Label(metrics, style="CardMuted.TLabel")
        self._activity_eta.pack(
            side="right",
            anchor="s",
            pady=(0, gui._baseline_lift(metrics, font(theme.SIZE_METRIC, bold=True), gui.SMALL_FONT)),
        )
        self.progress_bar = ModernProgress(activity.body)
        self.progress_bar.configure(bg=gui._PAL.surface)
        self.progress_bar.pack(fill="x")
        self.progress_var = tk.StringVar(value="等待开始")
        self._activity_detail = ttk.Label(
            activity.body, style="CardFaint.TLabel", justify="left", wraplength=theme.gap(45)
        )
        self._activity_detail.pack(fill="x", pady=(theme.gap(1.5), 0))
        gui.wrap_to_width(self._activity_detail, minimum=160)
        phase, detail, tone, done, total, eta = getattr(
            self, "_activity_state", ("待命", "粘贴一个或多个串地址，选择格式后点「开始导出」。", "muted", 0, 0, 0)
        )
        self._present_activity(phase, detail, tone, done, total, eta)
        self.progress_bar.set_value(done, total)

        card = Card(column, stretch=True, padding=theme.gap(3))
        card.grid(row=1, column=0, sticky="nsew")
        card.pack_propagate(False)
        # 标题与工具按钮并成一行：按钮是卡片上的幽灵按钮（平时只有文字，悬停才出底色），
        # 不再是一排浅灰方块压在日志上面，日志区也因此多出一行高度。
        log_head = ttk.Frame(card.body, style="Card.TFrame")
        log_head.pack(fill="x", pady=(0, theme.gap(1.5)))
        ttk.Label(log_head, text="运行日志", style="CardHeading.TLabel").pack(side="left")
        for text, command in (
            ("下一错误", self.locate_next_error), ("保存…", self.save_log),
            ("清空", self.clear_log), ("自检", self.open_selftest),
            ("检查更新", self.check_update),
        ):
            button = ttk.Button(log_head, text=text, style="Card.Ghost.TButton", command=command)
            button.pack(side="right", padx=(theme.gap(0.5), 0))
            if text == "检查更新":
                self._update_button = button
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
        # 时间戳退到最弱的一档：一屏几十行，每行开头那串数字不该比内容还抢眼。
        for tag, color in (
            ("time", gui._PAL.faint), ("info", gui._PAL.text), ("ok", gui._PAL.ok),
            ("warn", gui._PAL.warn), ("danger", gui._PAL.danger),
        ):
            self.log_text.tag_configure(tag, foreground=color)
        self.log_text.pack(fill="both", expand=True)
        self._add_context_menu(self.log_text)
        log_body.bind("<Configure>", lambda _e: self._fit_log_height())

    def _present_activity(
        self, phase: str, detail: str, tone: str, done: int = 0, total: int = 0, eta: float = 0
    ) -> None:
        self._activity_state = (phase, detail, tone, done, total, eta)
        if getattr(self, "_activity_pill", None) is None:
            return
        self._activity_pill.set(phase, tone=tone)
        self._activity_detail.configure(text=detail)
        self._activity_metric.configure(text=f"{done / total:.0%}" if total > 0 else ("等待输入" if phase == "待命" else phase))
        remaining = f"  ·  约剩 {human_duration(eta)}" if done > 0 and eta > 1 else ""
        self._activity_eta.configure(text=f"{done} / {total}{remaining}" if total > 0 else "")
        self.progress_bar.set_tone(tone)

    def _fit_log_height(self) -> None:
        """把日志文本的请求行数对齐实际视口。"""
        from .. import gui

        try:
            available = self.log_text.master.winfo_height() - theme.gap(3)
            linespace = int(self.log_text.tk.call("font", "metrics", gui.MONO_FONT, "-linespace"))
        except (tk.TclError, TypeError, ValueError):
            return
        if available > 0 and linespace > 0:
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

    def save_log(self) -> None:
        content = self.log_text.get("1.0", "end").strip()
        if not content:
            messagebox.showinfo("提示", "日志是空的。")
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
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{time.strftime('%H:%M:%S')}] ", "time")
        self.log_text.insert("end", message + "\n", gui._log_tone(message))
        if follow:
            self.log_text.see("end")
        self.log_text.config(state="disabled")
