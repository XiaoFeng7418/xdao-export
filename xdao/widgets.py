"""经典界面的 Tk 控件，使用当前主题配色绘制圆角和状态图标。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable

from . import theme


def round_rect_points(x1: float, y1: float, x2: float, y2: float, r: float) -> list[float]:
    """返回圆角矩形各边的切点和顶点，半径不超过短边的一半。"""
    r = max(0.0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    return [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]


def draw_round_rect(canvas: tk.Canvas, x1, y1, x2, y2, r: float, **kwargs) -> int:
    """在画布上绘制圆角矩形并返回图形 ID。"""
    # Tk 默认从相邻点的中点起弧，改用三次贝塞尔曲线让圆弧从指定切点开始。
    points = round_rect_points(x1, y1, x2, y2, r)
    points.extend(points[:2])
    path = points[:2]
    k = 0.5522847498307936  # 4/3 * tan(π/8)
    for i in range(0, 24, 6):
        sx, sy, ax, ay, bx, by, cx, cy = points[i:i + 8]
        path.extend([
            sx, sy, ax, ay, ax, ay,
            ax + k * (bx - ax), ay + k * (by - ay),
            cx + k * (bx - cx), cy + k * (by - cy), cx, cy,
        ])
    return canvas.create_polygon(path, smooth="raw", **kwargs)


class Card(tk.Frame):
    """将子控件放在 ``body`` 中。默认高度随内容调整，``stretch`` 使内容填满卡片。

    ``accent`` 在底部添加强调线，``subtle`` 隐藏描边。
    """

    def __init__(
        self,
        master: tk.Misc,
        *,
        padding: int | None = None,
        radius: int | None = None,
        accent: bool = False,
        stretch: bool = False,
        subtle: bool = False,
        **kwargs,
    ) -> None:
        pal = theme.PALETTE
        super().__init__(master, bg=pal.bg, highlightthickness=0, bd=0, **kwargs)
        self._radius = theme.gap(theme.RADIUS / theme.GAP_UNIT) if radius is None else radius
        self._accent = accent
        self._subtle = subtle
        # Canvas 内嵌窗口始终盖在图形之上，给描边和底部强调线留出空间。
        self._inset = 0 if subtle else theme.gap(0.5)
        self._bottom_inset = theme.gap(1) + self._inset if accent else self._inset
        pad = theme.gap(4) if padding is None else padding

        self._canvas = tk.Canvas(self, bg=pal.bg, highlightthickness=0, bd=0)
        self._canvas.pack(fill="both", expand=True)
        self._host: tk.Frame | None = None
        if stretch:
            # 内嵌窗口默认只占请求高度。让容器随画布缩放，body 才能向下扩展。
            self._host = tk.Frame(self._canvas, bg=pal.surface)
            self._window = self._canvas.create_window(
                self._inset, self._inset, anchor="nw", window=self._host
            )
            self.body = tk.Frame(self._host, bg=pal.surface, padx=pad, pady=pad)
            self.body.pack(fill="both", expand=True)
        else:
            self.body = tk.Frame(self._canvas, bg=pal.surface, padx=pad, pady=pad)
            self._window = self._canvas.create_window(
                self._inset, self._inset, anchor="nw", window=self.body
            )
        self._syncing = False
        self._wrap_width = 0
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        self.body.bind("<Configure>", self._on_body_configure)

    def _on_canvas_configure(self, _event=None) -> None:
        """按画布宽度布局内容，仅在 stretch 模式下同步高度。"""
        width = self._canvas.winfo_width()
        height = self._canvas.winfo_height()
        if self._host is not None:
            options = {}
            if width > 1:
                options["width"] = max(1, width - self._inset * 2)
            if height > 1:
                options["height"] = max(1, height - self._inset - self._bottom_inset)
            if options:
                self._canvas.itemconfigure(self._window, **options)
        elif width > 1:
            self._canvas.itemconfigure(self._window, width=max(1, width - self._inset * 2))
        self._redraw()

    def content_height(self) -> int:
        """按内容的请求高度计算卡片高度，包含上下描边。"""
        return self.body.winfo_reqheight() + self._inset + self._bottom_inset

    def _on_body_configure(self, _event=None) -> None:
        """画布不会自动计入内嵌窗口的请求尺寸。同步尺寸时防止 Configure 重入。"""
        if self._syncing:
            return
        if self._host is None:
            needed = self.content_height()
            if needed > 1 and int(self._canvas.cget("height")) != needed:
                self._syncing = True
                try:
                    self._canvas.configure(height=needed)
                finally:
                    self._syncing = False
        content_width = self.body.winfo_reqwidth()
        # 换行后的标签可能比 wraplength 窄。缓存最大换行宽度，避免反复遍历控件树。
        if self._wrap_width == 0:
            self._wrap_width = self._max_wraplength()
        if self._wrap_width > 0:
            content_width = max(content_width, self._wrap_width + theme.gap(12))
        content_width += self._inset * 2
        if content_width > self._canvas.winfo_reqwidth() > 1:
            self._syncing = True
            try:
                self._canvas.configure(width=content_width)
            finally:
                self._syncing = False
        self._redraw()

    def _max_wraplength(self) -> int:
        """返回子控件中最大的 wraplength，无有效值时返回 0。"""
        widest = 0
        for child in self._walk(self.body):
            try:
                # ttk 可能返回 Tcl_Obj，先转为字符串再解析。
                value = int(str(child.cget("wraplength")))
            except (tk.TclError, ValueError, TypeError):
                continue
            widest = max(widest, value)
        return widest

    @staticmethod
    def _walk(widget: tk.Misc):
        for child in widget.winfo_children():
            yield child
            yield from Card._walk(child)

    def refresh_palette(self) -> None:
        """主题切换时重绘 Canvas 中的卡片表面和描边。"""
        self._redraw()

    def _redraw(self) -> None:
        canvas = self._canvas
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width <= 2 or height <= 2:
            return
        canvas.delete("bg")
        pal = theme.PALETTE
        # Windows 上 Tk 会把半像素向外取整。描边使用整数坐标，避免右边和底边被裁掉。
        draw_round_rect(
            canvas, 0, 0, width - 1, height - 1, self._radius,
            fill=pal.surface, outline="" if self._subtle else pal.border, width=1, tags="bg",
        )
        if self._accent:
            bar_h = theme.gap(0.75)
            bottom = height - self._inset - 0.5
            draw_round_rect(
                canvas, theme.gap(2), bottom - bar_h, theme.gap(9), bottom,
                bar_h / 2, fill=pal.accent, outline="", tags="bg",
            )
        canvas.tag_lower("bg")


class StatusPill(tk.Canvas):
    """状态胶囊，成功、警告和错误各有独立符号。"""

    def __init__(self, master: tk.Misc, text: str = "", *, tone: str = "muted", **kwargs) -> None:
        pal = theme.PALETTE
        self._font = theme.font(theme.SIZE_SMALL, bold=True)
        linespace = int(master.tk.call("font", "metrics", self._font, "-linespace"))
        self._height = kwargs.pop("height", max(theme.gap(5.5), linespace + theme.gap(1.5)))
        super().__init__(
            master,
            height=self._height,
            width=kwargs.pop("width", 1),
            bg=kwargs.pop("bg", pal.bg),
            highlightthickness=0,
            bd=0,
            **kwargs,
        )
        self._text = text
        self._tone = tone
        self.bind("<Configure>", lambda _e: self._redraw())
        self._fit_width()

    def set(self, text: str, tone: str = "muted") -> None:
        """更新文字与色调（ok / warn / danger / accent / muted）。"""
        self._text = text
        self._tone = tone
        self._fit_width()
        self._redraw()

    def _fit_width(self) -> None:
        if not self._text:
            return
        try:
            needed = self.winfo_toplevel().tk.call("font", "measure", self._font, self._text)
        except tk.TclError:  # pragma: no cover - 没有可用字体时退回估算
            needed = len(self._text) * theme.SIZE_SMALL
        self.configure(width=max(int(needed) + theme.gap(7), theme.gap(10)))

    def _tone_colors(self) -> tuple[str, str]:
        pal = theme.PALETTE
        mapping = {
            "ok": (pal.ok_soft, pal.ok),
            "warn": (pal.warn_soft, pal.warn),
            "danger": (pal.danger_soft, pal.danger),
            "accent": (pal.accent_soft, pal.accent),
            "muted": (pal.surface_hover, pal.muted),
        }
        return mapping.get(self._tone, mapping["muted"])

    def _redraw(self) -> None:
        self.delete("all")
        width = self.winfo_width()
        height = self.winfo_height()
        if width <= 2 or height <= 2 or not self._text:
            return
        background, foreground = self._tone_colors()
        # 中性底色接近窗口背景，需要描边区分。
        outline = theme.PALETTE.border if self._tone not in ("ok", "warn", "danger", "accent") else ""
        draw_round_rect(
            self, 0, 0, width - 1, height - 1, (height - 1) / 2,
            fill=background, outline=outline,
        )
        pad = theme.gap(2)
        dot = theme.gap(1.5)
        x, y = pad + dot / 2, height / 2
        r = theme.gap(1)
        line = dict(tags="symbol", fill=foreground, width=theme.gap(0.5), capstyle="round")
        if self._tone == "ok":
            self.create_line(x - r, y, x - r / 4, y + r * 0.75, x + r, y - r * 0.75, **line)
        elif self._tone == "warn":
            self.create_line(x, y - r, x, y + r / 4, **line)
            self.create_oval(x - r / 4, y + r * 0.75, x + r / 4, y + r * 1.25,
                             fill=foreground, outline="", tags="symbol")
        elif self._tone == "danger":
            self.create_line(x - r, y - r, x + r, y + r, **line)
            self.create_line(x - r, y + r, x + r, y - r, **line)
        else:
            self.create_oval(pad, y - dot / 2, pad + dot, y + dot / 2, fill=foreground, outline="")
        self.create_text(
            pad + dot + theme.gap(1.5), height / 2, text=self._text, anchor="w",
            fill=foreground, font=self._font,
        )


class ModernProgress(tk.Canvas):
    """圆角扁平进度条，支持确定/不确定两种模式。"""

    def __init__(self, master, height: int | None = None, **kwargs) -> None:
        pal = theme.PALETTE
        super().__init__(
            master,
            height=theme.gap(1.5) if height is None else height,
            bg=pal.bg,
            highlightthickness=0,
            borderwidth=0,
            **kwargs,
        )
        self._value = 0
        self._maximum = 100
        self._mode = "determinate"
        self._tone = "accent"
        self._offset = 0.0
        self._animating = False
        self._animation_id: str | None = None
        self._interval = 30
        self.bind("<Configure>", lambda _e: self._redraw())

    def set_tone(self, tone: str) -> None:
        """使用运行、成功、警告或错误的颜色。"""
        self._tone = tone if tone in ("accent", "ok", "warn", "danger") else "accent"
        self._redraw()

    def _redraw(self) -> None:
        pal = theme.PALETTE
        self.delete("all")
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 2 or h <= 2:
            return
        r = h / 2
        draw_round_rect(self, 0, 0, w, h, r, fill=pal.track, outline="")
        fill = getattr(pal, self._tone)
        if self._mode == "indeterminate":
            seg_w = max(theme.gap(8), w * 0.25)
            span = w + seg_w
            x = (self._offset * span) % span - seg_w
            draw_round_rect(self, x, 0, x + seg_w, h, r, fill=fill, outline="")
        else:
            ratio = min(1.0, self._value / self._maximum) if self._maximum > 0 else 0.0
            if ratio > 0:
                draw_round_rect(self, 0, 0, max(1, w * ratio), h, r, fill=fill, outline="")

    def start(self, interval: int = 30) -> None:
        if self._animating:
            return
        self._mode = "indeterminate"
        self._animating = True
        self._interval = max(16, interval)
        self._offset = 0.0
        self._animate()

    def _cancel_animation(self) -> None:
        self._animating = False
        if self._animation_id is not None:
            self.after_cancel(self._animation_id)
            self._animation_id = None

    def stop(self) -> None:
        self._cancel_animation()
        self._mode = "determinate"
        self._redraw()

    def set_value(self, value: float, maximum: float = 100) -> None:
        self._cancel_animation()
        self._mode = "determinate"
        self._value = value
        self._maximum = maximum
        self._redraw()

    def _animate(self) -> None:
        if not self._animating:
            return
        self._offset = (self._offset + self._interval / 1200) % 1
        self._redraw()
        self._animation_id = self.after(self._interval, self._animate)

    def destroy(self) -> None:
        self._cancel_animation()
        super().destroy()


class FlatText(tk.Frame):
    """通过 ``text`` 访问内嵌的 tk.Text。外层画布负责圆角和焦点描边。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        height: int = 4,
        font: tuple | None = None,
        padding: int | None = None,
        wrap: str = "word",
        state: str = tk.NORMAL,
        **kwargs,
    ) -> None:
        pal = theme.PALETTE
        super().__init__(master, bg=pal.surface, highlightthickness=0, bd=0, **kwargs)
        self._radius = theme.gap(theme.RADIUS_SMALL / theme.GAP_UNIT)
        pad = theme.gap(2) if padding is None else padding
        # 焦点线占用内边距，避免聚焦时截断最后一行。
        self._bottom_inset = 2 if pad > 0 else 1
        self._focused = False
        self._hovered = False
        text_font = font or theme.font(theme.SIZE_BODY)
        linespace = self._measure_linespace(text_font)
        line_gap = theme.gap(0.5)
        self._minimum_lines = height
        self._line_height = linespace + line_gap
        self._height_padding = pad * 2 + 2
        canvas_height = height * self._line_height + self._height_padding

        self._canvas = tk.Canvas(
            self, bg=pal.surface, highlightthickness=0, bd=0, width=1, height=canvas_height
        )
        self._canvas.pack(fill="x", expand=False)
        self.text = tk.Text(
            self._canvas,
            height=height,
            wrap=wrap,
            state=state,
            takefocus=int(state != tk.DISABLED),
            bg=pal.disabled_surface if state == tk.DISABLED else pal.surface_sunken,
            fg=pal.disabled_text if state == tk.DISABLED else pal.text,
            insertbackground=pal.text,
            selectbackground=pal.accent_soft,
            selectforeground=pal.text,
            spacing3=line_gap,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=text_font,
            padx=pad,
            pady=max(0, pad - 1),
        )
        self._window = self._canvas.create_window(0, 0, anchor="nw", window=self.text)
        self._canvas.bind("<Configure>", self._on_configure)
        self.text.bind("<FocusIn>", lambda _e: self._set_focus(True))
        self.text.bind("<FocusOut>", lambda _e: self._set_focus(False))
        self.text.bind("<Enter>", lambda _e: self._set_hover(True))
        self.text.bind("<Leave>", lambda _e: self._set_hover(False))

    def fit_height(self, height: int, *, max_lines: int) -> None:
        """按整行增减高度，保留初始行数作为下限。"""
        available = (height - self._height_padding) // self._line_height
        lines = max(self._minimum_lines, min(available, max_lines))
        if lines != int(self.text.cget("height")):
            self.text.configure(height=lines)
            self._canvas.configure(height=lines * self._line_height + self._height_padding)

    def set_enabled(self, enabled: bool) -> None:
        """同时切换编辑状态和禁用配色。"""
        self.text.configure(
            state=tk.NORMAL if enabled else tk.DISABLED,
            takefocus=int(enabled),
        )
        self._apply_field_colors()
        self._redraw()

    def refresh_palette(self) -> None:
        """按当前主题更新文字、背景和描边的颜色。"""
        self._apply_field_colors()
        self._redraw()

    def _field_colors(self) -> tuple[str, str]:
        pal = theme.PALETTE
        if self.text.cget("state") == tk.DISABLED:
            return pal.disabled_surface, pal.disabled_text
        return (pal.surface if self._focused else pal.surface_sunken), pal.text

    def _apply_field_colors(self) -> None:
        background, foreground = self._field_colors()
        self.text.configure(bg=background, fg=foreground)

    @staticmethod
    def _measure_linespace(text_font: tuple) -> int:
        """返回字体行高（像素），不含额外行距。"""
        try:
            probe = tk.font.Font(font=text_font)
            return int(probe.metrics("linespace")) or theme.gap(4)
        except Exception:  # noqa: BLE001
            return theme.gap(4)

    def _set_focus(self, focused: bool) -> None:
        self._focused = focused
        self._apply_field_colors()
        self._redraw()

    def _set_hover(self, hovered: bool) -> None:
        self._hovered = hovered
        self._redraw()

    def _on_configure(self, _event=None) -> None:
        width = self._canvas.winfo_width()
        height = self._canvas.winfo_height()
        inset = 1
        self._canvas.itemconfigure(
            self._window, width=max(1, width - inset * 2), height=max(1, height - inset - self._bottom_inset)
        )
        self._canvas.coords(self._window, inset, inset)
        self._redraw()

    def _redraw(self) -> None:
        canvas = self._canvas
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width <= 2 or height <= 2:
            return
        pal = theme.PALETTE
        canvas.delete("border")
        enabled = self.text.cget("state") != tk.DISABLED
        if not enabled:
            outline = pal.border
        elif self._focused:
            outline = pal.accent
        else:
            outline = pal.border_strong if self._hovered else pal.border
        canvas.configure(bg=pal.surface)
        draw_round_rect(
            canvas, 0, 0, width - 1, height - 1, self._radius,
            fill=self.text.cget("bg"), outline=outline, width=1, tags="border",
        )
        if enabled and self._focused and width > self._radius * 2:
            canvas.create_line(
                self._radius, height - 1, width - self._radius, height - 1,
                fill=pal.accent, width=self._bottom_inset, capstyle="round", tags=("border", "focus-line"),
            )
        canvas.tag_raise(self._window)


