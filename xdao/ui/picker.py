"""按发言者筛选的选择窗口。"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .. import theme
from ..widgets import Card
from .scrolling import bind_scroll_area


class CookiePicker(tk.Toplevel):
    """从当前串的第一页选择发言者饼干。"""

    def __init__(
        self,
        master: tk.Tk,
        counter: dict[str, int],
        po_hash: str,
        target_var: tk.StringVar,
    ) -> None:
        from .. import gui

        super().__init__(master)
        gui._set_dialog_appearance(self)
        self.target_var = target_var
        self.title("挑选饼干")
        size = theme.gap(110 * max(1.0, theme.font_scale()))
        width = min(size, self.winfo_screenwidth() - theme.gap(10))
        height = min(size, self.winfo_screenheight() - theme.gap(20))
        self.geometry(f"{width}x{height}")
        self.minsize(min(width, theme.gap(95)), min(height, theme.gap(90)))
        self.transient(master)
        self.grab_set()

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        heading = ttk.Frame(outer)
        heading.pack(fill="x", pady=(0, theme.gap(2)))
        ttk.Label(heading, text="第一页的饼干", style="Section.TLabel").pack(side="left")
        self._count_var = tk.StringVar(master=self)
        ttk.Label(heading, textvariable=self._count_var, style="Badge.TLabel").pack(side="right")
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)
        hint = ttk.Label(
            card.body,
            text="可多选，点击「应用」填入「指定饼干」。",
            style="CardMuted.TLabel",
            justify="left",
        )
        hint.pack(fill="x")
        gui.wrap_to_width(hint)

        buttons = ttk.Frame(card.body, style="Card.TFrame")
        buttons.pack(side="bottom", fill="x", pady=(theme.gap(2.5), 0))
        list_frame = ttk.Frame(card.body, style="Card.TFrame")
        list_frame.pack(fill="both", expand=True, pady=(theme.gap(2), 0))
        canvas = tk.Canvas(
            list_frame,
            bg=gui._PAL.surface,
            highlightthickness=1,
            highlightbackground=gui._PAL.border,
            highlightcolor=gui._PAL.accent,
        )
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=gui._PAL.surface)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width - 2))
        canvas.configure(yscrollcommand=scroll.set)
        # 先保留滚动条的宽度，否则画布会在窄窗口占满整行。
        scroll.pack(side="right", fill="y", padx=(theme.gap(1), 0))
        canvas.pack(side="left", fill="both", expand=True)
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))

        existing = set(target_var.get().replace(",", " ").split())
        self.vars: dict[str, tk.BooleanVar] = {}
        for cookie, count in sorted(counter.items(), key=lambda kv: -kv[1]):
            label = f"{cookie}（{count} 楼）"
            if cookie == po_hash:
                label += "  ← PO"
            var = tk.BooleanVar(master=self, value=cookie in existing)
            tk.Checkbutton(
                inner,
                text=label,
                variable=var,
                command=self._update_count,
                takefocus=True,
                bg=gui._PAL.surface,
                activebackground=gui._PAL.surface_hover,
                fg=gui._PAL.text,
                activeforeground=gui._PAL.text,
                selectcolor=gui._PAL.accent_soft,
                highlightthickness=1,
                highlightbackground=gui._PAL.surface,
                highlightcolor=gui._PAL.accent,
                bd=0,
                anchor="w",
                font=gui.SMALL_FONT,
            ).pack(anchor="w", padx=theme.gap(2), pady=theme.gap(0.5), fill="x")
            self.vars[cookie] = var
        self._update_count()
        bind_scroll_area(canvas)

        cancel = ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy)
        apply = ttk.Button(buttons, text="应用", command=self._apply)
        select_all = ttk.Button(
            buttons, text="全选", style="Secondary.TButton", command=lambda: self._set_all(True)
        )
        clear = ttk.Button(
            buttons, text="全不选", style="Card.Ghost.TButton", command=lambda: self._set_all(False)
        )
        gui.fold_buttons_when_narrow(buttons, [select_all, clear], [apply, cancel])
        self.bind("<Escape>", lambda _event: self.destroy())

    def _update_count(self) -> None:
        selected = sum(var.get() for var in self.vars.values())
        self._count_var.set(f"已选 {selected} / {len(self.vars)}")

    def _set_all(self, value: bool) -> None:
        for var in self.vars.values():
            var.set(value)
        self._update_count()

    def _apply(self) -> None:
        chosen = [cookie for cookie, var in self.vars.items() if var.get()]
        self.target_var.set(" ".join(chosen))
        self.destroy()
