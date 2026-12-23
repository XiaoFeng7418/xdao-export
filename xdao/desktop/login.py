"""Run the existing native sign-in dialog on the Windows host's UI thread."""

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
        # The normal dialog follows its Tk owner. Here that owner stays hidden.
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
    """Keep Tk creation, its nested event loop and cleanup on the same UI thread."""
    from System import Action

    result = None
    failed = False

    def show():
        nonlocal result, failed
        owner.Enabled = False
        try:
            result = _show_dialog(client, settings, palette)
        except Exception:
            # Do not carry a traceback containing Tk widgets onto the bridge thread.
            failed = True
        finally:
            # Release Tk widget cycles on their owning thread, before the next
            # export or bridge worker can trigger collection.
            try:
                gc.collect()
            finally:
                owner.Enabled = True
                owner.Activate()

    owner.Invoke(Action(show))
    if failed:
        raise RuntimeError('无法打开登录窗口。')
    return result
