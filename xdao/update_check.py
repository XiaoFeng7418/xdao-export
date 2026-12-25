"""检查 GitHub 上的最新版本，成功获取的发布信息默认缓存 24 小时。

查询失败时向调用方返回原因，避免中断启动或导出。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .appinfo import GITHUB_REPO, USER_AGENT, VERSION, asset_name
from .github_api import _env_proxy, _usable_proxy, _winreg_proxy, build_opener_with_proxy
from .settings import app_config_dir

# 保留旧的 REPO 和 _USER_AGENT 名称，兼容现有调用方。
REPO = GITHUB_REPO
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"

#: 发布信息缓存的有效期（秒）。
CACHE_TTL_SECONDS = 24 * 60 * 60
#: 单次请求超时（秒）。
TIMEOUT_SECONDS = 8.0

_USER_AGENT = USER_AGENT

_CACHE_NAME = "update-check.json"
_MAX_RESPONSE_BYTES = 512 * 1024


class UpdateCheckError(RuntimeError):
    """检查版本或处理升级包失败。"""


@dataclass
class ReleaseInfo:
    """发布版本和免安装包信息。

    旧接口或缓存可能缺少 ZIP 直链，此时 ``asset_url`` 为空，需从发布页手动下载。
    """

    tag: str
    url: str = ""
    asset_url: str = ""
    asset_name: str = ""
    asset_size: int = 0

    @property
    def version(self) -> tuple[int, int, int]:
        return parse_version(self.tag)

    @property
    def display_version(self) -> str:
        return ".".join(str(part) for part in self.version)


@dataclass
class UpdateResult:
    """版本检查结果。

    接口查询成功或命中缓存时 ``ok`` 为真，此时 ``newer`` 表示是否有新版。
    失败时 ``reason`` 记录原因。
    """

    ok: bool = False
    newer: bool = False
    current: str = VERSION
    latest: ReleaseInfo | None = None
    reason: str = ""
    from_cache: bool = False

    @property
    def latest_version(self) -> str:
        return self.latest.tag if self.latest else ""

    @property
    def url(self) -> str:
        return self.latest.url if self.latest else f"https://github.com/{REPO}/releases/latest"

    @property
    def asset_url(self) -> str:
        """免安装包直链，缺失时返回空字符串。"""
        return self.latest.asset_url if self.latest else ""

    @property
    def asset_name(self) -> str:
        return self.latest.asset_name if self.latest else ""

    @property
    def asset_size(self) -> int:
        return self.latest.asset_size if self.latest else 0

    def line(self) -> str:
        """返回界面日志和命令行共用的单行摘要。"""
        if not self.ok:
            return f"新版本检查：没查到（{self.reason or '原因不明'}）"
        if self.newer and self.latest is not None:
            return (
                f"有新版本可用：{self.current} → {self.latest.tag}"
                f"（下载页 {self.url}）"
            )
        return f"已是最新版本（{self.current}）。"

    def to_json(self) -> str:
        """将检查结果导出为带中文字段名的 JSON。"""
        return json.dumps(
            {
                "当前版本": self.current,
                "查到没有": self.ok,
                "有没有新的": self.newer,
                "最新版本": self.latest_version,
                "下载页": self.url,
                "升级包": self.asset_url,
                "升级包名字": self.asset_name,
                "升级包字节数": self.asset_size,
                "说明": self.reason,
                "来自缓存": self.from_cache,
            },
            ensure_ascii=False,
            indent=2,
        )


def parse_version(text: str) -> tuple[int, int, int]:
    """忽略开头的 v 或 V，按点分段，取前三段的前导数字。

    遇到没有前导数字的段即停止，不足三段补零。例如 ``v1.2-beta`` 解析为 ``(1, 2, 0)``。
    """
    cleaned = (text or "").strip()
    if cleaned[:1] in ("v", "V"):
        cleaned = cleaned[1:]
    if not cleaned:
        return (0, 0, 0)
    parts: list[int] = []
    for chunk in cleaned.split("."):
        digits = ""
        for char in chunk:
            if char.isdigit():
                digits += char
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
        if len(parts) == 3:
            break
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def is_newer(remote: str, local: str) -> bool:
    """按三段数字比较远程版本和本地版本。"""
    return parse_version(remote) > parse_version(local)


def detect_proxy() -> str:
    """更新代理独立于 X 岛代理，依次尝试环境变量、Windows 系统设置和直连。

    保留本模块的探测入口及导入名，便于现有调用方替换探测函数。空字符串表示直连。
    """
    return _usable_proxy(_env_proxy()) or _usable_proxy(_winreg_proxy())


def cache_path() -> Path:
    return app_config_dir() / _CACHE_NAME


def read_cache(path: Path | None = None) -> dict[str, Any] | None:
    """读取缓存中的 JSON 对象，读取或解析失败时返回 None。有效期由 _fresh_cache 检查。"""
    target = path or cache_path()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def write_cache(
    tag: str,
    url: str,
    path: Path | None = None,
    *,
    asset_url: str = "",
    asset_name: str = "",
    asset_size: int = 0,
) -> None:
    """缓存发布信息、附件和检查时间。写入失败不影响本次检查结果。"""
    target = path or cache_path()
    payload = {
        "tag": str(tag),
        "url": str(url),
        "asset_url": str(asset_url),
        "asset_name": asset_name,
        "asset_size": asset_size,
        "checked_at": time.time(),
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


def _pick_asset(payload: Any, tag: str) -> tuple[str, str, int]:
    """返回免安装包的直链、文件名和字节数。

    优先匹配版本对应的附件名，其次选取首个 ZIP。无可用附件时返回 ``("", "", 0)``，
    由调用方提供手动下载入口。
    """
    if not isinstance(payload, list):
        return ("", "", 0)
    candidates: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        link = str(item.get("browser_download_url") or "")
        if not name or not link:
            continue
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        candidates.append({"name": name, "url": link, "size": size})
    if not candidates:
        return ("", "", 0)
    cleaned = (tag or "").strip()
    if cleaned[:1] in ("v", "V"):
        cleaned = cleaned[1:]
    wanted = asset_name(cleaned) if cleaned else ""
    for item in candidates:
        if wanted and item["name"] == wanted:
            return (item["url"], item["name"], item["size"])
    for item in candidates:
        if item["name"].lower().endswith(".zip"):
            return (item["url"], item["name"], item["size"])
    return ("", "", 0)


def fetch_latest(proxy: str = "", timeout: float = TIMEOUT_SECONDS) -> ReleaseInfo:
    """请求最新发布信息，网络或响应格式异常时抛出 UpdateCheckError。"""
    opener = build_opener_with_proxy(proxy)
    request = urllib.request.Request(
        API_URL,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(_MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        raise UpdateCheckError(f"接口返回 {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise UpdateCheckError(f"连不上 GitHub（{exc.reason}）") from exc
    except OSError as exc:
        raise UpdateCheckError(f"连不上 GitHub（{exc}）") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateCheckError("接口返回的不是 JSON") from exc
    if not isinstance(payload, dict):
        raise UpdateCheckError("接口返回的结构看不懂")
    tag = str(payload.get("tag_name") or "").strip()
    if not tag:
        raise UpdateCheckError("接口里没有版本号")
    url = str(payload.get("html_url") or "").strip()
    if not url:
        url = f"https://github.com/{REPO}/releases/tag/{tag}"
    asset_url, asset_name, asset_size = _pick_asset(payload.get("assets"), tag)
    return ReleaseInfo(
        tag=tag,
        url=url,
        asset_url=asset_url,
        asset_name=asset_name,
        asset_size=asset_size,
    )


def check_for_update(
    *,
    force: bool = False,
    current: str = VERSION,
    ttl: float = CACHE_TTL_SECONDS,
    path: Path | None = None,
    fetcher: Any = None,
    proxy: str | None = None,
) -> UpdateResult:
    """检查更新。默认优先使用有效缓存，``force=True`` 时重新查询。

    ``proxy=None`` 时自动探测代理，空字符串表示直连。自定义 ``fetcher`` 按无参函数调用。
    """
    target = path or cache_path()
    if not force:
        cached = _fresh_cache(target, ttl)
        if cached is not None:
            return _result_from_release(cached, current, from_cache=True)

    query = fetcher or fetch_latest
    try:
        if fetcher is None:
            info = query(proxy=detect_proxy() if proxy is None else proxy)
        else:
            info = query()
    except UpdateCheckError as exc:
        return UpdateResult(ok=False, current=current, reason=str(exc))
    except Exception as exc:  # noqa: BLE001 - 查询异常统一返回失败结果
        return UpdateResult(ok=False, current=current, reason=f"{type(exc).__name__}: {exc}")
    if not isinstance(info, ReleaseInfo) or not info.tag:
        return UpdateResult(ok=False, current=current, reason="接口没给出可用的版本号")
    write_cache(
        info.tag,
        info.url,
        target,
        asset_url=info.asset_url,
        asset_name=info.asset_name,
        asset_size=info.asset_size,
    )
    return _result_from_release(info, current)


def _result_from_release(
    info: ReleaseInfo, current: str, *, from_cache: bool = False
) -> UpdateResult:
    # 软件可能刚升级过，只缓存发布信息，每次都要与当前版本重新比较。
    return UpdateResult(
        ok=True,
        newer=is_newer(info.tag, current),
        current=current,
        latest=info,
        reason="（24 小时内问过）" if from_cache else "",
        from_cache=from_cache,
    )


def _fresh_cache(path: Path, ttl: float) -> ReleaseInfo | None:
    payload = read_cache(path)
    if not payload:
        return None
    tag = payload.get("tag")
    if not isinstance(tag, str) or not tag.strip():
        return None
    try:
        checked_at = float(payload.get("checked_at"))
    except (TypeError, ValueError, OverflowError):
        return None
    # 系统时钟回拨或时间戳损坏时，不能让缓存一直有效。
    if not 0 <= time.time() - checked_at <= ttl:
        return None

    # 旧缓存缺少包名和大小，仍可用于版本比较。
    name = payload.get("asset_name")
    size = payload.get("asset_size")
    return ReleaseInfo(
        tag=tag,
        url=str(payload.get("url") or ""),
        asset_url=str(payload.get("asset_url") or ""),
        asset_name=name if isinstance(name, str) else "",
        asset_size=size if type(size) is int and 0 <= size < 2**63 else 0,
    )
