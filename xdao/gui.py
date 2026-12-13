"""Tkinter 图形界面。

配色、字体、间距与 ttk 样式集中在 :mod:`xdao.theme`，圆角卡片、状态胶囊、
扁平文本域等自绘控件在 :mod:`xdao.widgets`；本文件只负责布局与业务流转，
不要再写死色值。

线程模型（沿用项目原有的约定，务必保持）：
``App`` 不是 Tk 组件，因此任何定时回调都必须写 ``self.root.after(...)``，
不能写 ``self.after(...)``，否则日志与进度不会刷新。
后台工作线程只往 ``queue.Queue`` 里投消息，主线程用 ``after`` 轮询消费。
"""

from __future__ import annotations

import os
import queue
import random
import subprocess
import threading
import time
import tkinter as tk
import traceback
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .appinfo import WINDOW_TITLE
from .cache import (
    PAGE_WORKERS_MAX,
    CachedThreadFetcher,
    filter_until_thread_id,
    parse_thread_id,
    resolve_cache_dir,
)
from .cancel import ExportCancelled
from .client import XdaoClient, XdaoError
from .dpi import enable_dpi_awareness, system_scale
from .export_report import ReportEntry, take_missing_images, write_report
from .exporters import EXPORTERS, ThreadData, create_exporter
from .human import duration as human_duration
from .notifications import Notifier
from .paths import OutputDirNotWritable, choose_writable_dir, ensure_writable
from . import pdf_opts, theme, watch_list
from .settings import (
    EXPORT_FONT_SIZE_MAX,
    EXPORT_FONT_SIZE_MIN,
    AppSettings,
)
from .sites import resolve_thread_ref
from .theme import apply_theme, font, mono, resolve_fonts
from .watcher import WatchTarget, check_once, describe_targets, notify_result, watch_forever
from .widgets import Card, Divider, FlatText, ModernProgress, SectionHeading, StatusPill


# 当前配色（切换主题时由 refresh_colors 重新绑定）。**代码里一律用 _PAL，
# 不要再从 theme 直接 import PALETTE** —— 那样拿到的是导入期的旧对象，
# 换肤后新画出来的控件会继续用旧色（这是测试中曾出现的坑：切到深色后日志框
# 还是浅色 #f7f9fc）。
_PAL = theme.PALETTE
_PAL_NAME = _PAL.name

# 颜色与字体的短别名（历史原因：对话框里到处都在用），取值一律来自 theme，
# 想换配色只改 xdao/theme.py，不要在界面文件里写死色值。
ACCENT = _PAL.accent
ACCENT_HOVER = _PAL.accent_hover
ACCENT_DISABLED = _PAL.accent_soft
BG = _PAL.bg
CARD = _PAL.surface
TEXT = _PAL.text
MUTED = _PAL.muted
BORDER = _PAL.border
OK_GREEN = _PAL.ok

# 「①输入串网址」里那两个导出范围输入的说明文字。写成模块级常量是为了让用例能
# 直接核对文案（尤其是截止那个必须写明**含它**：写含糊了用户会以为是不含）。
# 「含它」这三个字不是啰嗦：抓到某个串号为止时，差一个号就把整整一段丢掉，
# 是这类功能最容易让人误判的地方。
# 这段说明刻意压得很短：左栏在最小窗口（940x680）下只剩几十像素余量，
# 多一层换行就会把「开始导出」挤出可视区、逼出滚动条。两段拼成一行显示。
# 说全版（「没这个串号时串号不超过它的都导」）放在 --help 与导出日志里。
MAX_PAGES_HINT = "留空或 0 = 不限；"
UNTIL_THREAD_ID_HINT = "串号截止含它本身，它后面的串跳过。"
#: 页数上限输入框旁边的单位。
MAX_PAGES_UNIT = "页"
#: 串号截止输入框旁边的提示：那三个字必须出现（见上）。
UNTIL_THREAD_ID_UNIT = "（含它）"
#: 哪几种导出格式认「图片」这一项（内嵌 / 只留链接 / 丢掉）。TXT 与 Markdown 是纯文本，
#: 图片本来就只是链接或干脆没有，所以不给它们这一行。
IMAGE_MODE_FORMATS = ("html", "pdf", "epub", "markdown")
#: 「存到同名目录」只有这两种格式能真落盘：PDF 在内存里渲染、EPUB 是 zip。
IMAGE_MODE_FOLDER_FORMATS = ("html", "markdown")
#: 图片下拉框的取值（与 ``IMAGE_MODE_LABELS`` 同序）。
IMAGE_MODE_KEYS = ("embed", "url", "drop", "folder")
#: 「图片」下拉框的显示名，与 ``exporters.html.IMAGE_MODES`` 同序（主窗口与编辑监控共用）。
IMAGE_MODE_LABELS = ("内嵌图片", "仅保留链接", "丢弃图片", "存到同名目录")
#: 顶栏「配色」下拉框里显示的名字。配置文件与 ``App._theme_var`` 里存的仍是
#: ``light`` / ``dark``（theme_rules.PALETTE_NAMES），这里只管显示，别让中文界面里冒出英文词。
THEME_LABELS = {"light": "浅色", "dark": "深色"}


def image_mode_options(format_key: str) -> tuple[list[str], list[str]]:
    """某格式下拉框里该露哪几项：``(取值, 显示名)``。

    「存到同名目录」对 PDF / EPUB 是没有意义的（一个在内存里渲染、一个是 zip），
    以前仍然露出来，选了之后只在日志里说一句「按内嵌处理」—— 等于让人选一个
    不会生效的选项。现在干脆不露。
    """
    if format_key in IMAGE_MODE_FOLDER_FORMATS:
        return list(IMAGE_MODE_KEYS), list(IMAGE_MODE_LABELS)
    return list(IMAGE_MODE_KEYS[:3]), list(IMAGE_MODE_LABELS[:3])

#: 监控线程收尾时往 ``watch_queue`` 里塞的哨兵：主线程收到它就把 ``_watching`` 落回 False。
#: 增加该状态标志的原因是：以前只有「用户点停止」和「监控线程抛异常」两处会清这个标志，
#: 线程自己正常结束（例如监控循环到点退出）时标志还留在 True —— 界面写着「监控中」、
#: 再点一次还是「停止监控」，可后台其实早就没人在跑了。
#: 用对象本身判断身份，不会跟日志字符串或检查结果撞车。
_WATCH_STOPPED = object()


def _describe_export_range(
    max_pages: int, until_thread_id: int | None, skipped: list[str]
) -> str:
    """把这一趟实际生效的导出范围写成一行日志。

    每次导出均记录实际范围：范围和成品直接相关 —— 只导了一段却看起来"抓完了"，
    是这类功能最容易让人误判的地方。没填的两项不占字，全默认时只说"全部"。
    """
    range_text = "全部页" if max_pages <= 0 else f"最多 {max_pages} 页"
    if until_thread_id is None:
        until_text = "不按串号截止"
    else:
        until_text = f"导到串号 {until_thread_id} 为止（含它）"
        if skipped:
            until_text += f"，跳过它之后的 {len(skipped)} 个串"
    return f"导出范围：{range_text}；{until_text}。"


def refresh_colors() -> None:
    """按 ``theme.PALETTE`` 重算上面那批颜色别名。

    模块级别名是导入期绑定的值，切换主题后不会自己变；重建界面之前
    必须先调它，否则新画出来的控件还是旧配色（这是测试中曾出现的坑：
    只调 ``apply_theme`` 时 ttk 控件变了、自绘卡片和文本域仍是浅色）。
    """
    global _PAL, _PAL_NAME
    global ACCENT, ACCENT_HOVER, ACCENT_DISABLED, BG, CARD, TEXT, MUTED, BORDER, OK_GREEN
    _PAL = theme.PALETTE
    _PAL_NAME = _PAL.name
    ACCENT = _PAL.accent
    ACCENT_HOVER = _PAL.accent_hover
    ACCENT_DISABLED = _PAL.accent_soft
    BG = _PAL.bg
    CARD = _PAL.surface
    TEXT = _PAL.text
    MUTED = _PAL.muted
    BORDER = _PAL.border
    OK_GREEN = _PAL.ok


def _sync_dialog_colors(widget: tk.Misc, old: object = None, new: object = None) -> None:
    """把 ``widget`` 这棵子树里的原生 tk 控件从旧配色迁移到当前配色。

    主题切换时 :class:`App` 会重建自己的控件，但**已经打开的对话框**
    （设置/监控/饼干列表）不在重建范围内，不迁移的话它们会顶着旧底色
    留在新主题里。迁移只改"颜色恰好等于旧配色某个值"的选项，别的
    选项（文字、命令、状态）一律不碰。

    ``old``/``new`` 必须由调用方在 ``refresh_colors()`` **之前**取好：
    那一步会把 ``_PAL`` 换成新配色，之后再取旧色就晚了（测试中曾出现：
    迁移映射变成"新→新"，对话框一点没变）。
    """
    old = old if old is not None else theme.PALETTE
    new = new if new is not None else theme.PALETTE
    mapping = theme.color_map(old, new)
    if not mapping:
        return

    def fix(widget: tk.Misc) -> None:
        try:
            keys = widget.keys()
        except tk.TclError:  # pragma: no cover - 控件已销毁
            return
        for key in ("bg", "background", "fg", "foreground", "activebackground",
                    "activeforeground", "selectbackground", "selectforeground",
                    "highlightbackground", "highlightcolor", "insertbackground",
                    "disabledbackground", "disabledforeground", "selectcolor",
                    "readonlybackground", "troughcolor"):
            if key not in keys:
                continue
            try:
                value = str(widget.cget(key))
            except tk.TclError:  # pragma: no cover - 控件已销毁
                continue
            replacement = mapping.get(value)
            if replacement is not None:
                try:
                    widget.configure(**{key: replacement})
                except tk.TclError:  # pragma: no cover - 个别控件不接受
                    pass
        if isinstance(widget, tk.Toplevel):
            theme.apply_titlebar(widget, new)
        try:
            children = widget.winfo_children()
        except tk.TclError:  # pragma: no cover - 控件已销毁
            return
        for child in children:
            fix(child)
        if isinstance(widget, Card):
            widget.refresh_palette()

    fix(widget)


def refresh_open_dialogs(root: tk.Misc, old: object = None, new: object = None) -> None:
    """把当前打开的所有 Toplevel（对话框）从 ``old`` 配色迁移到 ``new``。"""
    try:
        children = root.winfo_children()
    except tk.TclError:  # pragma: no cover - 根窗口已销毁
        return
    for child in children:
        if isinstance(child, tk.Toplevel):
            _sync_dialog_colors(child, old, new)


def _set_dialog_appearance(dialog: tk.Toplevel) -> None:
    """设定内容底色，等 Tk 建好外层窗口再同步系统标题栏。"""
    dialog.configure(bg=BG)

    def on_map(event: tk.Event) -> None:
        if event.widget is dialog:
            theme.apply_titlebar(dialog)

    dialog.bind("<Map>", on_map, add="+")


def _dialog_menu(widget: tk.Misc) -> tk.Menu:
    return tk.Menu(
        widget, tearoff=False, bg=CARD, fg=TEXT, font=BODY_FONT,
        activebackground=_PAL.accent_soft, activeforeground=TEXT,
        disabledforeground=_PAL.disabled_text,
    )


FONT_UI = theme.FONT_UI
SECTION_FONT = font(theme.SIZE_SUBHEAD, bold=True)
BODY_FONT = font(theme.SIZE_BODY)
SMALL_FONT = font(theme.SIZE_SMALL)
MONO_FONT = mono(theme.SIZE_SMALL)


def refresh_fonts(root: tk.Misc | None = None) -> None:
    """重算模块级字体别名，跟 ``theme`` 探测出的真实字体保持一致。

    导入期还没有根窗口，``theme`` 只能给出候选里的第一个；等界面起来后
    ``theme.resolve_fonts`` 才探到真正装了的族名。不重算的话，"控件实际
    用的字体"与 ``theme.FONT_MONO`` 就会分叉（CI 上表现为
    ``assert 'Consolas' == 'Cascadia Mono'``）。``setup_style()`` 会调它。
    """
    global FONT_UI, SECTION_FONT, BODY_FONT, SMALL_FONT, MONO_FONT
    theme.resolve_fonts(root)
    FONT_UI = theme.FONT_UI
    SECTION_FONT = font(theme.SIZE_SUBHEAD, bold=True)
    BODY_FONT = font(theme.SIZE_BODY)
    SMALL_FONT = font(theme.SIZE_SMALL)
    MONO_FONT = mono(theme.SIZE_SMALL)


def describe_login_failure(message: str) -> tuple[str, str]:
    """把登录失败的提示翻成「对话框标题 + 该做的事」。

    实测过：邮箱登录点了之后只看到一句「未找到可用的饼干」。实际原因是
    X 岛的跳转提示页（HTTP 200）被当成了饼干列表，真正的失败原因
    （登录没过 / 没有权限 / 账号里确实没有饼干）被盖掉了。
    这里把几种情况分开说，并且都给一个能马上做的动作。
    """
    text = (message or "").strip()
    if "验证码" in text and "错" in text:
        return "验证码不对", f"{text}\n\n验证码图片已经换成新的一张，重新填一次再登录。"
    if "密码" in text and ("错" in text or "不正确" in text):
        return "密码不对", f"{text}\n\n请确认密码；也可以点下面的「用浏览器登录」，让程序自己从浏览器里取一次。"
    if "账号" in text and ("不存在" in text or "错" in text):
        return "账号有问题", f"{text}\n\n请确认邮箱地址；也可以点下面的「用浏览器登录」。"
    if "没能进入用户系统" in text or "没能读取饼干列表" in text:
        return (
            "登录没有生效",
            f"{text}\n\n"
            "多半是这次登录没被服务端认下来（验证码过期、密码刚改过、账号被限制）。"
            "请点「登录」重新来一次，验证码务必用最新那张。\n"
            "如果反复失败，请点「用浏览器登录」让程序自己去取一次，"
            "或者点「直接粘贴饼干登录」手动粘贴。",
        )
    if "饼干列表是空的" in text:
        return (
            "这个账号还没有饼干",
            f"{text}\n\n"
            "在浏览器里登录 X 岛用户系统 →「饼干」→ 领取并应用一块饼干，"
            "然后回到程序重新登录。",
        )
    return "登录失败", text


def setup_style(root: tk.Tk) -> ttk.Style:
    """装上现代扁平配色 + 定下真实字体（实际工作都在 xdao.theme 里）。"""
    style = apply_theme(root)
    refresh_fonts(root)
    return style


def describe_export_failure(exc: BaseException) -> str:
    """把导出线程里的异常翻成一句能让用户动手的话。

    两类错误占绝大多数：
    - ``PermissionError``：反复出现「导出目录不可写」，只甩一句
      ``[Errno 13] Permission denied`` 帮不上忙，得说清是哪个目录、往哪换；
    - 接口回「必须登入领取饼干后才可以访问」：这是**服务端**的拒绝，
      本地日志却只有这一行，用户会以为是程序坏了，得告诉他去重新登录。
    """
    text = f"{type(exc).__name__}: {exc}"
    if "必须登入" in str(exc) or "领取饼干" in str(exc):
        return (
            f"{text}\n    X 岛接口拒绝了这次访问：受限版块/带权限的串必须带上有效的"
            "「饼干」（userhash）才给读。程序这边已经把登录状态发过去了，"
            "服务端仍然拒绝，通常是饼干已失效或账号掉线。\n"
            "    请点右上角「登录 / 设置饼干」重新登录一次（会自动重新应用饼干）；"
            "还不行就用登录窗口的「用浏览器登录」让程序自己去取一次，"
            "或者把浏览器里的 cookie 整段贴进「直接粘贴饼干登录」。"
        )
    if not isinstance(exc, PermissionError):
        return text
    target = getattr(exc, "filename", None) or ""
    where = f"目录 {Path(target).parent}" if target else "导出目录"
    return (
        f"{text}\n    Windows 不允许往{where}写文件，按实测有三类成因：①程序是从一个"
        "「被限制写入的目录」里启动的（沙箱、受限令牌这类环境）—— 把程序整个文件夹挪到"
        "不受限的位置即可；②Windows 的「受控文件夹访问」（Windows 安全中心 → 病毒和威胁"
        "防护 → 勒索软件防护）只放行白名单程序写「桌面 / 文档 / 图片 / 视频」；"
        "③火绒一类的安全软件按「有没有签名」判定，没签名的程序会被悄悄拒绝"
        "（它的「信任区」通常只管病毒查杀）。本程序这一版起会自动改用"
        "%LOCALAPPDATA%\\xdao-export\\导出 这类不受保护的位置，也可以手动把导出目录换过去。"
    )


def _baseline_lift(widget: tk.Misc, big: tuple, small: tuple) -> int:
    """大小两种字号的文字底对齐（``anchor="s"``）后，小字还要往上抬几像素才落在同一条基线上。

    两段文字的底边对齐不等于基线对齐：大字的下沉（descent）比小字多出几像素，
    只做底对齐时小字看起来会往下掉一截。量不出来（没有显示环境）就不抬。
    """
    try:
        big_descent = int(widget.tk.call("font", "metrics", big, "-descent"))
        small_descent = int(widget.tk.call("font", "metrics", small, "-descent"))
    except (tk.TclError, TypeError, ValueError):
        return 0
    return max(0, big_descent - small_descent)


def wrap_to_width(label: ttk.Label, *, minimum: int = 200) -> None:
    """让一段说明文字跟着窗口宽度换行，而不是整句摊开等着被裁掉。

    说明文字不设 ``wraplength`` 时，控件会按整句的自然宽度去申请空间：
    窗口一窄，右边就直接被裁掉（运行环境截图里「环境自检」的介绍只显示到
    「「试浏览器」」）。绑到控件自己的 ``<Configure>`` 上，每拿到新宽度
    就重设一次换行宽度；``minimum`` 是窗口被拖到极窄时的兜底，免得
    一行只剩一两个字。

    注意：调用的地方要 ``pack(fill="x")``（或 grid ``sticky="ew"``），
    让控件的实际宽度由容器决定；否则"改 wraplength → 请求宽度变 → 宽度又变"
    会来回抖。
    """
    label.bind(
        "<Configure>",
        lambda event: event.widget.configure(
            wraplength=max(minimum, event.width - theme.gap(1))
        ),
    )


def fold_buttons_when_narrow(
    row: ttk.Frame,
    primary: list[ttk.Button],
    secondary: list[ttk.Button],
    *,
    gap_steps: float = 1.5,
    row_style: str = "Card.TFrame",
) -> None:
    """一行放不下时，把次要按钮折到第二行，别让窗口把两头切掉。

    「环境自检」最小宽度 520，那排五个按钮加起来要 559 px：不折行的话
    pack 会把先放的按钮撑满、后面的被挤到窗口外面（运行环境截图里「重新自检」
    和「复制结果」都只露半截）。这里给容器加一行 ``bottom``，窗口够宽时
    两组按钮在同一行（``secondary`` 靠右），不够宽时后者整组落到第二行。
    """
    gap = theme.gap(gap_steps)
    top = ttk.Frame(row, style=row_style)
    bottom = ttk.Frame(row, style=row_style)
    top.pack(fill="x")
    state: dict[str, bool | None] = {"narrow": None}

    def place(narrow: bool) -> None:
        if state["narrow"] == narrow:
            return
        state["narrow"] = narrow
        for button in (*primary, *secondary):
            button.pack_forget()
        # 主按钮永远待在第一行（窄的时候第二行只放次要按钮，免得整排
        # 一起挪到下面、第一行空着）。
        for index, button in enumerate(primary):
            button.pack(in_=top, side="left", padx=(gap if index else 0, 0))
            button.lift()
        target = bottom if narrow else top
        for index, button in enumerate(secondary):
            button.pack(
                in_=target, side="right", padx=(gap, 0) if index == 0 else (0, gap)
            )
            button.lift()
        if narrow:
            bottom.pack(fill="x", pady=(gap, 0))
        else:
            bottom.pack_forget()

    def on_configure(event: "tk.Event[tk.Misc]") -> None:
        needed = gap * (len(primary) + len(secondary) - 1) + sum(
            button.winfo_reqwidth() for button in (*primary, *secondary)
        )
        place(event.width < needed)

    place(False)
    row.bind("<Configure>", on_configure)


# ---------- 直接粘贴饼干登录 ----------

# 独立浏览器资料目录与复制 cookie 的说明。放模块级是为了能用例
# 直接断言它讲清了没有 —— 这两句是这一版真正要交付的东西。
PASTE_WHY = (
    "程序不会去翻你自己浏览器的数据 —— 插件、保存的密码、登录状态都不碰。"
    "所以这一步是「你替它抄一份」：抄的只是一个 X 岛的登录饼干，抄完就归程序自己管。"
)
PASTE_STEPS = (
    "在你平时用的那个浏览器里（已经登录过 X 岛的）：\n"
    "① 按 F12 打开开发者工具；\n"
    "② 选「应用程序 / Application」→ 左边「Cookie」→ 点 https://www.nmbxd1.com ；\n"
    "③ 找到 userhash 那一行，复制它的「值」（整行 userhash=… 也行）。\n"
    "把复制到的内容粘到下面。整段 cookie 也可以，程序会自己把 userhash 摘出来。"
)


class PasteCookieDialog(tk.Toplevel):
    """把浏览器里的 cookie（或 userhash 值）粘进来，交给登录流程。

    使用自定义窗口的原因是：``simpledialog.askstring`` 的提示文字不换行，而这里
    需要说明独立资料目录的用途、cookie 的复制位置与有效格式。
    一句挤在一行里，用户看一半就放弃了。
    """

    def __init__(self, master: tk.Misc) -> None:
        super().__init__(master)
        _set_dialog_appearance(self)
        #: 摘出来的 userhash；取消或没粘东西时是 None。
        self.userhash: str | None = None
        self.title("直接粘贴饼干登录")
        self.transient(master)
        self.minsize(560, 430)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="粘贴登录饼干", style="Section.TLabel").pack(
            anchor="w", pady=(0, theme.gap(2))
        )
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)

        # 两段说明都给保守的初始 wraplength：不给的话 Card 会按整句宽度把窗口
        # 撑到屏幕外；给了再让 wrap_to_width 跟着窗口走（见 tests/test_window.py）。
        why = tk.Label(
            card.body,
            text=PASTE_WHY,
            bg=CARD,
            fg=MUTED,
            font=SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(120),
        )
        why.pack(fill="x")
        wrap_to_width(why, minimum=240)

        steps = tk.Label(
            card.body,
            text=PASTE_STEPS,
            bg=CARD,
            fg=TEXT,
            font=SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(120),
        )
        steps.pack(fill="x", pady=(theme.gap(2), 0))
        wrap_to_width(steps, minimum=240)

        self.text = tk.Text(
            card.body,
            height=6,
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            font=BODY_FONT,
            padx=theme.gap(2),
            pady=theme.gap(1.5),
            bg=_PAL.surface_sunken,
            fg=TEXT,
            insertbackground=TEXT,
            selectbackground=_PAL.accent_soft,
            selectforeground=TEXT,
            spacing2=theme.gap(0.5),
        )
        self.text.pack(fill="both", expand=True, pady=(theme.gap(2), 0))
        # 这一步就是「贴进来」，右键菜单里没有「粘贴」说不过去。
        menu = _dialog_menu(self.text)
        menu.add_command(label="粘贴", command=lambda: self.text.event_generate("<<Paste>>"))
        menu.add_command(label="复制", command=lambda: self.text.event_generate("<<Copy>>"))
        menu.add_separator()
        menu.add_command(label="全选", command=lambda: self.text.event_generate("<<SelectAll>>"))

        def show_menu(event: tk.Event) -> None:
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        self.text.bind("<Button-3>", show_menu)

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(theme.gap(3), 0))
        ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(theme.gap(1), 0)
        )
        ttk.Button(buttons, text="确定", command=self._confirm).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _event: self.destroy())
        # 焦点有时要等窗口映射完才给的进去，两头都试一次。
        self.text.focus_set()
        self.after(50, self.text.focus_set)

    def _confirm(self) -> None:
        """把粘贴框里的文字摘成 userhash；摘不出来就原地提示，不关窗口。"""
        # 延迟导入：这个模块只管「从粘贴的文字里摘 userhash」这一件事，
        # 界面本身不依赖它，缺了也不该影响窗口启动。
        try:
            from .browser_login import looks_like_userhash, parse_userhash_input
        except Exception:  # pragma: no cover - 只有裁掉了浏览器组件的版本才会走到
            messagebox.showwarning(
                "这个版本里没有「浏览器登录」组件",
                "没法从粘贴的内容里摘 userhash，请改用其它登录方式。",
                parent=self,
            )
            return

        value = parse_userhash_input(self.text.get("1.0", "end"))
        if not value or not looks_like_userhash(value):
            messagebox.showwarning(
                "没找到 userhash",
                "粘贴的内容里没找到 userhash。\n"
                "请确认复制的是浏览器里的整段 cookie（或至少包含 userhash=… 的那一部分），"
                "或者照上面第 ③ 步只复制 userhash 那一行的「值」。",
                parent=self,
            )
            return
        self.userhash = value
        self.destroy()


def ask_pasted_cookie(master: tk.Misc) -> str | None:
    """弹出「直接粘贴饼干登录」，返回摘出来的 userhash；取消或没粘东西返回 None。"""
    dialog = PasteCookieDialog(master)
    master.wait_window(dialog)
    return dialog.userhash


class LoginDialog(tk.Toplevel):
    def __init__(
        self,
        master: tk.Tk,
        client: XdaoClient,
        settings: AppSettings | None = None,
        app: "App | None" = None,
    ) -> None:
        super().__init__(master)
        _set_dialog_appearance(self)
        self.client = client
        # 「用浏览器登录」要知道把浏览器 profile 放哪、要不要走代理，都取自这份设置。
        # 不传就自己读一次配置：老的调用方不必跟着改签名。
        self.settings = settings if settings is not None else AppSettings.load()
        # 主窗口：只用来把「用浏览器登录」失败的原因写进运行日志 —— 那句错误原本只
        # 出现在子窗口的一行小字里，窗口一关就再也找不到了：出了问题回头翻日志，
        # 里面只有自检，没有任何登录相关记录。
        self.app = app
        self.userhash: str | None = None
        self._result_queue: queue.Queue = queue.Queue()
        self._busy = False
        self.title("登录 X 岛")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        self.form = None

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="登录 X 岛", style="Section.TLabel").pack(
            anchor="w", pady=(0, theme.gap(2))
        )
        card = Card(outer, padding=theme.gap(3))
        card.pack(fill="x")

        form = ttk.Frame(card.body, style="Card.TFrame")
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="账号（邮箱）", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=theme.gap(1)
        )
        self.email_var = tk.StringVar()
        email_entry = ttk.Entry(form, textvariable=self.email_var)
        email_entry.grid(
            row=0, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1)
        )

        ttk.Label(form, text="密码", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=theme.gap(1)
        )
        self.password_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.password_var, show="*").grid(
            row=1, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1)
        )

        ttk.Label(form, text="验证码", style="Card.TLabel").grid(
            row=2, column=0, sticky="w", pady=theme.gap(1)
        )
        verify_row = ttk.Frame(form, style="Card.TFrame")
        verify_row.grid(row=2, column=1, sticky="w", padx=(theme.gap(2), 0), pady=theme.gap(1))
        self.verify_var = tk.StringVar()
        ttk.Entry(verify_row, textvariable=self.verify_var, width=14).pack(side="left")
        self._captcha_image = None
        self.captcha_button = ttk.Button(
            verify_row, text="加载中…", style="Secondary.TButton", command=self._refresh_captcha
        )
        self.captcha_button.pack(side="left", padx=(theme.gap(2), 0))

        self.remember_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            card.body,
            text="记住登录状态（本机保存 userhash）",
            variable=self.remember_var,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=(theme.gap(1), 0))

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(theme.gap(3), 0))
        ttk.Button(
            buttons,
            text="直接粘贴饼干登录",
            style="Ghost.TButton",
            command=self._manual_userhash,
        ).pack(side="left")
        ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(theme.gap(1), 0)
        )
        self.login_button = ttk.Button(buttons, text="登录", command=self._do_login)
        self.login_button.pack(side="right")
        # 最省事的一条路：开一个独立浏览器窗口去登录，程序在旁边把饼干取回来。
        # 放在「登录」左边，因为实测账号密码这条路经常被验证码/跳转卡住。
        self.browser_button = ttk.Button(
            buttons,
            text="用浏览器登录",
            style="Secondary.TButton",
            command=self._open_browser_login,
        )
        self.browser_button.pack(side="right", padx=(0, theme.gap(1)))
        email_entry.focus_set()
        self.bind("<Escape>", lambda _event: self.destroy())
        self.after(50, self._load_form)

    def _refresh_captcha(self) -> None:
        if self._busy:
            return
        self._busy = True
        self.captcha_button.config(state="disabled", text="加载中…")

        def work() -> None:
            try:
                form = self.client.fetch_login_form()
                self._result_queue.put(("form", form))
            except Exception as exc:
                self._result_queue.put(("form_error", str(exc)))

        threading.Thread(target=work, daemon=True).start()
        self.after(50, self._poll_form)

    def _load_form(self) -> None:
        self._refresh_captcha()

    def _poll_form(self) -> None:
        try:
            kind, payload = self._result_queue.get_nowait()
        except queue.Empty:
            if self._busy:
                self.after(50, self._poll_form)
            return
        self._busy = False
        if kind == "form_error":
            self.captcha_button.config(state="normal", text="刷新")
            messagebox.showerror("加载验证码失败", payload, parent=self)
            return
        self.form = payload
        try:
            self._captcha_image = tk.PhotoImage(data=self.form.captcha_bytes)
            self.captcha_button.config(state="normal", image=self._captcha_image)
        except Exception:
            self.captcha_button.config(state="normal", text="刷新")
        self.verify_var.set("")

    def _do_login(self) -> None:
        email = self.email_var.get().strip()
        password = self.password_var.get()
        verify = self.verify_var.get().strip()
        if not email or not password or not verify:
            messagebox.showwarning("提示", "请填写账号、密码和验证码。", parent=self)
            return
        if self.form is None:
            messagebox.showwarning("提示", "验证码还没加载完成，请稍候。", parent=self)
            return
        self._busy = True
        self.login_button.config(state="disabled", text="登录中…")
        self.update_idletasks()

        def work() -> None:
            try:
                userhash = self.client.login(
                    email, password, verify, self.form.hash_value
                )
                self._result_queue.put(("ok", userhash))
            except Exception as exc:
                self._result_queue.put(("fail", str(exc)))

        threading.Thread(target=work, daemon=True).start()
        self.after(50, self._poll_login)

    def _poll_login(self) -> None:
        try:
            kind, payload = self._result_queue.get_nowait()
        except queue.Empty:
            if self._busy:
                self.after(50, self._poll_login)
            return
        self._busy = False
        self.login_button.config(state="normal", text="登录")
        if kind == "ok":
            self.userhash = payload
            self.destroy()
            return
        title, body = describe_login_failure(payload)
        messagebox.showerror(title, body, parent=self)
        self._refresh_captcha()

    def _manual_userhash(self) -> None:
        """账号密码登录走不通时的兜底：把浏览器里的饼干整段粘进来即可。"""
        # 本对话框自己 grab_set() 过，而子窗口也要用鼠标：先把 grab 放开，
        # 等子窗口关掉再收回来（跟「用浏览器登录」同一条路子）。
        self.grab_release()
        try:
            userhash = ask_pasted_cookie(self)
        finally:
            try:
                if self.winfo_exists():
                    self.grab_set()
            except tk.TclError:  # pragma: no cover - 窗口已经不可用了
                pass
        if not userhash:
            return
        try:
            self.client.set_userhash(userhash)
            self.userhash = userhash
            self.destroy()
        except Exception as exc:
            messagebox.showerror("设置失败", str(exc), parent=self)

    def _open_browser_login(self) -> None:
        """开「用浏览器登录」子窗口；成功后跟别的登录方式一样，把结果交给调用方。

        本对话框自己 ``grab_set()`` 过，而子窗口也要用鼠标：先把 grab 放开，
        等子窗口关掉再收回来（子窗口成功时会把本对话框一起关掉，那时就不用了）。
        """
        self.grab_release()
        app = getattr(self, "app", None)
        # log=…：等待期间「领饼干那条路」的每条结论都当场写进运行日志（v0.13.26）。
        # 以前只有「整轮没成」时外面补一笔，等待中的尝试在日志里一点痕迹都没有。
        dialog = BrowserLoginDialog(
            self,
            self.client,
            self.settings,
            log=getattr(app, "log", None),
        )
        try:
            self.wait_window(dialog)
        finally:
            try:
                if self.winfo_exists():
                    self.grab_set()
            except tk.TclError:  # pragma: no cover - 窗口已经不可用了
                pass
        # 这条失败原因原本只写在子窗口的一行小字里（关掉窗口就没了）。用户要报告
        # 问题时贴的是运行日志，所以这里补一笔：日志里那句「浏览器登录没成：…」
        # 才是能拿去查的东西。
        failure = getattr(dialog, "failure", "")
        if failure and app is not None:
            try:
                app.log(f"浏览器登录没成：{failure}")
            except Exception:  # pragma: no cover - 日志写不进去不该影响登录
                pass
        if dialog.userhash:
            self.userhash = dialog.userhash
            self.destroy()


