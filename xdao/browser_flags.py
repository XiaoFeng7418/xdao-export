"""登录窗口和 PDF 导出共用的浏览器启动参数。

PyInstaller 打包版启动 Chrome 或 Edge 时，登录页可能空白，无头打印可能以
STATUS_BREAKPOINT（0x80000003）退出。兼容参数会关闭浏览器沙箱，削弱进程隔离，
仅用于打包版。源码运行时保留浏览器默认设置。
"""

from __future__ import annotations

import sys

FROZEN_EXTRA_FLAGS = ("--no-sandbox",)


def is_frozen() -> bool:
    """根据 PyInstaller 设置的 sys.frozen 判断运行环境。"""
    return bool(getattr(sys, "frozen", False))


def launch_flags(*, frozen: bool | None = None) -> list[str]:
    """返回独立的附加参数列表。省略 frozen 时按当前进程判断。"""
    if frozen is None:
        frozen = is_frozen()
    return list(FROZEN_EXTRA_FLAGS) if frozen else []
