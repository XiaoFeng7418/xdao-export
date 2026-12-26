"""登录与手动粘贴窗口。"""

from __future__ import annotations

import queue
import tkinter as tk
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING

from .. import theme
from ..client import XdaoClient
from ..settings import AppSettings
from ..widgets import Card
from .scrolling import bind_form_text, bind_scroll_area

if TYPE_CHECKING:
    from .. import gui


PASTE_WHY = (
    "饼干是登录凭据，请勿分享或截图。\n"
    "浏览器登录使用独立的资料目录，不会读取日常浏览器中的密码、插件或登录状态。"
)
PASTE_STEPS = (
    "① 在已登录 X 岛的网页按 F12 打开开发者工具。\n"
    "② 选择「应用程序 / Application」→「Cookie」→ https://www.nmbxd1.com。\n"
    "③ 复制 userhash 的「值」，粘贴到下方。\n"
    "也支持 userhash=… 或整段 Cookie，建议只复制所需的值。"
)


class PasteCookieDialog(tk.Toplevel):
    """显示隐私说明和操作步骤，接收用户粘贴的登录饼干。"""

    def __init__(self, master: tk.Misc) -> None:
        from .. import gui

        super().__init__(master)
        gui._set_dialog_appearance(self)
        # 只有通过校验并确认后才会设置此值。
        self.userhash: str | None = None
        self.title("直接粘贴饼干登录")
        self.transient(master)
        self.minsize(560, 430)
        self.geometry(
            f"{min(theme.gap(150 * theme.font_scale()), self.winfo_screenwidth() - 40)}x"
            f"{min(theme.gap(110 * theme.font_scale()), self.winfo_screenheight() - 80)}"
        )

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        heading = ttk.Label(outer, text="粘贴登录饼干", style="Section.TLabel")
        heading.pack(anchor="w", pady=(0, theme.gap(2)))
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)

        # 大字号下只滚动说明区，确保输入框和按钮始终可见。
        holder = ttk.Frame(card.body, style="Card.TFrame", takefocus=False)
        holder.pack(fill="x")
        viewport = tk.Canvas(
            holder, bg=gui._PAL.surface, highlightthickness=0, borderwidth=0,
            takefocus=False, width=1, height=1,
        )
        viewport.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(
            holder, orient="vertical", command=viewport.yview, style="Card.Vertical.TScrollbar",
        )
        viewport.configure(yscrollcommand=scrollbar.set)
        instructions = ttk.Frame(viewport, style="Card.TFrame")
        window = viewport.create_window(0, 0, anchor="nw", window=instructions)

        why = tk.Label(
            instructions,
            text=PASTE_WHY,
            borderwidth=0,
            padx=0,
            pady=0,
            bg=gui._PAL.surface,
            fg=gui._PAL.muted,
            font=gui.SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(120),
        )
        why.pack(fill="x")

        steps = tk.Label(
            instructions,
            text=PASTE_STEPS,
            borderwidth=0,
            padx=0,
            pady=0,
            bg=gui._PAL.surface,
            fg=gui._PAL.text,
            font=gui.SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(120),
        )
        steps.pack(fill="x", pady=(theme.gap(2), 0))

        self.text = tk.Text(
            card.body,
            width=1,
            height=1,
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=gui._PAL.border,
            highlightcolor=gui._PAL.accent,
            font=gui.BODY_FONT,
            padx=theme.gap(2),
            pady=theme.gap(1.5),
            bg=gui._PAL.surface_sunken,
            fg=gui._PAL.text,
            insertbackground=gui._PAL.text,
            selectbackground=gui._PAL.accent_soft,
            selectforeground=gui._PAL.text,
            spacing2=theme.gap(0.5),
        )
        self.text.pack(fill="both", expand=True, pady=(theme.gap(2), 0))

        line_height = int(self.tk.call("font", "metrics", gui.SMALL_FONT, "-linespace"))

        def fit_instructions(_event: tk.Event) -> None:
            width = viewport.winfo_width()
            if width <= 1:
                return
            viewport.itemconfigure(window, width=width)
            why.configure(wraplength=width)
            steps.configure(wraplength=width)
            content = instructions.winfo_reqheight()
            available = card.body.winfo_height() - 2 * theme.gap(3) - self.text.winfo_reqheight() - theme.gap(2)
            # 窗口标题栏已说明用途，空间不足两行时先收起重复标题。
            if heading.winfo_manager():
                if available < 2 * line_height:
                    heading.pack_forget()
            elif available >= 2 * line_height + heading.winfo_reqheight() + theme.gap(2):
                heading.pack(before=card, anchor="w", pady=(0, theme.gap(2)))
            # 把不够显示一整行的空间留给输入框。
            if available < content:
                intro_height = why.winfo_reqheight()
                if available < intro_height:
                    available -= available % line_height
                else:
                    available = max(intro_height, available - (available - content) % line_height)
            viewport.configure(height=max(1, min(content, available)), scrollregion=(0, 0, width, content))
            if content > available:
                if not scrollbar.winfo_manager():
                    scrollbar.pack(side="right", fill="y", before=viewport, padx=(theme.gap(1), 0))
            elif scrollbar.winfo_manager():
                scrollbar.pack_forget()

        for widget in (card.body, instructions, viewport):
            widget.bind("<Configure>", fit_instructions, add="+")
        bind_scroll_area(viewport)

        menu = gui._dialog_menu(self.text)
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
        buttons.pack(side="bottom", before=card, fill="x", pady=(theme.gap(3), 0))
        ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(theme.gap(1), 0)
        )
        ttk.Button(buttons, text="确定", command=self._confirm).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _event: self.destroy())
        self.text.bind("<Map>", lambda _event: self.text.focus_set())

        bind_form_text(self.text, self._confirm)

    def _confirm(self) -> None:
        """校验失败时保留窗口，方便用户修改。"""
        # 延迟导入，避免缺少浏览器组件时影响其他登录方式。
        try:
            from ..browser_login import looks_like_userhash, parse_userhash_input
        except Exception:  # pragma: no cover - 浏览器登录组件不可用
            messagebox.showwarning(
                "无法加载浏览器登录组件",
                "当前无法验证粘贴的饼干，请改用账号登录。",
                parent=self,
            )
            return

        value = parse_userhash_input(self.text.get("1.0", "end"))
        if not value or not looks_like_userhash(value):
            messagebox.showwarning(
                "饼干格式无效",
                "未找到有效的 userhash。请按第 ③ 步重新复制完整的值。",
                parent=self,
            )
            return
        self.userhash = value
        self.destroy()


