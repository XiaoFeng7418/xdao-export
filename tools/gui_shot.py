"""通过 Windows GDI 截取 Tk 主窗口并保存为 PNG。

窗口尚未绘制时会重试，超时后放弃写入。保存后核对尺寸、色彩格式和文件结尾。
截图成功或请求帮助时返回 0，参数、截图或文件校验出错时返回 1。

    python tools/gui_shot.py .test-artifacts/tk-light.png --demo=light --width 1320 --height 900
"""

from __future__ import annotations

import ctypes
import struct
import sys
import time
import zlib
from ctypes import wintypes
from pathlib import Path

SRCCOPY = 0x00CC0020
BI_RGB = 0

DEFAULT_WIDTH = 1060
DEFAULT_HEIGHT = 760
MAX_SIDE = 10000
PAINT_TIMEOUT = 6.0
PAINT_INTERVAL = 0.2
# 颜色过少时视为窗口尚未绘制。
BLANK_COLORS = 4
DEFAULT_OUTPUT = Path(".test-artifacts/gui-shot.png")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

USAGE = """用法：python tools/gui_shot.py [输出文件] [--width N] [--height N]

把主窗口抓成 PNG，用于人工核对界面（纯标准库 GDI 截图）。
默认 1060x760，默认写到 .test-artifacts/gui-shot.png。
--demo=light 或 --demo=dark 使用虚构示例，不读取用户配置或执行导出。
窗口实际尺寸由系统决定，屏幕上放不下时会被夹小，工具会照实报出来。
"""


class ShotError(RuntimeError):
    """可由 main 直接显示的截图错误。"""


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def win_libs():
    return ctypes.windll.user32, ctypes.windll.gdi32


def grab(hwnd: int, height: int, width: int, *, libs=None) -> bytes:
    """获取窗口像素，按从上到下的顺序返回 BGRA 字节。"""
    user32, gdi32 = libs if libs is not None else win_libs()
    hdc = user32.GetWindowDC(hwnd)
    if not hdc:
        raise ShotError(f"取不到窗口 DC（hwnd={hwnd}）—— 窗口可能已经关掉了")
    memdc = None
    bmp = None
    try:
        memdc = gdi32.CreateCompatibleDC(hdc)
        bmp = gdi32.CreateCompatibleBitmap(hdc, width, height)
        if not memdc or not bmp:
            raise ShotError("系统建不出离屏位图 —— 可能是 GDI 句柄用完了")
        gdi32.SelectObject(memdc, bmp)
        if not gdi32.BitBlt(memdc, 0, 0, width, height, hdc, 0, 0, SRCCOPY):
            raise ShotError("BitBlt 失败：一个像素都没拷过来")

        info = BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height  # 负高度指定首行在顶部。
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = BI_RGB
        buf = ctypes.create_string_buffer(width * height * 4)
        rows = gdi32.GetDIBits(memdc, bmp, 0, height, buf, ctypes.byref(info), 0)
        if rows != height:
            raise ShotError(f"位图只取到 {rows} 行，应该 {height} 行 —— 窗口可能正在被缩放或已经关了")
        return buf.raw
    finally:
        # 空白画面会触发重试，每轮都要释放位图和设备上下文。
        if bmp:
            gdi32.DeleteObject(bmp)
        if memdc:
            gdi32.DeleteDC(memdc)
        user32.ReleaseDC(hwnd, hdc)


def looks_blank(raw: bytes, *, limit: int = BLANK_COLORS) -> bool:
    """根据不同像素值的数量判断画面是否可能为空白。"""
    if len(raw) < 4:
        return True
    seen = {raw[0:4]}
    for index in range(4, len(raw) - 3, 4):
        pixel = raw[index : index + 4]
        if pixel not in seen:
            seen.add(pixel)
            if len(seen) >= limit:
                return False
    return True


