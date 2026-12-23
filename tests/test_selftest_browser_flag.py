"""使用模拟的浏览器和本机检查结果，验证自检开关、输出格式及退出码。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import main as main_module
from xdao import preflight


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """隔离用户设置、目录和网络检查。"""
    settings = SimpleNamespace(
        output_dir=str(tmp_path / "导出"),
        cache_dir=str(tmp_path / "缓存"),
        pdf_browser="",
    )
    monkeypatch.setattr(preflight, "_loaded_settings", lambda: settings)
    monkeypatch.setattr(
        main_module,
        "check_update",
        lambda json_output=False: pytest.fail("自检不该去查更新"),
    )
    # 隔离整份报告，避免测试结果受到本机目录权限影响。
    monkeypatch.setattr(preflight, "run_local_checks", lambda **kwargs: preflight.Report())
    monkeypatch.setattr(preflight, "run_network_checks", lambda: [])


def _fake_find(monkeypatch: pytest.MonkeyPatch, path: Path, name: str = "假浏览器") -> None:
    """限制浏览器候选列表，防止调用本机安装的浏览器。"""
    from xdao import browser_check
    from xdao.browser_login import BrowserInfo

    monkeypatch.setattr(browser_check, "browser_candidates", lambda head: [head])

    monkeypatch.setattr(
        browser_check,
        "find_browser",
        lambda explicit, env: BrowserInfo(name=name, path=str(path)),
    )


def _run(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    """返回主程序的退出码，输出由 capsys 捕获。"""
    monkeypatch.setattr(main_module.sys, "argv", ["main.py", *argv])
    return main_module.main()


def test_deep_selftest_fails_and_says_why_when_the_browser_cannot_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _isolate(monkeypatch, tmp_path)
    from xdao import browser_check

    _fake_find(monkeypatch, tmp_path / "不存在.exe")
    monkeypatch.setattr(
        browser_check,
        "check_one",
        lambda info, timeout: browser_check.BrowserCheck(
            name=info.name,
            path=str(info.path),
            ok=False,
            detail="浏览器启动后立即退出（退出码 21）。",
            exit_code=21,
        ),
    )
    code = _run(monkeypatch, ["--selftest", "--offline", "--check-browser"])
    out = capsys.readouterr().out
    assert code == 1
    assert "[失败] 浏览器启动·假浏览器：浏览器启动后立即退出（退出码 21）" in out
    assert "[失败] 浏览器启动：" in out
    assert "用浏览器登录" in out
    assert "直接粘贴饼干登录" in out


def test_deep_selftest_passes_exit_zero_when_a_browser_really_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """全部检查通过时退出码为 0。"""
    _isolate(monkeypatch, tmp_path)
    from xdao import browser_check

    _fake_find(monkeypatch, tmp_path / "存在.exe")
    monkeypatch.setattr(
        browser_check,
        "check_one",
        lambda info, timeout: browser_check.BrowserCheck(
            name=info.name, path=str(info.path), ok=True, detail="Fake/1.0", port=9222, seconds=0.5
        ),
    )
    code = _run(monkeypatch, ["--selftest", "--offline", "--check-browser"])
    out = capsys.readouterr().out
    assert code == 0
    assert "[通过] 浏览器启动·假浏览器：启动成功" in out
    assert "未验证登录状态" in out
    assert "Fake/1.0" in out


def test_plain_selftest_does_not_start_any_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """不加 ``--check-browser`` 时自检仍然是「只读」的：不许启动浏览器进程。"""
    _isolate(monkeypatch, tmp_path)
    from xdao import browser_check

    def boom(*args, **kwargs):
        raise AssertionError("默认自检不许启动浏览器")

    _fake_find(monkeypatch, tmp_path / "存在.exe")
    monkeypatch.setattr(browser_check, "check_one", boom)
    monkeypatch.setattr(browser_check, "check_all", boom)
    code = _run(monkeypatch, ["--selftest", "--offline"])
    out = capsys.readouterr().out
    assert code == 0
    assert "浏览器启动" not in out


def test_the_deep_selftest_json_carries_the_new_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """综合自检的 JSON 也包含每台浏览器及整体启动结果。"""
    _isolate(monkeypatch, tmp_path)
    from xdao import browser_check

    _fake_find(monkeypatch, tmp_path / "存在.exe")
    monkeypatch.setattr(
        browser_check,
        "check_one",
        lambda info, timeout: browser_check.BrowserCheck(
            name=info.name, path=str(info.path), ok=True, detail="Fake/1.0", port=9222, seconds=0.5
        ),
    )
    code = _run(monkeypatch, ["--selftest-json", "--offline", "--check-browser"])
    out = capsys.readouterr().out
    payload = json.loads(out)
    names = [item["项目"] for item in payload["检查结果"]]
    assert names == ["浏览器启动·假浏览器", "浏览器启动"]
    for item in payload["检查结果"]:
        assert item["状态"] == "ok" and item["结论"] == "通过"
        assert "[通过]" not in item["说明"]
    assert code == 0


def test_cli_keeps_distinct_exit_codes_for_partial_browser_success(monkeypatch, tmp_path, capsys):
    """独立测试只需一个浏览器通过，综合自检仍报告每个失败项。"""
    from xdao import browser_check
    from xdao.settings import AppSettings

    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(AppSettings, "load", staticmethod(lambda: SimpleNamespace(pdf_browser="")))
    simulated = browser_check.BrowserReport([
        browser_check.BrowserCheck("甲", "example/a.exe", False, "进程退出（退出码 21）。", exit_code=21),
        browser_check.BrowserCheck("乙", "example/b.exe", True, "Fake/1.0", port=9222),
    ])
    monkeypatch.setattr(browser_check, "check_all", lambda *args, **kwargs: simulated)

    assert _run(monkeypatch, ["--check-browser-json"]) == 0
    standalone = json.loads(capsys.readouterr().out)
    assert standalone["ok"] is True and standalone["usable"] == "乙"
    assert standalone["checks"][0]["exit_code"] == 21

    assert _run(monkeypatch, ["--selftest-json", "--offline", "--check-browser"]) == 1
    combined = json.loads(capsys.readouterr().out)["检查结果"]
    assert [(row["状态"], row["结论"]) for row in combined] == [
        ("fail", "失败"), ("ok", "通过"), ("ok", "通过"),
    ]
    assert "退出码 21" in combined[0]["说明"] and "乙" in combined[-1]["说明"]
