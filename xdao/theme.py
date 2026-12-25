"""经典界面的配色、字体、布局尺寸和 ttk 样式。"""

from __future__ import annotations

import struct
import sys
import zlib
from dataclasses import dataclass, fields
from functools import lru_cache
from math import hypot

from .dwm import _colorref as _colorref, style_frame
from .theme_rules import (
    FONT_SCALE_CHOICES,
    FONT_SCALE_MAX,
    FONT_SCALE_MIN,
    PALETTE_NAMES,
    normalize_font_scale,
)

try:
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import ttk
except ImportError:  # pragma: no cover —— 只在缺 tkinter 的解释器上走到
    # 无 Tk 时仍可导入配色和尺寸定义。
    tk = None  # type: ignore[assignment]
    tkfont = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]


@dataclass(frozen=True)
class Palette:
    """按控件用途和交互状态组织的主题配色。"""

    name: str
    bg: str  # 窗口背景
    surface: str  # 卡片背景
    surface_sunken: str  # 输入框和日志背景
    surface_hover: str  # 卡片按钮悬停背景
    border: str  # 常规描边
    border_strong: str  # 强调描边
    text: str  # 主文字
    muted: str  # 次要文字
    faint: str  # 脚注
    accent: str  # 主色
    accent_hover: str
    accent_active: str  # 按下时
    accent_soft: str  # 选中背景
    on_accent: str  # 主色底上的文字
    ok: str
    ok_soft: str
    warn: str
    warn_soft: str
    danger: str
    danger_soft: str
    disabled_surface: str
    disabled_text: str
    track: str  # 进度条/滑槽底色
    shadow: str  # 卡片投影


#: 正文、辅助文字和状态文字与背景的对比度至少为 4.5，见 tests/test_theme.py。
LIGHT = Palette(
    name="light",
    bg="#f1f3f7",
    surface="#ffffff",
    surface_sunken="#f8f9fb",
    surface_hover="#edf0f6",
    border="#dce1ea",
    border_strong="#78859a",
    text="#192131",
    muted="#44516a",
    faint="#5b6880",
    accent="#2257cc",
    accent_hover="#2c62d5",
    accent_active="#1844aa",
    accent_soft="#e7efff",
    on_accent="#ffffff",
    ok="#067050",
    ok_soft="#def5eb",
    warn="#8b5005",
    warn_soft="#fff2d9",
    danger="#b42438",
    danger_soft="#fce8ed",
    disabled_surface="#e8ebf1",
    disabled_text="#737e90",
    track="#e1e6ef",
    shadow="#d7dce6",
)

DARK = Palette(
    name="dark",
    bg="#15181f",
    surface="#20242d",
    surface_sunken="#181c24",
    surface_hover="#2c313d",
    border="#343b48",
    border_strong="#717f95",
    text="#ecf0f7",
    muted="#bbc5d6",
    faint="#9aa7bc",
    accent="#9bbcff",
    accent_hover="#b4ceff",
    accent_active="#84aaf7",
    accent_soft="#243755",
    on_accent="#0f1a2e",
    ok="#71d6b0",
    ok_soft="#173a32",
    warn="#f0c066",
    warn_soft="#43361d",
    danger="#ff9aa6",
    danger_soft="#472a31",
    disabled_surface="#282d37",
    disabled_text="#8894a9",
    track="#363e4e",
    shadow="#101218",
)

PALETTES = {LIGHT.name: LIGHT, DARK.name: DARK}
PALETTE = LIGHT


def palette(name: str | None = None) -> Palette:
    """按名称查找配色，名称缺失或未知时返回当前配色。"""
    if not name:
        return PALETTE
    return PALETTES.get(name, PALETTE)


def set_palette(pal: Palette) -> Palette:
    """更新当前配色。已有控件需另行应用样式或更新颜色。"""
    global PALETTE
    PALETTE = pal
    return PALETTE


#: Windows 优先使用微软雅黑以保持中文行高，其次使用 Segoe UI。
UI_FONT_CANDIDATES = (
    "Microsoft YaHei UI",
    "微软雅黑",
    "Microsoft YaHei",
    "Segoe UI Variable Text",
    "Segoe UI Variable",
    "Segoe UI",
    "PingFang SC",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "Helvetica Neue",
    "DejaVu Sans",
)
MONO_FONT_CANDIDATES = ("Cascadia Mono", "Consolas", "JetBrains Mono", "Menlo", "DejaVu Sans Mono")

#: 按候选列表分别缓存界面和等宽字体。
_FONT_CACHE: dict[tuple[str, ...], str] = {}


def _available_families(root: tk.Misc | None) -> set[str]:
    """返回经 casefold 处理的字体族名，无法枚举时返回空集合。"""
    if tk is None:
        return set()
    default = tk._default_root  # noqa: SLF001 —— 没有根窗口时枚举不了字体
    for source in (root, default):
        if source is None:
            continue
        try:
            if source.winfo_exists():
                return {name.casefold() for name in tkfont.families(source)}
        except tk.TclError:  # 根已销毁，或纯 Tcl 解释器没有加载 Tk
            continue
    return set()


