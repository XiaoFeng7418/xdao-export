"""应用更新和开发工具共用的 GitHub 请求、代理与 Git 命令封装。

本模块仅依赖标准库。调用方可分别指定超时、重试策略和错误提示。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Sequence

#: GitHub REST API 根地址。
API_BASE = "https://api.github.com"

#: 单次请求的默认超时（秒）。
DEFAULT_TIMEOUT = 120.0

#: CI 日志只重试这些状态码，其他脚本默认重试 429 和所有 5xx。
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


class ApiError(RuntimeError):
    """GitHub 或 Git 命令失败。各工具沿用同一异常类型，兼容原有捕获逻辑。"""


def gh_token(
    *,
    env_names: Sequence[str] = ("GITHUB_TOKEN", "GH_TOKEN"),
    error: Callable[[str], BaseException] = ApiError,
    missing: str = "找不到 gh（{gh}）；请先 gh auth login，或设置 XDAO_GH 指向 gh.exe",
    failed: str = "取不到 gh 令牌，请先 gh auth login",
) -> str:
    """依次读取 ``env_names`` 中的环境变量，均未设置时执行 ``gh auth token``。

    默认优先使用 ``GITHUB_TOKEN``，CI 日志工具优先使用 ``GH_TOKEN``。
    ``XDAO_GH`` 可指定 gh 路径。失败时用 ``error`` 构造异常，找不到命令时
    用 ``missing`` 模板填入 ``{gh}``，命令失败或输出为空时用 ``failed``
    模板填入 ``{gh}`` 和 ``{stderr}``。
    """
    for name in env_names:
        value = os.environ.get(name)
        if value:
            return value.strip()
    gh = os.environ.get("XDAO_GH") or "gh"
    try:
        out = subprocess.run([gh, "auth", "token"], capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise error(missing.format(gh=gh)) from exc
    if out.returncode != 0 or not out.stdout.strip():
        raise error(failed.format(gh=gh, stderr=out.stderr.strip()))
    return out.stdout.strip()


def _env_proxy() -> str:
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return ""


def _winreg_proxy() -> str:
    """读取 Windows Internet 选项，代理未启用或读取失败时返回空字符串。"""
    try:
        import winreg
    except ImportError:
        return ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return ""
    if not enabled or not server:
        return ""
    text = str(server)
    # 按协议分别配置时只取 HTTPS 对应的代理。
    if "=" in text:
        for item in text.split(";"):
            name, _, value = item.partition("=")
            if name.strip().lower() == "https" and value.strip():
                return value.strip()
        return ""
    return text


def _usable_proxy(text: str) -> str:
    """为缺少协议的代理地址补充 http://，要求地址包含主机和端口。"""
    candidate = (text or "").strip()
    if not candidate:
        return ""
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""
    if not parsed.hostname or not parsed.port:
        return ""
    return candidate


def detect_proxy() -> str:
    """更新代理独立于 X 岛代理，优先读取环境变量，再查 Windows 设置。空字符串表示直连。"""
    return _usable_proxy(_env_proxy()) or _usable_proxy(_winreg_proxy())


def proxy_handlers(proxy: str = "") -> list[urllib.request.BaseHandler]:
    """为 HTTP 和 HTTPS 创建代理处理器。

    直连时显式传入空字典，防止 urllib 自动继承系统代理。
    """
    if proxy:
        return [urllib.request.ProxyHandler({"http": proxy, "https": proxy})]
    return [urllib.request.ProxyHandler({})]


def build_opener_with_proxy(proxy: str = "") -> urllib.request.OpenerDirector:
    """创建按指定代理访问 GitHub 的 opener，默认直连。"""
    return urllib.request.build_opener(*proxy_handlers(proxy))


def default_backoff(tries: int) -> float:
    """第 ``tries`` 次失败后等待 ``2 × tries`` 秒，次数从 1 开始。"""
    return 2.0 * tries


def linear_backoff(
    tries: int,
    *,
    seconds_per_try: float = 2.0,
    limit: float | None = None,
) -> float:
    """返回 ``seconds_per_try × tries`` 秒的线性退避时间，可用 ``limit`` 限制上限。"""
    wait = seconds_per_try * tries
    return min(limit, wait) if limit is not None else wait


def should_retry(code: int, tries: int = 1, attempts: int = 0) -> bool:
    """默认重试 429 和所有 5xx 响应。"""
    return code == 429 or 500 <= code < 600


