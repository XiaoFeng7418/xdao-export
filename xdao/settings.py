"""本地配置：登录状态、导出偏好、网络选项与监控列表的持久化。

配置文件位置：``%APPDATA%\\xdao-export\\config.json``。
只保存 userhash 这类本地状态，不保存明文账号密码。
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from .theme_rules import PALETTE_NAMES, normalize_font_scale


APP_DIR_NAME = "xdao-export"

# 默认值集中在这里，便于界面展示与重置。
DEFAULT_TIMEOUT = 20.0
DEFAULT_RETRIES = 2
DEFAULT_THROTTLE = 0.08
DEFAULT_WATCH_INTERVAL = 300.0
# 同一个串两次桌面通知的最小间隔：监控每轮都可能报"有更新"，不节流会刷屏。
DEFAULT_NOTIFY_INTERVAL = 900.0
# 并行抓页的默认并发数：2 ＝ 两路并发下载。v0.21.21 时默认是 1（串行），
# v0.22.0 起改成 2：实测 79 页的串串行要 346.9 秒，其中绝大多数时间在等
# 服务器回话，两路并发能省掉将近一半。真正做归一化的是 cache.normalize_page_workers。
DEFAULT_PAGE_WORKERS = 2
#: 配置文件结构版本。老配置没有这个键；``_apply`` 靠它做一次性迁移
#: （v0.22.0：把当年那个「默认 1」升级成新的默认 2，改动过的值不动）。
SCHEMA_VERSION = 2

# ---------- PDF 纸张 / 边距的默认值 ----------
# 这组默认值等价于 v0.7.0 的行为：跟随网页样式（纸张与页边距都交给浏览器）、
# 缩放 100%、打印背景、全部页码。老配置文件里没有这些键时必须落在这里，
# 少一项都会改变老用户的成品外观。
DEFAULT_PDF_PAPER = "default"
DEFAULT_PDF_ORIENTATION = "portrait"
DEFAULT_PDF_MARGIN = "default"
DEFAULT_PDF_MARGIN_MM = ""
# 缩放存字符串：浮点写进 JSON 再读回来会出现 0.30000000000000004 这类尾数。
DEFAULT_PDF_SCALE = "1.0"
DEFAULT_PDF_BACKGROUND = True
DEFAULT_PDF_PAGE_RANGES = ""

# ---------- 导出范围的默认值 ----------
# 页数上限：0 表示不限。它与 xdao/cache.py 里那道安全阀（SAFETY_MAX_PAGES）
# 是两件事 —— 用户没填时仍然保留安全阀，填了更小的值就以用户填的为准。
DEFAULT_MAX_PAGES = 0
# 串号截止：空串表示不截止；「含它」的语义见 cache.filter_until_thread_id。
DEFAULT_UNTIL_THREAD_ID = ""

# ---------- 字号的默认值 ----------
# 导出成品的正文字号（px）。14 是 v0.15.0 之前写死在 xdao/exporters/html.py
# 里的值，**默认必须仍是它**：老配置里没有这个键，默认值一变，老用户升级后
# 成品的字号就跟着变（和 PDF 那组默认值同一个道理）。
DEFAULT_EXPORT_FONT_SIZE = 14
EXPORT_FONT_SIZE_MIN = 10
EXPORT_FONT_SIZE_MAX = 28
# 界面字号比例：1.0 ＝ xdao/theme.py 里各 SIZE_* 的原值。
DEFAULT_UI_FONT_SCALE = 1.0


def app_config_dir() -> Path:
    """用户配置目录。"""
    base = os.environ.get("APPDATA")
    if base:
        return Path(base) / APP_DIR_NAME
    return Path.home() / f".{APP_DIR_NAME}"


def _default_config_path() -> Path:
    # 优先存在用户自己的配置目录，避免污染程序目录。
    return app_config_dir() / "config.json"


# 并发替换同名文件在 Windows 上可能互相拒绝访问。配置写入很少，同进程串行提交。
_SAVE_LOCK = Lock()


def _copy_windows_dacl(source: Path, destination: Path) -> None:
    """写入登录信息前为临时文件保留原配置的访问权限及继承保护。"""
    import ctypes
    from ctypes import byref, wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    dacl = 0x04  # DACL_SECURITY_INFORMATION
    size = wintypes.DWORD()
    api.GetFileSecurityW(str(source), dacl, None, 0, byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(size.value)
    if not api.GetFileSecurityW(str(source), dacl, descriptor, size, byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    control, revision = wintypes.WORD(), wintypes.DWORD()
    if not api.GetSecurityDescriptorControl(descriptor, byref(control), byref(revision)):
        raise ctypes.WinError(ctypes.get_last_error())
    # 设置原本自动继承的 DACL 时还要标记 SE_DACL_AUTO_INHERIT_REQ，
    # 否则 Windows 可能清除 SE_DACL_AUTO_INHERITED。
    if control.value & 0x0400:
        if not api.SetSecurityDescriptorControl(descriptor, 0x0100, 0x0100):
            raise ctypes.WinError(ctypes.get_last_error())
    if control.value & 0x1000:  # SE_DACL_PROTECTED
        dacl |= 0x80000000  # PROTECTED_DACL_SECURITY_INFORMATION
    if not api.SetFileSecurityW(str(destination), wintypes.DWORD(dacl), descriptor):
        raise ctypes.WinError(ctypes.get_last_error())


def _write_config(path: Path, text: str) -> None:
    """在配置所在目录独占创建临时文件，写完关闭后再替换，保留符号链接。"""
    target = path.resolve()
    try:
        original = target.stat()
    except FileNotFoundError:
        original = None
    else:
        mode = original.st_mode
        # POSIX 只要求目录可写就能替换文件，不能因此覆盖只读配置或特殊文件。
        if not stat.S_ISREG(mode) or not mode & 0o222:
            raise PermissionError(target)
        # Windows 的 os.access 只检查只读属性。用不截断文件的方式确认有实际写权限。
        if os.name == "nt":
            os.close(os.open(target, os.O_WRONLY | os.O_BINARY))
        elif not os.access(target, os.W_OK):
            raise PermissionError(target)

    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent,
            prefix="xdao-", suffix=".tmp", delete=False,
        ) as handle:
            pending = Path(handle.name)
            if os.name == "nt" and original is not None:
                _copy_windows_dacl(target, pending)
            handle.write(text)
            handle.flush()
            if os.name == "posix" and original is not None:
                fd = handle.fileno()
                created = os.fstat(fd)
                if (original.st_uid, original.st_gid) != (created.st_uid, created.st_gid):
                    os.fchown(fd, original.st_uid, original.st_gid)
                os.fchmod(fd, original.st_mode & 0o777)
            os.fsync(handle.fileno())
        # Windows 上其他进程短暂读取配置就可能挡住替换。只重试这一小步，
        # 一直被占用仍按保存失败处理，不能退回直接覆盖。
        for attempt in range(4):
            try:
                os.replace(pending, target)
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 3:
                    raise
                time.sleep(0.005)
    except BaseException:
        if pending is not None:
            with suppress(OSError):
                pending.unlink()
        raise


@dataclass
class AppSettings:
    """用户配置。"""

    userhash: str | None = None
    output_dir: str | None = None

    # ---------- 网络 ----------
    proxy: str = ""
    timeout: float = DEFAULT_TIMEOUT
    retries: int = DEFAULT_RETRIES
    throttle: float = DEFAULT_THROTTLE
    # 并行抓页的并发数：1＝串行（默认，最稳）；2~6 会同时下几页。
    # 长串（几十页以上）快很多，但请求更密 —— 碰到限流时抓取层自动退回串行。
    page_workers: int = DEFAULT_PAGE_WORKERS

    # ---------- 导出偏好 ----------
    format_key: str = "html"
    scope: str = "all"
    filename_template: str = ""
    include_hashes: str = ""
    # EPUB 的图片处理方式：embed 内嵌 / url 仅链接 / drop 丢弃
    image_mode: str = "embed"
    # 导出 PDF 时使用的浏览器；留空表示自动探测 Chrome / Edge
    pdf_browser: str = ""

    # ---------- 导出范围 ----------
    # 每个串最多抓几页：0＝不限（仍受 cache.SAFETY_MAX_PAGES 那道安全阀约束）
    max_pages: int = DEFAULT_MAX_PAGES
    # 抓到该串号为止（**含它**）；空串＝不截止。串号从网址里解析。
    until_thread_id: str = DEFAULT_UNTIL_THREAD_ID

    # ---------- 字号 ----------
    # 导出成品的正文字号（px）：HTML / PDF / EPUB 读它；TXT 与 Markdown 是
    # 纯文本，没有字号可言（发布说明与界面提示里都这么写）。
    export_font_size: int = DEFAULT_EXPORT_FONT_SIZE
    # 界面字号比例（档位见 theme.FONT_SCALE_CHOICES），改完立刻重建界面生效。
    ui_font_scale: float = DEFAULT_UI_FONT_SCALE

    # ---------- 批量断点续跑 ----------
    # 打开后：成品同名文件已存在且非空，就跳过不重做（一次贴很多串、跑到一半断了
    # 可以接着跑）。只用于手动/命令行导出 —— 监控每轮就是要重新导出新回复，
    # 所以监控那条路不看这个开关。
    skip_existing: bool = False

    # ---------- 合并导出 ----------
    # 打开后：多个串导进同一个文件（HTML / TXT / Markdown / PDF 支持）。
    # 默认关闭 —— 不打开时行为与旧版逐字节一致（一个串一份文件）。
    merge_export: bool = False

    # ---------- PDF 纸张 / 页边距 ----------
    # 归一化全部交给 xdao/pdf_opts.py（界面与命令行同一套规则）；
    # 这里只负责持久化，坏值一律回落到上面那组默认值。
    pdf_paper: str = DEFAULT_PDF_PAPER
    pdf_orientation: str = DEFAULT_PDF_ORIENTATION
    pdf_margin: str = DEFAULT_PDF_MARGIN
    # 自定义页边距（毫米）；空串表示没设、用 pdf_margin 那个预设
    pdf_margin_mm: str = DEFAULT_PDF_MARGIN_MM
    pdf_scale: str = DEFAULT_PDF_SCALE
    pdf_background: bool = DEFAULT_PDF_BACKGROUND
    # 只导出这些页码，写法例如 "1-3,5"；空串表示全部
    pdf_page_ranges: str = DEFAULT_PDF_PAGE_RANGES

    # ---------- 缓存 ----------
    use_cache: bool = True
    cache_dir: str = ""

    # ---------- 监控 ----------
    watch_interval: float = DEFAULT_WATCH_INTERVAL
    verify_cached: bool = False
    watch_targets: list[dict] = field(default_factory=list)
    # 监控到更新时弹桌面通知；同一串的提醒间隔（秒），避免刷屏
    notify: bool = True
    notify_interval: float = DEFAULT_NOTIFY_INTERVAL

    # ---------- 界面 ----------
    # 配色：light / dark（见 theme_rules.PALETTE_NAMES）；不认识的取值回落到 light
    theme_name: str = "light"

    extra: dict = field(default_factory=dict)

    _path: Path = field(default_factory=_default_config_path, repr=False, compare=False)

    # ---------- 读写 ----------

    @classmethod
    def load(cls) -> "AppSettings":
        settings = cls()
        try:
            if settings._path.exists():
                data = json.loads(settings._path.read_text(encoding="utf-8"))
                settings._apply(data)
        except Exception:
            # 配置损坏时静默回退到默认值，不影响启动。
            pass
        return settings

    def _apply(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        self.userhash = data.get("userhash") or None
        self.output_dir = data.get("output_dir") or None
        self.proxy = str(data.get("proxy") or "")
        self.timeout = _as_float(data.get("timeout"), DEFAULT_TIMEOUT)
        self.retries = _as_int(data.get("retries"), DEFAULT_RETRIES)
        self.throttle = _as_float(data.get("throttle"), DEFAULT_THROTTLE)
        # 并行抓页：归一化上限在 cache 里（同一套规则给命令行、界面和配置用）。
        from .cache import PAGE_WORKERS_MIN, normalize_page_workers

        stored_workers = data.get("page_workers", DEFAULT_PAGE_WORKERS)
        if "schema" not in data and stored_workers in (None, "", PAGE_WORKERS_MIN):
            # v0.22.0 的一次性迁移：老配置里存着的那个 1 是**当年的默认值**
            # （v0.21.21 之前默认就是一页一页抓），不是用户特意选成串行的。
            # 跟着新默认走一次；被限流退回串行后界面会存 1，那时配置里已有
            # schema 键，就不会再被这条规则改回去。
            stored_workers = DEFAULT_PAGE_WORKERS
        self.page_workers = normalize_page_workers(stored_workers)
        self.format_key = str(data.get("format_key") or "html")
        self.scope = str(data.get("scope") or "all")
        self.filename_template = str(data.get("filename_template") or "")
        self.include_hashes = str(data.get("include_hashes") or "")
        image_mode = str(data.get("image_mode") or "embed")
        self.image_mode = (
            image_mode if image_mode in ("embed", "url", "drop", "folder") else "embed"
        )
        self.pdf_browser = str(data.get("pdf_browser") or "")
        # 页数上限：0 是合法值（＝不限），所以不能走 _as_int 的"非正数回落默认"。
        self.max_pages = _max_pages(data.get("max_pages"), DEFAULT_MAX_PAGES)
        self.until_thread_id = _until_thread_id(
            data.get("until_thread_id"), DEFAULT_UNTIL_THREAD_ID
        )
        # 字号：坏值一律回落默认（导出的默认值必须与老版本写死的 14px 一致）
        self.export_font_size = _export_font_size(
            data.get("export_font_size"), DEFAULT_EXPORT_FONT_SIZE
        )
        self.ui_font_scale = _ui_font_scale(
            data.get("ui_font_scale"), DEFAULT_UI_FONT_SCALE
        )
        # 老配置没有这个键 → 关闭（默认行为与以前一致：总是重新导出）
        self.skip_existing = _as_bool(data.get("skip_existing"), False)
        self.merge_export = _as_bool(data.get("merge_export"), False)
        # 逐字段解析：老配置没有这些键 → 取默认值（＝ v0.7.0 的成品外观）；
        # 有键但值坏 → 同样回落默认，绝不让读配置抛异常。
        self.pdf_paper = _pdf_choice(data.get("pdf_paper"), DEFAULT_PDF_PAPER, "normalize_paper")
        self.pdf_orientation = _pdf_choice(
            data.get("pdf_orientation"), DEFAULT_PDF_ORIENTATION, "normalize_orientation"
        )
        self.pdf_margin = _pdf_choice(
            data.get("pdf_margin"), DEFAULT_PDF_MARGIN, "normalize_margin"
        )
        self.pdf_margin_mm = _pdf_margin_mm(data.get("pdf_margin_mm"), DEFAULT_PDF_MARGIN_MM)
        self.pdf_scale = _pdf_scale(data.get("pdf_scale"), DEFAULT_PDF_SCALE)
        self.pdf_background = _as_bool(data.get("pdf_background"), DEFAULT_PDF_BACKGROUND)
        self.pdf_page_ranges = _pdf_page_ranges(
            data.get("pdf_page_ranges"), DEFAULT_PDF_PAGE_RANGES
        )
        self.use_cache = bool(data.get("use_cache", True))
        self.cache_dir = str(data.get("cache_dir") or "")
        self.watch_interval = _as_float(data.get("watch_interval"), DEFAULT_WATCH_INTERVAL)
        self.verify_cached = bool(data.get("verify_cached", False))
        raw_targets = data.get("watch_targets")
        if isinstance(raw_targets, list):
            self.watch_targets = [t for t in raw_targets if isinstance(t, dict)]
        self.notify = bool(data.get("notify", True))
        self.notify_interval = _as_float(
            data.get("notify_interval"), DEFAULT_NOTIFY_INTERVAL
        )
        # 配色的合法值由 theme_rules.PALETTE_NAMES 说了算；写了不认识的名字就当没写，
        # 免得界面上出现一个空白选项。
        theme_name = str(data.get("theme") or "light")
        self.theme_name = theme_name if theme_name in PALETTE_NAMES else "light"
        self.extra = data.get("extra") or {}

    def save(self) -> bool:
        """把设置写进配置文件；写成功 ``True``，写不进去 ``False``（v0.13.53）。

        返回保存结果的原因是：以前这里是 ``except Exception: pass`` —— 写失败也
        一声不响，界面照着报「登录成功，饼干已保存。」。2026-10-11 实际运行中就出现了
        这种自相矛盾：日志说保存成功，``config.json`` 的修改时间却停在两周前、里面
        ``userhash`` 是空的，重启程序还得重新登录。写不进去是环境问题（目录没有写
        权限、被安全软件拦、程序放在受限目录里），但**必须让调用方有机会说出来**。
        """
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "schema": SCHEMA_VERSION,
                "userhash": self.userhash,
                "output_dir": self.output_dir,
                "proxy": self.proxy,
                "timeout": self.timeout,
                "retries": self.retries,
                "throttle": self.throttle,
                "page_workers": self.page_workers,
                "format_key": self.format_key,
                "scope": self.scope,
                "filename_template": self.filename_template,
                "include_hashes": self.include_hashes,
                "image_mode": self.image_mode,
                "pdf_browser": self.pdf_browser,
                "max_pages": self.max_pages,
                "until_thread_id": self.until_thread_id,
                "export_font_size": self.export_font_size,
                "ui_font_scale": self.ui_font_scale,
                "skip_existing": bool(self.skip_existing),
                "merge_export": bool(self.merge_export),
                "pdf_paper": self.pdf_paper,
                "pdf_orientation": self.pdf_orientation,
                "pdf_margin": self.pdf_margin,
                "pdf_margin_mm": self.pdf_margin_mm,
                "pdf_scale": self.pdf_scale,
                "pdf_background": self.pdf_background,
                "pdf_page_ranges": self.pdf_page_ranges,
                "use_cache": self.use_cache,
                "cache_dir": self.cache_dir,
                "watch_interval": self.watch_interval,
                "verify_cached": self.verify_cached,
                "watch_targets": list(self.watch_targets),
                "notify": self.notify,
                "notify_interval": self.notify_interval,
                "theme": self.theme_name,
                "extra": self.extra,
            }
            text = json.dumps(data, ensure_ascii=False, indent=2)
            with _SAVE_LOCK:
                _write_config(self._path, text)
        except Exception:
            # 保存失败不该把程序崩掉，但要把结果交给调用方去告诉用户。
            return False
        return True

    # ---------- 便捷方法 ----------

    @property
    def config_path(self) -> Path:
        return self._path

    def resolved_cache_dir(self, output_dir: Path | str | None = None) -> Path:
        """实际使用的缓存目录：显式设置优先，其次跟随导出目录，最后回落到配置目录。"""
        from .cache import default_cache_dir

        if self.cache_dir.strip():
            return Path(self.cache_dir.strip())
        if output_dir:
            return Path(output_dir) / ".cache"
        return default_cache_dir()

    def parse_hashes(self, raw: str | None = None) -> list[str]:
        """把「饼干筛选」文本框解析成列表，支持逗号、空格、换行分隔。"""
        text = self.include_hashes if raw is None else raw
        parts = [p.strip() for p in str(text or "").replace(",", " ").split()]
        seen: set[str] = set()
        result: list[str] = []
        for part in parts:
            if part and part not in seen:
                seen.add(part)
                result.append(part)
        return result


def _as_float(value, fallback: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return fallback
    return result if result > 0 else fallback


def _as_int(value, fallback: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return fallback
    return result if result >= 0 else fallback


def _max_pages(value, fallback: int) -> int:
    """页数上限：认不出来的值回落默认；负数当坏值。

    0 是**合法值**（＝不限页数），所以不能借用 ``_as_int`` 那套"非正数回落"的
    写法 —— 借了就会把用户特意填的 0 悄悄换成默认值。
    """
    try:
        result = int(value)
    except (TypeError, ValueError):
        return fallback
    return result if result >= 0 else fallback


def _until_thread_id(value, fallback: str) -> str:
    """串号截止：只认能解析出串号的写法（网址或纯数字），其余回落默认（空串＝不截止）。

    存的是用户写的那串原文（网址原样留着），解析交给
    :func:`xdao.cache.parse_thread_id`；这里借它来判"这值坏没坏"，
    不另外实现一套解析规则。
    """
    text = str(value if value is not None else "").strip()
    # 0 / "0" 不是串号（parse_thread_id 那边也把 0 当无效）：配置里手写成 0 时
    # 按"没填"处理，免得存下一个 "0" 让截止逻辑去比一个不存在的串号。
    if not text or text == "0":
        return fallback
    try:
        from .cache import parse_thread_id

        thread_id = parse_thread_id(text)
    except Exception:  # noqa: BLE001 —— 解析模块出问题也不该让读配置失败
        return fallback
    return text if thread_id is not None else fallback


def _export_font_size(value, fallback: int) -> int:
    """导出成品的正文字号：整数，且收在 ``EXPORT_FONT_SIZE_MIN~MAX`` 之间。

    坏值（非数字、0、负数、超出范围）一律回落默认 —— 默认必须是 14，理由见
    ``DEFAULT_EXPORT_FONT_SIZE`` 那段注释。
    """
    try:
        result = int(value)
    except (TypeError, ValueError):
        return fallback
    if not EXPORT_FONT_SIZE_MIN <= result <= EXPORT_FONT_SIZE_MAX:
        return fallback
    return result


def _ui_font_scale(value, fallback: float) -> float:
    """界面字号比例：收口交给 :func:`xdao.theme_rules.normalize_font_scale`。

    那边已经有 0.7~2.0 的上下限与「认不出来就回落」的规则，这里不重写一份。
    """
    return normalize_font_scale(value, fallback)


def _as_bool(value, fallback: bool) -> bool:
    """宽容地读布尔项。

    JSON 里本该是 true/false，但配置是纯文本、用户会手改，所以 "0"/"否"
    这类写法也认。认不出来（含空串）时回落到 fallback。
    """
    if value is None:
        return fallback
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "是", "开"):
        return True
    if text in ("0", "false", "no", "off", "否", "关"):
        return False
    return fallback


def _pdf_normalizer(name: str):
    """取 :mod:`xdao.pdf_opts` 里的归一化函数；取不到就返回 None。

    归一化规则只有一套（pdf_opts），配置层不另写一遍 —— 但也绝不因为
    它取不到/抛异常就让读配置失败，那种情况按"坏值"处理即可。
    """
    try:
        from . import pdf_opts
    except Exception:  # noqa: BLE001 —— 归一化模块缺失不该挡住启动
        return None
    return getattr(pdf_opts, name, None)


def _pdf_choice(value, fallback: str, normalizer_name: str) -> str:
    """纸张 / 方向 / 页边距这类枚举项：认不出来一律回落默认值。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    normalize = _pdf_normalizer(normalizer_name)
    if normalize is None:
        return fallback
    try:
        normalized = normalize(text)
    except Exception:  # noqa: BLE001 —— 坏值回落默认，不许把异常抛给启动流程
        return fallback
    normalized_text = "" if normalized is None else str(normalized).strip()
    # normalize_* 遇到不认识的值时可能静默给回默认值：那和"坏值"同解。
    if not normalized_text or normalized_text == fallback:
        return fallback
    return normalized_text


