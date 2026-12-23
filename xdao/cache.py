"""串的本地缓存：页面级断点续传 + 增量更新。

设计要点：

- 每个串一个状态文件 ``<缓存目录>/threads/<串号>.json``，记录已抓到的页数、
  已知回复数、最后一页的指纹和各页帖子的简短指纹（用于发现被编辑的楼层）。
- 用首页确定本次范围，只读取范围内的缓存。增量抓取时补新页和可能变化的旧尾页；
  回复减少时楼层可能整体前移，重新抓取所需范围。
- 回复数不变且缓存完整时通常只请求首页。开启 verify_cached 后会再请求串末页
  校验编辑，不会越过用户设置的页数上限。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .cancel import ExportCancelled, check as check_cancel
from .client import Post, XdaoClient, XdaoError, reply_count
from .paths import OutputDirNotWritable, can_write_dir, ensure_writable
from .sites import get_site_adapter, resolve_thread_ref

# 缓存格式版本，结构不兼容时旧缓存自动失效。
CACHE_VERSION = 1
DEFAULT_CACHE_DIRNAME = ".cache"

#: 页数安全阀：调用方没给页数上限时最多抓这么多页。
#: 与「用户填的页数上限」是两件事 —— 用户上限更小时以用户上限为准，
#: 用户没填（0＝不限）时仍然保留这道阀，免得一个畸形的超长串被一把拉实际。
SAFETY_MAX_PAGES = 5000

# X 岛有时在请求后续页时持续返回第 100 页，且首页仍显示真实总页数。
_XDAO_PAGE_BOUNDARY = 100

#: 并行抓页的下限：``1`` 就是一页一页抓（串行）。
PAGE_WORKERS_MIN = 1
#: 并行抓页的默认并发数。v0.22.0 起从 1 调成 2：实测一个 79 页的串串行要
#: 346.9 秒、平均 4.4 秒一页，时间几乎全花在等服务器回话上，两路并发能砍掉
#: 大约一半等待。只开两路是刻意的克制 —— 站点的限流阈值谁也说不准，撞上
#: 限流时 ``_prefetch_pages`` 会当场退回串行（并且界面会把这次退回记下来）。
DEFAULT_PAGE_WORKERS = 2
#: 并行抓页的上限。再高对站点不友好，收益也早就被带宽和服务端延迟吃掉了。
PAGE_WORKERS_MAX = 6


def normalize_page_workers(value) -> int:
    """把「并行抓页数」归一化到 :data:`PAGE_WORKERS_MIN`..:data:`PAGE_WORKERS_MAX`。

    坏值（``None``、``"abc"``）一律回落成默认值；0 与负数收成 1，也就是串行 ——
    宁可慢一点，也不要因为配置里一个奇怪的值去打站点。
    """
    try:
        workers = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PAGE_WORKERS
    return max(PAGE_WORKERS_MIN, min(PAGE_WORKERS_MAX, workers))


#: ``_process_page`` 用来区分「这一页已经预取过」和「没有」的哨兵。
_MISSING = object()


def post_fingerprint(post: Post) -> str:
    """一条发言的内容指纹，用来判断楼层是否被编辑过。"""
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
    # Empty new fields retain the exact legacy X island fingerprint.
    if post.images or post.emoji:
        raw += "|" + json.dumps(
            {"images": [(image.url, image.ext) for image in post.images], "emoji": post.emoji},
            ensure_ascii=False, sort_keys=True,
        )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


@dataclass
class ThreadMeta:
    """从接口主页拿到、不含正文的元信息，用于判断是否有更新。"""

    thread_id: int
    title: str
    po_hash: str
    reply_count: int
    page: int = 1
    # fetch_meta 返回首页声明的总页数。fetch 返回本次保留的最大页号，中间缺页见 failed_pages。
    pages: int = 1
    site: str = "xdao"


@dataclass
class CachedThread:
    """缓存命中时的返回结果。"""

    meta: ThreadMeta
    posts: list[Post]
    from_cache: bool = True
    changed: bool = False
    reason: str = ""
    pages_fetched: int = 0
    pages_reused: int = 0
    new_posts: int = 0
    edited_posts: int = 0
    # 缓存不可写时的原因；非空说明这次抓取没有留下断点续传的成果。
    cache_warning: str = ""
    # 补抓之后依然没拿到内容的页号（升序）。非空表示这份产物是缺页的，
    # 调用方必须显式告诉用户，不能让缺页悄悄溜过去。
    failed_pages: list[int] = field(default_factory=list)
    # 补抓过程/缺页的一句话说明，供日志与界面显示；空串表示这次一次失败都没有。
    retry_note: str = ""
    # 产物是否明确不完整（缺页，或撞上页数上限没抓完）。界面据此给不同的提示。
    truncated: bool = False
    # 只在长串后续页持续返回旧回复时，向界面建议重新登录。
    suggest_login: bool = False

@dataclass
class ThreadCache:
    """某个串的缓存状态（内存中的一份副本，可读写磁盘）。"""

    cache_dir: Path
    thread_id: int
    reply_count: int = 0
    pages: int = 0
    last_page_hash: str = ""
    last_fetch_at: float = 0.0
    last_page_count: int = 0
    fingerprints: dict[str, str] = field(default_factory=dict)
    page_files: list[str] = field(default_factory=list)
    # 写缓存失败时记录原因，供界面提示；空表示一切正常。
    write_error: str = ""
    # 连缓存目录本身都没能建出来（例如目录权限只放开到上一级）。
    fetch_error: str = ""
    site: str = "xdao"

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

    # ---------- 读写 ----------

    def known_post_ids(self) -> set[str]:
        """缓存里已经见过的楼层 id 集合。"""
        return set(self.fingerprints)

    def load_page(self, page: int) -> dict | None:
        """读取某页的原始接口数据；不存在或损坏返回 None。"""
        path = self.page_path(page)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def contiguous_pages(self) -> int:
        """从第 1 页开始**连续**存在的页数。

        必须是"连续"：某一页抓失败时它两侧的页可能都已经落盘了，
        若只数"有没有页面文件"就会以为中间不缺页 —— 那样下次抓取会
        误判成"缓存完整"而少抓一截（实测过：第 4 页失败后紧接着的
        下一次导出会直接复用缺页的缓存）。
        """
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
            # 缓存写不进去不该中断导出，但必须让上层知道 ——
            # 否则用户会以为抓取成果已留存，下次重跑还得再抓一遍。
            detail = f"{type(exc).__name__}: {exc}"
            if not self.write_error:
                self.write_error = detail
            # 目录这一级就失败（而不是文件写失败）单独记一笔：
            # 「缓存目录本身用不了」和「某个文件写不动」给用户的建议不一样。
            if not self.fetch_error and isinstance(exc, PermissionError):
                self.fetch_error = detail

    @staticmethod
    def hash_payload(payload: dict) -> str:
        """整页指纹，用来判断服务器上的这一页是否变化。"""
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
        except (TypeError, ValueError):
            pass
        cache.last_page_hash = str(data.get("last_page_hash") or "")
        try:
            cache.last_fetch_at = float(data.get("last_fetch_at") or 0.0)
        except (TypeError, ValueError):
            cache.last_fetch_at = 0.0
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
        """清空该串的缓存（页面文件一并删除）。"""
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
        self.fingerprints.clear()
        self.last_page_hash = ""

    def describe(self) -> str:
        """给界面看的一行缓存说明。"""
        if not self.pages:
            return "无缓存"
        when = (
            time.strftime("%Y-%m-%d %H:%M", time.localtime(self.last_fetch_at))
            if self.last_fetch_at
            else "未知时间"
        )
        return f"已缓存 {self.pages} 页 · {self.reply_count} 条回复 · {when}"


def parse_reply_count(payload: dict) -> int:
    """从接口返回里稳妥地取出回复数（薄包装；真源在 :func:`xdao.client.reply_count`）。"""
    return reply_count(payload)


def default_cache_dir(base: Path | None = None) -> Path:
    """默认缓存目录：优先放用户配置目录，避免污染导出目录。"""
    import os

    if base is not None:
        return Path(base) / DEFAULT_CACHE_DIRNAME
    appdata = os.environ.get("APPDATA")
    root = Path(appdata) if appdata else Path.home() / ".config"
    return root / "xdao-export" / DEFAULT_CACHE_DIRNAME


def cache_dir_candidates(preferred: Path | str | None = None) -> list[Path]:
    """缓存目录的候选位置，按优先级排列。

    指定的位置永远排第一；后面是「用户配置目录 → 本地配置目录 → 系统临时目录」，
    用来在首选位置写不进去时顶上（只读的导出目录、受限的桌面环境等）。

    缓存只是加速手段，不该因为它写不进去就让整次导出失败 —— 换一个能写的地方继续，
    并把换了地方这件事告诉用户。
    """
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
    # 系统临时目录只是最后的备选；问不到就少一个候选，不耽误导出。
    # 打包版实测过它会在冻结环境里抛 FileNotFoundError（"No usable temporary
    # directory found in [...]"，v0.10.0 实际运行环境核验时撞上），而缓存目录的探测本来
    # 就允许「这一处写不进去就换下一处」——所以这里必须自己兜住，否则整次导出
    # 会跟着一起失败。
    try:
        add(Path(tempfile.gettempdir()) / "xdao-export" / DEFAULT_CACHE_DIRNAME)
    except Exception:
        pass
    return candidates


def resolve_cache_dir(preferred: Path | str | None = None) -> tuple[Path, str]:
    """挑一个真能写的缓存目录，返回 (目录, 备注)。

    首选能写就原样用它、备注为空；否则按候选顺序找第一个能写的，备注里说明
    换了地方、原位置不可用的原因。全都写不进去时返回首选位置和空备注，
    由调用方按原逻辑报错。
    """
    options = cache_dir_candidates(preferred)
    first = options[0]
    if can_write_dir(first):
        return first, ""
    for option in options[1:]:
        if can_write_dir(option):
            return option, (
                f"缓存目录 {first} 写不进去，本次改用 {option}。"
                "想固定下来可以在设置里改「缓存目录」。"
            )
    return first, ""


_THREAD_ID_RE = re.compile(r"(?:^|/t/|/thread/|/id/)(\d{3,})(?![0-9A-Za-z])")


def parse_thread_id(value: str | int | None) -> int | None:
    """从网址、纯数字字符串或整数中解析串号。

    ``"0"`` 与 ``"12345abc"`` 这类既不构成网址、也不是整段数字的输入一律当解析
    失败：以前 ``isdigit()`` 只拦字母、``^`` 前缀匹配又会把 ``"12345abc"`` 悄悄
    截成 12345，两种都会让用户拿着一个错的串号跑一趟。
    """
    if isinstance(value, bool):  # bool 是 int 的子类，单独挡掉
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    value = (value or "").strip()
    match = _THREAD_ID_RE.search(value)
    if match:
        return int(match.group(1))
    if value.isdigit():
        return int(value) if int(value) > 0 else None
    return None


def filter_until_thread_id(
    threads: list[str],
    until_thread_id: int | None,
) -> tuple[list[str], list[str]]:
    """按「串号截止」截取要导出的那些串。

    截止值是串号上限，不是清单的终止行。不论清单中是否出现该串号，
    都只跳过串号大于上限的条目。保留原顺序、等于上限的串和无法解析的条目。

    返回 ``(要导出的那些, 跳过的那些)``；``until_thread_id`` 为 ``None``
    （没填截止）时原样返回，一个串都不动。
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
    """带缓存的串抓取器。"""

    #: 某一页彻底抓不到时，隔多久重试（秒）。取一下就能连上的抖动，
    #: 靠这个等待躲过去；太长的等待会让用户以为程序卡死。
    RETRY_DELAY = 2.0
    #: 每一页最多补抓几轮（0 = 失败就停，即 v0.5.3 的行为）。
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
    ) -> None:
        self.site = site
        self._adapter = get_site_adapter("xdao")
        self._client = client
        self._progress = progress
        self.use_cache = use_cache
        # 用户在界面上点「取消导出」时，这里举起停止位；每抓一页、每次补抓前都会看一眼
        # （见 cancel.check）。None ＝ 不响应取消。
        self.stop = stop
        # 并行抓页的并发数：1＝串行（默认，行为与旧版一致）。
        self.page_workers = normalize_page_workers(page_workers)
        # 当前批次已经预先下载好的页（页号 → 接口原始 payload），由 _process_page 取用。
        self._prefetched: dict[int, object] = {}
        self._reply_pages: dict[tuple[int, ...], int] = {}
        self._reply_sources: dict[int, int] = {}
        self._previous_tail_ids: set[int] = set()
        self._repeated_pages: dict[int, int] = {}
        # 补抓次数/间隔可在构造时覆盖（测试里调成 0 或 0 秒，免得白等）。
        self.retry_attempts = (
            self.RETRY_ATTEMPTS if retry_attempts is None else max(0, int(retry_attempts))
        )
        self.retry_delay = self.RETRY_DELAY if retry_delay is None else max(0.0, float(retry_delay))
        # 最近一次页面抓取失败的原因（str 类接口错误 / 接口报错 / 非预期内容），
        # 供补抓失败后的说明文字使用。
        self._last_page_error = ""
        # 补抓救回来的页数（只在最后汇总时报告一次）。
        self._retried_ok = 0
        requested = Path(cache_dir) if cache_dir else default_cache_dir()
        # 缓存写不进去不该让整次导出失败：挑一个能写的位置继续，并把换了地方这件事
        # 记下来，由调用方在界面/日志里说明（cache_note 最终会并进 CachedThread.cache_warning）。
        self.cache_note = ""
        if use_cache:
            self.cache_dir, self.cache_note = resolve_cache_dir(requested)
        else:
            self.cache_dir = requested

    def _notify(self, message: str) -> None:
        if self._progress:
            self._progress(message)

    def _fetch_page(self, thread_id: int, page: int = 1):
        check_cancel(self.stop)
        result = self._adapter.fetch_page(self._client, thread_id, page)
        check_cancel(self.stop)
        return result

    # ---------- 元信息 ----------

    def fetch_meta(self, thread_id: int, site: str | None = None) -> ThreadMeta:
        """只取第 1 页，得到标题、PO 饼干和回复数（监控轮询用，代价最小）。"""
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

    # ---------- 抓取 ----------

    @staticmethod
    def _reply_ids(payload: dict) -> tuple[int, ...]:
        """每页都带主帖，只取回复编号。"""
        posts = payload.get("posts") or []
        try:
            ids = tuple(p.id if isinstance(p, Post) else int(p["id"]) for p in posts[1:])
        except (KeyError, TypeError, ValueError):
            return ()
        return ids if all(ids) else ()

    def _tail_ids(self, number: int, payload: dict) -> set[int]:
        """只比较末页独有的回复，避免混入前几页的旧 ID 后误判为增长。"""
        return {i for i in self._reply_ids(payload) if self._reply_sources.get(i, number) == number}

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

    def _read_cached_pages(
        self, cache: ThreadCache, first: dict, pages: int, requested_pages: int,
    ) -> dict[int, dict]:
        """只读请求范围内仍有效的页。失效的页交给普通补抓流程，保留原文件。"""
        replies = self._adapter.reply_count(first)
        if cache.pages > pages or cache.reply_count > replies:
            # 删帖可能使后面的回复整体前移，即使本次只导首页也要作废旧的连续范围。
            cache.pages = 0
            return {}

        cached = {}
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
            if number > 1:
                # 限页抓取或补抓失败后，串级计数可能已经更新，要看该页下载时的记录。
                old_pages = self._adapter.page_count(payload)
                if number == pages:
                    # 旧版本校验到编辑后可能只保存了新指纹，没有回写正文。
                    if (
                        cache.last_page_count == number and cache.last_page_hash
                        and cache.last_page_hash != ThreadCache.hash_payload(payload)
                    ):
                        cache.pages = number - 1
                        break
                    old_replies = self._adapter.reply_count(payload)
                    if old_pages != pages or old_replies != replies:
                        # 旧版末页完整但已过时，重抓失败时可保留上一次的快照。
                        if self._adapter.name == "xdao" and old_pages == pages and 0 < old_replies < replies:
                            self._previous_tail_ids = self._tail_ids(number, payload)
                        break
                elif len(posts) == 1 or (number == old_pages and len(posts) < len(first["posts"])):
                    # 跨页增长：原本未满的尾页可能刚刚填满，满页则不重复下载。
                    continue
                if self._record_replies(number, payload) is not None:
                    # 旧版本可能把同一页存成上百个成功页。仅保留可靠的前缀，
                    # 不删除原文件，让正常补抓逐页替换。
                    cache.pages = number - 1
                    break
            cached[number] = payload
        return cached

    def fetch(
        self,
        url_or_id: str,
        *,
        max_pages: int = SAFETY_MAX_PAGES,
        verify_cached: bool = False,
        site: str | None = None,
    ) -> CachedThread:
        """抓取（或从缓存取得）一个串的完整内容。

        verify_cached=True 时会重新抓取最终页并比对指纹，能发现老楼层被编辑；
        为 False 时在回复数没变的情况下一次请求都不多用。

        max_pages 是**总页数上限**（含第 1 页）：正数表示最多只抓这么多页，
        撞上就停手并把 ``truncated`` 置上（结果里 ``retry_note`` 会说明
        "只抓到第几页"）；``0`` 表示不限页数。参数默认值 5000 是这道安全阀
        原先的样子 —— 调用方要区分"用户填的上限"与"安全阀"，用户上限更小时
        就把更小的那个传进来，没填时照旧用默认值。
        """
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
        check_cancel(self.stop)

        # 抓一个长串可能要几分钟，靠的就是缓存能续上；所以先确认缓存目录可写，
        # 写不进去就当场停下说清楚，而不是让用户白抓一场。
        if self.use_cache:
            try:
                ensure_writable(self.cache_dir, kind="缓存")
            except OutputDirNotWritable as exc:
                raise XdaoError(
                    f"{exc}\n\n提示：不想用缓存可以关掉「使用本地缓存」，"
                    "或在设置里把缓存目录改到一个可写的位置。"
                ) from exc

        cache = ThreadCache.load(self.cache_dir, thread_id, site=self._adapter.name) if self.use_cache else ThreadCache(
            cache_dir=self.cache_dir, thread_id=thread_id, site=self._adapter.name
        )
        self._notify("正在获取第 1 页…")
        first = self._fetch_page(thread_id, 1)
        self._adapter.raise_for_error(first, thread_id)
        if not isinstance(first, dict):
            raise XdaoError(f"接口返回了非预期内容：{type(first).__name__}")

        reply_count = parse_reply_count(first)
        page_count = self._adapter.page_count(first)
        if (
            self._adapter.name == "xdao" and page_count == _XDAO_PAGE_BOUNDARY
            and cache.pages and reply_count >= cache.reply_count > 0
        ):
            # 上次可能只抓到了前 100 页，但首页记录过更长的总页数。回复未减少时，
            # 避免一次临时的分页限制覆盖旧快照；用户主动限页仍可读取所选范围。
            previous = cache.load_page(1) or {}
            known_pages = max(cache.pages, self._adapter.page_count(previous))
            if known_pages > page_count:
                if not 0 < max_pages <= page_count:
                    raise XdaoError(
                        f"此串之前有 {known_pages} 页，回复数未减少，但首页只显示 {page_count} 页。"
                        "已保留原缓存，请稍后重试。"
                    )
                page_count = known_pages
        self._record_replies(1, first)
        # 当前批次之前的已知楼层：用于区分"新增楼层"与"被编辑的老楼层"。
        previous_ids = cache.known_post_ids()

        # 先限页再读缓存、建下载队列。未指定上限时仍然遵守安全阀。
        requested_pages = min(page_count, max_pages if max_pages > 0 else SAFETY_MAX_PAGES)
        cached_pages = self._read_cached_pages(cache, first, page_count, requested_pages) if self.use_cache else {}
        if cached_pages and len(cached_pages) == requested_pages and cache.reply_count == reply_count:
            # 空尾页可能合法，也可能晚于首页更新。仅在仍可能有未见回复时顺带复查，
            # 不强求可见楼层数与首页计数相等（可能存在隐藏回复）。
            recheck_empty = (
                self._adapter.name == "xdao" and requested_pages == page_count and page_count > 1
                and len(cached_pages[page_count]["posts"]) == 1 and reply_count > len(self._reply_sources)
            )
            if requested_pages < page_count or not (verify_cached or recheck_empty):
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
            # 校验模式：重抓最终页，比对是否有楼层被编辑。
            if page_count in cached_pages and page_count > 1:
                self._notify(f"正在校验第 {page_count} 页是否有改动…")
                verification_error = "校验失败"
                try:
                    fresh_last = self._fetch_page(thread_id, page_count)
                    self._raise_if_error(fresh_last, thread_id)
                    if len(fresh_last.get("posts") or []) <= 1 and len(cached_pages[page_count]["posts"]) > 1:
                        verification_error = f"校验失败：第 {page_count} 页未返回回复"
                        raise XdaoError(verification_error)
                    if self._adapter.name == "xdao":
                        tail_ids = self._tail_ids(page_count, fresh_last)
                        if tail_ids and tail_ids < self._tail_ids(page_count, cached_pages[page_count]):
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
                filled_tail = int(recheck_empty and len(fresh_last["posts"]) > 1)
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
                reason="仅一页内容，已用最新数据刷新",
                pages_reused=len(payloads),
                previous_post_ids=previous_ids,
                page_count=page_count,
                requested_pages=requested_pages,
            )

        # ---- 需要向服务器补页 ----
        payloads: dict[int, dict] = {}
        reused = 0
        fetched = 0
        pages_to_fetch: list[int] = []
        # 第 1 页由当前批次的首页请求提供，组装时再与串状态一同保存。
        # 循环只走到 `requested_pages`（已被页数上限压过），这样第 2 页之后
        # 越界的页根本不会进队列；队列里也不会有"已经有的页"被重复请求。
        for page in range(2, requested_pages + 1):
            if page in cached_pages:
                # 只交出要抓范围内的缓存页：缓存里存着更多页（上次是另一条
                # 上限，或者上限没填）时，超出范围的页这一趟不能混进产物。
                payloads[page] = cached_pages[page]
                reused += 1
            else:
                pages_to_fetch.append(page)

        payloads[1] = first

        # 跨过第 100 页时，先单独检查需要下载的第一张后续页（通常是第 101 页）。
        # 通过后才并行下载其余页，避免一口气请求数百次相同的内容。
        probe = None
        if self._adapter.name == "xdao":
            probe = next((page for page in pages_to_fetch if page > _XDAO_PAGE_BOUNDARY), None)
        self._prefetched = {}
        if self.page_workers > 1:
            initial = [p for p in pages_to_fetch if p < probe] if probe else pages_to_fetch
            self._prefetch_pages(thread_id, initial)

        # 抓不下来的页先记进"重试队列"，不再像以前那样当场 break 把后面
        # 所有页一起丢掉。原因：接口偶发超时/限流/返回空壳时，旧行为会静默
        # 少抓一大截，用户拿到的产物缺页却看不出来。
        failed: set[int] = set()
        blocked = None
        empty_page = None
        for page in pages_to_fetch:
            check_cancel(self.stop)
            status = self._process_page(
                thread_id, page, payloads, cache=cache, failed=failed
            )
            if status == "ok":
                fetched += 1
            elif status == "end":
                if page not in payloads:
                    # 首页仍有后文却只返回主帖。保留正常空末页，异常空页必须标记缺页。
                    blocked = empty_page = page
                break
            elif page in self._repeated_pages or (probe and page in (_XDAO_PAGE_BOUNDARY, probe)):
                # 重复页和分页边界立即补抓；普通网络失败仍在第一遍结束后统一补抓。
                failed.discard(page)
                pending = {page}
                fetched += self._retry_failed_pages(
                    thread_id, page_count, payloads, cache=cache, failed=pending
                )
                if pending:
                    blocked = page
                    break
            if page == probe and self.page_workers > 1:
                self._prefetch_pages(thread_id, [p for p in pages_to_fetch if p > page])

        if failed and self.retry_attempts:
            fetched += self._retry_failed_pages(
                thread_id, page_count, payloads, cache=cache, failed=failed
            )

        if blocked is not None:
            failed.add(blocked)
        if self._repeated_pages:
            # 普通网络错误也可能直到最后补抓时才暴露出重复页。
            blocked = min(self._repeated_pages)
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
            page_count=page_count,
            requested_pages=requested_pages,
        )

    def _prefetch_pages(self, thread_id: int, pages: list[int]) -> None:
        """可选：并发把后面几页先下载下来，结果放进 ``self._prefetched``。

        只做"下载"这一步。解析、写缓存、判断"实际了"仍然由
        :meth:`_process_page` 按页号从小到大做 —— 顺序一乱，``end`` 的判断和
        缓存写入都会跟着错，所以这里宁可不图那点并行。

        默认两路（见 :data:`DEFAULT_PAGE_WORKERS`）。限制并发的依据是：并发会同时
        占几条连接，站点的限流阈值谁也说不准；出现限流就当场退回串行，别继续
        加压 —— 退回这件事还会被界面记下来，下次导出按串行走。
        """
        todo = [page for page in pages if page not in self._prefetched]
        if len(todo) < 2:
            return
        workers = min(self.page_workers, len(todo))
        total = len(todo)
        # 长串一抓就是几分钟，只在开头说一句「并行抓取 N 页」等于没进度；
        # 大约每十分之一报一次，既看得见在动，也不至于刷屏。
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
            except Exception as exc:  # noqa: BLE001 —— 单页失败留给串行那趟重试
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
                if done % step == 0 or done == total:
                    self._notify(f"并行抓取：已下好 {done}/{total} 页")
        if cancelled:
            raise ExportCancelled("导出已取消")
        if throttled:
            # 被限流了就别再并发：剩下的页改成一页一页抓，并说明降低并发的原因。
            self.page_workers = PAGE_WORKERS_MIN
            self._notify("刚才被服务器限流了，剩下的页改成一页一页抓。")

    def _process_page(
        self,
        thread_id: int,
        page: int,
        payloads: dict[int, dict],
        *,
        cache: ThreadCache,
        failed: set[int],
    ) -> str:
        """抓一页并解析，返回 ``"ok"`` / ``"fail"`` / ``"end"``。

        失败（``"fail"``）把页号丢进重试队列。只有主帖时返回 ``"end"``，
        调用方按本页是否写入 payloads 区分正常空末页与意外中断。
        """
        self._last_page_error = ""
        self._notify(f"正在抓取第 {page} 页…")
        raw = self._prefetched.pop(page, _MISSING)
        if raw is _MISSING:
            # 没预取到（没开并行，或者并行那趟把这一页漏了）：现抓。
            # 漏掉的页会在这里按原样重试一次，所以并行失败不会丢页。
            # 单页出错只记成失败页（后面还有补抓机会），不能让它掀翻整趟导出：
            # 以前这里没有 try，一页超时整串就抛出去了。
            try:
                raw = self._fetch_page(thread_id, page)
            except ExportCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 —— 单页失败要退回重试队列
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
        if page > 1 and len(parsed["posts"]) <= 1:
            # 新串末页可能只有主帖。若内容提前结束，或回复增长后原末页反而变空，
            # 不能用空壳覆盖缓存。删帖、损坏和重复页已在读缓存时缩短了 cache.pages。
            if not parsed["posts"] or page < self._adapter.page_count(payloads[1]) or page == cache.pages:
                return "end"
        # 首页已显示增长，但同一末页可能仍在返回旧快照。先补抓，防止把旧内容
        # 连同新计数写入缓存，导致下一轮只读首页且永远看不到新增回复。
        if self._previous_tail_ids and page == cache.pages:
            tail_ids = self._tail_ids(page, raw)
            if tail_ids and tail_ids <= self._previous_tail_ids:
                failed.add(page)
                self._last_page_error = "首页显示回复增加，末页仍只返回旧回复"
                return "fail"
        original = self._record_replies(page, raw)
        if original is not None:
            failed.add(page)
            self._repeated_pages[page] = original
            return "fail"
        self._repeated_pages.pop(page, None)
        payloads[page] = raw
        if self.use_cache:
            cache.store_page(page, raw)
        failed.discard(page)
        if page > 1 and len(parsed["posts"]) <= 1:
            # 只有主帖、没有回复，也说明后面没内容了。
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
    ) -> int:
        """补抓失败页，返回补上的页数。

        每一轮只等一次 ``retry_delay``：服务器忙时连着敲反而更糟。
        最后一轮仍失败的页留在 ``failed`` 里，由 :meth:`_assemble` 报到
        界面/日志上 —— 缺页这件事必须让用户看见。
        """
        fetched = 0
        for round_no in range(1, self.retry_attempts + 1):
            check_cancel(self.stop)
            pending = sorted(page for page in failed if page <= page_count)
            if not pending:
                break
            waiting = "、".join(str(page) for page in pending)
            self._notify(
                f"有 {len(pending)} 页没抓下来（第 {waiting} 页），"
                f"第 {round_no}/{self.retry_attempts} 次补抓…"
            )
            if self.retry_delay:
                time.sleep(self.retry_delay)
            for page in pending:
                if self._process_page(
                    thread_id, page, payloads, cache=cache, failed=failed
                ) == "ok":
                    fetched += 1
                    self._retried_ok += 1
        return fetched

    # ---------- 组装 ----------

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
        page_count: int = 0,
        requested_pages: int = 0,
    ) -> CachedThread:
        """把若干页原始数据合并成完整的串内容，并回写缓存状态。

        ``previous_post_ids`` 是当前批次抓取之前缓存里已有的楼层 id：
        只有"上次就有、这次指纹变了"才算被编辑，否则一律算新增楼层。
        ``failed_pages`` 是补抓之后仍然缺的页号，会原样带进结果里。
        ``page_count`` 是接口自称的总页数，``requested_pages`` 是**这一趟要抓到的
        页数**（总页数与用户页数上限里更小的那个）。两个一比较就知道这次的范围
        有没有被上限压过；再拿它和解析出来的最后一页比，``truncated``
        （产物是否明确不完整）就出来了。
        """
        posts: list[Post] = []
        title = ""
        po_hash = ""
        reply_count = 0
        last_page = max(payloads) if payloads else 1

        previous_ids = previous_post_ids or set()

        # 只在解析一次的同时统计新增/被编辑的楼层。
        new_posts = 0
        edited_posts = 0
        fingerprints: dict[str, str] = {}

        for page in sorted(payloads):
            payload = payloads[page]
            parsed = self._adapter.parse_thread_page(payload, page)
            if page == 1:
                title = parsed["title"]
                po_hash = parsed["po_hash"] or ""
                reply_count = self._adapter.reply_count(payload)
            for post in parsed["posts"]:
                key = str(post.id)
                if key in fingerprints:
                    continue  # 重复的主帖必须以新首页为准，旧中间页不能覆盖它的指纹。
                fingerprints[key] = post_fingerprint(post)
                if key in previous_ids:
                    if cache.fingerprints.get(key) != fingerprints[key]:
                        edited_posts += 1
                else:
                    new_posts += 1
                # 记录来源页，供缓存指纹使用。
                post.page = page
                posts.append(post)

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
        # 成品可以保留缺页后抓到的内容，缓存只能承诺从首页开始的连续范围。
        contiguous = min(last_page, missing[0] - 1) if missing else last_page
        # 读缓存时已剔除损坏、重复和因删帖失效的范围。更新旧末页失败时，
        # 保留原有完整快照，下次根据旧页的回复数和页数重新判断是否需要补抓。
        keep_previous = bool(missing) and contiguous < cache.pages
        if self.use_cache and not keep_previous:
            if previous_reply_count is not None:
                cache.store_page(1, payloads[1])
            cache.reply_count = reply_count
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
            cache.fingerprints.update(fingerprints)
            cache.save()

        if cache.fetch_error:
            # 缓存目录这一级就用不了：说清楚「这次没留下断点续传的成果」，
            # 并给出下一步（换缓存目录），别只说一句 PermissionError。
            cache.write_error = (
                f"{cache.fetch_error} —— 缓存目录 {self.cache_dir} 写不进去，"
                "这次抓取不会留下断点续传的成果；可以在「设置 → 缓存」里"
                "换一个能写的缓存目录（默认位置一般可用）。"
            )

        # 「换了缓存目录」这类说明要一直带着走；真正的写入失败优先显示。
        warning = cache.write_error or self.cache_note

        truncated = bool(missing) or last_page < page_count
        retry_note = ""
        if truncated:
            retry_note = self._recovery_note(
                missing, empty_page=empty_page, last_page=last_page, page_count=page_count,
                requested_pages=requested_pages, cache_available=self.use_cache and not cache.write_error,
            )
        elif self._retried_ok:
            retry_note = f"有 {self._retried_ok} 页第一次没抓下来，补抓成功。"

        return CachedThread(
            meta=meta,
            posts=posts,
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
        page_count: int, requested_pages: int, cache_available: bool,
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
            notes.append(f"第 {shown} 页{more}补抓 {self.retry_attempts} 次仍未成功{detail}。")

        if missing and last_page > missing[0]:
            notes.append(f"首页显示共 {page_count} 页，已保留缺页后成功抓到的内容，最后到第 {last_page} 页。")
        else:
            notes.append(f"首页显示共 {page_count} 页，这次只抓到第 {last_page} 页。")
        if requested_pages < page_count:
            notes.append(f"本次页数上限为 {requested_pages} 页。")
            if page_count > SAFETY_MAX_PAGES:
                notes.append(f"填 0 时默认安全上限为 {SAFETY_MAX_PAGES} 页，请核实总页数后调大「最多页数」。")
            else:
                notes.append("如需全部页面，请将「最多页数」设为 0。")
        cache_tip = "保留缓存，" if cache_available else ""
        notes.append(f"请{cache_tip}关闭「跳过已有」后再导一次。")
        return "".join(notes)