def _first_available(candidates: tuple[str, ...], fallback: str, available: set[str]) -> str:
    """按候选顺序选择字体。没有匹配项时使用指定的后备字体。"""
    if candidates in _FONT_CACHE:
        return _FONT_CACHE[candidates]
    if not available:
        # Tk 尚未就绪时暂用首选字体，避免缓存未经验证的字体名。
        return candidates[0]

    chosen = next((name for name in candidates if name.casefold() in available), fallback)
    _FONT_CACHE[candidates] = chosen
    return chosen


FALLBACK_UI_FONT = "TkDefaultFont"
FALLBACK_MONO_FONT = "TkFixedFont"


#: 根窗口创建后由 resolve_fonts 更新。
FONT_UI = UI_FONT_CANDIDATES[0]
FONT_MONO = MONO_FONT_CANDIDATES[0]


def resolve_fonts(root: tk.Misc | None = None) -> tuple[str, str]:
    """更新界面和等宽字体。首次成功枚举后缓存两者，根窗口销毁后仍可复用。"""
    global FONT_UI, FONT_MONO
    available = set() if len(_FONT_CACHE) == 2 else _available_families(root)
    FONT_UI = _first_available(UI_FONT_CANDIDATES, FALLBACK_UI_FONT, available)
    FONT_MONO = _first_available(MONO_FONT_CANDIDATES, FALLBACK_MONO_FONT, available)
    return FONT_UI, FONT_MONO


# 基础字号，单位为点。
SIZE_TITLE = 18
SIZE_METRIC = 20
SIZE_HEADING = 12
SIZE_SUBHEAD = 11
SIZE_BODY = 10
SIZE_SMALL = 9

#: 字号档位和取值范围由 theme_rules 定义。
FONT_SCALE = 1.0

#: 系统按 DPI 将点数换算成像素，只有以像素指定的布局尺寸需要手动缩放。
DPI_SCALE = 1.0


def normalize_dpi_scale(value: object, fallback: float = 1.0) -> float:
    """将系统缩放限制在 1.0 到 3.0 之间，无法解析或为 NaN 时返回 fallback。"""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    if number != number:  # NaN
        return fallback
    return min(max(number, 1.0), 3.0)


def set_dpi_scale(scale: object) -> float:
    """设置系统缩放比例并返回生效值。"""
    global DPI_SCALE
    DPI_SCALE = normalize_dpi_scale(scale)
    return DPI_SCALE


def dpi_scale() -> float:
    """返回系统缩放比例，1.0 表示 100%。"""
    return DPI_SCALE


def set_font_scale(scale: object) -> float:
    """设置界面字号比例并返回生效值。"""
    global FONT_SCALE
    FONT_SCALE = normalize_font_scale(scale)
    return FONT_SCALE


def font_scale() -> float:
    """返回界面字号比例，1.0 表示使用基础字号。"""
    return FONT_SCALE


def scaled(size: int) -> int:
    """按界面比例换算字号，最小为 7 点。"""
    return max(7, int(round(size * FONT_SCALE)))


def font_scale_label(scale: object = None) -> str:
    """返回最接近指定比例的档位名，默认使用当前比例。"""
    value = FONT_SCALE if scale is None else normalize_font_scale(scale)
    return min(FONT_SCALE_CHOICES, key=lambda item: abs(item[1] - value))[0]


def font_scale_for_label(label: str, fallback: float = 1.0) -> float:
    """按档位名查询字号比例，未知档位返回 fallback。"""
    for name, value in FONT_SCALE_CHOICES:
        if name == label:
            return value
    return fallback


def font(size: int = SIZE_BODY, *, bold: bool = False) -> tuple:
    """返回按当前字号比例缩放的界面字体。"""
    point = scaled(size)
    return (FONT_UI, point, "bold") if bold else (FONT_UI, point)


def mono(size: int = SIZE_SMALL, *, bold: bool = False) -> tuple:
    """返回日志使用的等宽字体。"""
    point = scaled(size)
    return (FONT_MONO, point, "bold") if bold else (FONT_MONO, point)


GAP_UNIT = 4
#: 卡片和浮层使用大圆角，输入控件使用小圆角。
RADIUS = 8
RADIUS_SMALL = 4

#: 固定左栏宽度，避免滚动画布的请求宽度随窗口增长，挤占右侧日志区。
SETTINGS_COLUMN_WIDTH = 452


def settings_column_width() -> int:
    """按字号和系统缩放调整左栏宽度，给导出目录输入框和提示留出空间。"""
    return int(round(SETTINGS_COLUMN_WIDTH * FONT_SCALE * DPI_SCALE))

#: 布局完成前使用的左栏滚动区初始高度。
SETTINGS_VIEWPORT_HEIGHT = 430


def gap(steps: float = 1) -> int:
    """返回按系统缩放换算的间距，每档基准为 4 像素。"""
    return int(round(GAP_UNIT * steps * DPI_SCALE))


