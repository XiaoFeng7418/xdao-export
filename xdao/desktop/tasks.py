"""在后台线程中执行预览、导出和监控。"""

from __future__ import annotations

from pathlib import Path

from .. import cancel, pdf_opts, watcher
from ..cache import CachedThreadFetcher, filter_until_thread_id, parse_thread_id, resolve_cache_dir
from ..client import XdaoClient
from ..export_progress import export_progress
from ..export_report import (
    ReportEntry, finish_merged_report, incomplete_note, prepare_merge, reached_requested_limit,
    take_missing_images, thread_label, write_report,
)
from ..exporters import ExportBatch, ThreadData, create_exporter
from ..exporters._shared import plain_text
from ..exporters.base import NoMatchingPosts
from ..notifications import Notifier
from ..paths import choose_writable_dir, ensure_writable
from ..post_limit import PostLimit, limit_suffix, post_limit_kwargs
from ..settings import AppSettings
from ..sites import get_site_adapter, resolve_thread_ref
from ..sites.base import normalized_page


def make_client(settings: AppSettings) -> XdaoClient:
    client = XdaoClient()
    client.apply_config(settings)
    if settings.userhash:
        client.set_userhash(settings.userhash)
    return client


def _task_client(settings: AppSettings, client: XdaoClient | None) -> XdaoClient:
    """设置变更后，沿用当前窗口登录时的客户端。"""
    if client is None:
        return make_client(settings)
    client.apply_config(settings)
    return client


def preview(settings: AppSettings, entry: str, *, client: XdaoClient | None = None) -> dict:
    """预览只读第一页，不下载附件，也不向界面传递 HTML 或图片地址。"""
    ref = resolve_thread_ref(entry)
    if not ref:
        raise ValueError("无法识别串号。")
    adapter = get_site_adapter(ref.site)
    client = _task_client(settings, client)
    payload = adapter.fetch_page(client, ref.thread_id, 1)
    adapter.raise_for_error(payload, ref.thread_id)
    page = normalized_page(payload)
    selected = PostLimit(**post_limit_kwargs(settings)).select(page.posts)
    thread = ThreadData(page.thread_id, page.title, page.po_hash, selected, ref.site)
    matches = thread.filter_posts(settings.scope, settings.parse_hashes())
    shown = {id(p) for p in matches}
    posts = []
    for floor, post in enumerate(selected, 1):
        if id(post) not in shown:
            continue
        text = plain_text(post.content[:16000])
        posts.append(dict(floor=floor, id=str(post.id), author=post.user_hash[:32], po=thread.is_po_post(post),
                          time=post.now[:32], images=len(post.images) or int(bool(post.img)),
                          text=text[:4000] + ("…" if len(text) > 4000 or len(post.content) > 16000 else "")))
        if len(posts) == 30:
            break
    return dict(site=ref.site, id=str(ref.thread_id), title=plain_text(page.title[:256]),
                pages=page.pages, replies=page.reply_count, matched=len(matches), posts=posts)


def destinations(settings: AppSettings, output: Path, pinned: bool, task) -> tuple[Path, Path]:
    choice = choose_writable_dir(output, allow_fallback=not pinned)
    for note in choice.notes:
        task.log(note, "warn")
    ensure_writable(choice.path)
    cache = settings.resolved_cache_dir(choice.path)
    if settings.use_cache or task.kind != "export":
        cache, warning = resolve_cache_dir(cache)
        if warning:
            task.log(warning, "warn")
    task.update(directory=str(choice.path))
    return choice.path, cache


def in_range(settings: AppSettings, entries: list[str], task) -> list[str]:
    entries, skipped = filter_until_thread_id(entries, parse_thread_id(settings.until_thread_id))
    if skipped:
        task.log(f"按截止串号跳过 {len(skipped)} 个串。", "warn")
    if not entries:
        raise ValueError("截止范围内没有可导出的串。")
    return entries


