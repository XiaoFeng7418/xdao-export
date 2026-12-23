"""导出报告：把「缺页 / 缺图」的清单落成一份文本，放在产物旁边。

设置该文件的依据是：这些信息本来只在日志区里滚过去，程序一关就没了。长串
导出缺了几页、哪几张图没下到，事后想核对只能靠翻日志的截图。落成文件之后
可以直接比对，也方便挑出哪些串需要补抓一次。

只在**真的有问题**时才写（缺页、缺图或合并时有串未收录）。一次干净的导出不留空
文件，导出目录不会因此多出一堆没用的东西。
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .exporters import ThreadData

#: 报告文件名的前缀。时间后缀放在后面，同一个目录里多次导出不会互相覆盖。
REPORT_PREFIX = "导出报告"
#: 每个串最多列这么多条图片地址，剩下的只报总数 —— 报告是给人看的，不是日志。
MAX_IMAGES = 20


def reached_requested_limit(result: object, max_pages: int) -> bool:
    """用户指定的范围已完整抓完。默认安全上限或提前中断仍需提醒。"""
    return (
        max_pages > 0
        and bool(getattr(result, "truncated", False))
        and not getattr(result, "failed_pages", None)
        and getattr(getattr(result, "meta", None), "pages", None) == max_pages
    )


def incomplete_note(result: object) -> str:
    """补抓成功只记日志。旧调用方没有 truncated 时沿用原来的说明。"""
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
    """一个串的导出情况，或整份合并文件的漏串、缺图汇总。"""

    label: str
    title: str = ""
    output: str = ""
    posts: int = 0
    #: 缺页 / 撞上页数上限这类说明；空串表示这一份是完整的
    note: str = ""
    #: 没下到的图片地址（已去重）
    missing_images: tuple[str, ...] = field(default_factory=tuple)
    # 漏串已计入失败，缺图不能反推到具体串。两者都不能算作额外的缺页串。
    merged_file: bool = False
    omitted_threads: tuple[str, ...] = ()

    @property
    def has_problem(self) -> bool:
        """这一份是否需要进报告。"""
        return bool(self.note or self.missing_images or self.omitted_threads)


def take_missing_images(exporter: object) -> tuple[str, ...]:
    """从导出器里取出「这次没下到的图片」，同时清空。

    导出器是复用的：一次批量导出里同一个实例接连保存好几个串，所以取完必须
    清掉，否则第二个串的报告会把第一个串的缺图也算进去。PDF 的图片处理藏在
    内部的 ``HtmlBuilder`` 里，所以多找一层。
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
    """清单只保留站点和串号，不抄入网址的查询参数或无法识别的输入。"""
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
    """合并缺整串时也要另存。只标记传给导出器的副本，不给已抓全的串记缺页。"""
    if not failed or not threads:
        return threads
    entries.append(ReportEntry(
        label="合并文件", merged_file=True, omitted_threads=tuple(thread_label(raw, site) for raw in failed),
    ))
    # 合并路径用 any(has_failed_pages) 判断是否另存，首项传递标记即可。
    return [replace(threads[0], has_failed_pages=True), *threads[1:]]


def finish_merged_report(entries: list[ReportEntry], exporter: object, path: Path) -> tuple[str, ...]:
    """写入后按文件记录漏串和缺图，返回本次新成品中未收录的串。"""
    if getattr(exporter, "last_skipped", False):
        # 本轮抓取的缺页不能用来判断旧成品的完整性。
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
    """把报告正文拼出来。只渲染 ``has_problem`` 为真的条目。"""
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
        if entry.posts:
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
    lines.append("补抓提示：重试前请关闭「跳过已有」（经典版为「跳过已有的非空文件」）。保留缓存可复用已保存的页。若设置了页数上限，请先检查上限。")
    return "\n".join(lines).rstrip("\n") + "\n"


def write_report(
    output_dir: Path,
    entries: list[ReportEntry],
    *,
    when: datetime | None = None,
) -> Path | None:
    """有问题就写一份报告，返回路径；一切正常返回 ``None``（不留空文件）。"""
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
            continue  # 同秒导出（含多个进程同时写），不能覆盖先前的清单。
        try:
            with stream:
                stream.write(text)
        except OSError:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            raise
        return path


__all__ = [
    "MAX_IMAGES", "REPORT_PREFIX", "ReportEntry", "finish_merged_report", "incomplete_note",
    "prepare_merge", "reached_requested_limit", "render", "take_missing_images", "thread_label", "write_report",
]
