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
        """按当前配色把整个界面画一遍（切换主题时也会再调一次）。

        原生控件在创建时就保存了当时的颜色，所以换肤不能
        只改 ``theme.PALETTE``：必须销毁旧控件、按新配色重画。用户填过的
        串网址、日志正文等状态存在 ``StringVar``/文本里，由调用方传进来。
        """
        outer = ttk.Frame(self.root, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(1, weight=1)
        outer.rowconfigure(1, weight=1)
        self._remember_theme_widget(outer)

        self._build_header(outer)
        self._build_settings_column(outer)
        self._build_activity_card(outer)
        if log_text:
            # 日志框建出来就是 disabled（只读），直接 insert 什么也写不进去，
            # 所以先开门、写完再关上 —— 切换主题时旧日志才不会丢。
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
        """换配色并立刻重画界面。返回是否真的换了（同一个主题返回 False）。

        导出/监控正在跑时**不要**调它：工作线程还在往旧控件投递消息，中途重建
        界面容易丢一条进度或弹一半的对话框（``_poll_export`` 还在按旧控件刷进度）。
        这条判断在 :meth:`_on_theme_selected` 里做（那里能提示用户）。
        """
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
        except (AttributeError, tk.TclError):  # pragma: no cover - 没建起来过
            pass
        try:
            # 重建会把输入框清空，用户手打的串网址得留下来
            keep_urls = self.urls_text.get("1.0", "end-1c")
        except (AttributeError, tk.TclError):  # pragma: no cover - 没建起来过
            pass

        theme.set_palette(palette)
        self.style = gui.apply_theme(self.root, palette)
        # 旧配色对象要在 refresh_colors() 之前拿到：那一步会把 _PAL 换成新的，
        # 之后再拿"旧色"就只能拿到新色，对话框迁移会整个失效。
        previous = gui._PAL
        gui.refresh_colors()
        self.root.configure(bg=gui._PAL.bg)
        # 已打开的对话框不在重建范围内，单独迁移它们的颜色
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
        """把下拉框的显示值对齐当前主题（切换后要回写，否则显示不同步）。"""
        from .. import gui

        var = getattr(self, "_theme_var", None)
        if var is not None and var.get() != self._theme_name:
            var.set(self._theme_name)
        label_var = getattr(self, "_theme_label_var", None)
        label = gui.THEME_LABELS.get(self._theme_name, self._theme_name)
        if label_var is not None and label_var.get() != label:
            label_var.set(label)

    def _on_theme_label_selected(self, _event: object = None) -> None:
        """下拉框里选的是中文名：先换回 light / dark 写进 ``_theme_var``，再走原来的切换逻辑。"""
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
                "正在忙",
                "导出或监控正在跑，等它结束再换配色吧。\n"
                "（中途换配色会重建界面，进度和日志容易错位。）",
            )
            self.sync_theme_selector()
            return
        self.switch_theme(chosen)

    # ---------- 界面搭建 ----------

    def _scaled_window_size(self, width: int, height: int) -> tuple[int, int]:
        """把窗口尺寸按当前界面字号比例放大，但不许大过屏幕。

        字号调大后控件跟着变大，窗口不放大就会满屏滚动条；可窗口比屏幕还大又
        根本没法用（1366x768 的笔记本很常见）。所以放大之后跟屏幕比一次，
        取小的那个 —— 宁可滚动，也不给一个点不到的窗口。
        """
        scale = theme.font_scale() * theme.dpi_scale()
        scaled = (int(round(width * scale)), int(round(height * scale)))
        try:
            max_width = self.root.winfo_screenwidth() - 40
            max_height = self.root.winfo_screenheight() - 80
        except tk.TclError:  # pragma: no cover - 没有显示环境
            return scaled
        return min(scaled[0], max_width), min(scaled[1], max_height)

    def switch_font_scale(self, scale, *, persist: bool = True) -> bool:
        """换界面字号比例并立刻重画界面。返回是否真的换了。

        需要重建整个界面：Tk 的全局 scaling 只对**之后**新建的控件生效，
        已经建好的控件不会重新排版（2026-10-16 实测：把 ``tk scaling`` 调到
        2.0，原控件的请求尺寸一个像素都没变）。所以换字号和换配色是同一件事 ——
        改全局比例 → 销毁旧控件 → 按新尺寸重画一遍。

        注意：**已经打开的对话框不会跟着变**（它们的控件也是旧尺寸），换完字号
        再打开一次就对了 —— 和换配色时的处理一致。
        """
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
        except (AttributeError, tk.TclError):  # pragma: no cover - 没建起来过
            pass
        try:
            keep_urls = self.urls_text.get("1.0", "end-1c")
        except (AttributeError, tk.TclError):  # pragma: no cover - 没建起来过
            pass

        # 字体别名（模块级）→ ttk 样式 → 重建控件，顺序与启动时一致。
        gui.refresh_fonts(self.root)
        self.style = gui.apply_theme(self.root, theme.palette(self._theme_name))
        # 窗口下限跟着字号走：字大了窗口却卡在旧下限，内容会被挤成滚动条。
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
        """把字号下拉框的显示值对齐当前比例（切换后要回写，否则显示不同步）。"""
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
                "正在忙",
                "导出或监控正在跑，等它结束再换字号吧。\n"
                "（中途换字号会重建界面，进度和日志容易错位。）",
            )
            self.sync_font_selector()
            return
        self.switch_font_scale(theme.font_scale_for_label(chosen))

    def _build_header(self, parent: ttk.Frame) -> None:
        """顶栏按用途分组，把更多高度留给主操作区。"""
        from .. import gui

        header = ttk.Frame(parent)
        # 顶栏与下方两栏之间留 8px，与两栏之间、卡片之间的间距同一档。
        # 别再加大：1028x728（1366x768 屏幕把窗口夹小后的尺寸）下左栏只剩几像素余量。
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

        # 配色开关：立即生效（重建界面），不忙的时候才允许切。
        # 显示中文名，``_theme_var`` 里仍是 light / dark（切换逻辑与配置都认它）。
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

        # 字号开关：和配色一样是"改了立刻重建界面"，忙的时候不让切。
        # 档位存在 theme.FONT_SCALE_CHOICES —— 那里是界面字号的唯一真源。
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
        # 存一份：重建界面后用例（tests/test_gui_entry.py）要核对档位表本身，
        # 而不只是核对那个 StringVar 的当前值。
        self._font_scale_box = font_box
        # 滚过顶栏时不要意外触发全窗重绘。
        for box in (theme_box, font_box):
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                box.bind(sequence, lambda _e: "break")

        status_row = ttk.Frame(header)
        status_row.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(theme.gap(0.5), 0))
        # 登录状态在弹窗里改，这里不重复造按钮，只留提示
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
