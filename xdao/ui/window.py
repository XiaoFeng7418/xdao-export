"""主窗口布局、标题栏和配色字号切换。"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from .. import theme
from ..appinfo import WINDOW_TITLE
from ..widgets import Divider, StatusPill


class WindowView:
    """主窗口布局、标题栏和配色字号切换。"""

    # ---------- 主题 ----------

    def _remember_theme_widget(self, widget: tk.Misc) -> None:
        self._widget_roots.append(widget)

    def _build_ui(self, log_text: str = "", log_tags: dict[str, tuple] | None = None) -> None:
        """原生控件会保留创建时的配色。切换主题时重建控件并恢复输入和日志。"""
        outer = ttk.Frame(self.root, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(1, weight=1)
        outer.rowconfigure(1, weight=1)
        self._remember_theme_widget(outer)

        self._build_header(outer)
        self._build_settings_column(outer)
        self._build_activity_card(outer)
        if log_text:
            # 临时解除只读状态以恢复日志。
            self.log_text.config(state="normal")
            self.log_text.insert("1.0", log_text)
            for tag, ranges in (log_tags or {}).items():
                if ranges:
                    self.log_text.tag_add(tag, *ranges)
            self.log_text.config(state="disabled")
            self.log_text.see("end")
            self._apply_log_filter()
        self.sync_theme_selector()
        self.sync_font_selector()
        self.refresh_watch_status()

    def _log_color_ranges(self) -> dict[str, tuple]:
        return {
            tag: tuple(str(index) for index in self.log_text.tag_ranges(tag))
            for tag in (
                "time", "info", "ok", "warn", "danger",
                "line_info", "line_ok", "line_warn", "line_danger",
            )
        }

    def switch_theme(self, name: str, *, persist: bool = True) -> bool:
        """切换配色并重建控件。调用方需在导出或监控期间禁止切换，以免中断进度更新。"""
        from .. import gui

        palette = theme.palette(name)
        if palette.name == self._theme_name:
            self.sync_theme_selector()
            return False

        self._theme_name = palette.name
        self.settings.theme_name = palette.name
        if persist:
            self.persist_prefs()

        keep_log = ""
        keep_tags = {}
        keep_urls = ""
        try:
            keep_log = self.log_text.get("1.0", "end-1c")
            keep_tags = self._log_color_ranges()
        except (AttributeError, tk.TclError):  # pragma: no cover - 控件尚未创建
            pass
        try:
            keep_urls = self.urls_text.get("1.0", "end-1c")
        except (AttributeError, tk.TclError):  # pragma: no cover - 控件尚未创建
            pass

        theme.set_palette(palette)
        self.style = gui.apply_theme(self.root, palette)
        # 在 refresh_colors() 替换全局配色前保留旧值，以便更新已打开的对话框。
        previous = gui._PAL
        gui.refresh_colors()
        self.root.configure(bg=gui._PAL.bg)
        gui.refresh_open_dialogs(self.root, previous, palette)

        for widget in self._widget_roots:
            try:
                widget.destroy()
            except tk.TclError:  # pragma: no cover - 已被销毁
                pass
        self._widget_roots.clear()

        self._build_ui(keep_log, keep_tags)
        if keep_urls:
            self.urls_text.insert("1.0", keep_urls)
        self.log(f"界面配色已切换为{'深色' if palette.name == 'dark' else '浅色'}。")
        return True

    def sync_theme_selector(self) -> None:
        """同步主题下拉框的显示名称。"""
        from .. import gui

        var = getattr(self, "_theme_var", None)
        if var is not None and var.get() != self._theme_name:
            var.set(self._theme_name)
        label_var = getattr(self, "_theme_label_var", None)
        label = gui.THEME_LABELS.get(self._theme_name, self._theme_name)
        if label_var is not None and label_var.get() != label:
            label_var.set(label)

    def _on_theme_label_selected(self, _event: object = None) -> None:
        """将中文配色名称转换为配置中的 light 或 dark。"""
        from .. import gui

        label_var = getattr(self, "_theme_label_var", None)
        var = getattr(self, "_theme_var", None)
        if label_var is None or var is None:
            return
        chosen = label_var.get()
        name = next((key for key, text in gui.THEME_LABELS.items() if text == chosen), chosen)
        var.set(name)
        self._on_theme_selected()

    def _on_theme_selected(self, _event: object = None) -> None:
        var = getattr(self, "_theme_var", None)
        if var is None:
            return
        chosen = var.get()
        if chosen == self._theme_name:
            return
        if self.is_busy():
            messagebox.showinfo(
                "任务进行中",
                f"请在{self._busy_reason()}结束后更改配色。",
            )
            self.sync_theme_selector()
            return
        self.switch_theme(chosen)

    # ---------- 界面搭建 ----------

    def _scaled_window_size(self, width: int, height: int) -> tuple[int, int]:
        """按界面字号缩放窗口，最大尺寸不超过屏幕。"""
        scale = theme.font_scale() * theme.dpi_scale()
        scaled = (int(round(width * scale)), int(round(height * scale)))
        try:
            max_width = self.root.winfo_screenwidth() - 40
            max_height = self.root.winfo_screenheight() - 80
        except tk.TclError:  # pragma: no cover - 没有显示环境
            return scaled
        return min(scaled[0], max_width), min(scaled[1], max_height)

    def switch_font_scale(self, scale, *, persist: bool = True) -> bool:
        """Tk 的缩放设置仅对新控件生效。重建主窗口后，已打开的对话框需重新打开。"""
        from .. import gui

        value = theme.set_font_scale(scale)
        if abs(value - float(self._font_scale or 1.0)) < 1e-9:
            self.sync_font_selector()
            return False

        self._font_scale = value
        self.settings.ui_font_scale = value
        if persist:
            self.persist_prefs()

        keep_log = ""
        keep_tags = {}
        keep_urls = ""
        try:
            keep_log = self.log_text.get("1.0", "end-1c")
            keep_tags = self._log_color_ranges()
        except (AttributeError, tk.TclError):  # pragma: no cover - 控件尚未创建
            pass
        try:
            keep_urls = self.urls_text.get("1.0", "end-1c")
        except (AttributeError, tk.TclError):  # pragma: no cover - 控件尚未创建
            pass

        # 字体别名（模块级）→ ttk 样式 → 重建控件，顺序与启动时一致。
        gui.refresh_fonts(self.root)
        self.style = gui.apply_theme(self.root, theme.palette(self._theme_name))
        # 最小窗口尺寸随字号调整。
        self.root.minsize(*self._scaled_window_size(940, 680))

        for widget in self._widget_roots:
            try:
                widget.destroy()
            except tk.TclError:  # pragma: no cover - 已被销毁
                pass
        self._widget_roots.clear()

        self._build_ui(keep_log, keep_tags)
        if keep_urls:
            self.urls_text.insert("1.0", keep_urls)
        self.log(f"界面字号已切换为「{theme.font_scale_label()}」。")
        return True

    def sync_font_selector(self) -> None:
        """同步字号下拉框的显示名称。"""
        var = getattr(self, "_font_scale_var", None)
        label = theme.font_scale_label()
        if var is not None and var.get() != label:
            var.set(label)

    def _on_font_scale_selected(self, _event: object = None) -> None:
        var = getattr(self, "_font_scale_var", None)
        if var is None:
            return
        chosen = var.get()
        if chosen == theme.font_scale_label():
            return
        if self.is_busy():
            messagebox.showinfo(
                "任务进行中",
                f"请在{self._busy_reason()}结束后更改字号。",
            )
            self.sync_font_selector()
            return
        self.switch_font_scale(theme.font_scale_for_label(chosen))

    def _build_header(self, parent: ttk.Frame) -> None:
        """顶栏按用途分组，把更多高度留给主操作区。"""
        from .. import gui

        header = ttk.Frame(parent)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, theme.gap(2)))
        header.columnconfigure(0, weight=1)

        title_box = ttk.Frame(header)
        title_box.grid(row=0, column=0, sticky="w")
        ttk.Label(title_box, text=WINDOW_TITLE, style="Title.TLabel").pack(side="left")
        self.status_var = tk.StringVar(master=self.root)
        self.status_pill = StatusPill(title_box)
        self.show_login_state()
        self.status_pill.pack(side="left", padx=(theme.gap(2), 0))

        actions = ttk.Frame(header)
        actions.grid(row=0, column=1, sticky="e")
        ttk.Button(
            actions, text="登录 / 设置饼干", style="Ghost.TButton", command=self.open_login
        ).pack(side="left")
        ttk.Button(actions, text="设置", style="Ghost.TButton", command=self.open_settings).pack(
            side="left", padx=(theme.gap(0.5), 0)
        )
        ttk.Button(
            actions, text="监控更新", style="Secondary.TButton", command=self.open_watch
        ).pack(side="left", padx=(theme.gap(1), 0))
        # 外观开关单独分组，避免在小屏大字号时挤掉标题和登录状态。
        appearance = ttk.Frame(header)
        appearance.grid(row=0, column=2, sticky="e")
        Divider(appearance, orient="vertical").pack(
            side="left", fill="y", padx=(theme.gap(2.5), theme.gap(1)), pady=theme.gap(1)
        )

        # 下拉框显示中文名称，配置仍使用 light 和 dark。
        ttk.Label(appearance, text="配色", style="Faint.TLabel").pack(
            side="left", padx=(theme.gap(1.5), theme.gap(1))
        )
        self._theme_var = tk.StringVar(master=self.root, value=self._theme_name)
        self._theme_label_var = tk.StringVar(master=self.root, value=gui.THEME_LABELS.get(self._theme_name, self._theme_name))
        theme_box = ttk.Combobox(
            appearance,
            font=gui.SMALL_FONT,
            textvariable=self._theme_label_var,
            values=[gui.THEME_LABELS.get(theme.palette(key).name, key) for key in theme.PALETTES],
            state="readonly",
            width=4,
        )
        theme_box.pack(side="left")
        theme_box.bind("<<ComboboxSelected>>", self._on_theme_label_selected)

        ttk.Label(appearance, text="字号", style="Faint.TLabel").pack(
            side="left", padx=(theme.gap(2), theme.gap(1))
        )
        self._font_scale_var = tk.StringVar(master=self.root, value=theme.font_scale_label())
        font_box = ttk.Combobox(
            appearance,
            font=gui.SMALL_FONT,
            textvariable=self._font_scale_var,
            values=[label for label, _ in theme.FONT_SCALE_CHOICES],
            state="readonly",
            width=4,
        )
        font_box.pack(side="left")
        font_box.bind("<<ComboboxSelected>>", self._on_font_scale_selected)
        self._font_scale_box = font_box
        # 滚过顶栏时不要意外触发全窗重绘。
        for box in (theme_box, font_box):
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                box.bind(sequence, lambda _e: "break")

        status_row = ttk.Frame(header)
        status_row.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(theme.gap(0.5), 0))
        ttk.Label(
            status_row,
            text="公开串可直接导出，受限版块请先登录。",
            style="Muted.TLabel",
        ).pack(side="left")

        self.watch_status_var = tk.StringVar(master=self.root, value="")
        self.watch_pill = StatusPill(status_row, "", tone="accent")
        ttk.Label(status_row, textvariable=self.watch_status_var, style="Faint.TLabel").pack(
            side="right"
        )

        def fit_header(_event: tk.Event) -> None:
            needed = sum(box.winfo_reqwidth() for box in (title_box, actions, appearance))
            compact = header.winfo_width() < needed + theme.gap(1)
            if int(appearance.grid_info()["row"]) != int(compact):
                appearance.grid_configure(row=int(compact))
                actions.grid_configure(columnspan=2 if compact else 1)
                status_row.grid_configure(columnspan=2 if compact else 3)

        header.bind("<Configure>", fit_header)
        self.status_pill.bind("<Configure>", fit_header, add="+")