def write_png(path: Path, raw: bytes, width: int, height: int) -> None:
    """将 BGRA 像素转换为不含透明通道的 RGB PNG。"""
    if width <= 0 or height <= 0:
        raise ShotError(f"宽高不对（{width}x{height}）")
    want = width * height * 4
    if len(raw) != want:
        raise ShotError(f"像素数据长度不对（拿到 {len(raw)} 字节，应该 {want} 字节）")
    rows = []
    for y in range(height):
        row = raw[y * width * 4 : (y + 1) * width * 4]
        # GDI 的蓝色分量在前，PNG 的红色分量在前。
        rgb = bytearray(width * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = row[2::4], row[1::4], row[0::4]
        rows.append(b"\x00" + rgb)
    body = zlib.compress(b"".join(rows), 6)

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        PNG_SIGNATURE
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", body)
        + chunk(b"IEND", b"")
    )


def verify_png(path: Path, width: int, height: int) -> int:
    """核对 PNG 签名、尺寸、颜色格式和结束块，返回文件字节数。"""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ShotError(f"写完之后读不回来：{exc}") from exc
    if not data.startswith(PNG_SIGNATURE):
        raise ShotError("写出来的东西不像 PNG（开头不对）")
    if len(data) < 26:
        raise ShotError(f"写出来的 PNG 太短（{len(data)} 字节）")
    length, kind = struct.unpack(">I4s", data[8:16])
    if kind != b"IHDR" or length != 13:
        raise ShotError("PNG 的第一块不是 IHDR")
    got_w, got_h, depth, color = struct.unpack(">IIBB", data[16:26])
    if (got_w, got_h) != (width, height):
        raise ShotError(f"写出来的是 {got_w}x{got_h}，本该是 {width}x{height}")
    if (depth, color) != (8, 2):
        raise ShotError(f"PNG 的颜色格式不对（位深 {depth}、色型 {color}）")
    if b"IEND" not in data[-16:]:
        raise ShotError("PNG 结尾少了 IEND —— 文件被截断了")
    return len(data)


def grab_until_painted(
    *,
    hwnd_of,
    size_of,
    pump,
    libs=None,
    timeout: float = PAINT_TIMEOUT,
    interval: float = PAINT_INTERVAL,
    clock=time.monotonic,
    sleep=time.sleep,
) -> tuple[bytes, int, int]:
    """返回首张非空白截图的像素和实际宽高，超时则抛出 ShotError。

    系统和布局都可能调整窗口尺寸，每次截图前需重新测量。
    """
    deadline = clock() + timeout
    while True:
        pump()
        width, height = size_of()
        raw = grab(hwnd_of(), height, width, libs=libs)
        if not looks_blank(raw):
            return raw, width, height
        remaining = deadline - clock()
        if remaining <= 0:
            raise ShotError(
                f"等待 {timeout:.1f} 秒后，窗口画面仍接近空白。请确认窗口已显示且未被遮挡，然后重试。"
            )
        sleep(min(interval, remaining))


def build_window(width: int, height: int, *, demo: str | None = None):
    """创建 Tk 主窗口，由调用方负责销毁。"""
    import tkinter as tk

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from xdao import gui

    root = tk.Tk()
    if demo:
        # 示例模式复用主窗口控件，用预设数据替代缓存扫描和后台任务。
        class Preview(gui.App):
            def refresh_cache_info(self):
                self.cache_info_var.set(r"缓存估算：3 个串 · 28 页 · 42 张图片 · 8.6 MB · D:\阅读\X岛备份\.cache")

        settings = gui.AppSettings(theme_name=demo, output_dir=r"D:\阅读\X岛备份", ui_font_scale=1.3)
        app = Preview(root, settings=settings, maintenance=False)
        app.urls_text.insert("1.0", "https://www.nmbxd1.com/t/50000001\n12345678\nhttps://bog.ac/t/7001234")
        app.clear_log()
        for message in (
            "开始批量导出 3 个串 · HTML（单文件）",
            "[1/3]  50000001 · 读取本地缓存",
            "已保存：周末的城市漫步.html",
            "[2/3]  12345678 · 抓取完成，共 86 楼",
            "已保存：春天的摄影练习.html",
            "[3/3]  7001234 · 已内嵌 18 张图片",
            "已保存：书架上的新朋友.html",
            "导出完成 · 已保存 3 个串",
        ):
            app.log(message)
        app._present_activity("已完成", "可在导出目录查看文件。", "ok", 3, 3)
        app.progress_bar.set_value(3, 3)
    else:
        gui.App(root)
    # 窗口靠近屏幕左上角，减少超出可视区域造成的截图缺失。
    root.geometry(f"{width}x{height}+40+20")
    return root