def indicator_size() -> int:
    """单选和复选标记的基准边长为 16 像素，随系统缩放。"""
    return max(12, gap(4))


def mix(color: str, other: str, amount: float) -> str:
    """按 amount 指定的比例混入 other，比例限于 0 到 1，返回 ``#rrggbb``。"""
    amount = min(max(float(amount), 0.0), 1.0)
    first = [int(color[index:index + 2], 16) for index in (1, 3, 5)]
    second = [int(other[index:index + 2], 16) for index in (1, 3, 5)]
    return "#" + "".join(
        f"{round(a + (b - a) * amount):02x}" for a, b in zip(first, second, strict=True)
    )


#: 供测试逐项核对的 ttk 样式名。
STYLE_NAMES = (
    ".",
    "TFrame",
    "TLabel",
    "Card.TFrame",
    "Card.TLabel",
    "CardHeading.TLabel",
    "CardSub.TLabel",
    "CardMuted.TLabel",
    "CardFaint.TLabel",
    "Section.TLabel",
    "Muted.TLabel",
    "Faint.TLabel",
    "Title.TLabel",
    "Subtitle.TLabel",
    "CardMetric.TLabel",
    "Accent.TLabel",
    "Ok.TLabel",
    "Warn.TLabel",
    "Danger.TLabel",
    "CardAccent.TLabel",
    "CardOk.TLabel",
    "CardWarn.TLabel",
    "CardDanger.TLabel",
    "Badge.TLabel",
    "TButton",
    "Secondary.TButton",
    "Ghost.TButton",
    "Card.Ghost.TButton",
    "Danger.TButton",
    "TEntry",
    "TSpinbox",
    "TCombobox",
    "ComboboxPopdownFrame",
    "TCheckbutton",
    "Card.TCheckbutton",
    "TRadiobutton",
    "Card.TRadiobutton",
    "Segment.TRadiobutton",
    "Treeview",
    "Treeview.Heading",
    "TNotebook",
    "TNotebook.Tab",
    "TSeparator",
    "TLabelframe",
    "TLabelframe.Label",
    "Horizontal.TProgressbar",
    "Vertical.TScrollbar",
    "Horizontal.TScrollbar",
    "Card.Vertical.TScrollbar",
    "Card.Horizontal.TScrollbar",
)

PALETTE_FIELDS = tuple(field.name for field in fields(Palette) if field.name != "name")


def color_map(old: Palette, new: Palette) -> dict[str, str]:
    """生成原生控件换肤用的颜色映射。

    多个字段共用旧色值时以声明顺序为准。例如浅色主题中 surface 和
    on_accent 都是白色，原生卡片按 surface 迁移，按钮文字由 ttk 处理。
    """
    mapping: dict[str, str] = {}
    for field_name in PALETTE_FIELDS:
        mapping.setdefault(getattr(old, field_name), getattr(new, field_name))
    return mapping


def apply_titlebar(window: tk.Misc, pal: Palette | None = None) -> None:
    """在 Windows 上按主题更新标题栏和边框。系统不支持时保留原样。"""
    if sys.platform != "win32" or tk is None:
        return
    pal = pal or PALETTE
    try:
        import ctypes
        from ctypes import wintypes

        # Tk 提供的是客户区 HWND。GA_ROOT 找到系统窗口框架，且不跟随 owner。
        get_ancestor = ctypes.windll.user32.GetAncestor
        get_ancestor.argtypes = (wintypes.HWND, wintypes.UINT)
        get_ancestor.restype = wintypes.HWND
        hwnd = get_ancestor(window.winfo_id(), 2)
        if not hwnd:
            return
        style_frame(hwnd, sys.getwindowsversion().build, is_dark=pal.name == "dark",
                    bg=pal.bg, text=pal.text, border=pal.border)
    except Exception:  # noqa: BLE001 —— 装饰性能力失败不能挡住开窗或测试替身
        pass


def _style_combobox_lists(root: tk.Misc, pal: Palette) -> None:
    """通过 Tk 选项库设置新下拉列表的配色与字体，并直接更新已有列表。"""
    options = {
        "background": ("background", pal.surface),
        "foreground": ("foreground", pal.text),
        "selectBackground": ("selectbackground", pal.accent),
        "selectForeground": ("selectforeground", pal.on_accent),
        "borderWidth": ("borderwidth", 0),
        "highlightThickness": ("highlightthickness", 0),
        "selectBorderWidth": ("selectborderwidth", 0),
        "activeStyle": ("activestyle", "none"),
        "font": ("font", font(SIZE_BODY)),
    }
    try:
        for pattern, (_, value) in options.items():
            root.option_add(f"*TCombobox*Listbox.{pattern}", value)
        # Tk 8.6 的候选列表不在 Tkinter 的子控件表里，直接查 Tcl。
        configure = [item for name, value in options.values() for item in (f"-{name}", value)]
        stack = root.winfo_children()
        while stack:
            widget = stack.pop()
            if isinstance(widget, ttk.Combobox):
                listbox = f"{widget}.popdown.f.l"
                if root.tk.getboolean(root.tk.call("winfo", "exists", listbox)):
                    root.tk.call(listbox, "configure", *configure)
            else:
                stack.extend(widget.winfo_children())
    except tk.TclError:  # pragma: no cover - 精简版 Tk 或其他平台私有布局
        pass


