"""在 Windows 界面线程打开原生登录窗口。"""

from __future__ import annotations

import gc


def _show_dialog(client, settings, palette):
    from .. import gui, theme
    from ..dpi import system_scale

    theme.set_dpi_scale(system_scale())
    root = gui.tk.Tk()
    root.withdraw()
    try:
        theme.set_font_scale(settings.ui_font_scale)
        gui.refresh_fonts(root)
        gui.apply_theme(root, theme.palette(palette))
        gui.refresh_colors()
        dialog = gui.LoginDialog(root, client, settings)
        # Tk 主窗口始终隐藏，登录窗口须单独显示。
        dialog.transient('')
        dialog.update_idletasks()
        dialog.deiconify()
        dialog.lift()
        root.wait_window(dialog)
        if dialog.userhash:
            return dialog.userhash, bool(dialog.remember_var.get())
        return None
    finally:
        root.destroy()


def open_login(owner, client, settings, palette):
    """Tk 窗口的创建、事件循环和清理须在同一线程完成。"""
    from System import Action

    result = None
    failed = False

    def show():
        nonlocal result, failed
        owner.Enabled = False
        try:
            result = _show_dialog(client, settings, palette)
        except Exception:
            # 异常回溯可能引用 Tk 控件，不能传给桥接线程。
            failed = True
        finally:
            # 在界面线程回收循环引用的 Tk 控件，避免其他线程触发清理。
            try:
                gc.collect()
            finally:
                owner.Enabled = True
                owner.Activate()

    owner.Invoke(Action(show))
    if failed:
        raise RuntimeError('无法打开登录窗口。')
    return result
