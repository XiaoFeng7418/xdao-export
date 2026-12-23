"""导出队列、取消和完成通知。"""

from __future__ import annotations

import queue
import time
from dataclasses import dataclass
from pathlib import Path
from tkinter import messagebox

from .. import pdf_opts
from ..cache import filter_until_thread_id
from ..cancel import ExportCancelled
from ..client import XdaoError
from ..export_report import (
    ReportEntry, finish_merged_report, incomplete_note, prepare_merge, reached_requested_limit,
    take_missing_images, thread_label, write_report,
)
from ..exporters import ThreadData
from ..human import duration as human_duration
from ..paths import OutputDirNotWritable
from ..sites import resolve_thread_ref

# 限制单轮队列消费，给 Tk 的重绘、滚动和取消操作留出机会。
EVENT_BATCH_SIZE = 100


@dataclass(frozen=True)
class _ImageWarning:
    summary: str
    preview: tuple[str, ...]
    image_only_threads: int
    report_hint: str


def _image_warning(entries: list[ReportEntry], report_path: Path | None) -> _ImageWarning | None:
    """只向主线程传文件名与数量。图片地址留在报告里。"""
    affected = [entry for entry in entries if entry.missing_images]
    if not affected:
        return None
    count = sum(len(entry.missing_images) for entry in affected)
    target = "合并文件" if affected[0].merged_file else f"{len(affected)} 个文件"
    return _ImageWarning(
        summary=f"{target}缺图 {count} 张",
        # 对话框最多显示五项，再带一项供截断判断。完整列表已按文件记入日志。
        preview=tuple(f"{entry.output}：缺图 {len(entry.missing_images)} 张" for entry in affected[:6]),
        # 缺页的串已经扣过。合并文件不能按图片倒推受影响的串数。
        image_only_threads=sum(not entry.note and not entry.merged_file for entry in affected),
        report_hint=f"图片地址见 {report_path.name}" if report_path else "图片清单未能写入。",
    )


def _issue_label(pages: bool, image_count: int) -> str:
    labels = ["缺页"] if pages else []
    if image_count:
        labels.append(f"缺图 {image_count} 张")
    return "和".join(labels)