def apply_theme(root: tk.Misc, pal: Palette | None = None) -> ttk.Style:
    """应用 ttk 样式并返回 Style 对象。

    可在同一根窗口上重复调用，窗口可以隐藏。原生 tk 控件需由调用方更新颜色。
    """
    global PALETTE
    pal = pal or PALETTE
    PALETTE = pal
    resolve_fonts(root)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")  # clam 支持自定义背景色。
    except tk.TclError:  # pragma: no cover - 极少数精简版 Tk
        pass

    _style_combobox_lists(root, pal)
    apply_titlebar(root, pal)
    if sys.platform == "win32" and not root.winfo_ismapped():
        # 主窗口初次绘制时，外层系统框架可能还没有创建。
        root.after_idle(apply_titlebar, root)

    # 基础
    style.configure(
        ".", background=pal.bg, foreground=pal.text, font=font(SIZE_BODY),
        bordercolor=pal.border, lightcolor=pal.border, darkcolor=pal.border,
        focuscolor=pal.accent, selectbackground=pal.accent, selectforeground=pal.on_accent,
    )
    style.map(
        ".", background=[], foreground=[("disabled", pal.disabled_text)],
        selectbackground=[("!focus", pal.accent_soft)],
        selectforeground=[("!focus", pal.text)],
    )
    style.configure("TFrame", background=pal.bg)
    style.configure("TLabel", background=pal.bg, foreground=pal.text)

    # 卡片
    style.configure("Card.TFrame", background=pal.surface)
    style.configure("Card.TLabel", background=pal.surface, foreground=pal.text)
    style.configure(
        "CardHeading.TLabel",
        background=pal.surface,
        foreground=pal.text,
        font=font(SIZE_SUBHEAD, bold=True),
    )
    style.configure(
        "CardSub.TLabel",
        background=pal.surface,
        foreground=pal.muted,
        font=font(SIZE_SMALL),
    )
    style.configure(
        "CardMuted.TLabel",
        background=pal.surface,
        foreground=pal.muted,
        font=font(SIZE_SMALL),
    )
    style.configure(
        "CardFaint.TLabel",
        background=pal.surface,
        foreground=pal.faint,
        font=font(SIZE_SMALL),
    )

    # 窗口背景上的标题
    style.configure("Title.TLabel", background=pal.bg, foreground=pal.text, font=font(SIZE_TITLE, bold=True))
    style.configure("Subtitle.TLabel", background=pal.bg, foreground=pal.muted, font=font(SIZE_SMALL))
    style.configure(
        "Section.TLabel", background=pal.bg, foreground=pal.text, font=font(SIZE_HEADING, bold=True)
    )
    style.configure("Muted.TLabel", background=pal.bg, foreground=pal.muted, font=font(SIZE_SMALL))
    style.configure("Faint.TLabel", background=pal.bg, foreground=pal.faint, font=font(SIZE_SMALL))
    style.configure(
        "CardMetric.TLabel", background=pal.surface, foreground=pal.text,
        font=font(SIZE_METRIC, bold=True),
    )
    for name, foreground in (
        ("Accent", pal.accent), ("Ok", pal.ok), ("Warn", pal.warn), ("Danger", pal.danger)
    ):
        style.configure(f"{name}.TLabel", background=pal.bg, foreground=foreground)
        style.configure(f"Card{name}.TLabel", background=pal.surface, foreground=foreground)
    style.configure(
        "Badge.TLabel",
        background=pal.accent_soft,
        foreground=pal.accent,
        font=font(SIZE_SMALL, bold=True),
        padding=(gap(1.5), gap(0.5)),
    )

    _style_buttons(root, style, pal)

    # 原生输入控件共用状态优先级，避免数字框在深色主题下沿用系统白底。
    field_border = [("disabled", pal.border), ("focus", pal.accent), ("active", pal.border_strong)]
    field_colors = [("disabled", pal.disabled_surface), ("focus", pal.surface), ("active", pal.surface_hover)]
    for name, padding in (
        ("TEntry", gap(1.5)),
        ("TCombobox", (gap(1.5), gap(1))),
        ("TSpinbox", gap(1.5)),
    ):
        style.configure(
            name, fieldbackground=pal.surface_sunken, background=pal.surface_sunken,
            foreground=pal.text, insertcolor=pal.text, arrowcolor=pal.muted,
            bordercolor=pal.border, lightcolor=pal.surface_sunken, darkcolor=pal.surface_sunken,
            padding=padding,
        )
        style.map(
            name, bordercolor=field_border, fieldbackground=field_colors,
            lightcolor=field_colors, darkcolor=field_colors,
            foreground=[("disabled", pal.disabled_text)],
            background=[("disabled", pal.disabled_surface), ("pressed", pal.accent_soft),
                        ("active", pal.surface_hover)],
            arrowcolor=[("disabled", pal.disabled_text), ("pressed", pal.accent), ("active", pal.accent)],
        )
    # 只读下拉框聚焦时保持整段文字可读，焦点由描边表示。
    style.map(
        "TCombobox",
        selectbackground=[
            ("disabled", pal.disabled_surface), ("readonly", "focus", pal.surface),
            ("readonly", "active", pal.surface_hover), ("readonly", pal.surface_sunken),
        ],
        selectforeground=[("disabled", pal.disabled_text), ("readonly", pal.text)],
    )
    style.configure(
        "ComboboxPopdownFrame", background=pal.surface, bordercolor=pal.border_strong,
        lightcolor=pal.border_strong, darkcolor=pal.border_strong, borderwidth=1, relief="solid",
    )

    # 复选框和单选按钮
    for style_name, background in (
        ("TCheckbutton", pal.bg),
        ("Card.TCheckbutton", pal.surface),
        ("TRadiobutton", pal.bg),
        ("Card.TRadiobutton", pal.surface),
    ):
        style.configure(
            style_name,
            background=background,
            foreground=pal.text,
            focuscolor=pal.accent,
            focusthickness=1,
            font=font(SIZE_BODY),
            padding=(gap(0.5), gap(0.75)),
            indicatorsize=indicator_size(),
            indicatormargin=(gap(0.5), gap(0.25), gap(1.5), gap(0.25)),
            indicatorbackground=pal.surface_sunken,
            indicatorforeground=pal.on_accent,
            upperbordercolor=pal.border_strong,
            lowerbordercolor=pal.border_strong,
        )
        indicator_border = [
            ("disabled", pal.border),
            ("focus", pal.accent),
            ("selected", pal.accent),
            ("active", pal.accent),
        ]
        style.map(
            style_name,
            background=[("disabled", background), ("active", pal.surface_hover)],
            foreground=[("disabled", pal.disabled_text)],
            indicatorbackground=[
                ("disabled", pal.disabled_surface),
                ("selected", "pressed", pal.accent_active),
                ("selected", "active", pal.accent_hover),
                ("selected", pal.accent),
                ("pressed", pal.accent_soft),
            ],
            indicatorforeground=[("disabled", pal.disabled_text)],
            upperbordercolor=indicator_border,
            lowerbordercolor=indicator_border,
        )
    _style_indicators(root, style, pal)

    # 分段选择沿用单选按钮的键盘导航和互斥行为。
    segment = "Segment.TRadiobutton"
    style.configure(
        segment, background=pal.surface_sunken, foreground=pal.muted, font=font(SIZE_BODY),
        bordercolor=pal.border, borderwidth=1, relief="flat", padding=(gap(2.5), gap(0.75)),
        focuscolor=pal.accent, focusthickness=1, anchor="center", width=0,
    )
    segment_fill = [
        ("disabled", pal.disabled_surface), ("pressed", mix(pal.accent_soft, pal.accent, 0.12)),
        ("selected", "active", mix(pal.accent_soft, pal.accent, 0.05)),
        ("selected", pal.accent_soft), ("active", pal.surface_hover), ("!active", pal.surface_sunken),
    ]
    style.map(
        segment, background=segment_fill, lightcolor=segment_fill, darkcolor=segment_fill,
        foreground=[("disabled", pal.disabled_text), ("selected", pal.accent), ("active", pal.text)],
        bordercolor=[("disabled", pal.border), ("focus", pal.accent),
                     ("selected", mix(pal.surface, pal.accent, 0.38)), ("active", pal.border_strong)],
    )
    _button_surface(root, style, segment, pal, segmented=True)

    # 监控列表
    style.configure(
        "Treeview",
        background=pal.surface,
        fieldbackground=pal.surface,
        foreground=pal.text,
        bordercolor=pal.border,
        lightcolor=pal.surface,
        darkcolor=pal.surface,
        rowheight=max(gap(7), round(gap(7) * font_scale())),
        font=font(SIZE_BODY),
        borderwidth=0,
    )
    style.map(
        "Treeview",
        background=[("disabled", pal.disabled_surface), ("selected", pal.accent_soft)],
        foreground=[("disabled", pal.disabled_text), ("selected", pal.text)],
        bordercolor=[("focus", pal.accent)],
    )
    style.configure(
        "Treeview.Heading",
        background=pal.surface_sunken,
        foreground=pal.muted,
        font=font(SIZE_SMALL, bold=True),
        relief="flat",
        padding=(gap(1.5), gap(1.25)),
        borderwidth=0,
    )
    style.map("Treeview.Heading", background=[("active", pal.surface_hover)])

    # 标签页保持等高，避免切换时内容跳动。
    style.configure(
        "TNotebook", background=pal.bg, bordercolor=pal.border,
        lightcolor=pal.border, darkcolor=pal.border, borderwidth=1,
    )
    style.configure(
        "TNotebook.Tab", background=pal.bg, foreground=pal.muted,
        bordercolor=pal.border, lightcolor=pal.border, darkcolor=pal.border,
        focuscolor=pal.accent, padding=(gap(3), gap(1.5)),
        font=font(SIZE_SMALL, bold=True),
    )
    style.map(
        "TNotebook.Tab",
        padding=[],
        background=[
            ("disabled", pal.disabled_surface),
            ("selected", pal.surface),
            ("active", pal.surface_hover),
        ],
        foreground=[("disabled", pal.disabled_text), ("selected", pal.accent)],
        lightcolor=[("focus", pal.accent)],
    )
    style.configure("TSeparator", background=pal.border)

    # 设置分组框
    style.configure(
        "TLabelframe",
        background=pal.surface,
        bordercolor=pal.border,
        lightcolor=pal.border,
        darkcolor=pal.border,
        relief="solid",
        borderwidth=1,
        padding=gap(3),
    )
    style.configure(
        "TLabelframe.Label",
        background=pal.surface,
        foreground=pal.muted,
        font=font(SIZE_SMALL, bold=True),
    )

    # 进度条
    style.configure(
        "Horizontal.TProgressbar",
        background=pal.accent,
        troughcolor=pal.track,
        bordercolor=pal.track,
        lightcolor=pal.accent,
        darkcolor=pal.accent,
        thickness=gap(1.5),
    )

    # 内容不足一屏时滑块占满滑槽，静止时降低对比度。卡片内的滑槽与卡片同色。
    thumb_rest = mix(pal.border, pal.border_strong, 0.5)
    for orient, sticky in (("Vertical", "ns"), ("Horizontal", "ew")):
        layout = [(f"{orient}.Scrollbar.trough", {
            "sticky": sticky,
            "children": [(f"{orient}.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})],
        })]
        for prefix, trough in (("", pal.bg), ("Card.", pal.surface)):
            name = f"{prefix}{orient}.TScrollbar"
            style.layout(name, layout)
            style.configure(
                name,
                background=thumb_rest,
                troughcolor=trough,
                bordercolor=trough,
                arrowcolor=pal.muted,
                lightcolor=thumb_rest,
                darkcolor=thumb_rest,
                gripcount=0,
                arrowsize=gap(2.5),
                relief="flat",
                borderwidth=0,
                width=gap(2.5),
            )
            thumb = [("pressed", pal.accent), ("active", pal.border_strong)]
            style.map(name, background=thumb, lightcolor=thumb, darkcolor=thumb)
    return style


def _style_buttons(root: tk.Misc, style: ttk.Style, pal: Palette) -> None:
    """配置按钮的交互状态。Ghost 按钮的底色取自所在窗口或卡片。"""
    # 主按钮聚焦时使用与文字相同的高对比色。
    button_common = dict(borderwidth=1, focusthickness=1, relief="flat", anchor="center", width=0)
    secondary = pal.surface_hover
    for name, base, fg, hover, pressed, border, focus, padding, face in (
        (
            "TButton", pal.accent, pal.on_accent, pal.accent_hover, pal.accent_active,
            pal.accent, pal.on_accent, (gap(4), gap(1.75)), font(SIZE_BODY, bold=True),
        ),
        (
            "Secondary.TButton", secondary, pal.text, mix(secondary, pal.text, 0.06),
            mix(secondary, pal.text, 0.12), pal.border, pal.accent,
            (gap(3), gap(1.25)), font(SIZE_SMALL, bold=True),
        ),
        (
            "Ghost.TButton", pal.bg, pal.muted, pal.surface_hover, mix(pal.surface_hover, pal.text, 0.08),
            pal.bg, pal.accent, (gap(2), gap(1)), font(SIZE_SMALL),
        ),
        (
            "Card.Ghost.TButton", pal.surface, pal.muted, pal.surface_hover,
            mix(pal.surface_hover, pal.text, 0.08), pal.surface, pal.accent,
            (gap(2), gap(1)), font(SIZE_SMALL),
        ),
        (
            "Danger.TButton", pal.danger_soft, pal.danger, mix(pal.danger_soft, pal.danger, 0.12),
            mix(pal.danger_soft, pal.danger, 0.22), pal.danger, pal.danger,
            (gap(3), gap(1.25)), font(SIZE_SMALL, bold=True),
        ),
    ):
        style.configure(
            name, background=base, foreground=fg, bordercolor=border, focuscolor=focus,
            lightcolor=base, darkcolor=base, padding=padding, font=face, **button_common,
        )
        disabled = pal.track if name == "TButton" else pal.disabled_surface
        fill = [("disabled", disabled), ("pressed", pressed), ("active", hover)]
        ghost = name.endswith("Ghost.TButton")
        style.map(
            name, background=fill, lightcolor=fill, darkcolor=fill,
            foreground=[
                ("disabled", pal.disabled_text),
                ("active", pal.text if ghost else fg),
            ],
            bordercolor=[("disabled", disabled), ("focus", focus),
                         ("active", pal.border_strong if name == "Secondary.TButton" else hover)],
        )
        _button_surface(root, style, name, pal)


@lru_cache(maxsize=128)
def _button_tile(radius: int, base: str, fill: str, border: str, stroke: int, mark: str, rim: str) -> bytes:
    """预画圆角和描边，ttk 将中间的横、竖条平铺至按钮的实际尺寸。"""
    # 预填常见按钮大小的中心块，减少 Windows 平铺 1×1 图块时的 GDI 调用。
    center_width, center_height = 96, 32
    size = radius * 2 + 1
    raw = bytearray()
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            # 到圆周的距离决定内外边缘的像素覆盖率，避免小圆角出现明显台阶。
            depth = radius + 1 - hypot(x - radius, y - radius)
            if depth < 1:
                color = mix(base, rim or border, depth)
            elif rim and depth < 2:
                color = mix(rim, border, depth - 1)
            elif mark and x == radius and y >= size - 2:
                color = mark
            else:
                color = mix(border, fill, depth - stroke)
            pixel = bytes.fromhex(color[1:]) + b"\xff"
            row.extend(pixel * (center_width if x == radius else 1))
        raw.extend(row * (center_height if y == radius else 1))
    return _rgba_png(radius * 2 + center_width, radius * 2 + center_height, raw)


def _button_surface(root: tk.Misc, style: ttk.Style, name: str, pal: Palette, *, segmented=False) -> None:
    """保留 ttk 按钮的键盘、标签和状态逻辑，替换 clam 在 flat 样式下省略的描边。"""
    owner = root._root()  # noqa: SLF001
    images = getattr(owner, "_xdao_button_images", None)
    if images is None:
        images = owner._xdao_button_images = {}  # noqa: SLF001
    base = pal.bg if name in ("TButton", "Ghost.TButton") else pal.surface
    radius = gap(1.5)
    states = [("disabled", "selected")] if segmented else []
    states.extend([("disabled",), ("pressed", "focus"), ("pressed",)])
    if segmented:
        states.extend([("selected", "focus"), ("selected", "active"), ("selected",)])
    states.extend([("focus", "active"), ("focus",), ("active",), ()])
    for state in states:
        # 锁定抓取范围后仍能辨认选中项。主按钮在焦点内圈外保留一圈实色轮廓。
        mark = pal.disabled_text if "disabled" in state else pal.accent
        data = _button_tile(
            radius, base, style.lookup(name, "background", state), style.lookup(name, "bordercolor", state),
            2 if "focus" in state else 1, mark if "selected" in state else "",
            pal.accent if name == "TButton" and "focus" in state else "",
        )
        key = (name, state)
        if key in images:
            images[key].configure(data=data, format="png")
        else:
            images[key] = tk.PhotoImage(master=root, data=data, format="png")
    element = f"Xdao.{name}.border"
    if element not in style.element_names():
        style.element_create(
            element, "image", images[name, ()],
            *((*state, images[name, state]) for state in states if state),
            border=radius, padding=3, width=1, height=1, sticky="nswe",
        )
        style.layout(name, [(element, {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]}),
        ]})])


