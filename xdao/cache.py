"""按串缓存页面，支持断点续传和增量更新。

threads/ 下保存各串的回复数、连续页数与内容指纹，pages/ 下按页保存接口数据。
每次先请求首页确定范围，再补抓缺页、新页和可能变化的旧末页。回复数减少时，
楼层可能跨页移动，需重新抓取所选范围。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .cancel import ExportCancelled, check as check_cancel
from .client import Post, XdaoClient, XdaoError, reply_count
from .paths import OutputDirNotWritable, can_write_dir, ensure_writable
from .post_limit import PostLimit, parse_post_limit
from .sites import get_site_adapter, parse_thread_number, resolve_thread_ref

# 缓存格式版本，结构不兼容时旧缓存自动失效。
CACHE_VERSION = 1
DEFAULT_CACHE_DIRNAME = ".cache"

#: 未指定正数上限时的最大页数，避免接口分页数据异常导致请求过多。
SAFETY_MAX_PAGES = 5000

# X 岛有时在请求后续页时持续返回第 100 页，且首页仍显示真实总页数。
_XDAO_PAGE_BOUNDARY = 100

#: 设为 1 时逐页抓取。
PAGE_WORKERS_MIN = 1
#: 预取期间遇到限流，后续请求改为串行。
DEFAULT_PAGE_WORKERS = 2
PAGE_WORKERS_MAX = 6


def normalize_page_workers(value) -> int:
    """将并发数限制在允许范围内。无法转换为整数时使用默认值。"""
    try:
        workers = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PAGE_WORKERS
    return max(PAGE_WORKERS_MIN, min(PAGE_WORKERS_MAX, workers))


#: 区分未预取的页和预取时返回的空值。
_MISSING = object()


def post_fingerprint(post: Post) -> str:
    """生成单条发言的内容指纹，用于识别编辑。"""
    raw = "|".join(
        [
            str(post.id),
            post.user_hash or "",
            post.name or "",
            post.content or "",
            post.img or "",
            post.ext or "",
            post.now or "",
            str(post.admin),
        ]
    )
    # 新字段为空时保留旧版 X 岛楼层指纹。
    if post.images or post.emoji:
        raw += "|" + json.dumps(
            {"images": [(image.url, image.ext) for image in post.images], "emoji": post.emoji},
            ensure_ascii=False, sort_keys=True,
        )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


@dataclass
class ThreadMeta:
    """从串首页提取的元数据，用于检查更新。"""

    thread_id: int
    title: str
    po_hash: str
    reply_count: int
    page: int = 1
    # fetch_meta 返回首页声明的总页数。fetch 返回本次保留的最大页号，缺页记录在 failed_pages 中。
    pages: int = 1
    site: str = "xdao"


@dataclass(frozen=True)
class PreviousExport:
    """监控上次成功导出的范围。未按作者筛选时可用全串楼号核对缺失的回复。"""

    pages: int
    replies: int
    tail: frozenset[int] = frozenset()
    visible_replies: int | None = None
    floor_ids: frozenset[str] = frozenset()

    def missing_floors(self, replies: int, floor_ids: Collection[str]) -> bool:
        """总数未减但不可见的回复变多时核对旧楼。两组楼号均含主帖。"""
        if self.visible_replies is None or self.visible_replies > self.replies or replies < self.replies:
            return False
        old_gap = self.replies - self.visible_replies
        return replies - (len(floor_ids) - 1) > old_gap and not self.floor_ids.issubset(floor_ids)


@dataclass
class CachedThread:
    """串的抓取结果，包括缓存使用情况和未抓取的页面。"""

    meta: ThreadMeta
    posts: list[Post]
    from_cache: bool = True
    changed: bool = False
    reason: str = ""
    pages_fetched: int = 0
    pages_reused: int = 0
    new_posts: int = 0
    edited_posts: int = 0
    # 缓存目录变更或写入失败的说明。
    cache_warning: str = ""
    # 实际尝试后仍缺失的页号，按升序排列。
    failed_pages: list[int] = field(default_factory=list)
    # 供界面和日志显示的补抓结果或中断原因。
    retry_note: str = ""
    # 有缺页或未达到首页声明的总页数，包含用户主动限页的情况。
    truncated: bool = False
    # 只在长串后续页持续返回旧回复时，向界面建议重新登录。
    suggest_login: bool = False
    # 主动限楼与缺页分开报告，避免成功截止被误判为抓取失败。
    limit_note: str = ""

@dataclass
class ThreadCache:
    """单个串的缓存状态和页面文件。"""

    cache_dir: Path
    thread_id: int
    reply_count: int = 0
    pages: int = 0
    last_page_hash: str = ""
    last_fetch_at: float = 0.0
    last_page_count: int = 0
    fingerprints: dict[str, str] = field(default_factory=dict)
    page_files: list[str] = field(default_factory=list)
    # 记录首次写入失败的原因。
    write_error: str = ""
    # 单独记录权限错误，便于提示用户更换缓存目录。
    fetch_error: str = ""
    site: str = "xdao"
    # 主动限页只缩短本次抓取范围，保留首页已确认的总页数供下次比对。
    declared_pages: int = 0
    # 后续页面可能比首页先显示更大的总页数。首页恢复或回复数减少后清除。
    conflicting_pages: int = 0
    # 上次成功读取时各页首次出现的楼号。fingerprints 还包含已删除的楼层。
    page_replies: list[list[int]] = field(default_factory=list)
    # 限页或补抓失败时，首页的回复数可能已经超过上次完整读取末页时的值。
    indexed_reply_count: int = 0
    # 增长后复核末页，直到不可见的回复不再多于增长前。None 表示无须复核。
    recheck_gap: int | None = None

    @property
    def cache_key(self) -> str:
        return f"{get_site_adapter(self.site).cache_prefix}{self.thread_id}"

    @property
    def path(self) -> Path:
        return self.cache_dir / "threads" / f"{self.cache_key}.json"

    @property
    def pages_dir(self) -> Path:
        return self.cache_dir / "pages" / self.cache_key

    def page_path(self, page: int) -> Path:
        return self.pages_dir / f"{page}.json"

    def known_post_ids(self) -> set[str]:
        """返回缓存中已记录指纹的楼层 ID。"""
        return set(self.fingerprints)

    def load_page(self, page: int) -> dict | None:
        """读取单页接口数据。文件不存在或内容无效时返回 None。"""
        path = self.page_path(page)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def contiguous_pages(self) -> int:
        """从首页起统计连续可读的页数，避免将缺页后的文件计入完整缓存。"""
        page = 1
        while self.load_page(page) is not None:
            page += 1
        return page - 1

    def store_page(self, page: int, payload: dict) -> None:
        try:
            self.pages_dir.mkdir(parents=True, exist_ok=True)
            self.page_path(page).write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except (OSError, TypeError) as exc:
            # 写入失败时记录错误，导出仍可使用内存中的内容。
            detail = f"{type(exc).__name__}: {exc}"
            if not self.write_error:
                self.write_error = detail
            if not self.fetch_error and isinstance(exc, PermissionError):
                self.fetch_error = detail

    @staticmethod
    def hash_payload(payload: dict) -> str:
        """生成整页指纹，用于校验缓存。"""
        try:
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            raw = str(payload)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def load(cls, cache_dir: Path, thread_id: int, site: str = "xdao") -> "ThreadCache":
        cache = cls(cache_dir=Path(cache_dir), thread_id=thread_id, site=site)
        try:
            data = json.loads(cache.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return cache
        if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
            return cache
        try:
            cache.reply_count = int(data.get("reply_count") or 0)
            cache.pages = int(data.get("pages") or 0)
            cache.last_page_count = int(data.get("last_page_count") or 0)
            cache.declared_pages = int(data.get("declared_pages") or 0)
            cache.conflicting_pages = int(data.get("conflicting_pages") or 0)
        except (TypeError, ValueError, OverflowError):
            pass
        cache.last_page_hash = str(data.get("last_page_hash") or "")
        try:
            cache.last_fetch_at = float(data.get("last_fetch_at") or 0.0)
        except (TypeError, ValueError, OverflowError):
            cache.last_fetch_at = 0.0
        if data.get("recheck_tail") is True:
            gap = data.get("recheck_gap", 0)
            if type(gap) is int and 0 <= gap < cache.reply_count:
                cache.recheck_gap = gap
        pages = data.get("page_replies")
        if (isinstance(pages, list) and len(pages) <= cache.declared_pages
                and all(isinstance(ids, list) for ids in pages)):
            ids = [i for page in pages for i in page]
            if (len(ids) <= cache.reply_count and all(type(i) is int and i > 0 for i in ids)
                    and len(set(ids)) == len(ids)):
                cache.page_replies = pages
                count = data.get("indexed_reply_count")
                if type(count) is int and 0 < count <= cache.reply_count:
                    cache.indexed_reply_count = count
        raw_fp = data.get("fingerprints")
        if isinstance(raw_fp, dict):
            cache.fingerprints = {str(k): str(v) for k, v in raw_fp.items()}
        return cache

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": CACHE_VERSION,
                "thread_id": self.thread_id,
                "reply_count": self.reply_count,
                "pages": self.pages,
                "declared_pages": self.declared_pages,
                "conflicting_pages": self.conflicting_pages,
                "page_replies": self.page_replies,
                "indexed_reply_count": self.indexed_reply_count,
                "recheck_tail": self.recheck_gap is not None,
                "recheck_gap": self.recheck_gap,
                "last_page_hash": self.last_page_hash,
                "last_page_count": self.last_page_count,
                "last_fetch_at": self.last_fetch_at,
                "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "fingerprints": self.fingerprints,
            }
            self.path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            if not self.write_error:
                self.write_error = f"{type(exc).__name__}: {exc}"

    def clear(self) -> None:
        """删除该串的缓存状态和页面文件。"""
        for path in self.pages_dir.glob("*.json"):
            try:
                path.unlink()
            except OSError:
                pass
        try:
            self.path.unlink()
        except OSError:
            pass
        self.reply_count = 0
        self.pages = 0
        self.declared_pages = self.conflicting_pages = 0
        self.fingerprints.clear()
        self.page_replies.clear()
        self.indexed_reply_count = 0
        self.recheck_gap = None
        self.last_page_hash = ""

    def describe(self) -> str:
        """生成单行缓存摘要。"""
        if not self.pages:
            return "无缓存"
        when = (
            time.strftime("%Y-%m-%d %H:%M", time.localtime(self.last_fetch_at))
            if self.last_fetch_at
            else "未知时间"
        )
        return f"已缓存 {self.pages} 页 · {self.reply_count} 条回复 · {when}"


def parse_reply_count(payload: dict) -> int:
    """沿用客户端的回复数解析规则。"""
    return reply_count(payload)


def default_cache_dir(base: Path | None = None) -> Path:
    """返回指定目录下的 .cache，未指定时使用应用配置目录。"""
    import os

    if base is not None:
        return Path(base) / DEFAULT_CACHE_DIRNAME
    appdata = os.environ.get("APPDATA")
    root = Path(appdata) if appdata else Path.home() / ".config"
    return root / "xdao-export" / DEFAULT_CACHE_DIRNAME


def cache_dir_candidates(preferred: Path | str | None = None) -> list[Path]:
    """按首选目录、LOCALAPPDATA、APPDATA 和系统临时目录的顺序列出候选路径。"""
    import os
    import tempfile

    candidates: list[Path] = []
    if preferred:
        candidates.append(Path(preferred))
    else:
        candidates.append(default_cache_dir())

    def add(path: Path) -> None:
        if path not in candidates:
            candidates.append(path)

    for env_name in ("LOCALAPPDATA", "APPDATA"):
        value = os.environ.get(env_name)
        if value:
            add(Path(value) / "xdao-export" / DEFAULT_CACHE_DIRNAME)
    # 系统临时目录不可用时，保留其余候选路径。
    try:
        add(Path(tempfile.gettempdir()) / "xdao-export" / DEFAULT_CACHE_DIRNAME)
    except Exception:
        pass
    return candidates


def resolve_cache_dir(preferred: Path | str | None = None) -> tuple[Path, str]:
    """返回首个可写目录及变更说明。均不可写时由调用方检查原路径并报告错误。"""
    options = cache_dir_candidates(preferred)
    first = options[0]
    if can_write_dir(first):
        return first, ""
    for option in options[1:]:
        if can_write_dir(option):
            return option, (
                f"无法写入缓存目录 {first}，本次改用 {option}。"
                "如需长期使用此目录，请在设置中修改「缓存目录」。"
            )
    return first, ""


def parse_thread_id(value: str | int | None) -> int | None:
    """从网址、数字字符串或整数中解析串号，排除 12345abc 等无效输入。"""
    ref = resolve_thread_ref(value)
    return ref.thread_id if ref else None


def until_thread_text(raw: str | int | None) -> str:
    """校验完整的截止串号或串网址，空值和零表示不限制串号。"""
    try:
        text = str(raw if raw is not None else "").strip()
        if not text:
            return ""
        if text.isdecimal():
            return text if parse_thread_number(text) else ""
        url = urlsplit(text)
        if url.scheme in ("http", "https") and url.hostname and not any(c.isspace() for c in text):
            ref = resolve_thread_ref(text)
            if ref and ref.site == "bog" and re.match(r"/t/\d{1,2}(?:/|$)", url.path):
                # 截止值只比较数字，B 岛一、两位串号沿用纯数字存储。
                return str(ref.thread_id)
            if ref:
                return text
    except ValueError:  # 网址格式错误或数字过长。
        pass
    raise ValueError("「截止串号」请填写串号或串网址，取消限制时留空或填 0。")


def filter_until_thread_id(
    threads: list[str],
    until_thread_id: int | None,
) -> tuple[list[str], list[str]]:
    """按串号上限筛选，返回保留和跳过的两组条目，组内维持原顺序。

    仅跳过串号大于上限的条目。等于上限或无法解析的条目均保留。
    """
    if until_thread_id is None:
        return list(threads), []
    kept: list[str] = []
    skipped: list[str] = []
    for item in threads:
        thread_id = parse_thread_id(item)
        if thread_id is not None and thread_id > until_thread_id:
            skipped.append(item)
        else:
            kept.append(item)
    return kept, skipped


class CachedThreadFetcher:
    """带缓存的串抓取器。

    page_progress(已处理页数, 本次目标页数, 阶段) 在抓取线程中执行。
    prefetch 包含已收到但待校验的响应，fetch、cache 和 retry 按已通过校验的页数计。
    """

    #: 每轮补抓开始前的等待时间，单位为秒。
    RETRY_DELAY = 2.0
    #: 每页最多补抓的次数，设为 0 时不补抓。
    RETRY_ATTEMPTS = 2

    def __init__(
        self,
        client: XdaoClient,
        cache_dir: Path | None = None,
        progress=None,
        use_cache: bool = True,
        retry_attempts: int | None = None,
        retry_delay: float | None = None,
        page_workers: int = DEFAULT_PAGE_WORKERS,
        stop=None,
        site: str = "auto",
        page_progress: Callable[[int, int, str], None] | None = None,
    ) -> None:
        self.site = site
        self._adapter = get_site_adapter("xdao")
        self._client = client
        self._progress = progress
        self._page_progress = page_progress
        self._requested_pages = 0
        self._page_cap = 0
        self._post_limit = PostLimit()
        self._seen_posts: set[int] = set()
        self.use_cache = use_cache
        # 每次抓取或补抓前检查取消信号。None 表示未设置取消信号。
        self.stop = stop
        self.page_workers = normalize_page_workers(page_workers)
        # 预取的原始响应由 _process_page 按页号读取。
        self._prefetched: dict[int, object] = {}
        self._reply_pages: dict[tuple[int, ...], int] = {}
        self._reply_sources: dict[int, int] = {}
        self._previous_tail_ids: set[int] = set()
        self._previous_export: PreviousExport | None = None
        self._growth_page = 0
        self._growth_gap: int | None = None
        self._repeated_pages: dict[int, int] = {}
        self.retry_attempts = (
            self.RETRY_ATTEMPTS if retry_attempts is None else max(0, int(retry_attempts))
        )
        self.retry_delay = self.RETRY_DELAY if retry_delay is None else max(0.0, float(retry_delay))
        # 补抓失败时附上最近一次页面请求的错误信息。
        self._last_page_error = ""
        # 本次补抓成功的页数。
        self._retried_ok = 0
        requested = Path(cache_dir) if cache_dir else default_cache_dir()
        # 目录变更说明通过 CachedThread.cache_warning 返回。
        self.cache_note = ""
        if use_cache:
            self.cache_dir, self.cache_note = resolve_cache_dir(requested)
        else:
            self.cache_dir = requested

    def _notify(self, message: str) -> None:
        if self._progress:
            self._progress(message)

    def _report_pages(self, done: int, stage: str) -> None:
        if self._page_progress is not None:
            check_cancel(self.stop)
            self._page_progress(done, self._requested_pages, stage)
            check_cancel(self.stop)

    def _fetch_page(self, thread_id: int, page: int = 1):
        check_cancel(self.stop)
        result = self._adapter.fetch_page(self._client, thread_id, page)
        check_cancel(self.stop)
        return result

    def fetch_meta(self, thread_id: int, site: str | None = None) -> ThreadMeta:
        """监控轮询只需请求首页，读取标题、发串人和回复数。"""
        self._adapter = get_site_adapter(site or (self.site if self.site != "auto" else "xdao"))
        payload = self._fetch_page(thread_id, 1)
        self._adapter.raise_for_error(payload, thread_id)
        parsed = self._adapter.parse_thread_page(payload, 1)
        return ThreadMeta(
            thread_id=thread_id,
            title=parsed["title"],
            po_hash=parsed["po_hash"] or "",
            reply_count=parse_reply_count(payload),
            page=1,
            pages=self._adapter.page_count(payload),
            site=self._adapter.name,
        )

    def _raise_if_error(self, payload, thread_id: int) -> None:
        self._adapter.raise_for_error(payload, thread_id)

    @staticmethod
    def _reply_ids(payload: dict) -> tuple[int, ...]:
        """每页都带主帖，只取回复编号。"""
        posts = payload.get("posts") or []
        try:
            ids = tuple(p.id if isinstance(p, Post) else int(p["id"]) for p in posts[1:])
        except (KeyError, TypeError, ValueError):
            return ()
        return ids if all(ids) else ()

    def _unique_replies(self, number: int, payload: dict) -> set[int]:
        """排除同页重复和已在其他页出现的回复。"""
        return {i for i in self._reply_ids(payload) if self._reply_sources.get(i, number) == number}

    def _remaining_replies(self, number: int, old: list[int] | set[int] | frozenset[int]) -> set[int]:
        """前页已经返回的楼层，无须在原页再次出现。"""
        return {i for i in old if self._reply_sources.get(i, number) >= number}

    @staticmethod
    def _tail_updated(ids: set[int], expected: set[int], last: bool) -> bool:
        """只有仍为全串末页时，才要求本页也包含新楼。"""
        return expected < ids if last else expected <= ids

    def _incomplete_tail(self, number: int, payload: dict, first: dict) -> bool:
        """分页缓存关闭、被清理或共用时，仍可核对上次完整导出的末页。"""
        previous = self._previous_export
        if not previous or not previous.tail or number != previous.pages:
            return False
        replies = self._adapter.reply_count(first)
        if replies < previous.replies:
            return False
        ids = self._unique_replies(number, payload)
        # 限页时新回复可能出现在范围之外，只有真正的末页才应同步增长。
        last = number == self._adapter.page_count(first)
        expected = self._remaining_replies(number, previous.tail)
        if replies > previous.replies:
            return not self._tail_updated(ids, expected, last)
        return len(ids) < len(expected)

    def _missing_replies(self, cache: ThreadCache, number: int, payload: dict, *, cached: bool = False) -> bool:
        """缓存页应与索引一致。实时响应允许同一页的楼层发生替换。"""
        if self._adapter.name != "xdao" or number > len(cache.page_replies):
            return False
        expected = self._remaining_replies(number, cache.page_replies[number - 1])
        ids = self._unique_replies(number, payload)
        if cached:
            return not expected.issubset(ids)
        return len(ids) < len(expected)

    def _growing_tail(self, cache: ThreadCache, pages: int, replies: int) -> tuple[int, int, int | None]:
        """返回待复核的旧末页、普通页的平均回复数，以及增长前不可见的回复数。"""
        if self._adapter.name != "xdao":
            return 0, 0, None
        previous = self._previous_export
        if previous and previous.visible_replies is not None:
            number, count = previous.pages, previous.replies
            visible, size = previous.visible_replies, len(previous.tail)
        elif cache.page_replies and 0 < cache.indexed_reply_count < replies:
            number, count = len(cache.page_replies), cache.indexed_reply_count
            visible, size = sum(map(len, cache.page_replies)), len(cache.page_replies[-1])
            if visible < count and number < cache.declared_pages:
                # 限页记录中可能包含范围外的回复，不能把它们都算作隐藏楼层。
                return 0, 0, None
        else:
            return 0, 0, None
        if not (0 < count < replies and 0 <= visible <= count):
            return 0, 0, None
        gap = count - visible
        if 1 < number < pages and size * number < visible:
            # 旧记录缺少末页楼号时，页长暂记为 0，稍后用前几页的回复数估算。
            usual = math.ceil((visible - size) / (number - 1)) if size else 0
            return number, usual, gap
        return 0, 0, gap

    def _record_replies(self, number: int, payload: dict) -> int | None:
        """X 岛可能乱序返回旧回复或只返回其中一部分。有新 ID 就允许局部重叠。"""
        ids = self._reply_ids(payload)
        if not ids:
            return None
        if self._adapter.name == "xdao":
            if all(self._reply_sources.get(i) not in (None, number) for i in ids):
                return self._reply_sources[ids[0]]
            for i in ids:
                self._reply_sources.setdefault(i, number)
            return None
        original = self._reply_pages.setdefault(ids, number)
        return original if original != number else None

    def _at_post_limit(self, number: int, payload: dict) -> bool:
        """只统计连续且通过校验的页面。主帖计一次，末页缓存仍保留全部回复。"""
        if not self._post_limit:
            return False
        for post in self._adapter.parse_thread_page(payload, number)["posts"]:
            post_id = post.id
            if post_id in self._seen_posts:
                continue
            self._seen_posts.add(post_id)
            if self._post_limit.reached(len(self._seen_posts), post_id):
                self._requested_pages = number
                return True
        return False

    def _matches_cached_prefix(self, cache: ThreadCache) -> bool:
        """页首重叠时，只在截止楼及此前全部楼号与旧记录逐一吻合时接受该范围。"""
        count = len(self._seen_posts) - 1  # 主帖不在回复索引中。
        if count <= 0:
            return False
        current = list(self._reply_sources)[:count]
        return (len(current) == count and self._post_limit.reached(count + 1, current[-1])
                and current == [i for ids in cache.page_replies for i in ids][:count])

    def _read_orphan_pages(
        self, cache: ThreadCache, first: dict, requested_pages: int, *, verify_cached: bool = False,
    ) -> dict[int, dict]:
        """首次抓取中断可能尚未保存索引，只续用同一分页快照的连续归一化页。"""
        cached = {}
        replies = self._adapter.reply_count(first)
        pages = self._adapter.page_count(first)
        original = (self._reply_sources, self._reply_pages, self._seen_posts, self._requested_pages)
        # 整体校验通过前，扫描不能影响后续补抓的去重和截止位置。
        self._reply_sources = self._reply_sources.copy()
        self._reply_pages = self._reply_pages.copy()
        self._seen_posts = self._seen_posts.copy()
        try:
            for number in range(2, requested_pages + 1):
                check_cancel(self.stop)
                payload = cache.load_page(number)
                if not payload or payload.get("_normalized_page") != 1:
                    break
                posts = payload.get("posts")
                # 原始旧缓存未记录请求页号，无法确认文件名对应的分页顺序。
                if (not isinstance(posts, list) or len(posts) <= 1
                        or any(not isinstance(post, dict) or post.get("page") != number for post in posts)
                        or self._adapter.reply_count(payload) != replies
                        or self._adapter.page_count(payload) != pages):
                    break
                try:
                    self._adapter.raise_for_error(payload, cache.thread_id)
                    parsed = self._adapter.parse_thread_page(payload, number)
                except (XdaoError, TypeError, ValueError, KeyError):
                    break
                if (not parsed["posts"] or parsed["posts"][0].id != cache.thread_id
                        or self._incomplete_tail(number, payload, first)
                        or self._record_replies(number, payload) is not None):
                    break
                cached.setdefault(1, first)
                cached[number] = payload
                if self._at_post_limit(number, payload):
                    break
            previous = self._previous_export
            if (cached and previous and previous.visible_replies is not None
                    and replies >= previous.replies and self._requested_pages >= previous.pages):
                prefix = {i for i, page in self._reply_sources.items() if page <= previous.pages}
                floors = {str(i) for i in self._reply_sources} | {str(cache.thread_id)}
                # 孤立页缺少索引，无法确认旧范围时刷新所选页面。
                if (max(cached) < previous.pages or len(prefix) < previous.visible_replies
                        or (self._requested_pages == pages and previous.floor_ids
                            and previous.missing_floors(replies, floors))):
                    cached.clear()
            if verify_cached:
                cached.pop(pages, None)
        finally:
            self._reply_sources, self._reply_pages, self._seen_posts, self._requested_pages = original
        for number, payload in cached.items():
            if number > 1:
                self._record_replies(number, payload)
                self._at_post_limit(number, payload)
                self._report_pages(number, "cache")
        return cached

    def _read_cached_pages(
        self, cache: ThreadCache, first: dict, pages: int, requested_pages: int,
        *, refresh_pages: bool = False, verify_cached: bool = False,
    ) -> dict[int, dict]:
        """读取所选范围内的有效缓存。保留失效文件，待补抓成功后再替换。"""
        if not cache.pages and not cache.reply_count and not refresh_pages:
            return self._read_orphan_pages(cache, first, requested_pages, verify_cached=verify_cached)
        replies = self._adapter.reply_count(first)
        if cache.pages > pages or cache.reply_count > replies:
            # 删帖可能使后面的回复整体前移，即使本次只导首页也要作废旧的连续范围。
            cache.pages = 0
            cache.page_replies.clear()
            cache.indexed_reply_count = 0
            cache.recheck_gap = None
            return {}

        if self._adapter.name == "xdao":
            if len(cache.page_replies) == 1 and replies > cache.indexed_reply_count > 0:
                old = set(cache.page_replies[0])
                if old and not self._tail_updated(set(self._reply_ids(first)), old, pages == 1):
                    raise XdaoError("第 1 页回复未完整更新，已保留原缓存，请稍后重试。")
            if self._missing_replies(cache, 1, first):
                raise XdaoError("第 1 页的回复比上次少，但总回复数未减少。已保留原缓存，请稍后重试。")
            previous = self._previous_export
            if (previous and previous.visible_replies is not None
                    and replies >= previous.replies and cache.pages >= previous.pages):
                # 共享缓存也可能由其他任务写入。新楼数量超过漏掉的旧楼时，单看总数无法发现缺口。
                if sum(map(len, cache.page_replies[:previous.pages])) < previous.visible_replies:
                    refresh_pages = True
                elif (requested_pages == pages and previous.floor_ids
                      and sum(map(len, cache.page_replies)) < cache.reply_count):
                    floors = {str(i) for ids in cache.page_replies for i in ids}
                    floors.add(str(cache.thread_id))
                    if previous.missing_floors(replies, floors):
                        refresh_pages = True

        cached = {}
        longest = len(first["posts"])
        for number in range(1, min(cache.pages, requested_pages) + 1):
            check_cancel(self.stop)
            raw = cache.load_page(number)
            if raw is None:
                cache.pages = number - 1
                break
            try:
                payload = self._adapter.normalize_page(self._client, raw, number)
                self._adapter.raise_for_error(payload, cache.thread_id)
            except (XdaoError, TypeError, ValueError, KeyError):
                cache.pages = number - 1
                break
            posts = payload.get("posts")
            if not isinstance(posts, list) or not posts:
                cache.pages = number - 1
                break
            if number == 1:
                # 旧索引没有逐页楼号，改用上次成功保存的首页核对。
                if (
                    self._adapter.name == "xdao" and cache.reply_count > 0 and not cache.page_replies
                    and self._adapter.reply_count(payload) == cache.reply_count
                ):
                    old = set(self._reply_ids(payload))
                    ids = set(self._reply_ids(first))
                    if len(ids) < len(old) or (old and pages == 1 and replies > cache.reply_count and not old < ids):
                        raise XdaoError("第 1 页回复未完整更新，已保留原缓存，请稍后重试。")
                if refresh_pages:
                    cache.pages = 0
                    return {}
            else:
                # 限页或补抓失败时，串的计数可能先于页面更新，须核对页面原始计数。
                if self._incomplete_tail(number, payload, first):
                    break
                old_pages = self._adapter.page_count(payload)
                if number == pages:
                    # 部分旧缓存的指纹已更新，正文仍是旧内容。
                    if (
                        cache.last_page_count == number and cache.last_page_hash
                        and cache.last_page_hash != ThreadCache.hash_payload(payload)
                    ):
                        cache.pages = number - 1
                        break
                    old_replies = self._adapter.reply_count(payload)
                    if old_pages != pages or old_replies != replies:
                        # 更新失败时保留上一次完整的末页快照。
                        if self._adapter.name == "xdao" and old_pages == pages and 0 < old_replies < replies:
                            self._previous_tail_ids = self._unique_replies(number, payload)
                        break
                elif len(posts) == 1 or number == self._growth_page or (number == old_pages and len(posts) < longest):
                    # 旧索引没有逐页楼号，跨页增长时还可用指纹确认原末页。
                    if (self._adapter.name == "xdao" and number == cache.pages == cache.last_page_count
                            and cache.last_page_hash == ThreadCache.hash_payload(payload)):
                        self._previous_tail_ids = self._unique_replies(number, payload)
                    if self._post_limit:
                        # 先刷新这页，再判断目标是否落在其中，不能跳过缺口继续计楼。
                        break
                    continue
                if (self._missing_replies(cache, number, payload, cached=True)
                        or self._record_replies(number, payload) is not None):
                    # 只复用第一处缺楼或重复之前的页面。
                    cache.pages = number - 1
                    break
                if self._adapter.name == "xdao":
                    # 首页可能有隐藏回复，用此前最长的一页判断旧末页是否还要更新。
                    longest = max(longest, len(posts))
            cached[number] = payload
            if number > 1:
                reached = self._at_post_limit(number, payload)
                self._report_pages(len(cached), "cache")
                if reached:
                    break
        return cached

    def fetch(
        self,
        url_or_id: str,
        *,
        max_pages: int = SAFETY_MAX_PAGES,
        until_floor: int = 0,
        until_post_id: int = 0,
        verify_cached: bool = False,
        refresh_pages: bool = False,
        previous_export: PreviousExport | None = None,
        site: str | None = None,
    ) -> CachedThread:
        """抓取所选页并复用有效缓存。页数上限包含首页，0 表示使用安全上限。

        回复数不变且缓存完整时通常只请求首页。开启 verify_cached 且请求范围
        包含末页时，还会重新抓取末页并比对指纹。refresh_pages 强制刷新所选范围。
        关闭分页缓存后仍可通过 previous_export 核对页数和上次导出的楼号。
        指定楼层或回复号时按页依次读取，主帖为第 1 楼，包含先达到的截止楼。
        """
        self._post_limit = PostLimit(
            parse_post_limit(until_floor, floor=True), parse_post_limit(until_post_id, floor=False),
        )
        self._seen_posts.clear()
        self._retried_ok = 0
        self._last_page_error = ""
        self._reply_pages.clear()
        self._reply_sources.clear()
        self._previous_tail_ids.clear()
        self._repeated_pages.clear()
        ref = resolve_thread_ref(url_or_id, site=site or self.site)
        thread_id = ref.thread_id if ref else None
        if thread_id is None:
            raise XdaoError(f"无法识别串号：{url_or_id}")
        self._adapter = get_site_adapter(ref.site)
        self._previous_export = previous_export if ref.site == "xdao" else None
        check_cancel(self.stop)

        # 启用缓存时先检查目录，避免抓取结束后才发现无法续传。
        if self.use_cache:
            try:
                ensure_writable(self.cache_dir, kind="缓存")
            except OutputDirNotWritable as exc:
                raise XdaoError(
                    f"{exc}\n\n请在设置中选择可写的缓存目录，或关闭「使用本地缓存」。"
                ) from exc

        cache = ThreadCache.load(self.cache_dir, thread_id, site=self._adapter.name) if self.use_cache else ThreadCache(
            cache_dir=self.cache_dir, thread_id=thread_id, site=self._adapter.name
        )
        if refresh_pages and self._previous_export and self._previous_export.visible_replies is not None:
            # 关闭缓存期间可能已确认删楼。以监控成功记录为准，旧指纹只用于区分新增与编辑。
            cache = ThreadCache(self.cache_dir, thread_id, site=self._adapter.name, fingerprints=cache.fingerprints)
        self._notify("正在获取第 1 页…")
        first = self._fetch_page(thread_id, 1)
        self._adapter.raise_for_error(first, thread_id)
        if not isinstance(first, dict):
            raise XdaoError(f"接口返回了非预期内容：{type(first).__name__}")

        reply_count = parse_reply_count(first)
        reported_pages = page_count = self._adapter.page_count(first)
        if self._adapter.name == "xdao":
            # 只比较回复数未减少的记录，避免删帖导致的正常缩页触发保护。
            known_pages = 0
            if cache.pages and reply_count >= cache.reply_count > 0:
                known_pages = max(cache.pages, cache.declared_pages)
                if not cache.declared_pages:
                    # 旧索引只记录了缓存页数。仅从同一串的首页补读总页数。
                    previous = cache.load_page(1) or {}
                    if str(previous.get("id")) == str(thread_id):
                        known_pages = max(known_pages, self._adapter.page_count(previous))
            if previous_export and reply_count >= previous_export.replies > 0:
                known_pages = max(known_pages, previous_export.pages)
            if known_pages > page_count:
                if not self._post_limit and not 0 < max_pages <= page_count:
                    raise XdaoError(
                        f"此串之前有 {known_pages} 页，回复数未减少，但首页只显示 {page_count} 页。"
                        "请稍后重试。"
                    )
                page_count = known_pages
        if self._incomplete_tail(1, first, first):
            raise XdaoError("第 1 页只返回了旧回复，已保留上次导出。请稍后重试。")
        self._record_replies(1, first)
        # 以本次抓取前的缓存区分新增和编辑的楼层。
        previous_ids = cache.known_post_ids()

        # 先确定请求范围，防止读取或下载超出上限的页面。
        self._page_cap = min(page_count, max_pages if max_pages > 0 else SAFETY_MAX_PAGES)
        self._requested_pages = min(self._page_cap, reported_pages) if self._post_limit else self._page_cap
        self._at_post_limit(1, first)
        self._report_pages(1, "fetch")
        self._growth_page, usual_size, self._growth_gap = self._growing_tail(cache, page_count, reply_count)
        cached_pages = self._read_cached_pages(
            cache, first, page_count, self._requested_pages,
            refresh_pages=refresh_pages, verify_cached=verify_cached,
        ) if self.use_cache else {}
        requested_pages = self._requested_pages
        if cached_pages and len(cached_pages) == requested_pages and cache.reply_count == reply_count:
            # 命中缓存时也可能出现先前不可见的楼层，下次应以本次首页为准。
            if (self._adapter.name == "xdao" and cached_pages[1] != first
                    and not (self._post_limit and reported_pages < page_count)):
                cache.store_page(1, first)
            # 空末页或增长后才出现的缺口可能只是暂时未同步。
            recheck_tail = (
                self._adapter.name == "xdao" and requested_pages == page_count and page_count > 1
                and (cache.recheck_gap is not None or len(cached_pages[page_count]["posts"]) == 1)
                and reply_count - len(self._reply_sources) > (cache.recheck_gap or 0)
            )
            if requested_pages < page_count or not (verify_cached or recheck_tail):
                payloads = dict(cached_pages)
                payloads[1] = first
                return self._assemble(
                    thread_id,
                    payloads,
                    cache=cache,
                    reason="回复数未变化，直接使用本地缓存",
                    pages_reused=len(payloads),
                    previous_post_ids=previous_ids,
                    page_count=page_count,
                    requested_pages=requested_pages,
                )
            if page_count in cached_pages and page_count > 1:
                self._notify(f"正在校验第 {page_count} 页是否有改动…")
                verification_error = "校验失败"
                filled_tail = 0
                try:
                    fresh_last = self._fetch_page(thread_id, page_count)
                    self._raise_if_error(fresh_last, thread_id)
                    if len(fresh_last.get("posts") or []) <= 1 and len(cached_pages[page_count]["posts"]) > 1:
                        verification_error = f"校验失败：第 {page_count} 页未返回回复"
                        raise XdaoError(verification_error)
                    if self._adapter.name == "xdao":
                        tail_ids = self._unique_replies(page_count, fresh_last)
                        old_ids = self._unique_replies(page_count, cached_pages[page_count])
                        filled_tail = int(recheck_tail and old_ids < tail_ids)
                        if tail_ids and (len(tail_ids) < len(old_ids) or (recheck_tail and not old_ids <= tail_ids)):
                            verification_error = f"校验失败：第 {page_count} 页只返回了原有的部分回复"
                            raise XdaoError(verification_error)
                    original = self._record_replies(page_count, fresh_last)
                    if original is not None:
                        if self._adapter.name == "xdao":
                            verification_error = f"校验失败：第 {page_count} 页的回复全部重复"
                        else:
                            verification_error = f"校验失败：第 {page_count} 页与第 {original} 页重复"
                        raise XdaoError(verification_error)
                except XdaoError:
                    payloads = dict(cached_pages)
                    payloads[1] = first
                    return self._assemble(
                        thread_id,
                        payloads,
                        cache=cache,
                        reason=f"{verification_error}，沿用本地缓存",
                        pages_reused=len(payloads),
                        previous_post_ids=previous_ids,
                        page_count=page_count,
                        requested_pages=requested_pages,
                    )
                if isinstance(fresh_last, dict) and (
                    ThreadCache.hash_payload(fresh_last)
                    == ThreadCache.hash_payload(cached_pages[page_count])
                ):
                    payloads = dict(cached_pages)
                    payloads[1] = first
                    return self._assemble(
                        thread_id,
                        payloads,
                        cache=cache,
                        reason="校验通过，内容与缓存一致",
                        pages_reused=len(payloads),
                        previous_post_ids=previous_ids,
                        page_count=page_count,
                        requested_pages=requested_pages,
                    )
                # 校验发现编辑后，正文和指纹必须一起更新，否则普通读取会退回旧内容。
                cache.store_page(page_count, fresh_last)
                cached_pages[page_count] = fresh_last
                payloads = dict(cached_pages)
                payloads[1] = first
                return self._assemble(
                    thread_id,
                    payloads,
                    cache=cache,
                    reason="检测到楼层变化，已更新",
                    pages_reused=len(payloads) - filled_tail,
                    pages_fetched=filled_tail,
                    previous_post_ids=previous_ids,
                    page_count=page_count,
                    requested_pages=requested_pages,
                )
            payloads = dict(cached_pages)
            payloads[1] = first
            return self._assemble(
                thread_id,
                payloads,
                cache=cache,
                reason="全串仅一页，已刷新内容",
                pages_reused=len(payloads),
                previous_post_ids=previous_ids,
                page_count=page_count,
                requested_pages=requested_pages,
            )

        payloads: dict[int, dict] = {}
        reused = 0
        fetched = 0
        pages_to_fetch: list[int] = []
        # 首页使用本次请求的响应，组装时再更新缓存状态。
        for page in range(2, requested_pages + 1):
            if page in cached_pages:
                payloads[page] = cached_pages[page]
                reused += 1
            else:
                pages_to_fetch.append(page)

        payloads[1] = first

        # 先单独验证第 100 页后首个待下载的页面，确认未重复再并行请求其余页。
        probe = None
        if self._adapter.name == "xdao":
            probe = next((page for page in pages_to_fetch if page > _XDAO_PAGE_BOUNDARY), None)
        self._prefetched = {}
        prefetched_count = 0
        prefetch = self.page_workers > 1 and not self._post_limit
        if prefetch:
            initial = [p for p in pages_to_fetch if p < probe] if probe else pages_to_fetch
            prefetched_count = self._prefetch_pages(thread_id, initial, len(payloads))

        # 普通失败页留待补抓，继续处理后续页。
        failed: set[int] = set()
        blocked = None
        empty_page = None
        overlaps: set[int] = set()
        for page in pages_to_fetch:
            check_cancel(self.stop)
            status = self._process_page(
                thread_id, page, payloads, cache=cache, failed=failed, overlaps=overlaps,
            )
            if status == "ok" and self._at_post_limit(page, payloads[page]):
                requested_pages = page
                fetched += 1
                self._report_pages(len(payloads), "fetch")
                break
            # 预取已逐页上报，校验整批后再补报新增的进度。
            if not self._prefetched and len(payloads) > prefetched_count and page in payloads:
                self._report_pages(len(payloads), "fetch")
            if status == "ok":
                fetched += 1
            elif status == "end":
                if page not in payloads:
                    # 正常空末页已写入 payloads，提前返回的空页则记为缺页。
                    blocked = empty_page = page
                break
            elif self._post_limit or page in self._repeated_pages or (probe and page in (_XDAO_PAGE_BOUNDARY, probe)):
                # 限楼时不能跨过缺页，需像重复页和分页边界一样立即重试。
                failed.discard(page)
                pending = {page}
                fetched += self._retry_failed_pages(
                    thread_id, page_count, payloads, cache=cache, failed=pending
                )
                if pending:
                    blocked = page
                    break
                if self._at_post_limit(page, payloads[page]):
                    requested_pages = page
                    self._report_pages(len(payloads), "retry")
                    break
                # 补抓按已校验页数上报，批次结束时还要算上后续通过校验的响应。
                prefetched_count = len(payloads)
            if page == probe and prefetch:
                prefetched_count = self._prefetch_pages(
                    thread_id, [p for p in pages_to_fetch if p > page], len(payloads),
                )

        preserve_cache = False
        if overlaps:
            # 页首与前页重叠时，原页末的回复可能移到了后页。只在原有范围内核对旧楼号。
            end = min(requested_pages, len(cache.page_replies))
            moved = all(self._reply_sources.get(i, end + 1) <= end
                        for old in cache.page_replies[min(overlaps) - 1:end] for i in old)
            # 截止后的旧楼可能移到了下一页。不为核对它多请求一页，也不改写旧的分页边界。
            preserve_cache = not moved and self._matches_cached_prefix(cache)
            for page in sorted(overlaps):
                if preserve_cache:
                    break
                if moved:
                    cache.store_page(page, payloads[page])
                    continue
                for i in self._unique_replies(page, payloads.pop(page)):
                    del self._reply_sources[i]
                fetched -= 1
                failed.add(page)
                self._last_page_error = "相邻页的回复重叠，仍有旧楼层未返回"

        if failed and self.retry_attempts:
            fetched += self._retry_failed_pages(
                thread_id, page_count, payloads, cache=cache, failed=failed
            )

        # 新增回复可能全在新页，读完后再判断是否需要补抓旧末页。
        page = self._growth_page
        check_prefix = self._post_limit and page < requested_pages < page_count
        if page in payloads and not failed and blocked is None and (requested_pages == page_count or check_prefix):
            ids = self._unique_replies(page, payloads[page])
            gap = reply_count - len(self._reply_sources) - (self._growth_gap or 0)
            if gap > 0 and not usual_size:
                earlier = sum(len(self._unique_replies(i, payloads[i])) for i in range(1, page))
                usual_size = math.ceil(earlier / (page - 1))
            if check_prefix:
                # 只核对旧末页至截止页。未请求的页面不能算作缺楼。
                visible = sum(source >= page for source in self._reply_sources.values())
                gap = usual_size * (requested_pages - page + 1) - visible
            if gap > 0 and len(ids) < usual_size:
                payloads.pop(page)
                for i in ids:
                    del self._reply_sources[i]
                fetched -= 1
                failed.add(page)
                self._last_page_error = "新增回复尚未完整返回，请稍后重试"
                fetched += self._retry_failed_pages(
                    thread_id, page_count, payloads, cache=cache, failed=failed,
                    min_replies=min(usual_size, len(ids) + gap),
                )
            if self.use_cache and page in payloads:
                cache.store_page(page, payloads[page])

        if blocked is not None:
            failed.add(blocked)
        if self._repeated_pages:
            # 普通网络错误也可能直到最后补抓时才暴露出重复页。
            blocked = min(self._repeated_pages)
        if self._post_limit and failed:
            # 重叠页或旧末页在事后复核时也可能失效。缺页以后的楼层无法准确计数。
            blocked = min(failed)
        if blocked is not None:
            # 重复页之后已下载或缓存的内容不能算进本次结果。
            payloads = {p: data for p, data in payloads.items() if p < blocked}
            reused = sum(1 for p in payloads if p != 1 and p in cached_pages)
            fetched = len(payloads) - 1 - reused

        # failed 只记录实际尝试后失败的页。提前停止时另报最后保留页和总页数。
        reason = (
            "首次抓取"
            if reused == 0
            else f"增量更新：新下载 {fetched} 页，复用缓存 {reused} 页"
        )
        return self._assemble(
            thread_id,
            payloads,
            cache=cache,
            reason=reason,
            pages_reused=reused,
            pages_fetched=fetched,
            previous_reply_count=cache.reply_count,
            previous_post_ids=previous_ids,
            failed_pages=failed,
            empty_page=empty_page,
            preserve_cache=preserve_cache,
            page_count=page_count,
            requested_pages=requested_pages,
        )

    def _prefetch_pages(self, thread_id: int, pages: list[int], ready: int) -> int:
        """并发下载原始响应。解析、结束判断和缓存写入仍按页号顺序执行。

        预取遇到限流时，后续请求改为串行。返回计入本批预取响应后的页数。
        """
        todo = [page for page in pages if page not in self._prefetched]
        if len(todo) < 2:
            return ready
        workers = min(self.page_workers, len(todo))
        total = len(todo)
        # 约每完成十分之一的请求报告一次进度。
        step = max(1, total // 10)
        self._notify(f"并行抓取 {total} 页（最多 {workers} 路）…")
        cancelled = False
        throttled = ""
        done = 0

        def load(page: int):
            nonlocal cancelled
            try:
                check_cancel(self.stop)
            except ExportCancelled:
                cancelled = True
                return page, "", None
            try:
                return page, "", self._fetch_page(thread_id, page)
            except ExportCancelled:
                cancelled = True
                return page, "", None
            except Exception as exc:  # noqa: BLE001 - 预取失败的页面由主循环重试。
                return page, f"{type(exc).__name__}: {exc}", None

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for page, error, raw in pool.map(load, todo):
                if cancelled:
                    break
                done += 1
                if error:
                    if not throttled and ("429" in error or "频繁" in error or "限流" in error):
                        throttled = error
                    continue
                self._prefetched[page] = raw
                if isinstance(raw, dict) and raw.get("success") is not False:
                    ready += 1
                    self._report_pages(ready, "prefetch")
                if done % step == 0 or done == total:
                    self._notify(f"并行抓取进度：{done}/{total} 页")
        if cancelled:
            raise ExportCancelled("导出已取消")
        if throttled:
            self.page_workers = PAGE_WORKERS_MIN
            self._notify("服务器已限流，剩余页面将逐页抓取。")
        return ready

    def _process_page(
        self,
        thread_id: int,
        page: int,
        payloads: dict[int, dict],
        *,
        cache: ThreadCache,
        failed: set[int],
        overlaps: set[int] | None = None,
        min_replies: int = 0,
    ) -> str:
        """按页解析响应，成功返回 ok，失败记入重试队列并返回 fail。

        返回 end 时，调用方按本页是否写入 payloads 区分正常空末页与意外中断。
        """
        self._last_page_error = ""
        self._notify(f"正在抓取第 {page} 页…")
        raw = self._prefetched.pop(page, _MISSING)
        if raw is _MISSING:
            # 未启用并行或预取失败时直接请求。单页异常留给重试队列处理。
            try:
                raw = self._fetch_page(thread_id, page)
            except ExportCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - 记录单页异常并继续处理后续页。
                failed.add(page)
                self._last_page_error = f"{type(exc).__name__}: {exc}"
                return "fail"
        if isinstance(raw, str):
            failed.add(page)
            self._last_page_error = raw
            return "fail"
        if isinstance(raw, dict) and raw.get("success") is False:
            failed.add(page)
            self._last_page_error = str(raw.get("error") or "接口返回失败")
            return "fail"
        if not isinstance(raw, dict):
            failed.add(page)
            self._last_page_error = f"接口返回了非预期内容：{type(raw).__name__}"
            return "fail"
        try:
            self._adapter.raise_for_error(raw, thread_id)
            parsed = self._adapter.parse_thread_page(raw, page)
        except XdaoError as exc:
            failed.add(page)
            self._last_page_error = str(exc)
            return "fail"
        if self._incomplete_tail(page, raw, payloads[1]):
            failed.add(page)
            self._last_page_error = "末页回复与上次完整导出不符"
            return "fail"
        if page > 1 and len(parsed["posts"]) <= 1:
            # 新末页可能只有主帖。提前返回的空页或变空的旧末页不能覆盖缓存。
            if (not parsed["posts"] or page < self._adapter.page_count(payloads[1])
                    or page == cache.pages or self._missing_replies(cache, page, raw)):
                return "end"
        if self._adapter.name == "xdao":
            ids = self._unique_replies(page, raw)
            previous_tail = self._remaining_replies(page, self._previous_tail_ids) if page == cache.pages else set()
            old = self._remaining_replies(page, cache.page_replies[page - 1]) if page <= len(cache.page_replies) else set()
            # 整页重复留给下方处理，以便提示用户在应用内重新登录。
            if page == len(cache.page_replies) and self._adapter.reply_count(payloads[1]) > cache.indexed_reply_count > 0:
                previous_tail = old
            last = page == self._adapter.page_count(payloads[1])
            if ids and previous_tail and not self._tail_updated(ids, previous_tail, last):
                failed.add(page)
                self._last_page_error = "首页显示回复增加，末页尚未完整更新"
                return "fail"
            if ids and len(ids) < min_replies:
                failed.add(page)
                self._last_page_error = "新增回复尚未完整返回，请稍后重试"
                return "fail"
            if ids and len(ids) < max(len(old), len(previous_tail)):
                if (overlaps is not None and page < len(cache.page_replies) and ids.intersection(old)
                        and len(set(self._reply_ids(raw))) >= len(old)):
                    overlaps.add(page)
                else:
                    failed.add(page)
                    self._last_page_error = "该页可见回复比上次少，但总回复数未减少"
                    return "fail"
        original = self._record_replies(page, raw)
        if original is not None:
            failed.add(page)
            self._repeated_pages[page] = original
            return "fail"
        self._repeated_pages.pop(page, None)
        payloads[page] = raw
        if self.use_cache and page != self._growth_page and (overlaps is None or page not in overlaps):
            cache.store_page(page, raw)
        failed.discard(page)
        if page > 1 and len(parsed["posts"]) <= 1:
            # 已写入 payloads 的空末页视为正常结束。
            return "end"
        return "ok"

    def _retry_failed_pages(
        self,
        thread_id: int,
        page_count: int,
        payloads: dict[int, dict],
        *,
        cache: ThreadCache,
        failed: set[int],
        min_replies: int = 0,
    ) -> int:
        """每轮等待一次后补抓失败页，返回补抓成功的页数。仍缺失的页保留在 failed 中。"""
        fetched = 0
        for round_no in range(1, self.retry_attempts + 1):
            check_cancel(self.stop)
            pending = sorted(page for page in failed if page <= page_count)
            if not pending:
                break
            self._report_pages(len(payloads), "retry")
            waiting = "、".join(str(page) for page in pending)
            self._notify(
                f"第 {waiting} 页抓取失败（共 {len(pending)} 页），"
                f"第 {round_no}/{self.retry_attempts} 次补抓…"
            )
            if self.retry_delay:
                if self.stop is None:
                    time.sleep(self.retry_delay)
                else:
                    self.stop.wait(self.retry_delay)
            for page in pending:
                check_cancel(self.stop)
                if self._process_page(
                    thread_id, page, payloads, cache=cache, failed=failed, min_replies=min_replies,
                ) == "ok":
                    fetched += 1
                    self._retried_ok += 1
                if page in payloads:
                    self._report_pages(len(payloads), "retry")
        check_cancel(self.stop)
        return fetched

    def _assemble(
        self,
        thread_id: int,
        payloads: dict[int, dict],
        *,
        cache: ThreadCache,
        reason: str,
        pages_reused: int = 0,
        pages_fetched: int = 0,
        previous_reply_count: int | None = None,
        previous_post_ids: set[str] | None = None,
        failed_pages: set[int] | None = None,
        empty_page: int | None = None,
        preserve_cache: bool = False,
        page_count: int = 0,
        requested_pages: int = 0,
    ) -> CachedThread:
        """按页合并楼层，更新缓存状态并报告缺页。

        已知楼层的指纹变化计为编辑，首次出现的楼层计为新增。page_count 包含以往
        已知的页数，requested_pages 是本次请求范围，用于区分主动限页和提前中断。
        """
        check_cancel(self.stop)
        posts: list[Post] = []
        title = ""
        po_hash = ""
        reply_count = 0
        last_page = max(payloads) if payloads else 1
        conflicting_pages = 0

        previous_ids = previous_post_ids or set()

        new_posts = 0
        edited_posts = 0
        fingerprints: dict[str, str] = {}
        page_replies = []

        for page in sorted(payloads):
            check_cancel(self.stop)
            payload = payloads[page]
            parsed = self._adapter.parse_thread_page(payload, page)
            if page == 1:
                title = parsed["title"]
                po_hash = parsed["po_hash"] or ""
                reply_count = self._adapter.reply_count(payload)
                if self._adapter.name == "xdao" and reply_count >= cache.reply_count > 0:
                    conflicting_pages = cache.conflicting_pages
            elif self._adapter.name == "xdao" and (
                page == last_page or self._adapter.reply_count(payload) == reply_count
            ):
                # 隐藏回复也计入总数，只比较页面声明的页数，不按可见楼层数推算。
                conflicting_pages = max(conflicting_pages, self._adapter.page_count(payload))
            before = len(posts)
            for post in parsed["posts"]:
                check_cancel(self.stop)
                key = str(post.id)
                if key in fingerprints:
                    continue  # 主帖以本次首页为准，避免旧缓存覆盖新指纹。
                fingerprints[key] = post_fingerprint(post)
                post.page = page
                posts.append(post)
            if self._adapter.name == "xdao" and self.use_cache:
                page_replies.append([p.id for p in posts[before:] if p.id != thread_id])

        # 校验末页或补抓可能替换过页面。按最终内容截取，缓存仍使用完整页面及指纹。
        selected = self._post_limit.select(posts)
        reached = bool(self._post_limit and selected and (
            len(selected) < len(posts) or self._post_limit.reached(len(selected), selected[-1].id)
        ))
        for post in selected:
            key = str(post.id)
            if key not in previous_ids:
                new_posts += 1
            elif cache.fingerprints.get(key) != fingerprints[key]:
                edited_posts += 1

        meta = ThreadMeta(
            thread_id=thread_id,
            title=title,
            po_hash=po_hash,
            reply_count=reply_count,
            page=1,
            pages=max(1, last_page),
            site=self._adapter.name,
        )
        changed = bool(pages_fetched) or edited_posts > 0

        if previous_reply_count is not None and reply_count > previous_reply_count:
            changed = True

        missing = sorted(failed_pages or ())
        if conflicting_pages <= page_count:
            conflicting_pages = 0
        if (not missing and not conflicting_pages and last_page == page_count
                and self._previous_export and self._previous_export.missing_floors(reply_count, fingerprints)):
            raise XdaoError("总回复数未减少，但部分旧楼层未返回。已保留原文件，下次检查时会重试。")
        # 导出时保留缺页后的有效内容，缓存只记录从首页开始的连续范围。
        contiguous = min(last_page, missing[0] - 1) if missing else last_page
        # 读缓存时已剔除损坏、重复和因删帖失效的范围。更新旧末页失败时，
        # 保留原有完整快照，下次根据旧页的回复数和页数重新判断是否需要补抓。
        keep_previous = preserve_cache or (bool(missing) and contiguous < cache.pages)
        reported_pages = self._adapter.page_count(payloads[1])
        homepage_underreports = bool(self._post_limit and reported_pages < page_count)
        if homepage_underreports and cache.pages:
            keep_previous = True
        # 未读完新增页面时，保留跨页前的记录，供下次完整抓取时复核旧末页。
        if self._growth_page and (missing or requested_pages < page_count):
            keep_previous = True
        check_cancel(self.stop)
        if self.use_cache and not keep_previous:
            if previous_reply_count is not None:
                cache.store_page(1, payloads[1])
            check_cancel(self.stop)
            cache.reply_count = reply_count
            cache.declared_pages = page_count
            cache.conflicting_pages = conflicting_pages
            if cache.write_error:
                cache.pages = 0
                cache.last_page_hash = ""
                cache.last_page_count = 0
            elif contiguous >= cache.pages:
                # 主动限页时不覆盖更长的缓存和它的末页校验信息。
                cache.pages = contiguous
                cache.last_page_hash = ThreadCache.hash_payload(payloads[contiguous])
                cache.last_page_count = contiguous
            cache.last_fetch_at = time.time()
            if self._adapter.name == "xdao" and not missing and not conflicting_pages and not cache.write_error:
                if last_page == page_count:
                    if cache.recheck_gap is None:
                        cache.recheck_gap = self._growth_gap
                    if cache.recheck_gap is not None and reply_count - (len(posts) - 1) <= cache.recheck_gap:
                        cache.recheck_gap = None
                cache.page_replies[:last_page] = page_replies
                if last_page == len(cache.page_replies):
                    cache.indexed_reply_count = reply_count
            cache.fingerprints.update(fingerprints)
            cache.save()

        if cache.fetch_error:
            cache.write_error = (
                f"无法写入缓存目录 {self.cache_dir}（{cache.fetch_error}）。"
                "本次抓取无法保存断点续传记录，请在「设置 → 缓存」中选择可写的目录。"
            )

        # 写入失败的提示优先于目录变更说明。
        warning = cache.write_error or self.cache_note

        truncated = bool(missing) or (not reached and (last_page < page_count or bool(conflicting_pages)))
        retry_note = ""
        if truncated:
            retry_note = self._recovery_note(
                missing, empty_page=empty_page, last_page=last_page,
                page_count=reported_pages if homepage_underreports else page_count,
                requested_pages=self._page_cap, cache_available=self.use_cache and not cache.write_error,
                conflicting_pages=conflicting_pages,
                previous_pages=page_count if homepage_underreports else 0,
            )
        elif self._retried_ok:
            retry_note = f"补抓成功，共恢复 {self._retried_ok} 页。"

        check_cancel(self.stop)
        return CachedThread(
            meta=meta,
            posts=selected,
            limit_note=self._post_limit.note(selected, reached),
            from_cache=pages_fetched == 0,
            changed=changed,
            reason=reason,
            pages_fetched=pages_fetched,
            pages_reused=pages_reused,
            new_posts=new_posts,
            edited_posts=edited_posts,
            cache_warning=warning,
            failed_pages=missing,
            retry_note=retry_note,
            truncated=truncated,
            suggest_login=truncated and self._suggest_login,
        )

    @property
    def _suggest_login(self) -> bool:
        return (self._adapter.name == "xdao" and bool(self._repeated_pages)
                and min(self._repeated_pages) > _XDAO_PAGE_BOUNDARY)

    def _recovery_note(
        self, missing: list[int], *, empty_page: int | None, last_page: int,
        page_count: int, requested_pages: int, cache_available: bool, conflicting_pages: int = 0,
        previous_pages: int = 0,
    ) -> str:
        """区分实际失败、提前结束和主动限页，说明本次保留的范围及重试方式。"""
        notes = []
        if self._repeated_pages:
            page = min(self._repeated_pages)
            original = self._repeated_pages[page]
            if self._adapter.name == "xdao":
                notes.append(f"第 {page} 页的回复全部重复，没有新增楼层。")
            else:
                notes.append(f"第 {page} 页与第 {original} 页的回复完全重复。")
            if self._suggest_login:
                notes.append("请尝试在应用内重新登录 X 岛，并在同一窗口重试。常用浏览器和应用的登录状态相互独立。")
        if empty_page:
            notes.append(f"第 {empty_page} 页未返回回复，抓取提前结束。")
        failed = [p for p in missing if p not in self._repeated_pages and p != empty_page]
        if failed:
            shown = "、".join(str(p) for p in failed[:8])
            more = f"等 {len(failed)} 页" if len(failed) > 8 else ""
            detail = f"（最近一次失败原因：{self._last_page_error}）" if self._last_page_error else ""
            outcome = f"补抓 {self.retry_attempts} 次仍未成功" if self.retry_attempts else "抓取失败（补抓 0 次）"
            notes.append(f"第 {shown} 页{more}{outcome}{detail}。")

        if previous_pages:
            notes.append(
                f"首页显示共 {page_count} 页，此串此前有 {previous_pages} 页。"
                f"总页数不一致，本次只抓到第 {last_page} 页。"
            )
        elif conflicting_pages:
            notes.append(
                f"首页显示共 {page_count} 页，后续页面曾显示共 {conflicting_pages} 页。"
                f"总页数不一致，本次只抓到第 {last_page} 页。"
            )
        elif missing and last_page > missing[0]:
            notes.append(f"首页显示共 {page_count} 页，缺页后的有效内容已保留至第 {last_page} 页。")
        else:
            notes.append(f"首页显示共 {page_count} 页，本次只抓到第 {last_page} 页。")
        if requested_pages < page_count:
            notes.append(f"本次页数上限为 {requested_pages} 页。")
            if page_count > SAFETY_MAX_PAGES:
                notes.append(f"默认安全上限为 {SAFETY_MAX_PAGES} 页（「最多页数」为 0 时生效），请核实总页数后调大「最多页数」。")
            else:
                notes.append("如需全部页面，请将「最多页数」设为 0。")
        cache_tip = "保留缓存，" if cache_available else ""
        notes.append(f"请{cache_tip}关闭「跳过已有」后重新导出。")
        return "".join(notes)
