"""离线验证自检各项状态、故障提示及报告兼容性。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from xdao import preflight
from xdao.browser_login import BrowserInfo
from xdao.settings import AppSettings


@pytest.fixture(autouse=True)
def _no_real_settings(monkeypatch) -> None:
    """隔离本机的浏览器、导出和缓存设置。"""
    monkeypatch.setattr(
        preflight,
        "_loaded_settings",
        lambda: SimpleNamespace(pdf_browser="", output_dir="", cache_dir=""),
    )


def _ok_browser() -> BrowserInfo:
    return BrowserInfo(name="Edge", path=Path("C:/假浏览器/msedge.exe"))


# ---------------------------------------------------------------- 结果对象


def test_check_line_shows_the_label_and_the_name() -> None:
    check = preflight.Check(name="配置目录", status="fail", detail="无法写入")
    assert check.line() == "[失败] 配置目录：无法写入"


def test_check_line_puts_the_advice_on_its_own_line() -> None:
    check = preflight.Check(name="浏览器", status="fail", detail="未找到", advice="请安装 Edge")
    assert check.line() == "[失败] 浏览器：未找到\n        建议：请安装 Edge"


def test_unknown_status_falls_back_to_the_raw_value() -> None:
    assert preflight.Check(name="x", status="weird", detail="").label == "weird"


def test_report_add_accepts_a_check_object_or_keywords() -> None:
    report = preflight.Report()
    report.add(preflight.Check(name="一", status="ok", detail="d"))
    report.add(name="二", status="warn", detail="d2")
    assert [c.name for c in report.checks] == ["一", "二"]


def test_report_add_without_anything_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        preflight.Report().add()


def test_report_summary_counts_failures_and_warnings() -> None:
    report = preflight.Report()
    report.add(name="a", status="fail", detail="")
    report.add(name="b", status="warn", detail="")
    report.add(name="c", status="ok", detail="")
    text = report.summary()
    assert "1 项失败" in text
    assert "1 项需注意" in text


def test_report_distinguishes_warnings_from_failures() -> None:
    report = preflight.Report()
    report.add(name="缓存目录", status="warn", detail="已使用备用目录")
    assert report.summary() == "自检通过，1 项需注意。"
    assert not report.failures


def test_report_summary_says_all_clear_when_everything_is_ok() -> None:
    report = preflight.Report()
    report.add(name="a", status="ok", detail="")
    assert report.summary() == "自检全部通过。"


def test_report_render_has_a_blank_line_before_the_summary() -> None:
    report = preflight.Report()
    report.add(name="a", status="ok", detail="d")
    assert report.render() == "[通过] a：d\n\n自检全部通过。"


@pytest.mark.parametrize("status, label", [("ok", "通过"), ("warn", "注意"), ("fail", "失败")])
def test_report_json_preserves_keys_and_status_codes(status, label) -> None:
    report = preflight.Report()
    report.add(name="配置目录", status=status, detail="权限检测", advice="检查目录权限")
    payload = json.loads(report.to_json())
    assert list(payload) == ["程序版本", "检查结果"]
    assert payload["程序版本"]
    assert payload["检查结果"] == [
        {"项目": "配置目录", "结论": label, "状态": status, "说明": "权限检测", "怎么办": "检查目录权限"}
    ]
    assert report.render().startswith(f"[{label}] 配置目录：")
    assert "\\u" not in report.to_json()


def test_environment_lines_include_version_python_platform_and_mode() -> None:
    text = "\n".join(preflight.environment_lines())
    assert "程序版本：" in text
    assert "Python：" in text
    assert "系统：" in text
    assert "打包运行：" in text


# ---------------------------------------------------------------- 单项检查


def test_running_mode_mentions_the_extra_flags_when_frozen(monkeypatch) -> None:
    monkeypatch.setattr(preflight.browser_flags, "is_frozen", lambda: True)
    monkeypatch.setattr(preflight.browser_flags, "launch_flags", lambda: ["--no-sandbox"])
    check = preflight._check_running_mode()
    assert check.status == "ok"
    assert "--no-sandbox" in check.detail


def test_running_mode_says_source_when_not_frozen(monkeypatch) -> None:
    monkeypatch.setattr(preflight.browser_flags, "is_frozen", lambda: False)
    check = preflight._check_running_mode()
    assert "源码运行" in check.detail


def test_config_dir_that_cannot_be_written_is_a_failure(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(preflight, "can_write_dir", lambda directory: False)
    check = preflight._check_config(tmp_path)
    assert check.status == "fail"
    assert check.advice, "写不进去时得告诉用户怎么办"


def test_config_dir_that_can_be_written_is_fine(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(preflight, "can_write_dir", lambda directory: True)
    check = preflight._check_config(tmp_path)
    assert check.status == "ok"
    assert str(tmp_path) in check.detail


def test_config_file_missing_is_first_run(tmp_path) -> None:
    check = preflight._check_config_file(tmp_path / "config.json")
    assert check.status == "ok"
    assert "首次运行" in check.detail


def test_config_file_counts_the_settings(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"proxy": "", "use_cache": True}), encoding="utf-8")
    check = preflight._check_config_file(path)
    assert check.status == "ok"
    assert "2 项设置" in check.detail


def test_config_file_with_broken_json_fails_with_advice(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{不是 json", encoding="utf-8")
    check = preflight._check_config_file(path)
    assert check.status == "fail"
    assert "不是有效的 JSON" in check.detail
    assert "备份" in check.advice and "重新登录" in check.advice
    assert path.read_text(encoding="utf-8") == "{不是 json"


def test_config_file_that_is_not_an_object_fails(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    check = preflight._check_config_file(path)
    assert check.status == "fail"
    assert "JSON 对象" in check.detail


def test_config_file_is_checked_before_it_is_parsed_as_json(tmp_path) -> None:
    """目录当成配置文件传进来时也要给结论，不能抛出来。"""
    check = preflight._check_config_file(tmp_path)
    assert check.status == "fail"


def test_export_dir_not_chosen_yet_is_ok() -> None:
    check = preflight._check_export_dir("")
    assert check.status == "ok"
    assert "文档" in check.detail and "自动创建" in check.detail


def test_export_dir_that_cannot_be_written_is_a_failure(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(preflight, "can_write_dir", lambda directory: False)
    check = preflight._check_export_dir(str(tmp_path))
    assert check.status == "fail"
    assert check.advice


def test_cache_check_lists_the_candidates(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(preflight, "can_write_dir", lambda directory: True)
    check = preflight._check_cache_dir(str(tmp_path))
    assert check.status == "ok"
    assert "候选" in check.detail


def test_cache_check_is_a_failure_when_nothing_is_writable(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(preflight, "can_write_dir", lambda directory: False)
    check = preflight._check_cache_dir(str(tmp_path))
    assert check.status == "fail"
    assert "均不可写" in check.detail
    assert check.advice


def test_cache_fallback_explains_the_two_paths_without_repeating_the_note(tmp_path, monkeypatch) -> None:
    primary, fallback = tmp_path / "primary", tmp_path / "fallback"
    monkeypatch.setattr(preflight.cache, "cache_dir_candidates", lambda preferred: [primary, fallback])
    monkeypatch.setattr(preflight.cache, "resolve_cache_dir", lambda preferred: (fallback, "旧提示"))
    monkeypatch.setattr(preflight, "can_write_dir", lambda path: path == fallback)
    check = preflight._check_cache_dir(str(primary))
    assert check.status == "warn"
    assert check.line().startswith("[注意] 缓存目录：")
    assert str(primary) in check.detail and str(fallback) in check.detail
    assert "旧提示" not in check.detail and "2 个候选目录中有 1 个可写" in check.detail


def test_cache_check_survives_a_broken_candidate_list(tmp_path, monkeypatch) -> None:
    def boom(preferred=None):
        raise FileNotFoundError("No usable temporary directory found in [...]")

    monkeypatch.setattr(preflight.cache, "cache_dir_candidates", boom)
    check = preflight._check_cache_dir(str(tmp_path))
    assert check.status == "fail"
    assert "FileNotFoundError" in check.detail


def test_browser_check_reports_what_it_found(monkeypatch) -> None:
    monkeypatch.setattr(preflight, "find_browser", lambda explicit, env: _ok_browser())
    check = preflight._check_browser("")
    assert check.status == "ok"
    assert "自动找到" in check.detail


def test_browser_check_marks_a_manual_path(monkeypatch) -> None:
    monkeypatch.setattr(preflight, "find_browser", lambda explicit, env: _ok_browser())
    check = preflight._check_browser(str(_ok_browser().path))
    assert "手动指定" in check.detail


def test_browser_check_reports_auto_detection_after_an_invalid_manual_path(monkeypatch) -> None:
    monkeypatch.setattr(preflight, "find_browser", lambda explicit, env: _ok_browser())
    check = preflight._check_browser("C:/失效路径/browser.exe")
    assert check.status == "ok"
    assert "指定路径不可用，自动找到 Edge" in check.detail
    assert str(_ok_browser().path) in check.detail
    assert "手动指定" not in check.detail


def test_browser_check_explains_what_still_works_without_one(monkeypatch) -> None:
    monkeypatch.setattr(preflight, "find_browser", lambda explicit, env: None)
    check = preflight._check_browser("")
    assert check.status == "fail"
    assert "PDF" in check.advice
    assert "EPUB" in check.advice, "要说明哪些格式不受影响"


def test_browser_check_survives_a_lookup_that_raises(monkeypatch) -> None:
    def boom(explicit, env):
        raise OSError("盘符不存在")

    monkeypatch.setattr(preflight, "find_browser", boom)
    check = preflight._check_browser("")
    assert check.status == "fail"
    assert "OSError" in check.detail


def test_exporter_check_lists_every_format() -> None:
    check = preflight._check_exporters()
    assert check.status == "ok"
    for name in ("html", "pdf", "txt", "markdown", "epub"):
        assert name in check.detail


# ---------------------------------------------------------------- 整轮


def test_run_local_checks_uses_the_given_paths_without_loading_settings(
    tmp_path, monkeypatch
) -> None:
    """显式给了路径就不该去读用户配置（``AppSettings.load`` 会碰真实配置）。"""

    def boom():
        raise AssertionError("不该读配置")

    monkeypatch.setattr(preflight.settings_mod.AppSettings, "load", staticmethod(boom))
    monkeypatch.setattr(preflight, "find_browser", lambda explicit, env: _ok_browser())
    monkeypatch.setattr(preflight, "can_write_dir", lambda directory: True)

    report = preflight.run_local_checks(
        config_path=tmp_path / "config.json",
        output_dir=str(tmp_path / "out"),
        cache_dir=str(tmp_path / "cache"),
        browser_path="",
    )
    names = [c.name for c in report.checks]
    assert names == [
        "运行方式",
        "配置目录",
        "配置文件",
        "导出目录",
        "缓存目录",
        "浏览器",
        "导出格式",
    ]
    assert not report.failures


@pytest.mark.parametrize("case", ["default", "saved", "custom", "blocked"])
def test_local_cache_check_uses_the_export_destination(case, tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(preflight, "find_browser", lambda *args: _ok_browser())
    config = tmp_path / "config.json"
    settings = AppSettings(
        _path=config,
        output_dir=None if case == "default" else str(tmp_path / "导出"),
        cache_dir=f"  {tmp_path / '指定缓存'}  " if case == "custom" else "",
    )
    monkeypatch.setattr(preflight, "_loaded_settings", lambda: settings)
    output = Path(settings.output_dir or Path.home() / "Documents" / "X岛备份")
    output.mkdir(parents=True)
    preferred = settings.resolved_cache_dir(output)
    if case == "blocked":
        preferred.write_text("占用路径", encoding="utf-8")

    report = preflight.run_local_checks(config_path=config)
    check = next(item for item in report.checks if item.name == "缓存目录")
    actual, _ = preflight.cache.resolve_cache_dir(preferred)
    assert str(actual) in check.detail and str(preferred) in check.detail
    assert check.status == ("warn" if case == "blocked" else "ok")
    if case == "blocked":
        assert actual != preferred and preferred.read_text(encoding="utf-8") == "占用路径"
    assert not config.exists()


def test_cache_check_does_not_create_first_run_export_folder(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    output = tmp_path / "Documents" / "X岛备份"
    check = preflight._check_cache_dir("")
    assert check.status == "ok"
    assert str(output / ".cache") in check.detail and "未测试写入" in check.detail
    assert not output.exists()


def test_run_local_checks_reports_a_broken_config_file_without_raising(
    tmp_path, monkeypatch
) -> None:
    # 限定浏览器候选，确保失败项只包含配置文件。
    monkeypatch.setattr(preflight, "find_browser", lambda explicit, env: _ok_browser())
    path = tmp_path / "config.json"
    path.write_text("{坏的", encoding="utf-8")
    report = preflight.run_local_checks(
        config_path=path,
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path / "cache"),
        browser_path="",
    )
    assert [c.name for c in report.failures] == ["配置文件"]


@pytest.mark.parametrize("title, expected", [("示例串", "示例串"), (None, "无标题")])
def test_run_network_checks_reports_a_reachable_interface(monkeypatch, title, expected) -> None:
    class FakeClient:
        def update_cdn_path(self):
            return "https://image.example/"

        def fetch_thread_page(self, thread_id, page):
            return {"success": True, "title": title}

    monkeypatch.setattr("xdao.client.XdaoClient", FakeClient)
    checks = preflight.run_network_checks()
    assert [c.name for c in checks] == ["联网·接口连接", "联网·取串接口"]
    assert all(c.status == "ok" for c in checks)
    assert "image.example" in checks[0].detail
    assert f"标题：{expected}" in checks[1].detail


def test_run_network_checks_stops_at_the_interface_when_it_is_unreachable(monkeypatch) -> None:
    from xdao.client import XdaoError

    class FakeClient:
        def update_cdn_path(self):
            raise XdaoError("连接超时")

    monkeypatch.setattr("xdao.client.XdaoClient", FakeClient)
    checks = preflight.run_network_checks()
    assert len(checks) == 1, "连不上接口就别再去取串了"
    assert checks[0].status == "fail"
    assert "连接超时" in checks[0].detail
    assert "环境变量" in checks[0].advice


@pytest.mark.parametrize("error, expected", [("该串不存在", "该串不存在"), (None, "未提供错误说明")])
def test_run_network_checks_reports_an_api_level_error(monkeypatch, error, expected) -> None:
    class FakeClient:
        def update_cdn_path(self):
            return "https://image.example/"

        def fetch_thread_page(self, thread_id, page):
            return {"success": False, "error": error}

    monkeypatch.setattr("xdao.client.XdaoClient", FakeClient)
    checks = preflight.run_network_checks()
    assert checks[1].status == "fail"
    assert expected in checks[1].detail


def test_run_network_checks_reports_a_fetch_that_raises(monkeypatch) -> None:
    from xdao.client import XdaoError

    class FakeClient:
        def update_cdn_path(self):
            return "https://image.example/"

        def fetch_thread_page(self, thread_id, page):
            raise XdaoError("网络断了")

    monkeypatch.setattr("xdao.client.XdaoClient", FakeClient)
    checks = preflight.run_network_checks()
    assert checks[1].status == "fail"
    assert "网络断了" in checks[1].detail


# ------------------------------------ 浏览器启动和响应测试


def _browser_check(name: str, *, ok: bool, **kwargs):
    """造一条 :class:`xdao.browser_check.BrowserCheck` 结论。"""
    from xdao.browser_check import BrowserCheck

    kwargs.setdefault("path", f"C:/假/{name}.exe")
    kwargs.setdefault("detail", "")
    return BrowserCheck(name=name, ok=ok, **kwargs)


def test_browser_start_checks_tell_the_exit_code_and_what_still_works(monkeypatch) -> None:
    """起不来时要说清是哪个、退出码多少、还能怎么办。"""
    from xdao import browser_check

    monkeypatch.setattr(
        browser_check,
        "check_all",
        lambda explicit="", **kwargs: browser_check.BrowserReport(
            [
                _browser_check(
                    "Edge",
                    ok=False,
                    detail="浏览器启动后立即退出（退出码 21）。",
                    exit_code=21,
                )
            ]
        ),
    )
    report = preflight.browser_start_checks()
    assert [check.status for check in report.checks] == ["fail", "fail"]
    assert "Edge" in report.checks[0].name
    assert "退出码 21" in report.checks[0].detail
    assert "浏览器登录" in report.checks[0].advice
    assert "饼干" in report.checks[0].advice, "得告诉用户还有「粘贴饼干」这条退路"


def test_browser_start_checks_say_which_one_to_use_instead(monkeypatch) -> None:
    """备用浏览器通过时，保留首项失败并注明可用浏览器。"""
    from xdao import browser_check

    monkeypatch.setattr(
        browser_check,
        "check_all",
        lambda explicit="", **kwargs: browser_check.BrowserReport(
            [
                _browser_check("Edge", ok=False, detail="浏览器启动后立即退出（退出码 21）。"),
                _browser_check("Chrome", ok=True, detail="Chrome/141.0", port=9222, seconds=0.7),
            ]
        ),
    )
    report = preflight.browser_start_checks()
    assert [check.status for check in report.checks] == ["fail", "ok", "ok"]
    assert "已通过启动和响应测试" in report.checks[2].detail
    assert "未验证登录状态" in report.checks[2].detail
    assert report.checks[1].line().startswith("[通过] 浏览器启动·Chrome：启动成功")
    assert "调试端口 9222 响应正常" in report.checks[1].detail
    assert "[失败]" not in report.checks[0].detail
    assert "Chrome" in report.checks[2].detail
    assert report.failures and "Edge" in report.failures[0].name


def test_browser_start_checks_survive_having_no_browser(monkeypatch) -> None:
    from xdao import browser_check

    monkeypatch.setattr(
        browser_check,
        "check_all",
        lambda explicit="", **kwargs: browser_check.BrowserReport(
            [
                browser_check.BrowserCheck(
                    name="浏览器", path="", ok=False, found=False, detail="没找到 Edge、Chrome。"
                )
            ]
        ),
    )
    report = preflight.browser_start_checks()
    assert [check.status for check in report.checks] == ["fail", "fail"]
    assert "安装 Edge" in report.checks[0].advice


def test_the_default_browser_check_only_looks_for_the_file(monkeypatch) -> None:
    """默认自检不许启动浏览器进程 —— 那一条是「只读」的。"""
    monkeypatch.setattr(preflight, "find_browser", lambda explicit, env: _ok_browser())
    check = preflight._check_browser("")
    assert check.status == "ok"
    assert "仅检查路径，未测试启动" in check.detail
    assert "退出码" not in check.detail
