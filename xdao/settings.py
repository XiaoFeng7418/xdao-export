"""保存登录状态、导出偏好、网络选项和监控列表。

Windows 默认使用 %APPDATA%\\xdao-export\\config.json。登录信息只保存 userhash。
"""

from __future__ import annotations

import json
import math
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

DEFAULT_TIMEOUT = 20.0
DEFAULT_RETRIES = 2
DEFAULT_THROTTLE = 0.08
DEFAULT_WATCH_INTERVAL = 300.0
MAX_WATCH_INTERVAL = 365 * 24 * 60 * 60
# 同一串两次桌面通知的最短间隔（秒）。
DEFAULT_NOTIFY_INTERVAL = 900.0
DEFAULT_PAGE_WORKERS = 2
#: _apply 通过 schema 字段区分需要迁移的旧配置。
SCHEMA_VERSION = 2

# 兼容旧版 PDF 输出，默认跟随网页纸张和页边距，按原比例打印全部页面及背景。
DEFAULT_PDF_PAPER = "default"
DEFAULT_PDF_ORIENTATION = "portrait"
DEFAULT_PDF_MARGIN = "default"
DEFAULT_PDF_MARGIN_MM = ""
# 缩放按字符串保存，避免浮点转换改变输入精度。
DEFAULT_PDF_SCALE = "1.0"
DEFAULT_PDF_BACKGROUND = True
DEFAULT_PDF_PAGE_RANGES = ""

# 0 使用 cache.SAFETY_MAX_PAGES，正整数可指定更小或更大的页数上限。
DEFAULT_MAX_PAGES = 0
# 串号上限包含指定串号，空字符串表示不限制。
DEFAULT_UNTIL_THREAD_ID = ""

# 旧配置未指定正文字号时，沿用 14 px 以保持导出版式。
DEFAULT_EXPORT_FONT_SIZE = 14
EXPORT_FONT_SIZE_MIN = 10
EXPORT_FONT_SIZE_MAX = 28
# 界面字号按主题中的基准字号缩放。
DEFAULT_UI_FONT_SCALE = 1.0


def app_config_dir() -> Path:
    """优先使用 APPDATA，未设置时使用用户主目录下的 .xdao-export。"""
    base = os.environ.get("APPDATA")
    if base:
        return Path(base) / APP_DIR_NAME
    return Path.home() / f".{APP_DIR_NAME}"


def _default_config_path() -> Path:
    return app_config_dir() / "config.json"


# 同一进程内串行保存，避免 Windows 并发替换同名文件时拒绝访问。
_SAVE_LOCK = Lock()


def _copy_windows_dacl(source: Path, destination: Path) -> None:
    """写入前为临时文件保留原文件的访问权限及继承保护。"""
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


