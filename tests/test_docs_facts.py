# -*- coding: utf-8 -*-
"""核对文档中的测试数量和发布说明索引。

各平台按 pytest 收集结果核对用例总数。无显示环境时部分 Tk 用例会跳过，
因此只检查 README 中通过数与跳过数之和是否等于总数。
"""

from __future__ import annotations

import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HANDOFF = ROOT / "HANDOFF.md"
README = ROOT / "README.md"

# HANDOFF 的目录树按行列出测试文件及说明。
TREE_LINE = re.compile(r"^│\s*[├└]─\s*(test_[a-z0-9_]+\.py)\s+(.*)$")
# 兼容括号内的数量和正文中的「N 条」。
COUNT_PAREN = re.compile(r"（(\d+)")
COUNT_TIAO = re.compile(r"(\d+) 条")
SUMMARY_COUNT = re.compile(r"单元测试\s*(\d+)\s*项")
README_TESTS_LINE = re.compile(r"tests/\s+(\d+) 个离线单元测试（(\d+) 通过，另 (\d+) 项默认跳过）")
UI_SECTION = re.compile(r"界面相关的\s*(\d+)\s*项（([^）]*)）")

# 目录树格式变化时，过少的匹配行可能意味着解析失败。
MIN_ENTRIES = 25


@lru_cache(maxsize=1)
def _collected_counts() -> dict[str, int]:
    """按文件统计 pytest 收集的用例数。"""
    finished = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    counts: dict[str, int] = {}
    for line in finished.stdout.splitlines():
        if "::" not in line:
            continue
        relative = line.split("::", 1)[0].strip()
        if relative.endswith(".py"):
            name = Path(relative).name
            counts[name] = counts.get(name, 0) + 1
    assert counts, f"没收集到任何用例，检查本身不可信：\n{finished.stdout[-2000:]}"
    return counts


def _documented_table() -> dict[str, int]:
    """读取 HANDOFF.md 中各测试文件的用例数。"""
    documented: dict[str, int] = {}
    problems: list[str] = []
    for number, line in enumerate(HANDOFF.read_text(encoding="utf-8").splitlines(), 1):
        match = TREE_LINE.match(line)
        if not match:
            continue
        name, rest = match.group(1), match.group(2)
        count = COUNT_PAREN.search(rest) or COUNT_TIAO.search(rest)
        if count is None:
            problems.append(f"  HANDOFF.md:{number} 看不出项数：{line.strip()}")
            continue
        documented[name] = int(count.group(1))
    assert not problems, "表里的行得写明有多少项（`（48）` 或 `4 条`）：\n" + "\n".join(problems)
    assert len(documented) >= MIN_ENTRIES, f"只解析到 {len(documented)} 行，这张表不对，检查本身不可信"
    return documented


def test_the_handoff_test_table_lists_every_test_file_with_the_right_count() -> None:
    documented = _documented_table()
    real = _collected_counts()

    missing = sorted(set(real) - set(documented))
    extra = sorted(set(documented) - set(real))
    wrong = sorted(
        f"  {name}：表里写 {documented[name]} 项，实际收集到 {real[name]} 项"
        for name in set(documented) & set(real)
        if documented[name] != real[name]
    )

    assert not (missing or extra or wrong), (
        "HANDOFF.md 的测试表和真实收集数对不上：\n"
        + ("\n".join(f"  表里没写：{name}" for name in missing) + "\n" if missing else "")
        + ("\n".join(f"  多出来的行：{name}" for name in extra) + "\n" if extra else "")
        + ("\n".join(wrong) + "\n" if wrong else "")
        + "改法：跑 `& $py -X utf8 -m pytest --collect-only -q`，按文件数一遍，把表里的数字改对。"
    )


def test_the_handoff_summary_count_matches_the_collected_total() -> None:
    text = HANDOFF.read_text(encoding="utf-8")
    found = SUMMARY_COUNT.search(text)
    assert found, "HANDOFF.md 的第二节应当写明一共多少项用例（「单元测试 N 项」）"
    documented = int(found.group(1))
    total = sum(_collected_counts().values())
    assert documented == total, (
        f"HANDOFF.md 写的是「单元测试 {documented} 项」，实际收集到 {total} 项。改法同上。"
    )

    # 界面用例在表外单独汇总，按该段列出的文件核对。
    section = UI_SECTION.search(text)
    assert section, "HANDOFF.md 第二节应当写明「其中界面相关的 N 项（…）」并列出是哪几个文件"
    names = re.findall(r"test_[a-z0-9_]+\.py", section.group(2))
    assert names, "「界面相关的 N 项」那句里应当列出是哪几个文件"
    real = _collected_counts()
    parts = {name: real.get(name, 0) for name in names}
    got = sum(parts.values())
    assert int(section.group(1)) == got, (
        f"HANDOFF.md 写的是「界面相关的 {section.group(1)} 项」，实际是 "
        + " + ".join(f"{name} {count}" for name, count in parts.items())
        + f" = {got} 项。加删界面用例之后要连这句一起改。"
    )


def test_the_readme_test_count_line_matches_the_collected_total() -> None:
    found = README_TESTS_LINE.search(README.read_text(encoding="utf-8"))
    assert found, "README.md 的目录树里应当有一行写明 tests/ 有多少个离线用例、默认跳过几个"
    total, passed, skipped = (int(group) for group in found.groups())
    real = sum(_collected_counts().values())

    assert total == real, (
        f"README.md 写的是「{total} 个离线单元测试」，实际收集到 {real} 个。"
        "改法：跑 `& $py -X utf8 -m pytest --collect-only -q` 拿总数，再跑一次全量拿通过数。"
    )
    assert passed + skipped == total, (
        f"README.md 那句自己就不自洽：{passed} 通过 + {skipped} 跳过 = {passed + skipped}，"
        f"但写的是 {total} 个用例。"
    )


def test_release_index_lists_each_version_once_in_descending_order() -> None:
    notes = ROOT / "docs" / "releases"
    assert not list((ROOT / "docs").glob("RELEASE_NOTES_v*.md"))
    versions = [p.stem.removeprefix("RELEASE_NOTES_v") for p in notes.glob("RELEASE_NOTES_v*.md")]
    assert versions, "未找到历史发布说明"
    versions.sort(key=lambda v: tuple(map(int, v.split("."))), reverse=True)
    index = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    links = re.findall(r"\[v([0-9.]+)\]\((docs/releases/[^)]+)\)", index)
    assert links == [(v, f"docs/releases/RELEASE_NOTES_v{v}.md") for v in versions]


if __name__ == "__main__":  # pragma: no cover - 命令行汇总
    for name, count in sorted(_documented_table().items()):
        print(f"{name}  表里 {count}  实际 {_collected_counts().get(name, '—')}")
    print(f"一共 {sum(_collected_counts().values())} 项")
    raise SystemExit(pytest.main([__file__, "-q"]))
