"""命令行与图形界面共用的串号清单解析测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xdao.threadlist import (
    MAX_REPORTED_LINES,
    ThreadListError,
    parse_thread_list,
    read_thread_list,
)


def test_plain_numbers_one_per_line() -> None:
    assert parse_thread_list("50000001\n7001002\n") == ["50000001", "7001002"]


def test_blank_lines_and_comments_are_skipped() -> None:
    text = """
    # 这是注释
    // 这也是注释
    50000001

    7001002
    """
    assert parse_thread_list(text) == ["50000001", "7001002"]


def test_urls_are_accepted_like_numbers() -> None:
    text = "https://www.nmbxd1.com/t/50000001\n7001002\n"
    assert parse_thread_list(text) == ["50000001", "7001002"]


def test_duplicates_keep_the_first_position() -> None:
    text = "7001002\n50000001\n7001002\n"
    assert parse_thread_list(text) == ["7001002", "50000001"]


def test_number_and_its_url_count_as_the_same_thread() -> None:
    text = "50000001\nhttps://www.nmbxd1.com/t/50000001\n"
    assert parse_thread_list(text) == ["50000001"]


def test_same_number_on_bog_and_xdao_remains_two_targets() -> None:
    bog_url = "https://bog.ac/t/12345678"
    assert parse_thread_list(f"12345678\n{bog_url}\n") == ["12345678", bog_url]


def test_explicit_bog_deduplicates_numbers_and_links_in_input_order() -> None:
    url = "https://bog.ac/t/7001/3"
    assert parse_thread_list(f"{url}\n7002\n7001", site="bog") == [url, "7002"]
    assert parse_thread_list(f"7001\n7002\n{url}", site="bog") == ["7001", "7002"]


@pytest.mark.parametrize("url", ["nmbxd.com/t/7001.html", "/thread/7001"])
def test_explicit_bog_rejects_xdao_paths_before_converting_to_numbers(url: str) -> None:
    with pytest.raises(ThreadListError) as caught:
        parse_thread_list(f"{url}\n7001", site="bog")
    message = str(caught.value)
    assert "第 1 行" in message and url in message and "--site bog" in message


def test_unknown_lines_name_the_line_number() -> None:
    with pytest.raises(ThreadListError) as caught:
        parse_thread_list("50000001\n不是串号\n7001002\n")

    message = str(caught.value)
    assert "第 2 行" in message
    assert "不是串号" in message


def test_too_many_unknown_lines_are_summarised() -> None:
    junk = "\n".join(["坏的"] * (MAX_REPORTED_LINES + 3))
    with pytest.raises(ThreadListError) as caught:
        parse_thread_list(junk)

    message = str(caught.value)
    assert message.count("坏的") == MAX_REPORTED_LINES
    assert "还有 3 行" in message


def test_empty_list_is_an_error_not_a_silent_no_op() -> None:
    with pytest.raises(ThreadListError) as caught:
        parse_thread_list("# 只有注释\n\n")

    assert "没有串号" in str(caught.value)


def test_read_thread_list_tolerates_a_bom(tmp_path: Path) -> None:
    target = tmp_path / "清单.txt"
    target.write_text("50000001\n7001002\n", encoding="utf-8-sig")

    assert read_thread_list(target) == ["50000001", "7001002"]


def test_missing_file_says_so(tmp_path: Path) -> None:
    with pytest.raises(ThreadListError) as caught:
        read_thread_list(tmp_path / "没有这个.txt")

    assert "找不到清单文件" in str(caught.value)


def test_directory_instead_of_file_says_so(tmp_path: Path) -> None:
    with pytest.raises(ThreadListError) as caught:
        read_thread_list(tmp_path)

    assert "文件夹" in str(caught.value)


def test_non_utf8_file_gets_actionable_advice(tmp_path: Path) -> None:
    target = tmp_path / "gbk.txt"
    # 纯数字在 GBK 和 UTF-8 中的编码相同，用中文注释触发解码错误。
    target.write_bytes("# 第一行是注释\n50000001\n".encode("gbk"))

    with pytest.raises(ThreadListError) as caught:
        read_thread_list(target)

    assert "UTF-8" in str(caught.value)
    assert "另存为" in str(caught.value)
