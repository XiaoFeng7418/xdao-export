"""输出目录、缓存管理、清单与发言者选择。"""

from __future__ import annotations

import os
import queue
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

from ..cache import parse_thread_id
from ..client import XdaoError
from .cache_files import CacheReport, check_cache_dir, clear_download_cache, estimate_cache


class FileActions:
    """输出目录、缓存管理、清单与发言者选择。"""

    def choose_folder(self) -> None:
        chosen = filedialog.askdirectory(
            title="选择导出目录", initialdir=self.output_var.get() or None
        )
        if chosen:
            self.output_var.set(chosen)
            self._dir_pinned = True
            self.refresh_cache_info()

    def open_folder(self) -> None:
        """依次尝试系统默认方式和资源管理器，均失败时列出各自的错误。"""
        from .. import gui

        folder = self.output_var.get().strip()
        if not folder:
            messagebox.showwarning("提示", "请先选择导出目录。")
            return
        try:
            Path(folder).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log(f"打开目录失败：{folder}，无法创建目录：{exc}")
            messagebox.showerror("无法打开目录", f"无法创建目录：{folder}\n\n{exc}")
            return
        reasons: list[str] = []
        for label, opener in (
            ("os.startfile", lambda: os.startfile(folder)),  # type: ignore[attr-defined]
            ("explorer", lambda: gui._spawn(["explorer", folder])),
            ("explorer /select,", lambda: gui._spawn(["explorer", f"/select,{folder}"])),
        ):
            try:
                opener()
            except Exception as exc:  # noqa: BLE001 - 记录错误后尝试下一种方式
                reasons.append(f"{label}：{exc}")
                continue
            self.log(f"已打开目录：{folder}（{label}）")
            return
        detail = "\n".join(reasons)
        self.log(f"打开目录失败：{folder}，{detail}")
        messagebox.showinfo(
            "无法打开目录",
            f"请将以下路径粘贴到资源管理器的地址栏：\n{folder}\n\n打开失败的原因：\n{detail}",
        )

    def _resolved_output_dir(self) -> str:
        """优先返回本次导出目录，未设置时读取界面中的路径。"""
        resolved = getattr(self, "_output_dir", "")
        if resolved:
            return str(resolved)
        try:
            return self.output_var.get().strip()
        except (AttributeError, tk.TclError):  # pragma: no cover - 界面尚未初始化
            return ""

    # ---------- 缓存 ----------

    def current_cache_dir(self) -> Path:
        """按抓取器的规则选择可写的缓存目录。"""
        from .. import gui

        return gui.resolve_cache_dir(self.settings.resolved_cache_dir(self.output_var.get().strip()))[0]

    def refresh_cache_info(self) -> None:
        from .. import gui

        requested = self.settings.resolved_cache_dir(self.output_var.get().strip())
        try:
            check_cache_dir(requested)
        except OSError as exc:
            self._cache_location = None
            self.cache_info_var.set(f"无法统计缓存：{exc}")
            return
        cache_dir, note = gui.resolve_cache_dir(requested)
        self._cache_location = (requested, cache_dir, note)
        self._show_cache_info(requested, cache_dir, note)

    def _show_cache_info(self, requested: Path, cache_dir: Path, note: str) -> None:
        report = estimate_cache(cache_dir)
        text = (
            f"缓存估算：{report.threads} 个串 · {report.pages} 页 · {report.images} 张图片 · "
            f"{report.size / 1024 / 1024:.1f} MB · {cache_dir}"
        )
        if report.error or report.skipped:
            text += "（部分路径已跳过）"
        if note:
            text += f"（原目录 {requested} 不可写，已自动切换目录）"
        self.cache_info_var.set(text)

    def clear_cache(self) -> None:
        from .. import gui

        if self._refuse_when_busy("清空缓存"):
            return
        # 只清理界面展示的位置。再次探测可写性可能创建目录或悄悄切换到别处。
        requested = self.settings.resolved_cache_dir(self.output_var.get().strip())
        location = getattr(self, "_cache_location", None)
        if not location or location[0] != requested:
            location = (requested, requested, "")
        _, cache_dir, _ = location
        try:
            if not check_cache_dir(cache_dir):
                messagebox.showinfo("提示", "当前没有缓存。")
                return
        except OSError as exc:
            messagebox.showerror("无法清空缓存", str(exc))
            return
        if location != getattr(self, "_cache_location", None):
            self._cache_location = location
            self._show_cache_info(*location)
        if not messagebox.askyesno(
            "清空缓存",
            f"将清理以下目录中可识别的串信息、分页和这些页面引用的图片：\n{cache_dir}\n\n"
            "保留导出文件、监控记录和其他文件。无法确认来源的缓存也会保留。\n"
            "下次导出或监控检查时可能需要重新下载。确定继续吗？",
        ) or self._refuse_when_busy("清空缓存"):
            return

        results = queue.SimpleQueue()
        cdn_path = self.client.cdn_path

        def work() -> None:
            try:
                results.put(clear_download_cache(cache_dir, cdn_path))
            except Exception as exc:
                results.put(CacheReport(error=str(exc)))

        def poll() -> None:
            try:
                report = results.get_nowait()
            except queue.Empty:
                self.root.after(80, poll)
                return
            self._clearing_cache = False
            if location == getattr(self, "_cache_location", None):
                self._show_cache_info(*location)
            message = f"已清理 {report.removed} 个缓存文件。"
            if report.skipped:
                message += f"已保留 {report.skipped} 项链接或无法确认来源的文件。"
            self.log(f"{message}目录：{cache_dir}")
            if report.error:
                messagebox.showerror("未能完成清理", f"{message}\n{report.error}")
            elif report.skipped or not report.removed:
                messagebox.showinfo("清理结果", message)

        self._clearing_cache = True
        self.log(f"正在核对并清理缓存：{cache_dir}")
        try:
            gui.threading.Thread(target=work, daemon=True).start()
        except RuntimeError as exc:
            self._clearing_cache = False
            messagebox.showerror("无法清空缓存", str(exc))
            return
        self.root.after(80, poll)

    # ---------- 饼干挑选 ----------

    def load_thread_list(self) -> None:
        """追加清单中尚未输入的串。存在无效行时拒绝导入并提示行号。"""
        from ..cache import parse_thread_id
        from ..threadlist import ThreadListError, read_thread_list

        chosen = filedialog.askopenfilename(
            title="选择串号清单",
            filetypes=[("文本文件", "*.txt *.md *.list"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        try:
            entries = read_thread_list(chosen)
        except ThreadListError as exc:
            messagebox.showerror("无法读取清单", str(exc))
            return

        existing = {
            parse_thread_id(line)
            for line in self.urls_text.get("1.0", "end").splitlines()
            if line.strip()
        }
        added = [entry for entry in entries if parse_thread_id(entry) not in existing]
        skipped = len(entries) - len(added)
        if not added:
            self.log(f"清单中的 {len(entries)} 个串均已添加。")
            return
        current = self.urls_text.get("1.0", "end-1c")
        prefix = "" if not current or current.endswith("\n") else "\n"
        self.urls_text.insert("end", prefix + "\n".join(added) + "\n")
        self.log(f"清单共 {len(entries)} 个串，新增 {len(added)} 个，重复 {skipped} 个。")

    def pick_cookies(self) -> None:
        from .. import gui

        urls = self._collect_urls()
        if not urls:
            messagebox.showwarning("提示", "请先输入串网址或串号。")
            return
        thread_id = parse_thread_id(urls[0])
        if thread_id is None:
            messagebox.showwarning("提示", "无法识别第一项的串号。")
            return

        self.apply_settings_to_client()
        self.pick_cookie_button.config(state="disabled", text="读取中…")

        def work() -> None:
            try:
                payload = self.client.fetch_thread_page(thread_id, 1)
                if isinstance(payload, str):
                    raise XdaoError(payload)
                if isinstance(payload, dict) and payload.get("success") is False:
                    raise XdaoError(str(payload.get("error") or "无法读取该串"))
                parsed = self.client.parse_thread_page(payload, 1)
                self._cookie_queue.put(("ok", parsed["posts"]))
            except Exception as exc:
                self._cookie_queue.put(("fail", str(exc)))

        gui.threading.Thread(target=work, daemon=True).start()
        self.root.after(80, self._poll_cookies)

    def _poll_cookies(self) -> None:
        from .. import gui

        try:
            kind, payload = self._cookie_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_cookies)
            return
        self.pick_cookie_button.config(state="normal", text="从串中挑选…")
        if kind == "fail":
            messagebox.showerror("读取失败", payload)
            return

        counter: dict[str, int] = {}
        po_hash = ""
        for post in payload:
            if post.is_po:
                po_hash = post.user_hash
            if post.user_hash:
                counter[post.user_hash] = counter.get(post.user_hash, 0) + 1
        if not counter:
            messagebox.showinfo("提示", "首页没有可选的饼干。")
            return
        gui.CookiePicker(self.root, counter, po_hash, self.hashes_var)