# ---------- 用浏览器登录 ----------

# 后台线程查饼干的间隔（秒）：太密会把 CDP 调用排满，太稀用户登录完要干等。
BROWSER_POLL_SECONDS = 1.5
# 没读到 userhash 时，隔这么久去饼干页领一次（用户登录成功那一刻正好用上）。
BROWSER_LEAF_SECONDS = 5.0
# 隔这么久问一次「有几个浏览器进程正拿着这个资料目录」（v0.13.46）。
# 这一问要起一次 powershell（实际运行中半秒到一秒），而对账行只在没拿到 userhash 时才写，
# 所以隔几十秒问一次足够把「是否有第二个实例在共用这只罐」这种形状区分出来。
BROWSER_PROCS_SECONDS = 30.0
# 「领饼干」**一次都不导航**用户眼前那个标签页（v0.13.23）。
#
# v0.13.17~v0.13.22 走过一段弯路：那几版让程序自己去站点「应用」饼干（navigate=True），
# 因为站点那一跳是页面内的跳转，只能靠导航。结果是程序把用户的标签页留在站点自己的
# 「饼干切换成功!」倒计时页上——那一页的 `a#href` 是空的，页面里的
# `location.href = href` 于是**原地重载**，用户看到的就是「一直无限跳转」；而程序这边
# 每轮都要等它跳完，userhash 始终没种上。
#
# 正路是 HTTP：`browser_login.apply_leaf_cookie_over_http` 拿整罐饼干去跑
# `XdaoClient.apply_cookie`（v0.6.1 起就在线上的老协议：认「跳转提示」页、跟着跳、
# 从导出页正文里抠 userhash）。浏览器只负责让用户把验证码认过去。
# 隔这么久把状态换成「已经等了 N 秒」。
#
# 增加该提示的原因是：用户可能在**自己平时的浏览器**里登录，程序看不到，界面又一直
# 停在「请在里面登录…」上一动不动 —— 看起来就像卡死了。换成带秒数的句子，至少
# 让人知道程序在等、等的是哪个窗口里的登录。
BROWSER_PROGRESS_SECONDS = 15.0
# 等用户登录的上限；到点给一句能照做的话，而不是一直转圈。
BROWSER_LOGIN_TIMEOUT = 300.0
# 到点了、可浏览器窗口还开着（用户可能正慢慢登录）时，自动**再等一轮**的次数
# （v0.13.31）。实际运行时复现：用户在程序开的窗口里登录、点「应用」，程序却在
# 5 分钟头上撒手不管 —— 用户对着还开着的窗口完全不知道程序已经不看了。
# 3 轮 × 5 分钟 = 一共最多 20 分钟，够一次认真的登录；再多就该建议换路子了。
BROWSER_LOGIN_EXTRA_ROUNDS = 3
# 连续多少轮「读浏览器」都抛异常才算真失败（v0.13.31）。以前一次异常整轮即死
# （用户关一个标签、CDP 报一句「目标没了」就全丢），现在每轮先重挑标签再读，
# 读挂了也先重连，连着好几轮都救不回来才认输。
BROWSER_READ_RETRY_LIMIT = 4
# 等了这么久还没登录，就主动把「罐里真没有饼干，多半是这次登录没成」说破一次（v0.13.32，
# 判断改于 v0.13.36）。
#
# 实际运行时复现：用户在自己**平时用的** Edge 里登录、应用了饼干（F12 里 userhash 摆着），
# 程序盯着自己弹出的那个一次性窗口干等了 18 分钟。左下角其实一直有「直接粘贴饼干登录」
# 这个按钮，可没人会在等的时候去翻它 —— 等得够久必须主动指路，而且只说一次。
# 进一步复现表明：窗口号对上了、也只有一扇窗，可未过滤整罐还是只有
# PHPSESSID ——「多半登错窗口」在当前环境上是**误导**。程序每 1.5 秒就在查罐（从没停），
# 罐里真没有 userhash，最像的解释是这次登录本身没提交成功：窗口里留着的「饼干列表」
# 是上次登录的缓存画面，不说明此刻登录着。所以这一句改说「回这扇窗重新提交登录」。
BROWSER_PASTE_NUDGE_SECONDS = 120.0
# 隔这么久把「现场」写一行进运行日志（v0.13.51）：同一只浏览器里每一份罐各有哪些名字、
# 每个页面标签挂在哪份罐里。实际复现时的死结是「F12 里 70 字节的 userhash 明明在，
# 程序四条读法一条也没有」，而「读罐对账」只在某一轮里写一行 —— 登录落在哪一秒、
# 落在哪一份罐里，事后从日志上断不出来。这一行（变了才写，不刷屏）把时间轴补上：
# 要是登录那一刻罐里的名字自己长了、可 userhash 始终不出现，那问题在读；要是这份罐
# 从头到尾就没变过，那程序盯的根本不是用户眼前那一份。
BROWSER_WITNESS_SECONDS = 15.0
# 页面已经不是登录页（站点认为登录成了）之后，隔这么久扫一次页面自己的
# localStorage/sessionStorage（v0.13.51）—— 饼干罐之外唯一可能藏着 userhash 的地方。
BROWSER_LOCAL_SECONDS = 3.0
# 页面已经不在登录页、可四条读法都看不见 userhash，持续这么久就**当场**落一份
# 「读罐详单」（v0.13.51）。实际运行中用户往往在 68 秒就截图或者取消，而原来只在等满
# 300 秒×续等轮数之后才落盘 —— 那份唯一能逐字段比对的证据，谁也拿不到。
BROWSER_EARLY_DUMP_SECONDS = 5.0
# 取消 / 关窗之前，等后台线程让开 CDP 会话的上限（秒，v0.13.52）。它一看到停止位就
# 从等待里醒来退出，等它是毫秒级；等不到就照旧收摊 —— 关窗不许被一次读罐卡住。
BROWSER_CANCEL_DUMP_WAIT = 2.0
#: 说破那一句（走常驻那一行，不会被 15 秒一次的状态替换刷掉）。
BROWSER_PASTE_NUDGE = (
    "等了两分多钟还没有饼干：程序一直在盯这个窗口的饼干罐（窗口底部棕色横条、【窗口号】对上的这扇），"
    "罐里确实没有 userhash —— 多半是这次登录没提交成功："
    "窗口里还留着上次看到的『饼干列表』，那只是上次登录留下的缓存画面，不代表现在登着。"
    "号对不上或没有横条的窗口登了也白登。请在这扇窗里回登录页重新提交账号密码验证码，"
    "再点一行『应用』；要是登录成了几十秒还不出，就点「直接粘贴饼干登录」，"
    "把你自己浏览器 F12 里的 userhash 抄过来就行。"
)
#: 提醒出现时把粘贴按钮换成的说法（按钮一直在，只是要更显眼）。
BROWSER_PASTE_BUTTON_TEXT = "抄 userhash 过来登（更快）"
# 等浏览器把调试端口写出来的上限（冷启动 + 首次建 profile 会偏慢）。
BROWSER_START_TIMEOUT = 30.0
# 主线程消费消息队列的间隔（毫秒），跟本文件其它对话框保持一致。
BROWSER_UI_POLL_MS = 150
# 饼干读到了、可 X 岛说这个登录不认时往界面上写的话。
# 单独记录该状态的原因是：那种饼干多半是**上一次登录留在浏览器资料目录里的**，
# 用户看着登录窗口里自己明明登进去了，程序却报「登录成功」并关窗 ——
# 到时候导出全是失败，比当场说清楚难查得多。
BROWSER_STALE_COOKIE_MESSAGE = (
    "浏览器里那块 userhash 饼干 X 岛不认（多半是上一次登录留在资料目录里的旧饼干，"
    "也可能是账号那块饼干已经作废 —— 饼干随时可销毁，销毁后罐里剩的就是死值）。"
    "请在程序看的那个窗口里重新登录一次（登录成功站点会自动带上当前饼干）；"
    "要是还不行，就去 X 岛用户系统 →「饼干」→ 领取或应用一块能用的饼干。"
)
# 验饼干这步撞上网络问题（不是「不认」）时说的话：请求本身没成，值得再试一次。
BROWSER_VERIFY_FAILED_MESSAGE = "没法确认这个登录还算不算数（{detail}）。稍等一下，程序会接着试。"
# 「走 HTTP 领饼干」这条路**没得试**时留下的书面记录（v0.13.25）：浏览器里一块属于
# X 岛的饼干都读不到（还没登录过，或者饼干被浏览器存在了别处）。
BROWSER_HTTP_NO_COOKIES_NOTE = "（没得试这条：浏览器里一块属于 X 岛的饼干都读不到。）"
#: 只进书面记录、不顶替界面上那句提示的 HTTP 结论（调用方按整句比对）。
#:
#: 设置该集合的依据是：这类句子说的是「这条路没跑」，而用户眼前更需要知道的是
#: 「这个窗口里还没登录」；可它们又必须出现在日志与超时提示的「试过的几步」里，
#: 否则下次报告看不出程序实际试没试（该复现的日志里一条 HTTP 记录都没有）。
_QUIET_HTTP_NOTES = frozenset({BROWSER_HTTP_NO_COOKIES_NOTE})

# 两次「走 HTTP 领饼干」之间至少隔这么久（秒，v0.13.26）。
#
# v0.13.25 用的是「饼干罐变了才试」，本意是别在用户打验证码时白连站点。实际运行中却换来
# 了最难查的一种结果：整轮登录**一次都没试**，界面上只剩「还没有 userhash」，用户和
# 日志无法判断那条路实际跑没跑（复现现象：对话框里只有一行饼干名单，运行日志里一条登录
# 记录都没有）。所以改回按时间节流：不去猜罐子算不算「已经登录」，隔 30 秒就试一次
# —— 一趟最多十分钟、三十来个请求，换「一定留下痕迹」是值得的。
BROWSER_LEAF_HTTP_SECONDS = 30.0


def _load_browser_login():
    """惰性导入 :mod:`xdao.browser_login`。

    「用浏览器登录」才需要它（里面是一整套 CDP 客户端），平时不该拖累界面启动；
    惰性导入还能把「模块缺失」变成界面上一句人话，而不是让窗口直接打不开。
    """
    from . import browser_login

    return browser_login


def _find_login_browser(settings: AppSettings | None = None) -> object:
    """按界面上那个「PDF 浏览器」决定用哪个浏览器登录，找不到返回 ``None``。

    留空时 :func:`find_browser` 自己会先认系统默认浏览器（v0.13.3 起），
    再按 Edge → Chrome 的顺序找；填了路径就用填的那个。
    """
    backend = _load_browser_login()
    explicit = (settings or AppSettings.load()).pdf_browser
    return backend.find_browser(explicit or None)


def _waiting_status(waited: int, stamp: str = "") -> str:
    """「还在等」那句话（``waited`` 是已经等了多少秒）。

    分开写成一个函数是为了让「等哪儿的登录」这句话只有一份：界面上的状态、
    超时提示、测试断言引的都是这里，改口径不会漏掉某处。

    v0.13.32 起这句里就带上粘贴这条路：实际运行中 证明，光说「要在这个窗口登录」
    不够 —— 用户分不清两个 Edge 窗口（本来就是同一个程序），会在自己常用的浏览器里
    登录完就干等。老决定是「还没到超时，先别急着让人换法子」，结果就是那 18 分钟。

    v0.13.33 起这句里就带上粘贴这条路：实际运行中 说明分不清窗口
    是老根因，横幅当场把它分出来。但「光登录不算完」那句在实际运行中 被证伪：
    用户登录成功后 F12 里 userhash 就在罐里（值等于账号当前饼干），站点在登录这步
    就自动应用了 —— 『应用』只是**换一块饼干**的动作。v0.13.34 起口径改回来。

    v0.13.35 起横幅话术再补两点（实际运行中）：旧程序窗口上**冻着的横幅**也会
    冒充「程序在看这里」，所以 ``stamp`` 非空时把窗口号报进这句 —— 用户拿横幅
    末尾的号和这里一比就知道真假；另外「自动带上」保留为主口径，但补一句
    「十几秒没拿到就点一行『应用』」作保底：万一站点哪天又不带了，用户有得做。

    v0.13.46 将遮挡「我的饼干」列表的横条移至**窗口底部**，并同步调整提示；
    并明说**程序不会替你点『应用』** —— 那一行点下去是「换一块饼干」的动作，挑哪一块
    是账号的事，程序不替用户做这个决定（用户自己的浏览器里点的『应用』，程序也看不见）。
    """
    window_hint = "窗口底部有条棕色横条写着『程序正在看这个窗口』"
    stamp = str(stamp or "").strip()
    if stamp:
        window_hint += f"、末尾带【窗口号 {stamp}】"
    return (
        f"已经等了 {waited} 秒，还没在浏览器里看到登录。"
        f"要在这个窗口打开的那个浏览器里登录（{window_hint}才是对的窗口），程序才看得到；"
        "登录成功站点就自动带上你当前的饼干，程序自己会拿到 —— "
        "十几秒没拿到就到「我的饼干」列表点一行『应用』（站点会显示「饼干切换成功」）；"
        "程序**不会**替你点那一行（点哪一块是账号的事，得你自己定）。"
        "在自己平时用的浏览器里登录，程序看不到 —— "
        "已经登好了程序却没拿到，就点「直接粘贴饼干登录」，把 userhash 抄过来。"
    )


def verify_userhash_live(client, userhash: str) -> str | None:
    """问一句 X 岛：这块饼干现在还算数吗。

    返回 ``None`` 表示能用；返回一句话表示不能用（那句话直接写给用户看）。

    必须问：浏览器里的 userhash 可能来自上一次登录（浏览器资料目录是留着的），
    也可能这个账号压根没在「饼干」页领过。这两种情况拿它去取串都取不到，
    可只看 cookie 是看不出来的 —— 必须让服务端表态。

    做法是拿这块饼干去请一次用户系统里的「饼干」页：没登录或饼干不认时，
    X 岛会把请求弹回登录页（运行环境实测：``_request_following_jumps`` 返回的
    ``final_url`` 落在 ``Member/User/Index/login.html``），认的时候才会停在饼干
    列表页。只读一次页面，不发任何写操作。

    ``client.user_agent`` 由**调用方**在验之前换成浏览器自报的 UA（v0.13.31）：
    站点会把「同一罐饼干、另一个 UA」的请求弹回登录页（复现现象），不换就会把
    用户刚挣来的**新**饼干误判成「旧饼干不认」（复现过程中的误判）。
    """
    index_url = f"{client.SITE}/Member/User/Cookie/index.html"
    # 自己把饼干放进客户端再问：不留「调用方得先 import 一次」这种暗规矩 ——
    # 漏了那一步的话，问出去的是**另一个身份**，结论就反了（假饼干反而说能用）。
    client.import_userhash(userhash)
    try:
        raw, final_url = client._request_following_jumps(index_url, timeout=15.0)
    except Exception as exc:  # noqa: BLE001 —— 网络这类问题算「没验成」，下一轮再试
        return BROWSER_VERIFY_FAILED_MESSAGE.format(detail=str(exc)[:120])
    if "login" in final_url:
        return BROWSER_STALE_COOKIE_MESSAGE
    text = raw.decode("utf-8", "replace")
    if "login" in client.jump_page_url(text):
        return BROWSER_STALE_COOKIE_MESSAGE
    return None


