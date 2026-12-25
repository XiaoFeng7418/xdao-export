"""监控列表的 JSON 导入与导出，供命令行和图形界面共用。

逐条校验并记录跳过原因。导入按 watcher.target_key 去重，保留现有条目。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .exporters import EXPORTERS
from .settings import parse_max_pages, write_atomic_text
from .sites import get_site_adapter, resolve_thread_ref
from .watcher import WatchTarget, target_key

# 未声明 schema 的旧列表仍可导入。
SCHEMA_VERSION = 1
FILE_SUFFIX = ".json"
MAX_FILE_BYTES = 10 * 1024 * 1024
EXISTING_RULE = "已存在相同的监控规则"

_SCOPES = ("all", "po")
_IMAGE_MODES = ("embed", "url", "drop", "folder")


class WatchListError(Exception):
    """监控列表读写或校验失败，异常消息可直接显示给用户。"""


class WatchListDestinationError(WatchListError):
    """可在桌面窗口直接显示的导出限制，不包含用户路径或字段值。"""


@dataclass
class ImportResult:
    """监控列表的导入结果。

    skipped 记录跳过原因和条目标识。文件无法读取或格式无效时抛出 WatchListError。
    """

    added: list[WatchTarget] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    total: int = 0
    #: 替换列表时需保留文件中与现有配置相同的条目。
    duplicates: list[WatchTarget] = field(default_factory=list)

    @property
    def summary(self) -> str:
        """汇总新增、重复和跳过的条目数。"""
        parts = [f"新增 {len(self.added)} 条"]
        if self.duplicates:
            parts.append(f"原本就有 {len(self.duplicates)} 条")
        if self.skipped:
            parts.append(f"跳过 {len(self.skipped)} 条")
        return "，".join(parts)


def suggested_filename(stamp: float | None = None) -> str:
    """导出时的建议文件名，带日期便于区分多次导出。"""
    when = time.localtime(stamp) if stamp is not None else time.localtime()
    return f"xdao-export-监控列表-{time.strftime('%Y%m%d', when)}{FILE_SUFFIX}"


def _describe_target(target: WatchTarget) -> str:
    """生成跳过记录中的条目标识。"""
    return target.rule_label or "(空的网址)"


def _normalize_text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _clean_url(raw: str | int | None, thread_id: object, site: str = "auto") -> str:
    """优先保留有效网址或串号。旧列表可用独立的 thread_id 恢复地址。"""
    text = _normalize_text(raw)
    if resolve_thread_ref(raw, site=site) is not None:
        return text

    if site != "auto" and resolve_thread_ref(raw) is not None:
        raise WatchListError(f"串网址与指定站点 {site} 不符。")
    if site == "auto" and "/" in text:
        raise WatchListError("无法从网址确认站点，请检查串号和链接。")
    number = _normalize_text(thread_id)
    ref = resolve_thread_ref(number, site=site) if number.isdecimal() else None
    if ref is None:
        raise WatchListError(f"无法解析串号：{text or number or '(空)'}")
    if text:
        url = get_site_adapter(ref.site).thread_url(ref.thread_id)
        # 部分短串号只支持数字形式。
        if resolve_thread_ref(url, site=site) == ref:
            return url
    return str(ref.thread_id)


def _clean_hashes(raw: object) -> list[str] | None:
    """解析饼干筛选列表。无效时返回 None。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        # 兼容使用中英文逗号分隔的字符串。
        pieces = [p.strip() for p in raw.replace("，", ",").split(",")]
        return [p for p in pieces if p]
    if isinstance(raw, (list, tuple)):
        return [str(h).strip() for h in raw if str(h).strip()]
    return None


