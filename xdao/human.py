"""图形界面和命令行共用的时长格式化工具，无需导入 Tk。"""

from __future__ import annotations


def duration(seconds: float) -> str:
    """用 round 将时长取整到秒，负值按零处理。满一小时后省略秒数。"""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return "0 秒"
    total = max(0, total)
    if total < 60:
        return f"{total} 秒"
    minutes, rest = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {rest} 秒" if rest else f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"


__all__ = ["duration"]
