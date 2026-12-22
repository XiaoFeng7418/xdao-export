"""监控任务与主线程消息轮询。"""

from __future__ import annotations

import queue
from pathlib import Path
from tkinter import messagebox

from .. import cancel, pdf_opts
from ..watcher import describe_targets


def _start_watch(app, interval: float | None, verify_cached: bool = False) -> bool:
    """循环和单轮共用一个写盘名额；只有主线程消费结束消息后才能启动下一轮。"""
    from .. import gui

    once = interval is None
    if app._refuse_when_busy("检查一轮" if once else "开始监控"):
        return False
    if not app.watch_targets:
        messagebox.showwarning("提示", "请先添加要监控的串。")
        return False
    output_dir = app.output_var.get().strip()
    if not output_dir:
        messagebox.showwarning("提示", "请先选择导出目录。")
        return False

    app.persist_prefs()
    if not once:
        app.persist_watch_targets()
    app.apply_settings_to_client()
    cache_dir = app.current_cache_dir()
    if app.use_cache_var.get():
        app.client.image_cache_dir = cache_dir / "images"
    targets = list(app.watch_targets)
    stop_event = gui.threading.Event()
    options = dict(
        stop_event=stop_event,
        cache_dir=cache_dir,
        verify_cached=bool(app.settings.verify_cached) if once else verify_cached,
        browser_path=app.settings.pdf_browser or None,
        pdf_options=pdf_opts.from_settings(app.settings),
        font_size=app.settings.export_font_size,
        page_workers=app.settings.page_workers,
    )
    notifier = None
    if not once and app.notify_var.get():
        notifier = gui.Notifier(min_interval=app.settings.notify_interval)
        if not notifier.available():
            app.log("提示：当前环境发不出桌面通知，更新只会写进这份日志。")

    def worker() -> None:
        try:
            if once:
                app.watch_queue.put("正在检查监控列表（一次性）…")
                for target in targets:
                    cancel.check(stop_event)
                    result = gui.check_once(app.client, target, Path(output_dir), **options)
                    app.watch_queue.put(result)
            else:
                # 经典界面统一在主线程发通知，不让 watch_forever 再发一次。
                gui.watch_forever(
                    app.client, targets, Path(output_dir), interval,
                    on_result=app.watch_queue.put, **options,
                )
        except cancel.ExportCancelled:
            pass
        except Exception as exc:  # noqa: BLE001 —— 监控线程也不能把 traceback 弹给用户
            app.watch_queue.put(f"监控出错：{type(exc).__name__}: {exc}")
        finally:
            if not once or stop_event.is_set():
                app.watch_queue.put("监控已停止。")
            app.watch_queue.put(gui._WATCH_STOPPED)

    # start 失败时不接管忙态；后台线程只投递消息，不自行修改界面标志。
    try:
        gui.threading.Thread(target=worker, daemon=True).start()
    except RuntimeError as exc:
        app.log(f"监控启动失败：{exc}")
        return False
    app._watching = True
    app._watch_stopping = False
    app._watch_stop = stop_event
    app._watch_notifier = notifier
    if not once:
        app.log(f"监控已启动：每 {int(interval)} 秒检查 {len(targets)} 个串。")
        app.refresh_watch_status()
    app._poll_watch()
    return True


class WatchController:
    """监控任务与主线程消息轮询。"""

    # ---------- 监控 ----------

    def refresh_watch_status(self) -> None:
        if self._watching:
            self.watch_status_var.set(f"· 监控中（{len(self.watch_targets)} 个串）")
        elif self._watch_stopping:
            self.watch_status_var.set("· 正在停止监控…")
        elif self.watch_targets:
            self.watch_status_var.set(f"· {describe_targets(self.watch_targets)}")
        else:
            self.watch_status_var.set("")

    def start_watching(self, interval: float, verify_cached: bool = False) -> None:
        if not self._watching:
            _start_watch(self, interval, verify_cached)

    def stop_watching(self) -> None:
        if not self._watching:
            return
        stop_event = self._watch_stop
        if stop_event:
            stop_event.set()
        self._watch_stopping = True
        self._watch_stop = None
        self._watching = False
        self._watch_notifier = None
        self.log("已请求停止监控。")
        self.refresh_watch_status()

    def check_watch_once(self) -> bool:
        """立即后台检查一轮，返回是否已启动。"""
        return _start_watch(self, None)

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
                self._watch_stopping = False
                self._watch_stop = None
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
        if self._watching or self._watch_stopping:
            self.root.after(1000, self._poll_watch)
