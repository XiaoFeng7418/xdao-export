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
        # 定时器挂在根窗口上，可能晚于它所属的那组控件销毁。
        if self._closing:
            return False
        try:
            return self._update_button is None or bool(self._update_button.winfo_exists())
        except tk.TclError:
            return False

    def check_update(self, silent: bool = False) -> None:
        """问一次 GitHub 有没有新版本。

        查完把结果写进运行日志：有新版本会带一个 ★，失败只说一句。
        启动时优先读缓存，只写日志。手动点「检查更新」时实时查询。
        点「有新版本」时，先复核缓存中的版本，再用最新结果询问是否下载。
        """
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
        # 结果用队列交回主线程：Tk 的对象只能在主线程里碰，工作线程直接调
        # after() 会撞上 RuntimeError: main thread is not in main loop。
        self._update_queue = queue.Queue()
        gui.threading.Thread(
            target=self._update_worker, args=(self._update_queue, not silent), daemon=True
        ).start()
        self.root.after(120, self._poll_update, offer_after_refresh)

    def _update_worker(self, box: queue.Queue, force: bool = True) -> None:
        try:
            from .. import update_check

            result = update_check.check_for_update(force=force)
        except Exception:  # noqa: BLE001 —— 查版本失败绝不能影响主流程
            result = None
        box.put(result)

    def _poll_update(self, offer_after_refresh: bool = False) -> None:
        """在主线程里看一眼后台查完没有（和导出、监控用的是同一套做法）。"""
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
            # 查不到（没网、代理不通）只说一次，不反复念
            self.log(line)

    def _offer_download(self, result: object) -> None:
        """发现有新版本之后：能原地升级就问一句，否则退回「打开下载页」。

        能不能原地升级取决于环境（打包版、目录可写……），这些都由
        :func:`xdao.updater.plan_upgrade` 判断，判断结果会直接说给用户听。
        """
        from .. import updater

        url = getattr(result, "url", "")
        text = getattr(result, "line", lambda: "")()
        plan = updater.plan_upgrade()
        if plan.possible and getattr(result, "asset_url", ""):
            size = getattr(result, "asset_size", 0)
            size_text = f"，{size / 1024 / 1024:.1f} MB" if size else ""
            if messagebox.askyesno(
                "有新版本",
                f"{text}\n\n现在下载并安装吗？{size_text}\n"
                "会先把新版跑一遍自检，通过了才替换；旧版本仍留在原地，"
                "万一新版起不来可以改回来。",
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
        except Exception:  # noqa: BLE001 —— 打不开浏览器就把网址写进日志
            self.log(f"下载页：{url}")

    # ---------- 一键升级 ----------

    def _start_upgrade(self, result: object) -> None:
        """下载新版 → 自检 → 换文件 → 重启，四步都在后台线程里做。

        每步结果用 ``_upgrade_queue`` 交回主线程：Tk 只能在主线程碰，
        这条规矩和导出、监控、查版本那边一模一样。
        """
        from .. import gui

        if self._upgrading:
            return
        self._upgrading = True
        if self._update_button is not None:
            self._update_button.config(text="升级中…")
        self.log("开始下载新版本…（下载和自检期间界面照常能用）")
        self._upgrade_queue = queue.Queue()
        gui.threading.Thread(
            target=self._upgrade_worker, args=(result, self._upgrade_queue), daemon=True
        ).start()
        self.root.after(120, self._poll_upgrade)

    def _upgrade_worker(self, result: object, job: queue.Queue) -> None:
        from .. import updater

        def progress(written: int, total: int) -> None:
            # 有总长度就报百分比，没有就只报已下多少（服务器没给 Content-Length）
            job.put(("progress", (written, total) if total else (written,)))

        staging = updater.default_staging_root()
        target = ""
        try:
            plan = updater.plan_upgrade()
            if not plan.possible:
                job.put(("finish", (False, plan.reason or "这个环境不能原地升级。", "")))
                return
            asset_url = getattr(result, "asset_url", "")
            if not asset_url:
                job.put(("finish", (False, "这个版本的发布里没有免安装包，只好手工下载。", "")))
                return
            archive = staging / "update.zip"
            updater.download_asset(
                asset_url, archive, proxy=updater.detect_proxy(), progress=progress
            )
            job.put(("note", "下载完成，正在解压…"))
            payload = updater.extract_payload(archive, staging / "payload")
            # zip 已经解开了，先把这十几 MB 删掉，别在用户 %TEMP% 里占着
            updater.remove_quietly(archive)
            job.put(("note", "正在给新版本做自检（先跑一遍再换，免得换上去打不开）…"))
            passed, detail = updater.run_selftest(updater.payload_launcher(payload))
            job.put(("note", detail))
            if not passed:
                job.put(("finish", (False, f"{detail}，这次不换，现场保持原样。", "")))
                return
            if result.latest is not None:
                target = result.latest.display_version
            decision: queue.Queue = queue.Queue()
            job.put(("confirm", (target, decision)))
            if not decision.get():
                job.put(("finish", (False, "已取消升级，现场保持原样。", "")))
                return
            job.put(("note", "正在替换文件…"))
            updater.spawn_helper(plan, payload)
            self._upgrade_spawned = True
        except Exception as exc:  # noqa: BLE001 —— 升级失败绝不能把界面带走
            job.put(("finish", (False, f"{type(exc).__name__}: {exc}", "")))
            return
        finally:
            if not self._upgrade_spawned:
                # 没交给帮手就把暂存丢掉，别在用户 %TEMP% 里留个几十 MB 的空壳；
                # 交给帮手的那一次不能删 —— 帮手正要用里面的新版本。
                updater.discard_staging(staging)
        job.put(
            (
                "finish",
                (
                    True,
                    f"新版本 {target} 已就位，程序马上自己重启。\n"
                    "旧版本留在原目录（名字里带 .old-），下次启动会自动清掉。",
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
        """处理一条升级进度；返回 False 表示不再继续轮询。"""
        if kind == "note":
            self.log(str(payload))
            return True
        if kind == "progress":
            self._upgrade_progress_text(payload)
            return True
        if kind == "confirm":
            target, decision = payload  # type: ignore[misc]
            agree = messagebox.askyesno(
                "立刻升级",
                f"新版本自检通过，现在就用它替换当前程序吗？\n\n"
                f"即将换成：{target}\n"
                "换好之后程序会自己重启。",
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
        """按钮上的进度：知道总长度就写百分比，不知道就写已经下了多少 KB。"""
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
            messagebox.showerror("升级没成功", message)
            return
        self._update_button_text("升级完成")
        if action == "exit":
            # 升级辅助进程等待主程序退出：它要拿到「现场目录已经没人占用」才动手换。
            #
            # 这里**不能弹消息框**：模态框会一直等着用户点确定，而帮手
            # 只在 WAIT_FOR_EXIT_SECONDS(60s) 内等老进程消失，点慢一拍这次
            # 升级就白换了（用户还看见「升级完成」）。上面那行 log 已经报过
            # 新版就位，直接让位即可。
            self._end_self_for_upgrade()

    def _end_self_for_upgrade(self) -> None:
        """升级交出去了，把自己彻底结束掉，好让帮手能换目录。

        **不能只 `root.quit()`**：实测（`_scratch\\诊断探针`）在
        实际运行中 `quit()` 之后进程还在，哪怕当时只剩一个主线程 —— 帮手
        `wait_for_exit` 等满 60 秒就放弃，用户看到「升级完成」但目录其实没换。
        Tk 的退出本来就只打算结束事件循环，所以这里直接结束进程。

        此刻该落的盘都已经落了（下载、解压、自检、帮手都做完了），
        剩下要做的只有「让开位置」，没有需要慢慢收尾的东西。
        """
        self.log("退出程序，把位置让给新版本…")
        try:
            self.root.quit()
        finally:
            os._exit(0)
