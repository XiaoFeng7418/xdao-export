"""输出目录、缓存管理、清单与发言者选择。"""

from __future__ import annotations

import os
import queue
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

from ..cache import parse_thread_id
from ..client import XdaoError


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
        """打开导出目录（三道尝试，失败时说明各步骤的原因）。

        2026-10-02 运行环境：``os.startfile`` 在相关运行环境上被拒，界面上只弹了一个写着
        路径的提示框，看起来像「打开目录」这个按钮根本没用 —— 真正的原因
        （系统不让程序拉起资源管理器）被吞掉了。现在：``os.startfile`` 不行就
        直接叫 ``explorer``，再不行用 ``/select,``；每一次失败都记进运行日志，
        全都不行时把原因一起写给用户看。
        """
        from .. import gui

        folder = self.output_var.get().strip()
        if not folder:
            messagebox.showwarning("提示", "请先选择导出目录。")
            return
        try:
            Path(folder).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log(f"打开目录失败：{folder} —— 目录建不出来：{exc}")
            messagebox.showerror("打不开这个目录", f"{folder}\n\n目录建不出来：{exc}")
            return
        reasons: list[str] = []
        for label, opener in (
            ("os.startfile", lambda: os.startfile(folder)),  # type: ignore[attr-defined]
            ("explorer", lambda: gui._spawn(["explorer", folder])),
            ("explorer /select,", lambda: gui._spawn(["explorer", f"/select,{folder}"])),
        ):
            try:
                opener()
            except Exception as exc:  # noqa: BLE001 —— 换下一种打开方式就是了
                reasons.append(f"{label}：{exc}")
                continue
            self.log(f"已打开目录：{folder}（{label}）")
            return
        detail = "\n".join(reasons)
        self.log(f"打开目录失败：{folder} —— {detail}")
        messagebox.showinfo(
            "目录",
            f"{folder}\n\n系统没有让程序打开这个文件夹，试过的办法都失败了：\n{detail}\n\n"
            "可以自己把这个路径粘到资源管理器的地址栏里。",
        )

    def _resolved_output_dir(self) -> str:
        """本次导出实际用的目录（收尾提示用）。

        ``start()`` 定下目录后存在 ``self._output_dir``；这里兜底读界面上的
        输入框，任何情况下都返回一个字符串 —— 收尾函数绝不能因为拿不到目录
        而抛异常（看到的会是「界面出错」而不是导出结果）。
        """
        resolved = getattr(self, "_output_dir", "")
        if resolved:
            return str(resolved)
        try:
            return self.output_var.get().strip()
        except (AttributeError, tk.TclError):  # pragma: no cover - 界面还没建好
            return ""

    # ---------- 缓存 ----------

    def current_cache_dir(self) -> Path:
        """本次真正会用到的缓存目录。

        设置里填的目录如果写不进去（只读介质、权限受限等），抓取层会自动换个能写的
        地方，这里保持一致，免得界面显示的目录和实际用的是两个。
        """
        from .. import gui

        return gui.resolve_cache_dir(self.settings.resolved_cache_dir(self.output_var.get().strip()))[0]

    def refresh_cache_info(self) -> None:
        from .. import gui

        requested = self.settings.resolved_cache_dir(self.output_var.get().strip())
        cache_dir, note = gui.resolve_cache_dir(requested)
        threads = 0
        size = 0
        threads_dir = cache_dir / "threads"
        if threads_dir.exists():
            for path in threads_dir.glob("*.json"):
                threads += 1
                try:
                    size += path.stat().st_size
                except OSError:
                    pass
        images_dir = cache_dir / "images"
        images = 0
        if images_dir.exists():
            for path in images_dir.rglob("*"):
                if path.is_file():
                    images += 1
                    try:
                        size += path.stat().st_size
                    except OSError:
                        pass
        text = f"缓存：{threads} 个串 · {images} 张图片 · {size / 1024 / 1024:.1f} MB · {cache_dir}"
        if note:
            text += f"（原目录 {requested} 写不进去，已自动改用这里）"
        self.cache_info_var.set(text)

    def clear_cache(self) -> None:
        cache_dir = self.current_cache_dir()
        if not cache_dir.exists():
            messagebox.showinfo("提示", "当前没有缓存。")
            return
        if not messagebox.askyesno(
            "清空缓存",
            f"将删除以下目录里的全部缓存：\n{cache_dir}\n\n"
            "已导出的文件不受影响，但下次导出需要重新下载。确定继续吗？",
        ):
            return
        import shutil

        try:
            shutil.rmtree(cache_dir)
            self.log(f"缓存已清空：{cache_dir}")
        except OSError as exc:
            messagebox.showerror("清空失败", str(exc))
        self.refresh_cache_info()

    # ---------- 饼干挑选 ----------

    def load_thread_list(self) -> None:
        """从文本文件读一批串号，追加到输入框里（同一串号不重复加）。

        解析与报错都在 :mod:`xdao.threadlist`：有认不出的行就整体拒绝并指出
        行号，不静默跳过——少导一个串比报错难发现得多。
        """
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
            messagebox.showerror("读不了这个清单", str(exc))
            return

        existing = {
            parse_thread_id(line)
            for line in self.urls_text.get("1.0", "end").splitlines()
            if line.strip()
        }
        added = [entry for entry in entries if parse_thread_id(entry) not in existing]
        skipped = len(entries) - len(added)
        if not added:
            self.log(f"清单里的 {len(entries)} 个串都已经在输入框里了。")
            return
        current = self.urls_text.get("1.0", "end-1c")
        prefix = "" if not current or current.endswith("\n") else "\n"
        self.urls_text.insert("end", prefix + "\n".join(added) + "\n")
        self.log(f"从清单读到 {len(entries)} 个串：新增 {len(added)} 个，已有 {skipped} 个。")

    def pick_cookies(self) -> None:
        from .. import gui

        urls = self._collect_urls()
        if not urls:
            messagebox.showwarning("提示", "请先在输入框里填写一个串网址。")
            return
        thread_id = parse_thread_id(urls[0])
        if thread_id is None:
            messagebox.showwarning("提示", "无法识别第一个网址里的串号。")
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
            messagebox.showinfo("提示", "第一页里没有可选的饼干。")
            return
        gui.CookiePicker(self.root, counter, po_hash, self.hashes_var)
