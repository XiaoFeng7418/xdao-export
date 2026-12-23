"""浏览器登录窗口与前台事件处理。"""

from __future__ import annotations

import queue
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


class BrowserDialogView(tk.Toplevel):
    """浏览器登录窗口与前台事件处理。"""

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
        self._stop = gui.threading.Event()
        self._thread: gui.threading.Thread | None = None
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
            text=gui.BROWSER_INTRO,
            bg=gui._PAL.surface,
            fg=gui._PAL.muted,
            font=gui.SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(112),
        )
        self.intro.pack(fill="x")
        gui.wrap_to_width(self.intro, minimum=theme.gap(65))

        # 「这次用哪个浏览器」：定下来之前这行是空的，定下来才填上（见 _set_browser_note）。
        # 把系统默认浏览器改成 Chrome、实际打开的却还是 Edge 时（改设置没落地、
        # 或者程序在用备用的那个），当场把名字写出来能省掉一轮来回。
        self.browser_note_var = tk.StringVar(master=self, value="")
        tk.Label(
            card.body,
            textvariable=self.browser_note_var,
            bg=gui._PAL.surface,
            fg=gui._PAL.muted,
            font=gui.SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(112),
        ).pack(fill="x", pady=(theme.gap(1), 0))

        self.status_var = tk.StringVar(master=self, value="正在准备…")
        status = ttk.Label(
            card.body,
            textvariable=self.status_var,
            style="CardAccent.TLabel",
            wraplength=theme.gap(112),
            justify="left",
            anchor="w",
        )
        status.pack(fill="x", pady=(theme.gap(2), 0))
        gui.wrap_to_width(status, minimum=theme.gap(65))

        # 常驻的一行「程序此前试到哪一步」（见 _set_hint）。
        #
        # 保留该状态行的原因是：状态行每 15 秒被「已经等了 N 秒…」整句**替换**掉（刻意的，
        # 否则会越堆越长），于是「饼干没领到」这类结论一闪就没了 —— 用户截个图过来，
        # 上面只有秒数。这一行只在结论变化时被替换，不会被时间刷掉；没话说时它是空的，
        # 也不占地方（第一次有话说才 pack 上去）。
        self.hint_var = tk.StringVar(master=self, value="")
        self.hint_label = tk.Label(
            card.body,
            textvariable=self.hint_var,
            bg=gui._PAL.surface,
            fg=gui._PAL.muted,
            font=gui.SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(112),
        )
        gui.wrap_to_width(self.hint_label, minimum=theme.gap(65))

        # 「走 HTTP 领饼干」这条路自己的那一行（v0.13.26）。
        #
        # 该状态单独记录：这条路原来只在**没成**的收尾句里露面，等待中的尝试在界面上
        # 一个字都没有（复现现象：截图里只有饼干名单，日志里也没有一条 HTTP 记录）。
        # 它跟上面那行分工：上面那行说「浏览器里读到什么」，这行说「拿这罐饼干去问站点，
        # 站点回了什么」—— 两句话凑齐，才看得出卡在哪一步。
        self.http_var = tk.StringVar(master=self, value="")
        self.http_label = tk.Label(
            card.body,
            textvariable=self.http_var,
            bg=gui._PAL.surface,
            fg=gui._PAL.muted,
            font=gui.SMALL_FONT,
            justify="left",
            anchor="w",
            wraplength=theme.gap(112),
        )
        gui.wrap_to_width(self.http_label, minimum=theme.gap(65))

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
        from .. import gui

        if self._closing:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._shutdown()  # 先前批次的进程/会话可能还在（重开时）
        self._stop.clear()
        self._set_status("正在打开浏览器窗口，请稍等…")
        self.retry_button.config(state="disabled")
        self._thread = gui.threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        if self._ui_job is None:
            self._ui_job = self.after(gui.BROWSER_UI_POLL_MS, self._poll)

    def _restart(self) -> None:
        """重开浏览器：先把此前批次收干净（含 join 线程），再起新的一轮。"""
        self._shutdown()
        self.start()

    def _poll(self) -> None:
        """主线程：消费后台消息（本类是 Tk 组件，用自己的 after）。"""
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
                self._set_hint(gui.BROWSER_PASTE_NUDGE)
                try:
                    self.paste_button.config(text=gui.BROWSER_PASTE_BUTTON_TEXT)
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
            self._ui_job = self.after(gui.BROWSER_UI_POLL_MS, self._poll)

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
        from .. import gui

        if self._jar_dump_written:
            return
        session, browser = self._session, self._browser
        if session is None or browser is None:
            return
        # 先举停止位再等：后台线程只在 `_stop.wait(...)` 上睡，不叫它它不会自己让开。
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not gui.threading.current_thread():
            thread.join(timeout=gui.BROWSER_CANCEL_DUMP_WAIT)
        try:
            backend = gui._load_browser_login()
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
        from .. import gui

        # 本窗口 grab_set 过，子窗口要用鼠标：先放开，关掉再收回来。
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
            self.userhash = self.client.import_userhash(userhash)
        except Exception as exc:
            messagebox.showerror("设置失败", str(exc), parent=self)
            return
        self._shutdown()
        self.destroy()
