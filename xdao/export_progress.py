"""经典界面与桌面工作区共用的导出进度。"""

_PAGE_STAGES = {"fetch": "抓取中", "prefetch": "预取中", "cache": "读取缓存", "retry": "补抓中"}


def export_progress(index: int, count: int, done: int, total: int, stage: str) -> tuple[int, str]:
    """各串等权，当前串按页数推进。最后 1% 留到文件写完。"""
    if stage == "merge":
        return 99, "正在写入合并文件"
    if stage == "save":
        fraction = 1.0
        detail = "正在写入文件"
    else:
        fraction = done / total
        detail = f"{done}/{total} 页 · {_PAGE_STAGES[stage]}"
    percent = round(100 * (index - 1 + fraction) / count)
    return min(99, percent), detail