def _clean_max_pages(raw: object) -> int | None:
    """缺省为 0，使用默认安全上限。无效值返回 None。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 0
    return parse_max_pages(raw)


def target_from_entry(entry: dict) -> WatchTarget:
    """校验并还原一条监控规则。"""
    if not isinstance(entry, dict):
        raise WatchListError("每条监控规则应为一个 JSON 对象。")

    site = _normalize_text(entry.get("site")).lower() or "auto"
    if site not in ("auto", "xdao", "bog"):
        raise WatchListError(f"站点无效：{site}（只能是 auto、xdao 或 bog）")

    url_or_id = _clean_url(entry.get("url_or_id"), entry.get("thread_id"), site)

    scope = _normalize_text(entry.get("scope")).lower() or "all"
    if scope not in _SCOPES:
        raise WatchListError(f"导出范围无效：{scope}（只能是 all 或 po）")

    format_key = _normalize_text(entry.get("format_key")).lower() or "html"
    if format_key not in EXPORTERS:
        allowed = "、".join(sorted(EXPORTERS))
        raise WatchListError(f"导出格式无效：{format_key}（只能是 {allowed}）")

    image_mode = _normalize_text(entry.get("image_mode")).lower() or "embed"
    if image_mode not in _IMAGE_MODES:
        raise WatchListError(
            f"图片处理方式无效：{image_mode}（只能是 {'、'.join(_IMAGE_MODES)}）"
        )
    # 去重和重启后都按实际生效的图片模式识别同一条规则。
    if image_mode == "folder" and format_key not in ("html", "markdown"):
        image_mode = "embed"

    hashes = _clean_hashes(entry.get("hashes", entry.get("include_hashes")))
    if hashes is None:
        raise WatchListError("饼干筛选（hashes）应为列表或逗号分隔的字符串。")

    max_pages = _clean_max_pages(entry.get("max_pages"))
    if max_pages is None:
        raise WatchListError(
            f"页数上限无效：{_normalize_text(entry.get('max_pages'))}"
            "。请输入正整数或 0，填 0 使用默认上限。"
        )

    return WatchTarget(
        url_or_id=url_or_id,
        scope=scope,
        format_key=format_key,
        include_hashes=hashes,
        image_mode=image_mode,
        max_pages=max_pages,
        site=site,
    )


def saved_target(entry: object) -> WatchTarget:
    """读取配置中的监控规则，沿用旧版的图片模式和页数回退规则。"""
    if not isinstance(entry, dict):
        raise WatchListError("已保存的监控规则应为 JSON 对象。")

    try:
        mode = _normalize_text(entry.get("image_mode")).lower()
        if mode == "dir":
            mode = "folder"
        elif mode == "folder" and not _normalize_text(entry.get("format_key")):
            # 未注明格式的旧配置中，只有 dir 表示使用图片目录。
            mode = "embed"
        elif mode not in _IMAGE_MODES:
            mode = "embed"
        return target_from_entry({
            **entry,
            "image_mode": mode,
            "max_pages": parse_max_pages(entry.get("max_pages")) or 0,
        })
    except (WatchListError, TypeError, ValueError, OverflowError, RecursionError):
        # 配置可能含有私密链接，避免在错误消息中显示字段原值。
        raise WatchListError("已保存的监控规则无效，请检查串号和设置。") from None


def saved_targets(records: Iterable[object]) -> list[WatchTarget | None]:
    """按原顺序读取监控规则。无效项保留位置，便于按原下标修改或移除。"""
    targets: list[WatchTarget | None] = []
    for record in records:
        try:
            targets.append(saved_target(record))
        except WatchListError:
            targets.append(None)
    return targets


def _target_record(target: WatchTarget) -> dict:
    """只导出监控规则和串号，运行状态和本地路径留在原目录。"""
    record = target.to_dict()
    record["thread_id"] = target.thread_id
    return record


def export_targets(
    targets: list[WatchTarget],
    path: str | Path,
    *,
    stamp: float | None = None,
    config_path: Path | None = None,
) -> Path:
    """将监控列表写入 JSON 文件并返回路径。允许导出空列表。"""
    target_path = Path(path)
    payload = {
        "app": "xdao-export",
        "schema": SCHEMA_VERSION,
        "kind": "watch-list",
        "exported_at": time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(stamp) if stamp is not None else time.localtime()
        ),
        "targets": [_target_record(t) for t in targets],
    }
    try:
        if config_path is not None and target_path.resolve() == config_path.resolve():
            raise WatchListDestinationError("不能用监控列表覆盖当前配置文件，请另选保存位置。")
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if len(text.encode("utf-8")) > MAX_FILE_BYTES:
            raise WatchListDestinationError(
                f"监控列表超过 {MAX_FILE_BYTES // (1024 * 1024)} MiB，无法重新导入。请减少条目后再导出。"
            )
        target_path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic_text(target_path, text, newline="\n")
    except (TypeError, ValueError, RecursionError) as exc:
        raise WatchListError("监控列表包含无法保存的内容，请检查条目。") from exc
    except OSError as exc:
        raise WatchListError(f"无法写入监控列表：{exc}") from exc
    return target_path


def read_targets(path: str | Path) -> list[WatchTarget]:
    """返回文件中的有效条目。需要跳过原因时使用 import_targets。"""
    return _read_targets(path)[0]


def _read_targets(path: str | Path) -> tuple[list[WatchTarget], list[tuple[str, str]], int]:
    source = Path(path)
    try:
        if source.stat().st_size > MAX_FILE_BYTES:
            raise WatchListError(
                f"监控列表文件太大了，请选择不超过 {MAX_FILE_BYTES // (1024 * 1024)} MiB 的文件。"
            )
        text = source.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise WatchListError(f"找不到这个文件：{source}") from exc
    except OSError as exc:
        raise WatchListError(f"无法读取监控列表：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise WatchListError("无法读取监控列表。请使用 UTF-8 编码保存文件。") from exc

    try:
        payload = json.loads(text)
    except RecursionError as exc:
        raise WatchListError("监控列表的 JSON 嵌套过深，请检查文件格式。") from exc
    except json.JSONDecodeError as exc:
        raise WatchListError(f"监控列表不是有效的 JSON（第 {exc.lineno} 行）：{exc.msg}") from exc
    except ValueError as exc:
        raise WatchListError("监控列表中的整数超出位数限制，请检查串号和页数上限。") from exc

    if not isinstance(payload, dict):
        raise WatchListError("监控列表的顶层应该是一个 JSON 对象。")
    raw_targets = payload.get("targets")
    if not isinstance(raw_targets, list):
        raise WatchListError("监控列表中没有 targets 数组。")
    schema = payload.get("schema")
    if schema is not None and schema != SCHEMA_VERSION:
        raise WatchListError(
            f"监控列表的格式版本为 {schema}，当前仅支持版本 {SCHEMA_VERSION}。"
            "请使用与该文件格式兼容的版本导入。"
        )

    good: list[WatchTarget] = []
    bad: list[tuple[str, str]] = []
    for entry in raw_targets:
        try:
            target = target_from_entry(entry)
        except WatchListError as exc:
            bad.append((str(exc), _describe_target_entry(entry)))
            continue
        good.append(target)
    return good, bad, len(raw_targets)


def _describe_target_entry(entry: object) -> str:
    """从未通过校验的原始条目中提取网址或串号。"""
    if isinstance(entry, dict):
        for key in ("url_or_id", "thread_id"):
            value = _normalize_text(entry.get(key))
            if value:
                return value
    return "(无效条目)"


def import_targets(
    existing: list[WatchTarget],
    path: str | Path,
) -> ImportResult:
    """按 target_key 与现有列表比对，返回合并结果，保持 existing 不变。

    同一串可按不同的导出格式和筛选条件分别监控。
    """
    parsed, bad, total = _read_targets(path)
    result = ImportResult(total=total)
    existing_keys = {target_key(t) for t in existing}
    seen_in_file: set[str] = set()
    for target in parsed:
        key = target_key(target)
        if key in seen_in_file:
            result.skipped.append(("文件中重复的监控规则", _describe_target(target)))
            continue
        seen_in_file.add(key)
        if key in existing_keys:
            result.duplicates.append(target)
            result.skipped.append((EXISTING_RULE, _describe_target(target)))
            continue
        result.added.append(target)
    result.skipped.extend(bad)
    return result
