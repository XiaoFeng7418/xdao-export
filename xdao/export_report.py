"""将缺页、缺图和合并时未收录的串写入导出目录，供核对和补抓。"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .exporters import ThreadData

REPORT_PREFIX = "导出报告"
#: 每个条目最多列出的图片地址数，超出时仍显示缺图总数。
MAX_IMAGES = 20


def reached_requested_limit(result: object, max_pages: int) -> bool:
    """确认已抓完用户指定的范围。达到安全上限或提前中断仍需提示。"""
    return (
        max_pages > 0
        and bool(getattr(result, "truncated", False))
        and not getattr(result, "failed_pages", None)
        and getattr(getattr(result, "meta", None), "pages", None) == max_pages
    )


def incomplete_note(result: object) -> str:
    """排除已补抓成功的页面。缺少 truncated 字段时沿用原有说明。"""
    missing = getattr(result, "failed_pages", None)
    truncated = getattr(result, "truncated", None)
    if truncated is False and not missing:
        return ""
    note = getattr(result, "retry_note", "") or ""
    if note:
        return note
    if missing:
        return f"第 {min(missing)} 页未抓取成功。"
    return "未抓取全部页面。" if truncated else ""


@dataclass
class ReportEntry:
    """单串的导出结果，或合并文件中未收录的串和缺失的图片。"""

    label: str
    title: str = ""
    output: str = ""
    posts: int = 0
    #: 因缺页或达到上限而未完整抓取的原因。
    note: str = ""
    #: 未下载成功的图片地址，按首次出现的顺序去重。
    missing_images: tuple[str, ...] = field(default_factory=tuple)
    # 未收录的串已计入失败。合并文件的缺图无法归属到具体串，另行统计。
    merged_file: bool = False
    omitted_threads: tuple[str, ...] = ()
    filter_summary: str = ""

    @classmethod
    def for_thread(
        cls, thread: ThreadData, scope: str, include_hashes: list[str] | None, *, label: str, note: str,
    ) -> ReportEntry:
        """保留抓取总数，筛选数量按导出器的规则统计。"""
        entry = cls(label=label, title=thread.title, posts=len(thread.posts), note=note)
        if include_hashes or scope == "po":
            selected = len(thread.filter_posts(scope, include_hashes))
            mode = "指定作者" if include_hashes else "仅 PO"
            entry.filter_summary = f"筛选后 {selected} 楼（{mode}）"
        return entry

    @property
    def post_summary(self) -> str:
        total = f"抓取 {self.posts} 楼"
        return f"{total} · {self.filter_summary}" if self.filter_summary else total

    @property
    def has_problem(self) -> bool:
        """是否需要在报告中列出此条目。"""
        return bool(self.note or self.missing_images or self.omitted_threads)


def take_missing_images(exporter: object) -> tuple[str, ...]:
    """取出并清空缺图记录，避免批量导出时重复统计上一个串的图片。

    PDF 导出器将缺图记录保存在内部的 HTML 构建器中。
    """
    holder = getattr(exporter, "missing_images", None)
    if holder is None:
        holder = getattr(getattr(exporter, "_html", None), "missing_images", None)
    if not isinstance(holder, list) or not holder:
        return ()
    urls = tuple(dict.fromkeys(str(url) for url in holder))
    holder.clear()
    return urls


def thread_label(raw: str | int, site: str = "auto") -> str:
    """只记录站点和串号，避免将网址查询参数或无效输入写入报告。"""
    from .sites import resolve_thread_ref

    try:
        ref = resolve_thread_ref(raw, site=site)
    except ValueError:
        ref = None
    if ref is None:
        return "无法识别的输入"
    return ("B岛 No." if ref.site == "bog" else "No.") + str(ref.thread_id)


def prepare_merge(
    threads: list[ThreadData], entries: list[ReportEntry], failed: list[str], *, site: str = "auto",
) -> list[ThreadData]:
    """有整串抓取失败时另存合并文件，仅在传给导出器的副本上标记缺失。"""
    if not failed or not threads:
        return threads
    entries.append(ReportEntry(
        label="合并文件", merged_file=True, omitted_threads=tuple(thread_label(raw, site) for raw in failed),
    ))
    # 导出器通过 any(has_failed_pages) 判断是否另存，标记第一项即可。
    return [replace(threads[0], has_failed_pages=True), *threads[1:]]


def finish_merged_report(entries: list[ReportEntry], exporter: object, path: Path) -> tuple[str, ...]:
    """按合并文件汇总缺图，返回本次保存时未收录的串。"""
    if getattr(exporter, "last_skipped", False):
        # 本轮抓取结果无法反映已有文件的完整性。
        entries.clear()
        return ()
    missing = take_missing_images(exporter)
    omitted: tuple[str, ...] = ()
    for entry in entries:
        entry.output = path.name
        if entry.merged_file:
            omitted = entry.omitted_threads
            entry.missing_images = missing
    if missing and not omitted:
        entries.append(ReportEntry(label="合并文件", output=path.name, missing_images=missing, merged_file=True))
    return omitted


def _human_when(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M:%S")


def render(
    entries: list[ReportEntry],
    *,
    when: datetime,
    output_dir: Path | None = None,
) -> str:
    """只渲染需要补抓的条目。"""
    trouble = [entry for entry in entries if entry.has_problem]
    lines = ["X岛串导出报告", f"时间：{_human_when(when)}"]
    if output_dir is not None:
        lines.append(f"导出目录：{output_dir}")
    threads = sum(not entry.merged_file for entry in trouble)
    if threads:
        lines.append(f"这次有 {threads} 个串没能完整导出。")
    if any(entry.merged_file and entry.missing_images for entry in trouble):
        lines.append("合并文件有缺图，图片地址按文件汇总，不计入缺页串数。")
    lines.append("")
    for entry in trouble:
        lines.append(f"── {entry.label}")
        if entry.title:
            lines.append(f"   标题：{entry.title}")
        if entry.output:
            lines.append(f"   成品：{entry.output}")
        if entry.filter_summary:
            lines.append(f"   {entry.post_summary}")
        elif entry.posts:
            lines.append(f"   楼层：{entry.posts}")
        if entry.note:
            lines.append(f"   缺页：{entry.note}")
        if entry.omitted_threads:
            lines.append("   抓取失败，合并文件未收录：" + "、".join(entry.omitted_threads))
            lines.append("   如需完整合并文件，请重新导出原来的全部串。")
        if entry.missing_images:
            hint = "电子书中未收录这些图片" if entry.output.lower().endswith(".epub") else "正文里保留了原链接"
            lines.append(f"   缺图：{len(entry.missing_images)} 张（{hint}）")
            for url in entry.missing_images[:MAX_IMAGES]:
                lines.append(f"       {url}")
            if len(entry.missing_images) > MAX_IMAGES:
                lines.append(f"       …等 {len(entry.missing_images)} 张")
        lines.append("")
    lines.append(
        "补抓提示\n"
        "重试前请关闭「跳过已有」（经典版为「跳过已有的非空文件」）。\n"
        "保留缓存可复用已保存的页面。如设置了页数上限，请确认是否需要调整。"
    )
    return "\n".join(lines).rstrip("\n") + "\n"


def write_report(
    output_dir: Path,
    entries: list[ReportEntry],
    *,
    when: datetime | None = None,
) -> Path | None:
    """写入报告并返回路径。无需补抓时返回 None，避免创建空文件。"""
    if not any(entry.has_problem for entry in entries):
        return None
    moment = when or datetime.now()
    directory = Path(output_dir)
    text = render(entries, when=moment, output_dir=directory)
    stem = f"{REPORT_PREFIX}-{moment:%Y%m%d-%H%M%S}"
    for number in count(1):
        path = directory / (f"{stem}.txt" if number == 1 else f"{stem}-{number}.txt")
        try:
            stream = path.open("x", encoding="utf-8")
        except FileExistsError:
            continue  # 同一秒内并发写入时改用新序号，避免覆盖已有报告。
        try:
            with stream:
                stream.write(text)
        except Exception:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            raise
        return path


__all__ = [
    "MAX_IMAGES", "REPORT_PREFIX", "ReportEntry", "finish_merged_report", "incomplete_note",
    "prepare_merge", "reached_requested_limit", "render", "take_missing_images", "thread_label", "write_report",
]
