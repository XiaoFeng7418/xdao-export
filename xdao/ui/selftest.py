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
    """默认只检查本机环境，联网和浏览器启动测试由用户手动发起。"""

    def __init__(self, app: "gui.App") -> None:
        from .. import gui

        super().__init__(app.root)
        gui._set_dialog_appearance(self)
        self.app = app
        # 浏览器测试在后台运行，主线程从队列读取进度并更新界面。
        self._browser_queue: queue.Queue = queue.Queue()
        self._browser_busy = False
        self.title("环境自检")
        self.geometry(f"{theme.gap(165)}x{theme.gap(155)}")
        # 窄窗口需为两行按钮预留高度。
        self.minsize(theme.gap(130), theme.gap(115))
        self.transient(app.root)

        outer = ttk.Frame(self, padding=(theme.gap(4), theme.gap(2)))
        outer.pack(fill="both", expand=True)
        card = Card(outer, padding=theme.gap(3), stretch=True)
        card.pack(fill="both", expand=True)

        SectionHeading(card.body, "环境自检").pack(fill="x")
        # 初始化时限制行宽，布局完成后再按卡片宽度换行。
        self.intro = ttk.Label(
            card.body,
            text="默认检查本机配置、缓存和导出目录、浏览器及导出格式，不联网、不修改设置。\n"
            "「检查联网」会访问 X 岛。「测试浏览器」使用临时资料目录启动浏览器，"
            "测试后自动关闭，不影响原有登录状态。",
            style="CardMuted.TLabel",
            justify="left",
            wraplength=theme.gap(115),
        )
        self.intro.pack(anchor="w", fill="x", pady=(theme.gap(1), 0))
        gui.wrap_to_width(self.intro, minimum=theme.gap(65))

        row = ttk.Frame(card.body, style="Card.TFrame")
        row.pack(side="bottom", fill="x", pady=(theme.gap(2), 0))
        restart_button = ttk.Button(
            row, text="重新自检", style="Secondary.TButton", command=self._run_local
        )
        self.net_button = ttk.Button(row, text="检查联网", command=self._run_network)
        self.browser_button = ttk.Button(
            row, text="测试浏览器", command=self._run_browser_check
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
        # 主窗口里刚选的导出目录可能还未保存，重新自检时也要读取当前值。
        output = getattr(self.app, "output_var", None)
        settings = getattr(self.app, "settings", None)
        report = preflight.run_local_checks(
            output_dir=output.get().strip() if output is not None else None,
            cache_dir=getattr(settings, "cache_dir", None),
        )
        self._append(report.render())
        # 每次自检后从报告首行开始显示。
        self.text.see("1.0")
        self.app.log(f"环境自检：{report.summary()}")

    def _run_network(self) -> None:
        from .. import preflight

        self.status_var.set("正在检查与 X 岛的连接…")
        self.net_button.state(["disabled"])
        self.update_idletasks()
        try:
            checks = preflight.run_network_checks()
        except Exception as exc:  # noqa: BLE001
            self._append(f"[失败] 联网检查出错：{type(exc).__name__}: {exc}")
        else:
            self._append("")
            for check in checks:
                self._append(check.line())
        finally:
            self.status_var.set("")
            self.net_button.state(["!disabled"])
        self.app.log("环境自检：联网检查已结束，详情见自检报告。")

    def _run_browser_check(self) -> None:
        """用临时资料目录启动浏览器，检查调试端口是否响应。"""
        from .. import gui

        if self._browser_busy:
            return
        from .. import browser_check

        self._clear()
        self._append("本次测试只检查浏览器能否启动并响应，不会登录 X 岛。")
        self._append("")
        self._browser_busy = True
        self.browser_button.state(["disabled"])
        self.status_var.set("正在测试浏览器，可能需要十几秒…")
        # 和浏览器登录一样，优先测试设置中指定的浏览器。
        settings = getattr(self.app, "settings", None)
        explicit = getattr(settings, "pdf_browser", "") or ""

        def work() -> None:
            def progress(message: str) -> None:
                self._browser_queue.put(("progress", message))

            try:
                report = browser_check.check_all(explicit or "", progress=progress)
            except Exception as exc:  # noqa: BLE001
                self._browser_queue.put(
                    ("error", f"{type(exc).__name__}: {exc}")
                )
            else:
                self._browser_queue.put(("done", report))

        gui.threading.Thread(target=work, daemon=True).start()
        self._schedule_browser_poll()

    def _schedule_browser_poll(self) -> None:
        """窗口关闭后停止轮询后台测试结果。"""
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
            # 进度显示在状态栏，报告只记录结果。
            self.status_var.set(str(payload))
            self._schedule_browser_poll()
            return
        self._browser_busy = False
        self.browser_button.state(["!disabled"])
        self.status_var.set("")
        if kind == "error":
            self._append(f"[失败] 浏览器测试出错：{payload}")
            self.app.log("环境自检：浏览器测试出错，详情见自检报告。")
            return
        report = payload
        self._append(report.render())
        self.text.see("end")
        if report.ok:
            good = report.first_ok()
            name = good.name if good is not None else "浏览器"
            self.app.log(f"环境自检：{name} 已通过启动和响应测试。")
        else:
            self.app.log("环境自检：没有浏览器通过测试，详情见自检报告。")

    def _copy(self) -> None:
        text = self.text.get("1.0", "end").strip()
        if not text:
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.status_var.set("已复制结果。分享前请检查本机路径等个人信息。")

    def _add_context_menu(self, widget: tk.Text) -> None:
        from .. import gui

        menu = gui._dialog_menu(widget)
        menu.add_command(label="复制", command=lambda: widget.event_generate("<<Copy>>"))
        menu.add_separator()
        menu.add_command(label="全选", command=lambda: widget.event_generate("<<SelectAll>>"))
        widget.bind("<Button-3>", lambda event: menu.tk_popup(event.x_root, event.y_root))
