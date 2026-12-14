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

if TYPE_CHECKING:
    from .. import gui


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
        from .. import gui

        super().__init__(master)
        gui._set_dialog_appearance(self)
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
            bg=gui._PAL.surface,
            fg=gui._PAL.muted,
            font=gui.SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(120),
        )
        why.pack(fill="x")
        gui.wrap_to_width(why, minimum=240)

        steps = tk.Label(
            card.body,
            text=PASTE_STEPS,
            bg=gui._PAL.surface,
            fg=gui._PAL.text,
            font=gui.SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(120),
        )
        steps.pack(fill="x", pady=(theme.gap(2), 0))
        gui.wrap_to_width(steps, minimum=240)

        self.text = tk.Text(
            card.body,
            height=6,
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
        # 这一步就是「贴进来」，右键菜单里没有「粘贴」说不过去。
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
            from ..browser_login import looks_like_userhash, parse_userhash_input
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
        gui._set_dialog_appearance(self)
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
        from .. import gui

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

        gui.threading.Thread(target=work, daemon=True).start()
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
        from .. import gui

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

        gui.threading.Thread(target=work, daemon=True).start()
        self.after(50, self._poll_login)

    def _poll_login(self) -> None:
        from .. import gui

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
        title, body = gui.describe_login_failure(payload)
        messagebox.showerror(title, body, parent=self)
        self._refresh_captcha()

    def _manual_userhash(self) -> None:
        """账号密码登录走不通时的兜底：把浏览器里的饼干整段粘进来即可。"""
        from .. import gui

        # 本对话框自己 grab_set() 过，而子窗口也要用鼠标：先把 grab 放开，
        # 等子窗口关掉再收回来（跟「用浏览器登录」同一条路子）。
        self.grab_release()
        try:
            userhash = gui.ask_pasted_cookie(self)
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
        from .. import gui

        self.grab_release()
        app = getattr(self, "app", None)
        # log=…：等待期间「领饼干那条路」的每条结论都当场写进运行日志（v0.13.26）。
        # 以前只有「整轮没成」时外面补一笔，等待中的尝试在日志里一点痕迹都没有。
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
