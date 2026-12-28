"""输出目录、缓存管理、清单与发言者选择。"""

from __future__ import annotations

import os
import queue
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

from ..cache import filter_until_thread_id
from ..post_limit import PostLimit, parse_post_limit
from ..sites import get_site_adapter, resolve_thread_ref
from ..sites.base import normalized_page
from .cache_files import CacheReport, check_cache_dir, clear_download_cache, estimate_cache


def _cache_summary(requested: Path, cache_dir: Path) -> str:
    """只读统计。写权限和备用目录由实际导出或监控决定。"""
    report = estimate_cache(cache_dir) if check_cache_dir(cache_dir) else CacheReport()
    text = (
        f"缓存估算：{report.threads} 个串 · {report.pages} 页 · {report.images} 张图片 · "
        f"{report.size / 1024 / 1024:.1f} MB · {cache_dir}"
    )
    if report.error or report.skipped:
        text += "（部分路径已跳过）"
    if cache_dir != requested:
        text += f"（原目录 {requested} 不可写，已自动切换目录）"
    return text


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

    _used_cache_location: tuple[Path, Path] | None = None
    _cache_info_location: tuple[Path, Path] | None = None
    _cache_scan: tuple[tuple[Path, Path], queue.SimpleQueue] | None = None

    def current_cache_dir(self) -> Path:
        """监控开始时选择可写目录，供后续统计和清理沿用。"""
        from .. import gui

        requested = self.settings.resolved_cache_dir(self.output_var.get().strip())
        actual, _ = gui.resolve_cache_dir(requested)
        self._used_cache_location = (requested, actual)
        return actual

    def _cache_location(self) -> tuple[Path, Path]:
        requested = self.settings.resolved_cache_dir(self.output_var.get().strip())
        used = self._used_cache_location
        return used if used and used[0] == requested else (requested, requested)

    def _on_output_edited(self, _event: tk.Event) -> None:
        # 回车后离焦、固定缓存目录等情况都无需再次扫描。
        if self._closing or self._clearing_cache:
            return
        if self._cache_info_location != self._cache_location():
            self.refresh_cache_info()

    def refresh_cache_info(self) -> None:
        from .. import gui

        if getattr(self, "_closing", False) or getattr(self, "_clearing_cache", False):
            return
        location = self._cache_location()
        if self._cache_scan and self._cache_scan[0] == location:
            # 监控可能连续发来多条更新，同一目录最多再统计一次。
            self._cache_scan_again = True
            return
        results = queue.SimpleQueue()
        self._cache_scan = scan = (location, results)
        self._cache_info_location = location
        self._cache_scan_again = False
        self.cache_info_var.set(f"正在统计缓存… {location[1]}")

        def work() -> None:
            try:
                results.put(_cache_summary(*location))
            except Exception as exc:
                results.put(f"无法统计缓存：{exc}")

        def poll() -> None:
            # 切换目录或开始清理后，旧统计即使晚到也不能覆盖新结果。
            if getattr(self, "_closing", False) or self._cache_scan is not scan:
                return
            try:
                text = results.get_nowait()
            except queue.Empty:
                self.root.after(80, poll)
                return
            self._cache_scan = None
            changed = location != self._cache_location()
            entry = getattr(self, "_output_entry", None)
            if changed and entry is not None and entry.focus_get() is entry:
                # 旧统计返回时若仍在输入路径，等回车或离焦后再扫完整的目录。
                self._cache_info_location = None
                self.cache_info_var.set("按回车或点击输入框外的区域，刷新缓存统计。")
            elif self._cache_scan_again or changed:
                self.refresh_cache_info()
            else:
                self.cache_info_var.set(text)

        try:
            gui.threading.Thread(target=work, daemon=True).start()
        except RuntimeError as exc:
            self._cache_scan = None
            self.cache_info_var.set(f"无法统计缓存：{exc}")
            return
        self.root.after(80, poll)

    def clear_cache(self) -> None:
        from .. import gui

        if getattr(self, "_closing", False) or self._refuse_when_busy("清空缓存"):
            return
        # 在弹窗前固定目标，确认后不再探测可写性或切换到其他目录。
        _, cache_dir = self._cache_location()
        try:
            if not check_cache_dir(cache_dir):
                messagebox.showinfo("提示", "当前没有缓存。")
                return
            cache_dir = cache_dir.absolute()
        except OSError as exc:
            messagebox.showerror("无法清空缓存", str(exc))
            return
        if not messagebox.askyesno(
            "清空缓存",
            f"确定清理这个目录中的缓存吗？\n{cache_dir}\n\n"
            "删除可识别的串信息、分页和这些页面引用的缓存图片。\n"
            "保留导出文件、监控记录、来源不明的缓存和其他文件。\n"
            "下次导出或监控检查时可能需要重新下载。",
        ) or getattr(self, "_closing", False) or self._refuse_when_busy("清空缓存"):
            return

        results = queue.SimpleQueue()
        cdn_path = self.client.cdn_path

        def work() -> None:
            try:
                results.put(clear_download_cache(cache_dir, cdn_path))
            except Exception as exc:
                results.put(CacheReport(error=str(exc)))

        def poll() -> None:
            if getattr(self, "_closing", False):
                return
            try:
                report = results.get_nowait()
            except queue.Empty:
                self.root.after(80, poll)
                return
            self._clearing_cache = False
            self.refresh_cache_info()
            message = f"已清理 {report.removed} 个缓存文件。"
            if report.skipped:
                if report.error:
                    message += f"另有 {report.skipped} 项已跳过。图片清理失败时会保留关联分页。"
                else:
                    message += f"已保留 {report.skipped} 项链接或无法确认来源的文件。"
            if report.error:
                message += "请检查文件占用和访问权限，再点击「清空缓存」重试。"
            self.log(f"{message}目录：{cache_dir}")
            if report.error:
                messagebox.showerror("未能完成清理", f"{message}\n{report.error}")
            elif report.skipped or not report.removed:
                messagebox.showinfo("清理结果", message)

        self._clearing_cache = True
        self._cache_scan = None
        self.cache_info_var.set(f"正在清理缓存… {cache_dir}")
        self.log(f"正在核对并清理缓存：{cache_dir}")
        try:
            # 关闭窗口后继续清理，避免只删除分页缓存而遗漏图片。
            gui.threading.Thread(target=work, daemon=False).start()
        except RuntimeError as exc:
            self._clearing_cache = False
            self.refresh_cache_info()
            messagebox.showerror("无法清空缓存", str(exc))
            return
        self.root.after(80, poll)

    def load_thread_list(self) -> None:
        """追加清单中尚未输入的串。存在无效行时拒绝导入并提示行号。"""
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

        current = self.urls_text.get("1.0", "end-1c")
        # 同站同串的不同页只导入一次，两站的同号串分别保留。
        existing = {ref.cache_key for line in current.splitlines() if (ref := resolve_thread_ref(line))}
        added = [
            entry for entry in entries
            if (ref := resolve_thread_ref(entry)) is None or ref.cache_key not in existing
        ]
        skipped = len(entries) - len(added)
        if not added:
            self.log(f"清单中的 {len(entries)} 个串均已添加。")
            return
        prefix = "" if not current or current.endswith("\n") else "\n"
        self.urls_text.insert("end", prefix + "\n".join(added) + "\n")
        self.log(f"清单共 {len(entries)} 个串，新增 {len(added)} 个，重复 {skipped} 个。")

    def pick_cookies(self) -> None:
        """列出截止范围内第一个串的首页作者，保留当前筛选供用户调整。"""
        from .. import gui

        urls = self._collect_urls()
        if not urls:
            messagebox.showwarning("提示", "请先输入串网址或串号。")
            return
        limits = self.validate_export_range()
        if limits is None:
            return
        _, until = limits
        urls, _ = filter_until_thread_id(urls, until)
        if not urls:
            messagebox.showwarning("没有可读取的串", "所有串号均大于截止串号。请调大或清空「截止串号」后重试。")
            return
        ref = resolve_thread_ref(urls[0])
        if ref is None:
            messagebox.showwarning("提示", "无法识别第一项的串号。")
            return

        limit = PostLimit(
            until_floor=parse_post_limit(self.until_floor_var.get(), floor=True),
            until_post_id=parse_post_limit(self.until_post_id_var.get(), floor=False),
        )
        self.apply_settings_to_client()
        client = self.client
        adapter = get_site_adapter(ref.site)
        self.pick_cookie_button.config(state="disabled", text="读取中…")

        def work() -> None:
            try:
                payload = adapter.fetch_page(client, ref.thread_id, 1)
                adapter.raise_for_error(payload, ref.thread_id)
                self._cookie_queue.put(("ok", limit.select(normalized_page(payload).posts)))
            except Exception as exc:
                self._cookie_queue.put(("fail", str(exc)))

        try:
            gui.threading.Thread(target=work, daemon=True).start()
        except RuntimeError as exc:
            self.pick_cookie_button.config(state="normal", text="从串中挑选…")
            messagebox.showerror("读取失败", str(exc))
            return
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