def _page_warning(last: int, missing: list[int] | None, limit: int) -> str:
    """缺页时按实际保存的页码提示，设置的页数上限可能更大。"""
    from ..cache import SAFETY_MAX_PAGES

    if missing:
        first = min(missing)
        warning = f"已保存的文件不完整，缺第 {first} 页"
        if first > last:
            warning += f"，只保存到第 {last} 页"
        return warning
    if limit and last == limit:
        reason = "已达到设置的页数上限"
    elif not limit and last == SAFETY_MAX_PAGES:
        reason = "已达到默认安全上限"
    else:
        reason = "未导出全部内容"
    return f"{reason}，已保存到第 {last} 页"


def export(settings: AppSettings, entries: list[str], output: Path, pinned: bool, task) -> None:
    batch = ExportBatch.for_entries(entries, getattr(task, "batch", None))
    entries = in_range(settings, entries, task)
    if not settings.userhash and any(resolve_thread_ref(e).site == "xdao" for e in entries):
        task.log("未登录时，X 岛长串的后续页面可能受限。如遇重复或缺页，请在程序内登录后重试。", "warn")
    output, cache = destinations(settings, output, pinned, task)
    client = _task_client(settings, getattr(task, "client", None))
    client.image_cache_dir = cache / "images" if settings.use_cache else None
    total = len(entries)

    def show_progress(done: int, pages: int, stage: str) -> None:
        percent, detail = export_progress(index, total, done, pages, stage)
        if total > 1 and stage != "merge":
            detail = f"{index}/{total} 串 · {detail}"
        task.update(progress=percent, message=detail)

    fetcher = CachedThreadFetcher(client, cache_dir=cache, progress=task.log, use_cache=settings.use_cache,
                                 page_workers=settings.page_workers, stop=task.stop, page_progress=show_progress)
    exporter = create_exporter(
        settings.format_key, client, progress=task.log, filename_template=settings.filename_template or None,
        image_mode=settings.image_mode, browser_path=settings.pdf_browser or None,
        pdf_options=pdf_opts.from_settings(settings), font_size=settings.export_font_size,
        stop=task.stop, skip_existing=settings.skip_existing,
        batch=batch,
    )
    task.batch = batch
    merge = settings.merge_export and getattr(exporter, "supports_merge", False)
    if settings.merge_export and not merge:
        task.log("此格式不支持合并，每个串将单独保存。", "warn")
    hashes = settings.parse_hashes()
    reports: list[ReportEntry] = []
    pending: list[ThreadData] = []
    failed: list[str] = []
    omitted: tuple[str, ...] = ()
    reused = 0
    html_saved = html_skipped = 0
    page_warning = ""
    filter_warning = ""
    limited = False
    limit_note = ""
    suggest_login = False

    def record_output(path: Path, incomplete: bool, *, merged: bool = False) -> bool:
        """跳过的内容按串计，PDF 改存或跳过的 HTML 按实际文件计。"""
        nonlocal reused, html_saved, html_skipped
        fallback = bool(getattr(exporter, "fallback_note", ""))
        if getattr(exporter, "last_skipped", False):
            reused += len(pending) if merged else 1
            if fallback:
                html_skipped += 1
                task.log(f"PDF 渲染失败，跳过已有 HTML · {path.name}", "warn")
            return False
        if fallback:
            html_saved += 1
            task.log(f"PDF 渲染失败，改存 HTML · {path.name}", "warn")
        if incomplete:
            label = "合并文件不完整" if merged else "已保存不完整文件"
            task.log(f"{label} · {path.name}", "warn")
        elif not fallback:
            label = "合并完成" if merged else "已保存"
            task.log(f"{label} · {path.name}", "ok")
        return True

    task.log(f"导出 {total} 个串 · {settings.format_key.upper()} · {output}")
    try:
        for index, entry in enumerate(entries, 1):
            cancel.check(task.stop)
            task.update(done=index - 1, total=total, progress=None, message=f"正在处理第 {index} / {total} 个串")
            try:
                result = fetcher.fetch(entry, max_pages=settings.max_pages, **post_limit_kwargs(settings))
                meta = result.meta
                missing = getattr(result, "failed_pages", None)
                limited = reached_requested_limit(result, settings.max_pages)
                limit_note = getattr(result, "limit_note", "")
                note = "" if limited else incomplete_note(result)
                thread = ThreadData(meta.thread_id, meta.title, meta.po_hash, list(result.posts), meta.site,
                                    has_failed_pages=bool(note), limit_suffix=limit_suffix(settings))
                report = ReportEntry.for_thread(
                    thread, settings.scope, hashes, label=thread_label(thread.thread_id, thread.site), note=note,
                )
                task.log(f"[{index}/{total}] No.{thread.thread_id} · {report.post_summary} · {result.reason}")
                if limit_note:
                    task.log(limit_note)
                if limited:
                    task.log(f"已按设置读取前 {settings.max_pages} 页。")
                elif note:
                    if total == 1:
                        page_warning = _page_warning(meta.pages, missing, settings.max_pages)
                        suggest_login = bool(missing and getattr(result, "suggest_login", False))
                    task.log(note, "warn")
                elif result.retry_note:
                    task.log(result.retry_note)
                if result.cache_warning:
                    task.log(result.cache_warning, "warn")
                cancel.check(task.stop)
                if merge:
                    pending.append(thread)
                else:
                    show_progress(0, 0, "save")
                    path = exporter.save(thread, settings.scope, output, include_hashes=hashes)
                    report.output = path.name
                    report.missing_images = take_missing_images(exporter)
                    if not record_output(path, report.has_problem):
                        continue
                reports.append(report)
            except cancel.ExportCancelled:
                raise
            except Exception as exc:
                failed.append(entry)
                if isinstance(exc, NoMatchingPosts):
                    filter_warning = str(exc)
                take_missing_images(exporter)
                task.log(f"第 {index} 项失败 · {thread_label(entry)} · {exc}", "error")
        if pending:
            cancel.check(task.stop)
            show_progress(0, 0, "merge")
            try:
                path = exporter.save_many(
                    prepare_merge(pending, reports, failed), settings.scope, output, include_hashes=hashes,
                )
            except NoMatchingPosts as exc:
                # 合并文件未写入，所有待合并的串也计入失败。
                failed = entries
                filter_warning = str(exc)
            else:
                omitted = finish_merged_report(reports, exporter, path)
                record_output(path, any(item.has_problem for item in reports), merged=True)
    finally:
        # 取消任务或报告写入失败时仍要提示缺页和缺图，只统计已写入的文件。
        affected = [item for item in reports if item.output and item.has_problem]
        partial = sum(not item.merged_file for item in affected)
        merged_images = any(item.merged_file and item.missing_images for item in affected)
        summary = ""
        if affected:
            if total == 1:
                summary = page_warning or "已保存的文件不完整"
                if any(item.missing_images for item in affected):
                    summary += "，部分图片未下载"
            elif merged_images or omitted:
                summary = "合并文件不完整"
                if omitted:
                    summary += "，未收录 " + "、".join(omitted[:3]) + ("等" if len(omitted) > 3 else "")
                if merged_images:
                    summary += "，部分图片未下载"
                if partial:
                    summary += f"，{partial} 个串未导出全部页面"
            else:
                summary = f"已保存的内容中有 {partial} 个串不完整"
        fallback_notes = []
        if html_saved:
            fallback_notes.append(f"改存 HTML {html_saved} 份")
        if html_skipped:
            fallback_notes.append(f"跳过已有 HTML {html_skipped} 份")
        fallback_note = "PDF 渲染失败，" + "，".join(fallback_notes) if fallback_notes else ""
        # 在写报告前保留结果，后续取消或异常时仍可看到已写出的文件和失败项。
        errors = len(failed)
        warning = bool(affected or errors or fallback_note)
        if warning:
            notes = (summary, f"失败 {errors} 个" if errors else "", fallback_note, filter_warning)
            task.update(incomplete=bool(affected), warning=True, message="，".join(filter(None, notes)),
                        suggest_login=bool(affected) and suggest_login)
        if fetcher.page_workers < settings.page_workers:
            task.update(workers=fetcher.page_workers)
        if affected:
            try:
                report_path = write_report(output, affected)
            except Exception as exc:
                task.log(f"报告写入失败，首个不完整文件：{affected[0].output} · {exc}", "warn")
            else:
                if report_path:
                    if batch is not None:
                        batch.reserve_report(report_path)
                    label = "合并导出报告" if omitted else "缺页或缺图清单"
                    task.log(f"{label} · {report_path.name}", "warn")
    if not warning and 0 < reused == total:
        summary = f"全部跳过，{reused} 个串的同名文件未更新。要重导，请先备份，再到「高级选项」取消「跳过已有」。"
        task.update(done=total, progress=None, message=summary, incomplete=False, failed=False, warning=False)
        task.log(summary)
        return
    incomplete = bool(affected)
    if total == 1 and incomplete:
        # 下载图片时可能超出日志条数上限，结束时再次显示缺页提示。
        if reports[0].note:
            task.log(reports[0].note, "warn")
    elif total == 1 and limited and not (errors or reused):
        summary = f"已按设置的页数上限导出到第 {settings.max_pages} 页"
    elif total == 1 and limit_note and not (errors or reused):
        summary = limit_note
    elif merged_images or omitted:
        summary += f"，失败 {errors} 个"
    elif filter_warning and errors == total:
        summary = f"失败 {errors} 个"
    else:
        summary = f"成功 {total - errors - reused - partial} 个串，失败 {errors} 个"
        if partial:
            summary += f"，不完整 {partial} 个"
    if reused:
        summary += f"，跳过已有成品 {reused} 个串"
    if fallback_note:
        summary = f"{summary.rstrip('。')}。{fallback_note}"
    if filter_warning:
        summary += f"。{filter_warning}"
    task.update(done=total, progress=None, message=summary, incomplete=incomplete, failed=errors == total, warning=warning)
    task.log(summary, "error" if errors else "warn" if warning else "ok")


