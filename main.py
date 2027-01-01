"""X 岛串导出工具的图形界面和命令行入口。

1. 图形界面（不带参数）::

       python main.py

2. 命令行批量导出（适合脚本、计划任务）::

       python main.py 7001 https://www.nmbxd1.com/t/7002 -f markdown -o D:\\备份
       python main.py 7001 --scope po --hashes abc123,def456
       python main.py 7001 --no-cache          # 忽略本地缓存，完整重抓

3. 定时检查新回复并自动导出::

       python main.py 7001 --watch --interval 600 -f html
       python main.py 7001 7002 --watch --interval 300 --verify

4. 连接自检::

       python main.py --selftest
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path


def _open_utf8_console() -> None:
    """为可用的标准输出流设置 UTF-8，避免 Windows 控制台显示中文乱码。"""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:  # 窗口版可能没有控制台。
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 不支持重新配置的流沿用原编码。
            pass


# Windows 窗口版根据这些选项决定是否连接父控制台。
_CONSOLE_HINT_FLAGS = {
    "-h",
    "--help",
    "--version",
    "--selftest",
    "--selftest-json",
    "--check-browser",
    "--check-browser-json",
    "--offline",
    "--check-update",
    "--check-update-json",
    "--apply-update",
    "--no-cache",
    "--no-notify",
    "--cache-dir",
    "--proxy",
    "--timeout",
    "--retries",
    "--throttle",
    "--watch",
    "--watch-import",
    "--watch-import-replace",
    "--watch-export",
    "--interval",
    "--input",
    "--until-floor",
    "--until-post",
    "--verify-cached",
    "--pdfdiag",
    "--pdf-paper",
    "--pdf-orientation",
    "--pdf-margin",
    "--pdf-margin-mm",
    "--pdf-scale",
    "--pdf-no-background",
    "--pdf-pages",
}


def _needs_console(argv: list[str] | None = None) -> bool:
    """检查启动参数中是否有需要控制台输出的选项。"""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return False
    return any(arg.split("=", 1)[0] in _CONSOLE_HINT_FLAGS for arg in args)


def _attach_parent_console(argv: list[str] | None = None) -> None:
    """Windows 窗口版不自动继承父控制台，连接后需重新打开标准流。"""
    if not getattr(sys, "frozen", False) or os.name != "nt":
        return
    if not _needs_console(argv):
        return
    try:
        import ctypes

        ATTACH_PARENT_PROCESS = -1
        if not ctypes.windll.kernel32.AttachConsole(ATTACH_PARENT_PROCESS):
            return  # 双击启动时通常没有父控制台。
        for stream_name in ("stdout", "stderr"):
            try:
                setattr(sys, stream_name, open("CONOUT$", "w", encoding="utf-8", errors="replace"))
            except OSError:
                pass
        try:
            stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
            sys.stdin = stdin
        except OSError:
            pass
    except Exception:  # noqa: BLE001 - 连接控制台失败时仍可导出。
        pass


_attach_parent_console()
_open_utf8_console()


def selftest(json_output: bool = False, offline: bool = False, browser: bool = False) -> int:
    """检查本机环境，在线模式下另测接口连接和示例串读取。

    默认只查找浏览器可执行文件。指定 browser=True 时还会启动浏览器。
    """
    from xdao import preflight

    report = preflight.Report()
    if not json_output:
        for line in preflight.environment_lines():
            print(line)
        print("")
        print("正在检查本机环境…")
    report.extend(preflight.run_local_checks().checks)
    if browser:
        if not json_output:
            print("正在测试浏览器启动和响应，测试结束后将自动关闭本次启动的浏览器。")
        report.extend(preflight.browser_start_checks().checks)
    if not offline:
        if not json_output:
            print("正在检查接口连接并读取示例串…")
        report.extend(preflight.run_network_checks())
    if json_output:
        print(report.to_json())
    else:
        print(report.render())
    return 1 if report.failures else 0


def check_browser(json_output: bool = False) -> int:
    """短暂启动候选浏览器并检查调试端口。至少一个通过时返回 0。"""
    from xdao import browser_check
    from xdao import __version__ as xdao_version
    from xdao.settings import AppSettings

    settings = AppSettings.load()
    explicit = getattr(settings, "pdf_browser", "") or ""

    def progress(message: str) -> None:
        if not json_output:
            print(message)

    if not json_output:
        print(f"程序版本：{xdao_version}")
        if explicit:
            print(f"优先测试「PDF 浏览器」中指定的路径：{explicit}")
        print("依次测试浏览器启动和响应，首个通过后停止。")
        print("测试结束后将自动关闭本次启动的浏览器。")
        print("")
    report = browser_check.check_all(explicit, progress=progress)
    print(report.to_json() if json_output else report.render())
    return 0 if report.ok else 1


def check_update(json_output: bool = False) -> int:
    """查询版本状态。查询失败时也返回 0，具体结果见输出。"""
    from xdao import update_check

    result = update_check.check_for_update(force=True)
    if json_output:
        print(result.to_json())
    else:
        print(result.line())
    return 0


def apply_update(argv: list[str]) -> int:
    """升级辅助进程等待原进程退出，再替换文件并启动新版本。"""
    from xdao import updater

    if len(argv) != 4:
        print("--apply-update 需要四个参数（目标目录、新版本目录、原进程号、启动程序路径）。", file=sys.stderr)
        return 2
    target, payload, pid_text, launcher = argv
    try:
        pid = int(pid_text)
    except ValueError:
        print("--apply-update 的进程号必须为整数。", file=sys.stderr)
        return 2
    return updater.apply_update(
        Path(target).resolve(),
        Path(payload).resolve(),
        pid,
        Path(launcher).resolve(),
    )


def _pdf_value_help(table_name: str) -> str:
    """从 PDF 选项表生成帮助文本，确保列出的值与可用选项一致。"""
    items: list[str] = []
    try:
        from xdao import pdf_opts

        table = getattr(pdf_opts, table_name, None)
        if isinstance(table, dict):
            items = [f"{key}＝{label}" for key, label in table.items() if str(key) != "default"]
        elif table:
            items = [str(item) for item in table if str(item) != "default"]
    except Exception:  # noqa: BLE001 - 选项表不可用时仍显示默认值。
        items = []
    listed = "、".join(items)
    text = f"{listed}，default 跟随网页样式" if listed else "default 跟随网页样式"
    # argparse 用 % 格式化帮助文本，需转义选项标签中的百分号。
    return text.replace("%", "%%")


def build_parser() -> argparse.ArgumentParser:
    from xdao import __version__

    parser = argparse.ArgumentParser(
        prog="xdao-export",
        description="X岛串导出工具支持导出 HTML、PDF、TXT、Markdown 和 EPUB 文件。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python main.py                    启动图形界面\n"
            "  python main.py 7001 -f markdown   将单个串导出为 Markdown\n"
            "  python main.py 7001 --watch       检查新回复并自动导出\n"
        ),
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"X岛串导出工具 {__version__}",
    )
    parser.add_argument(
        "threads",
        nargs="*",
        metavar="串号或网址",
        help="要导出的串号或网址，留空时启动图形界面",
    )
    parser.add_argument(
        "-f",
        "--format",
        default=None,
        choices=["html", "pdf", "txt", "markdown", "epub"],
        help="导出格式（默认 html，导出 pdf 需要 Chrome 或 Edge）",
    )
    parser.add_argument("-o", "--output", default=None, metavar="目录", help="导出目录")
    parser.add_argument(
        "--scope",
        default=None,
        choices=["all", "po"],
        help="抓取范围（all 全部发言，po 仅发串人）",
    )
    parser.add_argument(
        "--site",
        default="auto",
        choices=["auto", "xdao", "bog"],
        help="默认自动识别站点，也可指定 xdao 或 bog",
    )
    from xdao.cache import PAGE_WORKERS_MAX, SAFETY_MAX_PAGES

    parser.add_argument(
        "--max-pages",
        type=_page_limit,
        default=None,
        metavar="N",
        help=f"每串最多抓取 N 页（含首页），填 0 时默认最多 {SAFETY_MAX_PAGES} 页",
    )

    parser.add_argument(
        "--page-workers",
        type=_page_workers,
        default=None,
        metavar="N",
        help=f"同时抓取的页数（1~{PAGE_WORKERS_MAX}，默认 2）。遇到限流后改为逐页抓取。",
    )
    parser.add_argument(
        "--input",
        default=None,
        metavar="文件",
        help="从文本文件读取串号或网址，每行一个。忽略空行和以 # 开头的行，可同时指定命令行参数。",
    )
    parser.add_argument(
        "--until",
        default=None,
        metavar="串号",
        help="只导出串号不超过此上限的串（含上限），保留清单顺序",
    )
    parser.add_argument(
        "--until-floor",
        default=None,
        metavar="楼层",
        help="每串导出到指定楼层（含该楼，主帖为第 1 楼），填 0 取消。限楼时不能用 --watch。",
    )
    parser.add_argument(
        "--until-post",
        default=None,
        metavar="回复号",
        help="每串导出到指定回复号（含该回复，如 No.50577215），填 0 取消。限楼时不能用 --watch。",
    )
    parser.add_argument(
        "--font-size",
        type=_font_size,
        default=None,
        metavar="像素",
        help="HTML、PDF 和 EPUB 的正文字号（10~28 CSS 像素，默认 14）",
    )
    existing = parser.add_mutually_exclusive_group()
    existing.add_argument(
        "--skip-existing", action="store_true", default=None,
        help="跳过已有的同名非空文件，便于继续中断的批量导出",
    )
    existing.add_argument(
        "--no-skip-existing", dest="skip_existing", action="store_false",
        help="本次取消跳过已有文件。完整导出会替换同名成品，请先备份",
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help="将多个串合并为一个文件（支持 HTML、TXT、Markdown 和 PDF）。默认每个串单独保存。",
    )
    parser.add_argument(
        "--fail-on-partial",
        action="store_true",
        help="普通导出时，若已保存的文件缺页、缺图或合并时有串未收录，返回退出码 1。不影响监控。",
    )
    authors = parser.add_mutually_exclusive_group()
    authors.add_argument(
        "--hashes", metavar="饼干",
        help="只导出这些饼干的发言，多个用逗号或空格分隔，优先于 --scope",
    )
    authors.add_argument(
        "--no-hashes", action="store_true",
        help="本次忽略已保存的作者筛选，配合 --scope all 导出全部楼层",
    )
    parser.add_argument(
        "--template",
        default=None,
        metavar="模板",
        help="文件名模板，占位符 {title} {id} {date} {po} {count}",
    )
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument(
        "--no-cache", dest="use_cache", action="store_false", default=None,
        help="忽略本地缓存，重新抓取所选范围",
    )
    cache.add_argument("--use-cache", action="store_true", help="本次启用本地缓存，复用有效页面和图片")
    parser.add_argument(
        "--cache-dir",
        default=None,
        metavar="目录",
        help="缓存目录（默认为导出目录下的 .cache 子目录）",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="复用缓存时重新请求末页，检查楼层是否有改动",
    )
    parser.add_argument(
        "--image-mode",
        default=None,
        choices=["embed", "url", "drop", "folder"],
        help=(
            "图片处理方式为 embed 内嵌（默认）、url 仅保留链接、drop 忽略图片或 folder 保存到同名目录。"
            "folder 仅适用于 HTML 和 Markdown，导出 PDF 和 EPUB 时改为内嵌。"
        ),
    )
    parser.add_argument(
        "--pdf-browser",
        default=None,
        metavar="路径",
        help="导出 PDF 时使用的浏览器可执行文件（默认自动查找 Chrome 或 Edge）",
    )
    parser.add_argument(
        "--pdf-timeout",
        type=int,
        default=None,
        metavar="秒",
        help="PDF 渲染超时（默认 900 秒）",
    )
    parser.add_argument(
        "--pdf-paper",
        default=None,
        metavar="纸张",
        help=f"PDF 纸张（{_pdf_value_help('PAPER_LABELS')}）",
    )
    parser.add_argument(
        "--pdf-orientation",
        default=None,
        metavar="方向",
        help=f"PDF 方向（{_pdf_value_help('ORIENTATION_LABELS')}）",
    )
    parser.add_argument(
        "--pdf-margin",
        default=None,
        metavar="边距",
        help=f"PDF 页边距预设（{_pdf_value_help('MARGIN_PRESETS')}）",
    )
    parser.add_argument(
        "--pdf-margin-mm",
        default=None,
        metavar="毫米",
        help="自定义 PDF 页边距（毫米），优先于 --pdf-margin，默认跟随网页样式",
    )
    parser.add_argument(
        "--pdf-scale",
        default=None,
        metavar="倍数",
        help="PDF 缩放倍数（0.5～2.0，默认 1.0＝原始大小）",
    )
    parser.add_argument(
        "--pdf-no-background",
        action="store_true",
        help="PDF 不打印网页背景色与背景图（默认打印）",
    )
    parser.add_argument(
        "--pdf-pages",
        default=None,
        metavar="页码",
        help="只导出这些页，例如 1-3,5（默认全部页码）",
    )
    parser.add_argument(
        "--cookie",
        default=None,
        metavar="userhash",
        help="本次使用指定饼干，其余偏好仍读取本机配置",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="定时检查新回复并自动导出",
    )
    parser.add_argument(
        "--interval",
        type=_watch_interval,
        default=None,
        metavar="秒",
        help="监控检查间隔（填 0 或省略时沿用配置，默认 300 秒。最短 15 秒，最长 365 天）",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="监控模式下不弹桌面通知（默认开启）",
    )
    parser.add_argument(
        "--watch-export",
        metavar="文件",
        default=None,
        help="将监控列表导出为 JSON 文件，已有的同名文件会被覆盖",
    )
    parser.add_argument(
        "--watch-import",
        metavar="文件",
        default=None,
        help="从 JSON 文件导入监控列表，默认与现有列表合并",
    )
    parser.add_argument(
        "--watch-import-replace",
        action="store_true",
        help="与 --watch-import 一起使用，用导入的列表替换现有列表",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="检查本机环境、接口连接和示例串读取。默认只查找浏览器路径。",
    )
    parser.add_argument(
        "--selftest-json",
        action="store_true",
        help="以 JSON 格式输出自检结果",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="与 --selftest 或 --selftest-json 一起使用，跳过联网检查",
    )
    parser.add_argument(
        "--check-browser",
        action="store_true",
        help="短暂启动浏览器并测试调试端口响应。可与 --selftest 或 --selftest-json 一起使用。",
    )
    parser.add_argument(
        "--check-browser-json",
        action="store_true",
        help="以 JSON 格式输出浏览器启动和响应测试结果",
    )
    parser.add_argument(
        "--check-update",
        action="store_true",
        help="从 GitHub 检查是否有新版本",
    )
    parser.add_argument(
        "--check-update-json",
        action="store_true",
        help="以 JSON 格式输出版本检查结果",
    )
    parser.add_argument(
        "--apply-update",
        nargs=4,
        metavar=("目标目录", "新版本目录", "老进程号", "启动程序"),
        help=argparse.SUPPRESS,  # 供升级辅助进程使用。
    )
    parser.add_argument(
        "--pdfdiag",
        action="store_true",
        help=argparse.SUPPRESS,  # 诊断 PDF 导出时的浏览器启动问题。
    )
    return parser


def _watch_interval(raw: str) -> float:
    """避免首轮监控结束后因等待时间溢出而退出。"""
    from xdao.settings import MAX_WATCH_INTERVAL

    try:
        seconds = float(raw)
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError("监控间隔应为秒数。") from None
    if not 0 <= seconds <= MAX_WATCH_INTERVAL:
        raise argparse.ArgumentTypeError(f"监控间隔应在 0 至 {MAX_WATCH_INTERVAL} 秒之间。")
    return seconds


def _page_limit(raw: str) -> int:
    """校验页数上限。拒绝无效输入，避免意外按默认范围抓取。"""
    from xdao.settings import parse_max_pages

    value = parse_max_pages(raw)
    if value is None:
        raise argparse.ArgumentTypeError(
            f"页数上限必须是非负整数，收到 {raw!r}。0 表示使用默认安全上限。"
        )
    return value


def _font_size(raw: str) -> int:
    """按导出设置中的字号范围校验命令行参数。"""
    from xdao.settings import EXPORT_FONT_SIZE_MAX, EXPORT_FONT_SIZE_MIN

    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"字号必须是 {EXPORT_FONT_SIZE_MIN}~{EXPORT_FONT_SIZE_MAX} 之间的整数，收到 {raw!r}。"
        ) from None
    if not EXPORT_FONT_SIZE_MIN <= value <= EXPORT_FONT_SIZE_MAX:
        raise argparse.ArgumentTypeError(
            f"字号必须在 {EXPORT_FONT_SIZE_MIN}~{EXPORT_FONT_SIZE_MAX} 之间，收到 {value}。"
        )
    return value


def _page_workers(raw: str) -> int:
    """校验并行抓取页数。1 表示逐页抓取。"""
    from xdao.cache import PAGE_WORKERS_MAX

    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"并行抓取页数必须是 1~{PAGE_WORKERS_MAX} 之间的整数，收到 {raw!r}。"
        ) from None
    if not 1 <= value <= PAGE_WORKERS_MAX:
        raise argparse.ArgumentTypeError(
            f"并行抓取页数必须在 1~{PAGE_WORKERS_MAX} 之间，收到 {value}。"
        )
    return value


def _effective_page_workers(args: argparse.Namespace, settings) -> int:
    """优先使用命令行指定的并发数，其次读取配置，缺省时使用抓取器默认值。"""
    from xdao.cache import DEFAULT_PAGE_WORKERS, normalize_page_workers

    if getattr(args, "page_workers", None) is not None:
        return normalize_page_workers(args.page_workers)
    return normalize_page_workers(
        getattr(settings, "page_workers", DEFAULT_PAGE_WORKERS)
    )


def _effective_font_size(args: argparse.Namespace, settings) -> int:
    """优先使用命令行指定的字号。配置缺失或无效时使用默认字号。"""
    from xdao.settings import (
        DEFAULT_EXPORT_FONT_SIZE,
        EXPORT_FONT_SIZE_MAX,
        EXPORT_FONT_SIZE_MIN,
    )

    if args.font_size is not None:
        return int(args.font_size)
    try:
        value = int(getattr(settings, "export_font_size", DEFAULT_EXPORT_FONT_SIZE) or 0)
    except (TypeError, ValueError):
        return DEFAULT_EXPORT_FONT_SIZE
    if not EXPORT_FONT_SIZE_MIN <= value <= EXPORT_FONT_SIZE_MAX:
        return DEFAULT_EXPORT_FONT_SIZE
    return value


def _effective_max_pages(args: argparse.Namespace, settings) -> int:
    """读取命令行或配置中的页数上限。0 表示由抓取器应用安全上限。"""
    from xdao.settings import parse_max_pages

    if args.max_pages is not None:
        return args.max_pages
    return parse_max_pages(getattr(settings, "max_pages", 0)) or 0


def _effective_until(args: argparse.Namespace, settings) -> int | None:
    """按界面使用的规则解析截止串号，命令行参数优先。"""
    from xdao.cache import parse_thread_id, until_thread_text

    raw = args.until if args.until is not None else getattr(settings, "until_thread_id", "")
    return parse_thread_id(until_thread_text(raw))


def _effective_post_limits(args: argparse.Namespace, settings):
    """普通导出逐项沿用配置。监控要持续追踪新回复，忽略已保存的截止位置。"""
    from xdao.post_limit import PostLimit, parse_post_limit

    def pick(raw, key: str, flag: str) -> int:
        if raw is None:
            raw = 0 if args.watch else getattr(settings, key, 0)
        try:
            value = parse_post_limit(raw, floor=key == "until_floor")
        except ValueError as exc:
            raise ValueError(f"{flag} 参数有误。{exc}") from exc
        if args.watch and value:
            raise ValueError(f"监控需要持续检查新回复，请移除 {flag} 或取消 --watch。")
        return value

    return PostLimit(
        until_floor=pick(args.until_floor, "until_floor", "--until-floor"),
        until_post_id=pick(args.until_post, "until_post_id", "--until-post"),
    )


def _collect_hashes(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = [p.strip() for p in raw.replace(",", " ").split()]
    seen: set[str] = set()
    result: list[str] = []
    for part in parts:
        if part and part not in seen:
            seen.add(part)
            result.append(part)
    return result


def _resolve_pdf_options(args: argparse.Namespace, settings):
    """只覆盖命令行指定的 PDF 选项，其余保留配置值。

    返回 (options, error)。参数无效时，调用方输出错误并以状态码 2 退出。
    """
    from xdao.pdf_opts import PdfOptionsError, require_valid_pdf_options

    def pick(cli_value, attribute: str, fallback: str):
        if cli_value is not None:
            return cli_value
        value = getattr(settings, attribute, None)
        return fallback if value in (None, "") else value

    def margin_value(cli_value, attribute: str) -> str:
        """将设置中的 default 转为空值，避免校验器按毫米数解析。"""
        value = pick(cli_value, attribute, "default")
        return "" if value in (None, "", "default") else value

    try:
        options = require_valid_pdf_options(
            paper=pick(args.pdf_paper, "pdf_paper", "default"),
            orientation=pick(args.pdf_orientation, "pdf_orientation", "portrait"),
            margin=margin_value(args.pdf_margin, "pdf_margin"),
            margin_mm=pick(args.pdf_margin_mm, "pdf_margin_mm", ""),
            scale=pick(args.pdf_scale, "pdf_scale", "1.0"),
            page_ranges=pick(args.pdf_pages, "pdf_page_ranges", ""),
        )
    except PdfOptionsError as exc:
        return None, str(exc)
    # 只有显式指定 --pdf-no-background 时才禁用配置中的背景打印。
    background = bool(getattr(settings, "pdf_background", True)) and not args.pdf_no_background
    if bool(getattr(options, "background", True)) != background:
        options = replace(options, background=background)
    return options, ""


def _merge_thread_sources(args: argparse.Namespace) -> tuple[list[str], list[str]] | str:
    """合并命令行和清单输入，按站点与串号去重，保留首次出现的顺序。

    返回有效项和无法解析的条目，便于区分无效输入和超出串号上限的输入。
    清单读取失败时直接返回错误说明。
    """
    from xdao.sites import resolve_thread_ref
    from xdao.threadlist import ThreadListError, read_thread_list

    site = str(getattr(args, "site", "auto") or "auto").lower()
    items = list(args.threads)
    source = getattr(args, "input", None)
    if source:
        try:
            items.extend(read_thread_list(source, site=site))
        except ThreadListError as exc:
            return str(exc)
    merged: list[str] = []
    dropped: list[str] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        ref = resolve_thread_ref(item, site=site)
        if ref is None:
            dropped.append(item)
            continue
        key = (ref.site, ref.thread_id)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged, dropped


def run_cli(args: argparse.Namespace) -> int:
    """执行命令行导出或监控并返回进程退出码。"""
    from xdao.cache import SAFETY_MAX_PAGES, CachedThreadFetcher, filter_until_thread_id
    from xdao.client import XdaoClient, XdaoError
    from xdao.export_report import (
        ReportEntry, finish_merged_report, incomplete_note, prepare_merge, reached_requested_limit,
        take_missing_images, write_report,
    )
    from xdao.exporters import EXPORTERS, ThreadData, choose_writable_dir, create_exporter
    from xdao.human import duration as human_duration
    from xdao.post_limit import limit_suffix, post_limit_kwargs
    from xdao.settings import AppSettings
    from xdao.watcher import WatchTarget, check_once, notify_result, watch_forever

    settings = AppSettings.load()
    # 在创建目录或发起请求前校验参数，并检查是否有可导出的串。
    pdf_options, pdf_error = _resolve_pdf_options(args, settings)
    if pdf_error:
        print(f"PDF 参数有误：{pdf_error}", file=sys.stderr)
        print("可用选项见 --help。", file=sys.stderr)
        return 2
    max_pages = _effective_max_pages(args, settings)
    try:
        until_thread_id = _effective_until(args, settings)
    except ValueError as exc:
        print(f"--until 参数有误。{exc}", file=sys.stderr)
        return 2
    try:
        limits = _effective_post_limits(args, settings)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    font_size = _effective_font_size(args, settings)
    page_workers = _effective_page_workers(args, settings)
    merge_export = bool(getattr(args, "merge", False))
    skip_existing = args.skip_existing
    if skip_existing is None:
        skip_existing = bool(getattr(settings, "skip_existing", False))
    requested = _merge_thread_sources(args)
    if isinstance(requested, str):
        print(f"清单文件有误：{requested}", file=sys.stderr)
        return 2
    requested_urls, dropped_urls = requested
    site = str(getattr(args, "site", "auto") or "auto").lower()
    if dropped_urls:
        shown = "、".join(repr(item) for item in dropped_urls[:5])
        more = f"（另有 {len(dropped_urls) - 5} 条未列出）" if len(dropped_urls) > 5 else ""
        print(
            f"无法识别串号，已跳过 {shown}{more}。\n"
            "请输入数字串号（如 50000001）或完整的串网址。",
            file=sys.stderr,
        )
    if not requested_urls:
        if dropped_urls:
            print("所有输入均无效，没有可导出的串。", file=sys.stderr)
            return 2
        print("未提供串号，--input 清单中也没有可导出的串。", file=sys.stderr)
        return 2
    export_urls, skipped_urls = filter_until_thread_id(requested_urls, until_thread_id)
    if not export_urls:
        # 筛选后无可导出的串，以状态码 2 区分空任务和成功导出。
        print(
            f"所有串号都超过了上限 {until_thread_id}，没有可导出的串。\n"
            "只导出串号小于或等于上限的串。请调大 --until 或清除串号上限后重试。",
            file=sys.stderr,
        )
        return 2
    client = XdaoClient(
        timeout=settings.timeout,
        retries=settings.retries,
        proxy=settings.proxy or None,
        throttle=settings.throttle,
    )
    userhash = args.cookie or settings.userhash
    if userhash:
        client.set_userhash(userhash)
    else:
        from xdao.sites import resolve_thread_ref

        # B 岛公开 API 不需要登录，仅在本次输入涉及 X 岛时提醒。
        show_login_hint = any(
            (ref := resolve_thread_ref(raw, site=site)) is None or ref.site == "xdao"
            for raw in requested_urls
        )
        if show_login_hint:
            print(
                "未登录，X 岛长串的后续页面可能受限。建议使用 --cookie 或先在图形界面登录。",
                file=sys.stderr,
            )

    output_dir = Path(args.output or settings.output_dir or (Path.home() / "Documents" / "X岛备份"))
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise XdaoError(
            f"无法创建导出目录 {output_dir}。\n{reason}（错误码 {exc.errno}）\n"
            "请检查目录写入权限和路径中是否有同名文件，或用 -o 指定其他可写目录。"
        ) from None
    # Windows 受控文件夹可能允许创建目录却拒绝写文件。显式指定 -o 时保留原路径。
    choice = choose_writable_dir(
        output_dir, kind="导出", allow_fallback=args.output is None
    )
    output_dir = choice.path
    for note in choice.notes:
        print(f"注意：{note}")
    if choice.fallback:
        # 写入测试可能已移除临时创建的备用目录。
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # pragma: no cover - 测试后目录仍可能变为不可写。
            raise XdaoError(f"备用导出目录无法创建：{output_dir}\n{exc}") from None
    format_key = args.format or settings.format_key or "html"
    scope = args.scope or settings.scope or "all"
    hashes = [] if args.no_hashes else (_collect_hashes(args.hashes) or settings.parse_hashes())
    scope_label = "指定作者" if hashes else scope
    template = args.template if args.template is not None else (settings.filename_template or None)
    use_cache = settings.use_cache if args.use_cache is None else args.use_cache
    cache_dir = Path(args.cache_dir) if args.cache_dir else settings.resolved_cache_dir(output_dir)
    cache_note = ""
    if use_cache or args.watch:
        # 关闭页面和图片缓存后，监控仍需在此目录保存每条规则的导出进度。
        from xdao.cache import resolve_cache_dir

        cache_dir, cache_note = resolve_cache_dir(cache_dir)
    client.image_cache_dir = cache_dir / "images" if use_cache else None

    print(f"导出目录：{output_dir}")
    print(f"格式：{format_key}（{EXPORTERS[format_key][1]}）｜范围：{scope_label}"
          f"｜缓存：{'启用' if use_cache else '关闭'}｜缓存目录：{cache_dir}")
    if format_key == "pdf":
        # 仅指定页码或关闭背景打印时也应显示实际设置。
        try:
            if pdf_options.needs_cdp:
                print(f"PDF 设置：{pdf_options.describe()}")
        except Exception:  # noqa: BLE001 - 设置摘要异常时仍可导出。
            pass
    if cache_note:
        print(f"注意：{cache_note}")
    # 输出配置和命令行合并后实际生效的范围，避免误将限页结果视为全串。
    range_text = f"默认最多 {SAFETY_MAX_PAGES} 页" if max_pages <= 0 else f"最多 {max_pages} 页"
    if limits.until_floor:
        range_text += f"，截止楼层 {limits.until_floor}（主帖为第 1 楼）"
    if limits.until_post_id:
        range_text += f"，截止回复号 No.{limits.until_post_id}"
    if limits:
        range_text += "，逐页抓取，含截止楼，先到即停"
    if until_thread_id is None:
        until_text = "串号不限"
    else:
        until_text = f"串号上限 {until_thread_id}（含上限）"
        if skipped_urls:
            until_text += f"，跳过 {len(skipped_urls)} 个超出上限的串"
    print(f"导出范围：{range_text}，{until_text}。")

    image_mode = args.image_mode or settings.image_mode or "embed"
    if image_mode == "folder" and format_key not in ("html", "markdown"):
        print("注意：「存到同名目录」只对 HTML 与 Markdown 生效，本次使用内嵌模式。")
        image_mode = "embed"

    if args.watch:
        from xdao.settings import normalize_watch_interval

        interval = normalize_watch_interval(args.interval or settings.watch_interval)
        targets = [
            WatchTarget(
                url,
                scope=scope,
                format_key=format_key,
                include_hashes=hashes,
                image_mode=image_mode,
                max_pages=max_pages,
                site=site,
            )
            for url in export_urls
        ]
        seconds = str(interval).removesuffix(".0")
        print(f"监控 {len(targets)} 个串，每 {seconds} 秒检查一次。按 Ctrl+C 退出。")

        def on_result(result) -> None:
            import time as _time

            stamp = _time.strftime("%H:%M:%S")
            if result.error:
                print(f"[{stamp}] {result.target.rule_label} 出错：{result.error}")
            elif result.exported:
                print(f"[{stamp}] {result.target.rule_label} → {result.exported.name}（{result.total_posts} 楼）{result.image_note}")
            else:
                print(f"[{stamp}] {result.target.rule_label} 无更新（{result.total_posts} 楼）{result.image_note}")

        def progress(message: str) -> None:
            print(f"    {message}")

        notifier = None
        if settings.notify and not args.no_notify:
            from xdao.notifications import Notifier

            notifier = Notifier(min_interval=settings.notify_interval)
            tip = "已开启" if notifier.available() else "当前环境不支持，仅在终端显示"
            print(f"桌面通知：{tip}")

        watch_options = dict(
            cache_dir=cache_dir, use_cache=use_cache, verify_cached=args.verify,
            browser_path=args.pdf_browser or settings.pdf_browser or None,
            pdf_options=pdf_options, font_size=font_size, page_workers=page_workers,
        )
        try:
            # 首轮显示抓取进度，后续轮次仅输出检查结果。
            for target in targets:
                result = check_once(client, target, output_dir, progress=progress, **watch_options)
                on_result(result)
                notify_result(notifier, result)
            watch_forever(
                client, targets, output_dir, interval,
                on_result=on_result, notifier=notifier, wait_first=True, **watch_options,
            )
        except KeyboardInterrupt:
            print("\n已停止监控。")
        return 0

    fetcher = CachedThreadFetcher(client, cache_dir=cache_dir, progress=lambda m: print(f"    {m}"),
                                 use_cache=use_cache, page_workers=page_workers, site=site)
    exporter = create_exporter(
        format_key,
        client,
        # 抓取结束后继续显示图片下载、排版和 PDF 渲染进度。
        progress=lambda message: print(f"    {message}"),
        filename_template=template,
        image_mode=image_mode,
        browser_path=args.pdf_browser or settings.pdf_browser or None,
        pdf_timeout=args.pdf_timeout,
        pdf_options=pdf_options,
        font_size=font_size,
        skip_existing=skip_existing,
        batch=len(export_urls) > 1,
    )
    if merge_export and not getattr(exporter, "supports_merge", False):
        print(
            f"    提示：{format_key} 不支持合并导出，将为每个串单独保存文件。",
            file=sys.stderr,
        )
        merge_export = False

    succeeded = 0
    reused = 0
    failed: list[str] = []
    # 终端输出可能被截断，日志保留完整的失败原因。
    log_lines: list[str] = [
        f"开始时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"导出目录：{output_dir}",
        f"格式：{format_key}｜范围：{scope_label}｜缓存：{'启用' if use_cache else '关闭'}",
        f"导出范围：{range_text}，{until_text}",
        f"正文字号：{font_size}px（只影响 HTML / PDF / EPUB）",
        "已存在就跳过：开启（跳过同名非空文件）" if skip_existing else "已存在就跳过：关闭",
        ("合并导出：开启（所有串保存到同一个文件）" if merge_export else "合并导出：关闭"),
        "",
    ]

    def size_hint(path: Path) -> str:
        # 保存成功后，读取文件大小失败不影响导出结果。
        try:
            return f"（{path.stat().st_size / 1024 / 1024:.1f} MB）"
        except OSError:
            return ""

    def missing_reason(pages: bool, images: bool) -> str:
        if pages:
            return "缺页且缺图" if images else "缺页"
        return "缺图" if images else ""

    merged_threads: list[ThreadData] = []
    report_entries: list[ReportEntry] = []
    merged_images = False
    omitted: tuple[str, ...] = ()
    started = time.time()
    for index, raw in enumerate(export_urls, start=1):
        print(f"[{index}/{len(export_urls)}] {raw}")
        log_lines.append(f"[{index}/{len(export_urls)}] {raw}")
        # 按已处理串的平均耗时估算剩余时间。
        done_before = index - 1
        if done_before > 0:
            average = (time.time() - started) / done_before
            remain = average * (len(export_urls) - done_before)
            eta = f"还剩 {len(export_urls) - done_before} 个串，按当前速度约 {human_duration(remain)}"
            print(f"    {eta}")
            log_lines.append(f"    {eta}")
        try:
            # 抓取器返回实际页数和中断原因，据此区分按上限完成和意外缺页。
            result = fetcher.fetch(
                raw, max_pages=max_pages, verify_cached=args.verify, site=site, **post_limit_kwargs(limits)
            )
            limited = reached_requested_limit(result, max_pages)
            missing = "" if limited else incomplete_note(result)
            thread = ThreadData(
                thread_id=result.meta.thread_id,
                title=result.meta.title,
                po_hash=result.meta.po_hash,
                posts=list(result.posts),
                site=getattr(result.meta, "site", "xdao"),
                has_failed_pages=bool(missing),
                limit_suffix=limit_suffix(limits),
            )
            report = ReportEntry.for_thread(
                thread, scope, hashes, note=missing,
                label=f"B岛 No.{thread.thread_id}" if thread.site == "bog" else str(thread.thread_id),
            )
            summary = f"    {report.post_summary} · {result.reason}"
            print(summary)
            log_lines.append(summary)
            if note := getattr(result, "limit_note", ""):
                print(f"    {note}")
                log_lines.append(f"    {note}")
            if limited:
                limited_note = f"    已按设置抓取前 {max_pages} 页。"
                print(limited_note)
                log_lines.append(limited_note)
            elif missing:
                print(f"    注意：{missing}", file=sys.stderr)
                log_lines.append(f"    注意：{missing}")
            elif getattr(result, "retry_note", ""):
                print(f"    {result.retry_note}")
                log_lines.append(f"    {result.retry_note}")
            if getattr(result, "cache_warning", ""):
                # 缓存目录变更或写入失败会影响下次续传。
                print(f"    提示：{result.cache_warning}", file=sys.stderr)
                log_lines.append(f"    提示：{result.cache_warning}")
            if merge_export:
                merged_threads.append(thread)
                report_entries.append(report)
                print("    已加入合并队列，抓取结束后统一保存。")
                log_lines.append("    已加入合并队列")
                continue
            path = exporter.save(thread, scope, output_dir, include_hashes=hashes)
            skipped = getattr(exporter, "last_skipped", False)
            if skipped:
                reused += 1
            else:
                report.output = path.name
                report.missing_images = take_missing_images(exporter)
                report_entries.append(report)
                succeeded += 1
            reason = missing_reason(bool(report.note), bool(report.missing_images))
            action = f"已保存部分内容（{reason}）" if reason else "完成"
            if skipped:
                action = "跳过已有成品"
            message = f"    {action}：{path}{size_hint(path)}"
            print(message)
            log_lines.append(message)
            # 记录实际保存格式与请求格式不同的原因，例如 PDF 渲染失败后改存 HTML。
            note = getattr(exporter, "fallback_note", "")
            if note:
                print(f"    说明：{note}")
                log_lines.append(f"    说明：{note}")
        except Exception as exc:
            failed.append(raw)
            # 导出器在批次内复用，失败时也要清空本串的缺图记录。
            take_missing_images(exporter)
            detail = str(exc) if isinstance(exc, XdaoError) else f"{type(exc).__name__}: {exc}"
            print(f"    失败：{detail}", file=sys.stderr)
            log_lines.append(f"    失败：{detail}")

    if merge_export and merged_threads:
        try:
            merged_path = exporter.save_many(
                prepare_merge(merged_threads, report_entries, failed, site=site),
                scope, output_dir, include_hashes=hashes,
            )
        except Exception as exc:
            # 合并文件保存失败时，所有输入都需要重试。
            failed = list(export_urls)
            report_entries.clear()
            detail = str(exc) if isinstance(exc, XdaoError) else f"{type(exc).__name__}: {exc}"
            print(f"    合并失败：{detail}", file=sys.stderr)
            log_lines.append(f"    合并失败：{detail}")
        else:
            omitted = finish_merged_report(report_entries, exporter, merged_path)
            merged_images = any(entry.merged_file and entry.missing_images for entry in report_entries)
            reason = missing_reason(any(entry.note for entry in report_entries), merged_images)
            action = f"合并文件已保存（{reason}）" if reason else "合并完成"
            if omitted:
                action = "合并文件不完整，未收录 " + "、".join(omitted)
                if reason:
                    action += f"，另有{reason}"
            if getattr(exporter, "last_skipped", False):
                reused = len(merged_threads)
                action = "跳过已有成品"
            else:
                succeeded = len(merged_threads)
            message = f"    {action}：{merged_path}{size_hint(merged_path)}"
            print(message)
            log_lines.append(message)
            note = getattr(exporter, "fallback_note", "")
            if note:
                print(f"    说明：{note}")
                log_lines.append(f"    说明：{note}")

    # 记录缺页、缺图和合并文件未收录的串。
    report_label = "合并导出报告" if omitted else "缺页/缺图的清单"
    try:
        report_path = write_report(output_dir, report_entries)
    except OSError as exc:
        report_path = None
        print(f"    无法写入{report_label}：{exc}", file=sys.stderr)
    if report_path is not None:
        print(f"    {report_label}：{report_path}")
        log_lines.append(f"{report_label}：{report_path}")

    demoted = getattr(fetcher, "page_workers", None)
    if isinstance(demoted, int) and demoted < page_workers:
        hint = "服务器已限流，本次已改为逐页抓取。下次可用 --page-workers 1 直接逐页抓取。"
        print(f"    提示：{hint}")
        log_lines.append(f"    提示：{hint}")

    # 每个串只归入一类。合并文件缺图时无法反推到具体串，单独提示。
    incomplete = Counter(
        missing_reason(bool(entry.note), bool(entry.missing_images))
        for entry in report_entries if entry.has_problem and not entry.merged_file
    )
    has_issues = bool(incomplete or merged_images or omitted)
    partial_failure = args.fail_on_partial and has_issues
    if has_issues or reused:
        summary = f"共 {len(export_urls)} 个串" if has_issues else f"新导出 {succeeded} 个串"
        if omitted:
            summary += "，合并文件不完整"
        if incomplete:
            summary += "，其中 " + "，".join(f"{n} 个串{reason}" for reason, n in incomplete.items())
        if merged_images:
            summary += "，合并文件有缺图"
        if reused:
            summary += f"，跳过已有成品 {reused} 个串"
        if failed:
            summary += f"，失败 {len(failed)} 个"
        summary += "。"
    else:
        summary = f"全部处理完毕：成功 {succeeded} / {len(export_urls)} 个。"
    if 0 < reused == len(export_urls):
        summary += "全部跳过，同名文件未更新。要重导，请先备份，再用 --no-skip-existing 取消跳过。"
    if partial_failure:
        summary += "已启用 --fail-on-partial，退出码为 1。"
    print(summary)
    log_lines.append("")
    log_lines.append(summary)
    if failed:
        print(f"失败 {len(failed)} 个：" + "、".join(failed), file=sys.stderr)
        log_lines.append("失败清单：" + "、".join(failed))

    try:
        (output_dir / "xdao-export.log").write_text(
            "\n".join(log_lines) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        print(f"    无法写入日志 xdao-export.log：{exc}", file=sys.stderr)
    else:
        if failed:
            print("失败原因已写入导出目录中的 xdao-export.log。", file=sys.stderr)

    if failed or partial_failure:
        return 1
    return 0


def _watch_list_command(args: argparse.Namespace) -> int:
    """在创建网络客户端前处理监控列表的本地导入与导出。"""
    if args.watch_export is not None and args.watch_import is not None:
        print("--watch-export 与 --watch-import 只能用一个。", file=sys.stderr)
        return 2
    if args.watch_import_replace and args.watch_import is None:
        print("--watch-import-replace 必须与 --watch-import 一起使用。", file=sys.stderr)
        return 2
    if not (args.watch_export or args.watch_import or "").strip():
        print("请指定监控列表的文件路径。", file=sys.stderr)
        return 2

    from xdao import watch_list
    from xdao.settings import AppSettings

    settings = AppSettings.load()
    if settings.load_failed:
        print("无法读取配置，已停止操作。请先备份并检查配置文件，再重试。", file=sys.stderr)
        return 2

    parsed = watch_list.saved_targets(settings.watch_targets)
    existing = [target for target in parsed if target is not None]
    invalid = len(parsed) - len(existing)
    if args.watch_export:
        if invalid and not existing:
            print(f"现有监控列表的 {invalid} 条规则均无效，未导出文件。", file=sys.stderr)
            return 2
        if invalid:
            print(f"导出时已跳过 {invalid} 条无效监控规则。", file=sys.stderr)
        try:
            written = watch_list.export_targets(existing, args.watch_export, config_path=settings.config_path)
        except watch_list.WatchListError as exc:
            print(f"导出监控列表失败：{exc}", file=sys.stderr)
            return 2
        print(f"已导出 {len(existing)} 个监控串：{written}")
        if not existing:
            print("监控列表为空，已导出空列表。")
        return 0

    try:
        result = watch_list.import_targets(existing, args.watch_import)
    except watch_list.WatchListError as exc:
        print(f"导入监控列表失败：{exc}", file=sys.stderr)
        return 2

    if args.watch_import_replace:
        # 替换模式也要保留导入文件中与原列表完全相同的条目。
        replacement = result.added + result.duplicates
        kept = len(result.duplicates)
        if result.total and not replacement:
            print("文件中没有有效的监控规则，未替换现有列表。", file=sys.stderr)
            for reason, who in result.skipped:
                print(f"  跳过 {who}：{reason}", file=sys.stderr)
            return 2
        settings.watch_targets = [target.to_dict() for target in replacement]
        total = len(replacement)
    else:
        # 现有记录可能含未知字段或暂时无法解析的规则，合并时只追加新规则。
        settings.watch_targets.extend(target.to_dict() for target in result.added)
        total = len(existing) + len(result.added)
        kept = 0
    if (args.watch_import_replace or result.added) and not settings.save():
        print("监控列表保存失败，请检查配置目录权限。", file=sys.stderr)
        return 2
    if invalid:
        action = "已随原列表替换" if args.watch_import_replace else "已原样保留"
        print(f"原监控列表中有 {invalid} 条无效规则，{action}。", file=sys.stderr)
    verb = "替换现有列表" if args.watch_import_replace else "合并列表"
    tail = f"，保留 {kept} 个相同条目" if kept else ""
    print(f"已{verb}，新增 {len(result.added)} 个监控串{tail}，共 {total} 条有效规则。")
    for reason, who in result.skipped:
        # 相同条目在合并时跳过，在替换时保留。
        mark = "保留" if args.watch_import_replace and reason == watch_list.EXISTING_RULE else "跳过"
        print(f"  {mark} {who}：{reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.apply_update:
        # 升级辅助进程不执行其他命令。
        return apply_update(list(args.apply_update))

    if args.offline and (args.check_update or args.check_update_json):
        print("--offline 与 --check-update 不能一起用。检查版本需要联网。", file=sys.stderr)
        return 2
    if args.offline and not (args.selftest or args.selftest_json):
        print("--offline 必须与 --selftest 或 --selftest-json 一起使用。", file=sys.stderr)
        return 2
    if args.selftest or args.selftest_json:
        # 自检模式下将浏览器启动检查并入同一份报告。
        return selftest(
            json_output=args.selftest_json,
            offline=args.offline,
            browser=bool(args.check_browser or args.check_browser_json),
        )

    if args.check_browser or args.check_browser_json:
        return check_browser(json_output=args.check_browser_json)

    if args.check_update or args.check_update_json:
        return check_update(json_output=args.check_update_json)

    if args.watch_export is not None or args.watch_import is not None or args.watch_import_replace:
        return _watch_list_command(args)

    if args.pdfdiag:
        from tools.pdf_diag import main as pdf_diag_main

        return pdf_diag_main()

    if args.threads or args.input:
        # 在命令行入口统一报告异常，避免窗口版弹出未处理异常对话框。
        from xdao.client import XdaoError

        try:
            return run_cli(args)
        except KeyboardInterrupt:
            print("已中断。", file=sys.stderr)
            return 130
        except XdaoError as exc:
            print(f"失败：{exc}", file=sys.stderr)
            return 1
        except Exception as exc:  # noqa: BLE001 - 未知错误保留异常类型供诊断。
            print(f"失败：{type(exc).__name__}: {exc}", file=sys.stderr)
            print(
                "发生意外错误。请在项目问题页面附上错误信息和复现步骤。\n"
                "https://github.com/XiaoFeng7418/xdao-export/issues",
                file=sys.stderr,
            )
            return 1

    # 未指定串号或清单时，按启动选项和用户偏好选择图形界面。
    from xdao.desktop import probe_marker

    mode = os.environ.get("XDAO_UI", "auto").strip().lower() or "auto"
    supported = sys.platform == "win32" and sys.version_info >= (3, 11)
    if mode == "auto" and supported and not probe_marker():
        from xdao.settings import AppSettings

        extra = AppSettings.load().extra
        if isinstance(extra, dict) and extra.get("prefer_classic") is True:
            mode = "tk"
    if mode == "webview" or (mode == "auto" and supported):
        from xdao.desktop.launcher import run_desktop

        return run_desktop(automatic=mode == "auto")

    from xdao.gui import run

    run()
    return 0


if __name__ == "__main__":
    # 统一处理参数解析、读取配置和启动界面时的异常，保留 argparse 的退出码。
    try:
        code = main()
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        code = 130
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, SystemExit):
            raise
        print(f"启动失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        print(
            "请检查配置文件 %APPDATA%\\xdao-export\\config.json 及其目录权限。\n"
            "若仍无法启动，请在项目问题页面附上错误信息和复现步骤。\n"
            "https://github.com/XiaoFeng7418/xdao-export/issues",
            file=sys.stderr,
        )
        code = 1
    raise SystemExit(code)