def should_retry_ci(code: int, tries: int = 1, attempts: int = 0) -> bool:
    """CI 日志仅在状态码属于 RETRY_STATUS 且仍有剩余次数时重试。"""
    return code in RETRY_STATUS and tries < attempts


def request_bytes(
    method: str,
    path: str,
    *,
    token: str = "",
    payload: Any = None,
    base_url: str = API_BASE,
    timeout: float = DEFAULT_TIMEOUT,
    user_agent: str,
    accept: str = "application/vnd.github+json",
    api_version: str = "",
    attempts: int = 5,
    should_retry: Callable[[int, int, int], bool] = should_retry,
    backoff: Callable[[int], float] = default_backoff,
    sleep_on_last_failure: bool = False,
    on_retry: Callable[[int, float, BaseException, BaseException], None] | None = None,
    error: Callable[[str], BaseException] = ApiError,
    http_failure: Callable[[int, str], str] | None = None,
    retry_error: Callable[[urllib.error.HTTPError, str], BaseException] | None = None,
    gave_up: Callable[[BaseException], str] | None = None,
    chain_gave_up: bool = False,
    detail_bytes: int = 300,
    detail_repr: bool = False,
    parse: Callable[[bytes], Any] | None = None,
) -> Any:
    """请求 GitHub，返回响应字节或 ``parse(body)`` 的结果。

    ``path`` 以 http 开头时直接使用，否则拼接到 ``base_url`` 后。
    ``payload`` 非 None 时编码为 JSON。``timeout`` 按秒计。

    ``attempts`` 包含首次请求，``tries`` 从 1 开始。网络异常和解析异常均参与重试。
    HTTP 错误由 ``should_retry(code, tries, attempts)`` 判断是否重试。
    不重试时将 ``http_failure(code, detail)`` 交给 ``error`` 构造异常，
    重试时用 ``retry_error(exc, detail)`` 记录异常，默认保留原始 HTTPError。

    每次等待 ``backoff(tries)`` 秒前可调用 ``on_retry(tries, wait, failure, last)``，
    其中 ``failure`` 为原始异常，``last`` 为记录的异常。最后一次失败仅在
    ``sleep_on_last_failure`` 为真时等待。次数耗尽时由 ``gave_up(last)`` 提供错误信息，
    ``chain_gave_up`` 决定是否用 ``raise ... from last`` 保留异常链。
    """
    url = path if path.startswith("http") else base_url + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if http_failure is None:
        http_failure = lambda code, detail: (  # noqa: E731
            f"{method} {path} -> {code}\n{detail}"
        )
    if gave_up is None:
        gave_up = lambda last: (  # noqa: E731
            f"{method} {path} 连续失败：{last}"
        )
    last: BaseException | None = None
    for tries in range(1, attempts + 1):
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {token}")
        request.add_header("Accept", accept)
        request.add_header("User-Agent", user_agent)
        if api_version:
            request.add_header("X-GitHub-Api-Version", api_version)
        if data:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
                return parse(body) if parse is not None else body
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            detail = repr(raw[:detail_bytes]) if detail_repr else raw.decode("utf-8", "replace")[:detail_bytes]
            if not should_retry(exc.code, tries, attempts):
                raise error(http_failure(exc.code, detail)) from exc
            failure = exc
            last = retry_error(exc, detail) if retry_error is not None else exc
        except Exception as exc:
            failure = exc
            last = exc
        if tries < attempts or sleep_on_last_failure:
            wait = backoff(tries)
            if on_retry is not None:
                on_retry(tries, wait, failure, last)
            time.sleep(wait)
    if chain_gave_up and last is not None:
        raise error(gave_up(last)) from last
    raise error(gave_up(last))


def git(*args: str, data: bytes | None = None) -> bytes:
    """以 ``data`` 作为标准输入执行 Git 命令，返回标准输出的原始字节。

    退出码非零时抛出 :class:`ApiError`，错误信息包含标准错误输出。
    """
    result = subprocess.run(["git", *args], input=data, capture_output=True)
    if result.returncode != 0:
        raise ApiError(f"git {' '.join(args)} 失败：{result.stderr.decode('utf-8', 'replace')}")
    return result.stdout


def git_in(repo_dir: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    """在指定仓库运行 Git 并返回 CompletedProcess，使用 UTF-8 解码输出。

    由调用方检查 ``returncode`` 并处理非零退出码。
    """
    return subprocess.run(
        ["git", *args], cwd=repo_dir, capture_output=True, text=True, encoding="utf-8",
    )