class BrowserLoginDialog(tk.Toplevel):
    """「用浏览器登录」：开一个独立浏览器窗口，程序在旁边等着取饼干。

    这样处理的原因是：X 岛的账号密码登录经常卡在验证码和跳转上，而让人开 F12
    复制 cookie 对普通用户太不友好。这里用**独立 profile** 起 Edge/Chrome
    （不动用户自己浏览器的任何配置），通过 CDP 读饼干，拿到 userhash 就自动
    关掉浏览器。

    线程模型：浏览器、CDP 会话都归后台线程管，它只往 ``_queue`` 投消息；
    ``_poll`` 在主线程消费。本类是 Tk 组件，所以用自己的 ``after``。
    """

    def __init__(
        self,
        master: tk.Tk,
        client: XdaoClient,
        settings: AppSettings | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(master)
        _set_dialog_appearance(self)
        self.client = client
        self.settings = settings if settings is not None else AppSettings.load()
        # v0.17.3：登记到主窗口上。主窗口被关掉（× / Alt+F4）时 Tk 会直接销毁子窗口，
        # 这里的后台线程和浏览器进程就没人收尾了 —— 实际运行中那族孤儿窗有一部分就是这么
        # 留下的。App.on_close 会挨个调 _on_cancel()。
        self._app = getattr(master, "app", None)
        registry = getattr(self._app, "_login_dialogs", None)
        if isinstance(registry, list):
            registry.append(self)
        else:
            self._app = None
        # 写运行日志的回调（v0.13.26）。以前只有「当前批次没成」时外面才补一笔，
        # 于是等待中的那次尝试在日志里一点痕迹都没有（复现现象：日志只有两行与登录无关
        # 的话）；现在每一条领饼干的结论都当场写进去。
        self._log = log
        # 成功后交给 LoginDialog；None 表示这次没成（用户取消或失败）。
        self.userhash: str | None = None
        # 没成的话，这里是能拿去查原因的那句话（由 _poll 从后台线程的消息里抄下来）。
        # 外面（SettingsDialog._open_browser_login）会把它写进运行日志 —— 只留在
        # 这一行小字里的话，用户关掉窗口就再也找不到了。
        self.failure: str = ""

        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._browser = None  # backend.LoginBrowser，启动后才有
        self._session = None
        # 「这次用哪个浏览器」的那行人话（定下来之后才显示），见 _set_browser_note。
        self._browser_note = ""
        # 最近一条「程序此前试到哪一步」的结论（也进 self.failure，见 _poll）。
        self._hint = ""
        # 诊断用（v0.13.23）：浏览器里有哪些饼干（只看名字）、HTTP 那条路最后一句原话。
        # 这两个由后台线程写、_poll 读 —— 只是字符串引用，够用。
        self._jar_note = ""
        self._http_note = ""
        # 浏览器自报的 UA（读一次就缓存，v0.13.31）：领饼干、验饼干、之后导出都改用
        # 这张嘴说话 —— 饼干是浏览器挣来的，站点认不认常常就看请求像不像它。
        self._browser_ua: str | None = None
        # 这一趟的窗口号与资料目录（v0.13.52）：后台线程定下来时写在登记处，
        # 「关窗前留一份现场」要用它俩 —— 那时线程已经让开了，只能从登记处拿。
        self._stamp = ""
        self._jar_path = ""
        # 这次实际落过盘没有（v0.13.52）：落过就别在关窗时再写一份同名的。
        self._jar_dump_written = False
        # 浏览器那一罐饼干装进客户端了没有（v0.13.52）：装一次就够。
        self._session_jar_carried = False
        # 「抄 userhash」那句提醒消费了几次（v0.13.32）：后台线程只发一次，
        # 这个数钉住「界面上也只该变一次」。
        self._paste_nudges = 0
        self._ui_job: str | None = None
        self._closing = False

        self.title("用浏览器登录 X 岛")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        # 关窗就是取消：必须先把线程、CDP、浏览器进程收干净再销毁窗口。
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="用浏览器登录", style="Section.TLabel").pack(
            anchor="w", pady=(0, theme.gap(2))
        )
        card = Card(outer, padding=theme.gap(3))
        card.pack(fill="x")
        self.intro = tk.Label(
            card.body,
            text=(
                "程序会打开一个独立的浏览器窗口，没有平时保存的密码和插件。\n"
                "用的是系统里的 Chrome、Edge、Chromium 或 Brave。\n"
                "Firefox 内核的浏览器不行，两者不是同一套内核。\n\n"
                "在底部横条写着「程序正在看这个窗口」的窗口里登录 X 岛。"
                "请核对横条上的窗口号。横条可用右侧的「×」收起。\n"
                "登录后等程序取饼干。如果十几秒还没拿到，到「我的饼干」选一块点「应用」。"
                "程序不会替你点。\n\n"
                "关掉窗口会清理临时资料，你平时使用的浏览器不受影响。"
                "不想重输账号，可以选择「直接粘贴饼干登录」。"
            ),
            bg=CARD,
            fg=MUTED,
            font=SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(112),
        )
        self.intro.pack(fill="x")
        wrap_to_width(self.intro, minimum=theme.gap(65))

        # 「这次用哪个浏览器」：定下来之前这行是空的，定下来才填上（见 _set_browser_note）。
        # 把系统默认浏览器改成 Chrome、实际打开的却还是 Edge 时（改设置没落地、
        # 或者程序在用备用的那个），当场把名字写出来能省掉一轮来回。
        self.browser_note_var = tk.StringVar(value="")
        tk.Label(
            card.body,
            textvariable=self.browser_note_var,
            bg=CARD,
            fg=MUTED,
            font=SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(112),
        ).pack(fill="x", pady=(theme.gap(1), 0))

        self.status_var = tk.StringVar(value="正在准备…")
        status = ttk.Label(
            card.body,
            textvariable=self.status_var,
            style="CardAccent.TLabel",
            wraplength=theme.gap(112),
            justify="left",
            anchor="w",
        )
        status.pack(fill="x", pady=(theme.gap(2), 0))
        wrap_to_width(status, minimum=theme.gap(65))

        # 常驻的一行「程序此前试到哪一步」（见 _set_hint）。
        #
        # 保留该状态行的原因是：状态行每 15 秒被「已经等了 N 秒…」整句**替换**掉（刻意的，
        # 否则会越堆越长），于是「饼干没领到」这类结论一闪就没了 —— 用户截个图过来，
        # 上面只有秒数。这一行只在结论变化时被替换，不会被时间刷掉；没话说时它是空的，
        # 也不占地方（第一次有话说才 pack 上去）。
        self.hint_var = tk.StringVar(value="")
        self.hint_label = tk.Label(
            card.body,
            textvariable=self.hint_var,
            bg=CARD,
            fg=MUTED,
            font=SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(112),
        )
        wrap_to_width(self.hint_label, minimum=theme.gap(65))

        # 「走 HTTP 领饼干」这条路自己的那一行（v0.13.26）。
        #
        # 该状态单独记录：这条路原来只在**没成**的收尾句里露面，等待中的尝试在界面上
        # 一个字都没有（复现现象：截图里只有饼干名单，日志里也没有一条 HTTP 记录）。
        # 它跟上面那行分工：上面那行说「浏览器里读到什么」，这行说「拿这罐饼干去问站点，
        # 站点回了什么」—— 两句话凑齐，才看得出卡在哪一步。
        self.http_var = tk.StringVar(value="")
        self.http_label = tk.Label(
            card.body,
            textvariable=self.http_var,
            bg=CARD,
            fg=MUTED,
            font=SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(112),
        )
        wrap_to_width(self.http_label, minimum=theme.gap(65))

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(theme.gap(3), 0))
        #: 留着引用是为了等太久时把话改得更显眼（v0.13.32，见 BROWSER_PASTE_NUDGE）。
        self.paste_button = ttk.Button(
            buttons,
            text="直接粘贴饼干登录",
            style="Ghost.TButton",
            command=self._manual_userhash,
        )
        self.paste_button.pack(side="left")
        ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self._on_cancel).pack(
            side="right", padx=(theme.gap(1), 0)
        )
        self.retry_button = ttk.Button(
            buttons, text="重新打开浏览器", style="Secondary.TButton", command=self._restart
        )
        self.retry_button.pack(side="right", padx=(theme.gap(1), 0))
        self.retry_button.config(state="disabled")

        # 窗口先画出来，再开浏览器：不然点下去要愣一下才有反应。
        self.bind("<Escape>", lambda _event: self._on_cancel())
        self.after(20, self.start)

    # ---------- 主线程：状态与收尾 ----------

    def _set_status(self, text: str) -> None:
        self.status_var.set(text)

    def _set_browser_note(self, text: str) -> None:
        """把「这次用哪个浏览器」写上界面（主线程调；后台线程只投队列）。"""
        self._browser_note = text
        try:
            self.browser_note_var.set(text)
        except tk.TclError:  # pragma: no cover - 窗口已经销毁
            pass

    def _set_hint(self, text: str) -> None:
        """把「程序此前试到哪一步」写到常驻那一行（主线程调）。

        跟状态行分开是有原因的：状态行每 15 秒被「已经等了 N 秒…」整句替换掉，
        失败原因一闪就没了。界面截图过来只看到秒数，谁也判断不出卡在哪一步
        （v0.13.17 就是为这件事加的）。这一行只被**新的结论**替换，不会被时间刷掉。
        """
        self._hint = text
        try:
            self.hint_var.set(text)
        except tk.TclError:  # pragma: no cover - 窗口已经销毁
            return
        # 没话说时不占地方：第一次有结论了才把它摆上来（窗口高度跟着长一行）。
        try:
            if text and not self.hint_label.winfo_manager():
                self.hint_label.pack(fill="x", pady=(theme.gap(1), 0))
        except tk.TclError:  # pragma: no cover - 窗口已经销毁
            pass

    def _set_http_note(self, text: str) -> None:
        """把领饼干那条路（v0.13.30 起含 fetch 与 HTTP 重放）的结论写在自己的行上，并当场写进运行日志（v0.13.26）。

        记录该状态的原因是：遇到问题时贴的是运行日志，而等待期间这句话原来只活在界面上
        （关掉窗口就没了）。该复现中最要命 —— 日志里除了「就绪」和「已是最新版本」
        什么都没有，等于整轮登录没留下任何可查的东西。
        """
        if not text:
            return
        try:
            self.http_var.set(f"领饼干那条路：{text}")
        except tk.TclError:  # pragma: no cover - 窗口已经销毁
            return
        try:
            if not self.http_label.winfo_manager():
                self.http_label.pack(fill="x", pady=(theme.gap(1), 0))
        except tk.TclError:  # pragma: no cover - 窗口已经销毁
            pass
        if self._log is not None:
            try:
                self._log(f"领饼干那条路：{text}")
            except Exception:  # pragma: no cover - 日志写不进去不该影响登录
                pass

    def _diagnosis(self) -> str:
        """把「卡在哪一步」的书面线索拼成一句（v0.13.23）：它会跟着失败原因进运行日志。

        遇到问题时要贴运行日志，所以这里必须带上两样：浏览器里有哪些饼干（只看名字）、
        领饼干那条路（v0.13.30 起含页面内 fetch 与 HTTP 重放两条）的原话。少了它们，
        日志里只剩一句「还没取到饼干」，跟「查不动」没区别（该复现中就是如此：
        截图里只有 CDP 那句「还没登录」，连 HTTP 那条路实际跑没跑都看不出来）。
        """
        parts: list[str] = []
        if self._jar_note:
            parts.append(self._jar_note)
        if self._http_note:
            parts.append(f"领饼干那条路：{self._http_note}")
        if not parts:
            return ""
        return "（" + "；".join(parts) + "）"

    def start(self) -> None:
        """打开浏览器并开始等饼干；已经在跑时重复调用没有副作用。"""
        if self._closing:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._shutdown()  # 先前批次的进程/会话可能还在（重开时）
        self._stop.clear()
        self._set_status("正在打开浏览器窗口，请稍等…")
        self.retry_button.config(state="disabled")
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        if self._ui_job is None:
            self._ui_job = self.after(BROWSER_UI_POLL_MS, self._poll)

    def _restart(self) -> None:
        """重开浏览器：先把此前批次收干净（含 join 线程），再起新的一轮。"""
        self._shutdown()
        self.start()

    def _poll(self) -> None:
        """主线程：消费后台消息（本类是 Tk 组件，用自己的 after）。"""
        self._ui_job = None
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            if kind == "ok":
                try:
                    self.userhash = self.client.import_userhash(str(payload))
                except Exception as exc:
                    self._set_status(f"饼干取到了，但设置失败：{exc}")
                    self.retry_button.config(state="normal")
                    continue
                # 拿到就走了：收尾（停线程/关 CDP/杀浏览器）必须在 destroy 之前。
                self._shutdown()
                self.destroy()
                return
            if kind == "ready":
                self._set_status(str(payload))
                continue
            if kind == "browser":  # 这次用哪个浏览器（定下来之后才来）
                self._set_browser_note(str(payload))
                continue
            if kind == "note":  # 只是提醒一句（比如没能自动把窗口切到登录页），别当失败
                current = self.status_var.get()
                self._set_status(f"{current}（{payload}）" if current else str(payload))
                continue
            if kind == "status":  # 换一句状态（「已经等了 N 秒…」）：是替换，不是追加
                self._set_status(str(payload))
                continue
            if kind == "hint":  # 「程序此前试到哪一步」：常驻那一行，见 _set_hint
                self._set_hint(str(payload))
                continue
            if kind == "http":  # 「拿这罐饼干去问站点，站点回了什么」：单独一行（v0.13.26）
                self._set_http_note(str(payload))
                continue
            if kind == "forensics":  # 「读罐对账」：只写运行日志，不给对话框再添一行（v0.13.34）
                # 对话框已经挤了状态/常驻/HTTP 三行话，这行是给**截图之外**的排查用的：
                # 名字清单并排四路读法，值一个字符都不在里头，日志文件可放心外发。
                if self._log is not None:
                    try:
                        self._log(f"读罐对账：{payload}")
                    except Exception:  # noqa: BLE001 —— 日志挂了也不该影响登录
                        pass
                continue
            if kind == "census":  # 「开窗前普查」：只写运行日志（v0.13.35）
                # 这句是给排查用的：探到几扇活着的程序窗口、是否复用哪扇 ——
                # 「用户登录的窗 ≠ 程序读的窗」当场定案，不必再让用户数窗口。
                if self._log is not None:
                    try:
                        self._log(str(payload))
                    except Exception:  # noqa: BLE001 —— 日志挂了也不该影响登录
                        pass
                continue
            if kind == "paste_nudge":  # 等太久：说破「八成登错了窗口」，并把按钮换显眼（v0.13.32）
                self._paste_nudges += 1
                self._set_hint(BROWSER_PASTE_NUDGE)
                try:
                    self.paste_button.config(text=BROWSER_PASTE_BUTTON_TEXT)
                except tk.TclError:  # pragma: no cover - 窗口已经销毁
                    pass
                continue
            if kind == "browser_closed":
                self.failure = "浏览器窗口已经关掉了，还没取到饼干。" + self._diagnosis()
                self._set_status(
                    "浏览器窗口已经关掉了，还没取到饼干。点「重新打开浏览器」重开一个，"
                    "或者点「直接粘贴饼干登录」。"
                )
            else:  # 剩下的都是错误
                self.failure = str(payload) + self._diagnosis()
                self._set_status(str(payload))
            self.retry_button.config(state="normal")
        if not self._closing:
            self._ui_job = self.after(BROWSER_UI_POLL_MS, self._poll)

    def _on_cancel(self) -> None:
        """取消 / 点关闭：线程、CDP、浏览器进程一样都不许留下再销毁窗口。"""
        self._closing = True
        # v0.13.52：收摊之前先把现场留下来 —— 用户最常做的动作就是「等不下去，关窗」，
        # 而那正是唯一那份逐字段证据被一起带走的时候（实际运行时复现）。
        self._dump_jar_before_close()
        self._shutdown()
        self.destroy()

    def destroy(self) -> None:
        """销毁时从主窗口的登记处摘掉（v0.17.3，见 :meth:`App.on_close`）。"""
        app = getattr(self, "_app", None)
        registry = getattr(app, "_login_dialogs", None)
        if isinstance(registry, list) and self in registry:
            registry.remove(self)
        super().destroy()

    def _dump_jar_before_close(self) -> None:
        """关窗/取消之前，用还没被拆掉的会话落一份「读罐详单」（v0.13.52，只碰队列之外的文件）。

        顺序是故意的：先让后台线程停下来（它一看到停止位就从 ``wait`` 里醒来退出），
        免得两边同时用一条 CDP 会话；等不到就照旧收摊 —— 关窗不许被一次读罐卡住。
        落成也好、落不成也好，都要在运行日志里留一句：不然「这份文件到哪去了」又只剩猜。
        """
        if self._jar_dump_written:
            return
        session, browser = self._session, self._browser
        if session is None or browser is None:
            return
        # 先举停止位再等：后台线程只在 `_stop.wait(...)` 上睡，不叫它它不会自己让开。
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=BROWSER_CANCEL_DUMP_WAIT)
        try:
            backend = _load_browser_login()
        except Exception:  # pragma: no cover - 组件缺失时按「没写成」算
            backend = None
        path = None
        if backend is not None:
            path = self._write_jar_dump(backend, session, browser, self._stamp, self._jar_path)
        if path is not None:
            self._jar_dump_written = True
            self._say_log(
                f"读罐详单已写到：{path}（关窗前把现场留下来了；含域、路径、分区键、"
                "哪一份罐和每条读法的原话，里面有饼干值，只在本机、贴出去前请自己掂量）"
            )
        else:
            self._say_log(
                "关窗前想留一份「读罐详单」没写成（多半是临时目录写不进去）——"
                "这一次的现场只能靠截图了。"
            )

    def _say_log(self, message: str) -> None:
        """把一句话写进运行日志（没有回调就丢掉，绝不往外抛）。"""
        log = self._log
        if not callable(log):
            return
        try:
            log(message)
        except Exception:  # pragma: no cover - 日志回调不该拖垮收尾
            pass

    def _release(self) -> None:
        """停线程、关 CDP 会话、结束浏览器进程。可重复调用，不碰 Tk —— 后台线程也能调。

        顺序是故意的：先 set 停止位（后台线程从 wait 里立刻醒），再关 CDP
        （后台若正卡在读饼干上，关掉会话能让它马上抛出来），最后才等线程。
        """
        self._stop.set()
        session, self._session = self._session, None
        if session is not None:
            try:
                session.close()
            except Exception:  # pragma: no cover - 会话可能已经断了
                pass
        browser, self._browser = self._browser, None
        if browser is not None:
            self._release_browser(browser)
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _release_browser(self, browser) -> None:
        """按**实例**结束浏览器进程，并把登记处清干净。可重复调用，不碰 Tk。

        清理不能仅依赖 ``_release()`` 中的 ``self._browser``：用户取消（关窗 / 粘贴饼干）
        可能正好落在「已经登记、进程还没起来」的那一瞬 —— 主线程那次 ``_release()``
        既停不掉任何东西（``process`` 还是 None），又把 ``self._browser`` 清成了 None。
        后台线程随后才把进程真正拉起来，此时再回头看 ``self._browser`` 已经什么都没有了，
        进程就没人管了。所以启动/握手这些「起来之后才发现已取消」的分支必须拿
        **自己的局部引用**来收尾，而不是重新去读登记处。
        """
        if self._browser is browser:
            self._browser = None
        try:
            browser.stop()  # 内部 terminate → 等一会 → kill，不往外抛
        except Exception:  # pragma: no cover - 收尾路径不能把异常丢回界面
            pass

    def _shutdown(self) -> None:
        """主线程收尾：先放掉资源，再撤掉还没跑的那次轮询。"""
        self._release()
        if self._ui_job is not None:
            try:
                self.after_cancel(self._ui_job)
            except Exception:  # pragma: no cover - 窗口可能已经销毁
                pass
            self._ui_job = None

    # ---------- 兜底：手动粘贴 ----------

    def _manual_userhash(self) -> None:
        """不想开浏览器的话，也可以自己把饼干整段粘进来。"""
        # 本窗口 grab_set 过，子窗口要用鼠标：先放开，关掉再收回来。
        self.grab_release()
        try:
            userhash = ask_pasted_cookie(self)
        finally:
            try:
                if self.winfo_exists():
                    self.grab_set()
            except tk.TclError:  # pragma: no cover - 窗口已经不可用了
                pass
        if not userhash:
            return
        try:
            self.userhash = self.client.import_userhash(userhash)
        except Exception as exc:
            messagebox.showerror("设置失败", str(exc), parent=self)
            return
        self._shutdown()
        self.destroy()

    # ---------- 后台线程 ----------

    def _worker(self) -> None:
        """起浏览器、连 CDP、等 userhash。只碰 queue/进程/会话，绝不碰 Tk。"""
        try:
            backend = _load_browser_login()
        except Exception:
            self._queue.put(
                ("error", "这个版本里缺少「浏览器登录」组件，请改用「直接粘贴饼干登录」。")
            )
            return
        try:
            # 「这次用哪个浏览器」由设置里那个路径决定（留空时才自动挑），
            # 和 PDF 导出用的是同一个设置 —— 两边不一致最让人糊涂。
            info = _find_login_browser(self.settings)
        except Exception as exc:
            self._queue.put(("error", f"没能找到浏览器：{exc}"))
            return
        if info is None:
            self._queue.put(
                ("error", "没找到 Edge 或 Chrome。Windows 自带的 Edge 一般就有；"
                          "Firefox 走不了这条路（内核不同）。也可以改用「直接粘贴饼干登录」。")
            )
            return
        self._queue.put(("browser", f"这次用 {info.name} 打开（{info.path}）。"))
        # 这一趟的窗口号：钉进横幅末尾、等待话术与就绪文案里。旧程序窗口上冻着的
        # 横幅也会冒充「程序在看这里」（实际运行时复现）—— 号对得上才算数。
        stamp = f"{random.randrange(0x10000):04X}"
        self._stamp = stamp
        if self._stop.is_set():  # 找浏览器的功夫里用户已经取消了，别再多开一个进程
            return
        browser = None
        try:
            profile = backend.user_data_dir(Path(self.settings.config_path).parent)
            # 先登记再 start()：用户可能在启动过程中点取消，主线程得能把它停掉。
            browser = backend.LoginBrowser(
                info, profile, self.settings.proxy or "", timeout=BROWSER_START_TIMEOUT
            )
            self._browser = browser
            browser.start()
            # v0.13.35：开窗前普查只写进运行日志（不占对话框）——探到几扇活着的
            # 程序窗口、是否复用哪扇。「用户登录的窗口≠程序读的窗口」这个谜，
            # 配上「读罐对账」的罐名，靠这句直接确认。
            census = str(getattr(browser, "census_note", "") or "")
            if census:
                self._queue.put(("census", census))
            # 配置目录里的浏览器资料要是用不了，库会自己换一个临时目录再试；
            # 默认那个浏览器起不来，库还会换一个浏览器再试。这两件事都得让用户看见，
            # 不然可能使用户误判登录状态的存储位置或正在使用的浏览器。
            # v0.17.5：候选表里每一次失败各记一行。写在「这次用哪份目录」之前，
            # 读日志时的顺序就是真发生的顺序：先看到哪几扇没成，最后才是成的那扇。
            for note in getattr(browser, "attempt_notes", ()) or ():
                if note:
                    self._queue.put(("note", note))
            for note in (
                getattr(browser, "profile_note", ""),
                getattr(browser, "browser_note", ""),
                getattr(browser, "handoff_note", ""),
            ):
                if note:
                    self._queue.put(("note", note))
            if self._stop.is_set():  # 取消正好落在启动过程中
                # 必须拿局部引用收尾：主线程那次 _release() 已经把 self._browser 清成 None，
                # 里面那个进程当时还没起来、它停不掉，再读登记处就等于放任成一个孤儿进程。
                self._release_browser(browser)
                return
            # 浏览器端点交给 CDPSession，它自己会换成页面标签再握手。
            # 建会话时把「本站点」一起告诉它：connect() 靠这个挑对页面标签
            # （Edge 自己会开 sync-confirmation 之类的内部页，不能抓错）。
            # 「浏览器还在不在」也一并交下去：读调试接口会在几秒预算内重试
            # （端口文件出现和调试服务开始收连接之间有时差），重试期间要是
            # 进程已经死了，就当场报死因，不让用户干等。
            session = backend._new_session(
                browser.browser_ws_url, failure_hint=browser.devtools_failure_hint
            )
            self._session = session
            session.connect()
            if self._stop.is_set():  # 取消正好落在握手过程中
                self._release_browser(browser)
                return
            # 实际运行环境实测：刚起来的那个标签常常还停在 about:blank（起始地址还没落地），
            # 这时页面里的 fetch 会落在别的源上，领饼干那一步会白跑。
            # ensure_login_page 只在「确实不在站内」时才导航，用户已经登进去的页面不会被拽走。
            # 导航失败（比如页面正在被销毁、Page.navigate 报错）不该把整条登录流程掐掉：
            # 后面每一轮轮询都会重新读 URL，用户还是能正常登录。
            try:
                backend.ensure_login_page(session)
            except Exception as exc:  # noqa: BLE001 —— 导航只是尽力而为
                self._queue.put(("note", f"没能把浏览器窗口切到登录页（{exc}），请在窗口里手动打开。"))
        except Exception as exc:
            # v0.17.3：**失败也要把窗口收掉**。以前这里只报错就 return —— 浏览器已经
            # 拉起来、只是后面某步（读端口、连会话、找页面）失败时，那扇窗会留在屏幕上；
            # 用户再点一次「用浏览器登录」就又多一扇。实际运行环境 2026-10-18「一次弹出好几扇窗」
            # 的现场里，这就是帮凶之一（另一处是端口普查看不见刚启动的窗）。
            if browser is not None:
                # v0.17.6：失败时更要把这两段吐出来 —— 候选表全栽了，日志里唯一能
                # 说明「此前发生了什么」的就是普查看到了什么、每一扇各是什么死因。
                # 以前它们只在成功路径上入队，越是失败越是看不见（v0.17.5 的漏项）。
                census = str(getattr(browser, "census_note", "") or "")
                if census:
                    self._queue.put(("census", census))
                for note in getattr(browser, "attempt_notes", ()) or ():
                    if note:
                        self._queue.put(("note", note))
                self._release_browser(browser)
            if not self._stop.is_set():  # 取消时后台报的错没人看，不必再刷界面
                self._queue.put(("error", f"打开浏览器失败：{exc}"))
            return
        self._queue.put(
            (
                "ready",
                f"浏览器已经打开了：请在里面登录 X 岛用户系统。登录成功站点就自动带上"
                f"你当前的饼干，程序自己会拿到、这里自动关掉；十几秒没拿到就到「我的饼干」"
                f"点一行『应用』。窗口横幅末尾带【窗口号 {stamp}】，号对上的那扇窗才是程序的窗。",
            )
        )

        started = time.monotonic()
        deadline = started + BROWSER_LOGIN_TIMEOUT
        extra_left = BROWSER_LOGIN_EXTRA_ROUNDS  # 到点了浏览器还开着就自动续等（v0.13.31）
        next_leaf = started + BROWSER_LEAF_SECONDS
        next_progress = started + BROWSER_PROGRESS_SECONDS
        read_failures = 0  # 连着几轮「读」都抛异常才认输（v0.13.31）
        nudged = False  # 「八成登错了窗口」那句提醒只说一次（v0.13.32）
        verified: str | None = None  # 已经验过、当场就认的饼干：别每一轮都去问一遍
        said_dead = False  # 「这块饼干不认」只说一次，别每 1.5 秒刷一遍
        leaf_hint = ""  # 最近一次领饼干的结论：写进常驻那一行
        leaf_hints: list[str] = []  # 领饼干试过的几步（按发生顺序、去重）：拼进超时那句话
        next_http = started  # 下一次「走 HTTP 领饼干」最早什么时候（v0.13.26）
        next_procs = started  # 下一次问「几个进程拿着这只罐」（v0.13.46，隔 30 秒问一次）
        last_http_jar = ""  # 上一次试 HTTP 时罐头长什么样（变了就立刻再试一次）
        forensics_line = ""  # 最近一次「读罐对账」已写进日志的那行（v0.13.34，变了才再写）
        # 对账行里那三段「补刀」证据（v0.13.46/v0.13.47）：每轮在领饼干那一块里刷新，
        # 但**必须在这里给初值** —— 那一块的头一个条件里就有 `jar_profile is None`
        # 这条岔路（替身、旧浏览器对象），不走那一块时它们不能被引用成空名。
        windows_tag = ""  # 别的活窗口各自罐里的名字（v0.13.45）
        stale_tag = ""  # 有端口文件却问不进去的自家目录名（v0.13.46）
        procs_tag = ""  # 命令行里正拿着这只罐的浏览器进程数（v0.13.46）
        contexts_tag = ""  # 同一只浏览器里**别的罐**（浏览器上下文）的名字（v0.13.47）
        pages_tag = ""  # 同一只浏览器里每个页面标签各在哪份罐里（v0.13.48）
        # 对账行里标的「罐」= 这次真正在用的资料目录名（v0.13.35）：接了旧窗就写旧窗的
        # 目录，新开就写临时目录 —— 「F12 有、程序没有」实际是两扇窗还是一扇窗，靠它对上。
        jar_tag = Path(str(getattr(browser, "used_profile", "") or "")).name
        # v0.13.48：光有目录名分不出「配置目录下的常驻罐」和「%TEMP% 里的一次性罐」
        # （两个都可能叫 browser-profile），完整路径才是唯一对得上的证据。
        jar_path = str(getattr(browser, "used_profile", "") or "")
        self._jar_path = jar_path
        # 对账行里的「接」= 程序此刻对话的是哪一扇（v0.13.37）：实际复现时的僵局
        # ——用户那扇窗硬刷新都不弹回（窗里有真饼干），程序却只看见登录页一签。
        # 端口号一亮出来，「两扇窗、两个罐」当场定案，不用再猜程序读没读瞎。
        link_tag = f"端口{browser.port}" if getattr(browser, "port", None) else ""
        # v0.13.51：三条「现场取证」用的状态。
        # witness_key = 最近一次写进日志的「现场：…」那行的去重键（罐的名字清单 + 节拍档，
        #              两样都没变才不重复写）；
        # logged_in_since = 页面已经不是登录页（站点认为登录成了）那一刻，没到就是 None；
        # early_dumped = 提前落过详单没有（只落一次，别每 5 秒写一个文件）。
        witness_key: tuple[str, int] = ("", -1)
        next_witness = started + BROWSER_WITNESS_SECONDS
        next_local = started
        logged_in_since: float | None = None
        early_dumped = False
        # v0.13.51：提前落盘那句提示要留到当前批次**最后**再发 —— 「领饼干那条路」的
        # jar_note 就排在它后面，同一轮里会把它盖掉（2026-10-11 全量测试发现的
        # 假红正是这个形状：文件写成了、提示行却被后一句顶掉）。sent_dump_note
        # 记住已经发过哪一句，别每轮重复刷。
        dump_note = ""
        sent_dump_note = ""
        jar_path_checked = False  # 命令行里那只**真正**在用的资料目录问过了没有（v0.13.51）
        # v0.13.51：先前批次「从头走到 sleep」花了多少秒。实际复现时的可疑处正是**节拍**
        # —— 领饼干那几步（页面内 fetch、HTTP 重放、逐窗/逐上下文探罐）各自都带等待，
        # 一轮要是被顶到几十秒，1.5 秒的读循环就名存实亡，用户的浏览器里饼干都到手了，
        # 程序下一次读还在半路。这个数写进「现场」那一行，事后一眼能看出节拍有没有垮。
        round_t0 = time.monotonic()
        last_round_seconds = 0.0
        while not self._stop.is_set():
            process = browser.process  # 用户自己把浏览器窗口关掉时要能察觉
            if process is not None and process.poll() is not None:
                self._queue.put(("browser_closed", None))
                return
            try:
                # 每一轮先把「挂哪个标签」重新定一遍（v0.13.31）：connect() 挂上的是
                # 那一刻的标签，可用户会关标签、会在这个实例里另开窗口去登录 ——
                # 实际运行时复现是程序挂在旧的登录页标签上，用户在饼干页那个窗口里
                # 登录好了，程序却一路说「页面停在登录页」。
                session.retarget()
                # 每轮把「程序正在看这个窗口」的横条钉回被盯的那扇窗（v0.13.33）：
                # 幂等、只在站内页面出现、失败全咽 —— 历史上「用户在另一扇一模一样的
                # 窗口里点应用、程序干瞪空罐」（复现现象），得让用户一眼认出哪扇对。
                # v0.13.35 起横幅末尾带窗口号、旧横幅也会被刷成新文案：冻住的旧横幅
                # 从此装不了死（复现过程中的「F12 有饼干、程序读空罐」只剩两窗一种解释）。
                banner = getattr(backend, "ensure_watch_banner", None)
                if callable(banner):
                    # v0.13.46：横条尾带端口（「窗口号 + 端口」两样一起报，日志里的
                    # 「接=端口…」与眼前的窗对得上号），横条挪到窗底、右上角能收起
                    # （实际运行时复现：原来的顶部横条把「我的饼干」列表的复选框与
                    # 『应用』按钮压住了一半）。旧 backend 不收 port 也不许带崩。
                    try:
                        banner(session, stamp, getattr(browser, "port", None))
                    except TypeError:
                        banner(session, stamp)
                value, fill_note = self._read_userhash(backend, session)
                # v0.13.51：先把「真正在用的资料目录」问准一次 —— `used_profile` 是程序
                # **打算**用的候选目录，实际复现时的对账行报的是配置目录里那只罐，可磁盘
                # 上它一个多月没被碰过（Cookies 一行都没有）：那只浏览器其实用的是 %TEMP%
                # 里的一次性目录。命令行才是实据，`罐=`/`罐路径=` 都改用问出来的那个。
                if not jar_path_checked:
                    jar_path_checked = True
                    ask_owner = getattr(backend, "profile_of_process", None)
                    owner_pid = int(getattr(process, "pid", 0) or 0)
                    if owner_pid and callable(ask_owner):
                        try:
                            real_path = str(ask_owner(owner_pid) or "")
                        except Exception:  # noqa: BLE001 —— 问不出来就照旧报候选目录
                            real_path = ""
                        if real_path and os.path.normcase(real_path) != os.path.normcase(jar_path):
                            jar_path = real_path
                            self._jar_path = real_path
                            real_name = Path(real_path).name
                            if real_name:
                                jar_tag = real_name
                if fill_note and fill_note not in leaf_hints:
                    # 「按地址那读漏了、整罐读补上」要留痕（v0.13.29）：这句话是下次
                    # 实际运行环境报告里唯一能说明「漏在哪一读」的书面线索。
                    leaf_hints.append(fill_note)
                    self._queue.put(("hint", fill_note))
                leaf_now = time.monotonic()
                # v0.13.51：页面已经不是登录页 ⇒ 站点认为登录成了。从这一刻起，「读不到」
                # 才是真问题，而这块饼干除了那个罐，还可能被站点写在页面自己的
                # localStorage/sessionStorage 里 —— 同时扫一遍（没登录时不扫，白费往返）。
                if not value:
                    try:
                        page_url = str(session.current_url() or "")
                    except Exception:  # noqa: BLE001 —— 问不到地址就当还在登录页
                        page_url = ""
                    if page_url and "login" not in page_url.lower():
                        if logged_in_since is None:
                            logged_in_since = leaf_now
                        if leaf_now >= next_local:
                            next_local = leaf_now + BROWSER_LOCAL_SECONDS
                            look_local = getattr(backend, "userhash_from_page_storage", None)
                            if callable(look_local):
                                try:
                                    found = str(look_local(session) or "")
                                except Exception:  # noqa: BLE001 —— 这一手只是多一条路
                                    found = ""
                                if found:
                                    value = found
                                    self._queue.put(
                                        (
                                            "hint",
                                            "userhash 是在页面自己的本地存储"
                                            "（localStorage/sessionStorage）里找到的 —— "
                                            "饼干罐里没有它。",
                                        )
                                    )
                    else:
                        logged_in_since = None
                # v0.13.51：每隔十几秒把「现场」写一行（变了才写）：这一刻浏览器里每一份罐
                # 各有哪些名字、每个页面标签挂在哪份罐里。有了它，事后能一眼看出「登录落在
                # 哪一秒、饼干罐是否跟着长」，而不是只有某一轮那一行孤零零的「读罐对账」。
                if leaf_now >= next_witness:
                    next_witness = leaf_now + BROWSER_WITNESS_SECONDS
                    witness = getattr(backend, "browser_jar_witness", None)
                    if callable(witness):
                        try:
                            line = str(
                                witness(str(getattr(browser, "browser_ws_url", "") or "")) or ""
                            )
                        except Exception:  # noqa: BLE001 —— 这一手只是证据
                            line = ""
                        if line:
                            # 「先前批次花了多少秒」也写进这一行：罐没变可节拍垮了，同样是
                            # 可疑信号，所以去重键里带上「秒数落在哪个 5 秒档」—— 稳态下
                            # 不重复刷，一慢下来立刻多出一行。
                            tempo = int(max(0.0, last_round_seconds) // 5.0)
                            if (line, tempo) != witness_key:
                                witness_key = (line, tempo)
                                self._queue.put(
                                    (
                                        "forensics",
                                        f"现场：前次轮询耗时 {int(last_round_seconds)} 秒｜{line}",
                                    )
                                )
                # v0.13.51：页面已经不在登录页、可四条读法都看不见 userhash，持续几秒就
                # **当场**落一份「读罐详单」。原来只在等满 300 秒×续等轮数之后才落盘，
                # 而实际运行中用户往往 68 秒就截图或取消 —— 那份唯一能逐字段比对的证据，
                # 谁也没见过。落一次就够，别每轮写一个新的。
                if (
                    not value
                    and logged_in_since is not None
                    and not early_dumped
                    and leaf_now - logged_in_since >= BROWSER_EARLY_DUMP_SECONDS
                ):
                    early_dumped = True
                    dump_now = self._write_jar_dump(backend, session, browser, stamp, jar_path)
                    if dump_now is not None:
                        self._jar_dump_written = True
                        dump_note = (
                            f"读罐详单已写到：{dump_now}（含域、路径、分区键、哪一份罐，"
                            "里面有饼干值，只在本机、贴出去前请自己掂量）"
                            "；反馈诊断信息前请删除饼干值等敏感数据。"
                        )
                if not value and leaf_now >= next_leaf:
                    # 先报「浏览器里实际有哪些饼干」：实际运行中「读不出来」和「只有匿名会话号」
                    # 在界面上长得一模一样（诊断截图就分不出来），而这一行还会进
                    # 运行日志，用户贴出来就能定位。
                    jar_note = self._jar_summary(backend, session)
                    if jar_note and jar_note != self._jar_note:
                        self._jar_note = jar_note
                        if jar_note not in leaf_hints:
                            leaf_hints.append(jar_note)
                        self._queue.put(("hint", jar_note))
                    # v0.13.45：这一罐里没有 userhash 时，挨个问**别的**活窗口（实际运行时复现
                    # 的僵局：同一扇挂着本程序横幅、F12 里有三条饼干含 70 字节 userhash 的
                    # 窗，对账行一路只报 PHPSESSID）。本机三版探针（分区饼干、跨标签、
                    # 浏览器端点）已排除「某一条读法漏了」，剩下的解释只有「程序接的那一扇
                    # ≠ 用户登录的那一扇」——那就把每一扇活窗口的罐都问一遍，谁的罐里有
                    # userhash 就用谁的，并把每扇窗的名单写进对账行的「逐窗=」段。
                    windows_tag = ""
                    look_around = getattr(backend, "userhash_across_windows", None)
                    jar_profile = getattr(browser, "profile", None)
                    if not value and callable(look_around) and jar_profile is not None:
                        try:
                            found_value, notes = look_around(
                                jar_profile, skip_port=getattr(browser, "port", None)
                            )
                        except Exception:  # noqa: BLE001 —— 逐窗只是补刀，不许带崩登录
                            found_value, notes = "", []
                        windows_tag = "；".join(str(note) for note in notes)
                        if found_value:
                            value = found_value
                            note = (
                                f"在另一扇窗口的罐里找到了 userhash（{windows_tag}）——"
                                "用它接着往下走。以后请固定在这扇窗里登录，程序就省得多问一遍。"
                            )
                            if note not in leaf_hints:
                                leaf_hints.append(note)
                            self._queue.put(("hint", note))
                    # v0.13.47：同一只浏览器里还可能有**别的罐**。实际复现时的
                    # 死结是「同一扇挂着本程序横幅、同一个端口的窗，F12 里 70 字节的
                    # userh… 明明白白，程序四条读法从头到尾没有它」；四路读法与 F12
                    # 同源同全这一点，重复探针验证已确认 ⇒ 只剩「读的不是同一份罐」。
                    # Chromium 的 cookie 按 BrowserContext 分开存（无痕窗、Edge 的
                    # 「工作区」各一份，互相看不见），v0.13.45 的「逐窗=」只问**别的
                    # 浏览器进程**，问不到同一只浏览器里的别的上下文 —— 这里补上，
                    # 并把额外的罐写进对账行的「别路=」段（默认那份就是上面四路的读数，
                    # 不重复写）。
                    contexts_tag = ""
                    if not value:
                        look_aside = getattr(backend, "userhash_across_contexts", None)
                        browser_ws = str(getattr(browser, "browser_ws_url", "") or "")
                        if callable(look_aside) and browser_ws:
                            try:
                                found_value, notes = look_aside(browser_ws)
                            except Exception:  # noqa: BLE001 —— 多问一份只是补刀
                                found_value, notes = "", []
                            contexts_tag = "；".join(str(note) for note in notes)
                            if found_value:
                                value = found_value
                                note = (
                                    f"在同一只浏览器的另一份罐里找到了 userhash"
                                    f"（{contexts_tag}）——用它接着往下走。"
                                    "那份罐多半来自无痕窗或 Edge 的「工作区」；"
                                    "以后请固定在程序盯着的那扇窗里登录。"
                                )
                                if note not in leaf_hints:
                                    leaf_hints.append(note)
                                self._queue.put(("hint", note))
                    # v0.13.48：``页=`` 只数得出「几扇」（读的是 HTTP 的标签清单），
                    # 数不出「每扇挂在哪个浏览器上下文里」。实际复现时的形状正是
                    # 「程序读的那扇（login.html、罐里只有 PHPSESSID）和用户眼前那扇
                    # （已登录的 index.html）对不上，而 页=1」—— 目标表（含各自的
                    # browserContextId）是唯一能把这件事摆出来的证据，写进「窗口=」段。
                    pages_tag = ""
                    if not value:
                        list_pages = getattr(backend, "browser_page_targets", None)
                        describe_pages = getattr(backend, "describe_page_targets", None)
                        pages_ws = str(getattr(browser, "browser_ws_url", "") or "")
                        if (
                            callable(list_pages)
                            and callable(describe_pages)
                            and pages_ws
                        ):
                            try:
                                rows = list_pages(pages_ws)
                                pages_tag = "；".join(describe_pages(rows))
                            except Exception:  # noqa: BLE001 —— 只是补一行证据
                                pages_tag = ""
                    # v0.13.46：把「另一扇窗」剩下的两种形状也写进对账行 —— 实际运行时复现
                    # 的僵局是「同一只罐一条也读不到」，而「逐窗=」一句都没有，看不出实际
                    # 是没别的窗、还是这一手没跑：
                    #   哑窗=     有 DevToolsActivePort 文件、端口却不答话的自家目录名
                    #             （那扇窗还在，只是程序问不进去）；
                    #   同罐进程=N 命令行里正拿着这个资料目录的浏览器进程数（多于 1 就说明
                    #             还有第二个实例在共用这只罐 —— 目录名一样、内存罐各自独立，
                    #             CDP 读的那一只里当然没用户反馈登录挣来的饼干）。
                    # 两问都要真去问系统（一个挨个探端口、一个起 powershell），所以和
                    # 「领饼干」那一步一样按时间节流：BROWSER_PROCS_SECONDS 刷新一次，
                    # 中间的轮次沿用上一次的结果 —— 别让它们拖着 1.5 秒一轮的等待循环。
                    # v0.13.48：数出来是 0 也要写（``同罐进程=0``）—— 「这一段缺席」和
                    # 「查了、就一只」过去长得一样，用户贴出来的日志里读不出差别。
                    if jar_profile is not None and leaf_now >= next_procs:
                        next_procs = leaf_now + BROWSER_PROCS_SECONDS
                        stale_probe = getattr(backend, "stale_window_dirs", None)
                        if callable(stale_probe):
                            try:
                                names = [str(name) for name in stale_probe(jar_profile)]
                            except Exception:  # noqa: BLE001 —— 只是补一行证据
                                names = []
                            stale_tag = "、".join(names[:3])
                        pids_probe = getattr(backend, "profile_process_pids", None)
                        if callable(pids_probe):
                            try:
                                pids = [int(pid) for pid in pids_probe(jar_profile)]
                            except Exception:  # noqa: BLE001 —— 只是补一行证据
                                pids = []
                            procs_tag = str(len(pids))
                    # v0.13.23：这一步**不导航**用户的标签页 —— 只读页面状态和饼干罐。
                    # 站点那边「应用」是跳转式的，程序一导航，用户眼前那个标签页就会被
                    # 留在站点自己的「饼干切换成功!」倒计时页上原地重载，看起来就是
                    # 「一直无限跳转」（复现现象 都是这个）。领饼干的正事
                    # 交给下面那条 HTTP 路（`XdaoClient.apply_cookie` 的老协议）。
                    value, detail, _navigated = self._try_leaf_cookie(
                        backend,
                        session,
                        navigate=False,
                    )
                    next_leaf = leaf_now + BROWSER_LEAF_SECONDS
                    if detail and detail != leaf_hint:
                        leaf_hint = detail
                        if detail not in leaf_hints:
                            # 有序留痕：只留最后一条的话，收尾那句「还是没看到 userhash」
                            # 会把前面有用的「还没登录」盖掉，截图上看不出卡在哪。
                            leaf_hints.append(detail)
                        self._queue.put(("hint", detail))
                    if not value:
                        # v0.13.22：浏览器那条路领不到时，拿**同一罐饼干**走 HTTP 再试一次。
                        # 站点给 userhash 的落点是导出页的响应体（`XdaoClient.apply_cookie`
                        # 从 v0.6.1 起就是这么读的）；让浏览器自己去跳那张跳转页只会停在
                        # 「饼干切换成功!」上原地重载 —— 复现现象 卡的就是这里。
                        #
                        # v0.13.25 曾经**只**按「饼干罐变了才试」来省请求，实际运行中却换来最
                        # 哑的结局：罐头一直没变 ⇒ 整轮一次都没试 ⇒ 界面上只剩「还没有
                        # userhash」（复现现象）。v0.13.26 改成两条腿：罐头一变立刻试（用户
                        # 刚登录完，这一步最要紧），没变也隔 `BROWSER_LEAF_HTTP_SECONDS`
                        # 试一次 —— 一趟最多十分钟、三十来个请求，换「一定留下痕迹」值得。
                        jar_now = self._jar_signature_now(backend, session)
                        if leaf_now >= next_http or jar_now != last_http_jar:
                            last_http_jar = jar_now
                            next_http = leaf_now + BROWSER_LEAF_HTTP_SECONDS
                            http_value, http_detail = self._try_leaf_cookie_http(
                                backend, session
                            )
                            if http_value:
                                value = http_value
                                next_leaf = leaf_now + BROWSER_LEAF_SECONDS
                            elif http_detail:
                                self._http_note = http_detail
                                # 每一条结论都要留下痕迹（v0.13.26）：常驻那一行留给
                                # 「浏览器这条路」，HTTP 这条单独占一行、并当场写进运行
                                # 日志 —— 用户截图时不必等到超时那句才看得到它。
                                if http_detail not in leaf_hints:
                                    leaf_hints.append(http_detail)
                                self._queue.put(("http", http_detail))
                    if not value:
                        # v0.13.34「读罐对账」：当前批次四路都没在罐里认出 userhash 时，
                        # 把每一读各自看见的**名字清单**并排写进运行日志（值绝不写）。
                        # 实际复现时的教训：F12 看得见 userhash、程序只报合并结果，
                        # 谁也分不出漏在哪一读 —— 有了这行，一张截图就能定位。
                        # 名单没变就不重复刷；backend 是旧模块（没这函数）就整段跳过。
                        forensics = getattr(backend, "jar_forensics", None)
                        if callable(forensics):
                            try:
                                line = str(
                                    forensics(
                                        session,
                                        jar_tag=jar_tag,
                                        link_tag=link_tag,
                                        windows_tag=windows_tag,
                                        stale_tag=stale_tag,
                                        procs_tag=procs_tag,
                                        contexts_tag=contexts_tag,
                                        pages_tag=pages_tag,
                                        jar_path=jar_path,
                                    )
                                    or ""
                                )
                            except TypeError:
                                # backend 是旧模块（`jar_forensics` 还不收 `windows_tag` /
                                # `stale_tag` / `procs_tag` / `contexts_tag` / `pages_tag` /
                                # `jar_path`）：退回来只报原来那几段，别让对账把登录带崩。
                                line = str(
                                    forensics(session, jar_tag=jar_tag, link_tag=link_tag) or ""
                                )
                            except Exception:  # noqa: BLE001 —— 对账不许带崩登录
                                line = ""
                            if line and line != forensics_line:
                                forensics_line = line
                                self._queue.put(("forensics", line))
                    if not value:
                        # v0.13.51：当前批次的慢步骤（逐窗、逐上下文、领饼干、HTTP 重放）可能
                        # 正好跨在「站点刚把 userhash 写进罐里」那一秒上 —— 慢步骤跑完再读
                        # 一次，最坏情况下的发现延迟就从「一整个轮次」缩回「一次 CDP 往返」。
                        # 实际复现时的日志里两条读取相隔 12~38 秒，而 F12 里那块饼干恰恰
                        # 是在这中间出现的：读循环的**节拍**正是当时最可疑的地方。
                        late_value, late_note = self._read_userhash(backend, session)
                        if late_value:
                            value = late_value
                        elif late_note and late_note not in leaf_hints:
                            leaf_hints.append(late_note)
                if value and value != verified:
                    # 看到 userhash **不等于**登录成了：浏览器资料目录是留下来的，
                    # 上一回登录的旧饼干还躺在里面，会话早就过期了。不验一下就会
                    # 「界面说登录成功、导出却全是未登录」——就是这么来的。
                    # verify_userhash_live 自己会把这块饼干装进客户端再问服务端。
                    #
                    # 问之前先让主客户端**换成浏览器的口音**（v0.13.31）：实际运行时复现
                    # 查明站点会把「同一罐饼干、另一个 UA」的请求弹回登录页，而主客户
                    # 端写死的 UA 恰好就是这一种 —— 不换的话，用户刚点「应用」挣来的
                    # **新**饼干也会被验成「旧饼干不认」（复现时的提示由此产生
                    # 误判）。登录成功后导出的也是同一个会话，继续用这张嘴说话正合适。
                    if self._browser_ua is None:
                        self._browser_ua = self._read_browser_ua(backend, session)
                    if self._browser_ua:
                        self.client.user_agent = self._browser_ua
                    # v0.13.52（根因修复）：站点认的是**整罐**会话，不是孤立的一块 userhash。
                    # 2026-10-11 用 v0.13.51 落下的详单复现过（`_scratch/probe_verify_full_jar.py`）：
                    # 同一块 userhash，只带它请求用户系统的「饼干」页，落点还是
                    # `Member/User/Index/login.html`（3592 字节）；把浏览器里那两块会话饼干
                    # （PHPSESSID、memberUserspapapa）一起带上，就停在饼干列表页（24935 字节、
                    # 正文有「退出」）。这就是连续几版「读到了 userhash 却被说不认」的根因 ——
                    # 程序只 import 了 userhash 一块，站点当它是没登录的请求。
                    self._carry_browser_jar(backend, session)
                    note = verify_userhash_live(self.client, value)
                    if note is None:
                        verified = value
                        if value != self.client.import_userhash(value):
                            # 理论上到不了；真到了说明客户端把值改了，宁可再等一轮，
                            # 也不能把一个来路不明的值当成功。
                            verified = None
                            continue
                        # v0.13.46：登录已经成了，横幅也该收了 —— 留着它，下一扇窗
                        # （或者下次登录）就会看到一条骗人的「程序正在看这个窗口」。
                        drop_banner = getattr(backend, "remove_watch_banner", None)
                        if callable(drop_banner):
                            try:
                                drop_banner(session)
                            except Exception:  # noqa: BLE001 —— 收横幅失败不许误事
                                pass
                        # 取证开关（2026-10-25，本机一次性排查用）：登录**成功**那一刻
                        # 也落一份「读罐详单」。平时不落 —— 以前详单只在失败/超时/关窗
                        # 时才有，于是「界面说成功、可读的不是用户眼前那扇窗」这类问题
                        # 永远没有现场可看。设了环境变量 XDAO_LOGIN_DUMP 才写。
                        if os.environ.get("XDAO_LOGIN_DUMP"):
                            dumped = self._write_jar_dump(
                                backend, session, browser, self._stamp, self._jar_path
                            )
                            if dumped:
                                self._queue.put(("forensics", f"详单={dumped}"))
                        self._queue.put(("ok", value))
                        return
                    if note:
                        # 「X 岛不认这块饼干」是整轮里最有信息量的一句，必须进「试过的
                        # 几步」：它以前只在对话框里闪一下、收尾那句超时提示就把它丢了，
                        # 于是日志里只剩几行饼干名单（复现现象 实际运行环境就是这样，看不出卡在哪）。
                        if note not in leaf_hints:
                            leaf_hints.append(note)
                        if not said_dead:
                            said_dead = True
                            self._queue.put(("note", note))
                            # v0.13.52：这一句是整轮里最有信息量的一句，可它以前只走
                            # ("note") —— 那是「换一句状态」的意思，而状态行每 15 秒就
                            # 被「已经等了 N 秒…」整句替换掉，运行日志里更是一个字都没有。
                            # 仅保留等待状态无法区分 cookie 读取失败与核验失败。
                            # 诊断同时保留两份：「forensics」进运行日志，
                            # 「hint」占住常驻那一行（读到值以后程序就不再报罐里有什么了，
                            # 常驻行空着正是用户以为程序没看见他登录的原因）。
                            self._queue.put(("forensics", f"验饼干：{note}"))
                            self._queue.put(
                                ("hint", f"读到一块 userhash，但没通过核验：{note}")
                            )
                read_failures = 0  # 当前批次读通了，前面的磕绊一笔勾销
            except Exception as exc:
                # 一次读挂不算挂（v0.13.31）：用户正关标签、重开页面时 CDP 会抽风一下，
                # 后续轮询开始时的 retarget 会把连接挪到正确的标签上重连。连着好几轮都
                # 救不回来才认输 —— 认输那句话保持原样，老用例钉的就是它。
                read_failures += 1
                if read_failures == 1:
                    # v0.13.45：第一轮读挂了就说一句。实际复现时的日志在
                    # 13:16:41 之后就静了 —— 读异常这条路此前一声不响地
                    # `continue`，用户看到的是「程序还在等」，日志里却什么都没有。
                    self._queue.put(
                        (
                            "hint",
                            f"读浏览器饼干时出了一次错（{exc}），正在下一轮重试；"
                            "一直这样就把这段日志发出来。",
                        )
                    )
                if read_failures >= BROWSER_READ_RETRY_LIMIT:
                    self._queue.put(("error", f"读取浏览器饼干失败：{exc}"))
                    return
                self._stop.wait(BROWSER_POLL_SECONDS)
                continue
            now = time.monotonic()
            if now >= next_progress:
                next_progress = now + BROWSER_PROGRESS_SECONDS
                self._queue.put(("status", _waiting_status(int(now - started), stamp)))
            if not nudged and now - started >= BROWSER_PASTE_NUDGE_SECONDS:
                # 等了两分多钟还没登录：把「八成登错了窗口」说破一次（v0.13.32）。
                # 只发一次 —— 常驻那一行和按钮文案被反复刷反而像坏了。
                nudged = True
                self._queue.put(("paste_nudge", None))
            if now >= deadline:
                # 到点了、可浏览器窗口还开着：多半是用户还在慢慢登录，别撒手（v0.13.31）。
                # 等待应持续至设定的续等上限，避免遗漏稍后完成的登录。
                # 界面上照旧每 15 秒报一次「已经等了 N 秒」，用户看得见程序还在盯。
                process = browser.process
                if extra_left > 0 and (process is None or process.poll() is None):
                    extra_left -= 1
                    deadline = now + BROWSER_LOGIN_TIMEOUT
                else:
                    break
            if dump_note and dump_note != sent_dump_note:
                # 当前批次该发的提示都发完了，最后才轮到详单路径 —— 上面「领饼干那条路」
                # 的 jar_note 会盖掉它（v0.13.51，见 dump_note 的初值注释）。再抄一份
                # 进运行日志：提示行只留最后一句，日志留得住，用户截图/取消之后还能找回。
                sent_dump_note = dump_note
                self._queue.put(("hint", dump_note))
                self._queue.put(("forensics", dump_note))
            last_round_seconds = max(0.0, time.monotonic() - round_t0)
            round_t0 = time.monotonic()
            self._stop.wait(BROWSER_POLL_SECONDS)
        if not self._stop.is_set():
            # v0.13.47：到点了还没读出来，就把**这一刻的原始返回**落一份盘（详单的形状与
            # 理由见 :meth:`_write_jar_dump`）。v0.13.51 起同样的落盘还会在「页面已经
            # 不在登录页、可四条读法都看不见 userhash」时提前做一次 —— 实际运行中用户
            # 往往等不到 300 秒就截图/取消，那样这份唯一的证据永远拿不到。
            dump_path = self._write_jar_dump(backend, session, browser, stamp, jar_path)
            if dump_path is not None:
                self._jar_dump_written = True
                # 只报给对话框（这不是「程序试过的一步」，不进 leaf_hints —— 那条
                # 列表是超时那句话里「试过的几步」，多这一段会把真步骤挤出去）。
                dump_line = (
                    f"读罐详单已写到：{dump_path}（含域、路径、分区键、哪一份罐，"
                    "里面有饼干值，只在本机、贴出去前请自己掂量）"
                )
                self._queue.put(("hint", dump_line))
                # v0.13.51：下面那句超时提示会顶掉这一行的提示位，所以再写一份进运行
                # 日志 —— 路径是用户唯一能发过来的东西，不能只活到下一句提示为止。
                self._queue.put(("forensics", dump_line))
            # 把领饼干试过的几步按顺序拼进这句话：它会进运行日志（窗口一关就找不到了），
            # 是「实际卡在哪一步」唯一的书面记录。只留最后一条不够用 —— 「饼干罐里还是没有
            # userhash」这种最没信息量的收尾会盖掉前面「用户还没登录」那条（v0.13.20）。
            steps = leaf_hints[-3:]
            self._queue.put(
                (
                    "error",
                    self._timeout_message(
                        steps, self._diagnosis(), time.monotonic() - started
                    ),
                )
            )

    def _carry_browser_jar(self, backend, session) -> None:
        """把浏览器那一罐饼干（不只 userhash）装进客户端（v0.13.52）。

        该步骤用于：`verify_userhash_live` 问的是用户系统的「饼干」页，而站点认的是
        整罐会话。2026-10-11 的运行环境详单（`xdao-读罐详单-62CA.json`）里，四路读法都看得见
        三块饼干，可程序只 import 了 userhash 一块 —— 于是每一次核验都被弹回登录页，
        主循环把它读成「X 岛不认这块饼干」，退回重等，一直等到十几分钟没有下文。

        装成功一次就记下来（:attr:`_session_jar_carried`）；读不到或装不进都不算错，
        下一轮还会再试 —— 这条路上「多试一次」比「报错」有用。
        """
        if self._session_jar_carried:
            return
        reader = getattr(backend, "read_site_cookies", None)
        importer = getattr(self.client, "import_cookies", None)
        if not (callable(reader) and callable(importer)):
            return
        try:
            items = reader(session)
        except Exception:  # noqa: BLE001 —— 读不到就下一轮再说
            return
        try:
            count = int(importer(items) or 0)
        except Exception:  # noqa: BLE001 —— 装不进也不许带崩登录
            return
        if count:
            self._session_jar_carried = True
            # 这一句必须进运行日志：以后再看日志，一眼能看出「这次是带着整罐走的」。
            self._queue.put(
                (
                    "forensics",
                    f"整罐饼干已装进客户端（{count} 块）：站点认的是整罐会话，"
                    "只带一块 userhash 会被弹回登录页。",
                )
            )

    @staticmethod
    def _timeout_message(steps: list[str], diagnosis: str, waited: float | None = None) -> str:
        """等超时那句话（v0.13.24）：顺序（试过的几步）+ 书面诊断一起写出来。

        ``waited``（v0.13.31）：当前批次实际等了多久（秒）。自动续等之后实际时长可能
        远大于 ``BROWSER_LOGIN_TIMEOUT``，那句话里的分钟数要照实说，不能还报 5 分钟。

        两项信息均需保留：``steps`` 说明**卡在哪一步**，``diagnosis`` 里是饼干名单和
        「走 HTTP 领饼干」那条路的原话。遇到问题时贴的就是运行日志 —— 以前这里只有
        ``steps``，于是「这条路实际跑没跑」在日志里查不出来（该复现的日志里
        缺少 HTTP 记录，无法区分各读取路径）。
        """
        if not steps:
            tail = ""
        elif len(steps) == 1:
            tail = f"（程序试过的一步：{steps[0]}）"
        else:
            numbered = " ".join(
                f"{'①②③'[index]} {text}" for index, text in enumerate(steps)
            )
            tail = f"（程序试过的几步：{numbered}）"
        waited_minutes = (
            BROWSER_LOGIN_TIMEOUT if waited is None else max(waited, BROWSER_LOGIN_TIMEOUT)
        ) / 60
        return (
            f"等了 {waited_minutes:.0f} 分钟还没看到登录成功。"
            "要在这个窗口打开的浏览器里登录（对得上：程序看的窗口底边有一条棕色横条），程序才看得到 —— "
            "在自己平时用的浏览器里登录不行；登录成功站点会自动带上当前饼干，要换一块才点『应用』；"
            "也可以点「直接粘贴饼干登录」。"
            f"{tail}{diagnosis}"
        )

    @staticmethod
    def _read_userhash(backend, session) -> tuple[str | None, str]:
        """从 CDP 读到的饼干里挑出 userhash；没有就返回 ``(None, "")``。

        返回 ``(值, 一句诊断)``：诊断只在「按地址那读漏了、整罐读补上」时非空
        （v0.13.29），写清那块饼干藏在哪个域哪条路径下 —— 实际运行中 ``getCookies``
        会系统性漏掉存储里存在的 userhash（2026-10-02 的四张截图），漏的维度
        定位不出来，那就两读都问、把差别说出来。

        只负责「挑出来」，**不代表这个登录还能用** —— 这块饼干来自浏览器的
        资料目录，可能是上一次留下的。能不能用由 :func:`verify_userhash_live` 问服务端。

        问的是**好几个地址**（站点根、饼干页、当前页）：CDP 的 ``Network.getCookies``
        只回「会发给这个地址」的饼干，只问一个地址会漏，而漏掉的代价是界面一直等到
        超时（v0.13.17）。
        """
        urls = backend.cookie_urls_for(session)
        url_cookies = session.read_cookies(urls)
        value = backend.userhash_from_cookies(url_cookies)
        if value:
            return value, ""
        try:
            merged = backend.read_site_cookies(session, urls)
        except Exception:  # noqa: BLE001 —— 兜底路失败不该变成流程错误
            return None, ""
        value = backend.userhash_from_cookies(merged)
        if not value:
            return None, ""
        url_keys = {
            (str(item.get("name")), str(item.get("domain")), str(item.get("path")))
            for item in url_cookies or []
            if isinstance(item, dict)
        }
        hidden = [
            item
            for item in backend.named_userhash_entries(merged)
            if (str(item.get("name")), str(item.get("domain")), str(item.get("path")))
            not in url_keys
        ]
        if hidden:
            item = hidden[0]
            note = (
                "按地址读饼干漏了 userhash，是整罐读补上的"
                f"（域={item.get('domain') or '？'}、路径={item.get('path') or '/'}）。"
            )
        else:
            note = "按地址读饼干漏了 userhash，是整罐读补上的。"
        return value, note

    @staticmethod
    def _try_leaf_cookie(
        backend,
        session,
        *,
        navigate: bool = True,
        waiting_for_login: bool = True,
    ) -> tuple[str | None, str, bool]:
        """兜底：登录了却没看到 userhash，就去饼干页领一块新的。

        返回 ``(值, 一句人话, 是否导航过)``。这一步失败是常态（人还没登录完、页面
        正在跳转），所以异常一律当「还没好」，不往界面上报错 —— 它本来就是兜底路径。

        提供可读提示的原因是：这条路以前是**静默**的（异常吞掉、返回 None），实际运行中表现
        为「明明登录好了，程序一路等到超时」，界面截图上没有任何线索（v0.13.17）。

        ``waiting_for_login`` 直接转给 :func:`browser_login.fetch_leaf_cookie`：已经
        真去应用过之后再看到登录页，不是「用户正在打字」，而是「标签页被弹回去了」。
        """
        try:
            result = backend.fetch_leaf_cookie(
                session, navigate=navigate, waiting_for_login=waiting_for_login
            )
        except Exception as exc:  # noqa: BLE001 —— 兜底路径，失败不算流程错误
            return None, f"去「饼干」页领饼干时出错：{exc}", False
        value = str(getattr(result, "value", "") or "").strip()
        detail = str(getattr(result, "detail", "") or "")
        navigated = bool(getattr(result, "navigated", False))
        if value and backend.looks_like_userhash(value):
            return value, detail, navigated
        if value:
            # 取到了值、粗筛不认 —— 以前这条**一声不响**（v0.13.25 起留痕）。
            shape = f"读到的值形状不像 userhash（{_describe_value_shape(value)}）"
            return None, f"{detail}；{shape}" if detail else f"{shape}。", navigated
        return None, detail, navigated

    @staticmethod
    def _write_jar_dump(backend, session, browser, stamp: str, jar_path: str) -> str | None:
        """把**这一刻的原始读数**落一份「读罐详单」，回写好的路径（v0.13.47/v0.13.51）。

        该诊断用于分析以下情况：「F12 里有 70 字节的
        userhash、程序四条读法一条都没有」，而日志只报名字 —— 名字一样的两块饼干可以
        分属不同的罐（浏览器上下文），拿名字根本对不出来。详单是 JSON，含域、路径、
        ``partitionKey``、``browserContextId`` 与每条读法的成败原因，是唯一能逐字段
        比对的东西。里面有饼干值（会话凭据），所以只写临时目录、并在日志里把路径
        报给用户 —— 用户愿意才贴出来。

        v0.13.51 起这一手不再只等超时才做：页面已经不在登录页、可四条读法都看不见
        userhash 时也要**当场**落一份（实际运行中用户往往等不到 300 秒就截图/取消，
        那样这份唯一的证据永远拿不到）。旧 backend 不收 ``profile_path`` 就退回来。
        """
        dump_jar = getattr(backend, "jar_dump", None)
        write_dump = getattr(backend, "write_jar_dump", None)
        if not (callable(dump_jar) and callable(write_dump)):
            return None
        try:
            urls = backend.cookie_urls_for(session)
        except Exception:  # noqa: BLE001 —— 地址列不出来就只报别的几路
            urls = []
        ws_url = str(getattr(browser, "browser_ws_url", "") or "")
        try:
            try:
                data = dump_jar(session, page_urls=urls, browser_ws_url=ws_url, profile_path=jar_path)
            except TypeError:
                data = dump_jar(session, page_urls=urls, browser_ws_url=ws_url)
            return write_dump(data, stamp=stamp)
        except Exception:  # noqa: BLE001 —— 落盘失败不许误事
            return None

    @staticmethod
    def _jar_summary(backend, session) -> str:
        """浏览器里的饼干有哪些（只看名字）—— 一句话的诊断（v0.13.23）。

        实际运行中「读不到饼干」和「只读到匿名会话号」在界面上长得一样，界面截图分不出来
        （复现现象）。这句话既进常驻提示、又进运行日志，是下次报告里最有用的一行。
        """
        try:
            cookies = backend.read_site_cookies(session)
        except Exception as exc:  # noqa: BLE001 —— 诊断用，失败本身就是要说的话
            return f"读不到浏览器里的饼干：{exc}"
        names = backend.summarize_cookies(cookies)
        if not names:
            return "浏览器里现在没有任何属于 X 岛的饼干（还没登录过）。"
        # 空值的饼干要点名（v0.13.26）：站点把 `memberUserspapapa` 写成空值时，罐子看上去
        # 「登录过了」，其实只是一堆没有内容的壳 —— 用户看名单分不出来，而「罐里算不算
        # 登录着」正是程序判断要不要去领饼干的依据（诊断截图就分不出来）。
        blank = [
            str(item.get("name") or "").strip()
            for item in cookies or []
            if isinstance(item, dict)
            and str(item.get("name") or "").strip()
            and not str(item.get("value") or "")
        ]
        empty_note = f"其中有 {len(blank)} 块是空值：{'、'.join(blank)}；" if blank else ""
        # 罐里实际有没有 userhash 要**看一眼**再说（v0.13.24）。
        #
        # 以前这句话写死成「（还没有 userhash）」：罐里明明有 userhash 时也这么报，
        # 于是「这条路读到了饼干」和「这条路什么都没读到」在日志里一个样 ——
        # 该提示曾导致状态误判（该复现的日志看着像没读到 userhash，其实读到了、
        # 只是 X 岛不认那块旧饼干）。
        pick = getattr(backend, "userhash_from_cookies", None)
        if not callable(pick):  # pragma: no cover - 真后端一定有；替身才可能没有
            return f"浏览器里的饼干：{names}。"
        if pick(cookies):
            tail = "里面有 userhash"
        else:
            # 「有 userhash 但值长得不对」和「根本没有」要分开说（v0.13.29）：
            # 以前两者都写成「还没有 userhash」，名单里明明列着 userhash 却这么报，
            # 界面状态相互矛盾且 查不出程序实际看见了什么。只写形状、不写值。
            entries = getattr(backend, "named_userhash_entries", None)
            named = entries(cookies) if callable(entries) else []
            if named:
                shape = _describe_value_shape(str(named[0].get("value") or ""))
                tail = f"有 userhash 但值的形状不像（{shape}）"
            else:
                tail = "还没有 userhash"
        return f"浏览器里的饼干：{names}（{empty_note}{tail}）。"

    @staticmethod
    def _jar_signature_now(backend, session) -> tuple[tuple[str, str], ...] | str:
        """现在这一罐的指纹（v0.13.26）：读一次饼干，只用来判断「和上一罐一样吗」。

        指纹只活在内存里、从不进日志。读不到时回一个**空串**（和任何真指纹都不同）：
        这种时候宁可让 HTTP 那条路自己去报「读饼干出错」，也别把它静默跳过。
        """
        try:
            cookies = backend.read_site_cookies(session)
        except Exception:  # noqa: BLE001 —— 读不到就当成「变了」，由那条路去说话
            return ""
        return _jar_signature(cookies)

    @staticmethod
    def _leaf_from_page_fetch(backend, session) -> tuple[str | None, str]:
        """第一条路（v0.13.30）：在浏览器页面里 fetch 领饼干，返回 ``(值或 None, 一句人话)``。

        该读取路径优先执行：HTTP 重放报「登录后没能进入用户系统（X 岛把
        请求弹回了登录页）」，而同一时刻浏览器里回帖是成功的 —— 会话活着，差的是**客户端
        长相**：饼干罐是浏览器建立的，嘴却是 urllib 的缺省 UA，站点把重放当成了别人。
        页面内 fetch 由浏览器自己发，UA/头/饼干罐全是原主的，身份天然全等；它也不导航，
        不碰用户眼前那个标签页（v0.13.21 立的规矩是「不动标签页」，不是「不能用浏览器
        发请求」）。

        老 backend 可能没有 ``apply_leaf_cookie_in_browser``（旧替身、旧模块）：``getattr``
        守卫，缺了就当这条路没话可说，行为完整退回 v0.13.29 的单路 HTTP 重放。
        """
        fetcher = getattr(backend, "apply_leaf_cookie_in_browser", None)
        if not callable(fetcher):
            return None, ""
        try:
            result = fetcher(session)
        except Exception as exc:  # noqa: BLE001 —— 兜底路径，失败不算流程错误
            return None, f"页面内 fetch 领饼干时出错：{exc}"
        value = str(getattr(result, "value", "") or "").strip()
        detail = str(getattr(result, "detail", "") or "")
        if value and backend.looks_like_userhash(value):
            return value, detail
        if value:
            shape = f"页面内 fetch 取到了值，但形状不像 userhash（{_describe_value_shape(value)}）"
            return None, f"{detail}；{shape}" if detail else f"{shape}。"
        if detail:
            return None, f"页面内 fetch：{detail}"
        return None, ""

    @staticmethod
    def _read_browser_ua(backend, session) -> str:
        """问浏览器自报的 UA（v0.13.30 起领饼干用，v0.13.31 起验饼干也用）。

        读不到（老替身没有这个方法、页面答不上来）就返回空串，调用方按缺省走，不拦路。
        """
        read_ua = getattr(backend, "read_user_agent", None)
        if not callable(read_ua):
            return ""
        try:
            return str(read_ua(session) or "").strip()
        except Exception:  # noqa: BLE001 —— 读不到 UA 就用缺省，不拦路
            return ""

    @staticmethod
    def _try_leaf_cookie_http(backend, session) -> tuple[str | None, str]:
        """领饼干的两条路（v0.13.30）：先浏览器页面内 fetch，再 HTTP 重放（带浏览器的 UA）。

        返回 ``(值, 一句人话)``。顺序与 UA 的理由见 :meth:`_leaf_from_page_fetch`：页面内
        fetch 没成（页面正在换文档、脚本被拦……）才回落 ``apply_leaf_cookie_over_http`` ——
        并且这一趟带上浏览器自报的 UA（``backend.read_user_agent``，缺了就不带、走缺省），
        两条路都比以前更像原主。HTTP 重放本身是 v0.13.22 起的老路：把整罐饼干交给
        ``XdaoClient`` 那套从 v0.6.1 起就在线上跑通的协议（认「跳转提示」页、跟着跳、从
        **导出页的正文**里抠 userhash）。

        ``may_skip_for_typing``（已删，v0.13.26）：「用户可能还在输验证码」时就跳过这一条
        的那套判断，实际运行中反而把答案藏了起来 —— 罐里只要有一块空值的饼干，程序就以为
        「还没登录完」，整轮一次都不试，界面上只剩「还没有 userhash」（复现现象）。现在
        一律照试，由**时间**节流（``BROWSER_LEAF_HTTP_SECONDS``），试过什么一律留痕。
        """
        page_value, first_note = BrowserLoginDialog._leaf_from_page_fetch(backend, session)
        if page_value:
            return page_value, first_note
        try:
            cookies = backend.read_site_cookies(session)
        except Exception as exc:  # noqa: BLE001 —— 兜底路径，失败不算流程错误
            return None, _joined_leaf_notes(first_note, f"读浏览器里的饼干时出错：{exc}")
        if not cookies:
            # 没得试也要留痕（v0.13.25）：这句只进书面记录，见 `_QUIET_HTTP_NOTES`。
            return None, _joined_leaf_notes(first_note, BROWSER_HTTP_NO_COOKIES_NOTE)
        user_agent = BrowserLoginDialog._read_browser_ua(backend, session)
        try:
            result = backend.apply_leaf_cookie_over_http(cookies, user_agent=user_agent)
        except Exception as exc:  # noqa: BLE001 —— 同上
            return None, _joined_leaf_notes(first_note, f"走 HTTP 领饼干时出错：{exc}")
        value = str(getattr(result, "value", "") or "").strip()
        detail = str(getattr(result, "detail", "") or "")
        if value and backend.looks_like_userhash(value):
            return value, detail
        if value:
            # 站点给了值、粗筛不认：把**形状**写下来（v0.13.25）。
            #
            # 以前这里是直接 `return None, detail`，而 detail 多半是空的 ⇒ 界面上只剩
            # 「还没有 userhash」，看不出程序实际接住过什么（复现现象：用户自己在站点里看
            # 饼干列表一切正常，程序却一个字都不说）。只写形状、不写值本身 —— 那可能是
            # 真凭据，日志会被贴到公开的地方。
            shape = f"HTTP 那条路取到了值，但形状不像 userhash（{_describe_value_shape(value)}）"
            note = f"{detail}；{shape}" if detail else f"{shape}。"
            return None, _joined_leaf_notes(first_note, note)
        if not detail:
            detail = "HTTP 那条路没取到值，站点也没说为什么。"
        return None, _joined_leaf_notes(first_note, detail)


def _describe_value_shape(value: str) -> str:
    """只描述一个值的**形状**，绝不写出值本身（v0.13.25）。

    这样处理的原因是：站点从导出页返回给程序的数据，粗筛说「不像 userhash」时，程序以前
    是静默丢掉的 —— 界面上只剩「还没有 userhash」，用户和日志无法判断实际接住了什么
    （复现现象是这样：用户自己的饼干列表一切正常，程序一个字都不说）。可那是凭据，
    日志会被贴到公开的地方，所以这里只报「几个字符、几个非 ASCII、几个 %、开头是否
    字母数字」这些形状特征，够定位，又抄不走。
    """
    text = str(value or "")
    wide = sum(1 for character in text if ord(character) >= 128)
    escaped = text.count("%")
    head = "字母数字" if text[:1].isalnum() and text[:1].isascii() else "非字母数字"
    return f"{len(text)} 个字符，{wide} 个非 ASCII，{escaped} 个百分号，开头是{head}"


def _joined_leaf_notes(page_note: str, http_note: str) -> str:
    """把两条领饼干路的结论拼成对话框那一行（v0.13.30）。

    合并两条结果而不是只选一条的原因是：两条路都败时，看到的必须是**全貌** —— 「页面内 fetch 被弹回
    登录页」和「HTTP 重放被弹回登录页」是完全不同的线索（前者说明会话真死了，后者多半是
    客户端长相的问题，复现结果可由此才定位）。第一条路没话可说时原样返回第二条：老替身的
    断言（逐字相等）不许被前缀影响。
    """
    if not page_note:
        return http_note
    if not http_note:
        return page_note
    return f"{page_note}；HTTP 重放：{http_note}"


def _jar_signature(cookies) -> tuple[tuple[str, str], ...]:
    """饼干罐的指纹：只用来判断「变了没有」（v0.13.25）。

    等用户登录的那几分钟里，站点那边什么都没变，可程序每 5 秒就去连一次站点领饼干
    （一趟最多两百来个请求，全打在空气上）。指纹只活在内存里，从不进日志。

    v0.13.26 起它只管「罐头变了没有」这一半 —— 另一半（罐头一直没变也别干等着）由
    :data:`BROWSER_LEAF_HTTP_SECONDS` 按时间管：实际运行中出现过「罐头一直没变 ⇒ 整轮
    一次都没试 ⇒ 什么都没留下」的哑巴结局（复现现象）。
    """
    items: list[tuple[str, str]] = []
    for item in cookies or []:
        if not isinstance(item, dict):
            continue
        items.append((str(item.get("name") or ""), str(item.get("value") or "")))
    items.sort()
    return tuple(items)


def _jar_holds_a_session(cookies) -> bool:
    """罐里除了匿名会话号还有别的吗（＝浏览器里大概真登录着）。

    判据刻意宽：只要有一个名字不是 ``PHPSESSID``、值也非空的饼干就算。

    v0.13.26 起**没有调用点了**：这条判据被用来决定「要不要去领饼干」，而实际运行中
    站点把 ``memberUserspapapa`` 写成空值时，罐子看着「登录过了」、其实一个真会话都
    没有 —— 判错的代价是整轮一次都不试（复现现象）。留作参考与测试，别再拿它做闸门。
    """
    for item in cookies or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip().lower()
        value = str(item.get("value") or "").strip()
        if name and name != "phpsessid" and value:
            return True
    return False


_PDF_SCALE_FALLBACK = f"{pdf_opts.SCALE_DEFAULT:g}"


def _choice_key(labels: dict, keys: list, label: str) -> str:
    """把下拉框里选中的中文标签翻回取值键；认不出就取第一项（＝默认）。"""
    for key in keys:
        if labels.get(key) == label:
            return key
    return keys[0]


def _choice_text(labels: dict, key, fallback: str) -> str:
    """配置里的键翻成下拉框要显示的中文标签（配置被手改坏时退回默认项）。"""
    return labels.get(str(key or "").strip().lower(), fallback)


def _scale_text(value) -> str:
    """缩放显示成 ``1``/``0.8`` 这种短写法（配置里存的是字符串，避免浮点误差）。"""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return _PDF_SCALE_FALLBACK


def _pdf_scale_text(raw: str, fallback: str) -> str:
    """缩放：认得出来且落在允许区间就存下来，否则保留原值。

    校验借 pdf_opts 的 ``require_valid_pdf_options`` 走一遍，rules 只有一份。
    """
    text = (raw or "").strip()
    try:
        options = pdf_opts.require_valid_pdf_options(margin="", scale=text)
    except pdf_opts.PdfOptionsError:
        return fallback
    return f"{options.scale:g}"


def _pdf_margin_mm_text(raw: str, fallback: str) -> str:
    """自定义页边距：留空＝不设（用左边预设）；越界或填错则保留原值。"""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        pdf_opts.require_valid_pdf_options(margin="", margin_mm=text)
    except pdf_opts.PdfOptionsError:
        return fallback
    return text


def _pdf_page_ranges_text(raw: str, fallback: str) -> str:
    """页码范围：留空＝全部页；写错则保留原值（不让一次误输入清掉好设置）。"""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        options = pdf_opts.require_valid_pdf_options(margin="", page_ranges=text)
    except pdf_opts.PdfOptionsError:
        return fallback
    return options.page_ranges


def _max_pages_text(raw: str) -> int:
    """页数上限：留空、非数字、负数一律当"不限"（0）。

    解析只在这一处做：界面、持久化、抓取层拿到的都是同一套规则。用户把上限
    填错时不该让整趟导出失败，也不该悄悄改成某个数 —— 回落到"不限"最接近
    "没填"的原意，而且安全阀还在（见 ``xdao/cache.py`` 的 SAFETY_MAX_PAGES）。
    """
    text = str(raw or "").strip()
    if not text:
        return 0
    try:
        value = int(text)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _until_thread_text(raw: str) -> str:
    """串号截止：能解析出串号才留下原文（网址原样存），否则当没填。

    存原文而不是解析后的数字，是为了让"填网址"和"填串号"两种写法在界面上
    原样回显；解析只有 ``cache.parse_thread_id`` 一套规则。
    """
    text = str(raw or "").strip()
    # 「0」不是串号（parse_thread_id 也把 0 当无效）：按没填处理，
    # 免得存下一个 "0"，下次读回来时截止逻辑去比一个不存在的串号。
    if not text or text == "0":
        return ""
    return text if parse_thread_id(text) is not None else ""


class SettingsDialog(tk.Toplevel):
    """网络、缓存与导出设置。"""

    def __init__(self, master: tk.Tk, settings: AppSettings) -> None:
        super().__init__(master)
        _set_dialog_appearance(self)
        self.settings = settings
        self.saved = False
        self.title("设置")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        notebook = ttk.Notebook(outer)
        notebook.pack(fill="both", expand=True)
        notebook.enable_traversal()

        def page(title: str) -> ttk.Frame:
            frame = ttk.Frame(notebook, style="Card.TFrame", padding=theme.gap(4))
            notebook.add(frame, text=title)
            return frame

        net = page("网络")
        net.columnconfigure(1, weight=1)

        ttk.Label(net, text="代理地址", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=theme.gap(1)
        )
        self.proxy_var = tk.StringVar(value=settings.proxy)
        ttk.Entry(net, textvariable=self.proxy_var).grid(
            row=0, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1)
        )
        # 说明文字用「初始 wraplength + 跟着格子宽度换行」两层：
        # 初始值让卡片知道要多宽（不设的话会按整句宽度把窗口撑开），
        # wrap_to_width 再按实际格子宽度收窄，免得 320 比格子还宽、右侧被切。
        proxy_hint = ttk.Label(
            net,
            text="例如 http://127.0.0.1:7890；留空则读取系统环境变量，仍为空表示直连。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        proxy_hint.grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, theme.gap(1))
        )

        # 三个数字项排成一行，省一层高度（小屏上更友好）
        self.timeout_var = tk.StringVar(value=f"{settings.timeout:g}")
        self.retries_var = tk.StringVar(value=str(settings.retries))
        self.throttle_var = tk.StringVar(value=f"{settings.throttle:g}")
        self.page_workers_var = tk.StringVar(value=str(settings.page_workers))
        numbers = ttk.Frame(net, style="Card.TFrame")
        numbers.grid(row=2, column=0, columnspan=2, sticky="w", pady=theme.gap(1))
        for column, (text, variable) in enumerate(
            (
                ("请求超时（秒）", self.timeout_var),
                ("失败重试次数", self.retries_var),
                ("请求间隔（秒）", self.throttle_var),
            )
        ):
            group = ttk.Frame(numbers, style="Card.TFrame")
            group.grid(row=0, column=column, sticky="w", padx=(0, theme.gap(3)))
            ttk.Label(group, text=text, style="Card.TLabel").pack(anchor="w")
            ttk.Entry(group, textvariable=variable, width=10).pack(
                anchor="w", pady=(theme.gap(0.5), 0)
            )
        # 并发抓页跟上面三个网络项排同一行：都是「网络」这一卡片的旋钮
        workers_group = ttk.Frame(numbers, style="Card.TFrame")
        workers_group.grid(row=0, column=3, sticky="w", padx=(0, theme.gap(3)))
        ttk.Label(workers_group, text="同时抓页数", style="Card.TLabel").pack(anchor="w")
        ttk.Spinbox(
            workers_group,
            from_=1,
            to=PAGE_WORKERS_MAX,
            textvariable=self.page_workers_var,
            width=4,
        ).pack(anchor="w", pady=(theme.gap(0.5), 0))
        throttle_hint = ttk.Label(
            net,
            text="请求过密会被限流（429）；抓很长的串时把间隔调到 0.3～0.5 更稳。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        throttle_hint.grid(row=3, column=0, columnspan=2, sticky="ew")
        workers_hint = ttk.Label(
            net,
            text="同时抓页数默认 2（两页一起下，长串快将近一倍）；填 1 就是一页一页抓。"
            "真撞上限流会自动退回一页一页抓，并把这次退回记进配置。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        workers_hint.grid(row=4, column=0, columnspan=2, sticky="ew")

        cache = page("缓存")
        cache.columnconfigure(1, weight=1)

        self.use_cache_var = tk.BooleanVar(value=settings.use_cache)
        ttk.Checkbutton(
            cache,
            text="启用本地缓存（断点续传、跳过重复下载）",
            variable=self.use_cache_var,
            style="Card.TCheckbutton",
        ).grid(row=0, column=0, columnspan=2, sticky="w")

        ttk.Label(cache, text="缓存目录", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=(theme.gap(1.5), 0)
        )
        cache_row = ttk.Frame(cache, style="Card.TFrame")
        cache_row.grid(
            row=1, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=(theme.gap(1.5), 0)
        )
        self.cache_var = tk.StringVar(value=settings.cache_dir)
        ttk.Entry(cache_row, textvariable=self.cache_var).pack(side="left", fill="x", expand=True)
        ttk.Button(
            cache_row, text="…", style="Secondary.TButton", width=3, command=self._choose_cache
        ).pack(side="left", padx=(theme.gap(1), 0))
        cache_hint = ttk.Label(
            cache,
            text="留空表示放在导出目录下的 .cache，随导出目录一起迁移。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        cache_hint.grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(theme.gap(1), 0)
        )

        export = page("导出")
        export.columnconfigure(1, weight=1)

        ttk.Label(export, text="文件名模板", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=theme.gap(1)
        )
        self.template_var = tk.StringVar(value=settings.filename_template)
        ttk.Entry(export, textvariable=self.template_var).grid(
            row=0, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1)
        )
        template_hint = ttk.Label(
            export,
            text=(
                "占位符：{title} 标题、{id} 串号、{date} 导出日期、{po} PO 饼干、{count} 楼层数。\n"
                "例：[{id}] {title}。留空表示用标题，无标题时取第一句话。"
            ),
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        template_hint.grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, theme.gap(1))
        )

        ttk.Label(export, text="PDF 浏览器", style="Card.TLabel").grid(
            row=2, column=0, sticky="w", pady=theme.gap(1)
        )
        browser_row = ttk.Frame(export, style="Card.TFrame")
        browser_row.grid(row=2, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1))
        self.browser_var = tk.StringVar(value=settings.pdf_browser)
        ttk.Entry(browser_row, textvariable=self.browser_var).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(
            browser_row, text="…", style="Secondary.TButton", width=3, command=self._choose_browser
        ).pack(side="left", padx=(theme.gap(1), 0))
        browser_hint = ttk.Label(
            export,
            text="导出 PDF 和「用浏览器登录」时调用的浏览器（PDF 用无头模式渲染）。"
            "留空表示跟随系统默认浏览器，认不出来再找 Chrome 或 Edge。",
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        browser_hint.grid(row=3, column=0, columnspan=2, sticky="ew")

        # 导出成品使用 CSS 像素。界面字号由顶栏控制，纯文本成品没有字号设置。
        font_row = ttk.Frame(export, style="Card.TFrame")
        font_row.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(theme.gap(2), 0))
        ttk.Label(font_row, text="正文字号（CSS 像素）", style="Card.TLabel").pack(side="left")
        self.export_font_var = tk.StringVar(value=str(settings.export_font_size))
        ttk.Spinbox(
            font_row,
            from_=EXPORT_FONT_SIZE_MIN,
            to=EXPORT_FONT_SIZE_MAX,
            textvariable=self.export_font_var,
            width=4,
        ).pack(side="left", padx=(theme.gap(2), 0))
        ttk.Label(font_row, text="px", style="Card.TLabel").pack(
            side="left", padx=(theme.gap(0.5), 0)
        )
        font_hint = ttk.Label(
            export,
            text=(
                f"导出成品的正文字号（{EXPORT_FONT_SIZE_MIN}~{EXPORT_FONT_SIZE_MAX}，默认 14）。"
                "只影响 HTML / PDF / EPUB；TXT 与 Markdown 是纯文本，没有字号。"
            ),
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        font_hint.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(theme.gap(1), 0))

        # 批量断点续跑：一次贴很多串、跑到一半断了，重跑时别把前面的重做一遍。
        # 只看「同名成品已存在且非空」；监控那条路不受影响（每轮本来就要重导新回复）。
        self.skip_existing_var = tk.BooleanVar(value=settings.skip_existing)
        skip_row = ttk.Frame(export, style="Card.TFrame")
        skip_row.grid(row=6, column=0, columnspan=2, sticky="w", pady=(theme.gap(1.5), 0))
        ttk.Checkbutton(
            skip_row,
            text="成品已存在就跳过（批量断点续跑）",
            variable=self.skip_existing_var,
            style="Card.TCheckbutton",
        ).pack(side="left")

        # 合并导出：默认关闭 —— 不勾就是一个串一份文件（与旧版一致）。
        self.merge_export_var = tk.BooleanVar(value=settings.merge_export)
        merge_row = ttk.Frame(export, style="Card.TFrame")
        merge_row.grid(row=7, column=0, columnspan=2, sticky="w", pady=(theme.gap(1), 0))
        ttk.Checkbutton(
            merge_row,
            text="把这次导出的串合并成一个文件（HTML / TXT / Markdown / PDF）",
            variable=self.merge_export_var,
            style="Card.TCheckbutton",
        ).pack(side="left")

        # PDF 页面：默认「跟随网页样式」，导出效果与浏览器打印完全一致 ——
        # 老配置（没有这几个键）升级后行为不变，靠的就是这个默认值。
        pdf = page("PDF 页面")
        pdf_row = ttk.Frame(pdf, style="Card.TFrame")
        pdf_row.pack(fill="x")
        self._paper_keys = list(pdf_opts.PAPER_LABELS)
        self._orientation_keys = list(pdf_opts.ORIENTATION_LABELS)
        self._margin_keys = list(pdf_opts.MARGIN_PRESETS)

        self.pdf_paper_var = tk.StringVar(
            value=_choice_text(
                pdf_opts.PAPER_LABELS, settings.pdf_paper, pdf_opts.PAPER_LABELS["default"]
            )
        )
        self.pdf_orientation_var = tk.StringVar(
            value=_choice_text(
                pdf_opts.ORIENTATION_LABELS,
                settings.pdf_orientation,
                pdf_opts.ORIENTATION_LABELS["portrait"],
            )
        )
        self.pdf_margin_var = tk.StringVar(
            value=_choice_text(
                pdf_opts.MARGIN_PRESETS, settings.pdf_margin, pdf_opts.MARGIN_PRESETS["default"]
            )
        )
        for column, (text, variable, keys, labels, width) in enumerate(
            (
                ("纸张", self.pdf_paper_var, self._paper_keys, pdf_opts.PAPER_LABELS, 22),
                (
                    "方向",
                    self.pdf_orientation_var,
                    self._orientation_keys,
                    pdf_opts.ORIENTATION_LABELS,
                    8,
                ),
                ("页边距", self.pdf_margin_var, self._margin_keys, pdf_opts.MARGIN_PRESETS, 22),
            )
        ):
            group = ttk.Frame(pdf_row, style="Card.TFrame")
            group.grid(
                row=column // 2, column=column % 2, sticky="w",
                padx=(0, theme.gap(3)), pady=(theme.gap(1), 0),
            )
            ttk.Label(group, text=text, style="Card.TLabel").pack(anchor="w")
            ttk.Combobox(
                group,
                textvariable=variable,
                values=[labels[key] for key in keys],
                state="readonly",
                width=width,
            ).pack(anchor="w", pady=(theme.gap(0.5), 0))

        self.pdf_margin_mm_var = tk.StringVar(value=str(settings.pdf_margin_mm or ""))
        mm_group = ttk.Frame(pdf_row, style="Card.TFrame")
        mm_group.grid(row=1, column=1, sticky="w", pady=(theme.gap(1), 0))
        ttk.Label(mm_group, text="自定义边距（毫米）", style="Card.TLabel").pack(anchor="w")
        ttk.Entry(mm_group, textvariable=self.pdf_margin_mm_var, width=10).pack(
            anchor="w", pady=(theme.gap(0.5), 0)
        )

        page_row = ttk.Frame(pdf, style="Card.TFrame")
        page_row.pack(fill="x", pady=(theme.gap(1.5), 0))
        scale_group = ttk.Frame(page_row, style="Card.TFrame")
        scale_group.grid(row=0, column=0, sticky="w", padx=(0, theme.gap(3)))
        ttk.Label(
            scale_group,
            text=f"缩放（{pdf_opts.SCALE_MIN:g}～{pdf_opts.SCALE_MAX:g}）",
            style="Card.TLabel",
        ).pack(anchor="w")
        self.pdf_scale_var = tk.StringVar(value=_scale_text(settings.pdf_scale))
        ttk.Entry(scale_group, textvariable=self.pdf_scale_var, width=10).pack(
            anchor="w", pady=(theme.gap(0.5), 0)
        )

        pages_group = ttk.Frame(page_row, style="Card.TFrame")
        pages_group.grid(row=0, column=1, sticky="w")
        ttk.Label(pages_group, text="页码范围", style="Card.TLabel").pack(anchor="w")
        self.pdf_pages_var = tk.StringVar(value=str(settings.pdf_page_ranges or ""))
        ttk.Entry(pages_group, textvariable=self.pdf_pages_var, width=18).pack(
            anchor="w", pady=(theme.gap(0.5), 0)
        )

        self.pdf_background_var = tk.BooleanVar(value=bool(settings.pdf_background))
        ttk.Checkbutton(
            pdf,
            text="打印背景（网页底色与图片背景会印出来）",
            variable=self.pdf_background_var,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=(theme.gap(1.5), 0))
        pdf_hint = ttk.Label(
            pdf,
            text=(
                "「跟随网页样式」＝与浏览器打印效果一致；自定义边距留空时用左边的预设，"
                "填了以它为准；页码范围留空表示全部页。这些设置只在导出 PDF 时生效。"
            ),
            style="CardMuted.TLabel",
            wraplength=theme.gap(106),
            justify="left",
        )
        pdf_hint.pack(fill="x", pady=(theme.gap(1), 0))

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(theme.gap(3), 0))
        ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(theme.gap(1), 0)
        )
        ttk.Button(buttons, text="保存设置", command=self._save).pack(side="right")
        self.bind("<Escape>", lambda _event: self.destroy())

    def _choose_cache(self) -> None:
        chosen = filedialog.askdirectory(title="选择缓存目录", parent=self)
        if chosen:
            self.cache_var.set(chosen)

    def _choose_browser(self) -> None:
        chosen = filedialog.askopenfilename(
            title="选择浏览器可执行文件",
            parent=self,
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
        )
        if chosen:
            self.browser_var.set(chosen)

    def _save(self) -> None:
        from .settings import DEFAULT_RETRIES, DEFAULT_THROTTLE, DEFAULT_TIMEOUT

        settings = self.settings
        settings.proxy = self.proxy_var.get().strip()
        settings.use_cache = bool(self.use_cache_var.get())
        settings.cache_dir = self.cache_var.get().strip()
        settings.filename_template = self.template_var.get().strip()
        settings.pdf_browser = self.browser_var.get().strip()
        # 导出的正文字号：坏值（非数字、越界）保留原值，不把好设置抹掉。
        try:
            wanted = int(float(self.export_font_var.get()))
        except (TypeError, ValueError):
            wanted = settings.export_font_size
        if EXPORT_FONT_SIZE_MIN <= wanted <= EXPORT_FONT_SIZE_MAX:
            settings.export_font_size = wanted
        settings.skip_existing = bool(self.skip_existing_var.get())
        settings.merge_export = bool(self.merge_export_var.get())
        # PDF 页面：写回的都是 pdf_opts 认得的取值键；坏值保留原值（不把好设置抹掉）。
        settings.pdf_paper = _choice_key(
            pdf_opts.PAPER_LABELS, self._paper_keys, self.pdf_paper_var.get()
        )
        settings.pdf_orientation = _choice_key(
            pdf_opts.ORIENTATION_LABELS, self._orientation_keys, self.pdf_orientation_var.get()
        )
        settings.pdf_margin = _choice_key(
            pdf_opts.MARGIN_PRESETS, self._margin_keys, self.pdf_margin_var.get()
        )
        settings.pdf_margin_mm = _pdf_margin_mm_text(
            self.pdf_margin_mm_var.get(), settings.pdf_margin_mm
        )
        settings.pdf_scale = _pdf_scale_text(self.pdf_scale_var.get(), settings.pdf_scale)
        settings.pdf_page_ranges = _pdf_page_ranges_text(
            self.pdf_pages_var.get(), settings.pdf_page_ranges
        )
        settings.pdf_background = bool(self.pdf_background_var.get())

        def _num(raw: str, fallback: float, minimum: float) -> float:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return fallback
            return value if value >= minimum else fallback

        settings.timeout = _num(self.timeout_var.get(), DEFAULT_TIMEOUT, 1.0)
        settings.throttle = _num(self.throttle_var.get(), DEFAULT_THROTTLE, 0.0)
        try:
            settings.retries = max(0, min(10, int(float(self.retries_var.get()))))
        except (TypeError, ValueError):
            settings.retries = DEFAULT_RETRIES
        # 并发抓页：填坏了就沿用原值，不要静默变成 1（用户会以为设置没保存）。
        # 这里不吃 "2.5" 这类写法：Spinbox 里给的就是整数，带小数说明填错了，
        # 静默截成 2 反而让人以为存进去的是 2.5。
        try:
            settings.page_workers = max(
                1, min(PAGE_WORKERS_MAX, int(str(self.page_workers_var.get()).strip()))
            )
        except (TypeError, ValueError):
            pass

        # v0.13.53：把写盘结果记下来 —— 写不进去时外面那句「设置已保存」就是假话。
        self.saved = bool(settings.save())
        self.destroy()