def monitor(settings: AppSettings, targets, output: Path, pinned: bool, task) -> None:
    output, cache = destinations(settings, output, pinned, task)
    client = _task_client(settings, getattr(task, "client", None))
    client.image_cache_dir = cache / "images" if settings.use_cache else None
    options = dict(cache_dir=cache, use_cache=settings.use_cache, verify_cached=settings.verify_cached,
                   browser_path=settings.pdf_browser or None, pdf_options=pdf_opts.from_settings(settings),
                   font_size=settings.export_font_size, page_workers=settings.page_workers)
    notifier = Notifier(min_interval=settings.notify_interval) if settings.notify else None
    if notifier and not notifier.available():
        task.log("桌面通知不可用，请在任务日志中查看更新。", "warn")

    def on_result(result):
        level = "error" if result.error else "warn" if result.image_note else "ok"
        task.log(f"{result.target.rule_label} · {result.error or result.target.state}", level)

    if task.kind == "watch":
        task.update(message=f"监控 {len(targets)} 个串 · 每 {settings.watch_interval:g} 秒检查")
        watcher.watch_forever(client, targets, output, settings.watch_interval, stop_event=task.stop,
                              on_result=on_result, notifier=notifier, **options)
        return

    total = len(targets)
    checked = errors = missing_images = 0
    try:
        for i, target in enumerate(targets):
            cancel.check(task.stop)
            task.update(done=i, total=total, message=f"正在检查 {i + 1} / {total}")
            result = watcher.check_once(client, target, output, progress=task.log, stop_event=task.stop, **options)
            checked += 1
            errors += int(not result.ok)
            missing_images += int(bool(result.image_note))
            on_result(result)
            watcher.notify_result(notifier, result)
    finally:
        # 取消后仍显示已检查条目的问题，未检查的条目不计入失败。
        if checked:
            summary = f"已检查 {checked} 个串，失败 {errors} 个"
            if missing_images:
                summary += f"，{missing_images} 个串缺图"
            task.update(done=checked, message=summary, failed=errors == total, warning=bool(errors or missing_images))
