"""Native frame colors for both Windows desktop hosts. No UI dependencies."""

from __future__ import annotations

#: DWM 窗口属性编号（dwmapi.h）。
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20  # Windows 10 2004（19041）起
_DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19  # Windows 10 1809～1909 用的旧编号
_DWMWA_WINDOW_CORNER_PREFERENCE = 33  # 以下四项从 Windows 11（22000）开始支持
_DWMWCP_ROUND = 2
_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
_WIN11_BUILD = 22000


def _colorref(color: str) -> int:
    """``#rrggbb`` → Win32 的 COLORREF（字节序是 0x00BBGGRR）。"""
    red, green, blue = (int(color[index:index + 2], 16) for index in (1, 3, 5))
    return red | (green << 8) | (blue << 16)


def style_frame(hwnd: int, build: int, *, is_dark: bool, bg: str, text: str, border: str) -> None:
    """Decorations are optional. Keep native resizing, snapping and title bar controls."""
    if not hwnd:
        return
    try:
        import ctypes
        from ctypes import wintypes

        set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        set_attribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
        set_attribute.restype = ctypes.c_long

        dark = wintypes.BOOL(is_dark)
        if set_attribute(hwnd, _DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), ctypes.sizeof(dark)):
            # 非 0 是失败的 HRESULT：旧版 Windows 10 只认旧编号。
            set_attribute(
                hwnd, _DWMWA_USE_IMMERSIVE_DARK_MODE_OLD, ctypes.byref(dark), ctypes.sizeof(dark)
            )
        if build >= _WIN11_BUILD:
            # 只提供偏好，最大化和贴靠等状态仍由系统决定窗口形状。
            corner = wintypes.DWORD(_DWMWCP_ROUND)
            set_attribute(hwnd, _DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner), ctypes.sizeof(corner))
            for attribute, color in (
                (_DWMWA_CAPTION_COLOR, bg),
                (_DWMWA_TEXT_COLOR, text),
                (_DWMWA_BORDER_COLOR, border),
            ):
                value = wintypes.DWORD(_colorref(color))
                set_attribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))
        # SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED
        reposition = ctypes.windll.user32.SetWindowPos
        reposition.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, wintypes.UINT)
        reposition(hwnd, None, 0, 0, 0, 0, 0x0037)
    except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
        pass