class CookiePicker(tk.Toplevel):
    """从当前串第一页里挑选要筛选的饼干。"""

    def __init__(
        self,
        master: tk.Tk,
        counter: dict[str, int],
        po_hash: str,
        target_var: tk.StringVar,
    ) -> None:
        super().__init__(master)
        _set_dialog_appearance(self)
        self.target_var = target_var
        self.title("挑选饼干")
        self.geometry(f"{theme.gap(110)}x{theme.gap(110)}")
        self.minsize(theme.gap(95), theme.gap(90))
        self.transient(master)
        self.grab_set()

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="第一页出现的饼干", style="Section.TLabel").pack(
            anchor="w", pady=(0, theme.gap(2))
        )
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)
        ttk.Label(
            card.body,
            text="勾选后点「应用」，多个饼干会以空格分隔写入筛选框。",
            style="CardMuted.TLabel",
            justify="left",
        ).pack(anchor="w")

        buttons = ttk.Frame(card.body, style="Card.TFrame")
        buttons.pack(side="bottom", fill="x", pady=(theme.gap(2.5), 0))
        list_frame = ttk.Frame(card.body, style="Card.TFrame")
        list_frame.pack(fill="both", expand=True, pady=(theme.gap(2), 0))
        canvas = tk.Canvas(
            list_frame,
            bg=_PAL.surface,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
        )
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=_PAL.surface)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width - 2))
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))

        existing = set(target_var.get().replace(",", " ").split())
        self.vars: dict[str, tk.BooleanVar] = {}
        for cookie, count in sorted(counter.items(), key=lambda kv: -kv[1]):
            label = f"{cookie}（{count} 楼）"
            if cookie == po_hash:
                label += "  ← PO"
            var = tk.BooleanVar(value=cookie in existing)
            tk.Checkbutton(
                inner,
                text=label,
                variable=var,
                bg=_PAL.surface,
                activebackground=_PAL.surface_hover,
                fg=TEXT,
                activeforeground=TEXT,
                selectcolor=_PAL.accent_soft,
                highlightthickness=1,
                highlightbackground=CARD,
                highlightcolor=ACCENT,
                bd=0,
                anchor="w",
                font=SMALL_FONT,
            ).pack(anchor="w", padx=theme.gap(2), pady=theme.gap(0.5), fill="x")
            self.vars[cookie] = var

        cancel = ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy)
        apply = ttk.Button(buttons, text="应用", command=self._apply)
        select_all = ttk.Button(
            buttons, text="全选", style="Secondary.TButton", command=lambda: self._set_all(True)
        )
        clear = ttk.Button(
            buttons, text="全不选", style="Secondary.TButton", command=lambda: self._set_all(False)
        )
        fold_buttons_when_narrow(buttons, [select_all, clear], [cancel, apply])
        self.bind("<Escape>", lambda _event: self.destroy())

    def _set_all(self, value: bool) -> None:
        for var in self.vars.values():
            var.set(value)

    def _apply(self) -> None:
        chosen = [cookie for cookie, var in self.vars.items() if var.get()]
        self.target_var.set(" ".join(chosen))
        self.destroy()