class SectionHeading(tk.Frame):
    """卡片分组标题，可附一行说明。"""

    def __init__(self, master: tk.Misc, title: str, subtitle: str = "", **kwargs) -> None:
        super().__init__(master, bg=theme.PALETTE.surface, **kwargs)
        tk.Label(
            self, text=title, bg=theme.PALETTE.surface, fg=theme.PALETTE.text,
            font=theme.font(theme.SIZE_SUBHEAD, bold=True), anchor="w",
        ).pack(anchor="w")
        if subtitle:
            tk.Label(
                self, text=subtitle, bg=theme.PALETTE.surface, fg=theme.PALETTE.faint,
                font=theme.font(theme.SIZE_SMALL), anchor="w", justify="left",
            ).pack(anchor="w", pady=(theme.gap(0.5), 0))


class Divider(tk.Frame):
    """用 1 像素的 Frame 绘制横向或竖向分隔线，避开 clam 主题的立体边框。"""

    def __init__(self, master: tk.Misc, *, orient: str = "horizontal", **kwargs) -> None:
        size = {"height": 1} if orient == "horizontal" else {"width": 1}
        super().__init__(
            master, bg=theme.PALETTE.border, highlightthickness=0, bd=0, **size, **kwargs
        )


class LinkLabel(tk.Label):
    """支持单击、回车和空格键的链接式按钮。"""

    def __init__(self, master: tk.Misc, text: str, command: Callable[[], None], **kwargs) -> None:
        pal = theme.PALETTE
        background = kwargs.pop("bg", pal.bg)
        super().__init__(
            master,
            text=text,
            fg=pal.accent,
            bg=background,
            font=theme.font(theme.SIZE_SMALL),
            cursor="hand2",
            takefocus=kwargs.pop("takefocus", 1),
            highlightthickness=1,
            highlightbackground=background,
            highlightcolor=pal.accent,
            disabledforeground=pal.disabled_text,
            **kwargs,
        )

        def invoke(_event) -> None:
            if self.cget("state") != tk.DISABLED:
                command()

        self.bind("<Button-1>", invoke)
        self.bind("<Return>", invoke)
        self.bind("<space>", invoke)
        self.bind("<Enter>", lambda _e: self.configure(fg=theme.PALETTE.accent_hover))
        self.bind("<Leave>", lambda _e: self.configure(fg=theme.PALETTE.accent))


__all__ = [
    "Card",
    "Divider",
    "FlatText",
    "LinkLabel",
    "ModernProgress",
    "SectionHeading",
    "StatusPill",
    "draw_round_rect",
    "round_rect_points",
]
