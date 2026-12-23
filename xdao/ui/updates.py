"""更新提示、下载与安装进度。"""

from __future__ import annotations

import os
import queue
import tkinter as tk
from tkinter import messagebox


class UpdateController:
    """更新提示、下载与安装进度。"""

    # ---------- 新版本检查 ----------

    def _update_view_active(self) -> bool:
        # 定时器可能在旧控件销毁后触发。
        if self._closing:
            return False
        try:
            return self._update_button is None or bool(self._update_button.winfo_exists())
        except tk.TclError:
            return False

    def check_update(self, silent: bool = False) -> None:
        """启动时优先读取缓存。手动检查或下载前重新查询 GitHub。"""
        from .. import gui

        if self._checking_update or self._upgrading or not self._update_view_active():
            return
        result = self._update_result
        offer_after_refresh = not silent and bool(getattr(result, "newer", False))
        if offer_after_refresh and not getattr(result, "from_cache", False):
            self._offer_download(result)
            return
        self._checking_update = True
        if self._update_button is not None:
            self._update_button.config(text="检查中…")
        # 工作线程通过队列返回结果，避免直接调用 Tk。
        self._update_queue = queue.Queue()
        gui.threading.Thread(
            target=self._update_worker, args=(self._update_queue, not silent), daemon=True
        ).start()
        self.root.after(120, self._poll_update, offer_after_refresh)

    def _update_worker(self, box: queue.Queue, force: bool = True) -> None:
        try:
            from .. import update_check

            result = update_check.check_for_update(force=force)
        except Exception:  # noqa: BLE001 - 更新检查失败时保留其他操作
            result = None
        box.put(result)

    def _poll_update(self, offer_after_refresh: bool = False) -> None:
        """在主线程轮询更新检查结果。"""
        if not self._update_view_active():
            self._checking_update = False
            return
        box = getattr(self, "_update_queue", None)
        if box is None:
            return
        try:
            result = box.get_nowait()
        except queue.Empty:
            self.root.after(120, self._poll_update, offer_after_refresh)
            return
        self._update_done(result)
        # 缓存可以提示新版，但下载地址必须来自这次主动查询。
        if (
            offer_after_refresh
            and getattr(result, "newer", False)
            and not getattr(result, "from_cache", False)
        ):
            self._offer_download(result)

    def _update_done(self, result: object) -> None:
        self._checking_update = False
        if result is not None:
            self._update_result = result
        if self._update_button is not None and self._update_button.winfo_exists():
            newer = bool(result is not None and getattr(result, "newer", False))
            if not self._upgrading:
                self._update_button.config(text="有新版本" if newer else "检查更新")
        if result is None:
            return
        line = result.line() if hasattr(result, "line") else ""
        if getattr(result, "from_cache", False):
            line = f"[缓存] {line}"
        if getattr(result, "newer", False):
            self.log(f"★ {line}")
        elif getattr(result, "ok", False):
            self.log(line)
        elif not getattr(result, "from_cache", False):
            # 不重复记录缓存中的错误。
            self.log(line)

    def _offer_download(self, result: object) -> None:
        """根据升级条件询问是否下载新版或打开下载页。"""
        from .. import updater

        url = getattr(result, "url", "")
        text = getattr(result, "line", lambda: "")()
        plan = updater.plan_upgrade()
        if plan.possible and getattr(result, "asset_url", ""):
            size = getattr(result, "asset_size", 0)
            size_text = f"（{size / 1024 / 1024:.1f} MB）" if size else ""
            if messagebox.askyesno(
                "有新版本",
                f"{text}\n\n现在下载新版本{size_text}吗？\n"
                "下载后将自动运行自检。自检通过后，需再次确认安装。旧版本将保留为备份，可用于恢复。",
            ):
                self._start_upgrade(result)
                return
        elif plan.reason:
            self.log(plan.reason)
        if not url:
            self.log(text)
            return
        if messagebox.askyesno("有新版本", f"{text}\n\n现在打开下载页吗？"):
            self._open_download_page(url)

    def _open_download_page(self, url: str) -> None:
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:  # noqa: BLE001 - 浏览器打开失败时保留下载地址
            self.log(f"下载页：{url}")

    # ---------- 一键升级 ----------

    def _start_upgrade(self, result: object) -> None:
        """后台下载并自检，主线程确认后由辅助进程替换程序。"""
        from .. import gui

        if self._upgrading:
            return
        self._upgrading = True
        if self._update_button is not None:
            self._update_button.config(text="升级中…")
        self.log("开始下载新版本…")
        self._upgrade_queue = queue.Queue()
        gui.threading.Thread(
            target=self._upgrade_worker, args=(result, self._upgrade_queue), daemon=True
        ).start()
        self.root.after(120, self._poll_upgrade)

    def _upgrade_worker(self, result: object, job: queue.Queue) -> None:
        from .. import updater

        def progress(written: int, total: int) -> None:
            # 服务器未提供 Content-Length 时只显示已下载的大小。
            job.put(("progress", (written, total) if total else (written,)))

        staging = updater.default_staging_root()
        target = ""
        try:
            plan = updater.plan_upgrade()
            if not plan.possible:
                job.put(("finish", (False, plan.reason or "当前环境不支持原地升级。", "")))
                return
            asset_url = getattr(result, "asset_url", "")
            if not asset_url:
                job.put(("finish", (False, "此版本没有免安装包，请手动下载。", "")))
                return
            archive = staging / "update.zip"
            updater.download_asset(
                asset_url, archive, proxy=updater.detect_proxy(), progress=progress
            )
            job.put(("note", "下载完成，正在解压…"))
            payload = updater.extract_payload(archive, staging / "payload")
            updater.remove_quietly(archive)
            job.put(("note", "正在运行新版本自检…"))
            passed, detail = updater.run_selftest(updater.payload_launcher(payload))
            job.put(("note", detail))
            if not passed:
                job.put(("finish", (False, f"新版本自检失败，已保留当前版本。\n{detail}", "")))
                return
            if result.latest is not None:
                target = result.latest.display_version
            decision: queue.Queue = queue.Queue()
            job.put(("confirm", (target, decision)))
            if not decision.get():
                job.put(("finish", (False, "已取消升级，已保留当前版本。", "")))
                return
            job.put(("note", "正在准备安装…"))
            updater.spawn_helper(plan, payload)
            self._upgrade_spawned = True
        except Exception as exc:  # noqa: BLE001 - 由主线程显示升级错误
            job.put(("finish", (False, f"{type(exc).__name__}: {exc}", "")))
            return
        finally:
            if not self._upgrade_spawned:
                # 辅助进程启动后会接管暂存目录。
                updater.discard_staging(staging)
        job.put(
            (
                "finish",
                (
                    True,
                    f"新版本 {target} 已准备好。安装后程序将自动重启。\n"
                    "旧版本将暂存在名称含 .old- 的备份目录中。",
                    "exit",
                ),
            )
        )

    def _poll_upgrade(self) -> None:
        box = getattr(self, "_upgrade_queue", None)
        if box is None:
            return
        while True:
            try:
                kind, payload = box.get_nowait()
            except queue.Empty:
                self.root.after(120, self._poll_upgrade)
                return
            if not self._upgrade_progress(kind, payload):
                return

    def _upgrade_progress(self, kind: str, payload: object) -> bool:
        """处理一条升级消息。返回 False 时停止轮询。"""
        if kind == "note":
            self.log(str(payload))
            return True
        if kind == "progress":
            self._upgrade_progress_text(payload)
            return True
        if kind == "confirm":
            target, decision = payload  # type: ignore[misc]
            agree = messagebox.askyesno(
                "确认升级",
                f"新版本 {target} 自检通过。现在替换当前版本吗？\n\n"
                "安装后程序将自动重启。",
            )
            if not agree:
                self.log("已取消升级。")
            decision.put(bool(agree))
            return True
        if kind == "finish":
            ok, message, action = payload  # type: ignore[misc]
            self._upgrade_finish(bool(ok), str(message), str(action))
            return False
        return True

    def _upgrade_progress_text(self, payload: object) -> None:
        """显示下载百分比。总大小未知时显示已下载的 KB 数。"""
        try:
            numbers = [int(item) for item in payload]  # type: ignore[union-attr]
        except (TypeError, ValueError):
            return
        if not numbers:
            return
        if len(numbers) >= 2 and numbers[1]:
            written, total = numbers[0], numbers[1]
            percent = min(100, int(written * 100 / total))
            self._update_button_text(f"升级中 {percent}%")
        else:
            self._update_button_text(f"升级中 {numbers[0] // 1024} KB")

    def _update_button_text(self, text: str) -> None:
        if self._update_button is None:
            return
        try:
            if not self._update_button.winfo_exists():
                return
            self._update_button.config(text=text)
        except tk.TclError:
            pass

    def _upgrade_finish(self, ok: bool, message: str, action: str) -> None:
        self._upgrading = False
        self.log(message)
        if not ok:
            self._update_button_text("有新版本")
            messagebox.showerror("升级未完成", message)
            return
        self._update_button_text("准备重启")
        if action == "exit":
            # 辅助进程最多等待 60 秒。此处不能弹出阻塞退出的模态对话框。
            self._end_self_for_upgrade()

    def _end_self_for_upgrade(self) -> None:
        """退出进程以释放程序目录。仅调用 root.quit() 只能停止 Tk 事件循环。"""
        self.log("正在退出程序以安装新版本…")
        try:
            self.root.quit()
        finally:
            os._exit(0)
