"""浏览器登录窗口与前台事件处理。"""

from __future__ import annotations

import queue
from collections import deque
import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING

from .. import theme
from ..client import XdaoClient
from ..settings import AppSettings
from ..widgets import Card

if TYPE_CHECKING:
    from .. import gui


_RESPONSE_PREFIXES = ("站点响应：", "页面请求：", "页面请求失败：", "站点请求失败：")


class BrowserDialogView(tk.Toplevel):
    """在 Tk 主线程显示登录状态并管理浏览器生命周期。"""

    def __init__(
        self,
        master: tk.Tk,
        client: XdaoClient,
        settings: AppSettings | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        from .. import gui

        super().__init__(master)
        gui._set_dialog_appearance(self)
        self.client = client
        self.settings = settings if settings is not None else AppSettings.load()
        # 主窗口退出前统一取消子窗口，以便释放浏览器和后台线程。
        self._app = getattr(master, "app", None)
        registry = getattr(self._app, "_login_dialogs", None)
        if isinstance(registry, list):
            registry.append(self)
        else:
            self._app = None
        self._log = log
        self.userhash: str | None = None
        self.failure: str = ""

        self._queue: queue.Queue = queue.Queue()
        self._stop = gui.threading.Event()
        self._thread: gui.threading.Thread | None = None
        self._browser = None
        self._session = None
        self._browser_note = ""
        self._hint = ""
        self._jar_note = ""
        self._http_note = ""
        self._browser_ua: str | None = None
        self._stamp = ""
        self._jar_path = ""
        self._jar_dump_written = False
        self._session_jar_carried = False
        self._paste_nudges = 0
        self._ui_job: str | None = None
        self._closing = False

        self.title("用浏览器登录 X 岛")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        # 关闭窗口时先取消登录，释放浏览器和后台线程。
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(3)))
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, theme.gap(2)))
        ttk.Label(header, text="浏览器登录", style="Section.TLabel").pack(side="left")
        self.details_button = ttk.Button(
            header, text="查看详情", style="Ghost.TButton", command=self._toggle_details,
        )
        self.details_button.pack(side="right")

        card = Card(outer, padding=theme.gap(4))
        card.pack(fill="x")
        width = min(theme.gap(112 * theme.font_scale()), max(300, self.winfo_screenwidth() - theme.gap(24)))
        self.status_var = tk.StringVar(master=self, value="正在准备登录…")
        self.status_label = ttk.Label(
            card.body, textvariable=self.status_var, style="CardAccent.TLabel",
            wraplength=width, justify="left", anchor="w",
        )
        self.status_label.pack(fill="x")
        self.tip_var = tk.StringVar(master=self, value=gui.BROWSER_INTRO)
        self.intro = tk.Label(
            card.body, textvariable=self.tip_var, bg=gui._PAL.surface, fg=gui._PAL.muted,
            font=gui.SMALL_FONT, justify="left", anchor="w", wraplength=width,
        )
        self.intro.pack(fill="x", pady=(theme.gap(2), 0))
        # 保留固定的内容宽度，避免状态更新时窗口收缩或反复换行。
        tk.Frame(card.body, width=width, height=1, bg=gui._PAL.surface).pack()

        # 路径和技术信息只在展开时显示。限制行数，长路径换行后仍可滚动。
        self.browser_note_var = tk.StringVar(master=self)
        self.hint_var = tk.StringVar(master=self)
        self.http_var = tk.StringVar(master=self)
        self._startup_notes: deque[str] = deque(maxlen=6)
        self.details = ttk.Frame(card.body, style="Card.TFrame")
        self.detail_text = tk.Text(
            self.details, wrap="char", height=5, width=1, relief="flat", borderwidth=0,
            highlightthickness=0, font=gui.SMALL_FONT, bg=gui._PAL.surface,
            fg=gui._PAL.muted, state="disabled", padx=0, pady=0,
        )
        scroll = ttk.Scrollbar(self.details, orient="vertical", command=self.detail_text.yview)
        self.detail_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.detail_text.pack(side="left", fill="both", expand=True)

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(theme.gap(3), 0))
        self.paste_button = ttk.Button(
            buttons,
            text=gui.BROWSER_PASTE_BUTTON_TEXT,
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

        self.bind("<Escape>", lambda _event: self._on_cancel())
        self._ui_job = self.after(20, self.start)

    def _toggle_details(self) -> None:
        if self.details.winfo_manager():
            self.details.pack_forget()
            self.details_button.configure(text="查看详情")
            return
        self.details.pack(fill="x", pady=(theme.gap(3), 0))
        self.details_button.configure(text="收起详情")
        self._refresh_details()

    def _refresh_details(self) -> None:
        if not self.details.winfo_manager():
            return
        from .. import gui

        # 先显示最近的错误，长路径和启动记录排在后面。
        lines = [self.failure, self.hint_var.get(), self.http_var.get(),
                 self.browser_note_var.get(), *self._startup_notes]
        if self.failure:
            lines = [self.failure, *(line for line in lines[1:] if line not in self.failure)]
        if gui.BROWSER_SUPPORT not in self.failure:
            lines.append(gui.BROWSER_SUPPORT)
        text = "\n".join(dict.fromkeys(line for line in lines if line)) or "暂无诊断信息。"
        if self.detail_text.get("1.0", "end-1c") == text:
            return
        position = self.detail_text.yview()[0]
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", text)
        self.detail_text.configure(state="disabled")
        self.detail_text.yview_moveto(position)

    def _set_status(self, text: str) -> None:
        self.status_var.set(text)
        self._refresh_details()

    def _set_browser_note(self, text: str) -> None:
        self._browser_note = text
        self.browser_note_var.set(text)
        self._refresh_details()

    def _set_hint(self, text: str) -> None:
        """轮询计时更新时保留最近的诊断结果。"""
        self._hint = text
        self.hint_var.set(text)
        self._refresh_details()

    @staticmethod
    def _response_text(text: str) -> str:
        """页面和站点的分项结果已有来源，无需重复标注。"""
        return text if text.startswith(_RESPONSE_PREFIXES) else f"站点响应：{text}"

    def _set_http_note(self, text: str) -> None:
        if not text:
            return
        message = self._response_text(text)
        self.http_var.set(message)
        self._refresh_details()
        self._say_log(message)

    def _diagnosis(self) -> str:
        """合并浏览器与站点的诊断信息，供失败详情和日志使用。"""
        parts: list[str] = []
        if self._jar_note:
            parts.append(self._jar_note)
        if self._http_note:
            parts.append(self._response_text(self._http_note))
        return "\n".join(parts)

    @staticmethod
    def _append_diagnosis(message: str, diagnosis: str) -> str:
        """补齐检查记录中缺少的诊断，保留站点响应内的换行和标点。"""
        parts = [diagnosis] if diagnosis.startswith(_RESPONSE_PREFIXES) else diagnosis.split("\n", 1)
        extra = [part for part in parts if part and part not in message]
        return "\n".join([message.rstrip("\n"), *extra])

    def start(self) -> None:
        """启动浏览器登录。当前任务结束前忽略重复请求。"""
        from .. import gui

        if self._closing:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._shutdown()  # 重试前释放上次登录资源。
        self._stop.clear()
        self.failure = self._hint = self._browser_note = ""
        self._startup_notes.clear()
        self._paste_nudges = 0
        self._jar_dump_written = False
        self._http_note = self._jar_note = ""
        for var in (self.hint_var, self.http_var, self.browser_note_var):
            var.set("")
        self.tip_var.set(gui.BROWSER_INTRO)
        self.paste_button.configure(style="Ghost.TButton")
        self._set_status("正在打开浏览器…")
        self.retry_button.config(state="disabled")
        try:
            self._thread = gui.threading.Thread(target=self._worker, daemon=True)
            self._thread.start()
        except RuntimeError:
            self._thread = None
            self.failure = "无法启动浏览器登录。"
            self._set_status(self.failure)
            self.tip_var.set("请稍后点「重新打开浏览器」重试。")
            self.retry_button.config(state="normal")
            return
        if self._ui_job is None:
            self._ui_job = self.after(gui.BROWSER_UI_POLL_MS, self._poll)

    def _restart(self) -> None:
        """释放上次登录的资源后再启动浏览器。"""
        self._shutdown()
        self.start()

    def _poll(self) -> None:
        """在 Tk 主线程处理后台消息。"""
        from .. import gui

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
                    self.failure = f"无法应用登录饼干。\n{exc}"
                    self._set_status("无法应用登录饼干。")
                    self.tip_var.set("请检查饼干是否有效，或重新打开浏览器登录。")
                    self.retry_button.config(state="normal")
                    continue
                self._shutdown()
                self.destroy()
                return
            if kind == "ready":
                self._set_status(str(payload))
                continue
            if kind == "browser":
                self._set_browser_note(str(payload))
                continue
            if kind == "note":
                self._startup_notes.append(str(payload))
                self._refresh_details()
                continue
            if kind == "notice":
                self.tip_var.set(str(payload))
                continue
            if kind == "status":
                self._set_status(str(payload))
                continue
            if kind == "hint":
                self._set_hint(str(payload))
                continue
            if kind == "http":
                self._set_http_note(str(payload))
                continue
            if kind in {"forensics", "census", "log"}:
                if kind == "forensics" and not str(payload).startswith("轮询诊断："):
                    payload = f"登录诊断：{payload}"
                self._say_log(str(payload))
                continue
            if kind == "paste_nudge":
                self._paste_nudges += 1
                self.tip_var.set(gui.BROWSER_PASTE_NUDGE)
                try:
                    self.paste_button.config(style="Secondary.TButton")
                except tk.TclError:  # pragma: no cover - 窗口已经销毁
                    pass
                continue
            if kind == "browser_closed":
                message = "浏览器窗口已关闭，登录未完成。"
            else:
                message = str(payload)
            self.failure = self._append_diagnosis(message, self._diagnosis())
            summary = message.partition("\n")[0]
            self._set_status(summary if len(summary) <= 90 else "登录未完成，请查看详情。")
            self.tip_var.set(
                gui.BROWSER_UNAVAILABLE_TIP if message.endswith(gui.BROWSER_UNAVAILABLE_TIP)
                else "请点「重新打开浏览器」重试，或选择「直接粘贴饼干登录」。"
            )
            self.retry_button.config(state="normal")
        if not self._closing:
            self._ui_job = self.after(gui.BROWSER_UI_POLL_MS, self._poll)

    def _on_cancel(self) -> None:
        """先结束后台任务，再销毁窗口。"""
        self._closing = True
        self._dump_jar_before_close()
        self._shutdown()
        self.destroy()

    def destroy(self) -> None:
        """注销主窗口持有的对话框引用。"""
        app = getattr(self, "_app", None)
        registry = getattr(app, "_login_dialogs", None)
        if isinstance(registry, list) and self in registry:
            registry.remove(self)
        super().destroy()

    def _dump_jar_before_close(self) -> None:
        """关闭前最多保存一次登录诊断摘要，避免与后台线程同时使用会话。"""
        from .. import gui

        if self._jar_dump_written:
            return
        session, browser = self._session, self._browser
        if session is None or browser is None:
            return
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not gui.threading.current_thread():
            thread.join(timeout=gui.BROWSER_CANCEL_DUMP_WAIT)
            if thread.is_alive():
                self._say_log("登录任务仍在结束，已跳过本次诊断。")
                return
        # 后台可能恰好在关闭窗口时完成写入或释放会话。
        if self._jar_dump_written or self._session is not session or self._browser is not browser:
            return
        try:
            backend = gui._load_browser_login()
        except Exception:  # pragma: no cover - 组件不可用
            backend = None
        path = None
        if backend is not None:
            path = self._write_jar_dump(backend, session, browser, self._stamp, self._jar_path)
        if path is not None:
            self._jar_dump_written = True
            self._say_log(f"登录诊断摘要已保存至 {path}")
        else:
            self._say_log("未能保存登录诊断摘要。")

    def _say_log(self, message: str) -> None:
        """日志写入失败不影响登录和关闭。"""
        log = self._log
        if not callable(log):
            return
        try:
            log(message)
        except Exception:  # pragma: no cover - 日志回调失败
            pass

    def _release(self) -> None:
        """先中断会话中的阻塞读取，再等待线程结束。可在后台线程重复调用。"""
        from .. import gui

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
        if thread is not None and thread.is_alive() and thread is not gui.threading.current_thread():
            thread.join(timeout=2.0)

    def _release_browser(self, browser) -> None:
        """取消可能发生在进程启动前。用局部引用关闭随后启动的浏览器。"""
        if self._browser is browser:
            self._browser = None
        try:
            browser.stop()
        except Exception:  # pragma: no cover - 浏览器可能已退出
            pass

    def _shutdown(self) -> None:
        """释放会话资源并取消下一次界面轮询。"""
        self._release()
        if self._ui_job is not None:
            try:
                self.after_cancel(self._ui_job)
            except Exception:  # pragma: no cover - 窗口可能已经销毁
                pass
            self._ui_job = None

    def _manual_userhash(self) -> None:
        """手动登录完成后关闭浏览器对话框。"""
        from .. import gui

        # 临时将输入焦点交给子对话框。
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
            self.userhash = self.client.import_userhash(userhash)
        except Exception as exc:
            messagebox.showerror("设置失败", str(exc), parent=self)
            return
        self._shutdown()
        self.destroy()
