"""供桌面工作区调用的本地解析接口。"""

from __future__ import annotations

from ..sites import resolve_thread_ref


def identify(value: str) -> dict | None:
    """仅返回站点和串号，避免将输入网址传回页面。"""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        ref = resolve_thread_ref(value)
    except ValueError:  # 部分 Unicode 数字通过 isdigit() 检查后仍无法转成整数。
        return None
    if not ref:
        return None
    return {"site": ref.site, "id": str(ref.thread_id)}
