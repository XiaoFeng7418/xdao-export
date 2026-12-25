"""测量 Windows 桌面版从启动到窗口可见、页面就绪的耗时。"""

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
    """虚拟环境可能转交其他进程启动，按本次探针的唯一标题定位窗口。"""
    user = ctypes.windll.user32
    user.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user.FindWindowW.restype = wintypes.HWND
    user.IsWindowVisible.argtypes = (wintypes.HWND,)
    hwnd = user.FindWindowW(None, title)
    return hwnd if hwnd and user.IsWindowVisible(hwnd) else None


def _close(proc: subprocess.Popen, title: str, hwnd: int) -> None:
    # 标题在 rendered 回调中更新。先让 WebView2 收完返回值，计时在此之前已经结束。
    time.sleep(0.2)
    if find_visible(title) != hwnd:
        raise RuntimeError("就绪窗口已变化，未发送关闭请求。")
    if not ctypes.windll.user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0):  # WM_CLOSE
        raise RuntimeError("无法向就绪窗口发送关闭请求。")
    try:
        code = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if find_visible(title):
            raise RuntimeError("已发送关闭请求，5 秒后窗口仍可见。") from None
        # 窗口关闭后，渲染器退出与临时文件清理的重试合计可超过 13 秒。
        try:
            code = proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            raise RuntimeError("窗口已关闭，发送关闭请求 20 秒后进程仍未退出。") from None
    if code:
        raise RuntimeError(f"桌面进程退出码 {code}")


def measure(command: list[str], timeout: float) -> tuple[float, float]:
    with tempfile.TemporaryDirectory() as appdata:
        return _measure(command, timeout, appdata)


def _measure(command: list[str], timeout: float, appdata: str) -> tuple[float, float]:
    marker = uuid.uuid4().hex
    title = f"{WINDOW_TITLE} · {marker}"
    env = dict(os.environ, APPDATA=appdata, XDAO_UI="auto", XDAO_DESKTOP_PROBE=marker)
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
                _close(proc, title + PROBE_READY, hwnd)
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