def capture(
    width: int,
    height: int,
    *,
    demo: str | None = None,
    libs=None,
    timeout: float = PAINT_TIMEOUT,
    interval: float = PAINT_INTERVAL,
    clock=time.monotonic,
    sleep=time.sleep,
) -> tuple[bytes, int, int]:
    """截取主窗口，返回像素和实际宽高。"""
    try:
        root = build_window(width, height, demo=demo) if demo else build_window(width, height)
    except Exception as exc:
        raise ShotError(f"开不了窗口：{exc}") from exc
    try:
        return grab_until_painted(
            # 使用 Tk 客户区句柄，避免父窗口标题栏占用截图高度。
            hwnd_of=root.winfo_id,
            size_of=lambda: (root.winfo_width(), root.winfo_height()),
            pump=lambda: (root.update_idletasks(), root.update()),
            libs=libs,
            timeout=timeout,
            interval=interval,
            clock=clock,
            sleep=sleep,
        )
    finally:
        try:
            root.destroy()
        except Exception:  # Tk 可能已退出，清理失败时保留原始错误。
            pass


def parse_size(name: str, value: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ShotError(f"--{name} 要给整数（收到 {value!r}）") from None
    if not 1 <= number <= MAX_SIDE:
        raise ShotError(f"--{name} 要在 1 到 {MAX_SIDE} 之间（收到 {number}）")
    return number


def parse_args(argv: list[str]) -> tuple[Path, int, int] | None:
    """解析输出路径和窗口尺寸，返回 None 时由调用方打印帮助。"""
    output: Path | None = None
    width = DEFAULT_WIDTH
    height = DEFAULT_HEIGHT
    index = 0
    while index < len(argv):
        item = argv[index]
        if item in ("-h", "--help"):
            return None
        if item.startswith("--"):
            name, _, inline = item[2:].partition("=")
            if name not in ("width", "height"):
                raise ShotError(f"不认识的参数 {item!r}（只有 --width / --height / --demo=light|dark / --help）")
            if inline:
                value = inline
            else:
                index += 1
                if index >= len(argv):
                    raise ShotError(f"--{name} 后面要跟一个整数")
                value = argv[index]
            number = parse_size(name, value)
            if name == "width":
                width = number
            else:
                height = number
        elif output is None:
            output = Path(item)
        else:
            raise ShotError(f"多余的参数 {item!r}（输出文件只能给一个）")
        index += 1
    return (output or DEFAULT_OUTPUT), width, height


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        demo = next((arg for arg in argv if arg in ("--demo=light", "--demo=dark")), None)
        if demo:
            argv.remove(demo)
        parsed = parse_args(argv)
    except ShotError as exc:
        print(f"× {exc}")
        print("结论：没截成（参数不对）")
        return 1
    if parsed is None:
        print(USAGE)
        return 0

    output, width, height = parsed
    try:
        raw, real_width, real_height = capture(width, height, demo=demo.split("=")[1] if demo else None)
        if output.exists() and output.is_dir():
            raise ShotError(f"输出路径是个目录：{output}")
        output.parent.mkdir(parents=True, exist_ok=True)
        write_png(output, raw, real_width, real_height)
        size = verify_png(output, real_width, real_height)
    except ShotError as exc:
        print(f"× {exc}")
        print("结论：没截成")
        return 1
    except OSError as exc:
        print(f"× 写不进去：{exc}")
        print("结论：没截成")
        return 1

    if (real_width, real_height) != (width, height):
        print(f"! 窗口实际是 {real_width}x{real_height}（请求的是 {width}x{height}，屏幕上放不下时系统会夹小）")
    print(f"结论：已保存 {output}（{real_width}x{real_height}，{size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
