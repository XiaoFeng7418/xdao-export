"""Windows DPI 感知和布局缩放。创建 Tk 窗口前调用 enable_dpi_awareness。

像素尺寸按系统比例缩放。Tk 会把以点为单位的字号换算成像素，无需重复缩放。
"""

from __future__ import annotations

import os

#: 手动指定缩放比例，如 ``1.25``。非空值无效时使用 ``1.0``。
SCALE_ENV = "XDAO_DPI_SCALE"
#: 非空时跳过 DPI 感知声明。
SKIP_ENV = "XDAO_NO_DPI_AWARE"

#: GetDeviceCaps 查询水平方向每英寸逻辑像素数的索引。
_LOGPIXELSX = 88


def enable_dpi_awareness() -> bool:
    """优先按显示器感知 DPI，旧系统则使用统一的系统 DPI。

    返回 ``True`` 仅表示调用没有抛出异常。进程已声明时可能返回
    ``E_ACCESSDENIED``，这里不检查返回码。
    """
    if os.name != "nt":
        return False
    if os.environ.get(SKIP_ENV):
        return False
    try:
        import ctypes

        # Windows 8.1 起支持 PROCESS_PER_MONITOR_DPI_AWARE。
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            return True
        except (AttributeError, OSError):
            pass
        ctypes.windll.user32.SetProcessDPIAware()
        return True
    except Exception:  # noqa: BLE001
        return False


def system_scale() -> float:
    """返回布局缩放比例，读取失败时使用 ``1.0``。

    系统值以 96 DPI 为基准，限制在 ``1.0`` 到 ``3.0``。
    ``XDAO_DPI_SCALE`` 优先于系统值，仅设 ``1.0`` 的下限。
    """
    override = os.environ.get(SCALE_ENV, "").strip()
    if override:
        try:
            value = float(override)
        except ValueError:
            value = 1.0
        return value if value >= 1.0 else 1.0
    if os.name != "nt":
        return 1.0
    try:
        import ctypes

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        dc = user32.GetDC(0)
        try:
            dpi = gdi32.GetDeviceCaps(dc, _LOGPIXELSX)
        finally:
            user32.ReleaseDC(0, dc)
        return max(1.0, min(3.0, float(dpi) / 96.0))
    except Exception:  # noqa: BLE001
        return 1.0


def describe(scale: float) -> str:
    """将缩放比例格式化为整数百分比。"""
    try:
        percent = int(round(float(scale) * 100))
    except (TypeError, ValueError):
        percent = 100
    return f"{percent}%"


__all__ = ["SCALE_ENV", "SKIP_ENV", "enable_dpi_awareness", "system_scale", "describe"]
