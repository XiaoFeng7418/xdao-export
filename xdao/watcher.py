"""串监控：定时检查指定串是否有新回复，有更新就自动导出。

监控刻意做成「与界面无关」的一层：

- :class:`WatchTarget` 描述一个被监控的串（导出范围、格式、饼干筛选）；
- :func:`check_once` 检查一轮并返回每个串的变化情况，便于单独调用和测试；
- :func:`watch_forever` 在后台线程里循环调用 :func:`check_once`。

检测「有没有更新」依赖 :class:`~xdao.cache.CachedThreadFetcher`：
当接口报出的回复数与缓存一致时无需翻页，因此每轮轮询只花一次请求。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import cancel, watch_output
from .cache import CachedThreadFetcher, default_cache_dir, parse_thread_id  # noqa: F401
from .client import XdaoClient, XdaoError
from .exporters import EXPORTERS, ThreadData, create_exporter
from .exporters.base import staged_output
from .notifications import Notifier, message_for
from .sites import resolve_thread_ref


def _target_max_pages(value) -> int:
    """监控条目的页数上限：非数字、负数一律当「不限」（0）。"""
    try:
        pages = int(value)
    except (TypeError, ValueError):
        return 0
    return pages if pages > 0 else 0


@dataclass
class WatchTarget:
    """一个被监控的串。"""

    url_or_id: str
    scope: str = "all"
    format_key: str = "html"
    include_hashes: list[str] = field(default_factory=list)
    image_mode: str = "embed"
    #: 每轮只抓前 N 页（0 ＝ 不限）。跟设置里「最多页数」同一套语义。
    max_pages: int = 0
    state: str = "unknown"
    last_check: float = 0.0
    last_error: str = ""
    last_export_path: str = ""
    exports: int = 0
    thread_id: int | None = None
    #: Optional site override; append it to retain all legacy positional arguments.
    site: str = "auto"

    # 记录文件暂时写不进去时，连续监控在本进程内仍能复用成功结果。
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
    def label(self) -> str:
        label = str(self.thread_id or self.url_or_id)
        return f"B岛 {label}" if self.resolved_site == "bog" else label

    def to_dict(self) -> dict:
        """存进配置文件的形态。饼干筛选一律写成 ``hashes``（v0.13.49 起统一）。

        历史上这里写的是 ``include_hashes``，与监控列表导入导出文件里的 ``hashes``
        两个名字并存过一阵；``from_dict`` 两个都认，写只写一个。
        """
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
        image_mode = str(data.get("image_mode") or "embed")
        raw_hashes = data.get("hashes", data.get("include_hashes"))
        return cls(
            url_or_id=str(data.get("url_or_id") or ""),
            scope=str(data.get("scope") or "all"),
            format_key=str(data.get("format_key") or "html"),
            include_hashes=[str(h) for h in (raw_hashes or [])],
            # 监控历史格式不支持目录图片；保留旧的降级行为。
            image_mode=image_mode if image_mode in ("embed", "url", "drop", "dir") else "embed",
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


def target_key(target: WatchTarget) -> str:
    """监控条目的唯一键。

    同一个串可以按不同格式/范围各监控一份，因此键里必须带上这些设置，
    否则第二种格式会因为"缓存里已是最新"而被永久跳过。
    """
    hashes = "-".join(sorted(target.include_hashes)) or "-"
    thread_key = str(target.thread_id)
    if target.resolved_site != "xdao":
        thread_key = f"{target.resolved_site}_{thread_key}"
    return f"{thread_key}-{target.scope}-{target.format_key}-{target.image_mode}-{hashes}"


def _export_state_path(cache_dir: Path, target: WatchTarget) -> Path:
    return Path(cache_dir) / "watch" / f"{target_key(target)}.json"


def load_export_state(cache_dir: Path, target: WatchTarget) -> dict:
    """读取这个监控条目上次导出时的状态。"""
    path = _export_state_path(cache_dir, target)
    if target._unsaved and target._unsaved[0] == path:
        return target._unsaved[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def save_export_state(
    cache_dir: Path, target: WatchTarget, posts: int, exports: int, *, receipt: dict | None = None,
) -> None:
    path = _export_state_path(cache_dir, target)
    record = target.to_dict()
    record.update(thread_id=target.thread_id, posts=posts, exports=exports,
                  exported_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    if receipt is not None:
        record["receipt"] = receipt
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
) -> WatchResult:
    """检查一个串并按需导出（有更新才写文件）。

    verify_cached=True 时会额外校验老楼层是否被编辑过（多花一次请求）。
    传入 stop_event 时，在抓页和保存的取消点抛出 ExportCancelled，不记为监控错误。

    ``browser_path`` / ``pdf_options`` / ``font_size`` 是给导出器用的：不传时就是
    浏览器的默认纸张与页边距、以及默认正文字号。**必须由调用方显式带进来** ——
    监控是长期后台跑的功能，用户改了设置却只在手动导出生效，会看起来像「设置没保存」。

    ``page_workers`` 是抓页并发数（1＝一页一页抓）。监控同样受这个设置影响：
    长串每轮都要把所有页走一遍缓存校验，串行时一轮能拖很久。

    每轮抓多少页由 ``target.max_pages`` 决定（0 ＝ 不限，与设置里的「最多页数」同一套语义）。
    """
    cancel.check(stop_event)
    result = WatchResult(target=target)
    cache_dir = Path(cache_dir) if cache_dir else default_cache_dir()
    try:
        fetcher = CachedThreadFetcher(
            client,
            cache_dir=cache_dir,
            progress=progress,
            page_workers=page_workers,
            stop=stop_event,
        )
        fetch_options = {"max_pages": target.max_pages, "verify_cached": verify_cached}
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

        state = load_export_state(cache_dir, target)
        exports = state.get("exports")
        if type(exports) is int and exports >= 0:
            target.exports = exports
        previous = state.get("receipt")
        if not isinstance(previous, dict):
            previous = {}
        receipt = watch_output.snapshot(thread, scope_posts, target.format_key, font_size, pdf_options, stop_event)
        updated, result.new_posts, result.edited_posts = watch_output.changes(previous, receipt)
        expected, template, slot, owned = watch_output.choose_output(
            thread, Path(output_dir), target.format_key, previous,
        )
        if not updated and owned:
            target.last_export_path = str(expected)
            target.last_check = time.time()
            target.last_error = ""
            target.state = f"无更新（{result.total_posts} 楼）"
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
        path = exporter.save(
            thread,
            target.scope,
            Path(output_dir),
            include_hashes=target.include_hashes,
        )
        if target.format_key == "pdf" and path.suffix.lower() != ".pdf":
            raise XdaoError(f"PDF 渲染失败，已改存 {path.name}。下次检查将重试 PDF。")
        receipt.update(slot=slot, file=watch_output.file_stamp(path))
        result.exported = path
        result.changed = True
        result.first_run = not previous and not state.get("posts")
        target.exports += 1
        target.last_export_path = str(path)
        save_export_state(cache_dir, target, len(thread.posts), target.exports, receipt=receipt)
        target.last_check = time.time()
        target.last_error = ""
        target.state = f"已导出 {len(scope_posts)} 楼"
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
) -> None:
    """后台循环：每 interval 秒检查一轮，直到 stop_event 被设置。

    默认立即检查；CLI 已经单独跑过首轮时传 wait_first=True，避免启动时连查两次。
    ``notifier`` 不为空时，检查出更新的串会同时弹一条桌面通知
    （节流由 :class:`~xdao.notifications.Notifier` 负责）。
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
                    page_workers=page_workers, stop_event=stop_event,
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
    """有更新时为一次监控结果发通知；返回值只用于测试与日志。

    「首次导出」不提醒：那是用户自己刚加的监控，把 10 个串一次性导出时
    弹 10 条通知只会烦人。只有**确实出现了新楼层**才值得打断用户。
    """
    if notifier is None or not result.ok or not result.changed:
        return False
    if result.first_run or result.new_posts <= 0:
        return False
    title = "串有更新，已自动导出" if result.exported else "串有更新"
    body = message_for(result.target.label, result.new_posts, result.total_posts, result.exported)
    return bool(notifier.notify(title, body, key=target_key(result.target)))


def describe_targets(targets: list[WatchTarget]) -> str:
    """给界面用的一行摘要。"""
    if not targets:
        return "未添加监控串"
    parts = []
    for target in targets:
        _, ext, _ = EXPORTERS.get(target.format_key, EXPORTERS["html"])
        parts.append(f"No.{target.label}{ext}")
    return f"监控 {len(targets)} 个串：" + "、".join(parts)
