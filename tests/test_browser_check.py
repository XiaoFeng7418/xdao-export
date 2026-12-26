"""使用模拟浏览器验证启动测试及报告格式。

Windows 使用 CMD 脚本，POSIX 使用可执行的 Python 脚本。两者都写入测试目录的
端口文件，模拟成功、提前退出和无响应。版本服务只监听本机环回地址。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from xdao import browser_check
from xdao.browser_check import BrowserCheck
from xdao.browser_login import BrowserInfo, LoginBrowser

#: 假浏览器：把 DevToolsActivePort 写进 ``--user-data-dir`` 指的那个目录。
#: 多出来的两个参数是给它的剧本：模式（dies / deaf / live）和要写进去的端口。
_FAKE_CODE = (
    "import pathlib,sys,time; "
    "mode=sys.argv[1]; port=sys.argv[2]; "
    "profile=[a.split('=',1)[1] for a in sys.argv if a.startswith('--user-data-dir=')][0]; "
    "p=pathlib.Path(profile); p.mkdir(parents=True, exist_ok=True); "
    "(p/'DevToolsActivePort').write_text(port+chr(10)+'/devtools/browser/fake'+chr(10)); "
    "sys.exit(21) if mode=='dies' else time.sleep(30)"
)


class _VersionHandler(BaseHTTPRequestHandler):
    """只认 ``/json/version`` 的假调试服务。"""

    def do_GET(self) -> None:  # noqa: N802 —— BaseHTTPRequestHandler 的命名
        if self.path != "/json/version":
            self.send_error(404)
            return
        body = json.dumps({"Browser": "FakeBrowser/1.0"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return None  # 别往 stderr 里刷访问日志


def _fake_browser(work: Path, mode: str, port: str = "1") -> BrowserInfo:
    """生成带有指定端口和行为的脚本。POSIX 使用文件名传参，Windows 使用命令行传参。"""
    work.mkdir(parents=True, exist_ok=True)  # 调用方常给一个还没建的子目录
    if os.name == "nt":
        # 行尾自己写 \r\n：write_text 会把 \n 翻成 \r\n，cmd 只认前者。
        wrapper = work / "fake_browser.cmd"
        wrapper.write_bytes(
            f'@echo off\r\n"{sys.executable}" -c "{_FAKE_CODE}" {mode} {port} %*\r\n'.encode(
                "utf-8"
            )
        )
        return BrowserInfo(name="假浏览器", path=str(wrapper))
    # POSIX：带 shebang 的 Python 脚本 + 执行位（Popen 直接执行它）
    # 直接写解释器路径而不是 /usr/bin/env：不挑到别的 Python 版本。
    wrapper = work / f"fake_browser-{mode}-{port}"
    wrapper.write_text(
        f'#!{sys.executable}\n'
        "import os, sys\n"
        "tail = os.path.basename(sys.argv[0]).split('-', 1)[1]\n"
        'sys.argv[1:1] = tail.split("-", 1)\n'
        + _FAKE_CODE.replace("; ", "\n")
        + "\n",
        encoding="utf-8",
    )
    # POSIX 上直接执行脚本需要执行位。
    wrapper.chmod(0o755)
    return BrowserInfo(name="假浏览器", path=str(wrapper))


def test_a_browser_that_writes_the_port_then_answers_is_a_pass(artifacts_dir: Path) -> None:
    """读取到端口后需收到有效的版本信息。"""
    server = HTTPServer(("127.0.0.1", 0), _VersionHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        info = _fake_browser(artifacts_dir, "live", str(port))
        result = browser_check.check_one(info, timeout=6.0, root=artifacts_dir)
    finally:
        server.shutdown()
        server.server_close()
    assert result.ok is True
    assert result.port == port
    assert "FakeBrowser/1.0" in result.detail


def test_a_browser_that_dies_after_writing_the_port_is_not_a_pass(
    artifacts_dir: Path,
) -> None:
    """写入端口后立即退出的浏览器应判定为失败。"""
    info = _fake_browser(artifacts_dir, "dies")
    result = browser_check.check_one(info, timeout=6.0, root=artifacts_dir)
    assert result.ok is False
    assert result.exit_code == 21 or "未返回有效的浏览器版本信息" in result.detail


def test_a_port_nobody_answers_on_is_not_a_pass(artifacts_dir: Path) -> None:
    """进程存活但调试端口无响应时判定为失败。"""
    info = _fake_browser(artifacts_dir, "deaf")
    result = browser_check.check_one(info, timeout=6.0, root=artifacts_dir)
    assert result.ok is False
    assert "未返回有效的浏览器版本信息" in result.detail
    assert result.port == 1


def test_the_probe_stays_on_the_one_browser_it_was_given(artifacts_dir: Path) -> None:
    """禁止切换浏览器或资料目录，避免其他进程的调试端口干扰结果。"""
    profile = artifacts_dir / "only-this-one"
    browser = LoginBrowser(
        BrowserInfo(name="假浏览器", path=str(artifacts_dir / "不存在.exe")), profile, ""
    )
    browser.fallback_profiles = False
    with pytest.raises(Exception):  # noqa: B017,PT011 —— 起不来是预期的
        browser.start()
    browser.stop()
    assert browser.info.name == "假浏览器"  # 没被换掉
    assert browser._profile == profile  # 没换备用目录
    assert browser.browser_note == ""  # 没「改用」别的浏览器


def test_the_login_path_still_falls_back_when_the_probe_does_not(
    artifacts_dir: Path,
) -> None:
    """登录流程默认允许使用备用资料目录。"""
    plain = LoginBrowser(
        BrowserInfo(name="假浏览器", path=str(artifacts_dir / "不存在.exe")),
        artifacts_dir / "profile",
        "",
    )
    assert plain.fallback_profiles is True


def test_check_all_keeps_going_past_the_first_failure(
    artifacts_dir: Path, monkeypatch
) -> None:
    """首次测试无响应时应继续测试下一个候选浏览器。"""
    server = HTTPServer(("127.0.0.1", 0), _VersionHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        dead = _fake_browser(artifacts_dir / "dead", "deaf", "1")
        live = _fake_browser(artifacts_dir / "live", "live", str(port))
        monkeypatch.setattr(browser_check, "find_browser", lambda explicit, env: dead)
        monkeypatch.setattr(browser_check, "browser_candidates", lambda head: [live])
        report = browser_check.check_all(timeout=6.0)
    finally:
        server.shutdown()
        server.server_close()
    assert [check.name for check in report.checks] == ["假浏览器", "假浏览器"]
    assert report.checks[0].ok is False
    assert report.checks[1].port == port
    assert report.ok is True
    assert report.first_ok() is not None
    assert "FakeBrowser/1.0" in report.first_ok().detail


def test_check_all_stops_as_soon_as_one_works(monkeypatch) -> None:
    """首次通过后停止测试，避免启动其他浏览器。"""
    first = BrowserInfo(name="第一个", path="C:/假/one.exe")
    second = BrowserInfo(name="第二个", path="C:/假/two.exe")
    seen: list[str] = []

    def fake_check_one(info, timeout):
        seen.append(info.name)
        return BrowserCheck(name=info.name, path=str(info.path), ok=True, detail="Fake/1.0")

    monkeypatch.setattr(browser_check, "find_browser", lambda explicit, env: first)
    monkeypatch.setattr(browser_check, "browser_candidates", lambda head: [second])
    monkeypatch.setattr(browser_check, "check_one", fake_check_one)
    report = browser_check.check_all(timeout=1.0)
    assert seen == ["第一个"]
    assert report.ok is True


def test_check_all_reports_when_there_is_no_browser_at_all(monkeypatch) -> None:
    monkeypatch.setattr(browser_check, "find_browser", lambda explicit, env: None)
    report = browser_check.check_all()
    assert report.ok is False
    assert report.checks[0].found is False
    text = report.render()
    assert text.startswith("[失败] 浏览器：未找到")
    assert "安装 Edge" in text and "PDF 浏览器" in text
    assert "调试端口" not in text


def test_browser_report_explains_fallback_and_preserves_json() -> None:
    first = BrowserCheck("甲", "test/a.exe", False, "启动后退出（退出码 21）。", exit_code=21)
    second = BrowserCheck("乙", "test/b.exe", True, "Fake/1.0", port=9222, seconds=0.65)
    report = browser_check.BrowserReport([first, second])
    text = report.render()
    assert "[失败] 甲：启动后退出（退出码 21）" in text
    assert "[通过] 乙：启动成功（Fake/1.0），调试端口 9222 响应正常" in text
    assert "未验证登录状态" in text
    assert "[注意] 甲" in text and "指定 乙 的路径" in text
    payload = json.loads(report.to_json())
    assert payload == {
        "ok": True,
        "usable": "乙",
        "checks": [
            {"name": "甲", "path": "test/a.exe", "ok": False, "detail": first.detail, "port": 0,
             "seconds": 0.0, "exit_code": 21, "found": True},
            {"name": "乙", "path": "test/b.exe", "ok": True, "detail": "Fake/1.0", "port": 9222,
             "seconds": 0.65, "exit_code": None, "found": True},
        ],
    }


def test_browser_report_does_not_guess_the_cause_of_a_startup_failure() -> None:
    check = BrowserCheck("测试浏览器", "test/browser.exe", False, "进程退出（退出码 21）。", exit_code=21)
    report = browser_check.BrowserReport([check])
    text = report.render()
    assert "[失败] 测试浏览器" in text and "退出码 21" in text
    assert "本地调试端口" in text and "直接粘贴饼干登录" in text
    assert "关闭防护" not in text and "安全软件" not in text
    payload = json.loads(report.to_json())
    assert payload["ok"] is False and payload["usable"] == ""