class WatchDialog(tk.Toplevel):
    """监控串更新：列表管理 + 开关。"""

    def __init__(self, app: "App") -> None:
        super().__init__(app.root)
        _set_dialog_appearance(self)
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
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("提示", "请先选中一条要修改的监控。", parent=self)
            return
        chosen = str(selected[0])
        target = next((t for t in self.app.watch_targets if str(id(t)) == chosen), None)
        if target is None:
            return
        WatchEditDialog(self, target)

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
        self.app.check_watch_once()
        self.status_var.set("已触发一次检查，结果见主窗口日志。")

    def _sync_toggle(self) -> None:
        if not self.winfo_exists():
            return
        watching = self.app._watching
        self.toggle_button.config(
            text="停止监控" if watching else "开始监控",
            style="Secondary.TButton" if watching else "TButton",
        )
        self.status_label.configure(style="Accent.TLabel" if watching else "Muted.TLabel")
        state = "监控进行中" if self.app._watching else "监控未启动"
        self.status_var.set(state)
        self.title(f"监控串更新 · {state}")

    def _poll(self) -> None:
        # 不消费共享队列：主窗口负责把结果写进日志，这里只刷新状态列。
        if not self.winfo_exists():
            return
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
        super().__init__(dialog)
        _set_dialog_appearance(self)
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
        self._image_mode_keys = list(IMAGE_MODE_KEYS)
        self.image_box = ttk.Combobox(
            form,
            state="readonly",
            values=list(IMAGE_MODE_LABELS),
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
            pages_row, text=MAX_PAGES_HINT, style="CardMuted.TLabel"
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
        wrap_to_width(note, minimum=theme.gap(60))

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
        index = self.format_box.current()
        format_key = self._format_keys[index] if index >= 0 else "html"
        enabled = format_key in IMAGE_MODE_FORMATS
        keys, labels = image_mode_options(format_key)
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


class SelftestDialog(tk.Toplevel):
    """环境自检：把「当前环境上哪里不对劲」摊开给用户看。

    先跑本机那几项（不联网、不改任何东西），用户点了才去测接口 —— 断网时
    本机结论照样有用，不该被联网那一步拖住。
    """

    def __init__(self, app: "App") -> None:
        super().__init__(app.root)
        _set_dialog_appearance(self)
        self.app = app
        # 浏览器那一项在后台线程里跑，结果经由这个队列回到主线程
        # （Tk 不能在别的线程里动）。
        self._browser_queue: queue.Queue = queue.Queue()
        self._browser_busy = False
        self.title("环境自检")
        # 卡片用 stretch=True 撑满窗口，文本区跟着长；这里给个初始大小即可，
        # 用户拉大拉小都能用。620 高时报告一趟看得完。
        self.geometry(f"{theme.gap(165)}x{theme.gap(155)}")
        # 最小高度要装得下窄窗口时折成两行的按钮排（实际运行环境量过：520 宽时
        # 报告区顶部到 349，两行按钮要 74，再加卡片下边距 —— 400 高会把
        # 「复制结果」「关闭」切掉，460 刚好留出余量）。
        self.minsize(theme.gap(130), theme.gap(115))
        self.transient(app.root)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(2)))
        outer.pack(fill="both", expand=True)
        # stretch=True：让卡片里的文本区长到窗口底部，而不是只占「请求高度」
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)

        SectionHeading(card.body, "环境自检").pack(fill="x")
        # 先给一个保守的 wraplength：说明文字要是按整句宽度申请空间，
        # 卡片会跟着变宽，窗口反而被顶到屏幕外（实际运行中就是右侧被裁掉）。
        self.intro = ttk.Label(
            card.body,
            text="查本机：配置与缓存目录、导出目录、浏览器、导出格式。"
            "只读不动，不会改你的设置。"
            "「试浏览器」会真的启动一次浏览器（临时资料目录，试完就关，"
            "不碰你自己的登录状态），用来回答「用浏览器登录为什么点不动」。",
            style="CardMuted.TLabel",
            justify="left",
            wraplength=theme.gap(115),
        )
        self.intro.pack(anchor="w", fill="x", pady=(theme.gap(1), 0))
        wrap_to_width(self.intro, minimum=theme.gap(65))

        row = ttk.Frame(card.body, style="Card.TFrame")
        row.pack(side="bottom", fill="x", pady=(theme.gap(2), 0))
        # 五个按钮一行要 559 px，而这个窗口最小宽度是 520：交给
        # fold_buttons_when_narrow 决定是排一行还是把后两个折到第二行。
        restart_button = ttk.Button(
            row, text="重新自检", style="Secondary.TButton", command=self._run_local
        )
        # 联网检查单独一个按钮：它会真的去请求接口，慢的时候要等好几秒
        self.net_button = ttk.Button(row, text="检查联网", command=self._run_network)
        # 浏览器能不能起来是另一回事：真的把浏览器启一次，慢的时候十几秒
        self.browser_button = ttk.Button(
            row, text="试浏览器", command=self._run_browser_check
        )
        copy_button = ttk.Button(
            row, text="复制结果", style="Ghost.TButton", command=self._copy
        )
        close_button = ttk.Button(
            row, text="关闭", style="Secondary.TButton", command=self.destroy
        )
        fold_buttons_when_narrow(
            row,
            [restart_button, self.net_button, self.browser_button],
            [copy_button, close_button],
        )

        self.status_var = tk.StringVar(value="")
        # 状态那行也会写长句子（「已复制到剪贴板，可以直接贴给别人看。」、
        # 试浏览器的进度），同样跟着窗口宽度换行。
        self.status_label = ttk.Label(
            card.body,
            textvariable=self.status_var,
            style="CardMuted.TLabel",
            justify="left",
            wraplength=theme.gap(115),
        )
        self.status_label.pack(side="bottom", anchor="w", fill="x", pady=(theme.gap(1.5), 0))
        wrap_to_width(self.status_label, minimum=theme.gap(65))

        box = ttk.Frame(card.body, style="Card.TFrame")
        box.pack(fill="both", expand=True, pady=(theme.gap(2), 0))
        scrollbar = ttk.Scrollbar(box, orient="vertical")
        scrollbar.pack(side="right", fill="y")
        self.text = tk.Text(
            box,
            wrap="word",
            height=16,
            state="disabled",
            background=_PAL.surface_sunken,
            fg=TEXT,
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            font=MONO_FONT,
            spacing2=theme.gap(0.5),
            spacing3=theme.gap(0.5),
            selectbackground=_PAL.accent_soft,
            selectforeground=TEXT,
            padx=theme.gap(2),
            pady=theme.gap(1.5),
            yscrollcommand=scrollbar.set,
        )
        self.text.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=self.text.yview)
        self._add_context_menu(self.text)

        self._run_local()

    # ---------- 动作 ----------

    def _append(self, text: str) -> None:
        self.text.configure(state="normal")
        self.text.insert("end", text.rstrip("\n") + "\n")
        self.text.see("end")
        self.text.configure(state="disabled")

    def _clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def _run_local(self) -> None:
        from . import preflight

        self._clear()
        for line in preflight.environment_lines():
            self._append(line)
        self._append("")
        report = preflight.run_local_checks()
        self._append(report.render())
        # 重填之后回到开头：不清的话会停在先前批次的滚动位置，
        # 实际运行环境截图里就出现过「第一行被顶上去看不见」（2026-10-01）。
        self.text.see("1.0")
        self.app.log(f"环境自检：{report.summary()}")

    def _run_network(self) -> None:
        from . import preflight

        self.status_var.set("正在检查联网…")
        self.net_button.state(["disabled"])
        self.update_idletasks()
        try:
            checks = preflight.run_network_checks()
        except Exception as exc:  # noqa: BLE001 —— 自检自己出问题也要说人话
            self._append(f"[不行] 联网检查本身出错了：{type(exc).__name__}: {exc}")
        else:
            self._append("")
            for check in checks:
                self._append(check.line())
        finally:
            self.status_var.set("")
            self.net_button.state(["!disabled"])
        self.app.log("环境自检：联网那两项已经测过。")

    def _run_browser_check(self) -> None:
        """真的把浏览器启一次，回答「实际起不起得来」。

        「环境自检」里的浏览器那一项只看得到「装没装」；装了却一起来就被安全
        软件拦下时，用户点「用浏览器登录」只会看到失败。这一项把那句话补上：
        启动、等调试端口、问一句，然后立刻关掉（临时资料目录，不碰用户的登录
        状态）。费时以秒计，所以放后台线程，主线程只轮询结果。
        """
        if self._browser_busy:
            return
        from . import browser_check

        self._clear()
        self._append("正在试浏览器：要真的启动一次，慢的时候十几秒。")
        self._append("")
        self._browser_busy = True
        self.browser_button.state(["disabled"])
        self.status_var.set("正在试浏览器…")
        # 设置里指定了浏览器就试那个（和「用浏览器登录」同一套挑选逻辑）；
        # 取不到设置（测试里的替身）就留空，交给自动挑选。
        settings = getattr(self.app, "settings", None)
        explicit = getattr(settings, "pdf_browser", "") or ""

        def work() -> None:
            def progress(message: str) -> None:
                self._browser_queue.put(("progress", message))

            try:
                report = browser_check.check_all(explicit or "", progress=progress)
            except Exception as exc:  # noqa: BLE001 —— 探测自己出错也要说人话
                self._browser_queue.put(
                    ("error", f"{type(exc).__name__}: {exc}")
                )
            else:
                self._browser_queue.put(("done", report))

        threading.Thread(target=work, daemon=True).start()
        self._schedule_browser_poll()

    def _schedule_browser_poll(self) -> None:
        """排下一轮轮询；窗口已经关掉就安静收摊（后台线程仍在跑，随进程结束）。"""
        try:
            self.after(BROWSER_UI_POLL_MS, self._poll_browser_check)
        except tk.TclError:  # pragma: no cover - 窗口在探测途中被关掉
            self._browser_busy = False

    def _poll_browser_check(self) -> None:
        if not self._browser_busy:
            return
        try:
            kind, payload = self._browser_queue.get_nowait()
        except queue.Empty:
            self._schedule_browser_poll()
            return
        if kind == "progress":
            # 进度只更新右下角那行状态，正文留给结论
            self.status_var.set(str(payload))
            self._schedule_browser_poll()
            return
        self._browser_busy = False
        self.browser_button.state(["!disabled"])
        self.status_var.set("")
        if kind == "error":
            self._append(f"[不行] 试浏览器这步自己出错了：{payload}")
            self.app.log("环境自检：试浏览器那步出错了。")
            return
        report = payload
        self._append(report.render())
        self.text.see("end")
        if report.ok:
            good = report.first_ok()
            name = good.name if good is not None else "浏览器"
            self.app.log(f"环境自检：浏览器可以用（{name}）——「用浏览器登录」这条路是通的。")
        else:
            self.app.log("环境自检：本机的浏览器都起不来，「用浏览器登录」暂时用不了。")

    def _copy(self) -> None:
        text = self.text.get("1.0", "end").strip()
        if not text:
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.status_var.set("已复制到剪贴板，可以直接贴给别人看。")

    def _add_context_menu(self, widget: tk.Text) -> None:
        menu = _dialog_menu(widget)
        menu.add_command(label="复制", command=lambda: widget.event_generate("<<Copy>>"))
        menu.add_separator()
        menu.add_command(label="全选", command=lambda: widget.event_generate("<<SelectAll>>"))
        widget.bind("<Button-3>", lambda event: menu.tk_popup(event.x_root, event.y_root))