class ExportController:
    """导出队列、取消和完成通知。"""

    # ---------- 导出 ----------

    def _collect_urls(self) -> list[str]:
        return [
            line.strip()
            for line in self.urls_text.get("1.0", "end").splitlines()
            if line.strip()
        ]

    def prepare_export_dir(self) -> str | None:
        """定下这一趟的导出目录；拦下不可用的情况时返回 None。

        单独抽出来是为了能直接测（``start()`` 会真的开线程、还会把偏好写进配置）。
        """
        from .. import gui

        output_dir = self.output_var.get().strip()
        if not output_dir:
            messagebox.showwarning("提示", "请选择导出目录。")
            return None

        # 这个目录连"建出来"都做不到时才拦下（例如路径指向不存在又无权创建的盘）。
        # 只写不进探针文件不算数 —— 那正是 v0.5.0 把用户挡在门外的那次教训。
        try:
            gui.ensure_writable(output_dir)
        except OutputDirNotWritable as exc:
            messagebox.showerror("导出目录不可用", str(exc))
            return None

        # 实测过：抓取全成功、写文件时权限拒绝，整趟白跑（Windows 的受控文件夹访问
        # 默认保护桌面/文档）。所以先挑一个真写得进去的目录 —— 挑不到原位就自动换。
        # 命令行/界面上显式写死的目录不换地方，只把问题说清楚。
        allow_fallback = not self._dir_pinned
        choice = gui.choose_writable_dir(output_dir, kind="导出", allow_fallback=allow_fallback)
        output_dir = str(choice.path)
        if choice.fallback:
            # 兜底位置可能是第一次用，先建出来（探测只确认"写得进去"，不负责留下目录）。
            try:
                Path(output_dir).mkdir(parents=True, exist_ok=True)
            except OSError:  # pragma: no cover - 探测刚说过能写，走到这里基本是磁盘满
                pass
            # 只改界面上显示的目录，不动用户的设置：这一趟写兜底位置，下次仍按他设的试。
            self.output_var.set(output_dir)
        for note in choice.notes:
            self.log(note)
        if choice.notes and choice.fallback:
            messagebox.showwarning(
                "导出目录已自动改到能写的位置",
                "\n\n".join(choice.notes)
                + f"\n\n本次的成品都会放在：\n{output_dir}\n\n"
                "想固定用别的位置：把导出目录换成不受保护的地方（例如自建的文件夹）。"
                "如果连兜底位置也写不进去，多半是程序本身被判成「受限」——"
                "把程序整个文件夹挪到一个不受限的位置再试。",
            )
        return output_dir

    def start(self, urls: list[str] | None = None) -> None:
        # 导出或监控在跑时应避免再次开：两个线程会同时往缓存与导出目录里写。
        from .. import gui

        if self._refuse_when_busy("开始导出"):
            return
        urls = urls if urls is not None else self._collect_urls()
        # B 岛输入是公开串，免登录。
        # 纯 B 岛批次直接开始；混合批次仍保留 X 岛登录提示。
        public_bog_only = bool(urls) and all(
            (ref := resolve_thread_ref(url)) is not None and ref.site == "bog"
            for url in urls
        )
        if not self.settings.userhash and not getattr(self, "_temporary_login", False) and not public_bog_only:
            # 公开串允许直接导出，能读取的页数以站点实际返回的内容为准。
            wants_login = messagebox.askyesno(
                "还没登录",
                "未登录也能导出 X 岛公开串，但长串的后续页面可能受限。\n"
                "需要登录才能查看的版块，请先登录。\n\n"
                "现在登录吗？选「否」将继续导出。",
            )
            if wants_login:
                self.open_login()
                return
            self.log("未登录，X 岛长串的后续页面可能受限。建议先登录再导出长串。")

        if not urls:
            messagebox.showwarning("提示", "请至少输入一个串网址。")
            return

        # 串号截止在这里就切好：过滤只做一次，后面计数、进度、导出全用切过的那份，
        # 不会出现"进度显示 5 个、实际导 3 个"这种对不上的情况。
        until_thread_id = self.until_thread_id()
        kept, skipped = filter_until_thread_id(urls, until_thread_id)
        if not kept:
            messagebox.showwarning(
                "没有要导出的串",
                "串号截止把列表里的串全都挡住了。\n\n"
                "截止是「抓到该串号为止（含它）」：列表里串号比它大的串都会跳过。\n"
                "把截止改成更大的串号，或者清空截止框后重试。",
            )
            return
        urls = kept

        resolved = self.prepare_export_dir()
        if resolved is None:
            return
        # 导出范围在这里定下来（主线程算一次，worker 线程直接用）：
        # max_pages=0 表示不限，抓取层仍会用自己那道安全阀；
        # until_thread_id 的过滤已经在上面做完了。
        max_pages = self.max_pages_limit()
        # 导出目录存到实例上：_finish()（结束汇总/弹窗）跑在主线程，
        # 拿不到 start() 里的局部变量。曾经这里只写局部变量，导致
        # 一整趟导出结束后弹「NameError: name 'output_dir' is not defined」
        # （2026-09-30 实测：抓取失败后 _finish 一跑就崩）。
        self._output_dir = resolved
        output_dir = resolved

        self.persist_prefs()
        self.apply_settings_to_client()

        # Tk 控件和可变设置只在主线程读取，日志与后台任务共用本次选择。
        scope = self.scope_var.get()
        format_key = self.current_format()
        image_mode = self.current_image_mode()
        include_hashes = self.parse_hashes()
        use_cache = bool(self.use_cache_var.get())
        cache_dir = self.settings.resolved_cache_dir(output_dir)
        page_workers = self.settings.page_workers
        template = self.settings.filename_template or None
        merge_requested = bool(self.settings.merge_export)
        skip_existing = self.settings.skip_existing
        font_size = self.settings.export_font_size
        browser_path = self.settings.pdf_browser or None
        pdf_options = pdf_opts.from_settings(self.settings)
        client = self.client
        send = self._export_queue.put

        self._exporting = True
        # 当前批次导出的停止位：传给抓取层与导出器，点「取消」时举起来。
        stop_event = gui.threading.Event()
        self._export_stop = stop_event
        self._set_export_controls(running=True)
        self.progress_bar.start(12)
        self.progress_var.set("开始导出…")
        gui.App._present_activity(self, "准备中", "正在准备抓取与导出", "accent")
        self.log(
            f"开始导出：{len(urls)} 个串，格式 {format_key}，"
            f"缓存 {'启用' if use_cache else '关闭'}。"
        )
        self.log(f"导出目录：{output_dir}")
        self.log(gui._describe_export_range(max_pages, until_thread_id, skipped))
        if format_key in ("html", "pdf", "epub"):
            # TXT / Markdown 是纯文本，没有字号可言 —— 那种格式下不提这一行。
            self.log(f"正文字号：{font_size} CSS 像素。")
        if skip_existing:
            # 开着的时候说一句：不然用户看到「成功 8 / 8」会以为全都重新导了一遍。
            self.log("已开启「跳过已有的非空文件」。同名成品已存在就跳过，空文件仍会重做。")
        if merge_requested:
            self.log("合并导出：这次导出的串写进同一份文件。")
        self._log_image_mode_note()
        if format_key == "pdf":
            # 只在真的改过纸张/边距/背景/页码时说一声，全默认不必占一行。
            if pdf_options.needs_cdp or not pdf_options.background:
                self.log(f"PDF 设置：{pdf_options.describe()}")

        def queue_log(message: str) -> None:
            send(("log", message))

        def worker_body() -> None:
            merge_export = merge_requested
            fetcher = gui.CachedThreadFetcher(
                client,
                cache_dir=cache_dir,
                progress=queue_log,
                use_cache=use_cache,
                stop=stop_event,
                page_workers=page_workers,
            )
            # 抓取器在后台探测可写目录，图片与页面使用同一个实际缓存位置。
            actual_cache_dir = getattr(fetcher, "cache_dir", cache_dir)
            client.image_cache_dir = actual_cache_dir / "images" if use_cache else None
            exporter = gui.create_exporter(
                format_key,
                client,
                progress=queue_log,
                filename_template=template,
                image_mode=image_mode,
                browser_path=browser_path,
                pdf_options=pdf_options,
                font_size=font_size,
                stop=stop_event,
                skip_existing=skip_existing,
                batch=len(urls) > 1,
            )
            if merge_export and not getattr(exporter, "supports_merge", False):
                # 勾了合并却选了不支持的格式：说一声再按一串一份走。
                queue_log(f"提示：{format_key} 不支持合并导出，仍按一个串一份文件保存。")
                merge_export = False
            merged_threads: list[ThreadData] = []

            succeeded = 0
            failed: list[str] = []
            # 抓下来但明确不完整的串（缺页/撞上安全上限）：产物已经写出去了，
            # 所以要单独收集，在结束时的汇总里提醒用户"这几份别当全的用"。
            incomplete: list[str] = []
            suggest_login = False
            # 缺页/缺图的清单：结束时落成一份文本，程序关了之后也还能核对。
            report_entries: list[ReportEntry] = []
            omitted: tuple[str, ...] = ()
            cancelled = False
            started = time.time()
            for index, url in enumerate(urls, start=1):
                if stop_event.is_set():
                    cancelled = True
                    break
                # 按「已经处理完的那几个」的平均耗时估还剩多久。第一个串还没开始
                # 时没有样本，就不瞎猜（eta 传 0，界面上不显示）。
                done_before = index - 1
                eta = 0.0
                if done_before > 0:
                    spent = time.time() - started
                    eta = spent / done_before * (len(urls) - done_before)
                send(
                    (
                        "progress",
                        (done_before, len(urls), f"[{index}/{len(urls)}] {url}", eta),
                    )
                )
                try:
                    # max_pages 是"每个串最多抓几页"：0 交给抓取层当"不限"
                    # （那道安全阀仍在），撞上限时 result.retry_note 会说清楚。
                    result = fetcher.fetch(url, max_pages=max_pages)
                    limited = reached_requested_limit(result, max_pages)
                    missing = "" if limited else incomplete_note(result)
                    thread = ThreadData(
                        thread_id=result.meta.thread_id,
                        title=result.meta.title,
                        po_hash=result.meta.po_hash,
                        posts=list(result.posts),
                        site=getattr(result.meta, "site", "xdao"),
                        has_failed_pages=bool(missing),
                    )
                    queue_log(
                        f"[{index}/{len(urls)}] No.{thread.thread_id} "
                        f"{len(thread.posts)} 楼 · {result.reason}"
                    )
                    if limited:
                        queue_log(f"[{index}/{len(urls)}] 已按设置抓取前 {max_pages} 页。")
                    elif missing:
                        queue_log(f"[{index}/{len(urls)}] 注意：{missing}")
                    elif getattr(result, "retry_note", ""):
                        queue_log(f"[{index}/{len(urls)}] {result.retry_note}")
                    if getattr(result, "cache_warning", ""):
                        # 缓存出问题意味着这次抓取可能没留下断点续传的成果（换个目录继续、
                        # 或者干脆没写成），必须说清楚，否则用户会以为下次能续上。
                        queue_log(f"[{index}/{len(urls)}] 提示：{result.cache_warning}")
                    report = ReportEntry(
                        label=thread_label(thread.thread_id, thread.site), title=thread.title,
                        posts=len(thread.posts), note=missing,
                    )
                    if merge_export:
                        merged_threads.append(thread)
                        queue_log(f"[{index}/{len(urls)}] 已收进合并文件的待写队列")
                    else:
                        path = exporter.save(
                            thread, scope, Path(output_dir), include_hashes=include_hashes
                        )
                        succeeded += 1
                        if getattr(exporter, "last_skipped", False):
                            queue_log(f"[{index}/{len(urls)}] 跳过已有成品：{path.name}")
                            continue
                        report.output = path.name
                        report.missing_images = take_missing_images(exporter)
                        issues = _issue_label(bool(missing), len(report.missing_images))
                        action = f"已保存部分内容（{issues}）" if issues else "完成"
                        prefix = "警告：" if issues else ""
                        queue_log(f"{prefix}[{index}/{len(urls)}] {action}：{path.name}")
                    report_entries.append(report)
                    if report.note:
                        incomplete.append(f"{thread.thread_id}：{report.note}")
                        suggest_login = (
                            len(urls) == 1 and not skipped and thread.site == "xdao"
                            and bool(getattr(result, "failed_pages", None))
                            and bool(getattr(result, "suggest_login", False))
                        )
                except ExportCancelled:
                    # 取消不是失败：已经导出的文件保留，剩下的串不再处理。
                    cancelled = True
                    queue_log(f"[{index}/{len(urls)}] 已取消，这一项没导完")
                    break
                except Exception as exc:
                    failed.append(url)
                    take_missing_images(exporter)
                    detail = str(exc) if isinstance(exc, XdaoError) else gui.describe_export_failure(exc)
                    queue_log(f"[{index}/{len(urls)}] 失败：{detail}")

            # 抓页时撞上限流会自动退回串行；把这个结果带回主线程记进配置，
            # 免得下次又先开两路、再被限流一次才退。线程里不碰 Tk 变量，
            # 所以这里只投消息，落盘交给 _poll_export。
            # 取不到 page_workers 的抓取替身（测试用）当作没退回。
            demoted = getattr(fetcher, "page_workers", None)
            if isinstance(demoted, int) and demoted < page_workers:
                send(("workers_demoted", demoted))

            if merge_export and merged_threads:
                try:
                    if cancelled or stop_event.is_set():
                        raise ExportCancelled
                    merged_path = exporter.save_many(
                        prepare_merge(merged_threads, report_entries, failed),
                        scope,
                        Path(output_dir),
                        include_hashes=include_hashes,
                    )
                except ExportCancelled:
                    cancelled = True
                    queue_log("已取消：合并文件没有生成")
                except Exception as exc:
                    # 单一成品未生成，按原顺序重试全部输入，不能把网址换成数字串号。
                    failed = list(urls)
                    detail = str(exc) if isinstance(exc, XdaoError) else gui.describe_export_failure(exc)
                    queue_log(f"合并失败：{detail}")
                else:
                    succeeded = len(merged_threads)
                    omitted = finish_merged_report(report_entries, exporter, merged_path)
                    if getattr(exporter, "last_skipped", False):
                        incomplete.clear()
                        queue_log(f"跳过已有成品：{merged_path.name}")
                    else:
                        missing_count = sum(len(r.missing_images) for r in report_entries)
                        issues = _issue_label(bool(incomplete), missing_count)
                        action = f"警告：合并文件有{issues}" if issues else "合并完成"
                        if omitted:
                            action = "警告：合并文件不完整，未收录 " + "、".join(omitted)
                            if issues:
                                action += f"，另有{issues}"
                        queue_log(f"{action}：{merged_path.name}")
                if not succeeded:
                    report_entries.clear()
                    incomplete.clear()

            # 有缺页或缺图就落一份清单，放在产物旁边（干净的一次导出不留空文件）。
            report_label = "合并导出报告" if omitted else "缺页/缺图的清单"
            try:
                report_path = write_report(Path(output_dir), report_entries)
            except OSError as exc:
                report_path = None
                queue_log(f"{report_label}没能写入：{exc}")
            if report_path is not None:
                queue_log(f"{report_label}已写入：{report_path.name}")

            # 合并保存跳过、失败或取消时，没有本次写出的缺页文件可补抓。
            done = (succeeded, len(urls), failed, time.time() - started, incomplete, cancelled)
            offer = suggest_login and succeeded == 1 and bool(incomplete) and not cancelled
            images = _image_warning(report_entries, report_path)
            if omitted:
                send(("done", (*done, offer, images, omitted)))
            elif images:
                send(("done", (*done, offer, images)))
            else:
                send(("done", (*done, True) if offer else done))

        def worker() -> None:
            # 这个线程里任何漏出来的异常都会让打包版弹出「Unhandled exception in script」
            # 对话框（见到过一次），所以在这里兜底，转成界面上的一条日志 + 结束事件。
            try:
                worker_body()
            except Exception as exc:  # noqa: BLE001 —— 兜住线程里的一切
                queue_log(f"导出没能开始/继续：{type(exc).__name__}: {exc}")
                send(("done", (0, len(urls), list(urls), 0.0, [], False)))

        gui.threading.Thread(target=worker, daemon=True).start()
        self.root.after(50, self._poll_export)

    def cancel_export(self) -> None:
        """点「取消导出」：举起停止位，等当前这一页/这张图收手。"""
        from .. import gui

        stop = self._export_stop
        if not self._exporting or stop is None:
            return
        stop.set()
        self.start_button.config(state="disabled", text="正在取消…")
        self.progress_var.set("正在取消…")
        gui.App._present_activity(
            self, "正在取消", "等待当前步骤收尾，已导出的文件会保留。", "warn"
        )
        self.log("正在取消：当前这一页或这张图收手就停，已经导出的文件会保留。")

    def _set_export_controls(self, *, running: bool) -> None:
        """导出期间「开始导出」变成「取消导出」，结束后再变回来。"""
        if running:
            self.start_button.configure(
                text="取消导出", command=self.cancel_export, state="normal"
            )
            self.retry_button.configure(state="disabled")
            return
        self.start_button.configure(text="开始导出", command=self.start, state="normal")
        self.retry_button.configure(state="normal" if self._last_failed else "disabled")

    def retry_failed(self) -> None:
        if not self._last_failed:
            messagebox.showinfo("提示", "没有失败项需要重试。")
            return
        urls = list(self._last_failed)
        self.log(f"重试 {len(urls)} 个失败项。")
        self.start(urls)

    def _poll_export(self) -> None:
        from .. import gui

        for _ in range(EVENT_BATCH_SIZE):
            try:
                kind, payload = self._export_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                # 老格式是三元组（没有预计剩余），四元组多一个秒数。
                if len(payload) == 4:
                    done, total, label, eta = payload
                else:
                    done, total, label = payload
                    eta = 0.0
                text = f"{label}（{done}/{total}）"
                if done > 0 and eta > 1:
                    text += f"，约剩 {human_duration(eta)}"
                self.progress_bar.set_value(done, total)
                self.progress_var.set(text)
                if not getattr(self, "_export_stop", None) or not self._export_stop.is_set():
                    gui.App._present_activity(self, "导出中", label, "accent", done, total, eta)
            elif kind == "log":
                try:
                    self.log(payload)
                except Exception:
                    pass
            elif kind == "workers_demoted":
                # 抓取层被限流后退回了串行：记住这个结果，别每次导出都被限流一遍。
                self.settings.page_workers = int(payload)
                self.persist_prefs()
                self.log(
                    f"并行抓页已退回 {payload} 路（这次撞上限流），这个选择已存进设置。"
                )
            elif kind == "done":
                self._finish(*payload)
                return
        if self._exporting:
            self.root.after(50 if self._export_queue.empty() else 1, self._poll_export)

    def _finish(
        self,
        succeeded: int,
        total: int,
        failed: list[str],
        elapsed: float,
        incomplete: list[str] | None = None,
        cancelled: bool = False,
        suggest_login: bool = False,
        images: _ImageWarning | None = None,
        omitted: tuple[str, ...] = (),
    ) -> None:
        from .. import gui

        # 在工作线程写完文件、主线程消费 done 之前，用户仍然可以点取消。
        stop = getattr(self, "_export_stop", None)
        cancelled = cancelled or (stop is not None and stop.is_set())
        self._exporting = False
        self._export_stop = None
        self._last_failed = list(failed)
        # 汇总弹窗里要报"文件在哪"。这个值由 start() 落在实例上，这里再兜一层：
        # 万一哪条路径漏了赋值，也只丢一句话，不能让整个收尾崩掉（曾经的 NameError
        # 就是在这里弹出来的，看到的是「界面出错」而不是导出结果）。
        output_dir = self._resolved_output_dir()
        notes = [line for line in (incomplete or []) if line]
        complete = succeeded - len(notes) - (images.image_only_threads if images else 0)
        self.progress_bar.stop()
        self.progress_bar.set_value(complete, total)
        self._set_export_controls(running=False)
        if notes or images or omitted:
            # 文件已写出，取消或同时有失败项时也要保留缺页、缺图提示。
            issues = "缺页" if notes else "缺图"
            if notes and images:
                issues = "缺页和缺图"
            phase = "已取消" if cancelled else f"有{issues}"
            title = f"导出文件有{issues}" if images else "有串没抓全"
            if omitted:
                title = "合并文件不完整"
                if not cancelled:
                    phase = title
            if cancelled:
                title = "已取消导出"
            counted = f"取消前已处理 {succeeded + len(failed)} / {total} 个串" if cancelled else f"共 {total} 个串"
            summary = f"{counted}，其中 {len(notes)} 个串缺页" if notes else counted
            if images:
                summary += f"，{images.summary}"
            if failed:
                summary += f"，失败 {len(failed)} 个"
                self.log("失败清单：" + "、".join(failed))
            self.progress_var.set(f"{phase}：{summary}，用时 {elapsed:.0f} 秒")
            self.log(f"警告：{summary}，用时 {elapsed:.1f} 秒。")
            if notes:
                self.log(f"有 {len(notes)} 个串没能抓全：")
                for line in notes:
                    self.log(f"    {line}")
            self.refresh_cache_info()
            gui.App._present_activity(
                self, phase, f"{summary}。已保留部分内容，原因见日志。", "warn", complete, total
            )
            lines = notes[:6] + list(images.preview) if images else notes
            details = "\n".join(lines[:5]) + ("\n…" if len(lines) > 5 else "")
            if omitted:
                preview = "、".join(omitted[:5]) + ("…" if len(omitted) > 5 else "")
                details = (f"未收录：{preview}\n" + details).rstrip()
            if images:
                details += f"\n{images.report_hint}"
            retry = "补抓时，请关闭「跳过已有的非空文件」，重新导出对应的串。"
            if omitted:
                retry = "如需完整合并文件，请关闭「跳过已有的非空文件」，重新导出原来的全部串。"
            if failed:
                retry += "\n「重试失败项」只会重跑失败的串。"
            if getattr(self, "_closing", False):
                return
            if suggest_login and not cancelled and succeeded == total == 1 and not failed:
                if messagebox.askyesno(
                    title,
                    f"{summary}。\n\n{details}\n\n部分内容已保存到：\n{output_dir}\n\n"
                    "登录后，请关闭「跳过已有的非空文件」，再点「开始导出」。\n现在打开 X 岛登录窗口吗？",
                    parent=self.root, icon=messagebox.WARNING, default=messagebox.NO,
                ):
                    self.open_login()
            else:
                messagebox.showwarning(
                    title,
                    f"{summary}。\n\n{details}\n\n{retry}\n\n文件在：\n{output_dir}",
                )
            return
        if cancelled:
            self.progress_var.set(f"已取消：完成 {succeeded} / {total} 个串，用时 {elapsed:.0f} 秒")
            gui.App._present_activity(
                self, "已取消", "已导出的文件仍在导出目录。", "warn", succeeded, total
            )
            self.log(f"已取消：完成 {succeeded} / {total} 个串，用时 {elapsed:.1f} 秒。")
            self.log("已导出的文件都还在，剩下的串没有处理。")
            self.refresh_cache_info()
            messagebox.showinfo(
                "已取消导出",
                f"已取消。取消前完成 {succeeded} / {total} 个串。\n\n"
                f"已经导出的文件在：\n{output_dir}\n\n"
                "没导的串下次可以重来。启用缓存时可复用已保存的页。",
            )
            return
        self.progress_var.set(f"完成：成功 {succeeded} / {total} 个串，用时 {elapsed:.0f} 秒")
        self.log(f"全部处理完毕：成功 {succeeded} / {total} 个，用时 {elapsed:.1f} 秒。")
        if failed:
            self.log("失败清单：" + "、".join(failed))
        self.refresh_cache_info()
        if failed:
            gui.App._present_activity(
                self, "有失败项" if succeeded else "导出失败",
                f"{len(failed)} 个串失败。查看日志后可点「重试失败项」。",
                "warn" if succeeded else "danger", succeeded, total,
            )
            messagebox.showwarning(
                "部分失败",
                f"成功 {succeeded} / {total} 个串。\n\n失败 {len(failed)} 个，原因见日志区，"
                f"可点「重试失败项」重跑。\n\n导出目录：\n{output_dir}",
            )
        else:
            gui.App._present_activity(self, "已完成", "可打开导出目录查看成品。", "ok", succeeded, total)
            messagebox.showinfo(
                "完成", f"成功导出 {succeeded} / {total} 个串。\n\n文件在：\n{output_dir}"
            )
