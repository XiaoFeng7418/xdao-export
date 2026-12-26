"""抓取与导出共用的取消机制。

调用方为每批导出创建一个 ``threading.Event``，通过其 ``set()`` 方法请求取消。
抓取、图片下载和渲染在可中断处调用 :func:`check`。调用方捕获 :class:`ExportCancelled` 并收尾。
"""

from __future__ import annotations

import threading


class ExportCancelled(Exception):
    """当前导出已取消。"""


def check(stop: threading.Event | None) -> None:
    """取消事件已设置时抛出 :class:`ExportCancelled`。stop 为 None 时跳过检查。"""
    if stop is not None and stop.is_set():
        raise ExportCancelled("导出已取消")
