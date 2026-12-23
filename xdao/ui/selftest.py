"""自检窗口与进度消息。"""

from __future__ import annotations

import queue
import tkinter as tk
from tkinter import ttk
from typing import TYPE_CHECKING

from .. import theme
from ..widgets import Card, SectionHeading

if TYPE_CHECKING:
    from .. import gui


class SelftestDialog(tk.Toplevel):
    """环境自检：把「当前环境上哪里不对劲」摊开给用户看。

    先跑本机那几项（不联网、不改任何东西），用户点了才去测接口 —— 断网时
    本机结论照样有用，不该被联网那一步拖住。
    """

    def __init__(self, app: "gui.App") -> None:
        from .. import gui

        super().__init__(app.root)
        gui._set_dialog_appearance(self)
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
        gui.wrap_to_width(self.intro, minimum=theme.gap(65))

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
        gui.fold_buttons_when_narrow(
            row,
            [restart_button, self.net_button, self.browser_button],
            [copy_button, close_button],
        )

        self.status_var = tk.StringVar(master=self, value="")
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
        gui.wrap_to_width(self.status_label, minimum=theme.gap(65))

        box = ttk.Frame(card.body, style="Card.TFrame")
        box.pack(fill="both", expand=True, pady=(theme.gap(2), 0))
        scrollbar = ttk.Scrollbar(box, orient="vertical")
        scrollbar.pack(side="right", fill="y")
        self.text = tk.Text(
            box,
            wrap="word",
            height=16,
            state="disabled",
            background=gui._PAL.surface_sunken,
            fg=gui._PAL.text,
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=gui._PAL.border,
            highlightcolor=gui._PAL.accent,
            font=gui.MONO_FONT,
            spacing2=theme.gap(0.5),
            spacing3=theme.gap(0.5),
            selectbackground=gui._PAL.accent_soft,
            selectforeground=gui._PAL.text,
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
        from .. import preflight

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
        from .. import preflight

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
        from .. import gui

        if self._browser_busy:
            return
        from .. import browser_check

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

        gui.threading.Thread(target=work, daemon=True).start()
        self._schedule_browser_poll()

    def _schedule_browser_poll(self) -> None:
        """排下一轮轮询；窗口已经关掉就安静收摊（后台线程仍在跑，随进程结束）。"""
        from .. import gui

        try:
            self.after(gui.BROWSER_UI_POLL_MS, self._poll_browser_check)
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
        from .. import gui

        menu = gui._dialog_menu(widget)
        menu.add_command(label="复制", command=lambda: widget.event_generate("<<Copy>>"))
        menu.add_separator()
        menu.add_command(label="全选", command=lambda: widget.event_generate("<<SelectAll>>"))
        widget.bind("<Button-3>", lambda event: menu.tk_popup(event.x_root, event.y_root))
