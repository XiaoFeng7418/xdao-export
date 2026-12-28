"""经典界面的入口、共享状态与登录线程。

布局和操作见 xdao.ui，样式与自绘控件见 xdao.theme 和 xdao.widgets。
后台线程通过队列传递消息。App 持有 Tk 根窗口，由主线程通过 root.after 轮询。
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
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog as filedialog, messagebox, ttk

from . import pdf_opts as pdf_opts, theme, watch_list as watch_list
from .appinfo import WINDOW_TITLE
from .cache import (
    PAGE_WORKERS_MAX as PAGE_WORKERS_MAX,
    SAFETY_MAX_PAGES,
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
from .post_limit import parse_post_limit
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

# 切换主题时重新绑定 _PAL，避免自绘控件继续使用旧调色板。
_PAL = theme.PALETTE
_CONFIG_UNREADABLE = "配置文件读取失败，未覆盖原文件。请先备份配置文件，修复后重启。"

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


# 截止按串号大小判断，与清单行号无关。
MAX_PAGES_HINT = f"留空或填 0，最多 {SAFETY_MAX_PAGES} 页。"
UNTIL_THREAD_ID_HINT = "串号只筛清单，含截止串号，跳过更大的串号。"
POST_LIMIT_HINT = "主帖算第 1 楼。每串按楼层（#）或回复号（No.）截止，含目标，先到先停。留空或填 0 不限。"
MAX_PAGES_UNIT = "页"
UNTIL_THREAD_ID_UNIT = "（含该串）"
#: 支持选择图片处理方式的格式。TXT 不提供此选项。
IMAGE_MODE_FORMATS = ("html", "pdf", "epub", "markdown")
#: 只有 HTML 和 Markdown 能将图片保存到独立目录。
IMAGE_MODE_FOLDER_FORMATS = ("html", "markdown")
#: 图片下拉框的取值（与 ``IMAGE_MODE_LABELS`` 同序）。
IMAGE_MODE_KEYS = ("embed", "url", "drop", "folder")
#: 「图片」下拉框的显示名，与 ``exporters.html.IMAGE_MODES`` 同序（主窗口与编辑监控共用）。
IMAGE_MODE_LABELS = ("内嵌图片", "仅保留链接", "丢弃图片", "存到同名目录")
#: 主题配置使用英文键，界面显示中文名称。
THEME_LABELS = {"light": "浅色", "dark": "深色"}


def image_mode_options(format_key: str) -> tuple[list[str], list[str]]:
    """返回当前导出格式支持的图片选项及其显示名称。"""
    if format_key in IMAGE_MODE_FOLDER_FORMATS:
        return list(IMAGE_MODE_KEYS), list(IMAGE_MODE_LABELS)
    return list(IMAGE_MODE_KEYS[:3]), list(IMAGE_MODE_LABELS[:3])

#: 监控线程退出时通知主线程重置状态，使用对象身份与普通日志区分。
_WATCH_STOPPED = object()


def _describe_export_range(
    max_pages: int, until_thread_id: int | None, skipped: list[str]
) -> str:
    """记录页数上限和截止串号，便于核对导出是否完整。"""
    range_text = f"默认最多 {SAFETY_MAX_PAGES} 页" if max_pages <= 0 else f"最多 {max_pages} 页"
    if until_thread_id is None:
        until_text = "串号不限"
    else:
        until_text = f"串号上限 {until_thread_id}（含上限）"
        if skipped:
            until_text += f"，跳过 {len(skipped)} 个超出上限的串"
    return f"导出范围：{range_text}，{until_text}。"


def refresh_colors() -> None:
    """重建界面前同步自绘控件使用的调色板。"""
    global _PAL
    _PAL = theme.PALETTE


def _sync_dialog_colors(widget: tk.Misc, old: object = None, new: object = None) -> None:
    """更新已打开对话框中仍使用原调色板的 Tk 颜色，保留自定义颜色。

    刷新全局配色前保存旧调色板，便于匹配待更新的控件。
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
    """创建根窗口并确定可用字体后，更新导入时暂用的字体。"""
    global FONT_UI, SECTION_FONT, BODY_FONT, SMALL_FONT, MONO_FONT
    theme.resolve_fonts(root)
    FONT_UI = theme.FONT_UI
    SECTION_FONT = font(theme.SIZE_SUBHEAD, bold=True)
    BODY_FONT = font(theme.SIZE_BODY)
    SMALL_FONT = font(theme.SIZE_SMALL)
    MONO_FONT = mono(theme.SIZE_SMALL)


def describe_login_failure(message: str) -> tuple[str, str]:
    """保留站点返回的错误信息，并给出对应的重试方法。"""
    text = (message or "").strip()
    if "验证码" in text and "错" in text:
        return "验证码错误", f"{text}\n\n请按新图片输入验证码。"
    if "密码" in text and ("错" in text or "不正确" in text):
        return "密码错误", f"{text}\n\n请确认密码，也可以点「用浏览器登录」。"
    if "账号" in text and ("不存在" in text or "错" in text):
        return "账号信息有误", f"{text}\n\n请确认邮箱地址，也可以点「用浏览器登录」。"
    if "没能进入用户系统" in text or "没能读取饼干列表" in text:
        return (
            "登录没有生效",
            f"{text}\n\n"
            "请核对账号和密码，输入最新的验证码后重新登录。\n"
            "如果仍无法登录，可选择「用浏览器登录」或「直接粘贴饼干登录」。",
        )
    if "饼干列表是空的" in text:
        return (
            "当前账号暂无饼干",
            f"{text}\n\n"
            "在浏览器里登录 X 岛用户系统 →「饼干」→ 领取并应用一块饼干，"
            "然后回到程序重新登录。",
        )
    return "登录失败", text


def setup_style(root: tk.Tk) -> ttk.Style:
    """应用当前配色并同步 Tk 字体。"""
    style = apply_theme(root)
    refresh_fonts(root)
    return style


def describe_export_failure(exc: BaseException) -> str:
    """保留原始异常，为权限和登录问题补充处理步骤。"""
    text = f"{type(exc).__name__}: {exc}"
    if "必须登入" in str(exc) or "领取饼干" in str(exc):
        return (
            f"{text}\n    站点要求登录后访问。请在「登录 / 设置饼干」中重新登录，"
            "确认当前账号有访问权限后重试。"
        )
    if not isinstance(exc, PermissionError):
        return text
    target = getattr(exc, "filename", None) or ""
    where = f"目录 {Path(target).parent}" if target else "导出目录"
    return (
        f"{text}\n    无法写入{where}。请选择有写入权限的导出目录后重试。"
        "如果桌面或文档目录受保护，可检查 Windows 受控文件夹访问记录。"
    )