# 仅缓存不可变的 PNG 字节，PhotoImage 始终由各自的 Tcl 解释器持有。
@lru_cache(maxsize=128)
def _indicator_png(size: int, *, spacing: int, radio: bool, selected: bool, active: bool, disabled: bool,
                   pal: Palette) -> bytes:
    """用 3×3 子像素采样平滑指示器的圆角和勾号。"""
    fill = pal.accent if selected else pal.surface_sunken
    border = pal.accent if selected or active else pal.border_strong
    mark = pal.on_accent
    if disabled:
        fill, border, mark = pal.disabled_surface, pal.border, pal.disabled_text
    elif active:
        fill = pal.accent_hover if selected else pal.accent_soft
    colors = {name: tuple(bytes.fromhex(value[1:]))
              for name, value in (("fill", fill), ("border", border), ("mark", mark))}
    center = size / 2
    radius = min(2.5 * size / 12, center)
    image_width = size + spacing

    def inside(x: float, y: float, inset: float) -> bool:
        if radio:
            return (x - center) ** 2 + (y - center) ** 2 <= (center - inset) ** 2
        if not (inset <= x <= size - inset and inset <= y <= size - inset):
            return False
        corner = max(0.0, radius - inset)
        dx = max(inset + corner - x, 0.0, x - (size - inset - corner))
        dy = max(inset + corner - y, 0.0, y - (size - inset - corner))
        return dx * dx + dy * dy <= corner * corner

    def segment(x: float, y: float, start: tuple, end: tuple) -> bool:
        ax, ay = (coordinate * size for coordinate in start)
        bx, by = (coordinate * size for coordinate in end)
        dx, dy = bx - ax, by - ay
        position = min(1.0, max(0.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
        return (x - ax - position * dx) ** 2 + (y - ay - position * dy) ** 2 <= (size * 0.065) ** 2

    raw = bytearray()
    for y in range(size):
        raw.append(0)  # PNG 行过滤类型 0（无过滤）
        for x in range(image_width):
            samples = []
            for sy in range(3):
                for sx in range(3):
                    px, py = x + (sx + 0.5) / 3, y + (sy + 0.5) / 3
                    if not inside(px, py, 0.5):
                        continue
                    color = "fill" if inside(px, py, max(1.5, size / 9)) else "border"
                    if selected:
                        marked = ((px - center) ** 2 + (py - center) ** 2 <= (size * 0.19) ** 2
                                  if radio else segment(px, py, (0.25, 0.51), (0.44, 0.70))
                                  or segment(px, py, (0.44, 0.70), (0.77, 0.31)))
                        if marked:
                            color = "mark"
                    samples.append(colors[color])
            count = len(samples)
            channels = [round(sum(sample[channel] for sample in samples) / count)
                        for channel in range(3)] if count else [0, 0, 0]
            raw.extend((*channels, round(255 * count / 9)))

    return _rgba_png(image_width, size, raw)


def _rgba_png(width: int, height: int, raw: bytearray) -> bytes:
    def chunk(kind: bytes, value: bytes) -> bytes:
        return (struct.pack(">I", len(value)) + kind + value
                + struct.pack(">I", zlib.crc32(kind + value) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def _style_indicators(root: tk.Misc, style: ttk.Style, pal: Palette) -> None:
    """仅替换 ttk 的绘图元素，键盘、变量与禁用行为仍交给原生控件。"""
    owner = root._root()  # noqa: SLF001 —— 图像必须活到所属 Tcl 解释器销毁
    images = getattr(owner, "_xdao_indicator_images", None)
    if images is None:
        images = owner._xdao_indicator_images = {}  # noqa: SLF001
    states = {
        "normal": (False, False, False), "selected": (True, False, False),
        "active": (False, True, False), "selected_active": (True, True, False),
        "disabled": (False, False, True), "selected_disabled": (True, False, True),
    }
    for kind in ("Check", "Radio"):
        for state, (selected, active, disabled) in states.items():
            key = (kind, state)
            data = _indicator_png(
                indicator_size(), spacing=gap(2), radio=kind == "Radio", selected=selected,
                active=active, disabled=disabled, pal=pal,
            )
            if key in images:
                images[key].configure(data=data, format="png")
            else:
                images[key] = tk.PhotoImage(master=root, data=data, format="png")
        element = f"Xdao.{kind}.indicator"
        if element not in style.element_names():
            style.element_create(
                element, "image", images[kind, "normal"],
                ("disabled", "selected", images[kind, "selected_disabled"]),
                ("disabled", images[kind, "disabled"]),
                ("selected", "active", images[kind, "selected_active"]),
                ("selected", "focus", images[kind, "selected_active"]),
                ("active", images[kind, "active"]),
                ("focus", images[kind, "active"]),
                ("selected", images[kind, "selected"]),
                sticky="",
            )
        style_name = "TCheckbutton" if kind == "Check" else "TRadiobutton"

        def replace(layout, replacement=element):
            result = []
            for name, options in layout:
                options = dict(options)
                if name.endswith(".indicator"):
                    name = replacement
                if "children" in options:
                    options["children"] = replace(options["children"], replacement)
                result.append((name, options))
            return result

        style.layout(style_name, replace(style.layout(style_name)))


def indicator_image(widget: tk.Misc, kind: str = "Check", state: str = "normal") -> tk.PhotoImage | None:
    """返回原生控件可复用的指示器图像，找不到时返回 None。

    kind 为 Check 或 Radio。state 可取 normal、selected、active、
    selected_active、disabled 或 selected_disabled。换肤时原地更新图像。
    """
    try:
        owner = widget._root()  # noqa: SLF001 —— 图像挂在根窗口上，见 _style_indicators
    except (AttributeError, tk.TclError):
        return None
    images = getattr(owner, "_xdao_indicator_images", None) or {}
    return images.get((kind, state))


def style_colors(style: ttk.Style, name: str) -> dict:
    """返回指定样式中已设置的颜色。"""
    return {
        key: style.lookup(name, key)
        for key in ("background", "foreground", "fieldbackground", "bordercolor")
        if style.lookup(name, key)
    }


__all__ = [
    "DARK",
    "LIGHT",
    "PALETTE",
    "PALETTE_NAMES",
    "PALETTES",
    "Palette",
    "apply_theme",
    "apply_titlebar",
    "dpi_scale",
    "font",
    "font_scale",
    "font_scale_for_label",
    "font_scale_label",
    "gap",
    "indicator_image",
    "indicator_size",
    "mix",
    "mono",
    "normalize_dpi_scale",
    "normalize_font_scale",
    "palette",
    "resolve_fonts",
    "scaled",
    "set_dpi_scale",
    "set_font_scale",
    "settings_column_width",
    "style_colors",
    "DPI_SCALE",
    "FONT_MONO",
    "FONT_SCALE",
    "FONT_SCALE_CHOICES",
    "FONT_SCALE_MAX",
    "FONT_SCALE_MIN",
    "FONT_UI",
    "STYLE_NAMES",
]
