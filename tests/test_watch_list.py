"""监控列表的导入导出、格式兼容和错误处理测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from xdao import watch_list
from xdao.watcher import WatchTarget, target_key


def target(**kw) -> WatchTarget:
    base = {"url_or_id": "https://www.nmbxd1.com/t/7001234"}
    base.update(kw)
    return WatchTarget(**base)


@pytest.fixture()
def list_file(tmp_path: Path) -> Path:
    return tmp_path / "监控列表.json"


def write_payload(path: Path, payload) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


# ---------- 导出 ----------


def test_failed_flush_preserves_the_previous_list(list_file, monkeypatch):
    import os

    list_file.write_bytes(b'previous')

    def disk_full(_fd):
        raise OSError('disk full')

    monkeypatch.setattr(os, 'fsync', disk_full)
    with pytest.raises(watch_list.WatchListError, match='写入'):
        watch_list.export_targets([target()], list_file)
    assert list_file.read_bytes() == b'previous'
    assert list(list_file.parent.glob('xdao-*.tmp')) == []


def test_export_checks_encoded_file_size_before_replacing_backup(list_file, monkeypatch):
    entries = [target(include_hashes=['示例' * 40])]
    watch_list.export_targets(entries, list_file, stamp=1)
    size = list_file.stat().st_size
    monkeypatch.setattr(watch_list, 'MAX_FILE_BYTES', size)
    watch_list.export_targets(entries, list_file, stamp=1)
    assert watch_list.read_targets(list_file)[0].thread_id == 7001234
    list_file.write_bytes(b'previous')
    monkeypatch.setattr(watch_list, 'MAX_FILE_BYTES', size - 1)
    with pytest.raises(watch_list.WatchListError, match='大小|太大|超过'):
        watch_list.export_targets(entries, list_file, stamp=1)
    assert list_file.read_bytes() == b'previous'


def test_nested_json_reports_a_list_error(list_file, monkeypatch):
    # 不同 Python 版本能解析的嵌套层数不同。
    def too_deep(_text):
        raise RecursionError

    list_file.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(watch_list.json, 'loads', too_deep)
    with pytest.raises(watch_list.WatchListError, match='嵌套'):
        watch_list.read_targets(list_file)


def test_unencodable_text_cannot_truncate_the_previous_list(list_file):
    list_file.write_bytes(b'previous')
    with pytest.raises(watch_list.WatchListError):
        watch_list.export_targets([target(include_hashes=[chr(0xd800)])], list_file)
    assert list_file.read_bytes() == b'previous'


def test_export_then_read_gives_back_the_same_settings(tmp_path, list_file):
    """导出后重新读取应保留各条目的监控配置。"""
    targets = [
        target(),
        target(url_or_id="7009999", scope="po", format_key="txt", image_mode="url"),
        target(
            url_or_id="https://www.nmbxd1.com/t/7012345",
            format_key="pdf",
            include_hashes=["AAA", "BBB"],
        ),
    ]
    watch_list.export_targets(targets, list_file)

    back = watch_list.read_targets(list_file)

    assert [target_key(t) for t in back] == [target_key(t) for t in targets]
    assert back[1].scope == "po"
    assert back[1].image_mode == "url"
    assert back[2].include_hashes == ["AAA", "BBB"]


def test_export_then_read_keeps_max_pages(list_file):
    """保留显式设置的页数上限和默认值 0。"""
    targets = [
        target(url_or_id="7001234", max_pages=2),
        target(url_or_id="7002000", max_pages=0),  # 使用默认安全上限。
    ]
    watch_list.export_targets(targets, list_file)
    back = watch_list.read_targets(list_file)
    assert [t.max_pages for t in back] == [2, 0]


def test_export_does_not_carry_runtime_state(list_file):
    """导入后应重新检查，避免沿用原目录的导出状态和路径。"""
    src = target()
    src.state = "无更新（12 楼）"
    src.last_check = 1234567890.0
    src.last_error = "上次报的错"
    src.last_export_path = r"D:\别的地方\7001234.html"
    src.exports = 7

    watch_list.export_targets([src], list_file)
    payload = json.loads(list_file.read_text(encoding="utf-8"))
    entry = payload["targets"][0]

    assert "state" not in entry
    assert "last_check" not in entry
    assert "last_error" not in entry
    assert "last_export_path" not in entry
    assert "exports" not in entry

    back = watch_list.read_targets(list_file)[0]
    assert back.last_export_path == ""
    assert back.last_check == 0.0
    assert back.exports == 0


def test_export_writes_a_recognisable_header(list_file):
    watch_list.export_targets([target()], list_file)
    payload = json.loads(list_file.read_text(encoding="utf-8"))
    assert payload["kind"] == "watch-list"
    assert payload["schema"] == watch_list.SCHEMA_VERSION
    assert payload["app"] == "xdao-export"
    assert isinstance(payload["exported_at"], str)


def test_export_creates_missing_directories(tmp_path):
    nested = tmp_path / "a" / "b" / "列表.json"
    watch_list.export_targets([target()], nested)
    assert nested.is_file()


def test_export_empty_list_is_still_a_valid_file(list_file):
    watch_list.export_targets([], list_file)
    assert watch_list.read_targets(list_file) == []


def test_export_keeps_chinese_readable(list_file):
    """JSON 中的网址保留中文原文。"""
    watch_list.export_targets([target(url_or_id="https://www.nmbxd1.com/t/7001?名字=测试")], list_file)
    assert "名字=测试" in list_file.read_text(encoding="utf-8")


def test_suggested_filename_has_a_date_and_the_right_suffix():
    name = watch_list.suggested_filename(stamp=1759267200.0)  # 固定时间，避免依赖当前日期。
    assert name.endswith(watch_list.FILE_SUFFIX)
    assert "2025" in name


# ---------- 文件校验 ----------


def test_missing_file_says_so_in_chinese(tmp_path):
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.read_targets(tmp_path / "不存在.json")
    assert "找不到这个文件" in str(excinfo.value)


def test_not_json_is_reported_with_the_line_number(list_file):
    list_file.write_text("{ 这不是 JSON", encoding="utf-8")
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.read_targets(list_file)
    assert "不是有效的 JSON" in str(excinfo.value)


def test_json_integer_limit_reports_a_file_error(list_file, monkeypatch):
    def reject_integer(text):
        raise ValueError("Exceeds the limit for integer string conversion")

    write_payload(list_file, {"targets": [{"thread_id": 123}]})
    monkeypatch.setattr(watch_list.json, "loads", reject_integer)
    with pytest.raises(watch_list.WatchListError, match="整数"):
        watch_list.read_targets(list_file)


def test_json_but_not_an_object(list_file):
    write_payload(list_file, [1, 2, 3])
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.read_targets(list_file)
    assert "顶层应该是一个 JSON 对象" in str(excinfo.value)


def test_missing_targets_section(list_file):
    write_payload(list_file, {"app": "xdao-export"})
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.read_targets(list_file)
    assert "没有 targets" in str(excinfo.value)


def test_newer_schema_is_refused_instead_of_guessed(list_file):
    write_payload(list_file, {"schema": watch_list.SCHEMA_VERSION + 1, "targets": []})
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.read_targets(list_file)
    assert "格式版本" in str(excinfo.value)


def test_schema_may_be_absent_for_handmade_files(list_file):
    """允许导入未声明 schema 的列表。"""
    write_payload(list_file, {"targets": [{"url_or_id": "7001234"}]})
    assert watch_list.read_targets(list_file)[0].thread_id == 7001234


def test_oversized_file_is_refused_before_reading(tmp_path, monkeypatch):
    big = tmp_path / "巨大.json"
    big.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(watch_list, "MAX_FILE_BYTES", 1)
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.read_targets(big)
    assert "太大了" in str(excinfo.value)


def test_non_utf8_file_is_reported(tmp_path):
    broken = tmp_path / "gbk.json"
    # “列”的 GBK 编码 0xC1 0xD0 无法按 UTF-8 解码。
    broken.write_bytes('{"targets": [], "备注": "列表"}'.encode("gbk"))
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.read_targets(broken)
    assert "UTF-8" in str(excinfo.value)


# ---------- 条目校验 ----------


def test_bad_entries_are_skipped_and_good_ones_kept(list_file):
    write_payload(
        list_file,
        {
            "targets": [
                {"url_or_id": "7001234"},
                "这一条不是配置",
                {"url_or_id": "认不出串号"},
                {"url_or_id": "7002000", "format_key": "docx"},
                {"url_or_id": "7003000", "scope": "只要楼主"},
                {"url_or_id": "7004000", "image_mode": "压缩"},
                {"url_or_id": "7005000", "hashes": 42},
                {"url_or_id": "7006000", "scope": "po", "format_key": "epub"},
            ]
        },
    )
    result = watch_list.import_targets([], list_file)

    assert [t.thread_id for t in result.added] == [7001234, 7006000]
    assert result.total == 8
    assert len(result.skipped) == 6
    reasons = " ".join(reason for reason, _ in result.skipped)
    assert "串号" in reasons
    assert "导出格式无效：docx" in reasons
    assert "导出范围无效" in reasons
    assert "图片处理方式无效" in reasons
    assert "hashes" in reasons


def test_skipped_entries_say_which_one_it_was(list_file):
    write_payload(list_file, {"targets": [{"url_or_id": "7009000", "format_key": "docx"}]})
    result = watch_list.import_targets([], list_file)
    assert result.skipped[0][1] == "7009000"


def test_thread_id_is_recomputed_not_trusted(list_file):
    """网址与 thread_id 冲突时，按网址确定监控的串号。"""
    write_payload(
        list_file,
        {"targets": [{"url_or_id": "https://www.nmbxd1.com/t/7001234", "thread_id": 8000000}]},
    )
    result = watch_list.import_targets([], list_file)
    assert result.added[0].thread_id == 7001234


def test_entry_without_url_uses_the_thread_id_alone(list_file):
    """兼容仅提供 thread_id 的条目。"""
    write_payload(list_file, {"targets": [{"thread_id": 7001234}]})
    result = watch_list.import_targets([], list_file)
    assert result.added[0].thread_id == 7001234
    assert result.added[0].url_or_id == "7001234"


def test_missing_max_pages_means_unlimited(list_file):
    """旧版条目缺少 max_pages 时默认为 0，使用安全上限。"""
    write_payload(list_file, {"targets": [{"url_or_id": "7001234"}]})
    assert watch_list.import_targets([], list_file).added[0].max_pages == 0


def test_max_pages_accepts_digits_as_text(list_file):
    """页数支持全角数字，空值沿用默认上限。"""
    write_payload(
        list_file,
        {
            "targets": [
                {"url_or_id": "7001234", "max_pages": "3"},
                {"url_or_id": "7002000", "max_pages": " 0 "},
                {"url_or_id": "7002001", "max_pages": "０"},
                {"url_or_id": "7002002", "max_pages": " １２ "},
                {"url_or_id": "7002003", "max_pages": " "},
                {"url_or_id": "7002004", "max_pages": None},
            ]
        },
    )
    result = watch_list.import_targets([], list_file)
    assert [t.max_pages for t in result.added] == [3, 0, 0, 12, 0, 0]


@pytest.mark.parametrize("bad", ["很多", -1, 2.5, True, [2], "1_2", "+2", "-0", "2.0", 2.0, False])
def test_bad_max_pages_is_skipped_with_a_reason(list_file, bad):
    write_payload(list_file, {"targets": [{"url_or_id": "7001234", "max_pages": bad}]})
    result = watch_list.import_targets([], list_file)
    assert not result.added
    assert "页数上限无效" in result.skipped[0][0]


def test_bare_number_as_url_is_kept_as_is(list_file):
    write_payload(list_file, {"targets": [{"url_or_id": "7001234"}]})
    assert watch_list.import_targets([], list_file).added[0].url_or_id == "7001234"


def test_url_that_cannot_be_parsed_but_has_a_thread_id(list_file):
    """网址无效且串号可用时，按串号重建站点网址。"""
    write_payload(list_file, {"targets": [{"url_or_id": "随便写的", "thread_id": 7001234}]})
    result = watch_list.import_targets([], list_file)
    assert result.added[0].url_or_id == "https://www.nmbxd1.com/t/7001234"


def test_hashes_accept_a_comma_separated_string(list_file):
    """饼干筛选字符串兼容中英文逗号混用。"""
    write_payload(list_file, {"targets": [{"url_or_id": "7001234", "hashes": "AAA, BBB，CCC"}]})
    result = watch_list.import_targets([], list_file)
    assert result.added[0].include_hashes == ["AAA", "BBB", "CCC"]


def test_old_field_name_include_hashes_is_still_read(list_file):
    write_payload(list_file, {"targets": [{"url_or_id": "7001234", "include_hashes": ["AAA"]}]})
    assert watch_list.import_targets([], list_file).added[0].include_hashes == ["AAA"]


def test_bad_values_fall_back_to_the_same_defaults_as_the_program(list_file):
    write_payload(
        list_file,
        {"targets": [{"url_or_id": "7001234", "scope": "", "format_key": "", "image_mode": ""}]},
    )
    got = watch_list.import_targets([], list_file).added[0]
    assert (got.scope, got.format_key, got.image_mode) == ("all", "html", "embed")


def test_format_and_scope_are_case_insensitive(list_file):
    write_payload(list_file, {"targets": [{"url_or_id": "7001234", "format_key": "PDF", "scope": "PO"}]})
    got = watch_list.import_targets([], list_file).added[0]
    assert (got.format_key, got.scope) == ("pdf", "po")


# ---------- 合并与去重 ----------


def test_import_merges_instead_of_replacing(list_file):
    """合并时仅将新增条目列入 added。"""
    existing = [target(url_or_id="7001111")]
    write_payload(list_file, {"targets": [{"url_or_id": "7002222"}]})
    result = watch_list.import_targets(existing, list_file)
    assert [t.thread_id for t in result.added] == [7002222]


def test_same_thread_with_another_format_is_a_new_entry(list_file):
    """同一串采用不同导出格式时应分别监控。"""
    existing = [target(url_or_id="7001234", format_key="html")]
    write_payload(list_file, {"targets": [{"url_or_id": "7001234", "format_key": "txt"}]})
    result = watch_list.import_targets(existing, list_file)
    assert len(result.added) == 1
    assert result.skipped == []


def test_exact_duplicate_is_skipped_with_a_reason(list_file):
    existing = [target(url_or_id="7001234", format_key="html", scope="all")]
    write_payload(list_file, {"targets": [{"url_or_id": "7001234", "format_key": "html"}]})
    result = watch_list.import_targets(existing, list_file)
    assert result.added == []
    assert result.skipped == [("已存在相同的监控规则", "No.7001234")]


def test_entries_that_match_the_existing_list_are_reported_as_duplicates(list_file):
    """与现有配置相同的条目应列入 duplicates，供替换列表时保留。"""
    existing = [target(url_or_id="7001234", format_key="html", scope="all")]
    write_payload(list_file, {"targets": [{"url_or_id": "7001234", "format_key": "html"}]})
    result = watch_list.import_targets(existing, list_file)
    assert [t.thread_id for t in result.duplicates] == [7001234]
    assert result.added == []


def test_duplicates_are_mentioned_in_the_summary(list_file):
    existing = [target(url_or_id="7001234", format_key="html", scope="all")]
    write_payload(list_file, {"targets": [{"url_or_id": "7001234", "format_key": "html"}]})
    result = watch_list.import_targets(existing, list_file)
    assert result.summary == "新增 0 条，原本就有 1 条，跳过 1 条"


def test_duplicates_inside_one_file_are_collapsed(list_file):
    write_payload(
        list_file,
        {"targets": [{"url_or_id": "7001234"}, {"url_or_id": "https://www.nmbxd1.com/t/7001234"}]},
    )
    result = watch_list.import_targets([], list_file)
    assert len(result.added) == 1
    assert result.duplicates == []
    assert result.skipped == [("文件中重复的监控规则", "No.7001234")]


def test_replace_keeps_one_copy_of_each_existing_and_new_rule(list_file):
    """替换清单时，已有规则和新增规则都只保留文件中的第一条。"""
    existing = [target(url_or_id="7001234"), target(url_or_id="7009999")]
    url = "https://www.nmbxd1.com/t/7001234"
    entries = [
        {"url_or_id": url},
        {"url_or_id": "7001234", "format_key": "txt"},
        {"url_or_id": "7001234"},
        {"url_or_id": url, "format_key": "txt"},
        {"url_or_id": url},
    ]
    write_payload(list_file, {"targets": entries})
    result = watch_list.import_targets(existing, list_file)
    assert result.total == len(entries)
    assert [(t.url_or_id, t.format_key) for t in result.duplicates] == [(url, "html")]
    assert [(t.url_or_id, t.format_key) for t in result.added] == [("7001234", "txt")]
    assert result.skipped[0] == (watch_list.EXISTING_RULE, "No.7001234")
    assert result.skipped[1:] == [("文件中重复的监控规则", "No.7001234")] * 3


def test_empty_file_imports_nothing_and_says_zero(list_file):
    write_payload(list_file, {"targets": []})
    result = watch_list.import_targets([target()], list_file)
    assert result.added == [] and result.skipped == [] and result.total == 0
    assert result.summary == "新增 0 条"


def test_summary_mentions_skips(list_file):
    write_payload(list_file, {"targets": [{"url_or_id": "7001234"}, {"url_or_id": "坏"}]})
    result = watch_list.import_targets([], list_file)
    assert result.summary == "新增 1 条，跳过 1 条"


def test_watch_entry_accepts_the_folder_image_mode() -> None:
    """监控配置支持将图片保存到单独目录。"""
    from xdao.watch_list import target_from_entry

    got = target_from_entry({"url_or_id": "7001234", "image_mode": "folder"})
    assert got.image_mode == "folder"


@pytest.mark.parametrize("format_key", ["txt", "pdf", "epub"])
def test_import_uses_the_effective_image_mode_before_deduplication(list_file, format_key):
    entry = {"url_or_id": "7001234", "hashes": ["SAMPLE1", "DEMO2"], "format_key": format_key}
    write_payload(list_file, {"targets": [{**entry, "image_mode": "folder"}, entry]})
    original = list_file.read_bytes()

    result = watch_list.import_targets([], list_file)
    assert [t.image_mode for t in result.added] == ["embed"]
    assert len(result.skipped) == 1
    restored = watch_list.saved_target(result.added[0].to_dict())
    assert target_key(restored) == target_key(result.added[0])
    repeated = watch_list.import_targets([restored], list_file)
    assert repeated.added == [] and repeated.duplicates == [restored]
    assert list_file.read_bytes() == original


@pytest.mark.parametrize("format_key, expected", [
    ("html", "folder"), ("markdown", "folder"), ("txt", "embed"), ("pdf", "embed"), ("epub", "embed"),
])
def test_saved_dir_alias_keeps_the_same_rule_after_save(format_key, expected):
    entry = {"url_or_id": "7001234", "format_key": format_key, "image_mode": "dir"}
    rule = watch_list.saved_target(entry)
    assert rule.image_mode == expected
    assert WatchTarget.from_dict(entry) == rule
    assert watch_list.saved_target(rule.to_dict()) == rule
    assert entry["image_mode"] == "dir"


def test_saved_targets_keep_positions_duplicates_and_original_records():
    legacy = {"thread_id": "12", "site": " BOG ", "include_hashes": " AA，BB, ", "extra": 5}
    records = [None, legacy, {"url_or_id": "7001", "hashes": 123}, {"url_or_id": 12}, legacy]
    before = json.dumps(records)
    targets = watch_list.saved_targets(records)
    assert [t.label if t else None for t in targets] == [None, "B岛 12", None, "12", "B岛 12"]
    assert targets[1].include_hashes == ["AA", "BB"]
    assert targets[1] is not targets[4]
    assert json.dumps(records) == before
    assert watch_list.saved_targets([]) == []


@pytest.mark.parametrize("fields", [
    {"image_mode": "dir"},
    {"image_mode": "folder"},
    {"image_mode": "folder", "format_key": "txt"},
    {"image_mode": "folder", "format_key": "html"},
    {"image_mode": "folder", "format_key": "markdown"},
    {"image_mode": "other"},
    {"max_pages": " ０２ "},
    {"max_pages": "1_2"},
    {"max_pages": True},
    {"max_pages": 2.5},
])
def test_saved_target_preserves_legacy_image_and_page_settings(fields):
    record = {"url_or_id": "7001", **fields}
    assert watch_list.saved_target(record) == WatchTarget.from_dict(record)


def test_saved_target_does_not_relax_file_import_validation():
    for options in ({"image_mode": "dir"}, {"max_pages": "+3"}):
        record = {"url_or_id": "7001", **options}
        assert watch_list.saved_target(record).thread_id == 7001
        with pytest.raises(watch_list.WatchListError):
            watch_list.target_from_entry(record)


def test_saved_target_uses_the_same_address_and_author_rules_as_import():
    for record in [
        {"url_or_id": "https://bog.ac/t/12/3?tag=test", "thread_id": 345, "hashes": "AA,BB"},
        {"url_or_id": "broken", "site": "bog", "thread_id": 12, "hashes": [" AA ", "", "BB"]},
        {"thread_id": "7001", "scope": " PO ", "format_key": "HTML", "include_hashes": ["AA"]},
    ]:
        assert watch_list.saved_target(record) == watch_list.target_from_entry(record)


@pytest.mark.parametrize("entry", [
    None, False, 7001, "private-value", [], {},
    {"url_or_id": "private-value"},
    {"url_or_id": "7001", "site": "private-value"},
    {"url_or_id": "7001", "scope": "private-value"},
    {"url_or_id": "7001", "format_key": "private-value"},
    {"url_or_id": "7001", "hashes": True},
    {"url_or_id": "7001", "include_hashes": {"private-value": 1}},
    {"url_or_id": "https://bog.ac/t/12", "site": "xdao", "thread_id": 12},
    {"thread_id": "9" * 5000},
])
def test_bad_saved_target_does_not_disclose_its_contents(entry):
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.saved_target(entry)
    assert "private-value" not in str(excinfo.value)
    assert watch_list.saved_targets([entry]) == [None]


def test_saved_targets_isolate_conversion_errors():
    class BrokenValue:
        def __str__(self):
            raise ValueError("private-value")

    entry = {"url_or_id": "7001", "hashes": [BrokenValue()]}
    with pytest.raises(watch_list.WatchListError) as excinfo:
        watch_list.saved_target(entry)
    assert "private-value" not in str(excinfo.value)
    assert watch_list.saved_targets([entry, {"url_or_id": "7002"}]) == [None, WatchTarget("7002")]


# ---------- 可选站点字段与旧版列表兼容性 ----------


def test_watch_list_roundtrips_bog_urls_and_explicit_numeric_ids(list_file) -> None:
    targets = [
        WatchTarget("https://bog.ac/t/12345678"),
        WatchTarget("7001235", site="bog"),
    ]
    watch_list.export_targets(targets, list_file)
    back = watch_list.read_targets(list_file)
    assert [item.resolved_site for item in back] == ["bog", "bog"]
    assert [item.thread_id for item in back] == [12345678, 7001235]
    assert json.loads(list_file.read_text(encoding="utf-8"))["schema"] == 1


def test_short_bog_urls_keep_the_site_and_page_when_imported(list_file):
    url = "https://bog.ac/t/12/3?tag=test"
    write_payload(list_file, {"targets": [
        {"url_or_id": url, "thread_id": 345},
        {"url_or_id": "12"},
        {"url_or_id": "https://bog.ac/t/12"},
    ]})
    result = watch_list.import_targets([], list_file)
    assert [(t.url_or_id, t.resolved_site, t.thread_id) for t in result.added] == [
        (url, "bog", 12), ("12", "xdao", 12),
    ]
    assert result.skipped == [("文件中重复的监控规则", "B岛 12")]
    watch_list.export_targets(result.added, list_file)
    assert [target_key(t) for t in watch_list.read_targets(list_file)] == [target_key(t) for t in result.added]


@pytest.mark.parametrize("url,site,expected", [
    ("broken", "auto", "https://www.nmbxd1.com/t/456"),
    ("https://bog.ac/t/789/0", "bog", "https://bog.ac/t/456"),
])
def test_bad_url_is_rebuilt_from_the_legacy_number_and_site(url, site, expected):
    entry = {"url_or_id": url, "site": site, "thread_id": "456"}
    item = watch_list.target_from_entry(entry)
    assert item.url_or_id == expected and item.thread_id == 456 and item.site == site
    del entry["thread_id"]
    with pytest.raises(watch_list.WatchListError, match="串号"):
        watch_list.target_from_entry(entry)


@pytest.mark.parametrize("url,site", [
    ("https://bog.ac/t/789", "xdao"),
    ("https://www.nmbxd1.com/t/789", "bog"),
    ("https://bog.ac/t/789/0", "auto"),
    ("other.example/t/789", "auto"),
])
def test_watch_import_never_reassigns_a_conflicting_url_to_another_site(list_file, url, site):
    write_payload(list_file, {"targets": [
        {"url_or_id": url, "site": site, "thread_id": 789},
        {"url_or_id": "123"},
    ]})
    result = watch_list.import_targets([], list_file)
    assert [t.thread_id for t in result.added] == [123]
    assert len(result.skipped) == 1 and "站点" in result.skipped[0][0]


def test_invalid_legacy_ids_do_not_block_the_remaining_entries(list_file):
    bad = [True, 0, -1, 123.5, "123.5", "https://other.example/t/123", [123], {"id": 123}]
    entries = [{"thread_id": value} for value in bad]
    entries.append({"url_or_id": "²"})
    entries.extend([{"thread_id": "12", "site": "bog"}, {"url_or_id": "broken", "thread_id": 12}])
    write_payload(list_file, {"targets": entries})
    result = watch_list.import_targets([], list_file)
    assert len(result.skipped) == len(entries) - 2
    assert [(t.resolved_site, t.thread_id) for t in result.added] == [("bog", 12), ("xdao", 12)]


def test_watch_list_merges_same_number_from_different_sites(list_file) -> None:
    write_payload(list_file, {"targets": [
        {"url_or_id": "12345678"},
        {"url_or_id": "https://bog.ac/t/12345678"},
        {"url_or_id": "12345678", "site": "bog"},
    ]})
    result = watch_list.import_targets([], list_file)
    assert len(result.added) == 2
    assert result.duplicates == []
    assert result.skipped == [("文件中重复的监控规则", "B岛 12345678")]
    assert {item.resolved_site for item in result.added} == {"xdao", "bog"}


def test_watch_list_repairs_a_bog_url_using_its_explicit_site(list_file) -> None:
    write_payload(list_file, {"targets": [
        {"url_or_id": "broken", "thread_id": 12345678, "site": "bog"},
    ]})
    back = watch_list.read_targets(list_file)
    assert len(back) == 1
    assert back[0].url_or_id == "https://bog.ac/t/12345678"
    assert back[0].resolved_site == "bog"


def test_watch_list_skips_an_unrecognized_site(list_file) -> None:
    write_payload(list_file, {"targets": [
        {"url_or_id": "12345678", "site": "other"},
        {"url_or_id": "7001235"},
    ]})
    result = watch_list.import_targets([], list_file)
    assert [item.thread_id for item in result.added] == [7001235]
    assert len(result.skipped) == 1
    assert "站点" in result.skipped[0][0]