def ask_pasted_cookie(master: tk.Misc) -> str | None:
    """返回用户确认的 userhash，取消时返回 None。"""
    from .. import gui

    dialog = gui.PasteCookieDialog(master)
    master.wait_window(dialog)
    return dialog.userhash


class LoginDialog(tk.Toplevel):
    def __init__(
        self,
        master: tk.Tk,
        client: XdaoClient,
        settings: AppSettings | None = None,
        app: "gui.App | None" = None,
    ) -> None:
        from .. import gui

        super().__init__(master)
        self._pending_poll: str | None = None
        gui._set_dialog_appearance(self)
        self.client = client
        # 浏览器登录使用设置中的资料目录和代理。
        self.settings = settings if settings is not None else AppSettings.load()
        # 主窗口可选，用于记录浏览器登录结果。
        self.app = app
        self.userhash: str | None = None
        self._result_queue: queue.Queue = queue.Queue()
        self._busy = False
        self.title("登录 X 岛")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        self.form = None

        frame = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        frame.pack(fill="both", expand=True)
        holder = ttk.Frame(frame)
        viewport = tk.Canvas(
            holder, bg=gui._PAL.bg, highlightthickness=0, borderwidth=0, takefocus=False,
        )
        viewport.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(holder, orient="vertical", command=viewport.yview, takefocus=False)
        viewport.configure(yscrollcommand=scrollbar.set)
        max_width = self.winfo_screenwidth() - 40 - 2 * theme.gap(4)
        outer = ttk.Frame(viewport)
        window = viewport.create_window(0, 0, anchor="nw", window=outer)

        ttk.Label(outer, text="登录 X 岛", style="Section.TLabel").pack(
            anchor="w", pady=(0, theme.gap(2))
        )
        browser = Card(outer, padding=theme.gap(3))
        browser.pack(fill="x", pady=(0, theme.gap(2)))
        self.browser_button = ttk.Button(
            browser.body, text="用浏览器登录", command=self._open_browser_login,
        )
        self.browser_button.pack(side="right", padx=(theme.gap(3), 0))
        browser_info = ttk.Frame(browser.body, style="Card.TFrame")
        browser_info.pack(fill="x", expand=True)
        browser_title = ttk.Frame(browser_info, style="Card.TFrame")
        browser_title.pack(anchor="w")
        ttk.Label(browser_title, text="浏览器登录", style="CardHeading.TLabel").pack(side="left")
        ttk.Label(browser_title, text="推荐", style="Badge.TLabel").pack(side="left", padx=(theme.gap(2), 0))
        browser_hint = ttk.Label(
            browser_info, text="使用独立的 Edge 或 Chrome 窗口。", style="CardMuted.TLabel",
        )
        browser_hint.pack(fill="x", pady=(theme.gap(1), 0))
        # 窄屏才需要换行，避免通常宽度下最后一个标点被单独挤到下一行。
        row_width = browser_hint.winfo_reqwidth() + self.browser_button.winfo_reqwidth() + theme.gap(10)
        if row_width > max_width - scrollbar.winfo_reqwidth():
            gui.wrap_to_width(browser_hint)

        card = Card(outer, padding=theme.gap(3))
        card.pack(fill="x")
        ttk.Label(card.body, text="账号登录", style="CardHeading.TLabel").pack(
            anchor="w", pady=(0, theme.gap(1)),
        )

        form = ttk.Frame(card.body, style="Card.TFrame")
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="邮箱", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=theme.gap(1)
        )
        self.email_var = tk.StringVar(master=self)
        email_entry = ttk.Entry(form, textvariable=self.email_var, font=gui.BODY_FONT, width=28)
        email_entry.grid(
            row=0, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1)
        )

        ttk.Label(form, text="密码", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=theme.gap(1)
        )
        self.password_var = tk.StringVar(master=self)
        password_entry = ttk.Entry(form, textvariable=self.password_var, show="*", font=gui.BODY_FONT)
        password_entry.grid(
            row=1, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1)
        )

        ttk.Label(form, text="验证码", style="Card.TLabel").grid(
            row=2, column=0, sticky="w", pady=theme.gap(1)
        )
        verify_row = ttk.Frame(form, style="Card.TFrame")
        verify_row.grid(row=2, column=1, sticky="ew", padx=(theme.gap(2), 0), pady=theme.gap(1))
        self.verify_var = tk.StringVar(master=self)
        verify_entry = ttk.Entry(verify_row, textvariable=self.verify_var, font=gui.BODY_FONT, width=8)
        verify_entry.pack(side="left", fill="x", expand=True)
        self._captcha_image = None
        self.captcha_button = ttk.Button(
            verify_row, text="加载中…", style="Secondary.TButton", state="disabled", command=self._refresh_captcha,
        )
        self.captcha_button.pack(side="left", padx=(theme.gap(2), 0))
        email_entry.bind("<Return>", lambda _event: password_entry.focus_set())
        password_entry.bind("<Return>", lambda _event: verify_entry.focus_set())
        verify_entry.bind("<Return>", lambda _event: self.login_button.invoke())

        account_actions = ttk.Frame(card.body, style="Card.TFrame")
        account_actions.pack(fill="x", pady=(theme.gap(1), 0))
        ttk.Label(account_actions, text="点击图片刷新验证码。", style="CardMuted.TLabel").pack(side="left")
        self.login_button = ttk.Button(
            account_actions, text="登录", style="Secondary.TButton", state="disabled", command=self._do_login,
        )
        self.login_button.pack(side="right")

        # 各登录方式共用的保存选项固定在表单滚动区外。
        footer = ttk.Frame(frame)
        footer.pack(side="bottom", fill="x")
        can_remember = not self.settings.load_failed
        self.remember_var = tk.BooleanVar(master=self, value=can_remember)
        remember_row = ttk.Frame(footer)
        remember_row.pack(fill="x", pady=(theme.gap(2), 0))
        remember = ttk.Checkbutton(
            remember_row,
            text="记住登录状态（在本机保存饼干）" if can_remember else "记住登录状态",
            variable=self.remember_var,
            state="normal" if can_remember else "disabled",
        )
        remember.pack(side="left")
        if not can_remember:
            notice = ttk.Label(
                remember_row, text="配置文件读取失败，登录仅本次有效。",
                wraplength=max(200, max_width - remember.winfo_reqwidth() - theme.gap(3)),
            )
            notice.pack(side="left", fill="x", expand=True, padx=(theme.gap(2), 0))
            gui.wrap_to_width(notice)

        buttons = ttk.Frame(footer)
        buttons.pack(fill="x", pady=(theme.gap(2), 0))
        holder.pack(fill="both", expand=True)
        self.paste_button = ttk.Button(
            buttons,
            text="直接粘贴饼干登录",
            style="Ghost.TButton",
            command=self._manual_userhash,
        )
        self.paste_button.pack(side="left")
        ttk.Button(buttons, text="取消", style="Secondary.TButton", command=self.destroy).pack(
            side="right", padx=(theme.gap(1), 0)
        )

        # 标题栏和任务栏预留 80 像素。验证码改变表单高度时也要重新判断是否需要滚动。
        max_height = self.winfo_screenheight() - 80 - 2 * theme.gap(3)

        def fit_form(_event: tk.Event) -> None:
            height = outer.winfo_reqheight()
            available = max(1, max_height - footer.winfo_reqheight())
            if height > available:
                if not scrollbar.winfo_manager():
                    scrollbar.pack(side="right", fill="y", before=viewport)
            elif scrollbar.winfo_manager():
                scrollbar.pack_forget()
            reserve = scrollbar.winfo_reqwidth() if height > available else 0
            width = max(1, min(outer.winfo_reqwidth(), max_width - reserve))
            viewport.itemconfigure(window, width=width)
            viewport.configure(width=width, height=min(height, available), scrollregion=(0, 0, width, height))

        outer.bind("<Configure>", fit_form)
        footer.bind("<Configure>", fit_form)
        bind_scroll_area(viewport)
        self.browser_button.focus_set()
        self.bind("<Escape>", lambda _event: self.destroy())
        self._pending_poll = self.after(50, self._load_form)

    def destroy(self) -> None:
        self._busy = False
        if self._pending_poll:
            self.after_cancel(self._pending_poll)
            self._pending_poll = None
        super().destroy()

    def _refresh_captcha(self) -> None:
        from .. import gui

        if self._busy:
            return
        self._busy = True
        # 刷新时立即清空旧表单，防止加载失败后提交过期验证码。
        self.form = None
        self.verify_var.set("")
        self.login_button.config(state="disabled", text="登录")
        self.captcha_button.config(state="disabled", image="", text="加载中…")
        self._captcha_image = None

        # 请求可能晚于窗口关闭结束，避免在工作线程中释放 Tk 对象。
        client, results = self.client, self._result_queue

        def work() -> None:
            try:
                form = client.fetch_login_form()
                results.put(("form", form))
            except Exception as exc:
                results.put(("form_error", str(exc)))

        try:
            gui.threading.Thread(target=work, daemon=True).start()
        except RuntimeError:
            self._pending_poll = None
            self._busy = False
            self.captcha_button.config(state="normal", text="刷新")
            messagebox.showerror("加载验证码失败", "无法启动验证码请求，请稍后点「刷新」重试。", parent=self)
            return
        self._pending_poll = self.after(50, self._poll_form)

    def _load_form(self) -> None:
        self._refresh_captcha()

    def _poll_form(self) -> None:
        try:
            kind, payload = self._result_queue.get_nowait()
        except queue.Empty:
            if self._busy:
                self._pending_poll = self.after(50, self._poll_form)
            return
        self._busy = False
        if kind == "form_error":
            self.captcha_button.config(state="normal", text="刷新")
            messagebox.showerror("加载验证码失败", payload, parent=self)
            return
        try:
            image = tk.PhotoImage(master=self, data=payload.captcha_bytes)
            if not image.width() or not image.height():
                raise ValueError("空白验证码")
        except (tk.TclError, ValueError, TypeError, AttributeError):
            self.captcha_button.config(state="normal", text="刷新")
            return
        self._captcha_image = image
        self.captcha_button.config(state="normal", image=image)
        self.form = payload
        self.verify_var.set("")
        self.login_button.config(state="normal")

    def _do_login(self) -> None:
        from .. import gui

        # 验证码与登录共用一个结果队列，同时只能有一条轮询。
        if self._busy:
            return
        email = self.email_var.get().strip()
        password = self.password_var.get()
        verify = self.verify_var.get().strip()
        if not email or not password or not verify:
            messagebox.showwarning("登录信息不完整", "请填写邮箱、密码和验证码。", parent=self)
            return
        if self.form is None:
            messagebox.showwarning("验证码未就绪", "请等待验证码加载完成，或点击「刷新」重试。", parent=self)
            return
        self._busy = True
        self.login_button.config(state="disabled", text="登录中…")
        self.captcha_button.config(state="disabled")
        self.browser_button.config(state="disabled")
        self.paste_button.config(state="disabled")
        self.update_idletasks()
        client, results = self.client, self._result_queue
        form_hash = self.form.hash_value

        def work() -> None:
            try:
                userhash = client.login(email, password, verify, form_hash)
                results.put(("ok", userhash))
            except Exception as exc:
                results.put(("fail", str(exc)))

        try:
            gui.threading.Thread(target=work, daemon=True).start()
        except RuntimeError:
            # 请求尚未发出，保留当前验证码供用户重试。
            self._pending_poll = None
            self._busy = False
            self.login_button.config(state="normal", text="登录")
            self.captcha_button.config(state="normal")
            self.browser_button.config(state="normal")
            self.paste_button.config(state="normal")
            messagebox.showerror("登录未完成", "无法启动登录请求，请稍后重试。", parent=self)
            return
        self._pending_poll = self.after(50, self._poll_login)

    def _poll_login(self) -> None:
        from .. import gui

        try:
            kind, payload = self._result_queue.get_nowait()
        except queue.Empty:
            if self._busy:
                self._pending_poll = self.after(50, self._poll_login)
            return
        if kind == "ok":
            self.userhash = payload
            self.destroy()
            return
        self.login_button.config(text="登录")
        title, body = gui.describe_login_failure(payload)
        messagebox.showerror(title, body, parent=self)
        if self.winfo_exists():
            self._busy = False
            self.browser_button.config(state="normal")
            self.paste_button.config(state="normal")
            self._refresh_captcha()

    def _manual_userhash(self) -> None:
        """使用用户确认的饼干登录。"""
        from .. import gui

        # 打开子窗口前释放输入捕获，关闭后恢复。
        self.grab_release()
        try:
            userhash = gui.ask_pasted_cookie(self)
        finally:
            try:
                if self.winfo_exists():
                    self.grab_set()
            except tk.TclError:  # pragma: no cover - 父窗口可能已关闭，无法恢复输入捕获。
                pass
        if not userhash:
            return
        try:
            self.client.set_userhash(userhash)
            self.userhash = userhash
            self.destroy()
        except Exception as exc:
            messagebox.showerror("饼干登录失败", str(exc), parent=self)

    def _open_browser_login(self) -> None:
        """在子窗口中完成浏览器登录，成功后将结果交给调用方。"""
        from .. import gui

        self.grab_release()
        app = getattr(self, "app", None)
        # 子窗口记录各次尝试，关闭后再记录最终失败原因。
        dialog = gui.BrowserLoginDialog(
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
            except tk.TclError:  # pragma: no cover - 父窗口可能已关闭，无法恢复输入捕获。
                pass
        failure = getattr(dialog, "failure", "")
        if failure and app is not None:
            try:
                app.log(f"浏览器登录失败：{failure}")
            except Exception:  # pragma: no cover - 记录失败不影响登录流程
                pass
        if dialog.userhash:
            self.userhash = dialog.userhash
            self.destroy()
