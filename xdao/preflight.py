"""生成本机环境、浏览器启动与联网检查报告。

本机检查只读取配置并测试目录写入权限，不保存设置。浏览器启动和联网检查
由调用方单独发起。JSON 中保留原有字段名及 ok、warn、fail 状态值。
"""

from __future__ import annotations

import json
import platform
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__, browser_flags, cache, settings as settings_mod
from .browser_login import find_browser
from .paths import can_write_dir

STATUS_LABELS = {"ok": "通过", "warn": "注意", "fail": "失败"}


@dataclass
class Check:
    """一项检查的结果。"""

    name: str
    status: str
    detail: str
    advice: str = ""

    @property
    def label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    def line(self) -> str:
        text = f"[{self.label}] {self.name}：{self.detail}"
        if self.advice:
            text += f"\n        建议：{self.advice}"
        return text


@dataclass
class Report:
    """自检报告，按执行顺序保存各项结果。"""

    checks: list[Check] = field(default_factory=list)

    def add(
        self,
        check: "Check | None" = None,
        *,
        name: str = "",
        status: str = "ok",
        detail: str = "",
        advice: str = "",
    ) -> Check:
        """添加已有检查结果，或用传入字段创建结果。"""
        if check is None:
            if not name:
                raise ValueError("必须提供 Check 对象或检查项目名称。")
            check = Check(name=name, status=status, detail=detail, advice=advice)
        self.checks.append(check)
        return check

    def extend(self, checks: list[Check]) -> None:
        self.checks.extend(checks)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.status == "fail"]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.status == "warn"]

    def summary(self) -> str:
        failed, warned = len(self.failures), len(self.warnings)
        if failed:
            return f"自检未通过。{failed} 项失败，{warned} 项需注意。请查看失败项的说明和建议。"
        if warned:
            return f"自检通过，{warned} 项需注意。"
        return "自检全部通过。"

    def render(self) -> str:
        lines = [check.line() for check in self.checks]
        lines.append("")
        lines.append(self.summary())
        return "\n".join(lines)

    def to_json(self) -> str:
        payload = {
            "程序版本": __version__,
            "检查结果": [
                {
                    "项目": c.name,
                    "结论": c.label,
                    "状态": c.status,
                    "说明": c.detail,
                    "怎么办": c.advice,
                }
                for c in self.checks
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)


def environment_lines() -> list[str]:
    """报告开头列出程序版本和运行环境。"""
    frozen = "是（免安装版）" if browser_flags.is_frozen() else "否（源码运行）"
    return [
        f"程序版本：{__version__}",
        f"Python：{platform.python_version()}（{sys.executable}）",
        f"系统：{platform.platform()}",
        f"打包运行：{frozen}",
    ]


def _check_running_mode() -> Check:
    frozen = browser_flags.is_frozen()
    flags = browser_flags.launch_flags()
    if frozen:
        return Check(
            name="运行方式",
            status="ok",
            detail=f"免安装版，浏览器附加启动参数：{'、'.join(flags) or '无'}",
        )
    return Check(
        name="运行方式",
        status="ok",
        detail="源码运行，使用浏览器默认安全设置",
    )


def _check_config(config_dir: Path) -> Check:
    writable = can_write_dir(config_dir)
    if writable:
        return Check(name="配置目录", status="ok", detail=f"可写，路径为 {config_dir}")
    return Check(
        name="配置目录",
        status="fail",
        detail=f"无法写入 {config_dir}",
        advice="登录状态和导出偏好可能无法保存。请检查目录写入权限及系统防护记录。"
        "使用免安装版时，也可运行「诊断写入-双击运行.cmd」检查目录权限。",
    )


_CONFIG_RECOVERY = "请先备份配置文件，再将原文件移出配置目录并重启。程序将使用默认设置，可能需要重新登录。"


def _check_config_file(config_path: Path) -> Check:
    if not config_path.exists():
        return Check(name="配置文件", status="ok", detail=f"尚未创建 {config_path}（首次运行时正常）")
    try:
        raw = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        return Check(name="配置文件", status="fail", detail=f"无法读取：{exc}")
    except UnicodeDecodeError:
        return Check(
            name="配置文件",
            status="fail",
            detail="配置文件不是有效的 UTF-8 文本",
            advice=_CONFIG_RECOVERY,
        )
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return Check(
            name="配置文件",
            status="fail",
            detail=f"不是有效的 JSON（{exc}）",
            advice=_CONFIG_RECOVERY,
        )
    if not isinstance(data, dict):
        return Check(
            name="配置文件",
            status="fail",
            detail="配置文件的顶层必须是 JSON 对象",
            advice=_CONFIG_RECOVERY,
        )
    return Check(name="配置文件", status="ok", detail=f"已读取 {len(data)} 项设置")


def _check_export_dir(output_dir: str) -> Check:
    if not output_dir:
        return Check(
            name="导出目录",
            status="ok",
            detail="未指定导出目录，默认使用「文档\\X岛备份」，导出时自动创建",
        )
    target = Path(output_dir)
    if can_write_dir(target):
        return Check(name="导出目录", status="ok", detail=f"可写，路径为 {target}")
    return Check(
        name="导出目录",
        status="fail",
        detail=f"无法写入 {target}",
        advice="请重新选择可写的导出目录。导出时如有可用的备用目录，程序会切换并提示保存位置。",
    )


def _check_cache_dir(preferred: str, output_dir: str = "") -> Check:
    try:
        # 没有单独设置缓存路径时，三个导出入口都使用导出目录下的 .cache。
        if preferred.strip():
            requested = Path(preferred.strip())
        else:
            output = Path(output_dir) if output_dir else Path.home() / "Documents" / "X岛备份"
            requested = cache.default_cache_dir(output)
            # 写入检查会创建父目录。首次启动时不要因自检或升级在文档目录下创建空文件夹。
            if not output_dir and not output.exists():
                return Check(
                    name="缓存目录",
                    status="ok",
                    detail=f"默认使用 {requested}（导出目录尚未创建，未测试写入）",
                )
        candidates = cache.cache_dir_candidates(requested)
        chosen, note = cache.resolve_cache_dir(requested)
    except Exception as exc:
        return Check(
            name="缓存目录",
            status="fail",
            detail=f"无法确定缓存位置：{type(exc).__name__}: {exc}",
            advice="请检查用户目录和系统临时目录是否可用。",
        )
    writable = [path for path in candidates if can_write_dir(path)]
    if not writable:
        return Check(
            name="缓存目录",
            status="fail",
            detail=f"{len(candidates)} 个候选目录均不可写",
            advice="请在「设置 → 缓存」中指定可写目录。缓存不可用时，程序需要重新下载页面和图片。",
        )
    status = "ok" if not note else "warn"
    detail = f"首选目录 {candidates[0]} 不可写，改用 {chosen}" if note else f"使用 {chosen}"
    detail += f"（{len(candidates)} 个候选目录中有 {len(writable)} 个可写）"
    return Check(name="缓存目录", status=status, detail=detail)


def _check_browser(explicit: str) -> Check:
    try:
        found = find_browser(explicit or None, None)
    except Exception as exc:
        return Check(
            name="浏览器",
            status="fail",
            detail=f"查找浏览器失败：{type(exc).__name__}: {exc}",
            advice="请在「设置 → 导出 → PDF 浏览器」中指定浏览器可执行文件的完整路径。",
        )
    if found is None:
        return Check(
            name="浏览器",
            status="fail",
            detail="未找到支持的浏览器",
            advice="导出 PDF 和「用浏览器登录」需要浏览器。请安装 Edge 或 Chrome，或在「设置 → 导出 → PDF 浏览器」"
            "中指定路径。HTML、TXT、Markdown 和 EPUB 导出不受影响。",
        )
    source = "自动找到"
    if explicit:
        source = "手动指定" if Path(explicit) == Path(found.path) else "指定路径不可用，自动找到"
    return Check(
        name="浏览器",
        status="ok",
        detail=f"{source} {found.name}：{found.path}（仅检查路径，未测试启动）",
    )


def _check_exporters() -> Check:
    try:
        from .exporters import EXPORTERS
    except Exception as exc:
        return Check(
            name="导出格式",
            status="fail",
            detail=f"导入失败：{type(exc).__name__}: {exc}",
            advice="请检查程序文件是否完整，必要时重新下载并解压。",
        )
    names = "、".join(EXPORTERS)
    return Check(name="导出格式", status="ok", detail=f"可用：{names}")


def _loaded_settings():
    """读取自检所需的配置，便于测试时替换。"""
    return settings_mod.AppSettings.load()


def browser_start_checks(
    explicit: str = "", *, timeout: float | None = None, settings=None
) -> Report:
    """将浏览器测试结果追加到自检报告中，保留每次尝试的独立状态。"""
    from . import browser_check

    if settings is None:
        settings = _loaded_settings()
    if not explicit:
        explicit = getattr(settings, "pdf_browser", "") or ""
    if timeout is None:
        timeout = browser_check.DEFAULT_TIMEOUT
    report = browser_check.check_all(explicit, timeout=timeout)
    good = report.first_ok()
    checks: list[Check] = []
    for item in report.checks:
        advice = ""
        if not item.found:
            advice = (
                "请安装 Edge、Chrome、Chromium 或 Brave，"
                "或在「设置 → 导出 → PDF 浏览器」中指定浏览器可执行文件的完整路径。"
            )
        elif not item.ok:
            advice = (
                "请检查浏览器能否启动、本地调试端口是否可用。"
                "如需「用浏览器登录」，可在「设置 → 导出 → PDF 浏览器」中指定其他浏览器，"
                "也可选择「直接粘贴饼干登录」。"
            )
        checks.append(
            Check(
                name=f"浏览器启动·{item.name}",
                status="ok" if item.ok else "fail",
                detail=item.description(),
                advice=advice,
            )
        )
    if good is not None:
        checks.append(
            Check(
                name="浏览器启动",
                status="ok",
                detail=f"{good.name} 已通过启动和响应测试。本次测试未验证登录状态。",
            )
        )
    elif report.checks:
        checks.append(
            Check(
                name="浏览器启动",
                status="fail",
                detail="没有浏览器通过启动和响应测试。",
                advice="请查看各浏览器的检查结果，或选择「直接粘贴饼干登录」。",
            )
        )
    return Report(checks)


def run_local_checks(
    *,
    config_path: Path | None = None,
    output_dir: str | None = None,
    cache_dir: str | None = None,
    browser_path: str | None = None,
) -> Report:
    """检查本机环境，不联网、不保存设置、不启动浏览器。"""
    if config_path is None:
        config_path = settings_mod.app_config_dir() / "config.json"
    config_path = Path(config_path)

    if output_dir is None or cache_dir is None or browser_path is None:
        loaded = _loaded_settings()
        if output_dir is None:
            output_dir = loaded.output_dir or ""
        if cache_dir is None:
            cache_dir = loaded.cache_dir or ""
        if browser_path is None:
            browser_path = loaded.pdf_browser or ""

    report = Report()
    report.add(_check_running_mode())
    report.add(_check_config(config_path.parent))
    report.add(_check_config_file(config_path))
    report.add(_check_export_dir(output_dir))
    report.add(_check_cache_dir(cache_dir, output_dir))
    report.add(_check_browser(browser_path))
    report.add(_check_exporters())
    return report


def run_network_checks() -> list[Check]:
    """使用默认客户端检查接口连接和示例串读取。代理设置来自环境变量。"""
    from .client import XdaoClient, XdaoError

    client = XdaoClient()
    reachable = Check(name="联网·接口连接", status="ok", detail="")
    try:
        cdn = client.update_cdn_path()
    except XdaoError as exc:
        return [
            Check(
                name="联网·接口连接",
                status="fail",
                detail=f"连接失败：{exc}",
                advice="请检查网络连接和防火墙设置。联网自检使用环境变量中的代理，未读取应用内的代理设置。",
            )
        ]
    reachable.detail = f"接口已响应，图片服务器地址为 {cdn}"

    try:
        data = client.fetch_thread_page(50000001, 1)
    except XdaoError as exc:
        return [reachable, Check(name="联网·取串接口", status="fail", detail=f"读取示例串失败：{exc}")]
    if isinstance(data, dict) and data.get("success") is False:
        return [
            reachable,
            Check(name="联网·取串接口", status="fail", detail=f"接口返回错误：{data.get('error') or '未提供错误说明'}"),
        ]
    title = data.get("title") if isinstance(data, dict) else None
    return [
        reachable,
        Check(name="联网·取串接口", status="ok", detail=f"已收到示例串响应（标题：{title or '无标题'}）"),
    ]
