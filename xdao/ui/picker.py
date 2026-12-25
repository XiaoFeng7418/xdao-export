"""按发言者筛选的选择窗口。"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .. import theme
from ..widgets import Card
from .scrolling import bind_scroll_area


class CookiePicker(tk.Toplevel):
    """从当前串首页挑选发言者，也可取消已选的其他饼干。"""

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
        existing = dict.fromkeys(target_var.get().replace(",", " ").split())
        first_page = sorted(counter, key=counter.__getitem__, reverse=True)
        others = [cookie for cookie in existing if cookie not in counter]
        # 列表按发言次数排列，写回时保留原顺序，新选的饼干追加到末尾。
        self._apply_order = dict.fromkeys([*existing, *first_page])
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
        title = "挑选饼干" if others else "第一页的饼干"
        ttk.Label(heading, text=title, style="Section.TLabel").pack(side="left")
        self._count_var = tk.StringVar(master=self)
        ttk.Label(heading, textvariable=self._count_var, style="Badge.TLabel").pack(side="right")
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)
        hint = ttk.Label(
            card.body,
            text=(
                f"列表末尾保留了 {len(others)} 个首页未出现的饼干，可取消勾选。"
                if others else "可多选，点击「应用」填入「指定饼干」。"
            ),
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

        def wrap_choice(event: tk.Event) -> None:
            # 为复选框留出宽度，长饼干和来源说明可换行。
            event.widget.configure(wraplength=max(1, event.width - theme.gap(10)))

        self.vars: dict[str, tk.BooleanVar] = {}
        for cookie in [*first_page, *others]:
            note = f"{counter[cookie]} 楼" if cookie in counter else "首页未出现"
            label = f"{cookie}（{note}）"
            if cookie == po_hash:
                label += "  ← PO"
            var = tk.BooleanVar(master=self, value=cookie in existing)
            choice = tk.Checkbutton(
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
                justify="left",
                font=gui.SMALL_FONT,
            )
            choice.pack(anchor="w", padx=theme.gap(2), pady=theme.gap(0.5), fill="x")
            choice.bind("<Configure>", wrap_choice)
            if not self.vars:
                choice.focus_set()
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
        chosen = [cookie for cookie in self._apply_order if self.vars[cookie].get()]
        self.target_var.set(" ".join(chosen))
        self.destroy()
