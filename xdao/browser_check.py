"""使用临时资料目录测试浏览器能否启动并响应本地调试请求。

命令行 --check-browser 和自检窗口的「测试浏览器」使用此模块。
默认本机自检只查找浏览器，不创建浏览器进程。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .browser_login import (
    BrowserInfo,
    CdpError,
    LoginBrowser,
    browser_candidates,
    find_browser,
)

# 每个浏览器的启动超时（秒）和每轮最多测试的浏览器数量。
DEFAULT_TIMEOUT = 12.0
DEFAULT_LIMIT = 3
EXITED_EARLY = "浏览器启动后立即退出"


@dataclass
class BrowserCheck:
    """单个浏览器的启动和响应测试结果。"""

    name: str
    path: str
    ok: bool
    detail: str
    port: int = 0
    seconds: float = 0.0
    exit_code: int | None = None
    found: bool = True

    def description(self) -> str:
        """供独立测试和综合自检共用，避免重复显示状态和浏览器名称。"""
        if not self.found:
            return self.detail or "未找到浏览器，请检查安装位置。"
        if not self.ok:
            return self.detail
        version = f"（{self.detail}）" if self.detail else ""
        return f"启动成功{version}，调试端口 {self.port} 响应正常，启动耗时 {self.seconds:.1f} 秒。"

    def line(self) -> str:
        label = "通过" if self.ok else "失败"
        return f"[{label}] {self.name}：{self.description()}"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.path,
            "ok": self.ok,
            "detail": self.detail,
            "port": self.port,
            "seconds": round(self.seconds, 2),
            "exit_code": self.exit_code,
            "found": self.found,
        }


@dataclass
class BrowserReport:
    """按测试顺序保存各浏览器的结果。"""

    checks: list[BrowserCheck]

    @property
    def ok(self) -> bool:
        """至少一个浏览器启动并响应即通过独立测试。"""
        return any(check.ok for check in self.checks)

    @property
    def failures(self) -> list[BrowserCheck]:
        return [check for check in self.checks if not check.ok]

    def first_ok(self) -> BrowserCheck | None:
        for check in self.checks:
            if check.ok:
                return check
        return None

    def render(self) -> str:
        lines = [check.line() for check in self.checks]
        lines.append("")
        good = self.first_ok()
        if good is not None:
            lines.append(f"{good.name} 已通过启动和响应测试（{good.path}）。本次测试未验证登录状态。")
            for check in self.failures:
                if check.found:
                    lines.append(
                        f"[注意] {check.name} 未通过测试。可在「设置 → 导出 → PDF 浏览器」中指定 {good.name} 的路径。"
                    )
                    break
        else:
            if any(check.found for check in self.checks):
                lines.append("没有浏览器通过测试。请检查浏览器能否正常启动，以及本地调试端口是否可用。")
            else:
                lines.append("请安装 Edge 或 Chrome，或在「设置 → 导出 → PDF 浏览器」中指定浏览器路径。")
            lines.append("也可选择「直接粘贴饼干登录」。")
        return "\n".join(lines)

    def to_json(self) -> str:
        return json.dumps(
            {
                "ok": self.ok,
                "checks": [check.to_dict() for check in self.checks],
                "usable": (self.first_ok().name if self.first_ok() else ""),
            },
            ensure_ascii=False,
            indent=2,
        )


def _short_reason(exc: BaseException) -> str:
    """保留错误说明的首句或首行。"""
    text = str(exc).strip() or type(exc).__name__
    for mark in ("。", "\n"):
        head, sep, _ = text.partition(mark)
        if sep:
            return head + mark if mark == "。" else head
    return text


def _exit_code_from(message: str) -> int | None:
    """从错误信息中提取进程退出码，保留负号。"""
    import re

    match = re.search(r"退出码\s*(-?\d+)", message)
    return int(match.group(1)) if match else None


def _browser_signature(port: int, timeout: float = 3.0) -> str:
    """读取浏览器版本，确认本地调试服务可用。仅生成端口文件不足以判断启动成功。"""
    from .cdp import CdpError, _http_json

    try:
        data = _http_json(f"http://127.0.0.1:{port}/json/version", timeout=timeout)
    except (CdpError, OSError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("Browser") or "")


def check_one(
    info: BrowserInfo,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    root: Path | None = None,
) -> BrowserCheck:
    """仅测试指定浏览器，禁用备用资料目录，以免误用其他进程的调试端口。"""
    started = time.monotonic()
    profile = Path(
        tempfile.mkdtemp(prefix="xdao-browser-check-", dir=str(root) if root else None)
    )
    browser = LoginBrowser(info, profile, "", timeout=timeout)
    browser.fallback_profiles = False
    result: BrowserCheck
    try:
        browser.start()
        elapsed = time.monotonic() - started
        # 读取到端口后进程仍可能退出。关闭前检查进程和调试服务的实际状态。
        code = browser.process.poll() if browser.process is not None else None
        signature = _browser_signature(browser.port) if code is None and browser.port else ""
        if code is not None:
            result = BrowserCheck(
                name=info.name,
                path=str(info.path),
                ok=False,
                detail=f"{EXITED_EARLY}（退出码 {code}）。",
                port=browser.port,
                seconds=elapsed,
                exit_code=code,
            )
        elif not signature:
            result = BrowserCheck(
                name=info.name,
                path=str(info.path),
                ok=False,
                detail=f"调试端口 {browser.port} 未返回有效的浏览器版本信息。",
                port=browser.port,
                seconds=elapsed,
            )
        else:
            result = BrowserCheck(
                name=info.name,
                path=str(info.path),
                ok=True,
                detail=signature,
                port=browser.port,
                seconds=elapsed,
            )
    except BaseException as exc:  # noqa: BLE001
        elapsed = time.monotonic() - started
        text = f"{type(exc).__name__}: {exc}" if not isinstance(exc, CdpError) else str(exc)
        result = BrowserCheck(
            name=info.name,
            path=str(info.path),
            ok=False,
            detail=_short_reason(exc) if isinstance(exc, CdpError) else text,
            seconds=elapsed,
            exit_code=_exit_code_from(str(exc)),
        )
    browser.stop()
    shutil.rmtree(profile, ignore_errors=True)
    return result


def check_all(
    explicit: str = "",
    *,
    timeout: float = DEFAULT_TIMEOUT,
    limit: int = DEFAULT_LIMIT,
    env: dict | None = None,
    progress: Callable[[str], None] | None = None,
) -> BrowserReport:
    """从指定或默认浏览器开始，按顺序测试，首次通过或达到上限时停止。"""
    head = find_browser(explicit or None, env)
    if head is None:
        return BrowserReport(
            [
                BrowserCheck(
                    name="浏览器",
                    path=explicit,
                    ok=False,
                    found=False,
                    detail="未找到 Edge、Chrome、Chromium 或 Brave。",
                )
            ]
        )
    candidates: list[BrowserInfo] = [head]
    for info in browser_candidates(head):
        if all(info.path != seen.path for seen in candidates):
            candidates.append(info)
    checks: list[BrowserCheck] = []
    for info in candidates[: max(1, limit)]:
        if progress is not None:
            progress(f"正在测试 {info.name}（{info.path}）…")
        check = check_one(info, timeout)
        checks.append(check)
        if check.ok:
            break
    return BrowserReport(checks)
