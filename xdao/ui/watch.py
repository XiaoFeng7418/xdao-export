"""监控任务与主线程消息轮询。"""

from __future__ import annotations

import queue
from pathlib import Path
from tkinter import messagebox

from .. import cancel, pdf_opts, theme
from ..settings import normalize_watch_interval
from ..watcher import describe_targets


def interval_text(seconds: float) -> str:
    return str(seconds).removesuffix(".0")


def _start_watch(app, interval: float | None, verify_cached: bool = False) -> bool:
    """循环与单轮互斥，主线程收到结束消息后才允许新任务写入。"""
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

    if interval is not None:
        interval = normalize_watch_interval(interval)
        app.settings.watch_interval = interval
    app.persist_prefs()
    if not once:
        app.persist_watch_targets()
    app.apply_settings_to_client()
    cache_dir = app.current_cache_dir()
    use_cache = bool(app.use_cache_var.get())
    app.client.image_cache_dir = cache_dir / "images" if use_cache else None
    targets = list(app.watch_targets)
    stop_event = gui.threading.Event()
    options = dict(
        stop_event=stop_event,
        cache_dir=cache_dir,
        use_cache=use_cache,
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
            app.log("提示：桌面通知不可用，更新信息仅记录在运行日志中。")

    def worker() -> None:
        try:
            if once:
                app.watch_queue.put("正在检查监控列表（单次）…")
                for target in targets:
                    cancel.check(stop_event)
                    result = gui.check_once(app.client, target, Path(output_dir), **options)
                    app.watch_queue.put(result)
            else:
                # 桌面通知由主线程统一发送，避免重复。
                gui.watch_forever(
                    app.client, targets, Path(output_dir), interval,
                    on_result=app.watch_queue.put, **options,
                )
        except cancel.ExportCancelled:
            pass
        except Exception as exc:  # noqa: BLE001 - 将错误交给主线程记录
            app.watch_queue.put(f"监控出错：{type(exc).__name__}: {exc}")
        finally:
            if not once or stop_event.is_set():
                app.watch_queue.put("监控已停止。")
            app.watch_queue.put(gui._WATCH_STOPPED)

    # 仅在线程启动成功后标记为监控中。
    try:
        gui.threading.Thread(target=worker, daemon=True).start()
    except RuntimeError as exc:
        app.log(f"监控启动失败：{exc}")
        return False
    app._watching = True
    app._watch_stopping = False
    app._watch_stop = stop_event
    app._watch_notifier = notifier
    if interval is not None:
        app.log(f"监控已启动：每 {interval_text(interval)} 秒检查 {len(targets)} 个串。")
        app.refresh_watch_status()
    app._poll_watch()
    return True


class WatchController:
    """监控任务与主线程消息轮询。"""

    # ---------- 监控 ----------

    def refresh_watch_status(self) -> None:
        from .. import gui

        count = len(self.watch_targets)
        status = f"监控 {count} 个串" if count else ""
        if self._watching:
            status = f"监控中（{count} 个串）"
        elif self._watch_stopping:
            status = "正在停止监控…"

        def measure(text: str) -> int:
            return int(self.root.tk.call("font", "measure", gui.SMALL_FONT, text))

        width = self._login_hint.master.winfo_width() - theme.gap(3)
        room = width - measure(status)
        hints = ("公开串可直接导出，受限版块请先登录。", "受限版块请先登录。", "受限串需登录")
        hint = next((text for text in hints if measure(text) <= room), "")
        if count and not self._watching and not self._watch_stopping:
            # 顶栏只预览完整的规则，避免长列表在拖动窗口时反复拼接所有串号。
            available = width - measure(hint)
            for limit in range(min(count, 3), 0, -1):
                sample = describe_targets(self.watch_targets, limit=limit)
                if measure(sample) <= available:
                    status = sample
                    break
        self._login_hint.configure(text=hint)
        self.watch_status_var.set(status)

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
        """主窗口持续处理监控消息，关闭监控窗口不影响日志记录。"""
        from .. import gui

        got = False
        while True:
            try:
                item = self.watch_queue.get_nowait()
            except queue.Empty:
                break
            got = True
            if item is gui._WATCH_STOPPED:
                # 收到线程结束消息后统一重置状态，包括出错和取消两种情况。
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
                self.log(f"监控 {target.rule_label}：出错 {item.error}")
            elif getattr(item, "exported", None):
                self.log(f"监控 {target.rule_label}：{item.update_label} → {item.exported.name}{item.image_note}")
            else:
                self.log(f"监控 {target.rule_label}：{item.reason or '无更新'}")
            if gui.notify_result(self._watch_notifier, item):
                self.log(f"    ↳ 已发送桌面通知（{target.rule_label}）")
        if got:
            self.refresh_cache_info()
            self.refresh_watch_status()
        if self._watching or self._watch_stopping:
            self.root.after(1000, self._poll_watch)
