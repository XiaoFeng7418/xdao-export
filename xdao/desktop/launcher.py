"""Windows desktop host. Import pywebview only after the CLI dispatch is complete."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from ..appinfo import WINDOW_TITLE
from ..dwm import style_frame
from . import probe_marker
from .bridge import identify

ASSETS = Path(__file__).resolve().parents[1] / "web"
PROBE_READY = " · WebView2 ready"
PALETTES = {
    "light": ("#f4f6fa", "#20232c", "#dfe1e8"),
    "dark": ("#13161c", "#edf1fb", "#36373f"),
}


def document() -> str:
    """Inline trusted, packaged assets only. NavigateToString needs no listening socket."""
    html = (ASSETS / "index.html").read_text(encoding="utf-8")

    def hashed(content: str) -> str:
        return base64.b64encode(hashlib.sha256(content.encode()).digest()).decode("ascii")

    html = html.replace("{{island.svg}}", (ASSETS / "island.svg").read_text(encoding="utf-8"))
    reader = (ASSETS / "reader.css").read_text(encoding="utf-8")
    html = html.replace("{{reader.hash}}", hashed(reader))
    for name in ("app.js", "app.css"):
        source = (ASSETS / name).read_text(encoding="utf-8")
        if name == "app.js":
            source += "\n" + (ASSETS / "workspace.js").read_text(encoding="utf-8")
        source = source.replace("{{reader.css}}", json.dumps(reader)).replace("{{reader.hash}}", hashed(reader))
        digest = hashed(source)
        html = html.replace("{{" + name + ".hash}}", digest).replace("{{" + name + "}}", source)
    return html


def geometry(width: int, height: int) -> tuple[tuple[int, int], tuple[int, int]]:
    """Logical pixels. WinForms applies the monitor scale once when creating the window."""
    available = max(1, width - 40), max(1, height - 80)
    initial = min(1160, available[0]), min(780, available[1])
    minimum = min(940, initial[0]), min(680, initial[1])
    return initial, minimum


def _screen() -> tuple[int, int]:
    import ctypes

    user = ctypes.windll.user32
    dpi = user.GetDpiForSystem() if hasattr(user, "GetDpiForSystem") else 96
    return int(user.GetSystemMetrics(0) * 96 / dpi), int(user.GetSystemMetrics(1) * 96 / dpi)


def navigation_guard(html: str):
    # NavigateToString reports a data URI in NavigationStarting, then about:blank in the DOM.
    expected = "data:text/html;charset=utf-8;base64," + base64.b64encode(html.encode()).decode("ascii")

    def guard(_sender, args):
        if args.IsUserInitiated or args.IsRedirected or str(args.Uri) not in ("about:blank", expected):
            args.Cancel = True

    return guard


def _clear_runtime(root: Path, delays: tuple[float, ...]) -> bool:
    for delay in delays:
        if delay:
            time.sleep(delay)
        try:
            shutil.rmtree(root)
            return True
        except FileNotFoundError:
            if not root.exists():
                return True
        except OSError:
            continue
    return False


@contextmanager
def _runtime_storage():
    """Keep each private WebView2 session in its own temporary directory."""
    root = Path(tempfile.mkdtemp(prefix="xdao-web-"))
    try:
        yield root / "runtime"
    finally:
        # WebView2 can keep a metrics file open for several seconds. Let the
        # classic window start while we finish cleaning only this session.
        if not _clear_runtime(root, (0, 0.05, 0.15, 0.35)):
            try:
                threading.Thread(
                    target=_clear_runtime, args=(root, (0.65, 0.8, 1.25, 1.75)), daemon=False,
                ).start()
            except RuntimeError:
                # An interpreter already shutting down may reject new threads.
                _clear_runtime(root, (0,))


def _open(webview, probe: str) -> bool:
    from ..dpi import enable_dpi_awareness
    from ..settings import AppSettings
    from ..watch_list import suggested_filename
    from .service import Service

    enable_dpi_awareness()
    (width, height), minimum = geometry(*_screen())
    webview.settings["ALLOW_FILE_URLS"] = False
    webview.settings["ALLOW_DOWNLOADS"] = False
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
    title = f"{WINDOW_TITLE} · {probe}" if probe else WINDOW_TITLE
    settings = AppSettings.load()
    html = document()
    window = webview.create_window(
        title, html=html, width=width, height=height, min_size=minimum,
        frameless=False, easy_drag=False, resizable=True, text_select=True,
        background_color=PALETTES.get(settings.theme_name, PALETTES["light"])[0],
    )
    ready = threading.Event()
    closed = threading.Event()
    failures: list[str] = []
    hwnd = 0

    def choose(action):
        types = webview.FileDialog
        kind = {"folder": types.FOLDER, "saveWatch": types.SAVE}.get(action, types.OPEN)
        file_types = ("Text (*.txt)", "All (*.*)") if action == "import" else ("JSON (*.json)",)
        result = window.create_file_dialog(kind, directory=str(Path.home()),
                                           file_types=() if action == "folder" else file_types,
                                           save_filename=suggested_filename() if action == "saveWatch" else "")
        return result[0] if result else None

    palette = settings.theme_name

    def login(client, preferences):
        from .login import open_login

        return open_login(window.native, client, preferences, palette)

    service = Service(settings, choose, login=login)

    def desktop(action, data):
        if action == "classic":
            message = "切换到经典界面？未提交的输入不会保留。"
            if service.temporary_login:
                message += "\n本次临时登录将结束，经典版会使用之前保存的设置。"
            if not window.create_confirmation_dialog(WINDOW_TITLE, message):
                return {"result": None}
        reply = service.command(action, data)
        if action == "classic" and service.switch_to_classic:
            window.destroy()
        return reply

    def closing():
        if not service.lock.acquire(blocking=False):
            return False
        try:
            if not service.busy:
                service.closing = True
                return True
            if not service.closing and window.create_confirmation_dialog(WINDOW_TITLE, "停止当前任务并在收尾后退出？"):
                service.closing = True
                service.task.stop.set()

                def finish():
                    service.worker.join()
                    window.destroy()

                threading.Thread(target=finish, daemon=True).start()
            return False
        finally:
            service.lock.release()

    def initialized(renderer):
        if renderer != "edgechromium":
            failures.append("需要 Microsoft Edge WebView2 Runtime。")
            return False
        return True

    def runtime_initialized(_sender, args):
        if not args.IsSuccess:
            failures.append("WebView2 Runtime 初始化失败。")
            window.native.Close()

    def before_show():
        nonlocal hwnd
        try:
            view = window.native.webview
            view.CoreWebView2InitializationCompleted += runtime_initialized
            view.NavigationStarting += navigation_guard(html)
            view.AllowExternalDrop = False
            hwnd = window.native.Handle.ToInt64()
        except Exception as exc:
            failures.append(f"无法初始化 WebView2 窗口：{exc}")
            window.native.Close()

    def set_theme(mode):
        nonlocal palette
        if not hwnd or not isinstance(mode, str) or mode not in PALETTES:
            return False
        palette = mode
        bg, text, border = PALETTES[mode]
        style_frame(hwnd, sys.getwindowsversion().build, is_dark=mode == "dark",
                    bg=bg, text=text, border=border)
        return True

    def rendered():
        if probe and not ready.is_set():
            window.set_title(title + PROBE_READY)
        ready.set()

    def watchdog():
        if not closed.wait(25) and not ready.is_set():
            failures.append("WebView2 未能完成界面初始化。")
            window.destroy()

    window.events.initialized += initialized
    window.events.before_show += before_show
    window.events.closing += closing
    window.events.closed += closed.set
    window.expose(identify, set_theme, rendered, desktop)
    timer = threading.Thread(target=watchdog, daemon=True)
    timer.start()
    try:
        with _runtime_storage() as runtime:
            webview.start(gui="edgechromium", debug=False, http_server=False, private_mode=True,
                          storage_path=str(runtime))
    finally:
        closed.set()
    if failures:
        raise RuntimeError(failures[0])
    if probe and not ready.is_set():
        raise RuntimeError("界面在完成桥接前已关闭。")
    return service.switch_to_classic


def run_desktop(*, automatic: bool = False) -> int:
    """Explicit WebView requests and diagnostic probes must never silently start Tk."""
    probe = probe_marker()
    try:
        if sys.platform != "win32" or sys.version_info < (3, 11):
            raise RuntimeError("WebView2 桌面端需要 Windows 和 Python 3.11 或更高版本。")
        import webview

        classic = _open(webview, probe)
    except Exception as exc:
        if not automatic or probe:
            message = (f"桌面端启动失败：{exc}\n请检查 WebView2 Runtime 和 requirements/desktop.txt。"
                       "\n将 XDAO_UI 设为 tk 可使用经典界面。")
            if sys.stderr is not None:
                print(message, file=sys.stderr)
            elif not probe and sys.platform == "win32":
                import ctypes

                ctypes.windll.user32.MessageBoxW(None, message, WINDOW_TITLE, 0x10)
            return 1
        classic = True
        if sys.stderr is not None and not isinstance(exc, ModuleNotFoundError):
            print(f"WebView2 不可用，正在打开经典界面（{type(exc).__name__}）。", file=sys.stderr)
    if classic:
        from ..gui import run

        run()
    return 0
