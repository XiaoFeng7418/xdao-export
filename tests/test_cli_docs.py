"""核对用户文档中的命令行选项与 main.build_parser() 的定义。

验证选项是否有效时，只检查本程序的命令示例，避免误报浏览器和 PyInstaller 的选项。
检查公开选项是否有文档说明时，搜索全文，长选项或短选项出现任意一种即可。
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import main

ROOT = Path(__file__).resolve().parents[1]

#: 用户文档路径，相对于仓库根目录。
DOCS = ("README.md", "README.en.md", "docs/USAGE.md", "packaging/使用说明.txt")

#: 源码版和免安装版的命令行示例前缀。
EXAMPLE_START = re.compile(r"^(?:python\s+main\.py|main\.py|xdao-export\.exe)\b")

#: 匹配以小写字母开头的长选项。
LONG_OPTION = re.compile(r"--[a-z][a-z0-9-]*")

#: 限定单字母短选项的边界，避免从 --format 中匹配出 -f。
SHORT_OPTION = re.compile(r"(?<![\w-])-[A-Za-z](?![\w-])")

#: 设置示例行数下限，防止文档格式变化导致扫描漏检。
MIN_EXAMPLE_LINES = 8


def _read_doc(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8-sig")


def _known_options() -> set[str]:
    """返回解析器支持的所有长选项和短选项。"""
    return {opt for action in main.build_parser()._actions for opt in action.option_strings}


def _example_lines(name: str) -> list[tuple[int, str]]:
    """返回每条命令示例的原始行号及去掉引用符和反引号后的文本。"""
    found: list[tuple[int, str]] = []
    for lineno, line in enumerate(_read_doc(name).splitlines(), 1):
        stripped = line.strip().lstrip(">").strip().strip("`").strip()
        if EXAMPLE_START.match(stripped):
            found.append((lineno, stripped))
    return found


def _options_in(line: str) -> set[str]:
    return set(LONG_OPTION.findall(line)) | set(SHORT_OPTION.findall(line))


def _mentions(text: str, option: str) -> bool:
    """检查选项是否在文档中独立出现。"""
    return re.search(r"(?<![\w-])" + re.escape(option) + r"(?![\w-])", text) is not None


def test_the_scan_actually_finds_the_examples() -> None:
    """检查扫描结果的行数及代表性的长短选项。"""
    lines = [(name, lineno, line) for name in DOCS for lineno, line in _example_lines(name)]

    assert len(lines) >= MIN_EXAMPLE_LINES, f"只扫到 {len(lines)} 条示例行，检查一下扫描规则"
    all_options = set().union(*(_options_in(line) for _, _, line in lines))
    for expected in ("--scope", "--watch", "-f", "-o"):
        assert expected in all_options, f"示例行里应该出现 {expected}"


def test_every_option_used_in_the_examples_exists() -> None:
    """命令示例中的每个选项都应在解析器中定义。"""
    known = _known_options()
    unknown: list[str] = []
    for name in DOCS:
        for lineno, line in _example_lines(name):
            for option in sorted(_options_in(line)):
                if option not in known:
                    unknown.append(f"{name}:{lineno} 写着 {option}，解析器里没有（{line}）")

    assert unknown == [], "文档里的命令行示例用了不存在的开关：\n" + "\n".join(unknown)


def test_every_option_is_mentioned_in_the_docs() -> None:
    """每个公开选项至少在一份用户文档中出现。"""
    docs = {name: _read_doc(name) for name in DOCS}
    missing: list[str] = []
    for action in main.build_parser()._actions:
        if not action.option_strings:
            continue  # 位置参数（串号或网址）
        if action.help is argparse.SUPPRESS:
            continue  # 帮助中隐藏的内部选项
        if any(_mentions(text, option) for text in docs.values() for option in action.option_strings):
            continue
        missing.append("/".join(action.option_strings))

    assert missing == [], (
        "这些开关在 README、使用指南和 packaging/使用说明.txt 里都没出现过，"
        "要么写进文档、要么在解析器里标成 argparse.SUPPRESS：\n  " + "\n  ".join(missing)
    )
