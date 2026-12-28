"""导出队列、取消和完成通知。"""

from __future__ import annotations

import queue
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tkinter import messagebox

from .. import pdf_opts
from ..cache import filter_until_thread_id
from ..cancel import ExportCancelled
from ..client import XdaoError
from ..export_progress import export_progress
from ..export_report import (
    ReportEntry, finish_merged_report, incomplete_note, prepare_merge, reached_requested_limit,
    take_missing_images, thread_label, write_report,
)
from ..exporters import ExportBatch, ThreadData
from ..exporters.base import NoMatchingPosts
from ..human import duration as human_duration
from ..paths import OutputDirNotWritable
from ..post_limit import limit_suffix, post_limit_kwargs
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


class _RetryPlan:
    """按上次失败清单的行号移除已保存或已跳过的项，保留重复输入的次序。"""

    def __init__(self, urls: list[str], skipped: list[str]) -> None:
        self.pending = dict(enumerate(urls))
        self.excluded = len(skipped)
        # 截止号只取决于串号，同一网址的所有行必然同时入选或排除。
        excluded = set(skipped)
        self._rows = [row for row, url in self.pending.items() if url not in excluded]

    def saved(self, index: int) -> None:
        del self.pending[self._rows[index - 1]]


class ExportController:
    """导出队列、取消和完成通知。"""

    def _collect_urls(self) -> list[str]:
        return [
            line.strip()
            for line in self.urls_text.get("1.0", "end").splitlines()
            if line.strip()
        ]

    def prepare_export_dir(self) -> str | None:
        """确定本次导出目录。未选择目录或无法创建时返回 None。"""
        from .. import gui

        output_dir = self.output_var.get().strip()
        if not output_dir:
            messagebox.showwarning("提示", "请选择导出目录。")
            return None

        # 创建目录失败时停止。可写性探测失败时仍可尝试实际导出。
        try:
            gui.ensure_writable(output_dir)
        except OutputDirNotWritable as exc:
            messagebox.showerror("导出目录不可用", str(exc))
            return None

        # 显式指定的目录不可写时只提示，不自动切换。
        allow_fallback = not self._dir_pinned
        choice = gui.choose_writable_dir(output_dir, kind="导出", allow_fallback=allow_fallback)
        output_dir = str(choice.path)
        if choice.fallback:
            # 可写性探测不会保留临时创建的目录。
            try:
                Path(output_dir).mkdir(parents=True, exist_ok=True)
            except OSError:  # pragma: no cover - 探测后目录状态可能变化
                pass
            # 界面显示实际路径，保留原有目录设置。
            self.output_var.set(output_dir)
        for note in choice.notes:
            self.log(note)
        if choice.notes and choice.fallback:
            messagebox.showwarning(
                "已自动切换导出目录",
                "\n\n".join(choice.notes)
                + f"\n\n本次导出目录：\n{output_dir}\n\n"
                "如需更改，请选择有写入权限的目录。",
            )
        return output_dir

    def start(self, urls: list[str] | None = None, *, retry: bool = False) -> None:
        # 导出和监控共用缓存及导出目录，不能同时运行。
        from .. import gui

        if self._refuse_when_busy("开始导出"):
            return
        urls = urls if urls is not None else self._collect_urls()
        if not urls:
            messagebox.showwarning("提示", "请至少输入一个串网址或串号。")
            return

        # 计数、进度和导出使用同一份筛选结果。
        limits = gui.App.validate_export_range(self)
        if limits is None:
            return
        max_pages, until_thread_id = limits
        kept, skipped = filter_until_thread_id(urls, until_thread_id)
        if not kept:
            messagebox.showwarning(
                "没有要导出的串",
                "所有串号均大于截止串号。\n\n"
                "只导出小于或等于截止串号的串。请调大或清空「截止串号」后重试。",
            )
            return
        retry_plan = _RetryPlan(urls, skipped) if retry else None
        previous = getattr(self, "_export_batch", None)
        batch = previous if retry and previous is not None else ExportBatch.for_entries(urls, previous)
        urls = kept

        # 仅在本次实际导出的清单含 X 岛串时询问登录。
        if not self.settings.userhash and not getattr(self, "_temporary_login", False) and any(
            (ref := resolve_thread_ref(url)) is not None and ref.site == "xdao" for url in urls
        ):
            if messagebox.askyesno(
                "还没登录",
                "未登录也能导出 X 岛公开串，但长串的后续页面可能受限。\n\n"
                "现在登录吗？选「否」将继续导出。",
            ):
                self.open_login()
                return
            self.log("未登录，X 岛长串的后续页面可能受限。")

        output_dir = self.prepare_export_dir()
        if output_dir is None:
            return

        self.persist_prefs()
        self.apply_settings_to_client()

        # Tk 控件和可变设置只在主线程读取，日志与后台任务共用本次选择。
        scope = self.scope_var.get()
        post_limits = post_limit_kwargs(self.settings)
        suffix = limit_suffix(self.settings)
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
        # 命中缓存时一轮轮询可能读完数千页。进度只保留最新值，不挤占日志和完成通知。
        latest = self._export_progress = deque(maxlen=1)

        self._exporting = True
        # 抓取器与导出器共用取消信号。
        stop_event = gui.threading.Event()
        self._export_stop = stop_event
        self._set_export_controls(running=True)
        self.progress_bar.start(12)
        self.progress_var.set("开始导出…")
        gui.App._present_activity(self, "准备中", "正在准备抓取与导出", "accent")

        def queue_log(message: str) -> None:
            send(("log", message))

        def worker_body() -> None:
            def page_progress(done: int, total: int, stage: str) -> None:
                percent, detail = export_progress(index, len(urls), done, total, stage)
                if stage != "merge":
                    detail = f"{detail} · {label}"
                latest.append((done_before, len(urls), detail, eta, percent))

            merge_export = merge_requested
            fetcher = gui.CachedThreadFetcher(
                client,
                cache_dir=cache_dir,
                progress=queue_log,
                page_progress=page_progress,
                use_cache=use_cache,
                stop=stop_event,
                page_workers=page_workers,
            )
            # 抓取器在后台探测可写目录，图片与页面使用同一个实际缓存位置。
            actual_cache_dir = getattr(fetcher, "cache_dir", cache_dir)
            client.image_cache_dir = actual_cache_dir / "images" if use_cache else None
            if use_cache:
                send(("cache_location", (cache_dir, actual_cache_dir)))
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
                batch=batch,
            )
            if merge_export and not getattr(exporter, "supports_merge", False):
                queue_log(f"{format_key.upper()} 不支持合并导出，将分别保存。")
                merge_export = False
            elif merge_export:
                queue_log("合并导出：所有串将保存到同一文件。")
            merged_threads: list[ThreadData] = []
            merged_rows: list[int] = []

            # 跳过的串计入处理进度，汇总时与本次写出的串分列。
            succeeded = 0
            reused = 0
            failed: list[str] = []
            filter_error = ""
            # 已保存但缺页的串需在导出结果中单独列出。
            incomplete: list[str] = []
            suggest_login = False
            # 导出结束时将缺页、缺图明细写入报告。
            report_entries: list[ReportEntry] = []
            omitted: tuple[str, ...] = ()
            cancelled = False
            started = time.time()
            for index, url in enumerate(urls, start=1):
                if stop_event.is_set():
                    cancelled = True
                    break
                # 依据已处理串的平均耗时估算剩余时间。首次估算前以 0 隐藏提示。
                done_before = index - 1
                eta = 0.0
                if done_before > 0:
                    spent = time.time() - started
                    eta = spent / done_before * (len(urls) - done_before)
                label = thread_label(url)
                if len(urls) > 1:
                    label = f"[{index}/{len(urls)}] {label}"
                percent, _ = export_progress(index, len(urls), 0, 1, "fetch")
                latest.append((done_before, len(urls), label, eta, percent))
                try:
                    result = fetcher.fetch(url, max_pages=max_pages, **post_limits)
                    limited = reached_requested_limit(result, max_pages)
                    missing = "" if limited else incomplete_note(result)
                    thread = ThreadData(
                        thread_id=result.meta.thread_id,
                        title=result.meta.title,
                        po_hash=result.meta.po_hash,
                        posts=list(result.posts),
                        site=getattr(result.meta, "site", "xdao"),
                        has_failed_pages=bool(missing),
                        limit_suffix=suffix,
                    )
                    report = ReportEntry.for_thread(
                        thread, scope, include_hashes, label=thread_label(thread.thread_id, thread.site), note=missing,
                    )
                    queue_log(f"[{index}/{len(urls)}] No.{thread.thread_id} · {report.post_summary} · {result.reason}")
                    if getattr(result, "limit_note", ""):
                        queue_log(f"[{index}/{len(urls)}] {result.limit_note}")
                    if limited:
                        queue_log(f"[{index}/{len(urls)}] 已按设置抓取前 {max_pages} 页。")
                    elif missing:
                        queue_log(f"[{index}/{len(urls)}] 注意：{missing}")
                    elif getattr(result, "retry_note", ""):
                        queue_log(f"[{index}/{len(urls)}] {result.retry_note}")
                    if getattr(result, "cache_warning", ""):
                        # 缓存写入失败会影响断点续传。
                        queue_log(f"[{index}/{len(urls)}] 提示：{result.cache_warning}")
                    if merge_export:
                        merged_threads.append(thread)
                        if retry_plan:
                            merged_rows.append(index)
                        queue_log(f"[{index}/{len(urls)}] 已加入合并队列")
                    else:
                        page_progress(0, 0, "save")
                        path = exporter.save(
                            thread, scope, Path(output_dir), include_hashes=include_hashes
                        )
                        succeeded += 1
                        if retry_plan:
                            retry_plan.saved(index)
                        if getattr(exporter, "last_skipped", False):
                            reused += 1
                            queue_log(f"[{index}/{len(urls)}] 跳过已有文件：{path.name}")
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
                    # 取消时保留已导出的文件，不计为失败。
                    cancelled = True
                    queue_log(f"[{index}/{len(urls)}] 已取消，当前串未完成导出")
                    break
                except Exception as exc:
                    failed.append(url)
                    take_missing_images(exporter)
                    detail = str(exc) if isinstance(exc, XdaoError) else gui.describe_export_failure(exc)
                    if isinstance(exc, NoMatchingPosts):
                        filter_error = detail
                    queue_log(f"[{index}/{len(urls)}] 失败：{detail}")

            # 由主线程保存限流后调整的并发数，避免后台线程访问 Tk。
            demoted = getattr(fetcher, "page_workers", None)
            if isinstance(demoted, int) and demoted < page_workers:
                send(("workers_demoted", demoted))

            if merge_export and merged_threads:
                try:
                    if cancelled or stop_event.is_set():
                        raise ExportCancelled
                    page_progress(0, 0, "merge")
                    merged_path = exporter.save_many(
                        prepare_merge(merged_threads, report_entries, failed),
                        scope,
                        Path(output_dir),
                        include_hashes=include_hashes,
                    )
                except ExportCancelled:
                    cancelled = True
                    queue_log("已取消，未生成合并文件")
                except Exception as exc:
                    # 未生成合并文件，按原顺序重试全部输入，不能把网址换成数字串号。
                    failed = list(urls)
                    detail = str(exc) if isinstance(exc, XdaoError) else gui.describe_export_failure(exc)
                    if isinstance(exc, NoMatchingPosts):
                        filter_error = detail
                    queue_log(f"合并失败：{detail}")
                else:
                    succeeded = len(merged_threads)
                    if retry_plan:
                        for row in merged_rows:
                            retry_plan.saved(row)
                    omitted = finish_merged_report(report_entries, exporter, merged_path)
                    if getattr(exporter, "last_skipped", False):
                        reused = len(merged_threads)
                        incomplete.clear()
                        queue_log(f"跳过已有文件：{merged_path.name}")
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

            # 仅在存在缺页、缺图或遗漏串时生成报告。
            report_label = "合并导出报告" if omitted else "缺页/缺图的清单"
            try:
                report_path = write_report(Path(output_dir), report_entries)
            except Exception as exc:
                # 成品已写入，报告异常不影响成功数和重试清单。
                report_path = None
                queue_log(f"{report_label}写入失败：{exc}")
            if report_path is not None:
                if batch is not None:
                    batch.reserve_report(report_path)
                queue_log(f"{report_label}已写入：{report_path.name}")

            # 合并保存跳过、失败或取消时，没有本次写出的缺页文件可补抓。
            done = (succeeded, len(urls), failed, time.time() - started, incomplete, cancelled)
            offer = suggest_login and succeeded == 1 and bool(incomplete) and not cancelled
            images = _image_warning(report_entries, report_path)
            if retry_plan:
                send(("done", (*done, offer, images, omitted, reused, filter_error, retry_plan)))
            elif filter_error:
                send(("done", (*done, offer, images, omitted, reused, filter_error)))
            elif omitted or reused:
                send(("done", (*done, offer, images, omitted, reused)))
            elif images:
                send(("done", (*done, offer, images)))
            else:
                send(("done", (*done, True) if offer else done))

        def worker() -> None:
            # 未处理的异常也需通知主线程结束导出。
            try:
                worker_body()
            except Exception as exc:  # noqa: BLE001
                queue_log(f"导出失败：{type(exc).__name__}: {exc}")
                done = (0, len(urls), list(urls), 0.0, [], False)
                if retry_plan:
                    done += (False, None, (), 0, "", retry_plan)
                send(("done", done))

        try:
            gui.threading.Thread(target=worker, daemon=True).start()
        except RuntimeError as exc:
            self._exporting = False
            self._export_stop = None
            self._set_export_controls(running=False)
            self.progress_bar.set_value(0, len(urls))
            message = f"导出启动失败：{exc}"
            self.progress_var.set(message)
            gui.App._present_activity(self, "启动失败", message, "danger")
            self.log(message)
            messagebox.showerror("导出启动失败", f"{exc}\n\n请稍后重试。", parent=self.root)
            return
        # 新任务启动成功后才替换上批重试所需的文件名记录。
        self._export_batch = batch
        self._output_dir = output_dir
        authors = "仅 PO 发言" if scope == "po" else "所有人发言"
        if include_hashes:
            authors = f"只导出指定的 {len(include_hashes)} 位作者的发言"
        if retry_plan:
            self.log(f"重试 {len(urls)} 个失败项。")
        self.log(
            f"开始导出：{len(urls)} 个串，格式 {format_key}，{authors}，"
            f"缓存 {'启用' if use_cache else '关闭'}。"
        )
        self.log(f"导出目录：{output_dir}")
        self.log(gui._describe_export_range(max_pages, until_thread_id, skipped))
        if post_limits:
            self.log(f"每串按原楼层顺序截取{suffix}，包含目标楼层，再筛选作者。")
        if format_key in ("html", "pdf", "epub"):
            self.log(f"正文字号：{font_size} CSS 像素。")
        if skip_existing:
            self.log("已开启「跳过已有的非空文件」。同名空文件仍会重新导出。")
        self._log_image_mode_note()
        if format_key == "pdf":
            if pdf_options.needs_cdp:
                self.log(f"PDF 设置：{pdf_options.describe()}")

        self.root.after(50, self._poll_export)

    def cancel_export(self) -> None:
        """请求取消导出，等待当前页面或图片处理完毕。"""
        from .. import gui

        stop = self._export_stop
        if not self._exporting or stop is None:
            return
        stop.set()
        self.start_button.config(state="disabled", text="正在取消…")
        self.progress_var.set("正在取消…")
        gui.App._present_activity(
            self, "正在取消", "正在完成当前步骤，已导出的文件将保留。", "warn"
        )
        self.log("正在取消。当前页面或图片处理完毕后停止，已经导出的文件会保留。")

    def _set_export_controls(self, *, running: bool) -> None:
        """根据导出状态切换按钮文字和操作。"""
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
        self.start(urls, retry=True)

    def _poll_export(self) -> None:
        from .. import gui

        latest = getattr(self, "_export_progress", None)
        for _ in range(EVENT_BATCH_SIZE):
            if latest:
                kind, payload = "progress", latest.pop()
                latest = None
            else:
                try:
                    kind, payload = self._export_queue.get_nowait()
                except queue.Empty:
                    break
            if kind == "progress":
                stop = getattr(self, "_export_stop", None)
                if stop is not None and stop.is_set():
                    continue
                done, total, label = payload[:3]
                eta = payload[3] if len(payload) >= 4 else 0.0
                percent = payload[4] if len(payload) >= 5 else None
                text = f"{label}（{done}/{total}）" if percent is None else label
                if done > 0 and eta > 1:
                    text += f"，约剩 {human_duration(eta)}"
                if percent is not None:
                    self.progress_bar.set_value(percent, 100)
                else:
                    self.progress_bar.set_value(done, total)
                self.progress_var.set(text)
                gui.App._present_activity(self, "导出中", label, "accent", done, total, eta, percent=percent)
            elif kind == "log":
                try:
                    self.log(payload)
                except Exception:
                    pass
            elif kind == "cache_location":
                self._used_cache_location = payload
            elif kind == "workers_demoted":
                # 沿用限流后调整的并发数。
                self.settings.page_workers = int(payload)
                self.persist_prefs()
                self.log(f"站点限流，已将「同时抓页数」调为 {payload}。")
            elif kind == "done":
                self._export_progress = None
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
        reused: int = 0,
        filter_error: str = "",
        retry_plan: _RetryPlan | None = None,
    ) -> None:
        from .. import gui

        # 在工作线程写完文件、主线程消费 done 之前，用户仍然可以点取消。
        stop = getattr(self, "_export_stop", None)
        cancelled = cancelled or (stop is not None and stop.is_set())
        self._exporting = False
        self._export_stop = None
        self._last_failed = list(retry_plan.pending.values()) if retry_plan else list(failed)
        output_dir = self._resolved_output_dir()
        notes = [line for line in (incomplete or []) if line]
        complete = succeeded - len(notes) - (images.image_only_threads if images else 0)
        self.progress_bar.stop()
        self.progress_bar.set_value(complete, total)
        self._set_export_controls(running=False)
        skipped_text = f"跳过已有成品 {reused} 个串"
        filter_retry = f"{filter_error}调整后点击「重试失败项」。" if filter_error else ""
        if filter_error and len(failed) > 1:
            filter_retry += "各串详情见日志。"
        if failed:
            self.log("失败清单：" + "、".join(failed))
        pending_suffix = pending_hint = ""
        if retry_plan and len(self._last_failed) > len(failed):
            pending_suffix = f"，仍有 {len(self._last_failed)} 项待重试"
            if retry_plan.excluded:
                pending_hint = f"有 {retry_plan.excluded} 项超出截止串号。请调大或清空「截止串号」。"
            pending_hint += "点「重试失败项」继续。点「开始导出」会新建一批。"
            self.log(f"提示：{pending_hint}")
        if notes or images or omitted:
            # 文件已写出，取消或同时有失败项时也要保留缺页、缺图提示。
            issues = "缺页" if notes else "缺图"
            if notes and images:
                issues = "缺页和缺图"
            phase = "已取消" if cancelled else f"有{issues}"
            title = f"导出文件有{issues}" if images else "部分页面未能导出"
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
            if reused:
                summary += f"，{skipped_text}"
            if failed:
                summary += f"，失败 {len(failed)} 个"
            summary += pending_suffix
            self.progress_var.set(f"{phase}：{summary}，用时 {elapsed:.0f} 秒")
            self.log(f"警告：{summary}，用时 {elapsed:.1f} 秒。")
            if notes:
                self.log(f"{len(notes)} 个串缺页：")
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
            skip_hint = "先在「设置 → 导出」中关闭「跳过已有的非空文件」，" if self.settings.skip_existing else ""
            retry = f"请{skip_hint}重新导出对应的串。"
            if omitted:
                retry = f"如需完整合并文件，请{skip_hint}重新导出原来的全部串。"
            if filter_retry:
                retry += f"\n{filter_retry}"
            elif failed and not pending_hint:
                retry += "\n「重试失败项」仅重新导出失败的串。"
            if pending_hint:
                retry += f"\n{pending_hint}重试不会补齐已写出的文件。"
            if getattr(self, "_closing", False):
                return
            if suggest_login and not cancelled and succeeded == total == 1 and not failed:
                if messagebox.askyesno(
                    title,
                    f"{summary}。\n\n{details}\n\n部分内容已保存到：\n{output_dir}\n\n"
                    f"登录后，请{skip_hint}点击「开始导出」。\n现在打开 X 岛登录窗口吗？",
                    parent=self.root, icon=messagebox.WARNING, default=messagebox.NO,
                ):
                    self.open_login()
            else:
                messagebox.showwarning(
                    title,
                    f"{summary}。\n\n{details}\n\n{retry}\n\n导出目录：\n{output_dir}",
                )
            return
        breakdown = ""
        if reused:
            breakdown = f"新导出 {succeeded - reused} 个串，{skipped_text}"
            if failed:
                breakdown += f"，失败 {len(failed)} 个"
        elif failed:
            breakdown = f"失败 {len(failed)} 个"
            if succeeded or cancelled:
                breakdown = f"成功 {succeeded} / {total} 个串，{breakdown}"
        if cancelled:
            summary = (f"已处理 {succeeded + len(failed)} / {total} 个串，{breakdown}" if reused
                       else breakdown or f"完成 {succeeded} / {total} 个串")
            summary += pending_suffix
            self.progress_var.set(f"已取消：{summary}，用时 {elapsed:.0f} 秒")
            gui.App._present_activity(self, "已取消", summary, "warn", succeeded, total)
            self.log(f"已取消：{summary}，用时 {elapsed:.1f} 秒。")
            if succeeded > reused:
                self.log("已保留导出的文件。")
            self.refresh_cache_info()
            location = "已经导出的文件保存在" if succeeded > reused else "导出目录"
            retry = filter_retry or ("点击「重试失败项」可重试失败的串。" if failed and not pending_hint else "")
            hint = pending_hint or "可重新导出未完成的串。启用缓存后可复用已保存的页面。"
            if retry:
                hint = f"{retry}\n{hint}"
            messagebox.showinfo(
                "已取消导出",
                f"取消前{summary}。\n\n{hint}\n\n{location}：\n{output_dir}",
            )
            return
        all_skipped = not failed and 0 < reused == succeeded == total
        phase = "全部跳过" if all_skipped else "完成"
        if failed:
            phase = "有失败项" if succeeded else "导出失败"
        elif pending_hint:
            phase = "还有待重试项"
        summary = (breakdown or f"成功 {succeeded} / {total} 个串") + pending_suffix
        self.progress_var.set(f"{phase}：{summary}，用时 {elapsed:.0f} 秒")
        log_title = "全部处理完毕" if phase == "完成" else phase
        self.log(f"{log_title}：{summary}，用时 {elapsed:.1f} 秒。")
        self.refresh_cache_info()
        if failed:
            retry = filter_retry or ("请查看日志了解失败原因。" if pending_hint else "请查看日志了解原因，再点击「重试失败项」。")
            if pending_hint:
                retry += f"\n{pending_hint}"
            gui.App._present_activity(
                self, phase, f"{summary}。{filter_error}" if filter_error else summary,
                "warn" if succeeded else "danger", succeeded, total,
            )
            messagebox.showwarning(
                "部分失败" if succeeded else "导出失败",
                f"{summary}。\n\n{retry}\n\n导出目录：\n{output_dir}",
            )
        elif pending_hint:
            gui.App._present_activity(self, phase, summary, "warn", succeeded, total)
            messagebox.showinfo(phase, f"{summary}。\n\n{pending_hint}\n\n导出目录：\n{output_dir}")
        elif all_skipped:
            detail = f"{breakdown}。同名文件未更新。"
            gui.App._present_activity(self, phase, detail, "warn", succeeded, total)
            messagebox.showinfo(
                phase,
                f"{detail}\n\n要重新导出，请先备份原文件，再到「设置 → 导出」关闭「跳过已有的非空文件」，"
                f"保存后点击「开始导出」。\n\n导出目录：\n{output_dir}",
            )
        else:
            gui.App._present_activity(self, "已完成", breakdown or "可在导出目录查看文件。", "ok", succeeded, total)
            detail = breakdown or f"成功导出 {succeeded} / {total} 个串"
            messagebox.showinfo(
                "完成", f"{detail}。\n\n导出目录：\n{output_dir}"
            )
