"""PDF 排版选项和浏览器打印参数。

读取配置时，未知选项使用默认值，越界的缩放和边距取最近的有效值。
需要向用户报告输入错误时，调用 require_valid_pdf_options。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# Page.printToPDF 的纸张宽高以英寸为单位。
PAPER_SIZES: dict[str, tuple[float, float]] = {
    "a4": (8.27, 11.69),
    "a3": (11.69, 16.54),
    "a5": (5.83, 8.27),
    "letter": (8.5, 11.0),
    "legal": (8.5, 14.0),
}

# 配置保存纸张键，界面显示对应的名称。
PAPER_LABELS = {
    "default": "跟随网页样式（推荐）",
    "a4": "A4（210×297mm）",
    "a3": "A3（297×420mm）",
    "a5": "A5（148×210mm）",
    "letter": "Letter（8.5×11in）",
    "legal": "Legal（8.5×14in）",
}

MARGIN_PRESETS = {
    "default": "跟随网页样式（推荐）",
    "none": "无边距",
    "narrow": "窄（10mm）",
    "normal": "普通（18mm）",
    "wide": "宽（25mm）",
}

MARGIN_PRESETS_MM = {"none": 0.0, "narrow": 10.0, "normal": 18.0, "wide": 25.0}

ORIENTATION_LABELS = {"portrait": "纵向", "landscape": "横向"}

SCALE_MIN, SCALE_MAX, SCALE_DEFAULT = 0.5, 2.0, 1.0

MARGIN_MM_MIN, MARGIN_MM_MAX = 0.0, 50.0
MM_PER_INCH = 25.4

# 支持单页、连续区间及其组合，如 1-3,5,7-9。
PAGE_RANGES_RE = re.compile(r"^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$")

DEFAULT_PAPER = "default"
DEFAULT_ORIENTATION = "portrait"
DEFAULT_MARGIN = "default"
DEFAULT_PAGE_RANGES = ""

# 兼容旧配置中用 default 表示未指定方向的写法。
_UNSET = "default"

PAPER_KEYS = (DEFAULT_PAPER, *PAPER_SIZES)
MARGIN_KEYS = tuple(MARGIN_PRESETS)

_PAPER_HELP = "纸张只支持 " + "/".join(PAPER_KEYS)
_ORIENTATION_HELP = "方向只支持 " + "/".join(ORIENTATION_LABELS)
_MARGIN_HELP = (
    "边距只支持 "
    + "/".join(MARGIN_KEYS)
    + f" 或 {MARGIN_MM_MIN:g}~{MARGIN_MM_MAX:g} 的毫米数"
)
_SCALE_HELP = f"缩放只支持 {SCALE_MIN}~{SCALE_MAX} 之间的数字（例如 1.2）"
_PAGES_HELP = "页码只能是 1-3,5,7-9 这样的写法"


def _key(value) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _plain_float(value) -> float | None:
    """空值、无效数字和 NaN 均返回 None。"""
    if _is_blank(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _as_bool(value, fallback: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return fallback
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "y", "t"):
            return True
        if text in ("0", "false", "no", "off", "n", "f", ""):
            return False
    return fallback


def _range_parts(text: str) -> list[tuple[int, int]] | None:
    """解析闭区间。页码从 1 开始，起始页不得大于结束页。"""
    if not PAGE_RANGES_RE.match(text):
        return None
    parts: list[tuple[int, int]] = []
    for chunk in text.split(","):
        start_text, dash, end_text = chunk.partition("-")
        start = int(start_text)
        if start < 1:
            return None
        if not dash:
            parts.append((start, start))
            continue
        end = int(end_text)
        if end < start:
            return None
        parts.append((start, end))
    return parts


def normalize_paper(value) -> str:
    """未知纸张沿用网页样式。"""
    key = _key(value)
    return key if key in PAPER_KEYS else DEFAULT_PAPER


def normalize_orientation(value) -> str:
    """无法识别的方向按纵向处理。"""
    key = _key(value)
    return key if key in ORIENTATION_LABELS else DEFAULT_ORIENTATION


def normalize_margin(value) -> str:
    """仅识别边距预设，毫米数由 _resolve_margin 处理。"""
    key = _key(value)
    return key if key in MARGIN_KEYS else DEFAULT_MARGIN


def normalize_scale(value) -> float:
    """将缩放倍数限制在允许范围内，输入无效时使用默认倍数。"""
    number = _plain_float(value)
    if number is None:
        return SCALE_DEFAULT
    return min(SCALE_MAX, max(SCALE_MIN, number))


def normalize_page_ranges(value) -> str:
    """移除空白并校验页码范围。空值或无效范围表示导出全文。"""
    if not isinstance(value, str):
        return DEFAULT_PAGE_RANGES
    text = "".join(value.split())
    if not text or _range_parts(text) is None:
        return DEFAULT_PAGE_RANGES
    return text


def clamp_margin_mm(value) -> float | None:
    """将自定义边距限制在允许范围内，输入无效时返回 None。"""
    number = _plain_float(value)
    if number is None:
        return None
    return min(MARGIN_MM_MAX, max(MARGIN_MM_MIN, number))


def _plain_margin_mm(value) -> float | None:
    if _is_blank(value):
        return None
    return clamp_margin_mm(value)


def _resolve_margin(margin, margin_mm) -> tuple[str, float | None]:
    """margin 可直接填写毫米数，同时指定 margin_mm 时以后者为准。"""
    key = normalize_margin(margin)
    custom = clamp_margin_mm(margin_mm)
    if custom is None and key == DEFAULT_MARGIN:
        custom = _plain_margin_mm(margin)
    return key, custom


def margin_inches(margin: str, margin_mm: float | None) -> float | None:
    """将边距换算为英寸。自定义毫米数优先于预设，None 表示沿用网页样式。"""
    custom = clamp_margin_mm(margin_mm)
    if custom is not None:
        return custom / MM_PER_INCH
    key = normalize_margin(margin)
    if key == DEFAULT_MARGIN:
        return None
    return MARGIN_PRESETS_MM[key] / MM_PER_INCH


def apply_page_ranges(pages: str, total: int) -> set[int] | None:
    """返回文档内选中的页码，首页为 1。

    未限定范围、范围无效或总页数未知时返回 None，调用方导出全文。
    有效范围完全超出文档时返回空集合。
    """
    try:
        total_pages = int(total)
    except (TypeError, ValueError):
        return None
    if total_pages <= 0:
        return None
    text = normalize_page_ranges(pages)
    if not text:
        return None
    parts = _range_parts(text)
    if parts is None:
        return None
    wanted: set[int] = set()
    for start, end in parts:
        wanted.update(range(start, end + 1))
    return {page for page in wanted if 1 <= page <= total_pages}


@dataclass(frozen=True)
class PdfOptions:
    """PDF 排版选项。创建时校正各字段，创建后只读。"""

    paper: str = DEFAULT_PAPER
    orientation: str = DEFAULT_ORIENTATION
    margin: str = DEFAULT_MARGIN
    margin_mm: float | None = None
    scale: float = SCALE_DEFAULT
    background: bool = True
    page_ranges: str = DEFAULT_PAGE_RANGES

    def __post_init__(self) -> None:
        object.__setattr__(self, "paper", normalize_paper(self.paper))
        object.__setattr__(self, "orientation", normalize_orientation(self.orientation))
        object.__setattr__(self, "margin", normalize_margin(self.margin))
        object.__setattr__(self, "margin_mm", clamp_margin_mm(self.margin_mm))
        object.__setattr__(self, "scale", normalize_scale(self.scale))
        object.__setattr__(self, "background", _as_bool(self.background))
        object.__setattr__(self, "page_ranges", normalize_page_ranges(self.page_ranges))

    @property
    def is_default(self) -> bool:
        """仅检查纸张、方向、边距和缩放，不考虑背景和页码范围。"""
        return (
            self.paper == DEFAULT_PAPER
            and self.orientation == DEFAULT_ORIENTATION
            and self.margin == DEFAULT_MARGIN
            and self.margin_mm is None
            and self.scale == SCALE_DEFAULT
        )

    @property
    def needs_cdp(self) -> bool:
        """修改排版、关闭背景或指定页码范围时，通过 CDP 调用 Page.printToPDF。"""
        return not self.is_default or not self.background or bool(self.page_ranges)

    def to_cdp_params(self) -> dict:
        """生成 Page.printToPDF 参数。

        preferCSSPageSize 会让网页的 @page 规则优先于指定纸张，
        因此只在使用默认纸张时启用。边距可独立设置。
        """
        params: dict = {}

        if self.paper != DEFAULT_PAPER:
            width, height = PAPER_SIZES[self.paper]
            if self.orientation == "landscape":
                width, height = height, width
            params["paperWidth"] = width
            params["paperHeight"] = height
        else:
            params["preferCSSPageSize"] = True
            # 未指定纸张时没有可交换的宽高，交给浏览器处理横向。
            if self.orientation == "landscape":
                params["landscape"] = True

        inches = margin_inches(self.margin, self.margin_mm)
        if inches is not None:
            params["marginTop"] = inches
            params["marginBottom"] = inches
            params["marginLeft"] = inches
            params["marginRight"] = inches

        if self.scale != SCALE_DEFAULT:
            params["scale"] = self.scale
        # 默认打印背景，保留深色主题下的文字对比度。
        params["printBackground"] = self.background
        if self.page_ranges:
            params["pageRanges"] = self.page_ranges
        return params

    def describe(self) -> str:
        """生成界面显示的排版摘要。"""
        parts: list[str] = []
        if self.paper != DEFAULT_PAPER:
            parts.append(f"{_paper_name(self.paper)} {ORIENTATION_LABELS[self.orientation]}")
        elif self.orientation != DEFAULT_ORIENTATION:
            parts.append(ORIENTATION_LABELS[self.orientation])
        if self.margin_mm is not None:
            parts.append(f"边距 {self.margin_mm:g}mm")
        elif self.margin == "none":
            parts.append(MARGIN_PRESETS["none"])
        elif self.margin != DEFAULT_MARGIN:
            parts.append(f"边距 {MARGIN_PRESETS[self.margin]}")
        if self.scale != SCALE_DEFAULT:
            parts.append(f"缩放 {round(self.scale * 100)}%")
        if not self.background:
            parts.append("不打印背景")
        if self.page_ranges:
            parts.append(f"页码 {self.page_ranges}")
        return " · ".join(parts) if parts else "跟随网页样式"

    @classmethod
    def from_settings(cls, settings) -> "PdfOptions":
        """读取 PDF 配置，缺失或为 None 的字段使用默认值。"""
        return from_values(
            paper=_attr(settings, "pdf_paper", DEFAULT_PAPER),
            orientation=_attr(settings, "pdf_orientation", DEFAULT_ORIENTATION),
            margin=_attr(settings, "pdf_margin", DEFAULT_MARGIN),
            margin_mm=_attr(settings, "pdf_margin_mm", None),
            scale=_attr(settings, "pdf_scale", SCALE_DEFAULT),
            background=_attr(settings, "pdf_background", True),
            page_ranges=_attr(settings, "pdf_page_ranges", DEFAULT_PAGE_RANGES),
        )


def _attr(obj, name: str, fallback):
    try:
        value = getattr(obj, name, fallback)
    except Exception:  # pragma: no cover
        return fallback
    return fallback if value is None else value


def _paper_name(paper: str) -> str:
    return PAPER_LABELS[paper].partition("（")[0]


def from_values(
    paper="default",
    orientation="portrait",
    margin="default",
    margin_mm=None,
    scale=1.0,
    background=True,
    page_ranges="",
) -> PdfOptions:
    """将配置值转换为 PDF 选项，支持在 margin 中直接填写毫米数。"""
    margin, margin_mm = _resolve_margin(margin, margin_mm)
    return PdfOptions(
        paper=normalize_paper(paper),
        orientation=normalize_orientation(orientation),
        margin=margin,
        margin_mm=margin_mm,
        scale=normalize_scale(scale),
        background=_as_bool(background),
        page_ranges=normalize_page_ranges(page_ranges),
    )


from_settings = PdfOptions.from_settings


class PdfOptionsError(Exception):
    """可直接向用户显示的 PDF 选项错误。"""


def _require_margin_number(value) -> float:
    """严格校验毫米数，超出范围时抛出 PdfOptionsError。"""
    number = _plain_float(value)
    if number is None or not MARGIN_MM_MIN <= number <= MARGIN_MM_MAX:
        raise PdfOptionsError(f"{_MARGIN_HELP}，收到 {value!r}")
    return number


def require_valid_pdf_options(
    paper="default",
    orientation="portrait",
    margin="default",
    margin_mm=None,
    scale=1.0,
    page_ranges="",
) -> PdfOptions:
    """校验 PDF 选项，输入无效时抛出 PdfOptionsError。

    空值使用默认设置。纸张、方向和边距也接受 default。
    边距可填写预设名或毫米数，单独指定的 margin_mm 优先。
    """
    paper_key = _key(paper)
    if paper_key and paper_key not in PAPER_KEYS:
        raise PdfOptionsError(f"{_PAPER_HELP}，收到 {paper!r}")

    orientation_key = _key(orientation)
    if orientation_key == _UNSET:
        orientation_key = ""
    if orientation_key and orientation_key not in ORIENTATION_LABELS:
        raise PdfOptionsError(f"{_ORIENTATION_HELP}，收到 {orientation!r}")

    margin_text = _key(margin)
    margin_number: float | None = None
    if margin_text in MARGIN_KEYS:
        margin_key = margin_text
    elif _is_blank(margin):
        margin_key = DEFAULT_MARGIN
    else:
        margin_key = DEFAULT_MARGIN
        margin_number = _require_margin_number(margin)

    mm_value = margin_number
    if not _is_blank(margin_mm):
        mm_value = _require_margin_number(margin_mm)

    scale_value = SCALE_DEFAULT
    if not _is_blank(scale):
        parsed = _plain_float(scale)
        if parsed is None or not SCALE_MIN <= parsed <= SCALE_MAX:
            raise PdfOptionsError(f"{_SCALE_HELP}，收到 {scale!r}")
        scale_value = parsed

    if not _is_blank(page_ranges) and not normalize_page_ranges(page_ranges):
        raise PdfOptionsError(f"{_PAGES_HELP}，收到 {page_ranges!r}")

    return PdfOptions(
        paper=paper_key or DEFAULT_PAPER,
        orientation=orientation_key or DEFAULT_ORIENTATION,
        margin=margin_key or DEFAULT_MARGIN,
        margin_mm=mm_value,
        scale=scale_value,
        page_ranges=normalize_page_ranges(page_ranges),
    )
