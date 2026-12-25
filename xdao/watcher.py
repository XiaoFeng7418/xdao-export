"""按监控规则检查更新并导出。

分页缓存减少请求次数，独立的监控记录用于比较上次成功导出的内容。
关闭分页缓存后仍保留监控记录，避免重复写文件和发送通知。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import cancel, watch_output
from .cache import CachedThreadFetcher, PreviousExport, default_cache_dir, parse_thread_id  # noqa: F401
from .client import XdaoClient, XdaoError
from .exporters import EXPORTERS, ThreadData, create_exporter
from .exporters.base import ImageRepairFailed, staged_output
from .notifications import Notifier, message_for
from .settings import parse_max_pages
from .sites import resolve_thread_ref

# 首次缺图在下次检查时补抓，连续失败后再延长重试间隔。
_IMAGE_RETRY_SECONDS = 30 * 60


def _target_max_pages(value) -> int:
    """无效的页数上限回退到 0，使用默认安全上限。"""
    return parse_max_pages(value) or 0


def saved_image_mode(mode: str, format_key: str) -> str:
    """未注明格式的旧配置中，只有 dir 表示使用图片目录。"""
    if mode == "dir":
        mode, format_key = "folder", format_key or "html"
    if mode == "folder" and format_key in ("html", "markdown"):
        return mode
    return mode if mode in ("url", "drop") else "embed"


@dataclass
class WatchTarget:
    """一个被监控的串。"""

    url_or_id: str
    scope: str = "all"
    format_key: str = "html"
    include_hashes: list[str] = field(default_factory=list)
    image_mode: str = "embed"
    #: 每轮最多抓取的页数。0 使用默认安全上限。
    max_pages: int = 0
    state: str = "unknown"
    last_check: float = 0.0
    last_error: str = ""
    last_export_path: str = ""
    exports: int = 0
    thread_id: int | None = None
    #: 站点放在最后，兼容旧的位置参数。
    site: str = "auto"

    # 记录写入失败时，当前进程仍可复用上次导出结果。
    _unsaved: tuple[Path, dict] | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.site = str(self.site or "auto").lower()
        if self.site not in ("auto", "xdao", "bog"):
            raise ValueError(f"站点认不出：{self.site}")
        if self.thread_id is None:
            ref = resolve_thread_ref(self.url_or_id, site=self.site)
            self.thread_id = ref.thread_id if ref is not None else None
        if self.image_mode == "dir":
            self.image_mode = "folder"

    @property
    def resolved_site(self) -> str:
        ref = resolve_thread_ref(self.url_or_id, site=self.site)
        return ref.site if ref is not None else (self.site if self.site != "auto" else "xdao")

    @property
    def rule_label(self) -> str:
        label = f"No.{self.label}" if self.label.isdecimal() else self.label
        return f"{label}（最多 {self.max_pages} 页）" if self.max_pages else label

    @property
    def label(self) -> str:
        label = str(self.thread_id or self.url_or_id)
        return f"B岛 {label}" if self.resolved_site == "bog" else label

    def to_dict(self) -> dict:
        """保存时统一使用 hashes，读取时兼容旧的 include_hashes。"""
        record = {
            "url_or_id": self.url_or_id,
            "scope": self.scope,
            "format_key": self.format_key,
            "hashes": list(self.include_hashes),
            "image_mode": self.image_mode,
            "max_pages": self.max_pages,
        }
        inferred = resolve_thread_ref(self.url_or_id)
        if self.site != "auto" and (
            self.site != "xdao" or (inferred is not None and inferred.site != "xdao")
        ):
            record["site"] = self.site
        return record

    @classmethod
    def from_dict(cls, data: dict) -> "WatchTarget":
        image_mode = saved_image_mode(str(data.get("image_mode") or ""), str(data.get("format_key") or ""))
        raw_hashes = data.get("hashes", data.get("include_hashes"))
        return cls(
            url_or_id=str(data.get("url_or_id") or ""),
            scope=str(data.get("scope") or "all"),
            format_key=str(data.get("format_key") or "html"),
            include_hashes=[str(h) for h in (raw_hashes or [])],
            image_mode=image_mode,
            max_pages=_target_max_pages(data.get("max_pages")),
            site=str(data.get("site") or "auto"),
        )


@dataclass
class WatchResult:
    """一轮检查中单个串的结果。"""

    target: WatchTarget
    changed: bool = False
    new_posts: int = 0
    edited_posts: int = 0
    total_posts: int = 0
    exported: Path | None = None
    first_run: bool = False
    reason: str = ""
    error: str = ""
    image_note: str = ""

    @property
    def update_label(self) -> str:
        if self.first_run:
            return "首次导出"
        if self.new_posts:
            return f"新增 {self.new_posts} 楼"
        if self.edited_posts:
            return f"修改 {self.edited_posts} 楼"
        return "重新生成"

    @property
    def ok(self) -> bool:
        return not self.error


def _target_prefix(target: WatchTarget) -> str:
    thread_key = str(target.thread_id)
    if target.resolved_site != "xdao":
        thread_key = f"{target.resolved_site}_{thread_key}"
    # 页数跟在串号后面，避免与末尾的饼干筛选值重名。不限页时沿用原键。
    limit = _target_max_pages(target.max_pages)
    if limit:
        thread_key = f"{thread_key}_p{limit}"
    return f"{thread_key}-{target.scope}-{target.format_key}-{target.image_mode}"


def _authors(hashes: list[str]) -> list[str]:
    """与 ThreadData.filter_posts 一致，忽略顺序和重复项，区分大小写。"""
    return sorted({h.strip() for h in hashes if h and h.strip()})


def target_key(target: WatchTarget) -> str:
    """未筛选作者时沿用原文件名。作者列表用定长摘要，避免分隔符和文件名大小写冲突。"""
    prefix = _target_prefix(target)
    authors = _authors(target.include_hashes)
    if not authors:
        return f"{prefix}--"
    rule = json.dumps([prefix, authors], separators=(",", ":")).encode("ascii")
    return "v2_" + hashlib.sha256(rule).hexdigest()


def _export_state_path(cache_dir: Path, target: WatchTarget) -> Path:
    return Path(cache_dir) / "watch" / f"{target_key(target)}.json"


def _matches_target(data: object, target: WatchTarget) -> bool:
    """旧文件名可能对应多个筛选条件。核对写入时的规则后才能沿用计数和成品。"""
    if not isinstance(data, dict):
        return False
    limit = data.get("max_pages", 0)
    if (
        type(data.get("thread_id")) is not int or data["thread_id"] != target.thread_id
        or type(limit) is not int or limit != _target_max_pages(target.max_pages)
        or data.get("scope") != target.scope or data.get("format_key") != target.format_key
    ):
        return False
    filters = [data[key] for key in ("hashes", "include_hashes") if key in data]
    authors = _authors(target.include_hashes)
    if not filters or any(
        not isinstance(values, list) or not all(isinstance(h, str) for h in values) or _authors(values) != authors
        for values in filters
    ):
        return False
    # 早期 X 岛记录把图片模式写在文件名里，只能继承计数。
    if "url_or_id" not in data:
        return (
            "include_hashes" in data and "receipt" not in data and "image_mode" not in data
            and "site" not in data and target.resolved_site == "xdao"
        )
    ref = resolve_thread_ref(data.get("url_or_id"), site=data.get("site", "auto"))
    mode = data.get("image_mode")
    return (
        ref is not None and ref.thread_id == target.thread_id and ref.site == target.resolved_site
        and ("folder" if mode == "dir" else mode) == target.image_mode
    )


def _read_export_state(cache_dir: Path, target: WatchTarget) -> tuple[dict, bool]:
    """返回匹配的记录，并标明是否需在检查成功后迁移旧文件名。"""
    path = _export_state_path(cache_dir, target)
    if target._unsaved and target._unsaved[0] == path:
        saved = target._unsaved[1]
        return (saved if _matches_target(saved, target) else {}), False
    legacy = False
    try:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if not target.include_hashes:
                return {}, False
            old_hashes = "-".join(sorted(target.include_hashes)) or "-"
            name = f"{_target_prefix(target)}-{old_hashes}.json"
            # 旧版直接拼入作者名，只尝试读取同一目录下的普通文件名。
            if len(name) > 255 or any(c in '/\\:*?"<>|' or ord(c) < 32 for c in name):
                return {}, False
            text = path.with_name(name).read_text(encoding="utf-8")
            legacy = True
        data = json.loads(text)
        return (data, legacy) if _matches_target(data, target) else ({}, False)
    except (OSError, ValueError, RecursionError):
        return {}, False


def load_export_state(cache_dir: Path, target: WatchTarget) -> dict:
    """读取这个监控条目上次导出时的状态。"""
    return _read_export_state(cache_dir, target)[0]


def save_export_state(
    cache_dir: Path, target: WatchTarget, posts: int, exports: int, *, receipt: dict | None = None,
) -> None:
    record = target.to_dict()
    record.update(thread_id=target.thread_id, posts=posts, exports=exports,
                  exported_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    if receipt is not None:
        record["receipt"] = receipt
    _write_export_state(cache_dir, target, record)


def _write_export_state(cache_dir: Path, target: WatchTarget, record: dict) -> None:
    path = _export_state_path(cache_dir, target)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with staged_output(path) as part:
            part.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        target._unsaved = None
    except OSError:
        target._unsaved = (path, record)


def check_once(
    client: XdaoClient,
    target: WatchTarget,
    output_dir: Path,
    cache_dir: Path | None = None,
    progress=None,
    verify_cached: bool = False,
    browser_path: str | None = None,
    pdf_options=None,
    font_size: int | None = None,
    page_workers: int | None = None,
    stop_event: threading.Event | None = None,
    *,
    use_cache: bool = True,
) -> WatchResult:
    """检查一个串并按需导出（有更新才写文件）。

    复用完整缓存且导出范围包含末页时，verify_cached 会额外检查末页是否有编辑。
    关闭缓存后每次重新请求所选范围，重新启用时先刷新分页。
    target.max_pages 为 0 时使用默认安全上限。抓页并发数和排版选项沿用导出设置。
    取消操作抛出 ExportCancelled，不计入监控错误。
    """
    cancel.check(stop_event)
    result = WatchResult(target=target)
    cache_dir = Path(cache_dir) if cache_dir else default_cache_dir()
    try:
        state, legacy_state = _read_export_state(cache_dir, target)
        previous = state.get("receipt")
        if not isinstance(previous, dict):
            previous = {}
        refresh = bool(previous.get("refresh_pages"))
        fetcher = CachedThreadFetcher(
            client,
            use_cache=use_cache,
            cache_dir=cache_dir,
            progress=progress,
            page_workers=page_workers,
            stop=stop_event,
        )
        fetch_options = {"max_pages": target.max_pages, "verify_cached": verify_cached}
        pages, replies = previous.get("pages"), previous.get("replies")
        unfiltered = target.scope == "all" and not target.include_hashes
        floors = previous.get("floors")
        if type(pages) is int and pages > 0 and type(replies) is int and replies >= 0:
            tail = previous.get("tail") if unfiltered else None
            if not isinstance(tail, list) or not all(type(pid) is int and pid > 0 for pid in tail):
                tail = []
            # 筛选后的楼号不能用来核对全串。仅有主帖时，可见回复数为零。
            visible = None
            if unfiltered and isinstance(floors, dict) and str(target.thread_id) in floors:
                visible = len(floors) - 1
            fetch_options["previous_export"] = PreviousExport(
                pages, replies, frozenset(tail), visible,
                floor_ids=frozenset(floors) if visible is not None else frozenset(),
            )
        upgrade_tail = (
            target.resolved_site == "xdao" and unfiltered and "tail" not in previous and isinstance(floors, dict)
        )
        if use_cache and (refresh or upgrade_tail):
            fetch_options["refresh_pages"] = True
        if target.site != "auto":
            fetch_options["site"] = target.site
        fetched = fetcher.fetch(target.url_or_id, **fetch_options)
        cancel.check(stop_event)
        # 自动更新不能用缺页的副本覆盖成品。用户主动设置的页数上限不属于抓取失败。
        missing = getattr(fetched, "failed_pages", None)
        if missing:
            shown = "、".join(str(page) for page in missing[:8])
            detail = f"第 {shown} 页"
            if len(missing) > 8:
                detail += f"等共 {len(missing)} 页"
            if getattr(fetched, "suggest_login", False):
                raise XdaoError(
                    f"{detail}未抓取成功，站点返回了重复回复，本次未导出。"
                    "请先停止监控，在应用内重新登录 X 岛，再在同一窗口检查。"
                )
            raise XdaoError(f"{detail}未抓取成功，本次未导出。下次检查时会重试。")
        if getattr(fetched, "truncated", False) and (
            not target.max_pages or fetched.meta.pages < target.max_pages
        ):
            raise XdaoError(f"只抓到第 {fetched.meta.pages} 页，未达到预期范围，本次未导出。请检查页数设置或稍后重试。")
        thread: ThreadData = ThreadData(
            thread_id=fetched.meta.thread_id,
            title=fetched.meta.title,
            po_hash=fetched.meta.po_hash,
            posts=list(fetched.posts),
            site=getattr(fetched.meta, "site", "xdao"),
        )
        result.total_posts = len(thread.posts)
        result.reason = fetched.reason

        scope_posts = thread.filter_posts(target.scope, target.include_hashes)
        # 没有任何楼层可导出时说明筛选条件不匹配，属于用户配置问题。
        if not scope_posts:
            result.error = "筛选范围内没有楼层，请检查饼干或抓取范围"
            target.last_error = result.error
            target.last_check = time.time()
            target.state = "无内容"
            return result

        exports = state.get("exports")
        if type(exports) is int and exports >= 0:
            target.exports = exports
        receipt = watch_output.snapshot(thread, scope_posts, target.format_key, font_size, pdf_options, stop_event)
        pages = getattr(fetched.meta, "pages", 0)
        receipt.update(pages=pages, replies=getattr(fetched.meta, "reply_count", None))
        if thread.site == "xdao" and pages and unfiltered:
            receipt["tail"] = [p.id for p in scope_posts if p.page == pages and p.id != thread.thread_id]
            # 关闭分页缓存后仍可用上次导出的总数检查可见楼层是否减少。
            if (type(replies) is int and replies > 0 and isinstance(floors, dict)
                    and receipt["replies"] is not None and receipt["replies"] >= replies
                    and len(receipt["floors"]) < len(floors)):
                raise XdaoError("回复数未减少，但只读到上次导出的部分楼层。已保留原文件，请稍后重试。")
        refresh_next = not use_cache or bool(getattr(fetched, "cache_warning", ""))
        if refresh_next:
            receipt["refresh_pages"] = True
        updated, result.new_posts, result.edited_posts = watch_output.changes(previous, receipt)
        expected, template, slot, owned, stamp = watch_output.choose_output(
            thread, Path(output_dir), target.format_key, previous, image_mode=target.image_mode,
        )
        folder = target.image_mode == "folder" and target.format_key in ("html", "markdown")
        repair = False
        if folder and not updated and owned:
            missing_count = previous.get("missing_images")
            retry_after = previous.get("image_retry_after")
            if type(missing_count) is int and missing_count > 0:
                now = time.time()
                repair = not (type(retry_after) in (int, float) and now < retry_after <= now + _IMAGE_RETRY_SECONDS)
                if not repair:
                    result.image_note = f"，缺图 {missing_count} 张，等待重试"
            else:
                repair = not watch_output.folder_intact(expected, previous, stop_event)
        if not updated and owned and not repair:
            # 重建分页不算导出，保留原文件的时间和导出次数。
            if upgrade_tail:
                previous.update(receipt)
            refresh_state = refresh != refresh_next or upgrade_tail
            if refresh_state:
                previous["refresh_pages"] = refresh_next
            if refresh_state or legacy_state:
                _write_export_state(cache_dir, target, state)
            target.last_export_path = str(expected)
            target.last_check = time.time()
            target.last_error = ""
            target.state = f"无更新（{result.total_posts} 楼）{result.image_note}"
            result.reason = target.state
            return result

        cancel.check(stop_event)
        options = {}
        if template:
            options["filename_template"] = template
        if target.format_key == "pdf" and expected.with_suffix(".html").exists():
            # 浏览器失败时也不能改写另一个任务的 HTML。
            options["fallback_html"] = False
        exporter = create_exporter(
            target.format_key,
            client,
            progress=progress,
            image_mode=target.image_mode,
            stop=stop_event,
            browser_path=browser_path,
            pdf_options=pdf_options,
            font_size=font_size,
            **options,
        )
        if folder:
            exporter.watch_path = expected
            exporter.require_complete_images = repair
        try:
            path, written = watch_output.save_checked(
                exporter, thread, target.scope, target.include_hashes, expected, stamp, stop_event,
            )
        except ImageRepairFailed:
            cancel.check(stop_event)
            missing_count = len(exporter.missing_images)
            previous.update(missing_images=missing_count, image_retry_after=time.time() + _IMAGE_RETRY_SECONDS,
                            refresh_pages=refresh_next)
            _write_export_state(cache_dir, target, state)
            raise XdaoError(f"缺图 {missing_count} 张，已保留原文档。30 分钟后再试。") from None
        if folder:
            if exporter.saved_images:
                receipt["image_mtime"] = True
                receipt["images"] = [watch_output.image_stamp(name, *info) for name, info in exporter.saved_images.items()]
            if exporter.missing_images:
                receipt["missing_images"] = len(exporter.missing_images)
                result.image_note = f"，缺图 {len(exporter.missing_images)} 张，下次检查时重试"
        if target.format_key == "pdf" and path.suffix.lower() != ".pdf":
            raise XdaoError(f"PDF 渲染失败，已改存 {path.name}。下次检查将重试 PDF。")
        receipt.update(slot=slot, file=written)
        result.exported = path
        result.changed = True
        result.first_run = not previous and not state.get("posts")
        target.exports += 1
        target.last_export_path = str(path)
        save_export_state(cache_dir, target, len(thread.posts), target.exports, receipt=receipt)
        target.last_check = time.time()
        target.last_error = ""
        target.state = f"已导出 {len(scope_posts)} 楼{result.image_note}"
        if not result.first_run:
            target.state = f"{result.update_label}，{target.state}"
        return result
    except cancel.ExportCancelled:
        raise
    except XdaoError as exc:
        result.error = str(exc)
    except Exception as exc:  # 监控线程不能被单个串的异常打断
        result.error = f"{type(exc).__name__}: {exc}"
    target.last_check = time.time()
    target.last_error = result.error
    target.state = "出错"
    return result


def watch_forever(
    client: XdaoClient,
    targets: list[WatchTarget],
    output_dir: Path,
    interval: float,
    stop_event: threading.Event | None = None,
    cache_dir: Path | None = None,
    on_result=None,
    verify_cached: bool = False,
    notifier: "Notifier | None" = None,
    browser_path: str | None = None,
    pdf_options=None,
    font_size: int | None = None,
    page_workers: int | None = None,
    *,
    wait_first: bool = False,
    use_cache: bool = True,
) -> None:
    """后台循环：每 interval 秒检查一轮，直到 stop_event 被设置。

    默认立即检查。命令行已完成首轮检查时，传入 ``wait_first=True`` 可等待一个间隔再检查。
    传入 ``notifier`` 后，:func:`notify_result` 判断是否发送桌面通知，
    :class:`~xdao.notifications.Notifier` 控制发送频率。
    ``browser_path`` / ``pdf_options`` / ``font_size`` / ``page_workers`` 与
    :func:`check_once` 同义。
    """
    interval = max(15.0, float(interval or 60))
    while not (stop_event and stop_event.is_set()):
        if wait_first:
            if stop_event is None:
                time.sleep(interval)
            elif stop_event.wait(interval):
                return
        wait_first = True
        for target in list(targets):
            if stop_event and stop_event.is_set():
                return
            try:
                result = check_once(
                    client, target, output_dir, cache_dir=cache_dir, verify_cached=verify_cached,
                    browser_path=browser_path, pdf_options=pdf_options, font_size=font_size,
                    page_workers=page_workers, stop_event=stop_event, use_cache=use_cache,
                )
            except cancel.ExportCancelled:
                return
            if on_result:
                try:
                    on_result(result)
                except Exception:
                    pass  # 回调异常不该终止监控
            notify_result(notifier, result)


def notify_result(notifier: "Notifier | None", result: WatchResult) -> bool:
    """仅在首次导出后新增楼层且写入成功时发送通知。"""
    if notifier is None or not result.ok or not result.changed:
        return False
    if result.first_run or result.new_posts <= 0:
        return False
    title = "串有更新，已自动导出" if result.exported else "串有更新"
    body = message_for(result.target.rule_label, result.new_posts, result.total_posts, result.exported)
    return bool(notifier.notify(title, body, key=target_key(result.target)))


def describe_targets(targets: list[WatchTarget], *, limit: int | None = None) -> str:
    """摘要保留监控总数，limit 只限制列出的串号数量。"""
    if not targets:
        return "未添加监控串"
    parts = []
    for target in targets:
        if limit is not None and len(parts) >= limit:
            parts.append("…")
            break
        _, ext, _ = EXPORTERS.get(target.format_key, EXPORTERS["html"])
        parts.append(f"{target.rule_label}{ext}")
    return f"监控 {len(targets)} 个串：" + "、".join(parts)
