"""经典界面的滚轮分派和键盘焦点跟随。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import ttk

from .. import theme


def bind_form_text(text: tk.Text, submit: Callable[[], None]) -> None:
    """多行表单保留回车换行，用 Tab 切换控件、Ctrl+Enter 提交。"""
    def traverse(event: tk.Event) -> str:
        target = text.tk_focusPrev() if event.state & 1 else text.tk_focusNext()
        target.focus_set()
        return "break"

    def confirm(_event: tk.Event) -> str:
        submit()
        return "break"

    text.bind("<Tab>", traverse)
    text.bind("<Shift-Tab>", traverse)
    text.bind("<Control-Return>", confirm)


def bind_scroll_area(canvas: tk.Canvas) -> None:
    """内容建好后调用。画布的专用外框充当局部 bindtag，随窗口一起销毁。"""
    holder = canvas.master
    # FocusIn 监听会使 Tk 默认把外框当作一个可聚焦的输入项。
    holder.configure(takefocus=False)
    tag = str(holder)

    def attach(widget: tk.Misc) -> None:
        # 排在控件类之前，先拦截会误切选项的下拉框和数字框滚轮事件。
        tags = widget.bindtags()
        if tag not in tags:
            widget.bindtags((tag, *tags))
        for child in widget.winfo_children():
            attach(child)

    def wheel(event: tk.Event) -> str | None:
        target = event.widget
        up = event.num == 4 or (event.num != 5 and event.delta > 0)
        if isinstance(target, (tk.Text, tk.Listbox, ttk.Treeview)):
            start, end = target.yview()
            if (up and start > 0) or (not up and end < 1):
                return None  # 文本或列表还能往该方向滚，优先让它自己处理。
        if canvas.yview() != (0.0, 1.0):
            canvas.yview_scroll(-1 if up else 1, "units")
            return "break"
        if isinstance(target, (ttk.Combobox, ttk.Spinbox, tk.Spinbox)):
            return "break"
        return None

    def reveal(event: tk.Event) -> None:
        target = event.widget
        if not target.winfo_ismapped() or canvas.yview() == (0.0, 1.0):
            return
        border = int(canvas.cget("highlightthickness")) + int(canvas.cget("bd"))
        top = target.winfo_rooty() - canvas.winfo_rooty() - border
        height = target.winfo_height()
        viewport = canvas.winfo_height() - 2 * border
        inset = theme.gap(2)
        if top < 0:
            offset = top - inset
        elif top + height > viewport:
            offset = min(top, top + height - viewport + inset)
        else:
            return
        first, last = canvas.yview()
        canvas.yview_moveto(first + offset * (last - first) / max(1, viewport))

    attach(canvas)
    for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        holder.bind(sequence, wheel)
    holder.bind("<FocusIn>", reveal)
