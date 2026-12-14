"""监控任务与主线程消息轮询。"""

from __future__ import annotations

import queue
from pathlib import Path
from tkinter import messagebox

from .. import pdf_opts
from ..watcher import describe_targets


class WatchController:
    """监控任务与主线程消息轮询。"""

    # ---------- 监控 ----------

    def refresh_watch_status(self) -> None:
        if self._watching:
            self.watch_status_var.set(f"· 监控中（{len(self.watch_targets)} 个串）")
        elif self.watch_targets:
            self.watch_status_var.set(f"· {describe_targets(self.watch_targets)}")
        else:
            self.watch_status_var.set("")

    def start_watching(self, interval: float, verify_cached: bool = False) -> None:
        from .. import gui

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
        stop_event = gui.threading.Event()
        self._watch_stop = stop_event
        self._watching = True

        notifier = None
        if self.notify_var.get():
            notifier = gui.Notifier(min_interval=self.settings.notify_interval)
            if not notifier.available():
                self.log("提示：当前环境发不出桌面通知，更新只会写进这份日志。")
        self._watch_notifier = notifier

        def worker() -> None:
            self.watch_queue.put(
                f"监控已启动，每 {int(interval)} 秒检查一次（{len(targets)} 个串）。"
            )
            try:
                gui.watch_forever(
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
                self.watch_queue.put(gui._WATCH_STOPPED)

        gui.threading.Thread(target=worker, daemon=True).start()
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
        from .. import gui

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
                result = gui.check_once(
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
        gui.threading.Thread(target=worker, daemon=True).start()
        self._poll_watch()

    def _poll_watch(self) -> None:
        """把监控线程的消息写进日志（主窗口始终生效，不依赖监控窗口是否打开）。"""
        from .. import gui

        got = False
        while True:
            try:
                item = self.watch_queue.get_nowait()
            except queue.Empty:
                break
            got = True
            if item is gui._WATCH_STOPPED:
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
            if gui.notify_result(self._watch_notifier, item):
                self.log(f"    ↳ 已弹桌面通知（No.{target.label}）")
        if got:
            self.refresh_cache_info()
            self.refresh_watch_status()
        if self._watching or got:
            self.root.after(1000, self._poll_watch)
