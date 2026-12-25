"""配置与界面共用的主题规则，不依赖 tkinter 或窗口状态。"""

from __future__ import annotations


PALETTE_NAMES = frozenset({"light", "dark"})

FONT_SCALE_CHOICES: tuple[tuple[str, float], ...] = (
    ("小", 0.85),
    ("标准", 1.0),
    ("大", 1.15),
    ("更大", 1.3),
    ("特大", 1.5),
)
FONT_SCALE_MIN = 0.7
FONT_SCALE_MAX = 2.0


def normalize_font_scale(value: object, fallback: float = 1.0) -> float:
    """将字号比例限制在 ``[FONT_SCALE_MIN, FONT_SCALE_MAX]``。

    解析失败或值为 NaN 时返回 fallback。
    """
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    if number != number:  # NaN
        return fallback
    return min(max(number, FONT_SCALE_MIN), FONT_SCALE_MAX)
