"""Time a fresh process through visible frame and rendered JS↔Python handshake on Windows."""

from __future__ import annotations

import argparse
import ctypes
import os
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.gui_probe import kill_tree  # noqa: E402
from xdao.desktop.launcher import PROBE_READY, WINDOW_TITLE  # noqa: E402


def find_visible(title: str) -> int | None:
    """A venv launcher can delegate to another PID. Match a unique, per-run caption."""
    user = ctypes.windll.user32
    user.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user.FindWindowW.restype = wintypes.HWND
    user.IsWindowVisible.argtypes = (wintypes.HWND,)
    hwnd = user.FindWindowW(None, title)
    return hwnd if hwnd and user.IsWindowVisible(hwnd) else None


def measure(command: list[str], timeout: float) -> tuple[float, float]:
    with tempfile.TemporaryDirectory() as appdata:
        return _measure(command, timeout, appdata)


def _measure(command: list[str], timeout: float, appdata: str) -> tuple[float, float]:
    marker = uuid.uuid4().hex
    title = f"{WINDOW_TITLE} · {marker}"
    env = dict(os.environ, APPDATA=appdata, XDAO_UI="webview", XDAO_DESKTOP_PROBE=marker)
    start = time.perf_counter()
    proc = subprocess.Popen(command, cwd=ROOT, env=env)
    shown = None
    try:
        while time.perf_counter() - start < timeout:
            if proc.poll() is not None:
                raise RuntimeError(f"进程提前退出，退出码 {proc.returncode}")
            if shown is None and find_visible(title):
                shown = time.perf_counter() - start
            hwnd = find_visible(title + PROBE_READY)
            if hwnd:
                now = time.perf_counter() - start
                if shown is None:
                    shown = now
                ctypes.windll.user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)  # WM_CLOSE
                if proc.wait(timeout=12) != 0:
                    raise RuntimeError(f"桌面进程退出码 {proc.returncode}")
                return round(shown * 1000), round(now * 1000)
            time.sleep(0.01)
        raise RuntimeError(f"{timeout:g} 秒内没有完成 WebView2 握手，窗口已出现：{shown is not None}")
    finally:
        if proc.poll() is None:
            kill_tree(proc)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, help="解压后的程序，默认运行当前解释器和 main.py")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--wait", type=float, default=30)
    args = parser.parse_args()
    if sys.platform != "win32" or args.runs < 1 or args.wait <= 0:
        parser.error("仅支持 Windows，请指定正数 --runs 和 --wait")
    command = [str(args.exe.resolve())] if args.exe else [sys.executable, str(ROOT / "main.py")]
    samples = []
    try:
        for index in range(args.runs):
            frame, ready = measure(command, args.wait)
            print(f"{index + 1}: frame={frame} ms, ready={ready} ms", flush=True)
            samples.append((frame, ready))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        return 1
    frames, ready_times = zip(*samples, strict=True)
    print(f"median: frame={statistics.median(frames)} ms, ready={statistics.median(ready_times)} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