def write_atomic_text(path: Path, text: str, *, newline: str | None = None) -> None:
    """在同一目录写完临时文件再替换原文件，保留原权限和符号链接。"""
    target = path.resolve()
    try:
        original = target.stat()
    except FileNotFoundError:
        original = None
    else:
        mode = original.st_mode
        # POSIX 只要求目录可写就能替换文件，不能因此覆盖只读文件或特殊文件。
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
            mode="w", encoding="utf-8", newline=newline, dir=target.parent,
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
        # Windows 上临时占用可能阻止替换。只重试原子替换，失败时保留原文件。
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

    # 网络
    proxy: str = ""
    timeout: float = DEFAULT_TIMEOUT
    retries: int = DEFAULT_RETRIES
    throttle: float = DEFAULT_THROTTLE
    # 1 表示串行。抓取层遇到限流时可退回串行。
    page_workers: int = DEFAULT_PAGE_WORKERS

    # 导出偏好
    format_key: str = "html"
    scope: str = "all"
    filename_template: str = ""
    include_hashes: str = ""
    # 图片可内嵌、保留链接或丢弃。HTML 和 Markdown 还支持单独保存到目录。
    image_mode: str = "embed"
    # PDF 浏览器路径留空时自动查找。
    pdf_browser: str = ""

    # 导出范围
    max_pages: int = DEFAULT_MAX_PAGES
    until_thread_id: str = DEFAULT_UNTIL_THREAD_ID
    until_floor: int = 0
    until_post_id: int = 0

    # 正文字号（px）仅用于 HTML、PDF 和 EPUB。
    export_font_size: int = DEFAULT_EXPORT_FONT_SIZE
    # 界面字号比例的可选值见 theme_rules.FONT_SCALE_CHOICES。
    ui_font_scale: float = DEFAULT_UI_FONT_SCALE

    # 手动和命令行导出可跳过已有的非空文件。监控需写入新回复，忽略此选项。
    skip_existing: bool = False
    # 仅在导出器支持合并时将多个串写入同一文件。
    merge_export: bool = False

    # PDF 选项与命令行共用 pdf_opts 的校验规则。
    pdf_paper: str = DEFAULT_PDF_PAPER
    pdf_orientation: str = DEFAULT_PDF_ORIENTATION
    pdf_margin: str = DEFAULT_PDF_MARGIN
    # 自定义页边距以毫米计，留空时使用 pdf_margin 预设。
    pdf_margin_mm: str = DEFAULT_PDF_MARGIN_MM
    pdf_scale: str = DEFAULT_PDF_SCALE
    pdf_background: bool = DEFAULT_PDF_BACKGROUND
    # 页码范围如 "1-3,5"，留空时导出全部页面。
    pdf_page_ranges: str = DEFAULT_PDF_PAGE_RANGES

    # 缓存
    use_cache: bool = True
    cache_dir: str = ""

    # 监控
    watch_interval: float = DEFAULT_WATCH_INTERVAL
    verify_cached: bool = False
    # 未识别的旧记录也要原样保留，以免修改其他偏好时丢失。
    watch_targets: list[object] = field(default_factory=list)
    notify: bool = True
    notify_interval: float = DEFAULT_NOTIFY_INTERVAL

    # 界面
    theme_name: str = "light"

    extra: dict = field(default_factory=dict)

    _path: Path = field(default_factory=_default_config_path, repr=False, compare=False)

    # dataclasses.replace 也必须保留读取失败状态，避免写回空白配置。
    load_failed: bool = field(default=False, repr=False, compare=False, kw_only=True)

    @classmethod
    def load(cls) -> "AppSettings":
        settings = cls()
        try:
            text = settings._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return settings
        except (OSError, UnicodeError):
            settings.load_failed = True
            return settings
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError
            settings._apply(data)
        except Exception:
            # 解析中断时丢弃已赋值的部分，仍可用默认设置启动。
            return cls(_path=settings._path, load_failed=True)
        return settings

    def _apply(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        for name in ("userhash", "output_dir"):
            value = data.get(name)
            if value is not None and (not isinstance(value, str) or "\x00" in value):
                self.load_failed = True
                value = None
            setattr(self, name, value if value and value.strip() else None)
        self.proxy = str(data.get("proxy") or "")
        self.timeout = _as_float(data.get("timeout"), DEFAULT_TIMEOUT)
        self.retries = _as_int(data.get("retries"), DEFAULT_RETRIES)
        self.throttle = _as_float(data.get("throttle"), DEFAULT_THROTTLE)
        from .cache import PAGE_WORKERS_MIN, normalize_page_workers

        stored_workers = data.get("page_workers", DEFAULT_PAGE_WORKERS)
        if "schema" not in data and stored_workers in (None, "", PAGE_WORKERS_MIN):
            # 无 schema 时将空值和旧默认值 1 迁移到当前默认值。
            # 保存后带有 schema，后续手动设置或限流回退得到的 1 会保留。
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
        self.max_pages = parse_max_pages(data.get("max_pages")) or DEFAULT_MAX_PAGES
        self.until_thread_id = _until_thread_id(
            data.get("until_thread_id"), DEFAULT_UNTIL_THREAD_ID
        )
        from .post_limit import parse_post_limit

        for key in ("until_floor", "until_post_id"):
            try:
                value = parse_post_limit(data.get(key), floor=key == "until_floor")
            except ValueError:
                value = 0
            setattr(self, key, value)
        self.export_font_size = _export_font_size(
            data.get("export_font_size"), DEFAULT_EXPORT_FONT_SIZE
        )
        self.ui_font_scale = _ui_font_scale(
            data.get("ui_font_scale"), DEFAULT_UI_FONT_SCALE
        )
        self.skip_existing = _as_bool(data.get("skip_existing"), False)
        self.merge_export = _as_bool(data.get("merge_export"), False)
        # 各项独立校验，缺失或无效的值不影响其他 PDF 设置。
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
        self.watch_interval = normalize_watch_interval(data.get("watch_interval"))
        self.verify_cached = bool(data.get("verify_cached", False))
        raw_targets = data.get("watch_targets", [])
        if isinstance(raw_targets, list):
            self.watch_targets = list(raw_targets)
        else:
            self.load_failed = True
        self.notify = bool(data.get("notify", True))
        self.notify_interval = _as_float(
            data.get("notify_interval"), DEFAULT_NOTIFY_INTERVAL
        )
        theme_name = str(data.get("theme") or "light")
        self.theme_name = theme_name if theme_name in PALETTE_NAMES else "light"
        extra = data.get("extra", {})
        if isinstance(extra, dict):
            self.extra = extra
        else:
            self.load_failed = True

    def save(self) -> bool:
        """返回配置是否写入成功，供调用方区分登录成功与登录信息已保存。"""
        if self.load_failed:
            return False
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
                "until_floor": self.until_floor,
                "until_post_id": self.until_post_id,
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
                write_atomic_text(self._path, text)
        except Exception:
            return False
        return True

    @property
    def config_path(self) -> Path:
        return self._path

    def resolved_cache_dir(self, output_dir: Path | str | None = None) -> Path:
        """依次选用指定缓存目录、导出目录下的 .cache 或应用默认缓存目录。"""
        from .cache import default_cache_dir

        if self.cache_dir.strip():
            return Path(self.cache_dir.strip())
        if output_dir:
            return Path(output_dir) / ".cache"
        return default_cache_dir()

    def parse_hashes(self, raw: str | None = None) -> list[str]:
        """按逗号或空白拆分筛选条件，去重并保留首次出现的顺序。"""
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
    except (TypeError, ValueError, OverflowError):
        return fallback
    return result if math.isfinite(result) and result > 0 else fallback


def normalize_watch_interval(value: object) -> float:
    """限制监控等待时间，避免计时器收到无穷大或超出系统范围的秒数。"""
    if isinstance(value, bool):
        return DEFAULT_WATCH_INTERVAL
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_WATCH_INTERVAL
    if not math.isfinite(seconds):
        return DEFAULT_WATCH_INTERVAL
    return min(float(MAX_WATCH_INTERVAL), max(15.0, seconds))


def _as_int(value, fallback: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return fallback
    return result if result >= 0 else fallback


def parse_max_pages(value: object) -> int | None:
    """只接受非负整数或十进制数字文本。0 表示默认上限，无效值返回 None。"""
    if type(value) is not int and not isinstance(value, str):
        return None
    from .sites import parse_thread_number

    try:
        return parse_thread_number(str(value).strip())
    except ValueError:
        return None


def _until_thread_id(value, fallback: str) -> str:
    """沿用界面的串号校验规则，空值、零和无效输入使用默认值。"""
    from .cache import until_thread_text

    try:
        return until_thread_text(value) or fallback
    except ValueError:
        return fallback


def _export_font_size(value, fallback: int) -> int:
    """校验正文字号。无效或超出范围时返回 fallback。"""
    try:
        result = int(value)
    except (TypeError, ValueError):
        return fallback
    if not EXPORT_FONT_SIZE_MIN <= result <= EXPORT_FONT_SIZE_MAX:
        return fallback
    return result


def _ui_font_scale(value, fallback: float) -> float:
    """按主题规则校验界面字号比例。"""
    return normalize_font_scale(value, fallback)


def _as_bool(value, fallback: bool) -> bool:
    """兼容 JSON 布尔值及手写的中英文开关值。空值或未知值返回 fallback。"""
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
    """获取 pdf_opts 中的归一化函数。模块或函数不可用时返回 None。"""
    try:
        from . import pdf_opts
    except Exception:  # noqa: BLE001  PDF 选项模块不可用时使用默认配置
        return None
    return getattr(pdf_opts, name, None)


def _pdf_choice(value, fallback: str, normalizer_name: str) -> str:
    """校验纸张、方向或页边距预设。无法识别时返回 fallback。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    normalize = _pdf_normalizer(normalizer_name)
    if normalize is None:
        return fallback
    try:
        normalized = normalize(text)
    except Exception:  # noqa: BLE001  单项校验失败不影响其他配置
        return fallback
    normalized_text = "" if normalized is None else str(normalized).strip()
    if not normalized_text or normalized_text == fallback:
        return fallback
    return normalized_text


def _pdf_margin_mm(value, fallback: str) -> str:
    """校验自定义页边距（毫米），保留有效的数值文本。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    try:
        from .pdf_opts import require_valid_pdf_options

        # 预设留空，单独校验毫米数。
        options = require_valid_pdf_options(margin="", margin_mm=text)
    except Exception:  # noqa: BLE001
        return fallback
    if getattr(options, "margin_mm", None) is None:
        return fallback
    return text


def _pdf_scale(value, fallback: str) -> str:
    """校验 PDF 缩放比例并保留原始数值文本。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    try:
        from .pdf_opts import SCALE_MAX, SCALE_MIN

        number = float(text)
    except Exception:  # noqa: BLE001
        return fallback
    # normalize_scale 会将越界值限制在边界上，需先检查原值。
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
    """返回规范化的页码范围。无效或未指定时返回 fallback。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    try:
        from .pdf_opts import require_valid_pdf_options

        options = require_valid_pdf_options(margin="", page_ranges=text)
    except Exception:  # noqa: BLE001  无效页码不影响其他配置
        return fallback
    normalized = getattr(options, "page_ranges", text)
    if isinstance(normalized, str) and normalized.strip():
        return normalized.strip()
    # 校验通过但未返回有效文本时，保留输入值。
    return text
