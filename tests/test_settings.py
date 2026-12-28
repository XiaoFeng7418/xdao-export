"""配置迁移、默认值和读写保护。

dataclass 会在类定义时绑定路径工厂。测试通过子类指定临时配置文件，
避免读写用户目录。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Barrier

import pytest

from xdao import settings as settings_module
from xdao.pdf_opts import PdfOptions, from_settings
from xdao.settings import (
    DEFAULT_EXPORT_FONT_SIZE,
    DEFAULT_PAGE_WORKERS,
    DEFAULT_MAX_PAGES,
    DEFAULT_PDF_BACKGROUND,
    DEFAULT_PDF_MARGIN,
    DEFAULT_PDF_MARGIN_MM,
    DEFAULT_PDF_ORIENTATION,
    DEFAULT_PDF_PAGE_RANGES,
    DEFAULT_PDF_PAPER,
    DEFAULT_PDF_SCALE,
    DEFAULT_UI_FONT_SCALE,
    DEFAULT_UNTIL_THREAD_ID,
    AppSettings,
)

PDF_FIELDS = (
    "pdf_paper",
    "pdf_orientation",
    "pdf_margin",
    "pdf_margin_mm",
    "pdf_scale",
    "pdf_background",
    "pdf_page_ranges",
)

RANGE_FIELDS = ("max_pages", "until_thread_id", "until_floor", "until_post_id")

RANGE_DEFAULTS = {
    "max_pages": DEFAULT_MAX_PAGES,
    "until_thread_id": DEFAULT_UNTIL_THREAD_ID,
    "until_floor": 0,
    "until_post_id": 0,
}

#: 「字号」那两个键：导出成品的正文字号（px）与界面字号比例。
FONT_FIELDS = ("export_font_size", "ui_font_scale")

FONT_DEFAULTS = {
    "export_font_size": DEFAULT_EXPORT_FONT_SIZE,
    "ui_font_scale": DEFAULT_UI_FONT_SCALE,
}

#: 「批量断点续跑」那一个键：成品已存在就跳过。
SKIP_FIELDS = ("skip_existing",)

#: v0.21.0 合并导出（默认关：一个串一份文件）
MERGE_FIELDS = ("merge_export",)

SKIP_DEFAULTS = {"skip_existing": False}
MERGE_DEFAULTS = {"merge_export": False}

#: v0.21.21 并行抓页（默认 1 ＝一页一页抓，与旧版本逐字节一致）
PAGE_FIELDS = ("page_workers",)

PAGE_DEFAULTS = {"page_workers": DEFAULT_PAGE_WORKERS}

DEFAULTS = {
    "pdf_paper": DEFAULT_PDF_PAPER,
    "pdf_orientation": DEFAULT_PDF_ORIENTATION,
    "pdf_margin": DEFAULT_PDF_MARGIN,
    "pdf_margin_mm": DEFAULT_PDF_MARGIN_MM,
    "pdf_scale": DEFAULT_PDF_SCALE,
    "pdf_background": DEFAULT_PDF_BACKGROUND,
    "pdf_page_ranges": DEFAULT_PDF_PAGE_RANGES,
}

#: v0.7.0 的配置文件长这样：正好是这几个新键出现之前的那一套。
LEGACY_V070 = {
    "userhash": "OLDTESTHASH",
    "output_dir": None,
    "proxy": "",
    "timeout": 20.0,
    "retries": 2,
    "throttle": 0.08,
    "format_key": "pdf",
    "scope": "all",
    "filename_template": "",
    "include_hashes": "",
    "image_mode": "embed",
    "pdf_browser": "",
    "use_cache": True,
    "cache_dir": "",
    "watch_interval": 300.0,
    "verify_cached": False,
    "watch_targets": [],
    "notify": True,
    "notify_interval": 900.0,
    "theme": "light",
    "extra": {},
}


def settings_type(path: Path) -> type[AppSettings]:
    """造一个「配置路径指向 path」的 AppSettings 子类。

    只重新声明 ``_path`` 这一个字段，``load()`` / ``_apply()`` / ``save()`` 跑的还是
    父类那份代码；但落点从用户的 ``%APPDATA%`` 换成了临时目录。
    """

    @dataclass
    class _PathSettings(AppSettings):
        _path: Path = field(default_factory=lambda: path)

    return _PathSettings


def load_config(path: Path) -> AppSettings:
    """读指定配置文件，并确认真的读了它（而不是用户那份）。"""
    settings = settings_type(path).load()
    assert settings.config_path == path, "配置路径跑偏了，可能读到了真实用户配置"
    return settings


def fresh_config(path: Path) -> AppSettings:
    """一个全新的配置对象，落点在 path。"""
    settings = settings_type(path)()
    assert settings.config_path == path, "配置路径跑偏了，可能写到了真实用户配置"
    return settings


def write_config(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def config_path(artifacts_dir: Path) -> Path:
    return artifacts_dir / "config.json"


@pytest.fixture
def legacy_config(config_path: Path) -> Path:
    """一份老配置：没有那 7 个新键。"""
    return write_config(config_path, LEGACY_V070)


# ---------------------------------------------------------------- 默认值


def test_defaults_are_the_web_page_style(config_path: Path) -> None:
    """全新安装（没有任何配置）时，7 个键都必须是「跟随网页样式」那组值。

    注意用的是 ``fresh_config``（落点在临时目录）而不是裸 ``AppSettings()``：
    后者会被 ``tests/conftest.py`` 的守卫拦下 —— 那条守卫是正确的，见文件开头。
    """
    settings = fresh_config(config_path)
    assert {name: getattr(settings, name) for name in PDF_FIELDS} == DEFAULTS


def test_legacy_config_reads_as_defaults(legacy_config: Path) -> None:
    """老配置里没有这些键 → 每个键都落在默认值上。"""
    loaded = load_config(legacy_config)

    assert loaded.userhash == "OLDTESTHASH"  # 老键照常读出来
    assert {name: getattr(loaded, name) for name in PDF_FIELDS} == DEFAULTS


def test_legacy_config_still_renders_like_v070(legacy_config: Path) -> None:
    """老配置算出来的 PDF 选项必须是「不套纸张参数」那条路。

    这是「行为不变」的实质：``is_default`` 为真、``needs_cdp`` 为假，
    PDF 渲染就不会用 CDP 覆盖纸张/边距，与升级前一模一样。
    """
    options = from_settings(load_config(legacy_config))

    assert options == PdfOptions()
    assert options.is_default is True
    assert options.needs_cdp is False
    # 边距交给浏览器的 @page 规则（跟随网页样式），不是这里另算一套。
    assert options.to_cdp_params()["preferCSSPageSize"] is True


def test_legacy_config_gains_only_the_new_keys(legacy_config: Path) -> None:
    """存回去只是多出这些新键：老键与老值一个字都不许变。

    「新键」= PDF 那 7 个 + 导出范围的 2 个（页数上限、串号截止）+ 字号的 2 个。
    """
    load_config(legacy_config).save()

    data = json.loads(legacy_config.read_text(encoding="utf-8"))
    for key, value in LEGACY_V070.items():
        assert data[key] == value, f"老键 {key} 被改动了"
    for name in PDF_FIELDS:
        assert data[name] == DEFAULTS[name]
    for name in RANGE_FIELDS:
        assert data[name] == RANGE_DEFAULTS[name]
    for name in FONT_FIELDS:
        assert data[name] == FONT_DEFAULTS[name]
    for name in SKIP_FIELDS:
        assert data[name] == SKIP_DEFAULTS[name]
    for name in MERGE_FIELDS:
        assert data[name] == MERGE_DEFAULTS[name]
    for name in PAGE_FIELDS:
        assert data[name] == PAGE_DEFAULTS[name]
    # schema 是老配置里唯一多出来的「标记位」：它只用来判断「1 是否特意选的」。
    assert data["schema"] == settings_module.SCHEMA_VERSION
    assert (
        set(data) - set(LEGACY_V070) - {"schema"}
        == set(PDF_FIELDS)
        | set(RANGE_FIELDS)
        | set(FONT_FIELDS)
        | set(SKIP_FIELDS)
        | set(MERGE_FIELDS)
        | set(PAGE_FIELDS)
    )


# ---------------------------------------------------------------- 有效值


def test_values_round_trip(config_path: Path) -> None:
    """界面/命令行写进来的值要能原样存下来、再读回来。"""
    settings = fresh_config(config_path)
    settings.pdf_paper = "a3"
    settings.pdf_orientation = "landscape"
    settings.pdf_margin = "narrow"
    settings.pdf_margin_mm = "22.5"
    settings.pdf_scale = "0.8"
    settings.pdf_background = False
    settings.pdf_page_ranges = "1-3,5"
    settings.save()

    loaded = load_config(config_path)
    assert loaded.pdf_paper == "a3"
    assert loaded.pdf_orientation == "landscape"
    assert loaded.pdf_margin == "narrow"
    assert loaded.pdf_margin_mm == "22.5"
    assert loaded.pdf_scale == "0.8"  # 字符串，不是 0.8000000000000001
    assert loaded.pdf_background is False
    assert loaded.pdf_page_ranges == "1-3,5"

    options = from_settings(loaded)
    assert options.needs_cdp is True
    assert "A3" in options.describe() and "横向" in options.describe()


def test_case_whitespace_and_chinese_booleans(config_path: Path) -> None:
    """大小写、空白与「是/否」都要认（配置是用户手改得动的文本）。"""
    write_config(
        config_path,
        {
            "pdf_paper": " A3 ",
            "pdf_orientation": "Landscape",
            "pdf_margin": "WIDE",
            "pdf_margin_mm": " 18 ",
            "pdf_scale": "1.25",
            "pdf_background": "否",
            "pdf_page_ranges": "1-3, 5",
        },
    )

    loaded = load_config(config_path)
    assert loaded.pdf_paper == "a3"
    assert loaded.pdf_orientation == "landscape"
    assert loaded.pdf_margin == "wide"
    assert loaded.pdf_margin_mm == "18"
    assert loaded.pdf_scale == "1.25"
    assert loaded.pdf_background is False
    assert loaded.pdf_page_ranges == "1-3,5"  # 空白归一化，写法仍是用户那套

    assert settings_module._as_bool("开", False) is True
    assert settings_module._as_bool("off", True) is False


@pytest.mark.parametrize(
    ("name", "bad"),
    (
        ("pdf_paper", "b5"),
        ("pdf_paper", "A4纸"),
        ("pdf_orientation", "斜"),
        ("pdf_margin", "thin"),
        ("pdf_margin_mm", "999"),
        ("pdf_margin_mm", "abc"),
        ("pdf_scale", "5"),  # 越界不能悄悄夹到 2.0，那会让用户以为生效了
        ("pdf_scale", "abc"),
        ("pdf_scale", None),
        ("pdf_background", "maybe"),
        ("pdf_page_ranges", "5-2"),
        ("pdf_page_ranges", "1-"),
        ("pdf_paper", None),
        ("pdf_margin", ""),
    ),
)
def test_bad_values_fall_back_to_defaults(config_path: Path, name: str, bad) -> None:
    """坏值只影响它自己那一项，回落默认；读配置绝不能抛异常。"""
    write_config(config_path, {"pdf_paper": "a3", "pdf_scale": "0.9", name: bad})

    loaded = load_config(config_path)

    assert getattr(loaded, name) == DEFAULTS[name]
    if name != "pdf_paper":
        assert loaded.pdf_paper == "a3"  # 别的项不受牵连
    if name != "pdf_scale":
        assert loaded.pdf_scale == "0.9"


@pytest.mark.parametrize(
    "broken",
    (
        "{ 这不是 JSON",
        "[]",  # 合法 JSON 但不是对象
        "null",
    ),
)
def test_broken_config_file_falls_back_to_defaults(config_path: Path, broken: str) -> None:
    """配置文件损坏时静默回退默认值，程序照常启动。"""
    config_path.write_text(broken, encoding="utf-8")

    loaded = load_config(config_path)
    assert {name: getattr(loaded, name) for name in PDF_FIELDS} == DEFAULTS
    assert {name: getattr(loaded, name) for name in RANGE_FIELDS} == RANGE_DEFAULTS


# 配置读取失败与监控设置


@pytest.mark.parametrize("content", [b"{", b"[]", b"null", b"\xff", b'{"watch_targets": {}}', b'{"watch_targets": null}'])
def test_unreadable_settings_do_not_replace_the_original(config_path: Path, content: bytes) -> None:
    config_path.write_bytes(content)
    settings = load_config(config_path)
    assert not settings.save()
    assert settings.load_failed
    assert not replace(settings, scope="po").save()
    assert config_path.read_bytes() == content


def test_read_error_is_distinct_from_first_run(config_path: Path, monkeypatch) -> None:
    new = load_config(config_path)
    assert not new.load_failed and new.save()
    original = config_path.read_bytes()
    with monkeypatch.context() as patch:
        def denied(*args, **kwargs):
            raise PermissionError
        patch.setattr(Path, "read_text", denied)
        settings = load_config(config_path)
    assert settings.load_failed and not settings.save()
    assert config_path.read_bytes() == original
    assert load_config(config_path).save()


def test_apply_error_discards_partial_values(config_path: Path, monkeypatch) -> None:
    write_config(config_path, {"scope": "po"})
    def broken(settings, data):
        settings.scope = "po"
        raise ValueError
    monkeypatch.setattr(AppSettings, "_apply", broken)
    settings = load_config(config_path)
    assert settings.load_failed and settings.scope == "all" and not settings.save()


@pytest.mark.parametrize("key", ["userhash", "output_dir"])
@pytest.mark.parametrize("value", [True, False, 0, 42, [1], {"id": 2}, "invalid\x00value"])
def test_invalid_login_or_path_keeps_the_original_configuration(config_path: Path, key, value) -> None:
    write_config(config_path, {key: value, "theme": "dark"})
    original = config_path.read_bytes()
    settings = load_config(config_path)
    assert getattr(settings, key) is None
    assert settings.theme_name == "dark"
    assert settings.load_failed and not settings.save()
    assert config_path.read_bytes() == original


@pytest.mark.parametrize("blank", [None, "", " \t"])
def test_unset_login_and_output_directory_are_valid(config_path: Path, blank) -> None:
    write_config(config_path, {"userhash": blank, "output_dir": blank})
    settings = load_config(config_path)
    assert settings.userhash is None and settings.output_dir is None
    assert settings.save()


def test_mixed_watch_records_survive_other_preference_changes(config_path: Path) -> None:
    items = [None, {"thread_id": "12", "site": "bog"}, 7, "unknown", [3], {"x": True}]
    write_config(config_path, {"watch_targets": items})
    settings = load_config(config_path)
    assert settings.watch_targets == items
    assert replace(settings, scope="po").save()
    assert load_config(config_path).watch_targets == items
    assert "load_failed" not in json.loads(config_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("value", "expected"), [
    ("1e999", 300), ("nan", 300), (float("inf"), 300), (10**500, 300),
    (12, 15), ("15.5", 15.5), (1e300, 31_536_000), (True, 300), (None, 300),
])
def test_watch_interval_is_safe_for_timer(config_path: Path, value, expected) -> None:
    write_config(config_path, {"watch_interval": value})
    assert load_config(config_path).watch_interval == expected


@pytest.mark.parametrize("key", ["timeout", "throttle", "notify_interval"])
def test_invalid_infinite_durations_revert_to_default(config_path: Path, key: str) -> None:
    write_config(config_path, {key: "1e999"})
    assert getattr(load_config(config_path), key) == getattr(fresh_config(config_path), key)


# 导出范围

def test_export_range_defaults_are_unlimited(config_path: Path) -> None:
    """默认使用安全页数上限，不限制串号。"""
    settings = fresh_config(config_path)
    assert {name: getattr(settings, name) for name in RANGE_FIELDS} == RANGE_DEFAULTS
    assert settings.max_pages == 0
    assert settings.until_thread_id == ""


def test_export_range_round_trip(config_path: Path) -> None:
    """保存后重新加载，保留页数上限和界面回显的串网址。"""
    settings = fresh_config(config_path)
    settings.max_pages = 12
    settings.until_thread_id = "https://www.nmbxd1.com/t/50000001"
    settings.until_floor = 120
    settings.until_post_id = 50577215
    settings.save()

    loaded = load_config(config_path)
    assert loaded.max_pages == 12
    assert loaded.until_thread_id == "https://www.nmbxd1.com/t/50000001"
    assert (loaded.until_floor, loaded.until_post_id) == (120, 50577215)


@pytest.mark.parametrize('floor,post,expected', [
    ('#１２０', ' No.50577215 ', (120, 50577215)),
    (True, 12345, (0, 12345)), (7, -1, (7, 0)), ('3.0', '1' * 50, (0, 0)),
])
def test_post_limits_load_independently(config_path, floor, post, expected):
    write_config(config_path, {'until_floor': floor, 'until_post_id': post, 'until_thread_id': '50000001'})
    loaded = load_config(config_path)
    assert (loaded.until_floor, loaded.until_post_id) == expected
    assert loaded.until_thread_id == '50000001' and not loaded.load_failed


def test_export_range_zero_and_empty_survive_a_round_trip(config_path: Path) -> None:
    """保存后重新加载，保留表示默认范围的零和空串。"""
    settings = fresh_config(config_path)
    settings.max_pages = 0
    settings.until_thread_id = ""
    settings.save()

    loaded = load_config(config_path)
    assert loaded.max_pages == 0
    assert loaded.until_thread_id == ""


@pytest.mark.parametrize(
    "bad",
    (None, "", "abc", -1, True, False, 3.5, 3.0, "3.5", "1_0", "+3", "²", [], {}),
)
def test_bad_max_pages_falls_back_to_unlimited(config_path: Path, bad: object) -> None:
    """无效的页数上限回退至默认值，保留截止串号。"""
    write_config(config_path, {"max_pages": bad, "until_thread_id": "50000001"})

    loaded = load_config(config_path)

    assert loaded.max_pages == DEFAULT_MAX_PAGES
    assert loaded.until_thread_id == "50000001"


@pytest.mark.parametrize("value", (12, "12", " 0012 ", "１２"))
def test_max_pages_accepts_integers_and_decimal_text(config_path: Path, value: object) -> None:
    write_config(config_path, {"max_pages": value})

    assert load_config(config_path).max_pages == 12


def test_oversized_max_pages_are_rejected():
    from xdao.settings import parse_max_pages

    assert parse_max_pages("9" * 5000) is None
    assert parse_max_pages(10**5000) is None


@pytest.mark.parametrize(
    "bad",
    (
        None, "", "不是网址", "abc123xyz", 0, [], {}, 7001.5, "7001串", "https://example.com/t/7001",
        "https://www.nmbxd1.com/t/7001.5", "https://bog.ac/t/7001/0",
    ),
)
def test_bad_until_thread_id_falls_back_to_no_cutoff(config_path: Path, bad: object) -> None:
    """无效的截止串号回退至默认值，保留页数上限。"""
    write_config(config_path, {"max_pages": 7, "until_thread_id": bad})

    loaded = load_config(config_path)

    assert loaded.until_thread_id == DEFAULT_UNTIL_THREAD_ID
    assert loaded.max_pages == 7


@pytest.mark.parametrize(
    "good,expected",
    (
        (50000001, "50000001"),  # 纯数字（JSON 里也可能写成数字）
        (" 50000001 ", "50000001"),  # 手改配置时带空白
        ("https://www.nmbxd1.com/t/50000001", "https://www.nmbxd1.com/t/50000001"),
        ("https://bog.ac/t/7001/3", "https://bog.ac/t/7001/3"),
        ("https://bog.ac/t/9", "9"),
        ("https://bog.ac/t/12/3", "12"),
    ),
)
def test_until_thread_id_keeps_anything_parseable(
    config_path: Path, good: object, expected: str
) -> None:
    """保留可回显的网址，B 岛短串链接转换成串号文本。"""
    write_config(config_path, {"until_thread_id": good})

    assert load_config(config_path).until_thread_id == expected


# ---------------------------------------------------------------- 字号
# 字号是 v0.15.0 新开出来的：同一份文档，有人看得清 10 点正文，有人得 15 点才顺眼。
# 这里钉住两个键的默认值与坏值回落 —— 尤其是默认导出字号必须
# 还是 14，否则老用户升级后成品的字号会自己变。


def test_font_defaults_keep_the_old_look(config_path: Path) -> None:
    """全新配置：导出正文 14px（＝写死值）、界面比例 1.0（＝原尺寸）。"""
    settings = fresh_config(config_path)
    assert {name: getattr(settings, name) for name in FONT_FIELDS} == FONT_DEFAULTS
    assert settings.export_font_size == 14
    assert settings.ui_font_scale == 1.0


def test_font_round_trip(config_path: Path) -> None:
    settings = fresh_config(config_path)
    settings.export_font_size = 20
    settings.ui_font_scale = 1.3
    settings.save()

    loaded = load_config(config_path)
    assert loaded.export_font_size == 20
    assert loaded.ui_font_scale == pytest.approx(1.3)


@pytest.mark.parametrize(
    "bad",
    (None, "", "abc", 0, -3, 9, 29, 1e9, [], {}),
)
def test_bad_export_font_size_falls_back_to_fourteen(config_path: Path, bad: object) -> None:
    """坏值（包括越界的 9 / 29）回落 14；另一个字号键不受牵连。"""
    write_config(config_path, {"export_font_size": bad, "ui_font_scale": 1.15})

    loaded = load_config(config_path)

    assert loaded.export_font_size == DEFAULT_EXPORT_FONT_SIZE
    assert loaded.ui_font_scale == pytest.approx(1.15)


@pytest.mark.parametrize(
    "raw,expected",
    (
        (1.15, 1.15),
        ("1.3", 1.3),
        (5.0, 2.0),  # 越界往回收，而不是丢掉用户的选择
        (0.1, 0.7),
    ),
)
def test_ui_font_scale_is_clamped(config_path: Path, raw: object, expected: float) -> None:
    """比例合法但越界时收进 [0.7, 2.0]；这比"回落到标准"更贴近用户的意思。"""
    write_config(config_path, {"ui_font_scale": raw})

    assert load_config(config_path).ui_font_scale == pytest.approx(expected)


@pytest.mark.parametrize("bad", (None, "", "特大", [], {}))
def test_bad_ui_font_scale_falls_back_to_standard(config_path: Path, bad: object) -> None:
    write_config(config_path, {"ui_font_scale": bad, "export_font_size": 18})

    loaded = load_config(config_path)

    assert loaded.ui_font_scale == DEFAULT_UI_FONT_SCALE
    assert loaded.export_font_size == 18


# ---------------------------------------------------------------- 路径守卫


def test_default_config_path_is_still_the_user_profile() -> None:
    """新键没有把配置搬到别处去：还是 %APPDATA%\\xdao-export\\config.json。

    这里**不能**造一个裸 ``AppSettings()`` 来问它 ``config_path``：那条路正是
    conftest 守卫要拦的「用例碰了用户真实配置」。所以改问两件等价的事 ——
    模块级的默认路径函数，以及 ``_path`` 的 default_factory 有没有被换掉。
    """
    expected = settings_module.app_config_dir() / "config.json"

    assert settings_module._default_config_path() == expected
    factory = AppSettings.__dataclass_fields__["_path"].default_factory
    assert factory is settings_module._default_config_path


def test_tests_never_touch_the_real_config(config_path: Path) -> None:
    """守卫：本文件所有读写都在临时目录里，别碰用户那份配置。

    这条用例存在的理由：最早的版本用 monkeypatch 改 ``_default_config_path``，
    而 dataclass 早就把 factory 绑进了 ``__init__``，于是测试静默读写了几十公里外
    的真实配置。现在 ``load_config`` / ``fresh_config`` 自带断言，这里再钉一遍。
    """
    real_dir = settings_module.app_config_dir()

    assert real_dir not in config_path.parents
    assert real_dir not in load_config(config_path).config_path.parents
    assert real_dir not in fresh_config(config_path).config_path.parents


def test_save_reports_whether_the_file_could_be_written(tmp_path: Path) -> None:
    """``save()`` 要把「写没写成」交出去（v0.13.53）。

    以前它把异常吞掉、什么都不返回，界面便无论成败都报「登录成功，饼干已保存。」——
    2026-10-11 实际运行中就出现了「日志说保存成功、``config.json`` 的修改时间停在两周前、
    重启程序还要重新登录」这种自相矛盾。写不进去是环境问题，但不许不出声。

    这里用「父路径是一个文件」造一个必然写不进去的落点：跨平台、不依赖权限设置。
    """
    ok_path = tmp_path / "ok" / "config.json"
    assert AppSettings(_path=ok_path).save() is True
    assert ok_path.exists()

    blocker = tmp_path / "blocker"
    blocker.write_text("我不是目录", encoding="utf-8")
    assert AppSettings(_path=blocker / "config.json").save() is False


@pytest.mark.parametrize("bad", [object(), "\ud800"], ids=["serialize", "encode"])
def test_failed_save_keeps_original_bytes_and_no_temp(legacy_config: Path, bad) -> None:
    """孤立代理码会通过 JSON 序列化，在 UTF-8 写入时失败。"""
    before = legacy_config.read_bytes()
    settings = load_config(legacy_config)
    settings.extra = {"bad": bad}
    assert settings.save() is False
    assert legacy_config.read_bytes() == before
    assert list(legacy_config.parent.iterdir()) == [legacy_config]


@pytest.mark.parametrize("step", ["permissions", "sync"])
def test_failed_write_keeps_original_and_no_temp(
    legacy_config: Path, step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = legacy_config.read_bytes()
    attempted = []

    def fail(*args) -> None:
        attempted.append(step)
        raise OSError("模拟写入失败")

    if step == "sync":
        monkeypatch.setattr(os, "fsync", fail)
    elif os.name == "nt":
        monkeypatch.setattr(settings_module, "_copy_windows_dacl", fail)
    else:
        monkeypatch.setattr(os, "fchmod", fail)
    assert fresh_config(legacy_config).save() is False
    assert attempted == [step]
    assert legacy_config.read_bytes() == before
    assert list(legacy_config.parent.iterdir()) == [legacy_config]


@pytest.mark.parametrize("existing", [False, True])
def test_failed_replace_cleans_only_its_own_file(
    config_path: Path, existing: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if existing:
        write_config(config_path, LEGACY_V070)
    unrelated = config_path.with_suffix(".tmp")
    unrelated.write_bytes(b"other writer")
    before = {p: p.read_bytes() for p in config_path.parent.iterdir()}
    staged = []

    def deny_replace(source: Path, destination: Path) -> None:
        staged.append((source.parent, destination, json.loads(source.read_bytes())["theme"]))
        raise PermissionError("配置被占用")

    monkeypatch.setattr(os, "replace", deny_replace)
    settings = fresh_config(config_path)
    settings.theme_name = "dark"
    assert settings.save() is False
    assert staged == [(config_path.parent.resolve(), config_path.resolve(), "dark")]
    assert {p: p.read_bytes() for p in config_path.parent.iterdir()} == before


@pytest.mark.parametrize("busy_count", [1, 4])
def test_save_retries_brief_windows_sharing_violation(
    legacy_config: Path, busy_count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = legacy_config.read_bytes()
    replace = os.replace
    attempts = []

    def busy(source: Path, target: Path) -> None:
        attempts.append(source)
        if len(attempts) <= busy_count:
            error = PermissionError("配置暂时被占用")
            error.winerror = 32
            raise error
        replace(source, target)

    monkeypatch.setattr(os, "replace", busy)
    success = fresh_config(legacy_config).save()
    assert success is (busy_count == 1)
    assert len(attempts) == (2 if success else 4)
    assert len(set(attempts)) == 1
    assert (legacy_config.read_bytes() == before) is (not success)
    assert list(legacy_config.parent.iterdir()) == [legacy_config]


@pytest.mark.parametrize("existing", [False, True])
def test_concurrent_saves_publish_one_whole_config(
    config_path: Path, existing: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if existing:
        write_config(config_path, LEGACY_V070)
    ready = Barrier(2, timeout=10)
    replace = os.replace
    staged = []

    def track(source: Path, destination: Path) -> None:
        staged.append(source)
        replace(source, destination)

    def save(settings: AppSettings) -> bool:
        ready.wait()
        return settings.save()

    monkeypatch.setattr(os, "replace", track)
    writers = [fresh_config(config_path) for _ in range(2)]
    for i, settings in enumerate(writers):
        settings.output_dir = f"目录 {i}"
        settings.extra = {"data": str(i) * (100 + i * 10000)}
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(save, writers)) == [True, True]

    assert len(set(staged)) == 2
    assert list(config_path.parent.iterdir()) == [config_path]
    saved = json.loads(config_path.read_bytes())
    assert (saved["output_dir"], saved["extra"]) in [(s.output_dir, s.extra) for s in writers]


def test_save_respects_existing_permissions(legacy_config: Path) -> None:
    before = legacy_config.read_bytes()
    try:
        legacy_config.chmod(0o400)
        assert fresh_config(legacy_config).save() is False
        assert legacy_config.read_bytes() == before
    finally:
        legacy_config.chmod(0o640)
    mode = stat.S_IMODE(legacy_config.stat().st_mode)
    assert fresh_config(legacy_config).save() is True
    assert stat.S_IMODE(legacy_config.stat().st_mode) == mode
    assert list(legacy_config.parent.iterdir()) == [legacy_config]


def test_save_rejects_a_directory_target(config_path: Path) -> None:
    config_path.mkdir()
    assert fresh_config(config_path).save() is False
    assert config_path.is_dir()
    assert list(config_path.parent.iterdir()) == [config_path]


def test_save_keeps_relative_unicode_path(artifacts_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(artifacts_dir)
    relative = Path("独立目录") / "用户设置.json"
    settings = fresh_config(relative)
    settings.output_dir = "备份目录"
    assert settings.save() is True
    assert settings.config_path == relative
    assert load_config(artifacts_dir / relative).output_dir == "备份目录"
    assert list(relative.parent.iterdir()) == [relative]


def test_save_through_symlink_keeps_the_link(artifacts_dir: Path) -> None:
    directory = artifacts_dir / "独立目录"
    directory.mkdir()
    target = write_config(directory / "用户设置.json", LEGACY_V070)
    link = artifacts_dir / "config.json"
    try:
        link.symlink_to(target.relative_to(link.parent))
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("这台机器不给普通用户建符号链接")
        raise
    settings = load_config(link)
    settings.output_dir = "备份目录"
    assert settings.save() is True
    assert settings.config_path == link and link.is_symlink()
    assert load_config(target).output_dir == "备份目录"
    assert list(directory.iterdir()) == [target]


# ---------------------------------------------------------------- 批量断点续跑


def test_skip_existing_is_off_by_default(config_path: Path) -> None:
    """默认关闭：老用户升级后行为不变，照旧每次都重新导出。"""
    assert load_config(config_path).skip_existing is False


def test_skip_existing_round_trip(config_path: Path) -> None:
    settings = fresh_config(config_path)
    settings.skip_existing = True
    settings.save()

    assert load_config(config_path).skip_existing is True


@pytest.mark.parametrize("bad", (None, "", "maybe", "随便", [], {}))
def test_bad_skip_existing_falls_back_to_off(config_path: Path, bad: object) -> None:
    """认不出的值一律当关闭 —— 宁可多导一遍，也别悄悄少导出文件。"""
    write_config(config_path, {"skip_existing": bad})
    assert load_config(config_path).skip_existing is False


@pytest.mark.parametrize("yes", (True, 1, "1", "true", "yes", "on", "是", "开"))
def test_truthy_skip_existing_reads_as_on(config_path: Path, yes: object) -> None:
    """手改配置写成 "1" / "开" 也算开 —— 和 pdf_background 那套宽容解析一致。"""
    write_config(config_path, {"skip_existing": yes})
    assert load_config(config_path).skip_existing is True

# ------------------------------------------------------ 图片模式「存到同名目录」

def test_image_mode_accepts_the_folder_mode(config_path: Path) -> None:
    write_config(config_path, {"image_mode": "folder"})
    assert load_config(config_path).image_mode == "folder"


def test_image_mode_round_trips_the_folder_mode(config_path: Path) -> None:
    settings = fresh_config(config_path)
    settings.image_mode = "folder"
    settings.save()
    assert load_config(config_path).image_mode == "folder"


# ---------- 合并导出（v0.21.0） ----------


def test_merge_export_is_off_by_default(config_path: Path) -> None:
    """默认关闭：不开就是旧行为（一个串一份文件），老用户升级后不会被改变。"""
    assert load_config(config_path).merge_export is False


def test_merge_export_round_trip(config_path: Path) -> None:
    settings = load_config(config_path)
    settings.merge_export = True
    assert settings.save()
    assert load_config(config_path).merge_export is True


@pytest.mark.parametrize("bad", (None, "", "maybe", 2, [], {}, 0.5))
def test_bad_merge_export_falls_back_to_off(config_path: Path, bad: object) -> None:
    write_config(config_path, {"merge_export": bad})
    assert load_config(config_path).merge_export is False


@pytest.mark.parametrize("yes", (True, "true", 1, "on", "是", "开"))
def test_truthy_merge_export_reads_as_on(config_path: Path, yes: object) -> None:
    from xdao import settings as settings_module

    write_config(config_path, {"merge_export": yes})
    assert load_config(config_path).merge_export == settings_module._as_bool(yes, False)
# ---------- 并行抓页（v0.21.21） ----------


def test_page_workers_defaults_to_two(config_path: Path) -> None:
    """v0.22.0 起默认两路：一个 79 页的串串行 346.9 秒，两路能省掉近一半等待。"""
    assert load_config(config_path).page_workers == DEFAULT_PAGE_WORKERS == 2


def test_legacy_page_workers_of_one_is_upgraded(config_path: Path) -> None:
    """老配置里那个 1 是当年的默认值、不是特意选的，所以一次性升成两路。"""
    write_config(config_path, {"page_workers": 1})
    assert load_config(config_path).page_workers == 2


def test_page_workers_of_one_is_kept_after_the_upgrade(config_path: Path) -> None:
    """已保存 schema 后将并发数设为 1 表示显式选择串行抓取，加载时应保留该值。"""
    settings = fresh_config(config_path)
    settings.page_workers = 1
    assert settings.save()
    data = json.loads(config_path.read_text(encoding="utf-8"))
    assert data["schema"] == settings_module.SCHEMA_VERSION
    assert load_config(config_path).page_workers == 1


def test_page_workers_round_trip(config_path: Path) -> None:
    settings = fresh_config(config_path)
    settings.page_workers = 4
    assert settings.save()
    assert load_config(config_path).page_workers == 4


@pytest.mark.parametrize("value,expected", ((2, 2), (3, 3), (6, 6), (0, 1), (-2, 1), (99, 6)))
def test_page_workers_is_clamped(config_path: Path, value: int, expected: int) -> None:
    """越界的数夹回 1~6：上限对站点礼貌，下限是「不能变成 0 路」。"""
    write_config(config_path, {"page_workers": value})
    assert load_config(config_path).page_workers == expected


@pytest.mark.parametrize("bad", (None, "", "abc", 1.5, [], {}))
def test_bad_page_workers_falls_back_to_the_default(config_path: Path, bad: object) -> None:
    # 1.5 会被 int() 截成 1（那就按 1 算），其余的坏值统一回落默认的两路。
    expected = 1 if isinstance(bad, float) else DEFAULT_PAGE_WORKERS
    write_config(config_path, {"page_workers": bad})
    assert load_config(config_path).page_workers == expected

def test_config_still_loads_when_tkinter_is_missing(tmp_path: Path) -> None:
    """缺 Tk 时完整加载全部配置，且不尝试导入 GUI 主题或 tkinter。"""
    config = {
        "schema": 2,
        "userhash": "TESTHASH",
        "output_dir": str(tmp_path / "备份"),
        "proxy": "http://127.0.0.1:9876",
        "timeout": 12.5,
        "retries": 4,
        "throttle": 0.5,
        "page_workers": 5,
        "format_key": "pdf",
        "scope": "po",
        "filename_template": "{id}-{title}",
        "include_hashes": "TESTHASH SECONDHASH",
        "image_mode": "url",
        "pdf_browser": "edge",
        "max_pages": 3,
        "until_thread_id": "7001234",
        "until_floor": 12,
        "until_post_id": 7002345,
        "export_font_size": 18,
        "ui_font_scale": 1.3,
        "skip_existing": True,
        "merge_export": True,
        "pdf_paper": "a4",
        "pdf_orientation": "landscape",
        "pdf_margin": "narrow",
        "pdf_margin_mm": "12",
        "pdf_scale": "0.9",
        "pdf_background": False,
        "pdf_page_ranges": "1-3,5",
        "use_cache": False,
        "cache_dir": str(tmp_path / "cache"),
        "watch_interval": 120.0,
        "verify_cached": True,
        "watch_targets": [{"thread_id": "7001234", "site": "bog"}],
        "notify": False,
        "notify_interval": 60.0,
        "theme": "dark",
        "extra": {"example": 1},
    }
    expected = {key: value for key, value in config.items() if key != "schema"}
    expected["theme_name"] = expected.pop("theme")
    assert set(expected) == set(AppSettings.__dataclass_fields__) - {"_path", "load_failed"}
    config_dir = tmp_path / "xdao-export"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    script = """
import importlib.abc, json, sys
from dataclasses import fields

attempted = []

class NoTkinter(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "tkinter" or fullname.startswith("tkinter."):
            attempted.append(fullname)
            raise ImportError("这个解释器没有 tkinter（测试模拟）")
        return None

sys.meta_path.insert(0, NoTkinter())
from xdao.settings import AppSettings

loaded = AppSettings.load()
print(json.dumps({
    "values": {f.name: getattr(loaded, f.name) for f in fields(loaded) if f.name not in ("_path", "load_failed")},
    "theme_imported": "xdao.theme" in sys.modules,
    "tkinter_attempted": attempted,
}))
"""
    env = {"APPDATA": str(tmp_path), "LOCALAPPDATA": str(tmp_path), "SYSTEMROOT": "C:\\Windows"}
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    outcome = json.loads(result.stdout.strip().splitlines()[-1])
    assert outcome["values"] == expected
    assert outcome["theme_imported"] is False
    assert outcome["tkinter_attempted"] == []
