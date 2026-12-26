"""导入 Windows 桌面模块时不加载渲染引擎。"""

import os


def probe_marker() -> str:
    """只有有效的诊断标记才可覆盖已保存的界面偏好。"""
    marker = os.environ.get("XDAO_DESKTOP_PROBE", "")
    return marker if len(marker) == 32 and marker.isascii() and marker.isalnum() else ""
