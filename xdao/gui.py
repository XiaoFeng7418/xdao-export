"""Tkinter 图形界面。

配色、字体、间距与 ttk 样式集中在 :mod:`xdao.theme`，圆角卡片、状态胶囊、
扁平文本域等自绘控件在 :mod:`xdao.widgets`；布局与各项操作分在 :mod:`xdao.ui`。
这里保留 App 入口、共享状态、登录工作线程和原有导出名称。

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
from collections.abc import Callable as Callable
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog as filedialog, messagebox, ttk

from . import pdf_opts as pdf_opts, theme, watch_list as watch_list
from .appinfo import WINDOW_TITLE
from .cache import (
    PAGE_WORKERS_MAX as PAGE_WORKERS_MAX,
    CachedThreadFetcher as CachedThreadFetcher,
    filter_until_thread_id as filter_until_thread_id,
    parse_thread_id,
    resolve_cache_dir as resolve_cache_dir,
)
from .cancel import ExportCancelled as ExportCancelled
from .client import XdaoClient, XdaoError
from .dpi import enable_dpi_awareness, system_scale
from .export_report import (
    ReportEntry as ReportEntry,
    take_missing_images as take_missing_images,
    write_report as write_report,
)
from .exporters import (
    EXPORTERS as EXPORTERS,
    ThreadData as ThreadData,
    create_exporter as create_exporter,
)
from .human import duration as human_duration  # noqa: F401 兼容原有导入路径
from .notifications import Notifier
from .paths import (
    OutputDirNotWritable as OutputDirNotWritable,
    choose_writable_dir as choose_writable_dir,
    ensure_writable as ensure_writable,
)
from .settings import (
    EXPORT_FONT_SIZE_MAX as EXPORT_FONT_SIZE_MAX,
    EXPORT_FONT_SIZE_MIN as EXPORT_FONT_SIZE_MIN,
    AppSettings,
)
from .sites import resolve_thread_ref as resolve_thread_ref
from .theme import apply_theme, font, mono, resolve_fonts
from .ui.activity import ActivityView
from .ui.browser_dialog import BrowserDialogView
from .ui.export import ExportController
from .ui.files import FileActions
from .ui.form import ExportForm
from .ui.login import (
    PASTE_STEPS as PASTE_STEPS,
    PASTE_WHY as PASTE_WHY,
    LoginDialog as LoginDialog,
    PasteCookieDialog as PasteCookieDialog,
    ask_pasted_cookie as ask_pasted_cookie,
)
from .ui.picker import CookiePicker as CookiePicker
from .ui.selftest import SelftestDialog as SelftestDialog
from .ui.settings import (
    _PDF_SCALE_FALLBACK as _PDF_SCALE_FALLBACK,
    SettingsDialog as SettingsDialog,
    _choice_key as _choice_key,
    _choice_text as _choice_text,
    _max_pages_text as _max_pages_text,
    _pdf_margin_mm_text as _pdf_margin_mm_text,
    _pdf_page_ranges_text as _pdf_page_ranges_text,
    _pdf_scale_text as _pdf_scale_text,
    _scale_text as _scale_text,
    _until_thread_text as _until_thread_text,
)
from .ui.updates import UpdateController
from .ui.watch import WatchController
from .ui.watch_dialog import (
    WatchDialog as WatchDialog,
    WatchEditDialog as WatchEditDialog,
)
from .ui.window import WindowView
from .watcher import (
    WatchTarget,
    check_once as check_once,
    describe_targets as describe_targets,
    notify_result as notify_result,
    watch_forever as watch_forever,
)
from .widgets import (
    Card,
    Divider as Divider,
    FlatText as FlatText,
    ModernProgress as ModernProgress,
    SectionHeading as SectionHeading,
    StatusPill as StatusPill,
)

# 当前配色（切换主题时由 refresh_colors 重新绑定）。**代码里一律用 _PAL，
# 不要再从 theme 直接 import PALETTE** —— 那样拿到的是导入期的旧对象，
# 换肤后新画出来的控件会继续用旧色（这是测试中曾出现的坑：切到深色后日志框
# 还是浅色 #f7f9fc）。
_PAL = theme.PALETTE

# 旧版扩展通过 gui.CARD 等名称读色。只在访问时解析，不再维护第二组可变状态。
_LEGACY_COLORS = {
    "BG": "bg",
    "CARD": "surface",
    "ACCENT": "accent",
    "ACCENT_HOVER": "accent_hover",
    "ACCENT_DISABLED": "accent_soft",
    "TEXT": "text",
    "MUTED": "muted",
    "BORDER": "border",
    "OK_GREEN": "ok",
    "_PAL_NAME": "name",
}


def __getattr__(name: str) -> str:
    if name in _LEGACY_COLORS:
        return getattr(_PAL, _LEGACY_COLORS[name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# 「①输入串网址」里那两个导出范围输入的说明文字。写成模块级常量是为了让用例能
# 直接核对文案（尤其是截止那个必须写明**含它**：写含糊了用户会以为是不含）。
# 「含它」这三个字不是啰嗦：抓到某个串号为止时，差一个号就把整整一段丢掉，
# 是这类功能最容易让人误判的地方。
# 这段说明刻意压得很短：左栏在最小窗口（940x680）下只剩几十像素余量，
# 多一层换行就会把「开始导出」挤出可视区、逼出滚动条。两段拼成一行显示。
# 截止按串号大小判断，不按清单行号。
MAX_PAGES_HINT = "留空或 0 = 不限；"
UNTIL_THREAD_ID_HINT = "串号上限（含它），更大的跳过。"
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
    """重建界面前同步自绘控件使用的调色板。"""
    global _PAL
    _PAL = theme.PALETTE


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
    dialog.configure(bg=_PAL.bg)

    def on_map(event: tk.Event) -> None:
        if event.widget is dialog:
            theme.apply_titlebar(dialog)

    dialog.bind("<Map>", on_map, add="+")


def _dialog_menu(widget: tk.Misc) -> tk.Menu:
    return tk.Menu(
        widget, tearoff=False, bg=_PAL.surface, fg=_PAL.text, font=BODY_FONT,
        activebackground=_PAL.accent_soft, activeforeground=_PAL.text,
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
        return "密码不对", f"{text}\n\n请确认密码，也可以点「用浏览器登录」。"
    if "账号" in text and ("不存在" in text or "错" in text):
        return "账号有问题", f"{text}\n\n请确认邮箱地址，也可以点「用浏览器登录」。"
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


BROWSER_INTRO = (
    "程序会打开一个独立的浏览器窗口，没有平时保存的密码和插件。\n"
    "用的是系统里的 Chrome、Edge、Chromium 或 Brave。\n"
    "Firefox 内核的浏览器不行，两者不是同一套内核。\n\n"
    "在底部横条写着「程序正在看这个窗口」的窗口里登录 X 岛。"
    "请核对横条上的窗口号。横条可用右侧的「×」收起。\n"
    "登录后等程序取饼干。如果十几秒还没拿到，到「我的饼干」选一块点「应用」。"
    "程序不会替你点。\n\n"
    "关掉窗口会清理临时资料，你平时使用的浏览器不受影响。"
    "不想重输账号，可以选择「直接粘贴饼干登录」。"
)


class BrowserLoginDialog(BrowserDialogView):
    """「用浏览器登录」：开一个独立浏览器窗口，程序在旁边等着取饼干。

    这样处理的原因是：X 岛的账号密码登录经常卡在验证码和跳转上，而让人开 F12
    复制 cookie 对普通用户太不友好。这里用**独立 profile** 起 Edge/Chrome
    （不动用户自己浏览器的任何配置），通过 CDP 读饼干，拿到 userhash 就自动
    关掉浏览器。

    线程模型：浏览器、CDP 会话都归后台线程管，它只往 ``_queue`` 投消息；
    ``_poll`` 在主线程消费。本类是 Tk 组件，所以用自己的 ``after``。
    """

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
        word in summary for word in ("限流", "缺页", "缺图", "没能抓全", "未登录")
    ):
        return "warn"
    if summary.startswith(("已保存", "完成", "导出完成", "全部处理完毕")) or any(
        word in summary for word in ("成功", "已保存", "已清空")
    ):
        return "ok"
    return "info"


class App(
    WindowView,
    ExportForm,
    ActivityView,
    UpdateController,
    FileActions,
    ExportController,
    WatchController,
):
    """持有窗口和共享状态，协调控制器生命周期。"""

    def __init__(
        self, root: tk.Tk, *, settings: AppSettings | None = None, maintenance: bool = True
    ) -> None:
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
        # 调色板引用归 refresh_colors（自绘卡片/文本域走的是后者）。
        self._theme_name = theme.palette(self.settings.theme_name).name
        self.style = apply_theme(root, theme.palette(self._theme_name))
        refresh_colors()
        # 字体别名同样要在第一笔画下去之前定下来：模块级 MONO_FONT 等是
        # 导入期算的（那时还没窗口，探不到真实字族），要等有了 root 才准。
        refresh_fonts(root)
        root.configure(bg=_PAL.bg)
        self.client = XdaoClient(
            timeout=self.settings.timeout,
            retries=self.settings.retries,
            proxy=self.settings.proxy or None,
            throttle=self.settings.throttle,
        )
        if self.settings.userhash:
            self.client.set_userhash(self.settings.userhash)
        self._temporary_login = False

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
        self._watch_stopping = False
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
        if not maintenance:  # 截图预览不检查更新，也不启动磁盘清理。
            return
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
        """角标只表示已配置登录。读取配置或粘贴饼干不会向站点验证有效期。

        这样实现的依据是：角标是 :class:`StatusPill`，它建出来的时候就把文字
        **抄**走了 —— 只改 ``status_var`` 它不会跟着变。曾出现的
        「日志说登录成功、左上角还写未登录」就是这里：``status_var`` 变了、标没变。
        凡是动 ``settings.userhash`` 的地方，都从这一个出口过。
        """
        configured = self._temporary_login or bool(self.settings.userhash)
        text = "本次登录" if self._temporary_login else "已配置登录" if configured else "未登录"
        try:
            self.status_var.set(text)
        except tk.TclError:  # pragma: no cover - 窗口已经销毁
            return
        try:
            self.status_pill.set(text, tone="accent" if configured else "muted")
        except tk.TclError:  # pragma: no cover - 同上
            pass

    def open_login(self) -> None:
        if self.is_busy():
            messagebox.showinfo("正在忙", f"请等{self._busy_reason()}结束后再切换登录。")
            return
        try:
            # 取消或登录失败时，当前客户端和已保存的登录设置都应原样保留。
            candidate = XdaoClient()
            candidate.apply_config(self.settings)
            dialog = LoginDialog(self.root, candidate, replace(self.settings, userhash=None), app=self)
            self.root.wait_window(dialog)
            if dialog.userhash:
                remember = dialog.remember_var.get()
                self.client = candidate
                # 偏好、监控列表和界面字号都会写配置。临时登录只留在客户端。
                self._temporary_login = not remember
                if not remember:
                    self.show_login_state()
                    self.log("登录仅在本次窗口有效，已保存的设置未改变。")
                    return
                previous = self.settings.userhash
                self.settings.userhash = dialog.userhash
                saved = self.save_settings(loud=True)
                if not saved:
                    self.settings.userhash = previous
                    self._temporary_login = True
                self.show_login_state()
                if saved:
                    self.log("登录配置已保存。")
                else:
                    messagebox.showwarning(
                        "登录配置没存下来",
                        f"本次运行已应用饼干。\n\n但是设置写不进：\n{self.settings.config_path}\n\n"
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

    # ---------- 忙闲 ----------
    #
    # 导出与监控都会往同一个导出目录写文件、往同一份缓存里追加页，同时来就会互相踩：
    # 两份产物同名互删、缓存 jsonl 半行、进度条按错误的数字跳。所以这两件事互斥，
    # 点停止不代表线程已经退出，等收到收尾消息再放行下一项任务。

    def is_busy(self) -> bool:
        """导出或监控正在跑。"""
        return self._exporting or self._watching or getattr(self, "_watch_stopping", False)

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