def _baseline_lift(widget: tk.Misc, big: tuple, small: tuple) -> int:
    """按两种字体的基线下方高度差上移小字，使文字基线对齐。"""
    try:
        big_descent = int(widget.tk.call("font", "metrics", big, "-descent"))
        small_descent = int(widget.tk.call("font", "metrics", small, "-descent"))
    except (tk.TclError, TypeError, ValueError):
        return 0
    return max(0, big_descent - small_descent)


def wrap_to_width(label: ttk.Label, *, minimum: int = 200) -> None:
    """让标签随可用宽度换行。父容器必须横向填满，避免反复调整宽度。"""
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
    """主按钮固定在首行左侧。右侧空间不足时，次要按钮整组移到第二行。"""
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

# 后台轮询、状态更新与诊断各用独立的时间间隔，单位为秒。
BROWSER_POLL_SECONDS = 1.5
BROWSER_LEAF_SECONDS = 5.0
BROWSER_PROCS_SECONDS = 30.0
BROWSER_PROGRESS_SECONDS = 15.0
# 窗口保持打开时，首次超时后最多延长三次，共 20 分钟。
BROWSER_LOGIN_TIMEOUT = 300.0
BROWSER_LOGIN_EXTRA_ROUNDS = 3
BROWSER_READ_RETRY_LIMIT = 4
BROWSER_PASTE_NUDGE_SECONDS = 120.0
BROWSER_WITNESS_SECONDS = 15.0
BROWSER_LOCAL_SECONDS = 3.0
BROWSER_EARLY_DUMP_SECONDS = 5.0
BROWSER_CANCEL_DUMP_WAIT = 2.0
BROWSER_START_TIMEOUT = 30.0
BROWSER_UI_POLL_MS = 150
BROWSER_LEAF_HTTP_SECONDS = 30.0

BROWSER_PASTE_NUDGE = (
    "仍未确认登录。请核对浏览器底部的窗口号，在对应窗口重新登录。"
    "如果已登录，请到「我的饼干」确认当前使用的饼干。"
)
BROWSER_PASTE_BUTTON_TEXT = "直接粘贴饼干登录"
BROWSER_UNAVAILABLE_TIP = f"可以选择「{BROWSER_PASTE_BUTTON_TEXT}」，或返回登录窗口使用账号密码。"
BROWSER_STALE_COOKIE_MESSAGE = "X 岛未确认登录。请在对应窗口重新登录，或在「我的饼干」中检查当前饼干。"
BROWSER_VERIFY_FAILED_MESSAGE = "暂时无法验证登录，稍后会自动重试。详情：{detail}"
BROWSER_HTTP_NO_COOKIES_NOTE = "未检测到 X 岛登录信息，已跳过站点验证。"
_QUIET_HTTP_NOTES = frozenset({BROWSER_HTTP_NO_COOKIES_NOTE})


def _load_browser_login():
    """仅在使用浏览器登录时加载可选组件。"""
    from . import browser_login

    return browser_login


def _find_login_browser(settings: AppSettings | None = None) -> object:
    """浏览器登录与 PDF 导出共用浏览器设置。"""
    backend = _load_browser_login()
    explicit = (settings or AppSettings.load()).pdf_browser
    return backend.find_browser(explicit or None)


def _waiting_status(waited: int | None, stamp: str = "", browser_name: str = "") -> str:
    """登录就绪和后续计时共用浏览器名称与窗口号。"""
    stamp = str(stamp or "").strip()
    target = f"窗口号 {stamp}" if stamp else "独立浏览器窗口"
    if browser_name:
        target = f"{browser_name} · {target}"
    elapsed = f" · 已等待 {waited} 秒" if waited is not None else ""
    return f"等待登录 · {target}{elapsed}"


def verify_userhash_live(client, userhash: str) -> str | None:
    """区分站点要求重新登录与暂时无法完成验证。"""
    index_url = f"{client.SITE}/Member/User/Cookie/index.html"
    client.import_userhash(userhash)
    try:
        raw, final_url = client._request_following_jumps(index_url, timeout=15.0)
    except Exception as exc:  # noqa: BLE001
        return BROWSER_VERIFY_FAILED_MESSAGE.format(detail=str(exc)[:120])
    if "login" in final_url:
        return BROWSER_STALE_COOKIE_MESSAGE
    text = raw.decode("utf-8", "replace")
    if "login" in client.jump_page_url(text):
        return BROWSER_STALE_COOKIE_MESSAGE
    return None


BROWSER_INTRO = (
    "请核对底部的窗口号，在对应的浏览器窗口登录 X 岛。登录成功后会自动返回。\n"
    "程序与日常浏览器的登录状态相互独立。"
)
BROWSER_SUPPORT = "支持 Edge、Chrome、Chromium 和 Brave，不支持 Firefox。"