def _spawn(command: list[str]) -> None:
    """拉起一个独立进程：不等它、不接管它的输出。

    ``explorer`` 无论开没开成都会立刻返回、退出码也不可信，所以「实际打开了没有」
    只能看它有没有抛异常 —— 抛了才轮到下一次尝试。
    """
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(command, close_fds=True, creationflags=flags)



def _log_tone(message: str) -> str:
    """按日志首句分类，保留可复制的原始文字。"""
    summary = message.strip().split("：", 1)[0]
    if not summary.startswith(("重试", "没有失败")) and any(
        word in summary for word in ("失败", "出错", "异常", "建不出来")
    ):
        return "danger"
    if summary.startswith(("警告", "提示", "已取消", "超时")) or any(
        word in summary for word in ("限流", "缺页", "没能抓全", "未登录")
    ):
        return "warn"
    if summary.startswith(("已保存", "完成", "导出完成", "全部处理完毕")) or any(
        word in summary for word in ("成功", "已保存", "已清空")
    ):
        return "ok"
    return "info"


class App:
    def __init__(self, root: tk.Tk, *, settings: AppSettings | None = None) -> None:
        self.root = root
        # v0.17.3：子窗口（BrowserLoginDialog）靠 master.app 找到主窗口，登记进
        # _login_dialogs 才有机会在主窗口被关掉时走正常收尾（见 on_close）。
        root.app = self
        resolve_fonts(root)
        self.settings = settings if settings is not None else AppSettings.load()
        # 界面字号比例也要在第一笔画下去之前定下来：尺寸都由 theme.font()/mono()
        # 乘好比例再交给控件，等窗口建好再改就只能重建界面了（见 switch_font_scale）。
        self._font_scale = theme.set_font_scale(self.settings.ui_font_scale)
        # 配色要在画任何控件之前定下来：ttk 样式归 apply_theme，
        # 模块级的颜色别名归 refresh_colors（自绘卡片/文本域走的是后者）。
        self._theme_name = theme.palette(self.settings.theme_name).name
        self.style = apply_theme(root, theme.palette(self._theme_name))
        refresh_colors()
        # 字体别名同样要在第一笔画下去之前定下来：模块级 MONO_FONT 等是
        # 导入期算的（那时还没窗口，探不到真实字族），要等有了 root 才准。
        refresh_fonts(root)
        root.configure(bg=BG)
        self.client = XdaoClient(
            timeout=self.settings.timeout,
            retries=self.settings.retries,
            proxy=self.settings.proxy or None,
            throttle=self.settings.throttle,
        )
        if self.settings.userhash:
            self.client.set_userhash(self.settings.userhash)

        self._export_queue: queue.Queue = queue.Queue()
        self._exporting = False
        #: 关窗已经开始了吗（v0.17.3，见 on_close）：防止连点两下 × 重复收尾。
        self._closing = False
        #: 还开着的「用浏览器登录」子窗口（v0.17.3）：主窗口被关掉时要挨个取消，
        #: 否则它们的后台线程和浏览器进程会被直接带走、留下孤儿窗。
        self._login_dialogs: list[BrowserLoginDialog] = []
        # 当前批次导出的停止位：点「取消导出」时举起来，抓取层与导出器都会看它。
        self._export_stop: threading.Event | None = None
        self._last_failed: list[str] = []
        # 低频筛选与范围默认收起；换肤/字号重建时保留用户当前选择。
        self._advanced_options_open = bool(
            self.settings.include_hashes or self.settings.max_pages or self.settings.until_thread_id
        )
        self._error_cursor = "1.0"
        # 本次导出真正用的目录（prepare_export_dir 的结果），收尾提示要用
        self._output_dir = ""
        # 用户在「更改…」里亲手选过导出目录吗。选过就尊重他的选择（只报错、不换地方），
        # 没选过（用配置里的默认值）才允许导出时自动改到能写的位置。
        # 放在进入主循环之前赋值，start() 永远晚于它执行。
        self._dir_pinned = False
        self._cookie_queue: queue.Queue = queue.Queue()

        # 监控状态
        self.watch_targets: list[WatchTarget] = [
            WatchTarget.from_dict(d)
            for d in self.settings.watch_targets
            if d.get("url_or_id")
        ]
        self.watch_queue: queue.Queue = queue.Queue()
        self._watching = False
        self._watch_stop: threading.Event | None = None
        # 桌面通知在主线程（_poll_watch）里发，这样通知失败也不会影响监控线程
        self._watch_notifier: Notifier | None = None
        self._watch_dialog: WatchDialog | None = None
        self._selftest_dialog: SelftestDialog | None = None
        # 新版本检查的结果（后台线程查完，主线程读）
        self._update_result: object | None = None
        self._update_button: ttk.Button | None = None
        self._checking_update = False
        self._update_queue: queue.Queue = queue.Queue()
        # 一键升级期间的状态（升级包下载、自检、换文件都走同一条队列回报）
        self._upgrading = False
        self._upgrade_spawned = False
        self._upgrade_queue: queue.Queue = queue.Queue()
        # 切换主题时旧控件会被销毁，这里记住本次实例出来的控件，便于重建
        self._widget_roots: list[tk.Misc] = []

        # 窗口标题的真源是 xdao/appinfo.WINDOW_TITLE：tools/gui_probe.py 就是拿它
        # 核对「主窗口实际起没起来」的，两处不许各写一份字面量。
        root.title(WINDOW_TITLE)
        root.geometry("%dx%d" % self._scaled_window_size(1060, 760))
        root.minsize(*self._scaled_window_size(940, 680))

        self._build_ui()
        self.refresh_cache_info()
        self.log("就绪。填入串网址后点「开始导出」。")
        self._schedule_maintenance()

    def _schedule_maintenance(self) -> None:
        """预览窗口可以省略更新检查和磁盘清理。"""
        # 启动后悄悄问一次「有没有新版本」：查到了只写一行日志，不弹窗打扰。
        self.root.after(1200, lambda: self.check_update(silent=True))
        # 上次升级换下来的旧目录（<名字>.old-<时间戳>）留一天就够了，同时清掉。
        # 放在后台线程里：列目录、删目录都不该拖慢启动。
        threading.Thread(target=self._cleanup_old_backups, daemon=True).start()
        # 上一版（以及被强杀的那几次）可能把临时资料目录留在 %TEMP% 里：那次登录
        # 窗口用的资料目录一次就是几十上百 MB，攒起来很可观。启动后在后台扫掉旧的，
        # 还有浏览器开着的、或者刚建出来的，一律不碰（判据见 browser_login 里那个函数）。
        threading.Thread(target=self._sweep_temp_profiles, daemon=True).start()
        # 刚升级完的那一次，帮手自己住在暂存目录里、删不掉自己，于是留了个记号；
        # 等老进程（连同帮手）彻底走人之后再收，所以晚几秒、也在后台线程里做。
        self.root.after(3000, lambda: threading.Thread(
            target=self._cleanup_staging_leftovers, daemon=True).start())

    def _cleanup_old_backups(self) -> None:
        try:
            from . import updater

            updater.cleanup_backups()
        except Exception:  # noqa: BLE001 —— 清不干净也不该影响启动
            pass

    def _sweep_temp_profiles(self) -> None:
        """扫掉以前留下的浏览器资料目录（登录窗口、自检各一份）。

        两处：``%TEMP%`` 下的临时资料目录，以及配置目录下那族备用目录
        （``browser-profile-<PID>-<时间戳>``，v0.13.39 起 —— 以前它只记 %TEMP% 那一族，
        配置目录这一族就成了没人收的垃圾，实际运行中留下过两个 5.6MB / 6.3MB 的空壳）。
        程序被强杀时没人收尾，那些目录会一直留着；正常路径由
        ``LoginBrowser.cleanup_temp_profile()`` 当场删掉。放后台线程里做：
        要列目录，还要挨个问一次调试端口。
        """
        try:
            from . import browser_login

            browser_login.sweep_stale_temp_profiles()
            profile = browser_login.user_data_dir(Path(self.settings.config_path).parent)
            browser_login.sweep_stale_fallback_profiles(profile)
            # v0.17.3：先前批次程序退出时留下的**孤儿窗口**（程序没了、浏览器还开着，
            # 实际运行环境 2026-10-18 那扇 598 MB 的 Edge 就是它）也在这里收掉：清临时/备用
            # 目录，其中罐里有 userhash 的（用户真登过的窗）一律留着不碰。
            browser_login.sweep_orphan_profiles(profile)
        except Exception:  # noqa: BLE001 —— 清不干净也不该影响启动
            pass

    def _cleanup_staging_leftovers(self) -> None:
        try:
            from . import updater

            # 帮手这会儿可能还没走（它要等老进程、还要启动项目），所以隔几秒再试几次。
            updater.cleanup_staging_leftovers_at_startup()
        except Exception:  # noqa: BLE001 —— 同上，删不掉就算了
            pass

    # ---------- 主题 ----------

    def _remember_theme_widget(self, widget: tk.Misc) -> None:
        self._widget_roots.append(widget)

    def _build_ui(self, log_text: str = "", log_tags: dict[str, tuple] | None = None) -> None:
        """按当前配色把整个界面画一遍（切换主题时也会再调一次）。

        颜色别名在模块级别，控件在创建时就把颜色烘进去了，所以换肤不能
        只改 ``theme.PALETTE``：必须销毁旧控件、按新配色重画。用户填过的
        串网址、日志正文等状态存在 ``StringVar``/文本里，由调用方传进来。
        """
        outer = ttk.Frame(self.root, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, minsize=theme.settings_column_width())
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
        self.sync_theme_selector()
        self.sync_font_selector()
        self.refresh_watch_status()

    def _log_color_ranges(self) -> dict[str, tuple]:
        return {
            tag: tuple(str(index) for index in self.log_text.tag_ranges(tag))
            for tag in ("time", "info", "ok", "warn", "danger")
        }

    def switch_theme(self, name: str, *, persist: bool = True) -> bool:
        """换配色并立刻重画界面。返回是否真的换了（同一个主题返回 False）。

        导出/监控正在跑时**不要**调它：工作线程还在往旧控件投递消息，中途重建
        界面容易丢一条进度或弹一半的对话框（``_poll_export`` 还在按旧控件刷进度）。
        这条判断在 :meth:`_on_theme_selected` 里做（那里能提示用户）。
        """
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
        self.style = apply_theme(self.root, palette)
        # 旧配色对象要在 refresh_colors() 之前拿到：那一步会把 _PAL 换成新的，
        # 之后再拿"旧色"就只能拿到新色，对话框迁移会整个失效。
        previous = _PAL
        refresh_colors()
        self.root.configure(bg=BG)
        # 已打开的对话框不在重建范围内，单独迁移它们的颜色
        refresh_open_dialogs(self.root, previous, palette)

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
        var = getattr(self, "_theme_var", None)
        if var is not None and var.get() != self._theme_name:
            var.set(self._theme_name)
        label_var = getattr(self, "_theme_label_var", None)
        label = THEME_LABELS.get(self._theme_name, self._theme_name)
        if label_var is not None and label_var.get() != label:
            label_var.set(label)

    def _on_theme_label_selected(self, _event: object = None) -> None:
        """下拉框里选的是中文名：先换回 light / dark 写进 ``_theme_var``，再走原来的切换逻辑。"""
        label_var = getattr(self, "_theme_label_var", None)
        var = getattr(self, "_theme_var", None)
        if label_var is None or var is None:
            return
        chosen = label_var.get()
        name = next((key for key, text in THEME_LABELS.items() if text == chosen), chosen)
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
        refresh_fonts(self.root)
        self.style = apply_theme(self.root, theme.palette(self._theme_name))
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
        """顶栏：标题 + 一句话说明 + 状态胶囊 + 三个入口按钮。"""
        header = ttk.Frame(parent)
        # 顶栏与下方两栏之间留 8px，与两栏之间、卡片之间的间距同一档。
        # 别再加大：1028x728（1366x768 屏幕把窗口夹小后的尺寸）下左栏只剩几像素余量。
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, theme.gap(2)))
        header.columnconfigure(0, weight=1)

        title_box = ttk.Frame(header)
        title_box.grid(row=0, column=0, sticky="w")
        ttk.Label(title_box, text=WINDOW_TITLE, style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            title_box,
            text="串文导出、断点续传与更新监控",
            style="Faint.TLabel",
        ).pack(anchor="w", pady=(theme.gap(0.25), 0))

        actions = ttk.Frame(header)
        actions.grid(row=0, column=1, sticky="e")
        ttk.Button(
            actions, text="登录 / 设置饼干", style="Ghost.TButton", command=self.open_login
        ).pack(side="left")
        ttk.Button(actions, text="设置", style="Ghost.TButton", command=self.open_settings).pack(
            side="left", padx=(theme.gap(0.5), 0)
        )
        ttk.Button(
            actions, text="监控串更新", style="Secondary.TButton", command=self.open_watch
        ).pack(side="left", padx=(theme.gap(1), 0))
        # 入口按钮与两个外观开关之间留一道竖线，分开「做事」与「看起来怎样」两组。
        Divider(actions, orient="vertical").pack(
            side="left", fill="y", padx=(theme.gap(2.5), theme.gap(1)), pady=theme.gap(1)
        )

        # 配色开关：立即生效（重建界面），不忙的时候才允许切。
        # 显示中文名，``_theme_var`` 里仍是 light / dark（切换逻辑与配置都认它）。
        ttk.Label(actions, text="配色", style="Faint.TLabel").pack(
            side="left", padx=(theme.gap(1.5), theme.gap(1))
        )
        self._theme_var = tk.StringVar(value=self._theme_name)
        self._theme_label_var = tk.StringVar(value=THEME_LABELS.get(self._theme_name, self._theme_name))
        theme_box = ttk.Combobox(
            actions,
            textvariable=self._theme_label_var,
            values=[THEME_LABELS.get(theme.palette(key).name, key) for key in theme.PALETTES],
            state="readonly",
            width=5,
        )
        theme_box.pack(side="left")
        theme_box.bind("<<ComboboxSelected>>", self._on_theme_label_selected)

        # 字号开关：和配色一样是"改了立刻重建界面"，忙的时候不让切。
        # 档位存在 theme.FONT_SCALE_CHOICES —— 那里是界面字号的唯一真源。
        ttk.Label(actions, text="字号", style="Faint.TLabel").pack(
            side="left", padx=(theme.gap(2), theme.gap(1))
        )
        self._font_scale_var = tk.StringVar(value=theme.font_scale_label())
        font_box = ttk.Combobox(
            actions,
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

        status_row = ttk.Frame(header)
        status_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(theme.gap(1.25), 0))
        self.status_var = tk.StringVar(value="已登录" if self.settings.userhash else "未登录")
        self.status_pill = StatusPill(
            status_row,
            self.status_var.get(),
            tone="ok" if self.settings.userhash else "muted",
        )
        self.status_pill.pack(side="left")
        # 登录状态在弹窗里改，这里不重复造按钮，只留提示
        ttk.Label(
            status_row,
            text="登录后才能在受限版块里看帖；只看公开串可以不登录。",
            style="Faint.TLabel",
        ).pack(side="left", padx=(theme.gap(2), 0))

        self.watch_status_var = tk.StringVar(value="")
        self.watch_pill = StatusPill(status_row, "", tone="accent")
        ttk.Label(status_row, textvariable=self.watch_status_var, style="Faint.TLabel").pack(
            side="right"
        )

    def _build_settings_column(self, parent: ttk.Frame) -> None:
        """左栏：输入串 → 抓取选项 → 导出目录 → 开始按钮 → 进度。

        窗口太矮时左栏可以滚动（小屏笔记本上 1366x768 很常见），
        所以内容放在 :meth:`_scroll_area` 里，而不是直接挂在 ``parent`` 上。
        """
        column = ttk.Frame(parent, width=theme.settings_column_width())
        column.grid(row=1, column=0, sticky="nsew", padx=(0, theme.gap(2)))
        column.pack_propagate(False)  # 见 theme.SETTINGS_COLUMN_WIDTH 的注释
        column.columnconfigure(0, weight=1)
        column.rowconfigure(0, weight=1)

        inner = self._scroll_area(column)
        inner.columnconfigure(0, weight=1)

        # 输入和抓取范围
        input_card = Card(inner, padding=theme.gap(2.5))
        input_card.grid(row=0, column=0, sticky="ew")
        SectionHeading(input_card.body, "输入与导出选项", "每行输入一个串网址或串号").pack(
            fill="x"
        )
        # 文本框旁边带一个「从文件…」：一次要导几十个串时粘贴很别扭（清单常常是
        # 攒了好几天的）。跟文本框放同一行只是为了省高度——左栏在最小窗口
        # （940x680）下没有多余的一行可用。
        urls_row = ttk.Frame(input_card.body, style="Card.TFrame")
        urls_row.pack(fill="x", pady=(theme.gap(1.25), 0))
        self.load_list_button = ttk.Button(
            urls_row,
            text="从文件…",
            style="Secondary.TButton",
            command=self.load_thread_list,
        )
        self.load_list_button.pack(side="right", anchor="n", padx=(theme.gap(1.25), 0))
        urls_field = FlatText(urls_row, height=4, font=BODY_FONT)
        urls_field.pack(side="left", fill="both", expand=True)
        self.urls_text = urls_field.text
        self._add_context_menu(self.urls_text)

        # 高频选择留在首屏；指定饼干与精细范围收进可展开区域。
        fields = ttk.Frame(input_card.body, style="Card.TFrame")
        fields.pack(fill="x", pady=(theme.gap(1.5), 0))
        fields.columnconfigure(1, weight=1)

        def field(parent: ttk.Frame, row: int, text: str) -> ttk.Frame:
            pady = (theme.gap(1), 0) if row else (0, 0)
            ttk.Label(parent, text=text, style="Card.TLabel").grid(
                row=row, column=0, sticky="w", padx=(0, theme.gap(2)), pady=pady
            )
            holder = ttk.Frame(parent, style="Card.TFrame")
            holder.grid(row=row, column=1, sticky="ew", pady=pady)
            return holder

        scope_row = field(fields, 0, "抓取范围")
        self.scope_var = tk.StringVar(value=self.settings.scope or "all")
        ttk.Radiobutton(
            scope_row, text="所有人发言", variable=self.scope_var, value="all",
            style="Segment.TRadiobutton",
        ).pack(side="left", padx=(0, theme.gap(0.5)))
        ttk.Radiobutton(
            scope_row, text="只抓 PO 发言", variable=self.scope_var, value="po",
            style="Segment.TRadiobutton",
        ).pack(side="left")

        Divider(fields).grid(
            row=1, column=0, columnspan=2, sticky="ew",
            pady=(theme.gap(1.5), theme.gap(0.5)),
        )
        format_row = field(fields, 2, "导出格式")
        self._format_keys = list(EXPORTERS.keys())
        self.format_box = ttk.Combobox(
            format_row,
            state="readonly",
            width=14,
            values=[name for name, _, _ in EXPORTERS.values()],
        )
        self.format_box.pack(side="left", padx=(0, theme.gap(1)))
        self.format_box.current(
            self._format_keys.index(self.settings.format_key)
            if self.settings.format_key in self._format_keys
            else 0
        )
        self.format_box.bind("<<ComboboxSelected>>", lambda _e: self._sync_image_mode())

        # 图片处理方式（HTML / PDF / EPUB 都认）。和格式放在同一行不挤占主动线。
        self.image_mode_frame = ttk.Frame(format_row, style="Card.TFrame")
        ttk.Label(self.image_mode_frame, text="图片", style="Card.TLabel").pack(side="left")
        self._image_mode_keys = ["embed", "url", "drop", "folder"]
        self.image_mode_box = ttk.Combobox(
            self.image_mode_frame,
            state="readonly",
            width=12,
            values=list(IMAGE_MODE_LABELS),
        )
        self.image_mode_box.pack(side="left", padx=(theme.gap(1), 0))
        self.image_mode_box.current(
            self._image_mode_keys.index(self.settings.image_mode)
            if self.settings.image_mode in self._image_mode_keys
            else 0
        )
        if self.current_format() in IMAGE_MODE_FORMATS:
            self.image_mode_frame.pack(side="left", padx=(theme.gap(2), 0))
        self._sync_image_mode()

        option_row = ttk.Frame(input_card.body, style="Card.TFrame")
        option_row.pack(fill="x", pady=(theme.gap(1), 0))
        self.use_cache_var = tk.BooleanVar(value=self.settings.use_cache)
        ttk.Checkbutton(
            option_row,
            text="本地缓存（断点续传）",
            variable=self.use_cache_var,
            style="Card.TCheckbutton",
        ).pack(side="left")
        self.notify_var = tk.BooleanVar(value=self.settings.notify)
        ttk.Checkbutton(
            option_row,
            text="监控时弹通知",
            variable=self.notify_var,
            style="Card.TCheckbutton",
        ).pack(side="left", padx=(theme.gap(2), 0))

        self._advanced_toggle_var = tk.StringVar()
        self._advanced_toggle = ttk.Button(
            fields,
            textvariable=self._advanced_toggle_var,
            style="Card.Ghost.TButton",
            command=self.toggle_advanced_options,
        )
        self._advanced_toggle.grid(row=3, column=0, columnspan=2, sticky="w", pady=(theme.gap(0.5), 0))
        advanced = ttk.Frame(fields, style="Card.TFrame")
        advanced.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(theme.gap(0.5), 0))
        advanced.columnconfigure(1, weight=1)

        cookie_row = field(advanced, 0, "指定饼干")
        self.hashes_var = tk.StringVar(value=self.settings.include_hashes)
        ttk.Entry(cookie_row, textvariable=self.hashes_var, width=12).pack(
            side="left", padx=(0, theme.gap(1))
        )
        self.pick_cookie_button = ttk.Button(
            cookie_row,
            text="从串中挑选…",
            style="Secondary.TButton",
            command=self.pick_cookies,
        )
        self.pick_cookie_button.pack(side="left")

        range_row = field(advanced, 1, "最多页数")
        self.max_pages_var = tk.StringVar(value=str(self.settings.max_pages or ""))
        ttk.Entry(range_row, textvariable=self.max_pages_var, width=6).pack(
            side="left", padx=(0, theme.gap(0.5))
        )
        ttk.Label(range_row, text=MAX_PAGES_UNIT, style="Card.TLabel").pack(side="left")
        ttk.Label(range_row, text="串号截止", style="Card.TLabel").pack(
            side="left", padx=(theme.gap(2), theme.gap(0.5))
        )
        self.until_thread_var = tk.StringVar(value=self.settings.until_thread_id or "")
        ttk.Entry(range_row, textvariable=self.until_thread_var, width=14).pack(side="left")
        ttk.Label(range_row, text=UNTIL_THREAD_ID_UNIT, style="CardFaint.TLabel").pack(
            side="left", padx=(theme.gap(0.5), 0)
        )
        self.range_hint = ttk.Label(
            advanced,
            text=MAX_PAGES_HINT + UNTIL_THREAD_ID_HINT,
            style="CardFaint.TLabel",
            justify="left",
        )
        self.range_hint.grid(row=2, column=1, sticky="ew", pady=(theme.gap(0.5), 0))
        wrap_to_width(self.range_hint, minimum=200)
        self._advanced_panel = advanced
        for var in (self.hashes_var, self.max_pages_var, self.until_thread_var):
            var.trace_add("write", self._update_filter_label)
        self._sync_advanced_options()

        # 输出目录和缓存操作
        folder_card = Card(inner, padding=theme.gap(2.5))
        folder_card.grid(row=1, column=0, sticky="ew", pady=(theme.gap(2), 0))
        SectionHeading(folder_card.body, "导出目录", "选择成品的保存位置").pack(fill="x")
        self.output_var = tk.StringVar(
            value=self.settings.output_dir or str(Path.home() / "Documents" / "X岛备份")
        )
        folder_row = ttk.Frame(folder_card.body, style="Card.TFrame")
        folder_row.pack(fill="x", pady=(theme.gap(1.25), 0))
        ttk.Entry(folder_row, textvariable=self.output_var).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(
            folder_row, text="更改…", style="Secondary.TButton", command=self.choose_folder
        ).pack(side="left", padx=(theme.gap(1), 0))

        cache_row = ttk.Frame(folder_card.body, style="Card.TFrame")
        cache_row.pack(fill="x", pady=(theme.gap(1), 0))
        self.cache_info_var = tk.StringVar(value=self.cache_info_var.get() if hasattr(self, "cache_info_var") else "")
        # 按钮先 pack：右边那块位置先占住。这一行在窄窗口里放不下「整句缓存信息
        # + 两个按钮」，要是先放标签，它会吃掉整行，把两个按钮挤到卡片外面
        # （实际运行环境 940 宽时就是这样，「打开目录」「清空缓存」都看不见、点不到）。
        cache_buttons = ttk.Frame(cache_row, style="Card.TFrame")
        cache_buttons.pack(side="right")
        ttk.Button(
            cache_buttons, text="打开目录", style="Secondary.TButton", command=self.open_folder
        ).pack(side="right")
        ttk.Button(
            cache_buttons,
            text="清空缓存",
            style="Card.Ghost.TButton",
            command=self.clear_cache,
        ).pack(side="right", padx=(0, theme.gap(1)))
        # 剩下的宽度才是标签的：给它一个保守的初始换行宽度，再跟着实际宽度走，
        # 缓存目录再长也能整个看到（换行，而不是被切掉）。
        self.cache_label = ttk.Label(
            cache_row,
            textvariable=self.cache_info_var,
            style="CardFaint.TLabel",
            justify="left",
            wraplength=theme.gap(50),
        )
        self.cache_label.pack(side="left", fill="x", expand=True)
        wrap_to_width(self.cache_label, minimum=160)

        # 固定操作栏独立于滚动区。
        footer = ttk.Frame(column)
        footer.grid(row=1, column=0, sticky="ew", pady=(theme.gap(2), 0))
        button_row = ttk.Frame(footer)
        button_row.pack(fill="x")
        self.start_button = ttk.Button(button_row, text="开始导出", command=self.start)
        self.start_button.pack(side="left", fill="x", expand=True)
        self.retry_button = ttk.Button(
            button_row,
            text="重试失败项",
            style="Secondary.TButton",
            command=self.retry_failed,
            state="normal" if self._last_failed else "disabled",
        )
        self.retry_button.pack(side="left", padx=(theme.gap(1), 0))

    def _scroll_area(self, parent: ttk.Frame) -> ttk.Frame:
        """造一个"装不下就滚动"的纵向容器，返回可往里塞内容的内层 Frame。

        用法：``inner = self._scroll_area(column)``，然后往 ``inner`` 里 grid 内容。

        画布高度写死（不跟着内容走）是关键：``tk.Canvas`` 的"请求高度"会跟着
        内嵌窗口的实际高度跑，一旦跟着内容长高，父容器就会被撑成内容那么高，
        左边栏不再滚动、右边日志栏还会被挤成一条缝。高度固定后行为才可预期。

        用 ``grid`` 不用 ``pack``：调用方（左栏）的底部按钮区也是 ``grid`` 进来的，
        同一个容器里两种布局管理器各画各的 —— 曾经因此在最小窗口下把
        「开始导出」压在导出目录卡片上，缓存那一行永远看不到。``row=0`` 配
        ``column.rowconfigure(0, weight=1)`` 才能让滚动区真的让出底部按钮的高度。
        """
        holder = ttk.Frame(parent)
        holder.grid(row=0, column=0, sticky="nsew")
        canvas = tk.Canvas(
            holder,
            bg=BG,
            highlightthickness=0,
            borderwidth=0,
            takefocus=False,
            width=theme.settings_column_width(),
            height=theme.SETTINGS_VIEWPORT_HEIGHT,
        )
        canvas.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, anchor="nw", window=inner)
        canvas.configure(yscrollcommand=scroll.set)
        self._scroll_needed = False

        def sync(_event=None) -> None:
            width = canvas.winfo_width()
            height = canvas.winfo_height()
            content = inner.winfo_reqheight()
            if width > 1:
                canvas.itemconfigure(window, width=width)
            # 不给内容锁死高度，否则折叠区展开后 Tk 不会再发 Configure。
            # 画布只负责视口，额外空白用 scrollregion 补齐。
            canvas.configure(scrollregion=(0, 0, width, max(content, height)))
            needed = height > 1 and content > height + 1
            if needed != self._scroll_needed:
                self._scroll_needed = needed
                if needed:
                    scroll.pack(side="right", fill="y", before=canvas, padx=(theme.gap(1), 0))
                else:
                    scroll.pack_forget()

        def on_wheel(event: tk.Event) -> None:
            if self._scroll_needed:
                canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

        inner.bind("<Configure>", sync)
        canvas.bind("<Configure>", sync)
        canvas.bind("<MouseWheel>", on_wheel)
        return inner

    def _build_activity_card(self, parent: ttk.Frame) -> None:
        """右栏的任务摘要与日志各有独立高度，日志占满剩余空间。

        进度卡从上到下分四层：标题 + 阶段胶囊 → 大号百分比 + 「已完成 / 总数 · 约剩」→
        进度条 → 这一步在做什么。字号与颜色逐层减弱，扫一眼先看到「做到哪了」。
        两张卡的内边距与左栏卡片同为 ``gap(3)``，左右两栏的标题落在同一条缩进线上。
        """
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
        self._activity_pill = StatusPill(head, "", bg=CARD)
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
            pady=(0, _baseline_lift(metrics, font(theme.SIZE_METRIC, bold=True), SMALL_FONT)),
        )
        self.progress_bar = ModernProgress(activity.body)
        self.progress_bar.configure(bg=CARD)
        self.progress_bar.pack(fill="x")
        self.progress_var = tk.StringVar(value="等待开始")
        self._activity_detail = ttk.Label(
            activity.body, style="CardFaint.TLabel", justify="left", wraplength=theme.gap(45)
        )
        self._activity_detail.pack(fill="x", pady=(theme.gap(1.5), 0))
        wrap_to_width(self._activity_detail, minimum=160)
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
            background=_PAL.surface_sunken, fg=TEXT,
            relief="flat", borderwidth=0, highlightthickness=1,
            highlightbackground=BORDER, highlightcolor=ACCENT, font=MONO_FONT,
            padx=theme.gap(2), pady=theme.gap(1.5),
            spacing1=theme.gap(0.5), spacing3=theme.gap(0.5),
            selectbackground=_PAL.accent_soft, selectforeground=TEXT,
            takefocus=True, wrap="char", yscrollcommand=scrollbar.set,
        )
        scrollbar.configure(command=self.log_text.yview)
        # 时间戳退到最弱的一档：一屏几十行，每行开头那串数字不该比内容还抢眼。
        for tag, color in (
            ("time", _PAL.faint), ("info", TEXT), ("ok", _PAL.ok),
            ("warn", _PAL.warn), ("danger", _PAL.danger),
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
        try:
            available = self.log_text.master.winfo_height() - theme.gap(3)
            linespace = int(self.log_text.tk.call("font", "metrics", MONO_FONT, "-linespace"))
        except (tk.TclError, TypeError, ValueError):
            return
        if available > 0 and linespace > 0:
            lines = max(1, available // (linespace + 2 * theme.gap(0.5)))
            if int(self.log_text.cget("height")) != lines:
                self.log_text.configure(height=lines)

    def _add_context_menu(self, widget: tk.Text) -> None:
        menu = _dialog_menu(widget)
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

    # ---------- 配置读写 ----------

    def current_format(self) -> str:
        index = self.format_box.current()
        if 0 <= index < len(self._format_keys):
            return self._format_keys[index]
        return "html"

    def current_image_mode(self) -> str:
        index = self.image_mode_box.current()
        if 0 <= index < len(self._image_mode_keys):
            return self._image_mode_keys[index]
        return "embed"

    def _log_image_mode_note(self) -> None:
        """「存到同名目录」只有 HTML 与 Markdown 能真落盘：其它格式按内嵌处理，日志里说一句。

        下拉框里四个选项对所有带图格式都露着（不按格式变来变去，好理解），
        所以选错了不报错，只在开跑时告诉用户这一次实际是怎么处理的。
        """
        if self.current_image_mode() == "folder" and self.current_format() not in (
            "html",
            "markdown",
        ):
            self.log("「存到同名目录」只对 HTML 与 Markdown 生效，这次按内嵌处理。")

    def _sync_advanced_options(self) -> None:
        """同步精细筛选区的可见状态与可读展开提示。"""
        panel = getattr(self, "_advanced_panel", None)
        if panel is None:
            return
        self._update_filter_label()
        if self._advanced_options_open:
            panel.grid()
        else:
            panel.grid_remove()

    def _update_filter_label(self, *_args) -> None:
        if self._advanced_options_open:
            label = "−  收起筛选与范围"
        else:
            active = [title for title, var in (
                ("指定饼干", self.hashes_var), ("页数", self.max_pages_var), ("截止串号", self.until_thread_var),
            ) if var.get().strip() not in ("", "0")]
            hint = "已启用 " + "、".join(active) if active else "指定饼干、页数、截止串号"
            label = f"+  筛选与范围  ·  {hint}"
        self._advanced_toggle_var.set(label)

    def toggle_advanced_options(self) -> None:
        """展开或收起低频筛选项；换肤或字号重绘时保留用户当前选择。"""
        self._advanced_options_open = not self._advanced_options_open
        self._sync_advanced_options()

    def _sync_image_mode(self) -> None:
        """图片模式对 HTML / PDF / EPUB 有意义：选它们时露出来，其它格式收起来。

        「存到同名目录」只在 HTML 与 Markdown 下露出来（见 :func:`image_mode_options`）：
        这两种格式真的能落盘同名目录，PDF 在内存里渲染、EPUB 是 zip，露出来也是白选。
        """
        format_key = self.current_format()
        enabled = format_key in IMAGE_MODE_FORMATS
        keys, labels = image_mode_options(format_key)
        current = self.current_image_mode()
        if current not in keys:
            # 换到不认「同名目录」的格式时自动退回「内嵌图片」，别留一个选中却不生效的值。
            current = "embed"
        self._image_mode_keys = keys
        self.image_mode_box.configure(values=labels, state="readonly" if enabled else "disabled")
        self.image_mode_box.current(keys.index(current))
        if not hasattr(self, "_scroll_needed"):
            return  # 界面还没搭完（构造过程中会调用一次）
        if enabled:
            self.image_mode_frame.pack(side="left", padx=(theme.gap(2), 0))
        else:
            self.image_mode_frame.pack_forget()

    def save_settings(self, *, loud: bool = False) -> bool:
        """存设置，并把「写不进去」这件事说出来（v0.13.53）。

        必须向调用方返回 :meth:`AppSettings.save` 的失败状态：它以前是
        ``except Exception: pass``，界面照样报「登录成功，饼干已保存。」—— 2026-10-11
        实际运行中就出现了「日志说保存成功、``config.json`` 两周没变、重启还要重新登录」
        这种自相矛盾。这里做成统一出口：第一次失败说一句（``loud=True`` 每次都说），
        省得每改一次界面元素就刷一行。
        """
        ok = bool(self.settings.save())
        if not ok and (loud or not getattr(self, "_settings_save_warned", False)):
            self._settings_save_warned = True
            self.log(
                f"设置没能写进 {self.settings.config_path} —— 这次的改动只在本次运行里有效，"
                "重启就没了。多半是这个目录写不进去（程序放在受限目录里、或被安全软件拦住）。"
            )
        return ok

    def parse_hashes(self) -> list[str]:
        return self.settings.parse_hashes(self.hashes_var.get())

    def max_pages_limit(self) -> int:
        """界面上填的页数上限；留空或 0 表示不限（0 就是抓取层的"不限"）。"""
        return _max_pages_text(self.max_pages_var.get())

    def until_thread_id(self) -> int | None:
        """界面上填的串号截止；留空表示不截止。取值从网址或纯数字里解析。"""
        return parse_thread_id(_until_thread_text(self.until_thread_var.get()) or None)

    def persist_prefs(self) -> None:
        self.settings.output_dir = self.output_var.get().strip() or None
        self.settings.scope = self.scope_var.get()
        self.settings.format_key = self.current_format()
        self.settings.include_hashes = self.hashes_var.get().strip()
        self.settings.use_cache = bool(self.use_cache_var.get())
        self.settings.notify = bool(self.notify_var.get())
        self.settings.image_mode = self.current_image_mode()
        # 导出范围也跟着存下来：下次打开程序还是这套范围，不用重填。
        self.settings.max_pages = _max_pages_text(self.max_pages_var.get())
        self.settings.until_thread_id = _until_thread_text(self.until_thread_var.get())
        self.save_settings()

    def persist_watch_targets(self) -> None:
        self.settings.watch_targets = [t.to_dict() for t in self.watch_targets]
        self.save_settings()

    def apply_settings_to_client(self) -> None:
        self.client.apply_config(self.settings)

    # ---------- 交互 ----------

    def show_login_state(self) -> None:
        """把「登没登录」写到左上角那个标上（v0.13.24）。

        这样实现的依据是：角标是 :class:`StatusPill`，它建出来的时候就把文字
        **抄**走了 —— 只改 ``status_var`` 它不会跟着变。曾出现的
        「日志说登录成功、左上角还写未登录」就是这里：``status_var`` 变了、标没变。
        凡是动 ``settings.userhash`` 的地方，都从这一个出口过。
        """
        logged_in = bool(self.settings.userhash)
        text = "已登录" if logged_in else "未登录"
        try:
            self.status_var.set(text)
        except tk.TclError:  # pragma: no cover - 窗口已经销毁
            return
        try:
            self.status_pill.set(text, tone="ok" if logged_in else "muted")
        except tk.TclError:  # pragma: no cover - 同上
            pass

    def open_login(self) -> None:
        try:
            dialog = LoginDialog(self.root, self.client, self.settings, app=self)
            self.root.wait_window(dialog)
            if dialog.userhash:
                self.settings.userhash = dialog.userhash
                saved = self.save_settings(loud=True)
                self.show_login_state()
                if saved:
                    self.log("登录成功，饼干已保存。")
                else:
                    messagebox.showwarning(
                        "饼干能用，但登录状态没存下来",
                        f"登录已经生效，可以正常导出了。\n\n但是设置写不进：\n{self.settings.config_path}\n\n"
                        "文件里存不下来这一条，重启程序要重新登录一次。"
                        "常见原因：程序所在的目录、或这个配置目录被限制写入"
                        "（被系统策略限制的程序目录、安全软件的受保护目录）。\n"
                        "把程序整个文件夹挪到不受限的位置（例如 D:\\X岛\\xdao-export-v*）通常就好了。",
                    )
        except XdaoError as exc:
            messagebox.showerror("无法打开登录页", str(exc))
        except Exception as exc:
            messagebox.showerror("登录出错", str(exc))

    def open_settings(self) -> None:
        dialog = SettingsDialog(self.root, self.settings)
        self.root.wait_window(dialog)
        if dialog.saved:
            self.apply_settings_to_client()
            self.refresh_cache_info()
            # v0.13.53：`dialog.saved` 现在只在真的写进了文件时为真；写不进去要在日志里
            # 说清楚（以前无论成败都写「设置已保存」，实际运行中骗过一次）。
            self.log(
                f"设置已保存：超时 {self.settings.timeout:g} 秒、重试 {self.settings.retries} 次、"
                f"间隔 {self.settings.throttle:g} 秒、代理 "
                f"{'已设置' if self.settings.proxy else '直连'}、缓存 "
                f"{'启用' if self.settings.use_cache else '关闭'}。"
            )
        else:
            self.save_settings(loud=True)

    def open_watch(self) -> None:
        if self._watch_dialog is not None and self._watch_dialog.winfo_exists():
            self._watch_dialog.lift()
            self._watch_dialog.focus_set()
            return
        self._watch_dialog = WatchDialog(self)

    def open_selftest(self) -> None:
        if self._selftest_dialog is not None and self._selftest_dialog.winfo_exists():
            self._selftest_dialog.lift()
            self._selftest_dialog.focus_set()
            return
        self._selftest_dialog = SelftestDialog(self)

    # ---------- 新版本检查 ----------

    def check_update(self, silent: bool = False) -> None:
        """问一次 GitHub 有没有新版本。

        查完把结果写进运行日志：有新版本会带一个 ★，失败只说一句。
        点按钮那次如果早就知道有新版本，会直接问「要不要打开下载页」；
        启动时那次（``silent=True``）只写日志，不弹窗打扰。
        """
        if self._checking_update or self._upgrading:
            return
        result = self._update_result
        if result is not None and not silent and getattr(result, "newer", False):
            # 已经知道有新版本了，再点就直接问「去不去下载页」
            self._offer_download(result)
            return
        self._checking_update = True
        if self._update_button is not None:
            self._update_button.config(text="检查中…")
        # 结果用队列交回主线程：Tk 的对象只能在主线程里碰，工作线程直接调
        # after() 会撞上 RuntimeError: main thread is not in main loop。
        self._update_queue = queue.Queue()
        threading.Thread(
            target=self._update_worker, args=(self._update_queue,), daemon=True
        ).start()
        self.root.after(120, self._poll_update)

    def _update_worker(self, box: queue.Queue) -> None:
        try:
            from . import update_check

            # force=True：点了按钮就是要现查，别拿一天的缓存糊弄人
            result = update_check.check_for_update(force=True)
        except Exception:  # noqa: BLE001 —— 查版本失败绝不能影响主流程
            result = None
        box.put(result)

    def _poll_update(self) -> None:
        """在主线程里看一眼后台查完没有（和导出、监控用的是同一套做法）。"""
        box = getattr(self, "_update_queue", None)
        if box is None:
            return
        try:
            result = box.get_nowait()
        except queue.Empty:
            self.root.after(120, self._poll_update)
            return
        self._update_done(result)

    def _update_done(self, result: object) -> None:
        self._checking_update = False
        if result is not None:
            self._update_result = result
        if self._update_button is not None and self._update_button.winfo_exists():
            newer = bool(result is not None and getattr(result, "newer", False))
            if not self._upgrading:
                self._update_button.config(text="有新版本" if newer else "检查更新")
        if result is None:
            return
        line = result.line() if hasattr(result, "line") else ""
        if getattr(result, "newer", False):
            self.log(f"★ {line}")
        elif getattr(result, "ok", False):
            self.log(line)
        elif not getattr(result, "from_cache", False):
            # 查不到（没网、代理不通）只说一次，不反复念
            self.log(line)

    def _offer_download(self, result: object) -> None:
        """发现有新版本之后：能原地升级就问一句，否则退回「打开下载页」。

        能不能原地升级取决于环境（打包版、目录可写……），这些都由
        :func:`xdao.updater.plan_upgrade` 判断，判断结果会直接说给用户听。
        """
        from . import updater

        url = getattr(result, "url", "")
        text = getattr(result, "line", lambda: "")()
        plan = updater.plan_upgrade()
        if plan.possible and getattr(result, "asset_url", ""):
            size = getattr(result, "asset_size", 0)
            size_text = f"，{size / 1024 / 1024:.1f} MB" if size else ""
            if messagebox.askyesno(
                "有新版本",
                f"{text}\n\n现在下载并安装吗？{size_text}\n"
                "会先把新版跑一遍自检，通过了才替换；旧版本仍留在原地，"
                "万一新版起不来可以改回来。",
            ):
                self._start_upgrade(result)
                return
        elif plan.reason:
            self.log(plan.reason)
        if not url:
            self.log(text)
            return
        if messagebox.askyesno("有新版本", f"{text}\n\n现在打开下载页吗？"):
            self._open_download_page(url)

    def _open_download_page(self, url: str) -> None:
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:  # noqa: BLE001 —— 打不开浏览器就把网址写进日志
            self.log(f"下载页：{url}")

    # ---------- 一键升级 ----------

    def _start_upgrade(self, result: object) -> None:
        """下载新版 → 自检 → 换文件 → 重启，四步都在后台线程里做。

        每步结果用 ``_upgrade_queue`` 交回主线程：Tk 只能在主线程碰，
        这条规矩和导出、监控、查版本那边一模一样。
        """
        if self._upgrading:
            return
        self._upgrading = True
        if self._update_button is not None:
            self._update_button.config(text="升级中…")
        self.log("开始下载新版本…（下载和自检期间界面照常能用）")
        self._upgrade_queue = queue.Queue()
        threading.Thread(
            target=self._upgrade_worker, args=(result, self._upgrade_queue), daemon=True
        ).start()
        self.root.after(120, self._poll_upgrade)

    def _upgrade_worker(self, result: object, job: queue.Queue) -> None:
        from . import updater

        def progress(written: int, total: int) -> None:
            # 有总长度就报百分比，没有就只报已下多少（服务器没给 Content-Length）
            job.put(("progress", (written, total) if total else (written,)))

        staging = updater.default_staging_root()
        target = ""
        try:
            plan = updater.plan_upgrade()
            if not plan.possible:
                job.put(("finish", (False, plan.reason or "这个环境不能原地升级。", "")))
                return
            asset_url = getattr(result, "asset_url", "")
            if not asset_url:
                job.put(("finish", (False, "这个版本的发布里没有免安装包，只好手工下载。", "")))
                return
            archive = staging / "update.zip"
            updater.download_asset(
                asset_url, archive, proxy=updater.detect_proxy(), progress=progress
            )
            job.put(("note", "下载完成，正在解压…"))
            payload = updater.extract_payload(archive, staging / "payload")
            # zip 已经解开了，先把这十几 MB 删掉，别在用户 %TEMP% 里占着
            updater.remove_quietly(archive)
            job.put(("note", "正在给新版本做自检（先跑一遍再换，免得换上去打不开）…"))
            passed, detail = updater.run_selftest(updater.payload_launcher(payload))
            job.put(("note", detail))
            if not passed:
                job.put(("finish", (False, f"{detail}，这次不换，现场保持原样。", "")))
                return
            if result.latest is not None:
                target = result.latest.display_version
            decision: queue.Queue = queue.Queue()
            job.put(("confirm", (target, decision)))
            if not decision.get():
                job.put(("finish", (False, "已取消升级，现场保持原样。", "")))
                return
            job.put(("note", "正在替换文件…"))
            updater.spawn_helper(plan, payload)
            self._upgrade_spawned = True
        except Exception as exc:  # noqa: BLE001 —— 升级失败绝不能把界面带走
            job.put(("finish", (False, f"{type(exc).__name__}: {exc}", "")))
            return
        finally:
            if not self._upgrade_spawned:
                # 没交给帮手就把暂存丢掉，别在用户 %TEMP% 里留个几十 MB 的空壳；
                # 交给帮手的那一次不能删 —— 帮手正要用里面的新版本。
                updater.discard_staging(staging)
        job.put(
            (
                "finish",
                (
                    True,
                    f"新版本 {target} 已就位，程序马上自己重启。\n"
                    "旧版本留在原目录（名字里带 .old-），下次启动会自动清掉。",
                    "exit",
                ),
            )
        )

    def _poll_upgrade(self) -> None:
        box = getattr(self, "_upgrade_queue", None)
        if box is None:
            return
        while True:
            try:
                kind, payload = box.get_nowait()
            except queue.Empty:
                self.root.after(120, self._poll_upgrade)
                return
            if not self._upgrade_progress(kind, payload):
                return

    def _upgrade_progress(self, kind: str, payload: object) -> bool:
        """处理一条升级进度；返回 False 表示不再继续轮询。"""
        if kind == "note":
            self.log(str(payload))
            return True
        if kind == "progress":
            self._upgrade_progress_text(payload)
            return True
        if kind == "confirm":
            target, decision = payload  # type: ignore[misc]
            agree = messagebox.askyesno(
                "立刻升级",
                f"新版本自检通过，现在就用它替换当前程序吗？\n\n"
                f"即将换成：{target}\n"
                "换好之后程序会自己重启。",
            )
            if not agree:
                self.log("已取消升级。")
            decision.put(bool(agree))
            return True
        if kind == "finish":
            ok, message, action = payload  # type: ignore[misc]
            self._upgrade_finish(bool(ok), str(message), str(action))
            return False
        return True

    def _upgrade_progress_text(self, payload: object) -> None:
        """按钮上的进度：知道总长度就写百分比，不知道就写已经下了多少 KB。"""
        try:
            numbers = [int(item) for item in payload]  # type: ignore[union-attr]
        except (TypeError, ValueError):
            return
        if not numbers:
            return
        if len(numbers) >= 2 and numbers[1]:
            written, total = numbers[0], numbers[1]
            percent = min(100, int(written * 100 / total))
            self._update_button_text(f"升级中 {percent}%")
        else:
            self._update_button_text(f"升级中 {numbers[0] // 1024} KB")

    def _update_button_text(self, text: str) -> None:
        if self._update_button is None:
            return
        try:
            if not self._update_button.winfo_exists():
                return
            self._update_button.config(text=text)
        except tk.TclError:
            pass

    def _upgrade_finish(self, ok: bool, message: str, action: str) -> None:
        self._upgrading = False
        self.log(message)
        if not ok:
            self._update_button_text("有新版本")
            messagebox.showerror("升级没成功", message)
            return
        self._update_button_text("升级完成")
        if action == "exit":
            # 升级辅助进程等待主程序退出：它要拿到「现场目录已经没人占用」才动手换。
            #
            # 这里**不能弹消息框**：模态框会一直等着用户点确定，而帮手
            # 只在 WAIT_FOR_EXIT_SECONDS(60s) 内等老进程消失，点慢一拍这次
            # 升级就白换了（用户还看见「升级完成」）。上面那行 log 已经报过
            # 新版就位，直接让位即可。
            self._end_self_for_upgrade()

    def _end_self_for_upgrade(self) -> None:
        """升级交出去了，把自己彻底结束掉，好让帮手能换目录。

        **不能只 `root.quit()`**：实测（`_scratch\\诊断探针`）在
        实际运行中 `quit()` 之后进程还在，哪怕当时只剩一个主线程 —— 帮手
        `wait_for_exit` 等满 60 秒就放弃，用户看到「升级完成」但目录其实没换。
        Tk 的退出本来就只打算结束事件循环，所以这里直接结束进程。

        此刻该落的盘都已经落了（下载、解压、自检、帮手都做完了），
        剩下要做的只有「让开位置」，没有需要慢慢收尾的东西。
        """
        self.log("退出程序，把位置让给新版本…")
        try:
            self.root.quit()
        finally:
            os._exit(0)

    def choose_folder(self) -> None:
        chosen = filedialog.askdirectory(
            title="选择导出目录", initialdir=self.output_var.get() or None
        )
        if chosen:
            self.output_var.set(chosen)
            self._dir_pinned = True
            self.refresh_cache_info()

    def open_folder(self) -> None:
        """打开导出目录（三道尝试，失败时说明各步骤的原因）。

        2026-10-02 运行环境：``os.startfile`` 在相关运行环境上被拒，界面上只弹了一个写着
        路径的提示框，看起来像「打开目录」这个按钮根本没用 —— 真正的原因
        （系统不让程序拉起资源管理器）被吞掉了。现在：``os.startfile`` 不行就
        直接叫 ``explorer``，再不行用 ``/select,``；每一次失败都记进运行日志，
        全都不行时把原因一起写给用户看。
        """
        folder = self.output_var.get().strip()
        if not folder:
            messagebox.showwarning("提示", "请先选择导出目录。")
            return
        try:
            Path(folder).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log(f"打开目录失败：{folder} —— 目录建不出来：{exc}")
            messagebox.showerror("打不开这个目录", f"{folder}\n\n目录建不出来：{exc}")
            return
        reasons: list[str] = []
        for label, opener in (
            ("os.startfile", lambda: os.startfile(folder)),  # type: ignore[attr-defined]
            ("explorer", lambda: _spawn(["explorer", folder])),
            ("explorer /select,", lambda: _spawn(["explorer", f"/select,{folder}"])),
        ):
            try:
                opener()
            except Exception as exc:  # noqa: BLE001 —— 换下一种打开方式就是了
                reasons.append(f"{label}：{exc}")
                continue
            self.log(f"已打开目录：{folder}（{label}）")
            return
        detail = "\n".join(reasons)
        self.log(f"打开目录失败：{folder} —— {detail}")
        messagebox.showinfo(
            "目录",
            f"{folder}\n\n系统没有让程序打开这个文件夹，试过的办法都失败了：\n{detail}\n\n"
            "可以自己把这个路径粘到资源管理器的地址栏里。",
        )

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
        follow = self.log_text.yview()[1] >= 0.999
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{time.strftime('%H:%M:%S')}] ", "time")
        self.log_text.insert("end", message + "\n", _log_tone(message))
        if follow:
            self.log_text.see("end")
        self.log_text.config(state="disabled")
        self.root.update_idletasks()

    def _resolved_output_dir(self) -> str:
        """本次导出实际用的目录（收尾提示用）。

        ``start()`` 定下目录后存在 ``self._output_dir``；这里兜底读界面上的
        输入框，任何情况下都返回一个字符串 —— 收尾函数绝不能因为拿不到目录
        而抛异常（看到的会是「界面出错」而不是导出结果）。
        """
        resolved = getattr(self, "_output_dir", "")
        if resolved:
            return str(resolved)
        try:
            return self.output_var.get().strip()
        except (AttributeError, tk.TclError):  # pragma: no cover - 界面还没建好
            return ""

    # ---------- 缓存 ----------

    def current_cache_dir(self) -> Path:
        """本次真正会用到的缓存目录。

        设置里填的目录如果写不进去（只读介质、权限受限等），抓取层会自动换个能写的
        地方，这里保持一致，免得界面显示的目录和实际用的是两个。
        """
        return resolve_cache_dir(self.settings.resolved_cache_dir(self.output_var.get().strip()))[0]

    def refresh_cache_info(self) -> None:
        requested = self.settings.resolved_cache_dir(self.output_var.get().strip())
        cache_dir, note = resolve_cache_dir(requested)
        threads = 0
        size = 0
        threads_dir = cache_dir / "threads"
        if threads_dir.exists():
            for path in threads_dir.glob("*.json"):
                threads += 1
                try:
                    size += path.stat().st_size
                except OSError:
                    pass
        images_dir = cache_dir / "images"
        images = 0
        if images_dir.exists():
            for path in images_dir.rglob("*"):
                if path.is_file():
                    images += 1
                    try:
                        size += path.stat().st_size
                    except OSError:
                        pass
        text = f"缓存：{threads} 个串 · {images} 张图片 · {size / 1024 / 1024:.1f} MB · {cache_dir}"
        if note:
            text += f"（原目录 {requested} 写不进去，已自动改用这里）"
        self.cache_info_var.set(text)

    def clear_cache(self) -> None:
        cache_dir = self.current_cache_dir()
        if not cache_dir.exists():
            messagebox.showinfo("提示", "当前没有缓存。")
            return
        if not messagebox.askyesno(
            "清空缓存",
            f"将删除以下目录里的全部缓存：\n{cache_dir}\n\n"
            "已导出的文件不受影响，但下次导出需要重新下载。确定继续吗？",
        ):
            return
        import shutil

        try:
            shutil.rmtree(cache_dir)
            self.log(f"缓存已清空：{cache_dir}")
        except OSError as exc:
            messagebox.showerror("清空失败", str(exc))
        self.refresh_cache_info()

    # ---------- 饼干挑选 ----------

    def load_thread_list(self) -> None:
        """从文本文件读一批串号，追加到输入框里（同一串号不重复加）。

        解析与报错都在 :mod:`xdao.threadlist`：有认不出的行就整体拒绝并指出
        行号，不静默跳过——少导一个串比报错难发现得多。
        """
        from .cache import parse_thread_id
        from .threadlist import ThreadListError, read_thread_list

        chosen = filedialog.askopenfilename(
            title="选择串号清单",
            filetypes=[("文本文件", "*.txt *.md *.list"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        try:
            entries = read_thread_list(chosen)
        except ThreadListError as exc:
            messagebox.showerror("读不了这个清单", str(exc))
            return

        existing = {
            parse_thread_id(line)
            for line in self.urls_text.get("1.0", "end").splitlines()
            if line.strip()
        }
        added = [entry for entry in entries if parse_thread_id(entry) not in existing]
        skipped = len(entries) - len(added)
        if not added:
            self.log(f"清单里的 {len(entries)} 个串都已经在输入框里了。")
            return
        current = self.urls_text.get("1.0", "end-1c")
        prefix = "" if not current or current.endswith("\n") else "\n"
        self.urls_text.insert("end", prefix + "\n".join(added) + "\n")
        self.log(f"从清单读到 {len(entries)} 个串：新增 {len(added)} 个，已有 {skipped} 个。")

    def pick_cookies(self) -> None:
        urls = self._collect_urls()
        if not urls:
            messagebox.showwarning("提示", "请先在输入框里填写一个串网址。")
            return
        thread_id = parse_thread_id(urls[0])
        if thread_id is None:
            messagebox.showwarning("提示", "无法识别第一个网址里的串号。")
            return

        self.apply_settings_to_client()
        self.pick_cookie_button.config(state="disabled", text="读取中…")

        def work() -> None:
            try:
                payload = self.client.fetch_thread_page(thread_id, 1)
                if isinstance(payload, str):
                    raise XdaoError(payload)
                if isinstance(payload, dict) and payload.get("success") is False:
                    raise XdaoError(str(payload.get("error") or "无法读取该串"))
                parsed = self.client.parse_thread_page(payload, 1)
                self._cookie_queue.put(("ok", parsed["posts"]))
            except Exception as exc:
                self._cookie_queue.put(("fail", str(exc)))

        threading.Thread(target=work, daemon=True).start()
        self.root.after(80, self._poll_cookies)

    def _poll_cookies(self) -> None:
        try:
            kind, payload = self._cookie_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_cookies)
            return
        self.pick_cookie_button.config(state="normal", text="从串中挑选…")
        if kind == "fail":
            messagebox.showerror("读取失败", payload)
            return

        counter: dict[str, int] = {}
        po_hash = ""
        for post in payload:
            if post.is_po:
                po_hash = post.user_hash
            if post.user_hash:
                counter[post.user_hash] = counter.get(post.user_hash, 0) + 1
        if not counter:
            messagebox.showinfo("提示", "第一页里没有可选的饼干。")
            return
        CookiePicker(self.root, counter, po_hash, self.hashes_var)

    # ---------- 导出 ----------

    def _collect_urls(self) -> list[str]:
        return [
            line.strip()
            for line in self.urls_text.get("1.0", "end").splitlines()
            if line.strip()
        ]

    def prepare_export_dir(self) -> str | None:
        """定下这一趟的导出目录；拦下不可用的情况时返回 None。

        单独抽出来是为了能直接测（``start()`` 会真的开线程、还会把偏好写进配置）。
        """
        output_dir = self.output_var.get().strip()
        if not output_dir:
            messagebox.showwarning("提示", "请选择导出目录。")
            return None

        # 这个目录连"建出来"都做不到时才拦下（例如路径指向不存在又无权创建的盘）。
        # 只写不进探针文件不算数 —— 那正是 v0.5.0 把用户挡在门外的那次教训。
        try:
            ensure_writable(output_dir)
        except OutputDirNotWritable as exc:
            messagebox.showerror("导出目录不可用", str(exc))
            return None

        # 实测过：抓取全成功、写文件时权限拒绝，整趟白跑（Windows 的受控文件夹访问
        # 默认保护桌面/文档）。所以先挑一个真写得进去的目录 —— 挑不到原位就自动换。
        # 命令行/界面上显式写死的目录不换地方，只把问题说清楚。
        allow_fallback = not self._dir_pinned
        choice = choose_writable_dir(output_dir, kind="导出", allow_fallback=allow_fallback)
        output_dir = str(choice.path)
        if choice.fallback:
            # 兜底位置可能是第一次用，先建出来（探测只确认"写得进去"，不负责留下目录）。
            try:
                Path(output_dir).mkdir(parents=True, exist_ok=True)
            except OSError:  # pragma: no cover - 探测刚说过能写，走到这里基本是磁盘满
                pass
            # 只改界面上显示的目录，不动用户的设置：这一趟写兜底位置，下次仍按他设的试。
            self.output_var.set(output_dir)
        for note in choice.notes:
            self.log(note)
        if choice.notes and choice.fallback:
            messagebox.showwarning(
                "导出目录已自动改到能写的位置",
                "\n\n".join(choice.notes)
                + f"\n\n本次的成品都会放在：\n{output_dir}\n\n"
                "想固定用别的位置：把导出目录换成不受保护的地方（例如自建的文件夹）。"
                "如果连兜底位置也写不进去，多半是程序本身被判成「受限」——"
                "把程序整个文件夹挪到一个不受限的位置再试。",
            )
        return output_dir

    # ---------- 忙闲 ----------
    #
    # 导出与监控都会往同一个导出目录写文件、往同一份缓存里追加页，同时来就会互相踩：
    # 两份产物同名互删、缓存 jsonl 半行、进度条按错误的数字跳。所以这两件事互斥，
    # 「谁在跑」只认 ``_exporting`` / ``_watching`` 两个标志，判断统一走 is_busy()。

    def is_busy(self) -> bool:
        """导出或监控正在跑。"""
        return self._exporting or self._watching

    def _busy_reason(self) -> str:
        return "导出" if self._exporting else "监控"

    def _refuse_when_busy(self, doing: str) -> bool:
        """正在导出/监控就弹一句并返回 True（调用方应直接收手）。"""
        if not self.is_busy():
            return False
        what = self._busy_reason()
        messagebox.showinfo(
            "正在忙",
            f"正在{what}，先停下来再{doing}。\n"
            "（导出与监控会写同一份缓存和同一个导出目录，同时跑会互相踩。）",
        )
        return True

    def start(self, urls: list[str] | None = None) -> None:
        # 导出或监控在跑时应避免再次开：两个线程会同时往缓存与导出目录里写。
        if self._refuse_when_busy("开始导出"):
            return
        urls = urls if urls is not None else self._collect_urls()
        # B 岛输入是公开串，免登录且不限于 X 岛的未登录页数规则。
        # 纯 B 岛批次直接开始；混合批次仍保留 X 岛登录提示。
        public_bog_only = bool(urls) and all(
            (ref := resolve_thread_ref(url)) is not None and ref.site == "bog"
            for url in urls
        )
        if not self.settings.userhash and not public_bog_only:
            # 不登录也让导（v0.22.1 起）：公开串不登录能读到前 100 页，命令行一直是
            # 这么干的，文档也这么写，只有界面在硬拦。拦着等于「明说不登录能用、
            # 实际上不能用」。要登录的人这时候可以同时登。
            wants_login = messagebox.askyesno(
                "还没登录",
                "还没登录，也没设置饼干。\n\n"
                "公开串不登录也能导，只是每个串只能读到前 100 页；\n"
                "需要登录才看得见的版块读不到。\n\n"
                "现在就登录吗？选「否」照样开始导出。",
            )
            if wants_login:
                self.open_login()
                return
            self.log("提醒：未登录，只能读取每个串的前 100 页。")

        if not urls:
            messagebox.showwarning("提示", "请至少输入一个串网址。")
            return

        # 串号截止在这里就切好：过滤只做一次，后面计数、进度、导出全用切过的那份，
        # 不会出现"进度显示 5 个、实际导 3 个"这种对不上的情况。
        kept, skipped = filter_until_thread_id(urls, self.until_thread_id())
        if not kept:
            messagebox.showwarning(
                "没有要导出的串",
                "串号截止把列表里的串全都挡住了。\n\n"
                "截止是「抓到该串号为止（含它）」：列表里串号比它大的串都会跳过。\n"
                "把截止改成更大的串号，或者清空截止框后重试。",
            )
            return
        urls = kept

        resolved = self.prepare_export_dir()
        if resolved is None:
            return
        # 导出范围在这里定下来（主线程算一次，worker 线程直接用）：
        # max_pages=0 表示不限，抓取层仍会用自己那道安全阀；
        # until_thread_id 的过滤已经在上面做完了。
        max_pages = self.max_pages_limit()
        until_thread_id = self.until_thread_id()
        # 导出目录存到实例上：_finish()（结束汇总/弹窗）跑在主线程，
        # 拿不到 start() 里的局部变量。曾经这里只写局部变量，导致
        # 一整趟导出结束后弹「NameError: name 'output_dir' is not defined」
        # （2026-09-30 实测：抓取失败后 _finish 一跑就崩）。
        self._output_dir = resolved
        output_dir = resolved

        self.persist_prefs()
        self.apply_settings_to_client()

        self._exporting = True
        # 当前批次导出的停止位：传给抓取层与导出器，点「取消」时举起来。
        stop_event = threading.Event()
        self._export_stop = stop_event
        self._set_export_controls(running=True)
        self.progress_bar.start(12)
        self.progress_var.set("开始导出…")
        App._present_activity(self, "准备中", "正在准备抓取与导出", "accent")
        self.log(
            f"开始导出：{len(urls)} 个串，格式 {self.current_format()}，"
            f"缓存 {'启用' if self.use_cache_var.get() else '关闭'}。"
        )
        self.log(f"导出目录：{output_dir}")
        self.log(_describe_export_range(max_pages, until_thread_id, skipped))
        if self.current_format() in ("html", "pdf", "epub"):
            # TXT / Markdown 是纯文本，没有字号可言 —— 那种格式下不提这一行。
            self.log(f"正文字号：{self.settings.export_font_size} CSS 像素。")
        if self.settings.skip_existing:
            # 开着的时候说一句：不然用户看到「成功 8 / 8」会以为全都重新导了一遍。
            self.log("已存在就跳过：同名成品非空时不重做。")
        if self.settings.merge_export:
            self.log("合并导出：这次导出的串写进同一份文件。")
        self._log_image_mode_note()
        if self.current_format() == "pdf":
            # 只在真的改过纸张/边距/背景/页码时说一声，全默认不必占一行。
            pdf_options = pdf_opts.from_settings(self.settings)
            if pdf_options.needs_cdp or not pdf_options.background:
                self.log(f"PDF 设置：{pdf_options.describe()}")

        def worker_body() -> None:
            scope = self.scope_var.get()
            format_key = self.current_format()
            include_hashes = self.parse_hashes()
            template = self.settings.filename_template or None
            merge_export = bool(self.settings.merge_export)
            use_cache = bool(self.use_cache_var.get())
            cache_dir = self.current_cache_dir()
            # 图片缓存跟着导出目录走，重复导出同一串时不再下载图片。
            self.client.image_cache_dir = (cache_dir / "images") if use_cache else None

            fetcher = CachedThreadFetcher(
                self.client,
                cache_dir=cache_dir,
                progress=lambda msg: self._export_queue.put(("log", msg)),
                use_cache=use_cache,
                stop=stop_event,
                page_workers=self.settings.page_workers,
            )
            exporter = create_exporter(
                format_key,
                self.client,
                progress=lambda msg: self._export_queue.put(("log", msg)),
                filename_template=template,
                image_mode=self.current_image_mode(),
                browser_path=self.settings.pdf_browser or None,
                pdf_options=pdf_opts.from_settings(self.settings),
                font_size=self.settings.export_font_size,
                stop=stop_event,
                skip_existing=self.settings.skip_existing,
            )
            if merge_export and not getattr(exporter, "supports_merge", False):
                # 勾了合并却选了不支持的格式：说一声再按一串一份走。
                self._export_queue.put(
                    (
                        "log",
                        f"提示：{format_key} 不支持合并导出，仍按一个串一份文件保存。",
                    )
                )
                merge_export = False
            merged_threads: list[ThreadData] = []

            succeeded = 0
            failed: list[str] = []
            # 抓下来但明确不完整的串（缺页/撞上页数上限）：产物已经写出去了，
            # 所以要单独收集，在结束时的汇总里提醒用户"这几份别当全的用"。
            incomplete: list[str] = []
            # 缺页/缺图的清单：结束时落成一份文本，程序关了之后也还能核对。
            report_entries: list[ReportEntry] = []
            cancelled = False
            started = time.time()
            for index, url in enumerate(urls, start=1):
                if stop_event.is_set():
                    cancelled = True
                    break
                # 按「已经处理完的那几个」的平均耗时估还剩多久。第一个串还没开始
                # 时没有样本，就不瞎猜（eta 传 0，界面上不显示）。
                done_before = index - 1
                eta = 0.0
                if done_before > 0:
                    spent = time.time() - started
                    eta = spent / done_before * (len(urls) - done_before)
                self._export_queue.put(
                    (
                        "progress",
                        (done_before, len(urls), f"[{index}/{len(urls)}] {url}", eta),
                    )
                )
                try:
                    # max_pages 是"每个串最多抓几页"：0 交给抓取层当"不限"
                    # （那道安全阀仍在），撞上限时 result.retry_note 会说清楚。
                    result = fetcher.fetch(url, max_pages=max_pages)
                    thread = ThreadData(
                        thread_id=result.meta.thread_id,
                        title=result.meta.title,
                        po_hash=result.meta.po_hash,
                        posts=list(result.posts),
                        site=getattr(result.meta, "site", "xdao"),
                    )
                    self._export_queue.put(
                        (
                            "log",
                            f"[{index}/{len(urls)}] No.{thread.thread_id} "
                            f"{len(thread.posts)} 楼 · {result.reason}",
                        )
                    )
                    if getattr(result, "retry_note", ""):
                        # 缺页/撞上页数上限这类"产物不完整"要在日志里留痕：
                        # 旧版本是静默少抓一大截，用户拿到半份成品还以为抓完了。
                        self._export_queue.put(
                            (
                                "log",
                                f"[{index}/{len(urls)}] 注意：{result.retry_note}",
                            )
                        )
                        incomplete.append(f"{thread.thread_id}：{result.retry_note}")
                    if getattr(result, "cache_warning", ""):
                        # 缓存出问题意味着这次抓取可能没留下断点续传的成果（换个目录继续、
                        # 或者干脆没写成），必须说清楚，否则用户会以为下次能续上。
                        self._export_queue.put(
                            (
                                "log",
                                f"[{index}/{len(urls)}] 提示：{result.cache_warning}",
                            )
                        )
                    if merge_export:
                        merged_threads.append(thread)
                        succeeded += 1
                        report_entries.append(
                            ReportEntry(
                                label=f"No.{thread.thread_id}",
                                title=thread.title,
                                posts=len(thread.posts),
                                note=getattr(result, "retry_note", "") or "",
                                missing_images=take_missing_images(exporter),
                            )
                        )
                        self._export_queue.put(
                            ("log", f"[{index}/{len(urls)}] 已收进合并文件")
                        )
                        continue
                    path = exporter.save(
                        thread, scope, Path(output_dir), include_hashes=include_hashes
                    )
                    succeeded += 1
                    report_entries.append(
                        ReportEntry(
                            label=f"No.{thread.thread_id}",
                            title=thread.title,
                            output=path.name,
                            posts=len(thread.posts),
                            note=getattr(result, "retry_note", "") or "",
                            missing_images=take_missing_images(exporter),
                        )
                    )
                    self._export_queue.put(("log", f"[{index}/{len(urls)}] 完成：{path.name}"))
                except ExportCancelled:
                    # 取消不是失败：已经导出的文件保留，剩下的串不再处理。
                    cancelled = True
                    self._export_queue.put(
                        ("log", f"[{index}/{len(urls)}] 已取消，这一项没导完")
                    )
                    break
                except XdaoError as exc:
                    failed.append(url)
                    self._export_queue.put(("log", f"[{index}/{len(urls)}] 失败：{exc}"))
                except Exception as exc:
                    failed.append(url)
                    self._export_queue.put(
                        ("log", f"[{index}/{len(urls)}] 失败：{describe_export_failure(exc)}")
                    )

            # 抓页时撞上限流会自动退回串行；把这个结果带回主线程记进配置，
            # 免得下次又先开两路、再被限流一次才退。线程里不碰 Tk 变量，
            # 所以这里只投消息，落盘交给 _poll_export。
            # 取不到 page_workers 的抓取替身（测试用）当作没退回。
            demoted = getattr(fetcher, "page_workers", None)
            if isinstance(demoted, int) and demoted < self.settings.page_workers:
                self._export_queue.put(("workers_demoted", demoted))

            if merge_export and merged_threads:
                try:
                    merged_path = exporter.save_many(
                        merged_threads,
                        scope,
                        Path(output_dir),
                        include_hashes=include_hashes,
                    )
                    for entry in report_entries:
                        entry.output = merged_path.name
                    self._export_queue.put(
                        ("log", f"合并完成：{merged_path.name}")
                    )
                except ExportCancelled:
                    cancelled = True
                    self._export_queue.put(("log", "已取消：合并文件没有生成"))
                except XdaoError as exc:
                    failed.extend(getattr(t, "thread_id", "") for t in merged_threads)
                    self._export_queue.put(("log", f"合并失败：{exc}"))

            # 有缺页或缺图就落一份清单，放在产物旁边（干净的一次导出不留空文件）。
            try:
                report_path = write_report(Path(output_dir), report_entries)
            except OSError as exc:
                report_path = None
                self._export_queue.put(("log", f"缺页/缺图清单没能写入：{exc}"))
            if report_path is not None:
                self._export_queue.put(
                    ("log", f"缺页/缺图的清单已写入：{report_path.name}")
                )

            self._export_queue.put(
                ("done", (succeeded, len(urls), failed, time.time() - started, incomplete, cancelled))
            )

        def worker() -> None:
            # 这个线程里任何漏出来的异常都会让打包版弹出「Unhandled exception in script」
            # 对话框（见到过一次），所以在这里兜底，转成界面上的一条日志 + 结束事件。
            try:
                worker_body()
            except Exception as exc:  # noqa: BLE001 —— 兜住线程里的一切
                self._export_queue.put(
                    ("log", f"导出没能开始/继续：{type(exc).__name__}: {exc}")
                )
                self._export_queue.put(
                    ("done", (0, len(urls), list(urls), 0.0, [], False))
                )

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(50, self._poll_export)

    def cancel_export(self) -> None:
        """点「取消导出」：举起停止位，等当前这一页/这张图收手。"""
        stop = self._export_stop
        if not self._exporting or stop is None:
            return
        stop.set()
        self.start_button.config(state="disabled", text="正在取消…")
        self.progress_var.set("正在取消…")
        App._present_activity(
            self, "正在取消", "等待当前步骤收尾，已导出的文件会保留。", "warn"
        )
        self.log("正在取消：当前这一页或这张图收手就停，已经导出的文件会保留。")

    def on_close(self) -> None:
        """关主窗口：先把还在跑的活收掉，再真的关（v0.17.3）。

        以前主窗口没接管关闭 —— 点 × 就直接进程退出：导出/监控线程手里那个浏览器
        还开着，成了 ``%TEMP%`` 里的孤儿窗（运行环境 2026-10-18 那扇 598 MB 的 Edge
        就是这么留下的），下一次启动还会被端口普查当成「还活着的程序窗口」认领。
        这里按「先举手停 → 再给一点收手时间 → 再销毁」的顺序来。
        """
        if self._closing:
            return
        self._closing = True
        try:
            self.cancel_export()
        except Exception:  # pragma: no cover —— 收尾不许挡着关窗
            pass
        try:
            self.stop_watching()
        except Exception:  # pragma: no cover
            pass
        for dialog in list(self._login_dialogs):
            try:
                dialog._on_cancel()  # 它会自己 _shutdown()（停线程 + 关浏览器）
            except Exception:  # pragma: no cover
                pass
        # 给导出线程一点收手时间：它手里可能正开着一个 PDF 用的浏览器，进程直接退出
        # 会把它留成孤儿窗。1.2 秒足够走到「下一轮检查停止位」，用户几乎感觉不到。
        self.root.after(1200, self._destroy_root)

    def _destroy_root(self) -> None:  # pragma: no cover - 需要真实事件循环
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _set_export_controls(self, *, running: bool) -> None:
        """导出期间「开始导出」变成「取消导出」，结束后再变回来。"""
        if running:
            self.start_button.configure(
                text="取消导出", command=self.cancel_export, state="normal"
            )
            self.retry_button.configure(state="disabled")
            return
        self.start_button.configure(text="开始导出", command=self.start, state="normal")
        self.retry_button.configure(state="normal" if self._last_failed else "disabled")

    def retry_failed(self) -> None:
        if not self._last_failed:
            messagebox.showinfo("提示", "没有失败项需要重试。")
            return
        urls = list(self._last_failed)
        self.log(f"重试 {len(urls)} 个失败项。")
        self.start(urls)

    def _poll_export(self) -> None:
        while True:
            try:
                kind, payload = self._export_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                # 老格式是三元组（没有预计剩余），四元组多一个秒数。
                if len(payload) == 4:
                    done, total, label, eta = payload
                else:
                    done, total, label = payload
                    eta = 0.0
                text = f"{label}（{done}/{total}）"
                if done > 0 and eta > 1:
                    text += f"，约剩 {human_duration(eta)}"
                self.progress_bar.set_value(done, total)
                self.progress_var.set(text)
                if not getattr(self, "_export_stop", None) or not self._export_stop.is_set():
                    App._present_activity(self, "导出中", label, "accent", done, total, eta)
            elif kind == "log":
                try:
                    self.log(payload)
                except Exception:
                    pass
            elif kind == "workers_demoted":
                # 抓取层被限流后退回了串行：记住这个结果，别每次导出都被限流一遍。
                self.settings.page_workers = int(payload)
                self.persist_prefs()
                self.log(
                    f"并行抓页已退回 {payload} 路（这次撞上限流），这个选择已存进设置。"
                )
            elif kind == "done":
                self._finish(*payload)
                return
        if self._exporting:
            self.root.after(50, self._poll_export)

    def _finish(
        self,
        succeeded: int,
        total: int,
        failed: list[str],
        elapsed: float,
        incomplete: list[str] | None = None,
        cancelled: bool = False,
    ) -> None:
        self._exporting = False
        self._export_stop = None
        self._last_failed = list(failed)
        # 汇总弹窗里要报"文件在哪"。这个值由 start() 落在实例上，这里再兜一层：
        # 万一哪条路径漏了赋值，也只丢一句话，不能让整个收尾崩掉（曾经的 NameError
        # 就是在这里弹出来的，看到的是「界面出错」而不是导出结果）。
        output_dir = self._resolved_output_dir()
        self.progress_bar.stop()
        self.progress_bar.set_value(succeeded, total)
        self._set_export_controls(running=False)
        self.progress_var.set(f"完成：成功 {succeeded} / {total} 个串，用时 {elapsed:.0f} 秒")
        if cancelled:
            self.progress_var.set(f"已取消：完成 {succeeded} / {total} 个串，用时 {elapsed:.0f} 秒")
            App._present_activity(
                self, "已取消", "已导出的文件仍在导出目录。", "warn", succeeded, total
            )
            self.log(f"已取消：完成 {succeeded} / {total} 个串，用时 {elapsed:.1f} 秒。")
            self.log("已导出的文件都还在，剩下的串没有处理。")
            self.refresh_cache_info()
            messagebox.showinfo(
                "已取消导出",
                f"已取消。取消前完成 {succeeded} / {total} 个串。\n\n"
                f"已经导出的文件在：\n{output_dir}\n\n"
                "没导的串下次可以重来（抓下来的页都在缓存里，会接着续）。",
            )
            return
        self.log(f"全部处理完毕：成功 {succeeded} / {total} 个，用时 {elapsed:.1f} 秒。")
        if failed:
            self.log("失败清单：" + "、".join(failed))
        self.refresh_cache_info()
        notes = [line for line in (incomplete or []) if line]
        if notes:
            # 文件是写出去了，但内容是缺的 —— 只提示"失败"会漏掉这种情况，
            # 日志里的那一条也容易划过去，这里再强调一次。
            self.log(f"有 {len(notes)} 个串没能抓全：")
            for line in notes:
                self.log(f"    {line}")
        if failed:
            App._present_activity(
                self, "有失败项" if succeeded else "导出失败",
                f"{len(failed)} 个串失败。查看日志后可点「重试失败项」。",
                "warn" if succeeded else "danger", succeeded, total,
            )
            messagebox.showwarning(
                "部分失败",
                f"成功 {succeeded} / {total} 个串。\n\n失败 {len(failed)} 个，原因见日志区，"
                f"可点「重试失败项」重跑。\n\n成功的文件在：\n{output_dir}",
            )
        elif notes:
            App._present_activity(
                self, "有缺页", "查看日志中的缺页清单，再导一次可补抓。", "warn", succeeded, total
            )
            messagebox.showwarning(
                "有串没抓全",
                f"成功导出 {succeeded} / {total} 个串，但其中 {len(notes)} 个只抓到了"
                "一部分（多半是网络中断或接口限流），成品里缺页。\n\n"
                + "\n".join(notes[:5])
                + ("\n…" if len(notes) > 5 else "")
                + "\n\n再导一次通常就能补齐：已经抓下来的页都存进缓存了，"
                "重跑只会补缺的那几页。\n\n文件在：\n"
                f"{output_dir}",
            )
        else:
            App._present_activity(self, "已完成", "可打开导出目录查看成品。", "ok", succeeded, total)
            messagebox.showinfo(
                "完成", f"成功导出 {succeeded} / {total} 个串。\n\n文件在：\n{output_dir}"
            )

    # ---------- 监控 ----------

    def refresh_watch_status(self) -> None:
        if self._watching:
            self.watch_status_var.set(f"· 监控中（{len(self.watch_targets)} 个串）")
        elif self.watch_targets:
            self.watch_status_var.set(f"· {describe_targets(self.watch_targets)}")
        else:
            self.watch_status_var.set("")

    def start_watching(self, interval: float, verify_cached: bool = False) -> None:
        if self._watching:
            return
        # 导出在跑时不许开监控：同上，两条写盘的路只能有一条。
        if self._refuse_when_busy("开始监控"):
            return
        if not self.watch_targets:
            messagebox.showwarning("提示", "请先添加要监控的串。")
            return
        output_dir = self.output_var.get().strip()
        if not output_dir:
            messagebox.showwarning("提示", "请先选择导出目录。")
            return

        self.persist_prefs()
        self.persist_watch_targets()
        self.apply_settings_to_client()

        cache_dir = self.current_cache_dir()
        if self.use_cache_var.get():
            self.client.image_cache_dir = cache_dir / "images"
        targets = list(self.watch_targets)
        stop_event = threading.Event()
        self._watch_stop = stop_event
        self._watching = True

        notifier = None
        if self.notify_var.get():
            notifier = Notifier(min_interval=self.settings.notify_interval)
            if not notifier.available():
                self.log("提示：当前环境发不出桌面通知，更新只会写进这份日志。")
        self._watch_notifier = notifier

        def worker() -> None:
            self.watch_queue.put(
                f"监控已启动，每 {int(interval)} 秒检查一次（{len(targets)} 个串）。"
            )
            try:
                watch_forever(
                    self.client,
                    targets,
                    Path(output_dir),
                    interval,
                    stop_event=stop_event,
                    cache_dir=cache_dir,
                    on_result=lambda result: self.watch_queue.put(result),
                    verify_cached=verify_cached,
                    notifier=notifier,
                    browser_path=self.settings.pdf_browser or None,
                    pdf_options=pdf_opts.from_settings(self.settings),
                    font_size=self.settings.export_font_size,
                    page_workers=self.settings.page_workers,
                )
            except Exception as exc:  # noqa: BLE001 —— 监控线程也不能把 traceback 弹给用户
                self.watch_queue.put(f"监控出错：{type(exc).__name__}: {exc}")
            finally:
                # 「已经没人跑了」由线程自己上报：主线程收到哨兵才把 _watching 落回 False。
                # 这样正常退出、出错、点停止三条路走的是同一个收口，不会留下假「监控中」。
                self.watch_queue.put("监控已停止。")
                self.watch_queue.put(_WATCH_STOPPED)

        threading.Thread(target=worker, daemon=True).start()
        self.log(f"监控已启动：每 {int(interval)} 秒检查 {len(targets)} 个串。")
        self.refresh_watch_status()
        self._poll_watch()

    def stop_watching(self) -> None:
        if not self._watching:
            return
        stop_event = self._watch_stop
        if stop_event:
            stop_event.set()
        # 标志立刻落回 False：按钮要马上能再点（线程真正收手由哨兵再确认一次）。
        self._watch_stop = None
        self._watching = False
        self._watch_notifier = None
        self.log("已请求停止监控。")
        self.refresh_watch_status()

    def check_watch_once(self) -> None:
        """立即后台检查一轮（不影响正在运行的监控循环）。"""
        if self._refuse_when_busy("检查一轮"):
            return
        if not self.watch_targets:
            messagebox.showwarning("提示", "请先添加要监控的串。")
            return
        output_dir = self.output_var.get().strip()
        if not output_dir:
            messagebox.showwarning("提示", "请先选择导出目录。")
            return
        self.persist_prefs()
        self.apply_settings_to_client()

        cache_dir = self.current_cache_dir()
        if self.use_cache_var.get():
            self.client.image_cache_dir = cache_dir / "images"
        targets = list(self.watch_targets)
        verify = bool(self.settings.verify_cached)

        def worker() -> None:
            for target in targets:
                result = check_once(
                    self.client,
                    target,
                    Path(output_dir),
                    cache_dir=cache_dir,
                    verify_cached=verify,
                    browser_path=self.settings.pdf_browser or None,
                    pdf_options=pdf_opts.from_settings(self.settings),
                    font_size=self.settings.export_font_size,
                    page_workers=self.settings.page_workers,
                )
                self.watch_queue.put(result)

        self.log("正在检查监控列表（一次性）…")
        threading.Thread(target=worker, daemon=True).start()
        self._poll_watch()

    def _poll_watch(self) -> None:
        """把监控线程的消息写进日志（主窗口始终生效，不依赖监控窗口是否打开）。"""
        got = False
        while True:
            try:
                item = self.watch_queue.get_nowait()
            except queue.Empty:
                break
            got = True
            if item is _WATCH_STOPPED:
                # 监控线程真的收手了（正常结束、出错、用户点停止三条路都会走到这里）。
                # 这就是「监控状态」的唯一收口：线程没在跑，标志就一定不能是 True。
                self._watching = False
                self._watch_notifier = None
                continue
            if isinstance(item, str):
                self.log(item)
                continue
            target = item.target
            if getattr(item, "error", ""):
                self.log(f"监控 No.{target.label}：出错 {item.error}")
            elif getattr(item, "exported", None):
                label = "首次导出" if item.first_run else f"新增 {item.new_posts} 楼"
                self.log(f"监控 No.{target.label}：{label} → {item.exported.name}")
            else:
                self.log(f"监控 No.{target.label}：{item.reason or '无更新'}")
            if notify_result(self._watch_notifier, item):
                self.log(f"    ↳ 已弹桌面通知（No.{target.label}）")
        if got:
            self.refresh_cache_info()
            self.refresh_watch_status()
        if self._watching or got:
            self.root.after(1000, self._poll_watch)


def run() -> None:
    # 先在开窗前声明 DPI 感知：声明之后再建窗口，Windows 才不会把界面当成
    # 低分辨率位图放大（125%/150% 缩放时字会明显发虚）。
    enable_dpi_awareness()
    theme.set_dpi_scale(system_scale())
    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001 —— 打包版（--windowed）没有 stderr，崩了就是一片空白
        _report_fatal("启动界面失败", exc)
        raise SystemExit(1) from None

    # Tk 回调里抛出的异常默认交给 report_callback_exception，而它默认往 stderr 打印；
    # 打包版没有 stderr，于是异常会一路穿到 PyInstaller 启动器，弹成
    # 「Unhandled exception in script」对话框。这里改成写日志 + 弹对话框。
    def on_tk_error(exc_type, exc_value, exc_tb) -> None:  # pragma: no cover - 需要真实事件循环
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        app.log(f"界面出错（已记录，程序继续运行）：\n{text}")
        try:
            messagebox.showerror("界面出错", f"{exc_type.__name__}: {exc_value}")
        except Exception:  # noqa: BLE001
            pass

    root.report_callback_exception = on_tk_error

    try:
        app = App(root)
    except Exception as exc:  # noqa: BLE001
        _report_fatal("启动界面失败", exc)
        raise SystemExit(1) from None

    # v0.17.3：主窗口的 × 交给 App.on_close —— 先把导出/监控/登录的活收掉再退出。
    # 不接管的话点 × 就是直接进程退出，子浏览器会成为孤儿窗（见 App.on_close）。
    on_close = getattr(app, "on_close", None)
    if callable(on_close):
        root.protocol("WM_DELETE_WINDOW", on_close)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass


def _report_fatal(title: str, exc: BaseException) -> None:
    """界面起不来时的最后一道输出：尽量弹个对话框，弹不出来也别再抛异常。"""
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        import tkinter.messagebox as fallback_box

        fallback_box.showerror(
            title,
            f"{type(exc).__name__}: {exc}\n\n"
            "常见原因：配置文件损坏，或导出目录不可用。\n"
            "可以删掉 %APPDATA%\\xdao-export\\config.json 后重试。\n\n"
            f"详细信息：\n{detail[-1200:]}",
        )
    except Exception:  # noqa: BLE001
        pass