def _pdf_margin_mm(value, fallback: str) -> str:
    """自定义页边距（毫米）：存字符串；非法值回落（空串＝没设）。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    try:
        from .pdf_opts import require_valid_pdf_options

        # margin="" 是「这一项没填」的哨兵：pdf_opts 里显式传 "default"
        # 会被当成「用户直接写了毫米数」而报错（pdf_opts.py:481-485）。
        options = require_valid_pdf_options(margin="", margin_mm=text)
    except Exception:  # noqa: BLE001
        return fallback
    if getattr(options, "margin_mm", None) is None:
        return fallback
    return text


def _pdf_scale(value, fallback: str) -> str:
    """缩放：存字符串避免浮点误差；非数字或越界一律回落默认。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    try:
        from .pdf_opts import SCALE_MAX, SCALE_MIN

        number = float(text)
    except Exception:  # noqa: BLE001
        return fallback
    # 先按写进来的原值判范围：normalize_scale 可能把越界值悄悄夹进区间，
    # 那样坏值就会伪装成合法值被存下来。
    if not (SCALE_MIN <= number <= SCALE_MAX):
        return fallback
    normalize = _pdf_normalizer("normalize_scale")
    if normalize is None:
        return fallback
    try:
        normalize(text)
    except Exception:  # noqa: BLE001
        return fallback
    return text


def _pdf_page_ranges(value, fallback: str) -> str:
    """页码范围（例如 "1-3,5"）：通过校验就保留原文，坏值回落空串。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    try:
        from .pdf_opts import require_valid_pdf_options

        # 同上：margin="" 表示「边距这一项没填」。
        options = require_valid_pdf_options(margin="", page_ranges=text)
    except Exception:  # noqa: BLE001 —— 页码写错不该让程序起不来
        return fallback
    normalized = getattr(options, "page_ranges", text)
    if isinstance(normalized, str) and normalized.strip():
        return normalized.strip()
    # 归一化结果不是字符串（例如已解析成集合）时，校验通过就保留用户原文。
    return text