class BrowserLoginDialog(BrowserDialogView):
    """后台线程负责浏览器操作，Tk 主线程通过消息队列更新界面。"""

    def _worker(self) -> None:
        """启动独立浏览器并等待登录。此线程不直接访问 Tk 控件。"""
        try:
            backend = _load_browser_login()
        except Exception:
            self._queue.put(
                ("error", f"当前版本缺少浏览器登录组件。\n{BROWSER_UNAVAILABLE_TIP}")
            )
            return
        try:
            # 浏览器登录和 PDF 使用同一项浏览器设置。
            info = _find_login_browser(self.settings)
        except Exception as exc:
            self._queue.put(("error", f"查找浏览器失败。\n{exc}"))
            return
        if info is None:
            self._queue.put(("error", f"未找到可用的浏览器。{BROWSER_SUPPORT}\n{BROWSER_UNAVAILABLE_TIP}"))
            return
        self._queue.put(("browser", f"浏览器：{info.name}（{info.path}）"))
        # 本次登录的窗口号同时显示在对话框和浏览器横幅上。
        stamp = f"{random.randrange(0x10000):04X}"
        self._stamp = stamp
        if self._stop.is_set():
            return
        browser = None
        try:
            profile = backend.user_data_dir(Path(self.settings.config_path).parent)
            # 启动前登记实例，允许主线程在启动过程中取消。
            browser = backend.LoginBrowser(
                info, profile, self.settings.proxy or "", timeout=BROWSER_START_TIMEOUT
            )
            self._browser = browser
            browser.start()
            census = str(getattr(browser, "census_note", "") or "")
            if census:
                self._queue.put(("census", census))
            # 保留启动失败及备用资料目录信息，供「查看详情」显示。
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
            if self._stop.is_set():
                # 主线程可能已清空 self._browser，使用局部引用释放进程。
                self._release_browser(browser)
                return
            # 交给会话选择页面。连接浏览器端点时，首个标签页可能尚未创建。
            session = backend._new_session(
                browser.browser_ws_url, failure_hint=browser.devtools_failure_hint
            )
            self._session = session
            session.connect()
            if self._stop.is_set():
                self._release_browser(browser)
                return
            # 初始标签页可能停留在空白页，只在启动时尝试打开登录页。
            try:
                backend.ensure_login_page(session)
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("notice", "登录页未能自动打开。请在对应的浏览器窗口中打开 X 岛登录页。"))
                self._queue.put(("note", f"打开登录页失败：{exc}"))
        except Exception as exc:
            # 握手失败时也要关闭已启动的进程，并保留失败原因。
            if browser is not None:
                census = str(getattr(browser, "census_note", "") or "")
                if census:
                    self._queue.put(("census", census))
                for note in getattr(browser, "attempt_notes", ()) or ():
                    if note:
                        self._queue.put(("note", note))
                self._release_browser(browser)
            if not self._stop.is_set():
                self._queue.put(("error", f"打开浏览器失败，请检查浏览器设置。\n{exc}"))
            return
        # 启动期间可能切换到备用浏览器，以最终启动的实例为准。
        browser_name = getattr(getattr(browser, "info", None), "name", None) or info.name
        self._queue.put(("ready", _waiting_status(None, stamp, browser_name)))

        started = time.monotonic()
        deadline = started + BROWSER_LOGIN_TIMEOUT
        extra_left = BROWSER_LOGIN_EXTRA_ROUNDS
        next_leaf = started + BROWSER_LEAF_SECONDS
        next_progress = started + BROWSER_PROGRESS_SECONDS
        read_failures = 0
        nudged = False
        verified: str | None = None
        said_dead = False
        leaf_hint = ""
        leaf_hints: list[str] = []
        next_http = started
        next_procs = started
        last_http_jar = ""
        forensics_line = ""
        # 仅当诊断状态有变化时才输出日志。
        windows_tag = ""
        stale_tag = ""
        procs_tag = ""
        contexts_tag = ""
        pages_tag = ""
        jar_tag = Path(str(getattr(browser, "used_profile", "") or "")).name
        # 不同目录可能同名，诊断时保留本机路径。
        jar_path = str(getattr(browser, "used_profile", "") or "")
        self._jar_path = jar_path
        link_tag = f"端口{browser.port}" if getattr(browser, "port", None) else ""
        witness_key: tuple[str, int] = ("", -1)
        next_witness = started + BROWSER_WITNESS_SECONDS
        next_local = started
        logged_in_since: float | None = None
        early_dumped = False
        # 一轮轮询可能更新多次提示，最后再显示诊断文件位置。
        dump_note = ""
        sent_dump_note = ""
        jar_path_checked = False
        # 统计一次轮询耗时，不含轮询间隔。
        round_t0 = time.monotonic()
        last_round_seconds = 0.0
        while not self._stop.is_set():
            process = browser.process
            if process is not None and process.poll() is not None:
                self._queue.put(("browser_closed", None))
                return
            try:
                # 登录期间可能打开新标签或关闭原标签。
                session.retarget()
                # 页面跳转后恢复窗口号，兼容旧版横幅接口。
                banner = getattr(backend, "ensure_watch_banner", None)
                if callable(banner):
                    try:
                        banner(session, stamp, getattr(browser, "port", None))
                    except TypeError:
                        banner(session, stamp)
                value, fill_note = self._read_userhash(backend, session)
                # 进程实际使用的资料目录可能与启动时指定的目录不同。
                if not jar_path_checked:
                    jar_path_checked = True
                    ask_owner = getattr(backend, "profile_of_process", None)
                    owner_pid = int(getattr(process, "pid", 0) or 0)
                    if owner_pid and callable(ask_owner):
                        try:
                            real_path = str(ask_owner(owner_pid) or "")
                        except Exception:  # noqa: BLE001
                            real_path = ""
                        if real_path and os.path.normcase(real_path) != os.path.normcase(jar_path):
                            jar_path = real_path
                            self._jar_path = real_path
                            real_name = Path(real_path).name
                            if real_name:
                                jar_tag = real_name
                if fill_note and fill_note not in leaf_hints:
                    leaf_hints.append(fill_note)
                    self._queue.put(("hint", fill_note))
                leaf_now = time.monotonic()
                # 离开登录页只表示可以再次检查登录状态，最终结果由站点验证。
                if not value:
                    try:
                        page_url = str(session.current_url() or "")
                    except Exception:  # noqa: BLE001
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
                                except Exception:  # noqa: BLE001
                                    found = ""
                                if found:
                                    value = found
                                    self._queue.put(
                                        (
                                            "hint",
                                            "已在页面本地存储中检测到登录信息。",
                                        )
                                    )
                    else:
                        logged_in_since = None
                if leaf_now >= next_witness:
                    next_witness = leaf_now + BROWSER_WITNESS_SECONDS
                    witness = getattr(backend, "browser_jar_witness", None)
                    if callable(witness):
                        try:
                            line = str(
                                witness(str(getattr(browser, "browser_ws_url", "") or "")) or ""
                            )
                        except Exception:  # noqa: BLE001
                            line = ""
                        if line:
                            # 耗时按 5 秒分组，避免轻微波动产生重复日志。
                            tempo = int(max(0.0, last_round_seconds) // 5.0)
                            if (line, tempo) != witness_key:
                                witness_key = (line, tempo)
                                self._queue.put(
                                    (
                                        "forensics",
                                        f"轮询诊断：前次轮询耗时 {int(last_round_seconds)} 秒｜{line}",
                                    )
                                )
                # 登录页已跳转但验证迟迟没有完成时，保存一次诊断摘要。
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
                            f"登录诊断摘要已保存至 {dump_now}"
                        )
                if not value and leaf_now >= next_leaf:
                    jar_note = self._jar_summary(backend, session)
                    if jar_note and jar_note != self._jar_note:
                        # 登录期间浏览器饼干可能变化，超时详情只保留最新状态。
                        if self._jar_note in leaf_hints:
                            leaf_hints.remove(self._jar_note)
                        self._jar_note = jar_note
                        if jar_note not in leaf_hints:
                            leaf_hints.append(jar_note)
                        self._queue.put(("hint", jar_note))
                    # 备用窗口和同一浏览器中的其他上下文分别检查。
                    windows_tag = ""
                    look_around = getattr(backend, "userhash_across_windows", None)
                    jar_profile = getattr(browser, "profile", None)
                    if not value and callable(look_around) and jar_profile is not None:
                        try:
                            found_value, notes = look_around(
                                jar_profile, skip_port=getattr(browser, "port", None)
                            )
                        except Exception:  # noqa: BLE001
                            found_value, notes = "", []
                        windows_tag = "；".join(str(note) for note in notes)
                        if found_value:
                            value = found_value
                            note = (
                                f"其他登录窗口检测到登录信息（{windows_tag}）。"
                            )
                            if note not in leaf_hints:
                                leaf_hints.append(note)
                            self._queue.put(("hint", note))
                    contexts_tag = ""
                    if not value:
                        look_aside = getattr(backend, "userhash_across_contexts", None)
                        browser_ws = str(getattr(browser, "browser_ws_url", "") or "")
                        if callable(look_aside) and browser_ws:
                            try:
                                found_value, notes = look_aside(browser_ws)
                            except Exception:  # noqa: BLE001
                                found_value, notes = "", []
                            contexts_tag = "；".join(str(note) for note in notes)
                            if found_value:
                                value = found_value
                                note = (
                                    f"其他浏览器上下文检测到登录信息（{contexts_tag}）。"
                                )
                                if note not in leaf_hints:
                                    leaf_hints.append(note)
                                self._queue.put(("hint", note))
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
                            except Exception:  # noqa: BLE001
                                pages_tag = ""
                    # 查询进程有额外开销，按独立间隔刷新。
                    if jar_profile is not None and leaf_now >= next_procs:
                        next_procs = leaf_now + BROWSER_PROCS_SECONDS
                        stale_probe = getattr(backend, "stale_window_dirs", None)
                        if callable(stale_probe):
                            try:
                                names = [str(name) for name in stale_probe(jar_profile)]
                            except Exception:  # noqa: BLE001
                                names = []
                            stale_tag = "、".join(names[:3])
                        pids_probe = getattr(backend, "profile_process_pids", None)
                        if callable(pids_probe):
                            try:
                                pids = [int(pid) for pid in pids_probe(jar_profile)]
                            except Exception:  # noqa: BLE001
                                pids = []
                            procs_tag = str(len(pids))
                    # 轮询期间禁止跳转，避免反复刷新站点的倒计时页。
                    value, detail, _navigated = self._try_leaf_cookie(
                        backend,
                        session,
                        navigate=False,
                    )
                    next_leaf = leaf_now + BROWSER_LEAF_SECONDS
                    if detail and detail != leaf_hint:
                        leaf_hint = detail
                        if detail not in leaf_hints:
                            leaf_hints.append(detail)
                        self._queue.put(("hint", detail))
                    if not value:
                        # 状态改变时立即重试，未改变时仍按间隔检查。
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
                                # 页面诊断可能占多行。末行说明跳过验证时，只记日志。
                                if http_detail.rpartition("\n")[2] in _QUIET_HTTP_NOTES:
                                    self._queue.put(("log", http_detail))
                                else:
                                    self._http_note = http_detail
                                    if http_detail not in leaf_hints:
                                        leaf_hints.append(http_detail)
                                    self._queue.put(("http", http_detail))
                    if not value:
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
                                # 兼容仅支持基本参数的旧版诊断接口。
                                line = str(
                                    forensics(session, jar_tag=jar_tag, link_tag=link_tag) or ""
                                )
                            except Exception:  # noqa: BLE001
                                line = ""
                            if line and line != forensics_line:
                                forensics_line = line
                                self._queue.put(("forensics", line))
                    if not value:
                        # 前面的检查可能耗时较长，休眠前再确认一次。
                        late_value, late_note = self._read_userhash(backend, session)
                        if late_value:
                            value = late_value
                        elif late_note and late_note not in leaf_hints:
                            leaf_hints.append(late_note)
                if value and value != verified:
                    # 历史登录状态可能已过期，使用当前浏览器的请求信息向站点验证。
                    if self._browser_ua is None:
                        self._browser_ua = self._read_browser_ua(backend, session)
                    if self._browser_ua:
                        self.client.user_agent = self._browser_ua
                    # 站点验证可能依赖同一会话中的其他饼干。
                    self._carry_browser_jar(backend, session)
                    note = verify_userhash_live(self.client, value)
                    if note is None:
                        verified = value
                        if value != self.client.import_userhash(value):
                            # 导入结果与验证值不一致，重新验证。
                            verified = None
                            continue
                        drop_banner = getattr(backend, "remove_watch_banner", None)
                        if callable(drop_banner):
                            try:
                                drop_banner(session)
                            except Exception:  # noqa: BLE001
                                pass
                        # 正常登录默认不写诊断文件。
                        if os.environ.get("XDAO_LOGIN_DUMP"):
                            dumped = self._write_jar_dump(
                                backend, session, browser, self._stamp, self._jar_path
                            )
                            if dumped:
                                self._queue.put(("forensics", f"登录诊断摘要已保存至 {dumped}"))
                        self._queue.put(("ok", value))
                        return
                    if note:
                        if note not in leaf_hints:
                            leaf_hints.append(note)
                        if not said_dead:
                            said_dead = True
                            self._queue.put(("notice", note.partition("详情：")[0]))
                            self._queue.put(("forensics", f"登录验证：{note}"))
                            self._queue.put(
                                ("hint", f"登录验证未通过。{note}")
                            )
                read_failures = 0
            except Exception as exc:
                # 关闭或切换标签可能导致短暂断连，只统计连续失败。
                read_failures += 1
                if read_failures == 1:
                    self._queue.put(
                        (
                            "hint",
                            f"读取登录状态时出错，将自动重试。详情：{exc}",
                        )
                    )
                if read_failures >= BROWSER_READ_RETRY_LIMIT:
                    self._queue.put(("error", f"无法读取浏览器登录状态。\n{exc}"))
                    return
                self._stop.wait(BROWSER_POLL_SECONDS)
                continue
            now = time.monotonic()
            if now >= next_progress:
                next_progress = now + BROWSER_PROGRESS_SECONDS
                self._queue.put(("status", _waiting_status(int(now - started), stamp, browser_name)))
            if not nudged and now - started >= BROWSER_PASTE_NUDGE_SECONDS:
                nudged = True
                self._queue.put(("paste_nudge", None))
            if now >= deadline:
                # 浏览器仍打开时允许有限次数的延长等待。
                process = browser.process
                if extra_left > 0 and (process is None or process.poll() is None):
                    extra_left -= 1
                    deadline = now + BROWSER_LOGIN_TIMEOUT
                else:
                    break
            if dump_note and dump_note != sent_dump_note:
                sent_dump_note = dump_note
                self._queue.put(("hint", dump_note))
                self._queue.put(("forensics", dump_note))
            last_round_seconds = max(0.0, time.monotonic() - round_t0)
            round_t0 = time.monotonic()
            self._stop.wait(BROWSER_POLL_SECONDS)
        if not self._stop.is_set():
            dump_path = self._write_jar_dump(backend, session, browser, stamp, jar_path)
            if dump_path is not None:
                self._jar_dump_written = True
                dump_line = f"登录诊断摘要已保存至 {dump_path}"
                self._queue.put(("hint", dump_line))
                self._queue.put(("forensics", dump_line))
            # 超时详情最多显示最近三项不同的检查结果。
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
        """导入站点验证需要的会话信息。成功后不重复导入。"""
        if self._session_jar_carried:
            return
        reader = getattr(backend, "read_site_cookies", None)
        importer = getattr(self.client, "import_cookies", None)
        if not (callable(reader) and callable(importer)):
            return
        try:
            items = reader(session)
        except Exception:  # noqa: BLE001
            return
        try:
            count = int(importer(items) or 0)
        except Exception:  # noqa: BLE001
            return
        if count:
            self._session_jar_carried = True
            # 日志仅记录数量。
            self._queue.put(
                (
                    "forensics",
                    f"已导入 {count} 项站点会话信息。",
                )
            )

    @staticmethod
    def _timeout_message(steps: list[str], diagnosis: str, waited: float | None = None) -> str:
        """首行显示超时状态，后续诊断仅在展开详情时显示。"""
        waited_minutes = (
            BROWSER_LOGIN_TIMEOUT if waited is None else max(waited, BROWSER_LOGIN_TIMEOUT)
        ) / 60
        elapsed = f"（已等待 {waited_minutes:.0f} 分钟）" if waited_minutes >= 1 else ""
        lines = [f"登录超时{elapsed}。"]
        records = []
        for step in steps:
            labeled = BrowserDialogView._response_text(step)
            records.append(labeled if diagnosis.endswith(labeled) else step)
        if len(records) == 1:
            lines.append(f"检查结果：{records[0]}")
        elif records:
            lines.append("检查记录：")
            lines.extend(f"{number} {text}" for number, text in zip("①②③", records, strict=False))
        return BrowserDialogView._append_diagnosis("\n".join(lines), diagnosis)

    @staticmethod
    def _read_userhash(backend, session) -> tuple[str | None, str]:
        """按相关地址读取登录状态，必要时补查站点饼干。返回值仍需验证。"""
        urls = backend.cookie_urls_for(session)
        url_cookies = session.read_cookies(urls)
        value = backend.userhash_from_cookies(url_cookies)
        if value:
            return value, ""
        try:
            merged = backend.read_site_cookies(session, urls)
        except Exception:  # noqa: BLE001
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
                "已从站点饼干中补充读取 userhash"
                f"（域={item.get('domain') or '？'}、路径={item.get('path') or '/'}）。"
            )
        else:
            note = "已从站点饼干中补充读取 userhash。"
        return value, note

    @staticmethod
    def _try_leaf_cookie(
        backend,
        session,
        *,
        navigate: bool = True,
        waiting_for_login: bool = True,
    ) -> tuple[str | None, str, bool]:
        """检查饼干页，返回候选值、诊断信息和页面跳转标记。"""
        try:
            result = backend.fetch_leaf_cookie(
                session, navigate=navigate, waiting_for_login=waiting_for_login
            )
        except Exception as exc:  # noqa: BLE001
            return None, f"读取「我的饼干」失败：{exc}", False
        value = str(getattr(result, "value", "") or "").strip()
        detail = str(getattr(result, "detail", "") or "")
        navigated = bool(getattr(result, "navigated", False))
        if value and backend.looks_like_userhash(value):
            return value, detail, navigated
        if value:
            shape = f"userhash 格式无效（{_describe_value_shape(value)}）"
            return None, f"{detail}\n{shape}。" if detail else f"{shape}。", navigated
        return None, detail, navigated

    @staticmethod
    def _write_jar_dump(backend, session, browser, stamp: str, jar_path: str) -> str | None:
        """保存仅含状态和计数的诊断摘要，写入失败时返回 None。"""
        dump_jar = getattr(backend, "jar_dump", None)
        write_dump = getattr(backend, "write_jar_dump", None)
        if not (callable(dump_jar) and callable(write_dump)):
            return None
        try:
            urls = backend.cookie_urls_for(session)
        except Exception:  # noqa: BLE001
            urls = []
        ws_url = str(getattr(browser, "browser_ws_url", "") or "")
        try:
            try:
                data = dump_jar(session, page_urls=urls, browser_ws_url=ws_url, profile_path=jar_path)
            except TypeError:
                data = dump_jar(session, page_urls=urls, browser_ws_url=ws_url)
            return write_dump(data, stamp=stamp)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _jar_summary(backend, session) -> str:
        """诊断信息仅描述饼干名、缺失项和格式，不包含饼干值。"""
        try:
            cookies = backend.read_site_cookies(session)
        except Exception as exc:  # noqa: BLE001
            return f"无法读取浏览器饼干：{exc}"
        names = backend.summarize_cookies(cookies)
        if not names:
            return "未检测到 X 岛饼干。"
        # 区分空值与未设置，以便排查登录状态。
        blank = [
            str(item.get("name") or "").strip()
            for item in cookies or []
            if isinstance(item, dict)
            and str(item.get("name") or "").strip()
            and not str(item.get("value") or "")
        ]
        empty_note = f"空值 {len(blank)} 项：{'、'.join(blank)}；" if blank else ""
        pick = getattr(backend, "userhash_from_cookies", None)
        if not callable(pick):  # pragma: no cover - 兼容未实现此接口的替身
            return f"浏览器饼干：{names}。"
        if pick(cookies):
            tail = "已检测到 userhash"
        else:
            entries = getattr(backend, "named_userhash_entries", None)
            named = entries(cookies) if callable(entries) else []
            if named:
                shape = _describe_value_shape(str(named[0].get("value") or ""))
                tail = f"userhash 格式无效（{shape}）"
            else:
                tail = "缺少 userhash"
        return f"浏览器饼干：{names}（{empty_note}{tail}）。"

    @staticmethod
    def _jar_signature_now(backend, session) -> tuple[tuple[str, str], ...] | str:
        """读取当前会话标记，读取异常时返回空字符串。"""
        try:
            cookies = backend.read_site_cookies(session)
        except Exception:  # noqa: BLE001
            return ""
        return _jar_signature(cookies)

    @staticmethod
    def _leaf_from_page_fetch(backend, session) -> tuple[str | None, str]:
        """通过当前页面检查登录状态，不改变用户正在查看的页面。"""
        fetcher = getattr(backend, "apply_leaf_cookie_in_browser", None)
        if not callable(fetcher):
            return None, ""
        try:
            result = fetcher(session)
        except Exception as exc:  # noqa: BLE001
            return None, f"页面请求失败：{exc}"
        value = str(getattr(result, "value", "") or "").strip()
        detail = str(getattr(result, "detail", "") or "")
        if value and backend.looks_like_userhash(value):
            return value, detail
        if value:
            shape = f"页面返回的 userhash 格式无效（{_describe_value_shape(value)}）"
            return None, f"{detail}\n{shape}。" if detail else f"{shape}。"
        if detail:
            return None, f"页面请求：{detail}"
        return None, ""

    @staticmethod
    def _read_browser_ua(backend, session) -> str:
        """读取浏览器的 User-Agent，失败时使用客户端默认值。"""
        read_ua = getattr(backend, "read_user_agent", None)
        if not callable(read_ua):
            return ""
        try:
            return str(read_ua(session) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _try_leaf_cookie_http(backend, session) -> tuple[str | None, str]:
        """先检查当前页面，必要时再请求站点，保留两次检查的结果。"""
        page_value, first_note = BrowserLoginDialog._leaf_from_page_fetch(backend, session)
        if page_value:
            return page_value, first_note
        try:
            cookies = backend.read_site_cookies(session)
        except Exception as exc:  # noqa: BLE001
            return None, _joined_leaf_notes(first_note, f"读取浏览器饼干失败：{exc}")
        if not cookies:
            return None, _joined_leaf_notes(first_note, BROWSER_HTTP_NO_COOKIES_NOTE)
        user_agent = BrowserLoginDialog._read_browser_ua(backend, session)
        try:
            result = backend.apply_leaf_cookie_over_http(cookies, user_agent=user_agent)
        except Exception as exc:  # noqa: BLE001
            return None, _joined_leaf_notes(first_note, f"站点请求失败：{exc}")
        value = str(getattr(result, "value", "") or "").strip()
        detail = str(getattr(result, "detail", "") or "")
        if value and backend.looks_like_userhash(value):
            return value, detail
        if value:
            # 只记录格式信息，避免将凭据写入日志。
            shape = f"站点返回的 userhash 格式无效（{_describe_value_shape(value)}）"
            note = f"{detail}\n{shape}。" if detail else f"{shape}。"
            return None, _joined_leaf_notes(first_note, note)
        if not detail:
            detail = "站点未返回饼干或错误说明。"
        return None, _joined_leaf_notes(first_note, detail)


def _describe_value_shape(value: str) -> str:
    """描述长度和字符分布，避免在诊断中输出原值。"""
    text = str(value or "")
    wide = sum(1 for character in text if ord(character) >= 128)
    escaped = text.count("%")
    head = "字母数字" if text[:1].isalnum() and text[:1].isascii() else "非字母数字"
    return f"{len(text)} 个字符，{wide} 个非 ASCII，{escaped} 个百分号，开头是{head}"


def _joined_leaf_notes(page_note: str, http_note: str) -> str:
    """按检查顺序合并非空诊断。"""
    if not page_note:
        return http_note
    if not http_note:
        return page_note
    if http_note not in _QUIET_HTTP_NOTES and not http_note.startswith(("站点响应：", "站点请求失败：")):
        http_note = f"站点响应：{http_note}"
    return f"{page_note}\n{http_note}"


def _jar_signature(cookies) -> tuple[tuple[str, str], ...]:
    """生成与顺序无关的内存标记，用于判断登录信息是否变化。禁止记录到日志。"""
    items: list[tuple[str, str]] = []
    for item in cookies or []:
        if not isinstance(item, dict):
            continue
        items.append((str(item.get("name") or ""), str(item.get("value") or "")))
    items.sort()
    return tuple(items)


def _jar_holds_a_session(cookies) -> bool:
    """判断是否有非空的非匿名饼干，不能据此确认登录有效。"""
    for item in cookies or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip().lower()
        value = str(item.get("value") or "").strip()
        if name and name != "phpsessid" and value:
            return True
    return False


def _spawn(command: list[str]) -> None:
    """启动独立进程。资源管理器的退出码不能用于判断目录是否打开。"""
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
        # 登录窗口通过 master.app 登记，主窗口关闭时统一取消。
        root.app = self
        resolve_fonts(root)
        self.settings = settings if settings is not None else AppSettings.load()
        # 控件创建时读取字号和配色，之后切换外观需要重建界面。
        self._font_scale = theme.set_font_scale(self.settings.ui_font_scale)
        self._theme_name = theme.palette(self.settings.theme_name).name
        self.style = apply_theme(root, theme.palette(self._theme_name))
        refresh_colors()
        # Tk 创建根窗口后才能查询系统字体，更新模块导入时的默认值。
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
        self._clearing_cache = False
        # 防止重复执行关闭流程。
        self._closing = False
        # 主窗口关闭前依次取消仍在运行的登录窗口。
        self._login_dialogs: list[BrowserLoginDialog] = []
        # 抓取和导出共用当前批次的取消信号。
        self._export_stop: threading.Event | None = None
        self._last_failed: list[str] = []
        # 有筛选条件时展开筛选区。更换主题或字号时保留当前状态。
        self._advanced_options_open = bool(
            self.settings.include_hashes or self.settings.max_pages or self.settings.until_thread_id
            or self.settings.until_floor or self.settings.until_post_id
        )
        self._error_cursor = "1.0"
        # 保留本次实际使用的导出目录，供完成提示显示。
        self._output_dir = ""
        # 手动选择的目录不可写时直接报错，只有默认目录允许自动替换。
        self._dir_pinned = False
        self._cookie_queue: queue.Queue = queue.Queue()

        # 编辑窗口直接修改规则对象。保留初始值和无效项的位置，便于只写回改过的规则。
        saved = watch_list.saved_targets(self.settings.watch_targets)
        self.watch_targets: list[WatchTarget] = [target for target in saved if target is not None]
        self._saved_watch_targets = [
            (target, target.to_dict() if target is not None else None) for target in saved
        ]
        skipped = len(saved) - len(self.watch_targets)
        self.watch_queue: queue.Queue = queue.Queue()
        self._watching = False
        self._watch_stopping = False
        self._watch_stop: threading.Event | None = None
        # 在主线程发通知，避免阻塞监控线程。
        self._watch_notifier: Notifier | None = None
        self._watch_dialog: WatchDialog | None = None
        self._selftest_dialog: SelftestDialog | None = None
        self._update_result: object | None = None
        self._update_button: ttk.Button | None = None
        self._checking_update = False
        self._update_queue: queue.Queue = queue.Queue()
        # 升级包下载、自检和替换文件共用一个进度队列。
        self._upgrading = False
        self._upgrade_spawned = False
        self._upgrade_queue: queue.Queue = queue.Queue()
        # 切换主题时按此列表销毁并重建控件。
        self._widget_roots: list[tk.Misc] = []

        # 启动检测工具按同一标题查找主窗口。
        root.title(WINDOW_TITLE)
        root.geometry("%dx%d" % self._scaled_window_size(1060, 760))
        root.minsize(*self._scaled_window_size(940, 680))

        self._build_ui()
        self.refresh_cache_info()
        self.log("就绪。")
        if getattr(self.settings, "load_failed", False) is True:
            self.log(_CONFIG_UNREADABLE + "本次更改仅在当前窗口有效。")
        if skipped:
            self.log(f"已跳过 {skipped} 条无效监控记录，原记录仍保留在配置文件中。")
        if not maintenance:  # 截图预览不检查更新，也不启动磁盘清理。
            return
        # 后台检查更新，仅在日志中提示。
        self.root.after(1200, lambda: self.check_update(silent=True))
        threading.Thread(target=self._cleanup_old_backups, daemon=True).start()
        # 异步清理过期的临时资料，保留新建或仍在使用的目录。
        threading.Thread(target=self._sweep_temp_profiles, daemon=True).start()
        # 等待升级辅助进程退出后再清理暂存目录。
        self.root.after(3000, lambda: threading.Thread(
            target=self._cleanup_staging_leftovers, daemon=True).start())

    def _cleanup_old_backups(self) -> None:
        try:
            from . import updater

            updater.cleanup_backups()
        except Exception:  # noqa: BLE001
            pass

    def _sweep_temp_profiles(self) -> None:
        """在后台回收异常退出遗留的临时目录和备用目录。"""
        try:
            from . import browser_login

            browser_login.sweep_stale_temp_profiles()
            profile = browser_login.user_data_dir(Path(self.settings.config_path).parent)
            browser_login.sweep_stale_fallback_profiles(profile)
            # 保留仍有登录信息的窗口。
            browser_login.sweep_orphan_profiles(profile)
        except Exception:  # noqa: BLE001
            pass

    def _cleanup_staging_leftovers(self) -> None:
        try:
            from . import updater

            # 升级辅助进程可能尚未退出。
            updater.cleanup_staging_leftovers_at_startup()
        except Exception:  # noqa: BLE001
            pass

    def save_settings(self, *, loud: bool = False) -> bool:
        """返回保存结果。首次失败写入日志，显式保存失败时每次都提示。"""
        if getattr(self.settings, "load_failed", False) is True:
            if loud:
                self.log(_CONFIG_UNREADABLE)
            return False
        ok = bool(self.settings.save())
        if not ok and (loud or not getattr(self, "_settings_save_warned", False)):
            self._settings_save_warned = True
            self.log(
                f"无法保存设置至 {self.settings.config_path}。本次更改仅在当前窗口有效，请检查目录写入权限。"
            )
        return ok

    def parse_hashes(self) -> list[str]:
        return self.settings.parse_hashes(self.hashes_var.get())

    def max_pages_limit(self) -> int:
        """留空或填 0 时使用抓取器的默认安全上限。"""
        return _max_pages_text(self.max_pages_var.get())

    def until_thread_id(self) -> int | None:
        """返回包含在导出范围内的最大串号。"""
        return parse_thread_id(_until_thread_text(self.until_thread_var.get()))

    def validate_export_range(self, *, parent: tk.Misc | None = None) -> tuple[int, int | None] | None:
        """导出和添加监控前检查主窗口的范围，输入无效时终止操作。"""
        try:
            field = "max_pages_entry"
            pages = self.max_pages_limit()
            field = "until_thread_entry"
            until = self.until_thread_id()
            if parent is None:  # 添加监控时只检查清单和页数限制。
                field = "until_floor_entry"
                parse_post_limit(self.until_floor_var.get(), floor=True)
                field = "until_post_id_entry"
                parse_post_limit(self.until_post_id_var.get(), floor=False)
            return pages, until
        except ValueError as exc:
            message = str(exc)
        if parent is not None:
            message += "\n\n请在主窗口的「筛选与范围」中修改。"
        messagebox.showwarning("请检查筛选与范围", message, parent=parent or self.root)
        if parent is None:
            if not self._advanced_options_open:
                self.toggle_advanced_options()
            entry = getattr(self, field)
            entry.focus_set()
            entry.selection_range(0, tk.END)
        return None

    def persist_prefs(self) -> None:
        self.settings.output_dir = self.output_var.get().strip() or None
        self.settings.scope = self.scope_var.get()
        self.settings.format_key = self.current_format()
        self.settings.include_hashes = self.hashes_var.get().strip()
        self.settings.use_cache = bool(self.use_cache_var.get())
        self.settings.notify = bool(self.notify_var.get())
        self.settings.image_mode = self.current_image_mode()
        # 范围尚未填完时保留上次有效值。
        with suppress(ValueError):
            self.settings.max_pages = self.max_pages_limit()
        with suppress(ValueError):
            self.settings.until_thread_id = _until_thread_text(self.until_thread_var.get())
        with suppress(ValueError):
            self.settings.until_floor = parse_post_limit(self.until_floor_var.get(), floor=True)
        with suppress(ValueError):
            self.settings.until_post_id = parse_post_limit(self.until_post_id_var.get(), floor=False)
        self.save_settings()

    def persist_watch_targets(self) -> bool:
        """按对象匹配原记录，区分配置中内容相同的多条规则。"""
        remaining = {id(target): target for target in self.watch_targets}
        records: list[object] = []
        saved = []
        for record, (target, previous) in zip(self.settings.watch_targets, self._saved_watch_targets, strict=True):
            if target is None:
                records.append(record)
                saved.append((None, None))
                continue
            if remaining.pop(id(target), None) is None:
                continue
            current = target.to_dict()
            if current != previous:
                record = {**record, **current}
                record.pop("include_hashes", None)
            records.append(record)
            saved.append((target, current))
        for target in remaining.values():
            current = target.to_dict()
            records.append(current)
            saved.append((target, current))

        self.settings.watch_targets = records
        self._saved_watch_targets = saved
        if not self.save_settings():
            self.log("监控列表保存失败，本次更改仅在当前窗口有效。")
            return False
        return True

    def apply_settings_to_client(self) -> None:
        self.client.apply_config(self.settings)

    # ---------- 交互 ----------

    def show_login_state(self) -> None:
        """角标只表示已配置登录。读取配置或粘贴饼干不会向站点验证有效期。

        角标没有绑定 status_var，登录状态改变后要同时更新两处文字。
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
            messagebox.showinfo("任务进行中", f"请等{self._busy_reason()}结束后再切换登录。")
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
                    reason = (
                        _CONFIG_UNREADABLE if getattr(self.settings, "load_failed", False) is True
                        else f"请检查配置目录的写入权限。\n\n{self.settings.config_path}"
                    )
                    messagebox.showwarning(
                        "未能保存登录配置",
                        f"本次登录仅在当前窗口有效。{reason}",
                    )
        except XdaoError as exc:
            messagebox.showerror("无法打开登录页", str(exc))
        except Exception as exc:
            messagebox.showerror("登录出错", str(exc))

    def open_settings(self) -> None:
        dialog = SettingsDialog(self.root, self.settings, use_cache=self.use_cache_var.get())
        self.root.wait_window(dialog)
        if dialog.saved is None:
            return
        self.use_cache_var.set(self.settings.use_cache)
        self.apply_settings_to_client()
        self.refresh_cache_info()
        if dialog.saved or self.save_settings(loud=True):
            self.log(
                f"设置已保存：超时 {self.settings.timeout:g} 秒、重试 {self.settings.retries} 次、"
                f"间隔 {self.settings.throttle:g} 秒、代理 "
                f"{'已设置' if self.settings.proxy else '直连'}、缓存 "
                f"{'启用' if self.settings.use_cache else '关闭'}。"
            )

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

    # 导出与监控共享缓存和文件名。必须等后台任务结束后才能启动下一项任务。
    def is_busy(self) -> bool:
        """导出、监控和缓存清理互斥，监控完全退出后再放行。"""
        return (
            self._exporting or self._watching or getattr(self, "_watch_stopping", False)
            or getattr(self, "_clearing_cache", False)
        )

    def _busy_reason(self) -> str:
        if getattr(self, "_clearing_cache", False):
            return "清理缓存"
        return "导出" if self._exporting else "监控"

    def _refuse_when_busy(self, doing: str) -> bool:
        """任务冲突时提示用户，并返回 True 阻止重复启动。"""
        if not self.is_busy():
            return False
        what = self._busy_reason()
        messagebox.showinfo(
            "任务进行中",
            f"正在{what}，请等任务结束后再{doing}，以免同时读写缓存。",
        )
        return True

    def on_close(self) -> None:
        """取消导出、监控和登录，等待后台任务释放资源后关闭主窗口。"""
        if self._closing:
            return
        self._closing = True
        try:
            self.cancel_export()
        except Exception:  # pragma: no cover
            pass
        try:
            self.stop_watching()
        except Exception:  # pragma: no cover
            pass
        for dialog in list(self._login_dialogs):
            try:
                dialog._on_cancel()
            except Exception:  # pragma: no cover
                pass
        # 给导出线程留出关闭 PDF 浏览器的时间。
        self.root.after(1200, self._destroy_root)

    def _destroy_root(self) -> None:  # pragma: no cover - 需要真实事件循环
        try:
            self.root.destroy()
        except tk.TclError:
            pass

def run() -> None:
    # 在创建窗口前启用 DPI 感知，避免系统对整窗进行位图缩放。
    enable_dpi_awareness()
    theme.set_dpi_scale(system_scale())
    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001
        _report_fatal("启动界面失败", exc)
        raise SystemExit(1) from None

    # 打包版没有标准错误输出，回调异常需写入界面日志并通知用户。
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

    # 主窗口负责取消任务并释放相关浏览器。
    on_close = getattr(app, "on_close", None)
    if callable(on_close):
        root.protocol("WM_DELETE_WINDOW", on_close)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass


def _report_fatal(title: str, exc: BaseException) -> None:
    """界面初始化失败时显示原始错误，避免弹窗异常掩盖原因。"""
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        import tkinter.messagebox as fallback_box

        fallback_box.showerror(
            title,
            f"{type(exc).__name__}: {exc}\n\n"
            "请先检查导出目录是否可用、是否有写入权限。\n"
            "如果怀疑配置文件损坏，请关闭程序，备份以下文件后将其改名再试。\n"
            "%APPDATA%\\xdao-export\\config.json\n"
            "配置可能包含登录信息，请勿分享。\n\n"
            f"详细信息：\n{detail[-1200:]}",
        )
    except Exception:  # noqa: BLE001
        pass
