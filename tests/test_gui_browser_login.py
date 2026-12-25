"""浏览器登录对话框的测试。

使用真实的 ``LoginBrowser``，模拟浏览器进程和 CDP 会话，覆盖端口文件的读取、
新旧判断与进程清理。界面测试使用临时配置，无 Tk 显示环境时跳过。
"""

from __future__ import annotations

import ast
import json
import queue
import re
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path

import pytest

from xdao import browser_login, gui
from xdao.client import XdaoClient
from xdao.gui import verify_userhash_live as real_verify_userhash_live
from xdao.settings import AppSettings

from . import conftest

# 测试端口和 userhash 仅用于模拟数据。
FAKE_PORT = 32123
FAKE_WS_PATH = "/devtools/browser/fake-tab"
FAKE_USERHASH = "f0e1d2c3b4a5"
PASTED_COOKIE = f"uid=9527; userhash={FAKE_USERHASH}; sessionid=deadbeef"


# ---------- 浏览器进程与 CDP 会话替身 ----------


class _FakeProcess:
    """模拟浏览器启动时向资料目录写入调试端口的行为。"""

    def __init__(self, args, *, exit_immediately: bool = False, **kwargs) -> None:
        self.args = [str(item) for item in args]
        self.popen_kwargs = kwargs
        self.returncode: int | None = 1 if exit_immediately else None
        self.terminated = False
        self.killed = False
        self.profile: Path | None = None
        # 对话框根据进程 ID 查询资料目录。缺少 pid 会导致测试跳过这一步。
        self.pid = 4242
        if not exit_immediately:
            self._write_devtools_port()

    def _write_devtools_port(self) -> None:
        for item in self.args:
            if not item.startswith("--user-data-dir="):
                continue
            self.profile = Path(item.split("=", 1)[1])
            self.profile.mkdir(parents=True, exist_ok=True)
            (self.profile / "DevToolsActivePort").write_text(
                f"{FAKE_PORT}\n{FAKE_WS_PATH}\n", encoding="utf-8"
            )
            return

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def exit(self, code: int = 1) -> None:
        """模拟用户关闭浏览器窗口。"""
        self.returncode = code


class _FakeSubprocess:
    """仅替换 ``browser_login`` 所用的进程接口，保留全局 subprocess。"""

    DEVNULL = subprocess.DEVNULL
    TimeoutExpired = subprocess.TimeoutExpired

    def __init__(self, *, exit_immediately: bool = False, popen_release=None) -> None:
        self.processes: list[_FakeProcess] = []
        self.taskkills: list[list[str]] = []
        self.popen_entered = threading.Event()
        self._exit_immediately = exit_immediately
        self._popen_release = popen_release

    def Popen(self, args, **kwargs):  # noqa: N802 - 匹配 subprocess.Popen
        # 在创建进程前暂停，确保取消发生在 process 仍为 None 时，覆盖启动后的清理逻辑。
        self.popen_entered.set()
        if self._popen_release is not None:
            self._popen_release.wait(timeout=30.0)
        process = _FakeProcess(args, exit_immediately=self._exit_immediately, **kwargs)
        self.processes.append(process)
        return process

    def run(self, args, **kwargs):  # noqa: N802 - 模拟 taskkill 清理进程树
        self.taskkills.append([str(item) for item in args])
        return subprocess.CompletedProcess(args, 0)


class _FakeSession:
    """模拟 CDP 会话，按测试设置返回页面状态和 Cookie。

    支持上下文管理协议。对话框创建的会话按 ``ws://`` 端点识别。
    """

    instances: list["_FakeSession"] = []

    def __init__(
        self,
        ws_url: str,
        timeout: float = 15.0,
        site_urls=None,
        http_json=None,
        failure_hint=None,
        browser_level: bool = False,
    ) -> None:
        self.ws_url = ws_url
        self.timeout = timeout
        # 记录会话是否连接浏览器级端点。
        self.browser_level = bool(browser_level)
        # 保留站点范围和标签页查询回调。
        self.site_urls = list(site_urls or [])
        self.http_json = http_json
        # 调试接口重试时可通过此回调检查浏览器是否退出。
        self.failure_hint = failure_hint
        self.connected = False
        self.closed = False
        self.cookies: list[dict] = []
        self.evaluate_value = ""
        self.evaluate_calls: list[str] = []
        self.calls: list[tuple[str, dict]] = []
        self.current_url_value = ""
        self.read_error: Exception | None = None
        # 分开记录导航和页面状态，以便断言轮询是否改变当前页面。
        self.pages: dict[str, dict] = {}
        self.navigations: list[str] = []
        self.cookie_reads: list[list[str] | None] = []
        self.export_text = ""
        # 未按地址筛选的结果默认留空，与按地址查询的结果独立。
        self.all_cookies: list[dict] = []
        self.read_all_error: Exception | None = None
        # 单独模拟 Storage.getCookies 的结果，默认不含分区 Cookie。
        self.storage_cookies: list[dict] = []
        # 按浏览器上下文 ID 保存额外的 Cookie 列表。
        self.context_cookies: dict[str, list[dict]] = {}
        # 默认保持当前标签页，测试可设置 retarget_error 模拟断连。
        self.retarget_error: Exception | None = None
        self.retargets = 0
        _FakeSession.instances.append(self)

    def __enter__(self) -> "_FakeSession":
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        self.close()
        return False

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.closed = True

    def retarget(self) -> bool:
        # 记录重新选择标签页的次数，以便检查重试行为。
        self.retargets += 1
        if self.retarget_error is not None:
            raise self.retarget_error
        return False

    def call(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        self.calls.append((method, params or {}))
        if method == "Page.navigate":
            # 导航后，页面状态查询应使用新地址。
            self.current_url_value = str((params or {}).get("url") or "")
            self.navigations.append(self.current_url_value)
        return {}

    def current_url(self) -> str:
        return self.current_url_value

    def read_cookies(self, urls: list[str] | None = None) -> list[dict]:
        self.cookie_reads.append(list(urls) if urls else None)
        if self.read_error is not None:
            raise self.read_error
        return list(self.cookies)

    def read_all_cookies(self) -> list[dict]:
        if self.read_all_error is not None:
            raise self.read_all_error
        return list(self.all_cookies)

    def read_storage_cookies(self, browser_context_id: str = "") -> list[dict]:
        # 指定上下文 ID 时返回对应上下文的模拟数据。
        if browser_context_id:
            return [dict(item) for item in self.context_cookies.get(browser_context_id, [])]
        return list(self.storage_cookies)

    def browser_context_ids(self) -> list[str]:
        # 额外的浏览器上下文由测试设置，默认没有。
        return list(self.context_cookies)

    def list_page_targets(self) -> list[dict]:
        # 页面诊断默认只列出当前标签页。
        return [{"url": self.current_url_value, "type": "page"}]

    def evaluate(self, expression: str, await_promise: bool = False) -> str:
        self.evaluate_calls.append(expression)
        # 页面状态脚本按当前地址查询，其他脚本使用默认值或 evaluate_value。
        if expression == browser_login.build_find_apply_script():
            page = self.pages.get(
                self.current_url_value, {"url": self.current_url_value, "kind": "other"}
            )
            return json.dumps(page)
        if expression == "document.readyState":
            return "complete"
        if expression == "location.href":
            return self.current_url_value
        if expression.startswith("document.body"):
            return self.export_text
        return self.evaluate_value


# ---------- 夹具 ----------


def _make_root(timeout: float = 5.0) -> tk.Tk:
    root = conftest.make_root(timeout)
    # 将窗口移出可见区域，避免测试干扰桌面。
    root.geometry("+3000+3000")
    root.update()
    return root


@pytest.fixture(scope="module")
def root_window():
    root = _make_root()
    root.title("browser-login-test")
    try:
        yield root
    finally:
        try:
            root.destroy()
        except tk.TclError:  # pragma: no cover - 测试已关闭窗口
            pass


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    """将配置读写限制在测试目录中，保护用户的 config.json。"""
    monkeypatch.setattr(AppSettings, "load", classmethod(lambda cls: cls()))
    monkeypatch.setattr(AppSettings, "save", lambda self: None)


@pytest.fixture(autouse=True)
def fast_browser_polling(monkeypatch):
    """缩短对话框的轮询周期和页面等待时间。"""
    monkeypatch.setattr(gui, "BROWSER_POLL_SECONDS", 0.05)
    monkeypatch.setattr(gui, "BROWSER_LEAF_SECONDS", 0.15)
    monkeypatch.setattr(gui, "BROWSER_UI_POLL_MS", 20)
    # 同步缩短站点跳转和 Cookie 更新的等待时间。
    monkeypatch.setattr(browser_login, "NAVIGATE_POLL", 0.01)
    monkeypatch.setattr(browser_login, "JUMP_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(browser_login, "COOKIE_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(browser_login, "COOKIE_WAIT_POLL", 0.01)


@pytest.fixture(autouse=True)
def clean_fake_sessions():
    _FakeSession.instances.clear()
    yield
    _FakeSession.instances.clear()


@pytest.fixture(autouse=True)
def no_real_live_windows_for_dialog(monkeypatch):
    """隔离本机浏览器，防止残留的端口文件使对话框连接已有窗口。

    窗口发现用例可覆盖默认返回值。
    """
    monkeypatch.setattr(browser_login, "live_browser_dirs", lambda profile: [])
    # 跳过启动和清理模拟进程时的端口探测。
    monkeypatch.setattr(browser_login, "wait_for_attachable_window", lambda profile, *, expect: [])
    monkeypatch.setattr(browser_login, "_profile_in_use", lambda profile: False)
    # 进程查询直接导入 subprocess，须单独隔离以免启动 PowerShell。
    monkeypatch.setattr(browser_login, "program_profile_dirs", lambda profile: [])
    # 避免轮询时访问本机调试端口或枚举进程，影响超时断言。
    monkeypatch.setattr(browser_login, "stale_window_dirs", lambda profile: [])
    monkeypatch.setattr(browser_login, "profile_process_pids", lambda profile: [])
    # 禁用真实的浏览器级连接和诊断文件写入，避免连接超时或留下敏感数据。
    monkeypatch.setattr(
        browser_login, "userhash_across_contexts", lambda browser_ws_url, **kwargs: ("", [])
    )
    monkeypatch.setattr(
        browser_login,
        "write_jar_dump",
        lambda data, *, stamp: Path(tempfile.gettempdir()) / "xdao-登录诊断-测试占位.json",
    )
    # 模拟页面列表，保留 describe_page_targets 的格式化逻辑。
    monkeypatch.setattr(
        browser_login, "browser_page_targets", lambda browser_ws_url, **kwargs: []
    )
    # 禁止定期诊断访问浏览器、进程命令行或页面存储。
    monkeypatch.setattr(browser_login, "browser_jar_witness", lambda browser_ws_url, **kwargs: "")
    monkeypatch.setattr(browser_login, "profile_of_process", lambda pid, **kwargs: "")
    monkeypatch.setattr(
        browser_login, "userhash_from_page_storage", lambda session: ""
    )


@pytest.fixture(autouse=True)
def assume_live_cookies(monkeypatch):
    """默认模拟验证通过。验证逻辑由模拟客户端单独测试。"""
    monkeypatch.setattr(gui, "verify_userhash_live", lambda client, value: None)


@pytest.fixture(autouse=True)
def no_real_http_leaf_cookie(monkeypatch):
    """用空结果和空诊断替代站点 HTTP 请求，允许用例单独覆盖。"""
    monkeypatch.setattr(
        browser_login,
        "apply_leaf_cookie_over_http",
        lambda cookies, **kwargs: browser_login.LeafCookie(None, ""),
    )


@pytest.fixture
def install_browser_shim(monkeypatch, artifacts_dir):
    """默认仅提供一个模拟浏览器，使重试次数与本机安装情况无关。

    ``exit_immediately`` 模拟启动后立即退出，``other_browser`` 指定备用浏览器。
    """

    def install(
        *, exit_immediately: bool = False, popen_release=None, other_browser: str | None = None
    ) -> _FakeSubprocess:
        shim = _FakeSubprocess(exit_immediately=exit_immediately, popen_release=popen_release)
        monkeypatch.setattr(browser_login, "subprocess", shim)
        # 清理线程可能在夹具还原后才运行，直接替换线程入口，避免调用 PowerShell。
        monkeypatch.setattr(browser_login, "_kill_processes_using_profile", lambda profile: None)
        monkeypatch.setattr(browser_login, "CDPSession", _FakeSession)
        # 仅替换候选列表，保留 find_browser 对手动指定路径的处理。
        exe = Path(artifacts_dir) / "msedge.exe"
        exe.write_bytes(b"")
        real_find = browser_login.find_browser
        monkeypatch.setattr(
            browser_login,
            "find_browser",
            lambda explicit=None, env=None: real_find(explicit=explicit or str(exe)),
        )
        fake = [browser_login.BrowserInfo(name="Edge", path=str(exe))]
        if other_browser:
            second = Path(artifacts_dir) / other_browser
            second.write_bytes(b"")
            fake.append(
                browser_login.BrowserInfo(
                    name=browser_login._guess_name(second), path=str(second)
                )
            )
        # 手动指定的路径即使不在候选列表中也应排在首位，便于判断是否发生了切换。
        monkeypatch.setattr(
            browser_login,
            "browser_candidates",
            lambda info=None, env=None: ([info] if info is not None else []) + fake,
        )
        return shim

    return install


@pytest.fixture
def browser_shim(install_browser_shim) -> _FakeSubprocess:
    return install_browser_shim()


@pytest.fixture
def open_dialog(root_window, artifacts_dir):
    """创建对话框并在测试结束时清理线程、进程和窗口。

    构造期间就可能启动后台线程，需提前传入用于验证的 ``client``。
    """
    client = XdaoClient()
    settings = AppSettings(_path=Path(artifacts_dir) / "config.json")
    created: list[gui.BrowserLoginDialog] = []

    def factory(client_for_dialog=None, log=None) -> gui.BrowserLoginDialog:
        dialog = gui.BrowserLoginDialog(
            root_window,
            client_for_dialog if client_for_dialog is not None else client,
            settings,
            log=log,
        )
        dialog.start()  # 直接启动，跳过构造函数安排的延迟回调
        created.append(dialog)
        return dialog

    factory.client = client  # type: ignore[attr-defined]
    factory.settings = settings  # type: ignore[attr-defined]
    # 提前配置测试目录中的模拟浏览器，覆盖手动指定路径的情况。
    def set_explicit_browser(name: str = "chrome.exe") -> Path:
        exe = Path(artifacts_dir) / name
        exe.write_bytes(b"")
        settings.pdf_browser = str(exe)
        return exe

    factory.set_explicit_browser = set_explicit_browser  # type: ignore[attr-defined]
    yield factory
    for dialog in created:
        try:
            dialog._release()
        except Exception:  # pragma: no cover - 清理异常不应掩盖测试结果
            pass
        try:
            if dialog.winfo_exists():
                dialog.destroy()
        except tk.TclError:  # pragma: no cover
            pass
    try:
        root_window.update()
    except tk.TclError:  # pragma: no cover
        pass


# ---------- Tk 事件循环与会话查询 ----------


def _pump(root: tk.Tk, seconds: float = 0.1) -> None:
    """驱动 Tk 事件循环，让主线程通过 after 回调处理后台消息。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)


def _wait_for(root: tk.Tk, predicate, timeout: float = 20.0) -> bool:
    """处理 Tk 事件直到条件成立，超时时间包含浏览器重试和线程调度。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _dialog_sessions() -> list[_FakeSession]:
    """只统计对话框已连接的 ``ws://`` 会话，排除内部 HTTP 查询。"""
    return [
        item
        for item in _FakeSession.instances
        if item.connected and item.ws_url.startswith("ws://")
    ]


# ---------- 用例 ----------


def test_start_opens_the_browser_and_returns_the_userhash(
    root_window, browser_shim, open_dialog
):
    """登录成功后，客户端收到 userhash，对话框和浏览器均关闭。"""
    dialog = open_dialog()
    seen: list[_FakeSession] = []

    def ready() -> bool:
        for session in _dialog_sessions():
            session.cookies = [{"name": "userhash", "value": FAKE_USERHASH}]
            if session not in seen:
                seen.append(session)
        return dialog.userhash is not None

    assert _wait_for(root_window, ready), "未从浏览器读取到 userhash"
    assert dialog.userhash == FAKE_USERHASH
    # 确认客户端也已更新，以免界面显示成功后请求仍以匿名身份发出。
    assert _wait_for(root_window, lambda: not dialog.winfo_exists())

    session = seen[0]
    # CDPSession 需要 WebSocket 端点，不能直接连接 /json/list。
    assert session.ws_url.startswith(f"ws://127.0.0.1:{FAKE_PORT}/devtools/browser")
    assert session.closed
    assert browser_shim.processes, "未启动浏览器进程"
    assert all(process.returncode is not None for process in browser_shim.processes)
    assert browser_shim.processes[-1].terminated


def test_stale_cookie_from_the_browser_is_not_reported_as_a_success(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """站点拒绝已有的 userhash 时，对话框应继续等待登录。"""
    asked: list[str] = []

    def stale(client, value: str) -> str | None:
        asked.append(value)
        return gui.BROWSER_STALE_COOKIE_MESSAGE

    monkeypatch.setattr(gui, "verify_userhash_live", stale)
    dialog = open_dialog()

    def saw_note() -> bool:
        for session in _dialog_sessions():
            session.cookies = [{"name": "userhash", "value": FAKE_USERHASH}]
        return "X 岛未确认登录" in dialog.tip_var.get()

    assert _wait_for(root_window, saw_note), f"缺少登录验证失败提示：{dialog.status_var.get()!r}"
    # 验证失败后保留对话框，登录结果仍为空。
    assert dialog.winfo_exists(), "验证失败后应保留登录窗口"
    assert dialog.userhash is None, "不应返回未通过验证的 userhash"
    assert asked and asked[0] == FAKE_USERHASH, f"服务端验证请求不符合预期：{asked!r}"


class _AskClient:
    """模拟 ``XdaoClient``，记录验证时访问的地址和导入的值。"""

    SITE = "https://www.nmbxd1.com"

    def __init__(self) -> None:
        self.imported: list[str] = []
        self.urls: list[str] = []

    def import_userhash(self, value: str) -> str:
        self.imported.append(value)
        return value

    def _request_following_jumps(self, url, **kwargs):
        self.urls.append(url)
        return b"<html><body>cookie list</body></html>", url

    @staticmethod
    def jump_page_url(html: str) -> str:
        return ""


def test_verify_userhash_live_asks_the_cookie_page_with_that_cookie():
    """使用模拟客户端验证请求地址，并区分登录失效与网络异常。"""
    fake = _AskClient()
    # 使用模块导入时保留的函数引用。自动夹具已将 gui.verify_userhash_live 替换为模拟函数。
    live = real_verify_userhash_live

    assert live(fake, FAKE_USERHASH) is None, "有效饼干不应触发警告"
    assert fake.imported == [FAKE_USERHASH], "验证前应先向客户端导入饼干"
    assert fake.urls == [f"{_AskClient.SITE}/Member/User/Cookie/index.html"], fake.urls

    # 跳转回登录页表示站点未接受当前登录状态。
    class _Stale(_AskClient):
        def _request_following_jumps(self, url, **kwargs):
            self.urls.append(url)
            return b"<html></html>", f"{self.SITE}/Member/User/Index/login.html"

    stale = _Stale()
    assert live(stale, FAKE_USERHASH) == gui.BROWSER_STALE_COOKIE_MESSAGE

    # 网络异常只表示验证暂时无法完成。
    class _Broken(_AskClient):
        def _request_following_jumps(self, url, **kwargs):
            raise RuntimeError("网断了")

    broken = _Broken()
    note = live(broken, FAKE_USERHASH)
    assert note is not None and note.startswith("暂时无法验证登录"), note
    assert "网断了" in note, note


def test_the_dialog_asks_the_server_before_calling_it_a_success():
    """检查界面代码中验证函数的调用次数与参数，补充对验证函数本身的测试。"""
    tree = ast.parse(Path(gui.__file__).read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "verify_userhash_live"
    ]
    assert len(calls) == 1, f"预期只有 1 处调用，实际有 {len(calls)} 处"
    assert [ast.unparse(arg) for arg in calls[0].args] == ["self.client", "value"], ast.unparse(
        calls[0]
    )


def _note_failure(dialog: gui.BrowserLoginDialog) -> str:
    """当浏览器名称未显示时，附上后台队列中的消息，便于排查。"""
    leftover: list[str] = []
    while True:
        try:
            kind, payload = dialog._queue.get_nowait()
        except queue.Empty:
            break
        leftover.append(f"{kind}={payload!r}")
    return f"界面上没写出「这次用哪个浏览器」；窗口上的字={dialog.browser_note_var.get()!r}，队里剩下={leftover}"


def test_browser_note_tells_the_user_which_browser_will_open(
    root_window, browser_shim, open_dialog
):
    """对话框应显示本次使用的浏览器名称。"""
    dialog = open_dialog()
    # 浏览器启动后，主线程还需通过 after 回调读取队列，才能显示名称。
    assert _wait_for(
        root_window,
        lambda: "Edge" in dialog.browser_note_var.get()
        and "msedge.exe" in dialog.browser_note_var.get(),
    ), _note_failure(dialog)
    note = dialog.browser_note_var.get()
    assert "Edge" in note, note
    assert "msedge.exe" in note, note


def test_explicit_browser_in_the_settings_is_the_one_that_gets_used(
    root_window, install_browser_shim, open_dialog
):
    """浏览器登录应使用设置中手动指定的浏览器。"""
    shim = install_browser_shim()
    chosen = open_dialog.set_explicit_browser()  # type: ignore[attr-defined]

    dialog = open_dialog()
    # 名称在 browser.start() 前入队，显示后仍需等待模拟进程创建。
    assert _wait_for(
        root_window,
        lambda: "浏览器：" in dialog.browser_note_var.get()
        and str(chosen) in dialog.browser_note_var.get()
        and bool(shim.processes),
    ), _note_failure(dialog)
    assert dialog._browser is not None
    assert Path(dialog._browser.info.path) == chosen
    assert f"浏览器：{dialog._browser.info.name}" in dialog.browser_note_var.get()
    assert shim.processes, "未启动浏览器进程"


def test_closing_the_window_stops_the_thread_the_session_and_the_browser(
    root_window, browser_shim, open_dialog
):
    """关闭对话框应取消登录并清理线程、CDP 会话和浏览器进程。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    thread = dialog._thread
    process = browser_shim.processes[-1]
    session = _dialog_sessions()[0]
    assert thread is not None and thread.is_alive()

    handler = dialog.protocol("WM_DELETE_WINDOW")
    assert handler, "关闭窗口未触发取消回调"
    dialog.tk.call(handler)  # 模拟点击窗口关闭按钮

    assert not dialog.winfo_exists()
    assert session.closed, "CDP 会话未关闭"
    assert all(item.closed for item in _FakeSession.instances), "存在未关闭的 CDP 会话"
    assert process.terminated, "浏览器进程未退出"
    assert not thread.is_alive(), "后台线程未退出"
    assert dialog._ui_job is None


def test_pasting_a_cookie_while_the_browser_starts_leaves_no_orphan_process(
    root_window, install_browser_shim, open_dialog, monkeypatch
):
    """切换到手动粘贴时，后台线程应清理尚在启动的浏览器。

    暂停模拟的 ``Popen``，使取消操作发生在主线程取得进程句柄之前。
    """
    release = threading.Event()
    shim = install_browser_shim(popen_release=release)
    stops: list[int] = []
    real_stop = browser_login.LoginBrowser.stop
    monkeypatch.setattr(
        browser_login.LoginBrowser,
        "stop",
        lambda self: (stops.append(threading.get_ident()), real_stop(self))[1],
    )
    # 粘贴对话框返回已解析的 userhash。此处用相同的解析器模拟返回值。
    monkeypatch.setattr(
        gui, "ask_pasted_cookie", lambda master: browser_login.parse_userhash_input(PASTED_COOKIE)
    )
    dialog = open_dialog()

    assert shim.popen_entered.wait(timeout=10.0), "后台线程未调用进程启动接口"
    main_thread = threading.get_ident()
    # 取消操作会清空 dialog._thread，提前保留引用以等待线程退出。
    thread = dialog._thread
    assert thread is not None, "登录窗口缺少后台线程"

    dialog._manual_userhash()

    assert dialog.userhash == FAKE_USERHASH
    assert dialog._stop.is_set()
    assert not shim.processes, "取消时浏览器进程尚不应启动"
    assert _wait_for(root_window, lambda: not dialog.winfo_exists())

    release.set()  # 允许进程启动，触发后台线程的取消检查

    # 先确认进程已创建，防止空列表通过后面的 all 检查。
    assert _wait_for(root_window, lambda: bool(shim.processes), timeout=10.0)
    thread.join(timeout=30.0)
    assert not thread.is_alive(), "取消后后台线程未退出"
    assert all(process.returncode is not None for process in shim.processes)
    assert any(tid != main_thread for tid in stops), "应在后台线程清理浏览器进程"


def test_user_closing_the_browser_window_offers_a_reopen(
    root_window, browser_shim, open_dialog
):
    """用户关闭浏览器后，对话框应提示下一步并允许重试。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"

    browser_shim.processes[-1].exit(1)

    assert _wait_for(root_window, lambda: "重新打开浏览器" in dialog.tip_var.get())
    assert "直接粘贴饼干登录" in dialog.tip_var.get()
    assert dialog.winfo_exists()
    assert dialog.userhash is None
    assert str(dialog.retry_button.cget("state")) == "normal"
    dialog._on_cancel()


def test_leaf_cookie_comes_over_http_without_touching_the_users_tab(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """HTTP 请求返回有效结果时，登录应完成且当前标签页保持不变。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.pages = {}
    # 模拟已登录的浏览器会话。
    session.cookies = [
        {"name": "PHPSESSID", "value": "abc123"},
        {"name": "memberUserspapapa", "value": "logged-in"},
    ]
    monkeypatch.setattr(
        browser_login,
        "apply_leaf_cookie_over_http",
        lambda cookies, **kwargs: browser_login.LeafCookie(FAKE_USERHASH, ""),
    )
    assert _wait_for(
        root_window, lambda: dialog.userhash == FAKE_USERHASH, timeout=10.0
    ), "未使用 HTTP 请求返回的饼干"
    assert not [
        url for url in session.navigations if "/Cookie/" in url
    ], f"登录期间不应切换页面：{session.navigations}"
    assert _wait_for(root_window, lambda: not dialog.winfo_exists())


def test_leaf_cookie_does_not_steal_the_page_while_the_login_form_is_open(
    root_window, browser_shim, open_dialog
):
    """用户仍在填写登录表单时，轮询不应跳转到饼干列表页。"""
    dialog = open_dialog()
    login_url = browser_login.LOGIN_URL
    list_url = browser_login.COOKIE_SITE + browser_login.COOKIE_LIST_PATH

    def on_the_form() -> bool:
        for session in _dialog_sessions():
            session.pages = {
                login_url: {
                    "url": login_url,
                    "login": True,
                    "jump": "",
                    "kind": "login",
                    "ids": [],
                }
            }
            session.cookies = []
        return (
            bool(_dialog_sessions())
            and "登录" in dialog.hint_var.get()
        )

    assert _wait_for(root_window, on_the_form), "未显示登录诊断"
    session = _dialog_sessions()[0]
    assert login_url in session.navigations, "未打开登录页"
    assert list_url not in session.navigations, "等待登录时不应离开登录页"
    assert "登录" in dialog.hint_var.get()
    dialog._on_cancel()


def test_the_dialog_never_navigates_the_users_tab(
    root_window, browser_shim, open_dialog
):
    """多轮等待期间持续读取 Cookie，避免反复导航打断用户操作。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.pages = {}
    session.cookies = []

    reads = len(session.cookie_reads)
    assert _wait_for(
        root_window, lambda: len(session.cookie_reads) > reads + 5, timeout=10.0
    ), "后续轮询未继续读取饼干"
    assert not [
        url for url in session.navigations if "/Cookie/" in url
    ], f"登录期间不应切换页面：{session.navigations}"
    # 主线程消费队列后才会更新 hint_var，需单独等待提示出现。
    assert _wait_for(
        root_window, lambda: bool(dialog.hint_var.get()), timeout=10.0
    ), "未显示登录诊断"
    dialog._on_cancel()


def test_login_finished_late_still_gets_a_chance_to_apply_the_cookie(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """用户经过多轮等待才完成登录时，仍可完成验证且不触发页面跳转。"""
    dialog = open_dialog()
    login_url = browser_login.LOGIN_URL
    login_page = {
        "url": login_url,
        "login": True,
        "jump": "",
        "kind": "login",
        "ids": [],
    }

    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.pages = {login_url: login_page}
    session.cookies = []

    # 页面初始化前可能已有其他消息，需等待登录页对应的提示。
    assert _wait_for(
        root_window, lambda: dialog.hint_var.get() == "请在当前浏览器窗口完成 X 岛登录。", timeout=10.0
    ), f"诊断未显示页面仍停在登录页：{dialog.hint_var.get()!r}"
    assert _wait_for(
        root_window, lambda: len(session.cookie_reads) > 6, timeout=10.0
    ), "未持续轮询浏览器饼干"
    session = _dialog_sessions()[0]
    assert not [
        url for url in session.navigations if "/Cookie/" in url
    ], "等待登录时不应离开登录页"
    assert "在当前浏览器窗口完成 X 岛登录" in dialog.hint_var.get()

    # 只更新一次，后续地址变化由对话框控制。
    for item in _dialog_sessions():
        item.pages = {login_url: login_page}
        item.cookies = [
            {"name": "PHPSESSID", "value": "abc123"},
            {"name": "memberUserspapapa", "value": "logged-in"},
        ]
        item.current_url_value = login_url
    monkeypatch.setattr(
        browser_login,
        "apply_leaf_cookie_over_http",
        lambda cookies, **kwargs: browser_login.LeafCookie(FAKE_USERHASH, ""),
    )

    assert _wait_for(
        root_window, lambda: dialog.userhash == FAKE_USERHASH, timeout=10.0
    ), "延迟登录后未读取到饼干"
    assert not [
        url for url in _dialog_sessions()[0].navigations if "/Cookie/" in url
    ], "登录成功后不应切换页面"


def test_timeout_message_lists_the_steps_the_program_tried(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """超时详情应按尝试顺序保留状态与结论，主提示保持简短。"""
    monkeypatch.setattr(gui, "BROWSER_LOGIN_TIMEOUT", 1.5)
    # 关闭额外等待轮次，单独验证超时文案。
    monkeypatch.setattr(gui, "BROWSER_LOGIN_EXTRA_ROUNDS", 0)
    dialog = open_dialog()
    login_url = browser_login.LOGIN_URL

    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.pages = {
        login_url: {
            "url": login_url,
            "login": True,
            "jump": "",
            "kind": "login",
            "ids": [],
        }
    }
    # 模拟仅有匿名会话标识的登录页。
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window, lambda: "在当前浏览器窗口完成 X 岛登录" in dialog.hint_var.get(), timeout=5.0
    ), "未显示未登录提示"

    assert _wait_for(
        root_window, lambda: "登录超时" in dialog.status_var.get(), timeout=10.0
    )
    assert "①" not in dialog.status_var.get()
    status = dialog.failure
    assert "①" in status and "②" in status, status
    # 轮询先报告 Cookie 状态，再给出页面判断。
    assert status.index("浏览器饼干") < status.index("在当前浏览器窗口完成 X 岛登录"), status
    assert "程序最后试到的一步" not in status


def test_the_dialog_keeps_working_after_the_http_path_fails(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """HTTP 请求失败后应保留诊断，继续轮询且不打断当前页面。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.pages = {}
    session.cookies = [
        {"name": "PHPSESSID", "value": "abc123"},
        {"name": "memberUserspapapa", "value": "logged-in"},
    ]
    monkeypatch.setattr(
        browser_login,
        "apply_leaf_cookie_over_http",
        lambda cookies, **kwargs: browser_login.LeafCookie(
            None, "当前饼干已过期"
        ),
    )
    assert _wait_for(
        root_window, lambda: "当前饼干已过期" in dialog.http_var.get(), timeout=10.0
    ), "未显示站点请求结果"
    reads = len(session.cookie_reads)
    assert _wait_for(
        root_window, lambda: len(session.cookie_reads) > reads + 3, timeout=10.0
    ), "请求失败后未继续轮询"
    assert not [
        url for url in session.navigations if "/Cookie/" in url
    ], f"登录期间不应切换页面：{session.navigations}"
    dialog._on_cancel()


# ---------- 标签页选择、登录诊断、重试与验证 ----------


def test_every_round_reselects_the_tab_before_reading_it(
    root_window, browser_shim, open_dialog
):
    """每轮读取前重新选择标签页，避免用户切换或关闭标签页后仍读取旧页面。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    assert _wait_for(root_window, lambda: session.retargets > 3, timeout=10.0), (
        "每次轮询应重新选择标签页"
    )
    dialog._on_cancel()


def test_every_round_pins_the_banner_to_the_watched_tab(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """每轮都应更新当前标签页的横幅，同一次登录的窗口号和端口应保持不变。

    导航会替换页面文档，因此需在重新选择标签页后再次显示横幅。
    """
    banners: list[tuple[object, str, object]] = []
    monkeypatch.setattr(
        browser_login,
        "ensure_watch_banner",
        lambda session, stamp="", port=None: (
            banners.append((session, stamp, port)) or "added"
        ),
    )
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    assert _wait_for(root_window, lambda: len(banners) >= 3, timeout=10.0), (
        "每次轮询应更新登录横幅"
    )
    assert all(item[0] is session for item in banners), (
        "横幅应固定在当前读取的标签上。"
    )
    stamps = {stamp for _unused, stamp, _port in banners}
    assert len(stamps) == 1, f"同一次登录的窗口号发生变化：{stamps}"
    assert re.fullmatch(r"[0-9A-F]{4}", stamps.pop()), f"窗口号不是 4 位十六进制：{stamps}"
    # 如提供端口，端口号应与当前浏览器一致。
    ports = {port for _unused, _stamp, port in banners}
    assert len(ports) == 1, f"同一次登录的调试端口发生变化：{ports}"
    port = ports.pop()
    assert port is None or (isinstance(port, int) and port > 0), f"调试端口无效：{port!r}"
    dialog._on_cancel()


def test_a_leaf_round_without_userhash_writes_the_forensics_line(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """运行日志应记录当前标签页的登录诊断，只显示 Cookie 名称。

    详细诊断不占用对话框中的站点响应行。
    """
    calls: list[object] = []

    def fake_forensics(session, jar_tag="", link_tag=""):
        calls.append((session, jar_tag, link_tag))
        return "挂=https://www.nmbxd1.com/x｜按地址读=PHPSESSID｜整罐读=PHPSESSID｜页面JS=空｜合并=PHPSESSID"

    monkeypatch.setattr(browser_login, "jar_forensics", fake_forensics)
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: any(line.startswith("登录诊断：") for line in logged),
        timeout=10.0,
    ), f"运行日志缺少登录诊断：{logged}"
    assert all(item[0] is session for item in calls), (
        "对账应读取当前附着的标签。"
    )
    line = next(text for text in logged if text.startswith("登录诊断："))
    assert "PHPSESSID" in line
    assert "abc123" not in line, "登录诊断不应包含饼干值"
    assert all(tag for _unused, tag, _link in calls), "登录诊断缺少浏览器配置目录名"
    # 端口标签用于区分不同浏览器实例。
    assert all(link.startswith("端口") for _unused, _tag, link in calls), (
        f"登录诊断缺少端口标签：{[c[2] for c in calls]}"
    )
    assert "挂=" not in dialog.http_var.get(), "登录诊断不应显示在站点响应中"
    # 多轮读取结果相同时只记录一次，避免重复日志。
    _pump(root_window, 0.6)
    assert sum(1 for text in logged if text.startswith("登录诊断：")) == 1, logged
    dialog._on_cancel()


def test_a_userhash_found_in_another_window_is_used_and_named(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """其他登录窗口报告登录状态时，应提示对应端口并隐藏 Cookie 值。"""
    asked: list[int | None] = []

    def fake_across(profile, *, skip_port=None, timeout=0.0):  # noqa: ANN001
        asked.append(skip_port)
        return (
            "D-9691%04%02abc",
            ["端口7002 browser-profile-8-9：PHPSESSID、userhash（userhash 在这一扇）"],
        )

    monkeypatch.setattr(browser_login, "userhash_across_windows", fake_across)
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: "其他登录窗口检测到登录信息" in dialog.hint_var.get(),
        timeout=15.0,
    ), f"未提示其他窗口已登录：{dialog.hint_var.get()!r}"
    assert asked, "未检查其他登录窗口"
    assert "端口7002" in dialog.hint_var.get(), "提示缺少已登录窗口的端口号"
    assert "D-9691%04%02abc" not in dialog.hint_var.get(), "对话框不应显示饼干值"
    dialog._on_cancel()


def test_the_forensics_line_gets_the_mute_and_shared_jar_hints(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """诊断应列出无响应的窗口和共用资料目录的进程数。

    这两项有助于区分没有其他窗口与窗口存在但调试端口无响应的情况。
    """
    seen: list[dict[str, object]] = []

    def fake_forensics(session, jar_tag="", link_tag="", **kwargs):  # noqa: ANN001
        seen.append({"jar": jar_tag, "link": link_tag, **kwargs})
        return "挂=…｜" + f"哑窗={kwargs.get('stale_tag', '')}｜同罐进程={kwargs.get('procs_tag', '')}"

    monkeypatch.setattr(browser_login, "jar_forensics", fake_forensics)
    monkeypatch.setattr(
        browser_login, "stale_window_dirs", lambda profile: ["browser-profile-8-9"]
    )
    monkeypatch.setattr(
        browser_login, "profile_process_pids", lambda profile: [1111, 2222]
    )
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: any(line.startswith("登录诊断：") for line in logged),
        timeout=15.0,
    ), f"运行日志缺少登录诊断：{logged}"
    assert seen, "未调用登录诊断"
    assert all(item.get("stale_tag") == "browser-profile-8-9" for item in seen), (
        f"未传入无响应窗口的标识：{[item.get('stale_tag') for item in seen]}"
    )
    assert all(item.get("procs_tag") == "2" for item in seen), (
        f"同一配置目录的进程数有误：{[item.get('procs_tag') for item in seen]}"
    )
    line = next(text for text in logged if text.startswith("登录诊断："))
    assert "哑窗=browser-profile-8-9" in line, line
    assert "同罐进程=2" in line, line
    dialog._on_cancel()


def test_a_userhash_found_in_another_jar_is_used_and_named(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """登录状态来自其他浏览器上下文时，提示应标明对应上下文。"""
    asked: list[str] = []

    def fake_aside(browser_ws_url, *, timeout=0.0):  # noqa: ANN001
        asked.append(str(browser_ws_url))
        return (
            "D-9691%04%02abc",
            ["上下文3f2a1b：PHPSESSID、userhash（userhash 在这一份里）"],
        )

    monkeypatch.setattr(browser_login, "userhash_across_contexts", fake_aside)
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: "其他浏览器上下文检测到登录信息" in dialog.hint_var.get(),
        timeout=15.0,
    ), f"未提示其他浏览器上下文已登录：{dialog.hint_var.get()!r}"
    assert asked, "未检查浏览器上下文"
    assert asked[0].startswith("ws://"), f"浏览器级端点有误：{asked[0]!r}"
    assert "上下文3f2a1b" in dialog.hint_var.get(), "提示缺少已登录的浏览器上下文标识"
    assert "D-9691%04%02abc" not in dialog.hint_var.get(), "对话框不应显示饼干值"
    dialog._on_cancel()


def test_the_forensics_line_names_the_other_jars(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """登录诊断应包含额外浏览器上下文的标识。"""
    seen: list[dict[str, object]] = []

    def fake_forensics(session, jar_tag="", link_tag="", **kwargs):  # noqa: ANN001
        seen.append(dict(kwargs))
        return "挂=…｜别路=" + str(kwargs.get("contexts_tag", ""))

    monkeypatch.setattr(browser_login, "jar_forensics", fake_forensics)
    monkeypatch.setattr(
        browser_login,
        "userhash_across_contexts",
        lambda browser_ws_url, *, timeout=0.0: (
            "",
            ["上下文3f2a1b：PHPSESSID、userhash（userhash 在这一份里）"],
        ),
    )
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: any(line.startswith("登录诊断：") for line in logged),
        timeout=15.0,
    ), f"运行日志缺少登录诊断：{logged}"
    assert seen, "未调用登录诊断"
    assert all("上下文3f2a1b" in str(item.get("contexts_tag", "")) for item in seen), (
        f"缺少浏览器上下文标识：{[item.get('contexts_tag') for item in seen]}"
    )
    line = next(text for text in logged if text.startswith("登录诊断："))
    assert "别路=上下文3f2a1b" in line, line
    dialog._on_cancel()


def test_the_forensics_line_names_every_window_and_the_jar_path(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """诊断应标明各窗口所属的浏览器上下文，并保留资料目录完整路径。

    临时目录与常驻目录可能同名，完整路径可区分二者。
    """
    seen: list[dict[str, object]] = []

    def fake_forensics(session, jar_tag="", link_tag="", **kwargs):  # noqa: ANN001
        seen.append({"jar_tag": jar_tag, **kwargs})
        return "挂=…｜窗口=" + str(kwargs.get("pages_tag", ""))

    monkeypatch.setattr(browser_login, "jar_forensics", fake_forensics)
    monkeypatch.setattr(
        browser_login,
        "browser_page_targets",
        lambda browser_ws_url, **kwargs: [
            {
                "url": "https://www.nmbxd1.com/Member/User/Index/index.html",
                "context": "3f2a1b77ab",
                "targetId": "T1",
                "ws": "",
            },
            {
                "url": "https://www.nmbxd1.com/Member/User/Index/login.html",
                "context": "",
                "targetId": "T2",
                "ws": "",
            },
        ],
    )
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: any(line.startswith("登录诊断：") for line in logged),
        timeout=15.0,
    ), f"运行日志缺少登录诊断：{logged}"
    tags = [str(item.get("pages_tag", "")) for item in seen]
    assert tags and all(
        "第1扇（上下文3f2a1b）" in tag and "第2扇（默认）" in tag for tag in tags
    ), f"诊断缺少窗口或上下文标识：{tags}"
    paths = [str(item.get("jar_path", "")) for item in seen]
    assert paths and all(path for path in paths), f"诊断缺少浏览器配置路径：{paths}"
    assert all(
        Path(path).name == str(item.get("jar_tag"))
        for path, item in zip(paths, seen, strict=True)
    ), f"配置路径与目录名不匹配：{list(zip(paths, [i.get('jar_tag') for i in seen], strict=True))}"
    line = next(text for text in logged if text.startswith("登录诊断："))
    assert "窗口=第1扇（上下文3f2a1b）" in line, line
    dialog._on_cancel()


def test_the_shared_jar_count_is_written_even_when_it_is_zero(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """共用资料目录的进程数为零时也应记录，以区分零结果和未执行查询。"""
    seen: list[dict[str, object]] = []

    def fake_forensics(session, jar_tag="", link_tag="", **kwargs):  # noqa: ANN001
        seen.append(dict(kwargs))
        return "挂=…｜同罐进程=" + str(kwargs.get("procs_tag", ""))

    monkeypatch.setattr(browser_login, "jar_forensics", fake_forensics)
    # 自动夹具将 profile_process_pids 的结果设为空列表。
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: any(line.startswith("登录诊断：") for line in logged),
        timeout=15.0,
    ), f"运行日志缺少登录诊断：{logged}"
    assert seen, "未调用登录诊断"
    assert all(item.get("procs_tag") == "0" for item in seen), (
        f"未记录零进程数：{[item.get('procs_tag') for item in seen]}"
    )
    line = next(text for text in logged if text.startswith("登录诊断："))
    assert "同罐进程=0" in line, line
    dialog._on_cancel()


def test_the_timeout_writes_a_readable_jar_dump(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """超时时保存匿名登录诊断摘要，并在对话框中提示路径。"""
    monkeypatch.setattr(gui, "BROWSER_LOGIN_TIMEOUT", 0.3)
    written: list[tuple[object, str]] = []
    monkeypatch.setattr(
        browser_login,
        "jar_dump",
        lambda session, *, page_urls=None, browser_ws_url="", timeout=0.0: {
            "按地址读": [],
            "整罐读": [],
        },
    )
    monkeypatch.setattr(
        browser_login,
        "write_jar_dump",
        lambda data, *, stamp: written.append((data, stamp)) or Path("C:/tmp/xdao-登录诊断-测试.json"),
    )
    dialog = open_dialog()
    assert _wait_for(
        root_window,
        lambda: "登录诊断摘要已保存至" in dialog.hint_var.get() or "登录诊断摘要已保存至" in dialog.status_var.get(),
        timeout=15.0,
    ), f"未显示诊断摘要路径：{dialog.hint_var.get()!r} / {dialog.status_var.get()!r}"
    assert written, "超时后未保存诊断摘要"
    assert written[0][1] == dialog._stamp, "保存接口应保留兼容参数 stamp"
    dialog._on_cancel()


def test_the_watch_banner_is_taken_off_once_the_userhash_lands(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """登录成功后应移除横幅，避免遮挡页面操作。"""
    removed: list[object] = []
    monkeypatch.setattr(
        browser_login,
        "remove_watch_banner",
        lambda session: removed.append(session) or "removed",
    )
    dialog = open_dialog()

    def ready() -> bool:
        for session in _dialog_sessions():
            session.cookies = [{"name": "userhash", "value": FAKE_USERHASH}]
        return dialog.userhash is not None

    assert _wait_for(root_window, ready), "未从浏览器读取到 userhash"
    assert _wait_for(root_window, lambda: bool(removed), timeout=10.0), (
        "读取到 userhash 后未移除登录横幅"
    )
    assert all(item is _dialog_sessions()[0] for item in removed), (
        "应从当前读取的标签移除横幅。"
    )
    dialog._on_cancel()


def test_the_census_note_lands_in_the_log_and_not_the_dialog(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """启动前的窗口检查结果只写入运行日志，避免干扰登录提示和失败状态。"""
    monkeypatch.setattr(browser_login, "live_browser_dirs", lambda profile: [])
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    assert _wait_for(
        root_window, lambda: any("开窗前普查" in line for line in logged), timeout=10.0
    ), f"运行日志缺少启动前的窗口检查结果：{logged!r}"
    assert not dialog.failure, dialog.failure
    assert "开窗前普查" not in dialog.status_var.get()
    assert "开窗前普查" not in dialog.hint_var.get()
    dialog._on_cancel()


def test_the_status_line_always_carries_the_window_number(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """对话框状态行应显示与浏览器横幅一致的窗口号。"""
    banners: list[tuple[object, str]] = []
    monkeypatch.setattr(
        browser_login,
        "ensure_watch_banner",
        lambda session, stamp="": banners.append((session, stamp)) or "added",
    )
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(banners), timeout=10.0), "未显示登录横幅"
    stamp = banners[0][1]
    assert re.fullmatch(r"[0-9A-F]{4}", stamp), stamp
    assert _wait_for(
        root_window, lambda: stamp in dialog.status_var.get(), timeout=10.0
    ), f"界面未显示窗口号：{dialog.status_var.get()!r}"
    dialog._on_cancel()


def test_one_flaky_read_retries_instead_of_killing_the_wait(
    root_window, browser_shim, open_dialog
):
    """短暂读取失败后应继续选择标签页，并在连接恢复后完成登录。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.read_error = browser_login.BrowserLoginError("调试连接断了（演一下）")

    def recovered() -> bool:
        # 读取两次后恢复模拟连接，确保尚未达到连续失败上限。
        if len(session.cookie_reads) >= 2:
            session.read_error = None
            session.cookies = [{"name": "userhash", "value": FAKE_USERHASH}]
        return dialog.userhash == FAKE_USERHASH

    assert _wait_for(root_window, recovered, timeout=10.0), "读取失败后未恢复轮询"
    assert session.retargets >= 2, "读取失败后未重新选择标签页"
    assert _wait_for(root_window, lambda: not dialog.winfo_exists())


def test_the_live_check_speaks_with_the_browsers_own_user_agent(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """验证登录前，客户端应使用浏览器报告的 User-Agent。"""
    seen: list[str | None] = []

    def spy(client, value: str) -> str | None:
        seen.append(client.user_agent)
        return None

    monkeypatch.setattr(gui, "verify_userhash_live", spy)
    dialog = open_dialog()

    def ready() -> bool:
        for session in _dialog_sessions():
            # _FakeSession.evaluate 对 navigator.userAgent 使用默认返回值。
            session.evaluate_value = "Edg/140.0"
            session.cookies = [{"name": "userhash", "value": FAKE_USERHASH}]
        return dialog.userhash is not None

    assert _wait_for(root_window, ready), "未从浏览器读取到 userhash"
    assert seen, "未验证饼干"
    assert set(seen) == {"Edg/140.0"}, f"验证请求未使用浏览器的 User-Agent：{seen}"


def test_the_wait_extends_itself_while_the_browser_is_still_open(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """浏览器仍打开时应按配置延长等待，达到轮次上限后再报超时。"""
    monkeypatch.setattr(gui, "BROWSER_LOGIN_TIMEOUT", 0.6)
    monkeypatch.setattr(gui, "BROWSER_LOGIN_EXTRA_ROUNDS", 2)
    dialog = open_dialog()
    started = time.monotonic()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    assert _wait_for(
        root_window,
        lambda: "登录超时" in dialog.status_var.get(),
        timeout=15.0,
    ), "延长等待结束后未提示超时"
    waited = time.monotonic() - started
    # 首次等待和两次延长等待各 0.6 秒。
    assert waited > 3 * 0.6, f"等待时间过短，实际仅 {waited:.1f} 秒"
    # 上限包含 Tk 事件循环和线程调度的耗时。
    assert waited < 4 * 0.6 + 6.0, f"等待时间超过上限：{waited:.1f} 秒"


def test_the_diagnosis_joins_what_the_program_learned() -> None:
    """诊断信息应按可用内容组合浏览器 Cookie 状态和站点响应。"""
    dialog = object.__new__(gui.BrowserLoginDialog)  # 仅测试文本组合，无需创建窗口
    dialog._jar_note = ""
    dialog._http_note = ""
    assert dialog._diagnosis() == ""
    dialog._jar_note = "浏览器饼干：PHPSESSID（缺少 userhash）。"
    assert dialog._diagnosis() == dialog._jar_note
    dialog._http_note = "当前饼干已过期"
    assert dialog._diagnosis() == (
        "浏览器饼干：PHPSESSID（缺少 userhash）。\n"
        "站点响应：当前饼干已过期"
    )
    dialog._jar_note = ""
    assert dialog._diagnosis() == "站点响应：当前饼干已过期"


def test_the_failure_reason_carries_the_diagnosis(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """对话框记录的失败原因应包含关闭前的浏览器诊断和站点响应。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [
        {"name": "PHPSESSID", "value": "abc123"},
        {"name": "memberUserspapapa", "value": "logged-in"},
    ]
    monkeypatch.setattr(
        browser_login,
        "apply_leaf_cookie_over_http",
        lambda cookies, **kwargs: browser_login.LeafCookie(
            None, "当前饼干已过期"
        ),
    )
    assert _wait_for(
        root_window, lambda: dialog._http_note != "", timeout=10.0
    ), "未记录站点请求结果"

    # 暂停后续请求，避免测试线程设置 read_error 前，下一轮轮询已经覆盖目标诊断。
    monkeypatch.setattr(gui, "BROWSER_LEAF_SECONDS", 1e9)
    assert _wait_for(
        root_window, lambda: "浏览器饼干" in dialog._jar_note, timeout=10.0
    ), f"诊断缺少浏览器饼干信息：{dialog._jar_note!r}"

    # 模拟持续读取失败，检查写入运行日志的最终失败原因。
    for item in _dialog_sessions():
        item.read_error = browser_login.BrowserLoginError("调试连接断了")

    assert _wait_for(root_window, lambda: bool(dialog.failure), timeout=10.0), "未记录登录失败原因"
    failure = dialog.failure
    assert "调试连接断了" in failure, failure
    assert failure.count("\n浏览器饼干") == 1, failure
    # 页面请求和 HTTP 请求的提示可能合并显示，分别检查标签与站点原文。
    assert failure.count("\n站点响应：") == 1, failure
    assert "当前饼干已过期" in failure, failure


def test_the_jar_summary_says_which_cookies_are_in_the_browser() -> None:
    """Cookie 摘要应区分读取失败、列表为空、只有会话信息和已有 userhash 四种情况。"""

    class _Backend:
        def __init__(self, cookies=None, error=None) -> None:
            self.cookies = cookies or []
            self.error = error

        def read_site_cookies(self, session):
            if self.error is not None:
                raise self.error
            return self.cookies

        summarize_cookies = staticmethod(browser_login.summarize_cookies)
        userhash_from_cookies = staticmethod(browser_login.userhash_from_cookies)

    assert gui.BrowserLoginDialog._jar_summary(
        _Backend(error=RuntimeError("连接断了")), object()
    ) == "无法读取浏览器饼干：连接断了"
    assert gui.BrowserLoginDialog._jar_summary(_Backend(), object()) == (
        "未检测到 X 岛饼干。"
    )
    assert gui.BrowserLoginDialog._jar_summary(
        _Backend([{"name": "PHPSESSID", "value": "x"}]), object()
    ) == "浏览器饼干：PHPSESSID（缺少 userhash）。"
    assert gui.BrowserLoginDialog._jar_summary(
        _Backend([{"name": "userhash", "value": FAKE_USERHASH}]), object()
    ) == "浏览器饼干：userhash（已检测到 userhash）。"


def test_the_jar_summary_points_out_cookies_with_empty_values() -> None:
    """摘要应标明值为空的 Cookie，避免仅凭名称误判登录状态。"""

    class _Backend:
        def read_site_cookies(self, session):
            return [
                {"name": "PHPSESSID", "value": "abc"},
                {"name": "memberUserspapapa", "value": ""},
            ]

        summarize_cookies = staticmethod(browser_login.summarize_cookies)
        userhash_from_cookies = staticmethod(browser_login.userhash_from_cookies)

    text = gui.BrowserLoginDialog._jar_summary(_Backend(), object())
    assert "空值 1 项：memberUserspapapa" in text, text
    assert "缺少 userhash" in text, text


def test_the_jar_summary_keeps_quiet_when_every_cookie_has_a_value() -> None:
    """所有 Cookie 都有值时，摘要应省略空值提示。"""

    class _Backend:
        def read_site_cookies(self, session):
            return [{"name": "PHPSESSID", "value": "abc"}, {"name": "_uid", "value": "7"}]

        summarize_cookies = staticmethod(browser_login.summarize_cookies)
        userhash_from_cookies = staticmethod(browser_login.userhash_from_cookies)

    text = gui.BrowserLoginDialog._jar_summary(_Backend(), object())
    assert "空值" not in text, text


def test_the_jar_summary_says_when_userhash_is_present_but_implausible() -> None:
    """摘要应区分 userhash 缺失和格式无效，格式说明须隐藏具体值。"""

    class _Backend:
        def read_site_cookies(self, session):
            return [{"name": "userhash", "value": "ab", "domain": ".nmbxd1.com"}]

        summarize_cookies = staticmethod(browser_login.summarize_cookies)
        userhash_from_cookies = staticmethod(browser_login.userhash_from_cookies)
        named_userhash_entries = staticmethod(browser_login.named_userhash_entries)

    text = gui.BrowserLoginDialog._jar_summary(_Backend(), object())
    assert "userhash 格式无效" in text, text
    assert "2 个字符" in text, text
    assert "缺少 userhash" not in text, text


def test_read_userhash_falls_back_to_the_whole_jar_and_says_so() -> None:
    """补充读取成功后，诊断信息应注明来源域名和路径。"""

    class _Session:
        def __init__(self) -> None:
            self.url_reads = 0
            self.all_reads = 0

        def current_url(self) -> str:
            return browser_login.LOGIN_URL

        def read_cookies(self, urls=None):
            self.url_reads += 1
            return [
                {"name": "memberUserspapapa", "value": "G%C8%8D", "domain": ".nmbxd1.com"}
            ]

        def read_all_cookies(self):
            self.all_reads += 1
            return [
                {"name": "memberUserspapapa", "value": "G%C8%8D", "domain": ".nmbxd1.com"},
                {
                    "name": "userhash",
                    "value": "D-9691%04%02ab",
                    "domain": "www.nmbxd1.com",
                    "path": "/Member",
                },
            ]

    session = _Session()
    value, note = gui.BrowserLoginDialog._read_userhash(browser_login, session)
    assert value == "D-9691%04%02ab"
    assert "补充读取" in note and "www.nmbxd1.com" in note and "/Member" in note, note
    assert session.all_reads >= 1, "按地址读取失败后应检查所有饼干"

    # 直接读取成功时应跳过补充读取，并保留空诊断。
    class _Direct(_Session):
        def read_cookies(self, urls=None):
            self.url_reads += 1
            return [{"name": "userhash", "value": "ABCDEF12", "domain": ".nmbxd1.com"}]

    direct = _Direct()
    value, note = gui.BrowserLoginDialog._read_userhash(browser_login, direct)
    assert value == "ABCDEF12"
    assert note == ""
    assert direct.all_reads == 0


def test_the_http_verdict_gets_its_own_line_and_the_log(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """站点响应应在对话框中单独显示，并同步写入运行日志。"""
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    home = f"{browser_login.COOKIE_SITE}/Member/User/Index/index.html"
    verdict = "账号没有可用的饼干"

    def fake_http(cookies, **kwargs):
        return browser_login.LeafCookie(None, verdict)

    monkeypatch.setattr(browser_login, "apply_leaf_cookie_over_http", fake_http)

    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    session.pages = {home: {"url": home, "login": False, "jump": "", "kind": "other", "ids": []}}
    session.current_url_value = home

    assert _wait_for(
        root_window, lambda: verdict in dialog.http_var.get(), timeout=10.0
    ), f"站点响应缺少验证结果：{dialog.http_var.get()!r}"
    response = dialog.http_var.get()
    assert response.startswith("页面请求："), response
    assert response.splitlines()[-1] == f"站点响应：{verdict}", response
    assert any(verdict in line for line in logged), logged


def test_try_leaf_cookie_hands_the_waiting_flag_to_the_library() -> None:
    """界面应将导航和等待登录的选项原样传给浏览器模块。"""
    seen: list[dict] = []

    class _Backend:
        @staticmethod
        def fetch_leaf_cookie(session, *, navigate=True, waiting_for_login=True):
            seen.append({"navigate": navigate, "waiting_for_login": waiting_for_login})
            return browser_login.LeafCookie(None, "", True)

    assert gui.BrowserLoginDialog._try_leaf_cookie(_Backend, object()) == (None, "", True)
    assert seen == [{"navigate": True, "waiting_for_login": True}]

    gui.BrowserLoginDialog._try_leaf_cookie(
        _Backend, object(), navigate=False, waiting_for_login=False
    )
    assert seen[-1] == {"navigate": False, "waiting_for_login": False}


class _HttpLeafBackend:
    """仅模拟 HTTP 请求所需的接口，并记录调用参数。

    默认不提供页面请求与 User-Agent 查询接口，以覆盖可选接口缺失的情况。
    """

    def __init__(self, cookies, *, value=None, detail="", error=None) -> None:
        self.cookies = list(cookies)
        self.value = value
        self.detail = detail
        self.error = error
        self.handed: list[list] = []
        self.user_agents: list[str] = []

    def read_site_cookies(self, session):
        return list(self.cookies)

    def apply_leaf_cookie_over_http(self, cookies, *, user_agent=""):
        self.handed.append(list(cookies))
        self.user_agents.append(user_agent)
        if self.error is not None:
            raise self.error
        return browser_login.LeafCookie(self.value, self.detail)

    def looks_like_userhash(self, value):
        return browser_login.looks_like_userhash(value)


def test_try_leaf_cookie_http_tries_even_a_bare_anonymous_jar() -> None:
    """只有匿名会话标识时也应尝试请求，避免仅凭 Cookie 名称判断登录状态。"""
    backend = _HttpLeafBackend([{"name": "PHPSESSID", "value": "abc123"}], detail="没权限")
    assert gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object()) == (None, "没权限")
    assert backend.handed, "仅有匿名会话时也应尝试站点请求"


def test_try_leaf_cookie_http_tries_anyway_when_the_jar_looks_logged_in() -> None:
    """模拟登录后的 Cookie 列表，验证仍会发起请求。"""
    backend = _HttpLeafBackend(
        [{"name": "PHPSESSID", "value": "abc123"}, {"name": "_uid", "value": "9527"}],
        value=FAKE_USERHASH,
    )
    assert gui.BrowserLoginDialog._try_leaf_cookie_http(
        backend, object()
    ) == (FAKE_USERHASH, "")
    assert backend.handed, "已登录时应尝试获取饼干"


def test_try_leaf_cookie_http_does_not_connect_while_the_jar_is_empty() -> None:
    """Cookie 列表为空时应跳过请求，并返回跳过原因。"""
    backend = _HttpLeafBackend([])
    assert gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object()) == (
        None,
        gui.BROWSER_HTTP_NO_COOKIES_NOTE,
    )
    assert backend.handed == [], "无饼干时应跳过站点请求"


def test_try_leaf_cookie_http_hands_the_whole_jar_over() -> None:
    """检查模拟 HTTP 后端收到的 Cookie 列表是否完整。"""
    jar = [
        {"name": "PHPSESSID", "value": "abc123"},
        {"name": "userhash", "value": FAKE_USERHASH},
    ]
    backend = _HttpLeafBackend(jar, value=FAKE_USERHASH)
    assert gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object()) == (
        FAKE_USERHASH,
        "",
    )
    assert backend.handed == [jar]


def test_try_leaf_cookie_http_rejects_a_value_that_is_not_a_userhash() -> None:
    """HTTP 返回值未通过格式检查时，应提供诊断并隐藏具体内容。"""
    secret = "这是一句人话，不是一块饼干"
    backend = _HttpLeafBackend([{"name": "a", "value": "b"}], value=secret)
    value, detail = gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object())
    assert value is None
    assert "userhash 格式无效" in detail, detail
    assert "个字符" in detail, detail
    assert secret not in detail, f"诊断不应包含返回值原文：{detail}"


def test_try_leaf_cookie_http_accepts_a_value_with_high_bytes() -> None:
    """格式检查应允许含高位字节的返回值，登录有效性由后续验证判断。"""
    value = "D-\x91\x04\x02\x12\xf8\xb8E9"
    backend = _HttpLeafBackend([{"name": "PHPSESSID", "value": "x"}], value=value)
    assert gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object()) == (value, "")


def test_try_leaf_cookie_http_admits_when_the_site_says_nothing() -> None:
    """站点未返回结果或错误说明时，仍应提示响应为空。"""
    backend = _HttpLeafBackend([{"name": "PHPSESSID", "value": "x"}])
    assert gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object()) == (
        None,
        "站点未返回饼干或错误说明。",
    )


def test_describe_value_shape_never_prints_the_value() -> None:
    """格式描述只包含字符统计和首字符类别，不得显示原值。"""
    text = gui._describe_value_shape("D-%91%04%02%12")
    assert "个字符" in text and "个非 ASCII" in text and "个百分号" in text
    assert "D-" not in text, f"格式说明不应包含返回值原文：{text}"
    assert gui._describe_value_shape("") == "0 个字符，0 个非 ASCII，0 个百分号，开头是非字母数字"


def test_jar_signature_notices_changes_and_ignores_the_order() -> None:
    """Cookie 列表签名应反映内容变化，并忽略条目顺序。"""
    one = [{"name": "PHPSESSID", "value": "a"}, {"name": "_uid", "value": "b"}]
    same_the_other_way_round = [
        {"name": "_uid", "value": "b"},
        {"name": "PHPSESSID", "value": "a"},
    ]
    assert gui._jar_signature(one) == gui._jar_signature(same_the_other_way_round)
    assert gui._jar_signature([]) == ()
    assert gui._jar_signature(one) != gui._jar_signature(
        [{"name": "PHPSESSID", "value": "a"}, {"name": "_uid", "value": "c"}]
    )
    assert gui._jar_signature(one) != gui._jar_signature(
        [{"name": "PHPSESSID", "value": "a"}, {"name": "_uid", "value": "b"}, {"name": "x", "value": "y"}]
    )
    # 忽略非字典条目。
    assert gui._jar_signature([None, "x", {"name": "a", "value": "b"}]) == (("a", "b"),)


def test_try_leaf_cookie_http_turns_a_crash_into_one_readable_line() -> None:
    """请求异常应返回可读的诊断信息，保留后续重试机会。"""
    backend = _HttpLeafBackend(
        [{"name": "a", "value": "b"}], error=RuntimeError("连接被重置")
    )
    value, detail = gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object())
    assert value is None
    assert "站点请求失败" in detail, detail
    assert "连接被重置" in detail, detail


class _PageFetchBackend(_HttpLeafBackend):
    """在 HTTP 替身上补充页面请求与 User-Agent 接口，用于验证请求顺序和失败处理。"""

    def __init__(
        self,
        cookies,
        *,
        page_value=None,
        page_detail="",
        page_error=None,
        user_agent="",
        **kwargs,
    ) -> None:
        super().__init__(cookies, **kwargs)
        self.page_value = page_value
        self.page_detail = page_detail
        self.page_error = page_error
        self.user_agent = user_agent
        self.page_calls = 0

    def read_user_agent(self, session):
        return self.user_agent

    def apply_leaf_cookie_in_browser(self, session):
        self.page_calls += 1
        if self.page_error is not None:
            raise self.page_error
        return browser_login.LeafCookie(self.page_value, self.page_detail)


def test_page_fetch_wins_before_the_http_replay_is_bothered() -> None:
    """页面请求成功后应跳过额外的 HTTP 请求。"""
    jar = [{"name": "PHPSESSID", "value": "abc", "domain": ".nmbxd1.com"}]
    backend = _PageFetchBackend(jar, page_value=FAKE_USERHASH, user_agent="Edg/999")
    value, note = gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object())
    assert value == FAKE_USERHASH
    assert note == ""
    assert backend.page_calls == 1
    assert backend.handed == [], "页面请求成功后不应继续发送 HTTP 请求"


def test_page_fetch_failure_falls_back_to_http_replay_with_the_browsers_ua() -> None:
    """页面请求失败后，应检查 HTTP 后备请求及其 User-Agent 参数。"""
    jar = [{"name": "PHPSESSID", "value": "abc", "domain": ".nmbxd1.com"}]
    ua = "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Edg/124.0.0.0"
    backend = _PageFetchBackend(
        jar,
        page_detail="查看饼干列表时返回了登录页。请在当前窗口重新登录。",
        value=FAKE_USERHASH,
        user_agent=ua,
    )
    value, note = gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object())
    assert value == FAKE_USERHASH
    assert note == "", "后备请求成功后不应显示先前的错误"
    assert backend.user_agents == [ua]


def test_skipped_site_check_is_not_a_site_response() -> None:
    """页面未就绪且没有饼干时，跳过验证的原因来自本地。"""
    backend = _PageFetchBackend([], page_detail="页面正在加载。")
    value, note = gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object())
    assert value is None
    assert backend.handed == []
    assert note == f"页面请求：页面正在加载。\n{gui.BROWSER_HTTP_NO_COOKIES_NOTE}"


def test_both_leaf_paths_failing_shows_the_whole_picture() -> None:
    """两次请求均失败时，诊断应保留各自的响应，便于区分失败原因。"""
    jar = [{"name": "PHPSESSID", "value": "abc", "domain": ".nmbxd1.com"}]
    backend = _PageFetchBackend(
        jar,
        page_detail="暂时无法加载饼干列表。请等待页面加载完成后重试。",
        detail="登录请求失败。请检查网络连接后重试。",
    )
    value, note = gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object())
    assert value is None
    assert note == (
        "页面请求：暂时无法加载饼干列表。请等待页面加载完成后重试。\n"
        "站点响应：登录请求失败。请检查网络连接后重试。"
    ), note


def test_page_fetch_shape_mismatch_is_written_not_swallowed() -> None:
    """页面返回值格式无效时应隐藏原值，继续 HTTP 请求并保留两次诊断。"""
    secret = "模拟无效的返回值"
    jar = [{"name": "PHPSESSID", "value": "abc", "domain": ".nmbxd1.com"}]
    backend = _PageFetchBackend(jar, page_value=secret, detail="站点未响应。")
    value, note = gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object())
    assert value is None
    assert "页面返回的 userhash 格式无效" in note, note
    assert secret not in note, "诊断中不能包含原值"
    assert backend.handed == [jar], "页面返回值格式无效后应继续尝试 HTTP 请求"
    assert "站点响应：站点未响应。" in note, note


def test_page_fetch_crash_becomes_a_line_and_http_still_runs() -> None:
    """页面请求抛出异常时应记录原因，并继续尝试 HTTP 请求。"""
    jar = [{"name": "PHPSESSID", "value": "abc", "domain": ".nmbxd1.com"}]
    backend = _PageFetchBackend(jar, page_error=RuntimeError("连接断了"), value=FAKE_USERHASH)
    value, note = gui.BrowserLoginDialog._try_leaf_cookie_http(backend, object())
    assert value == FAKE_USERHASH
    assert backend.user_agents == [""], "无法获取浏览器标识时应使用客户端默认值"


def test_joined_leaf_notes_only_joins_when_both_have_something_to_say() -> None:
    """仅一项诊断有内容时应原样返回，省略额外前缀。"""
    assert gui._joined_leaf_notes("", "乙") == "乙"
    assert gui._joined_leaf_notes("甲", "") == "甲"
    assert gui._joined_leaf_notes("甲", "乙") == "甲\n站点响应：乙"
    assert gui._joined_leaf_notes("甲。", "站点请求失败：乙") == "甲。\n站点请求失败：乙"


def test_combined_login_diagnostics_keep_labels_and_line_breaks() -> None:
    """两次请求都失败时，超时详情应各显示一条诊断。"""
    dialog = object.__new__(gui.BrowserLoginDialog)
    note = "页面请求：页面正在加载。\n站点响应：连接失败。"
    dialog._http_note = note
    for jar in ("", "浏览器饼干：尚未登录。"):
        dialog._jar_note = jar
        diagnosis = dialog._diagnosis()
        assert diagnosis == (f"{jar}\n{note}" if jar else note)
        text = dialog._timeout_message([note], diagnosis)
        assert text.count(note) == 1
        assert "站点响应：页面请求：" not in text
        assert dialog._append_diagnosis(text, diagnosis) == text


def test_the_timeout_message_carries_the_diagnosis_too() -> None:
    """超时详情应同时保留尝试步骤、Cookie 状态和站点响应。"""
    timeout = gui.BrowserLoginDialog._timeout_message
    jar = "浏览器饼干：PHPSESSID（缺少 userhash）。"
    response = "站点未确认登录。\n请重新登录！"
    diagnosis = f"{jar}\n站点响应：{response}"
    text = timeout([jar, response], diagnosis)
    assert text.startswith("登录超时")
    assert text.partition("\n")[2] == f"检查记录：\n① {jar}\n② 站点响应：{response}"

    # 只有一步时省略序号，保留诊断。
    one = timeout([jar], diagnosis)
    assert one.partition("\n")[2] == f"检查结果：{jar}\n站点响应：{response}"

    # 没有尝试记录时仍应保留诊断。
    assert timeout([], diagnosis).partition("\n")[2] == diagnosis
    assert "\n" not in timeout([], "")


def test_http_leaf_cookie_rescues_a_tab_parked_on_the_login_form(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """模拟页面仍显示登录表单但登录状态已更新的情况，验证程序不会改变当前页面。"""
    dialog = open_dialog()
    login_url = browser_login.LOGIN_URL
    handed: list[list] = []

    def fake_http(cookies, **kwargs):
        handed.append(list(cookies))
        return browser_login.LeafCookie(FAKE_USERHASH, "")

    monkeypatch.setattr(browser_login, "apply_leaf_cookie_over_http", fake_http)

    def ready() -> bool:
        for session in _dialog_sessions():
            session.pages = {
                login_url: {
                    "url": login_url,
                    "login": True,
                    "jump": "",
                    "kind": "login",
                    "ids": [],
                }
            }
            session.cookies = [
                {"name": "PHPSESSID", "value": "abc123"},
                # 模拟登录完成后的会话状态。
                {"name": "_uid", "value": "9527"},
            ]
        return dialog.userhash is not None

    assert _wait_for(root_window, ready), "页面仍在登录页时未识别已有登录状态"
    session = _dialog_sessions()[0]
    assert handed, "站点请求未收到浏览器饼干"
    aside = [url for url in session.navigations if url != login_url]
    assert aside == [], f"发送站点请求时不应切换页面：{aside}"
    assert dialog.userhash == FAKE_USERHASH
    assert _wait_for(root_window, lambda: not dialog.winfo_exists())


def test_http_leaf_cookie_detail_reaches_the_timeout_message(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """首轮跳过验证，下一轮收到站点响应后，超时详情只显示实际响应。"""
    monkeypatch.setattr(gui, "BROWSER_LOGIN_TIMEOUT", 3.0)
    # 关闭额外等待轮次，避免延长文案测试。
    monkeypatch.setattr(gui, "BROWSER_LOGIN_EXTRA_ROUNDS", 0)
    home = f"{browser_login.COOKIE_SITE}/Member/User/Index/index.html"
    pages = {home: {"url": home, "login": False, "jump": "", "kind": "other", "ids": []}}
    marker = "当前饼干已过期"
    skipped = gui.BROWSER_HTTP_NO_COOKIES_NOTE
    logged: list[str] = []

    monkeypatch.setattr(
        browser_login,
        "apply_leaf_cookie_over_http",
        lambda cookies, **kwargs: browser_login.LeafCookie(None, marker),
    )

    # 先等到没有饼干的轮询完成，再更新模拟会话，消除启动时序对结果的影响。
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    assert _wait_for(root_window, lambda: any(skipped in line for line in logged)), logged
    assert not dialog._http_note and not dialog.http_var.get()
    session = _dialog_sessions()[0]
    session.cookies = [
        {"name": "PHPSESSID", "value": "abc123"},
        {"name": "memberUserspapapa", "value": "logged-in"},
    ]
    session.pages = pages
    session.current_url_value = home
    assert _wait_for(
        root_window, lambda: "登录超时" in dialog.status_var.get(), timeout=15.0
    )
    assert marker not in dialog.status_var.get()
    status = dialog.failure
    assert status.count(marker) == 1, status
    assert status.count("站点响应：") == 1, status
    assert status.count("浏览器饼干：") == 1, status
    assert status.count("页面请求：") == 1, status
    assert "未检测到 X 岛饼干。" not in status, status
    assert skipped not in status, status
    assert all(f"站点响应：{skipped}" not in line for line in logged), logged
    assert "。；" not in status and "\n\n" not in status
    # 按实际尝试顺序，站点响应应排在浏览器诊断之后。
    assert status.index(marker) > status.index("userhash"), status


def test_the_http_path_is_throttled_by_time_not_by_the_jar(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """Cookie 未变时应限制请求频率，发生变化时应立即重试。"""
    monkeypatch.setattr(gui, "BROWSER_LEAF_HTTP_SECONDS", 30.0)
    open_dialog()
    home = f"{browser_login.COOKIE_SITE}/Member/User/Index/index.html"
    calls: list[list] = []

    def fake_http(cookies, **kwargs):
        calls.append(list(cookies))
        return browser_login.LeafCookie(None, "账号没有可用的饼干")

    monkeypatch.setattr(browser_login, "apply_leaf_cookie_over_http", fake_http)

    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [
        {"name": "PHPSESSID", "value": "abc123"},
        {"name": "memberUserspapapa", "value": "logged-in"},
    ]
    session.pages = {home: {"url": home, "login": False, "jump": "", "kind": "other", "ids": []}}
    session.current_url_value = home

    assert _wait_for(root_window, lambda: bool(calls), timeout=10.0), "首次轮询未发起站点请求"
    # 测试每 0.15 秒轮询一次。1 秒内可覆盖多次轮询，但尚未达到 30 秒的重试间隔。
    _pump(root_window, 1.0)
    assert len(calls) == 1, f"限流期间共发起 {len(calls)} 次站点请求"

    # 模拟登录状态变化，无需等待重试间隔结束。
    session.cookies = [
        {"name": "PHPSESSID", "value": "abc123"},
        {"name": "memberUserspapapa", "value": "logged-in-for-real"},
    ]
    assert _wait_for(root_window, lambda: len(calls) >= 2, timeout=10.0), "饼干变化后未重试站点请求"


def test_the_http_path_keeps_trying_even_when_nothing_changes(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """Cookie 保持不变时，重试间隔到期后仍应再次请求。"""
    monkeypatch.setattr(gui, "BROWSER_LEAF_HTTP_SECONDS", 0.05)
    open_dialog()
    home = f"{browser_login.COOKIE_SITE}/Member/User/Index/index.html"
    calls: list[list] = []

    def fake_http(cookies, **kwargs):
        calls.append(list(cookies))
        return browser_login.LeafCookie(None, "账号没有可用的饼干")

    monkeypatch.setattr(browser_login, "apply_leaf_cookie_over_http", fake_http)

    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [
        {"name": "PHPSESSID", "value": "abc123"},
        {"name": "memberUserspapapa", "value": "logged-in"},
    ]
    session.pages = {home: {"url": home, "login": False, "jump": "", "kind": "other", "ids": []}}
    session.current_url_value = home

    assert _wait_for(root_window, lambda: len(calls) >= 3, timeout=10.0), (
        f"饼干未变化时也应定期重试，实际仅请求 {len(calls)} 次"
    )
    # 确认各次请求使用相同数据，排除内容变化触发重试的可能。
    assert all(cookies == calls[0] for cookies in calls), calls


def test_waiting_status_says_how_long_and_which_window_counts() -> None:
    """没有窗口号时不显示占位符，等待时长与操作说明分开。"""
    text = gui._waiting_status(42)
    assert "42 秒" in text
    assert "独立浏览器窗口" in text
    assert "窗口号" not in text
    stamped = gui._waiting_status(42, "3F7A")
    assert "窗口号 3F7A" in stamped and "42 秒" in stamped
    assert gui._waiting_status(15, "3F7A", "Chrome") == (
        "等待登录 · Chrome · 窗口号 3F7A · 已等待 15 秒"
    )
    assert "核对底部的窗口号" in gui.BROWSER_INTRO
    assert "日常浏览器" in gui.BROWSER_INTRO and "自动返回" in gui.BROWSER_INTRO
    assert len(stamped) < 40
    assert "userhash" not in stamped + gui.BROWSER_INTRO + gui.BROWSER_PASTE_NUDGE


def test_long_wait_keeps_telling_the_user_how_long_and_where_to_log_in(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """切换到备用浏览器后，等待状态应保留实际浏览器名称和窗口号。"""
    original_start = browser_login.LoginBrowser.start

    def start_with_fallback(browser):
        original_start(browser)
        browser.info = browser_login.BrowserInfo(name="Chrome", path="chrome.exe")

    monkeypatch.setattr(browser_login.LoginBrowser, "start", start_with_fallback)
    monkeypatch.setattr(gui, "BROWSER_PROGRESS_SECONDS", 0.05)
    dialog = open_dialog()

    assert _wait_for(root_window, lambda: "已等待" in dialog.status_var.get())
    status = dialog.status_var.get()
    assert status.startswith("等待登录 · Chrome · "), status
    assert f"窗口号 {dialog._stamp}" in status
    dialog._on_cancel()


def test_a_two_minute_wait_points_at_the_paste_button(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """长时间未登录时提示核对窗口和重试，避免猜测失败原因。"""
    monkeypatch.setattr(gui, "BROWSER_PASTE_NUDGE_SECONDS", 0.2)
    monkeypatch.setattr(gui, "BROWSER_PROGRESS_SECONDS", 0.05)
    dialog = open_dialog()

    assert _wait_for(root_window, lambda: dialog._paste_nudges >= 1, timeout=10.0)
    hint = dialog.tip_var.get()
    assert "窗口号" in hint and "重新登录" in hint
    assert "我的饼干" in hint
    assert "userhash" not in hint and "多半" not in hint
    assert str(dialog.paste_button.cget("text")) == gui.BROWSER_PASTE_BUTTON_TEXT
    assert str(dialog.paste_button.cget("style")) == "Secondary.TButton"
    # 多轮等待只显示一次提醒。
    _pump(root_window, 0.5)
    assert dialog._paste_nudges == 1, "粘贴提醒应只显示一次"
    dialog._on_cancel()


def test_timeout_message_explains_which_browser_counts(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """登录超时后应允许重试，并提示重新打开浏览器或粘贴饼干登录。"""
    monkeypatch.setattr(gui, "BROWSER_LOGIN_TIMEOUT", 0.3)
    dialog = open_dialog()

    assert _wait_for(root_window, lambda: "登录超时" in dialog.status_var.get())
    assert "重新打开浏览器" in dialog.tip_var.get()
    assert "直接粘贴饼干登录" in dialog.tip_var.get()
    assert str(dialog.retry_button.cget("state")) == "normal"
    dialog._on_cancel()


def test_no_browser_installed_gets_a_readable_message(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """未找到可用浏览器时应说明支持范围，保留重试和粘贴登录选项。"""
    monkeypatch.setattr(browser_login, "find_browser", lambda explicit=None, env=None: None)
    dialog = open_dialog()

    assert _wait_for(root_window, lambda: "未找到可用的浏览器" in dialog.status_var.get())
    assert gui.BROWSER_SUPPORT in dialog.status_var.get()
    assert "直接粘贴饼干登录" in dialog.tip_var.get()
    assert dialog.winfo_exists()
    assert str(dialog.retry_button.cget("state")) == "normal"
    assert not browser_shim.processes
    dialog._on_cancel()


def test_browser_that_dies_at_once_reports_a_readable_error(
    root_window, install_browser_shim, open_dialog
):
    """浏览器启动后立即退出时，对话框应显示可读的错误提示。"""
    install_browser_shim(exit_immediately=True)
    dialog = open_dialog()

    assert _wait_for(root_window, lambda: "打开浏览器失败" in dialog.status_var.get())
    assert "刚起来就退出了" in dialog.failure
    assert "直接粘贴饼干登录" in dialog.tip_var.get()
    assert dialog.winfo_exists()
    assert str(dialog.retry_button.cget("state")) == "normal"
    dialog._on_cancel()


def test_start_is_public_and_repeated_calls_open_only_one_browser(
    root_window, browser_shim, open_dialog
):
    """手动启动与构造函数安排的延迟调用同时发生时，也应只启动一次。"""
    dialog = open_dialog()
    assert callable(dialog.start)
    dialog.start()
    dialog.start()

    assert _wait_for(root_window, lambda: "等待登录" in dialog.status_var.get())
    _pump(root_window, 0.2)
    assert len(browser_shim.processes) == 1
    # 只统计对话框建立的 WebSocket 会话。
    assert len(_dialog_sessions()) == 1
    dialog._on_cancel()


def test_login_dialog_button_opens_the_browser_dialog_and_takes_the_result(
    root_window, monkeypatch, artifacts_dir
):
    """登录窗口应能打开浏览器登录对话框并接收其返回值。"""
    monkeypatch.setattr(gui.LoginDialog, "_load_form", lambda self: None)  # 隔离网络请求
    monkeypatch.setattr(gui, "BrowserLoginDialog", _StubBrowserLoginDialog)
    login = gui.LoginDialog(
        root_window, XdaoClient(), AppSettings(_path=Path(artifacts_dir) / "config.json")
    )
    try:
        assert str(login.browser_button.cget("text")) == "用浏览器登录"
        login._open_browser_login()  # 模拟点击登录按钮
        assert login.userhash == FAKE_USERHASH
        assert not login.winfo_exists()
    finally:
        if login.winfo_exists():
            login.destroy()


class _StubBrowserLoginDialog(tk.Toplevel):
    """模拟成功登录并自动关闭的对话框，用于验证父窗口如何处理结果。"""

    def __init__(self, master, client, settings=None, log=None) -> None:
        super().__init__(master)
        self.client = client
        self.settings = settings
        self.log = log  # 与实际对话框的日志回调参数保持一致
        self.userhash: str | None = FAKE_USERHASH
        self.after(10, self.destroy)

    def start(self) -> None:
        pass


def test_errors_while_reading_cookies_land_in_the_dialog(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """读取失败达到上限时，对话框应显示错误并允许重试。"""
    monkeypatch.setattr(gui, "BROWSER_READ_RETRY_LIMIT", 1)
    dialog = open_dialog()

    def failed() -> bool:
        for session in _dialog_sessions():
            session.read_error = browser_login.BrowserLoginError("调试连接断了")
        return "无法读取浏览器登录状态" in dialog.status_var.get()

    assert _wait_for(root_window, failed), "登录窗口未显示错误信息"
    assert "调试连接断了" in dialog.failure
    assert dialog.winfo_exists(), "读取饼干失败后应保留登录窗口"
    assert str(dialog.retry_button.cget("state")) == "normal"
    dialog._on_cancel()


# ---------- CDP 会话接口检查 ----------


def _session_methods_used_by_library() -> set[str]:
    """仅收集 ``session.method(...)`` 形式的直接调用，上下文管理协议另行检查。"""
    tree = ast.parse(Path(browser_login.__file__).read_text(encoding="utf-8"))
    used: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "session"
        ):
            used.add(func.attr)
    return used


def test_the_run_log_keeps_a_live_witness_line(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """轮询日志应包含前次耗时和各上下文中的 Cookie 名称，并隐藏具体值。"""
    monkeypatch.setattr(gui, "BROWSER_WITNESS_SECONDS", 0.2)
    monkeypatch.setattr(
        browser_login,
        "browser_jar_witness",
        lambda browser_ws_url, **kwargs: (
            "默认=PHPSESSID、memberUserspapapa｜上下文2c8811=PHPSESSID"
            "｜页=第1扇（上下文2c8811）https://www.nmbxd1.com/Member/User/Index/login.html"
        ),
    )
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: any("轮询诊断：" in line for line in logged),
        timeout=15.0,
    ), f"运行日志缺少轮询诊断：{logged}"
    line = next(text for text in logged if "轮询诊断：" in text)
    assert "前次轮询耗时" in line, line
    assert "默认=PHPSESSID、memberUserspapapa" in line, line
    assert "上下文2c8811=PHPSESSID" in line, line
    assert "abc123" not in line, "轮询诊断不应包含饼干值"
    dialog._on_cancel()


def test_the_page_storage_path_is_tried_once_the_page_is_not_the_login_page(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """登录页上应跳过页面存储检查，离开登录页后应在提示中标明模拟结果来源。"""
    asked: list[str] = []

    def fake_storage(session):  # noqa: ANN001
        asked.append(session.current_url())
        return "D-9691%04%02abc"

    monkeypatch.setattr(browser_login, "userhash_from_page_storage", fake_storage)
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    login_url = f"{browser_login.COOKIE_SITE}/Member/User/Index/login.html"
    session.current_url_value = login_url
    assert not _wait_for(
        root_window, lambda: bool(asked), timeout=3.0
    ), "登录页不应读取本地存储"
    session.current_url_value = f"{browser_login.COOKIE_SITE}/Member/User/Index/index.html"
    assert _wait_for(root_window, lambda: bool(asked), timeout=15.0), "离开登录页后未检查本地存储"
    assert _wait_for(
        root_window,
        lambda: "本地存储" in dialog.hint_var.get(),
        timeout=15.0,
    ), f"提示未注明饼干来自本地存储：{dialog.hint_var.get()!r}"
    dialog._on_cancel()


def test_the_dump_is_written_early_when_the_page_is_past_the_login(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """离开登录页后仍未检测到登录信息时，应在超时前保存诊断摘要并显示路径。"""
    monkeypatch.setattr(gui, "BROWSER_EARLY_DUMP_SECONDS", 0.1)
    dump_path = Path(tempfile.gettempdir()) / "xdao-登录诊断-提前保存.json"
    monkeypatch.setattr(browser_login, "write_jar_dump", lambda data, *, stamp: dump_path)
    dumps: list[str | None] = []
    real_dump = gui.BrowserLoginDialog._write_jar_dump

    def spy(backend, session, browser, stamp, jar_path):  # noqa: ANN001
        result = real_dump(backend, session, browser, stamp, jar_path)
        dumps.append(result)
        return result

    monkeypatch.setattr(gui.BrowserLoginDialog, "_write_jar_dump", staticmethod(spy))
    lines: list[str] = []
    dialog = open_dialog(log=lines.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    session.current_url_value = f"{browser_login.COOKIE_SITE}/Member/User/Index/index.html"

    def where() -> str:
        return (
            f"提示={dialog.hint_var.get()!r} 落盘调用={dumps!r} "
            f"导航={session.navigations!r} 地址={session.current_url_value!r} "
            f"日志={lines!r}"
        )

    assert _wait_for(
        root_window,
        lambda: "登录诊断摘要已保存至" in dialog.hint_var.get(),
        timeout=15.0,
    ), f"未提前保存诊断摘要：{where()}"
    assert str(dump_path) in dialog.hint_var.get(), where()
    # 同一轮内的后续消息可能覆盖 hint_var，运行日志也需保留摘要路径。
    assert _wait_for(
        root_window,
        lambda: any("登录诊断摘要已保存至" in line for line in lines),
        timeout=5.0,
    ), f"运行日志缺少诊断摘要路径：{where()}"
    dialog._on_cancel()


def test_the_jar_path_is_corrected_from_the_process_command_line(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """诊断应以浏览器进程实际使用的资料目录为准，确保目录名与完整路径一致。"""
    seen: list[dict[str, object]] = []

    def fake_forensics(session, jar_tag="", link_tag="", **kwargs):  # noqa: ANN001
        seen.append({"jar_tag": jar_tag, **kwargs})
        return "挂=…｜罐路径=" + str(kwargs.get("jar_path", ""))

    monkeypatch.setattr(browser_login, "jar_forensics", fake_forensics)
    real_path = str(Path(tempfile.gettempdir()) / "xdao-export-browser-profile-9911")
    monkeypatch.setattr(browser_login, "profile_of_process", lambda pid, **kwargs: real_path)
    logged: list[str] = []
    dialog = open_dialog(log=logged.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    assert _wait_for(
        root_window,
        lambda: any(line.startswith("登录诊断：") for line in logged),
        timeout=15.0,
    ), f"运行日志缺少登录诊断：{logged}"
    paths = [str(item.get("jar_path", "")) for item in seen]
    assert paths and all(path == real_path for path in paths), f"配置路径与浏览器实际路径不符：{paths}"
    tags = [str(item.get("jar_tag", "")) for item in seen]
    assert tags and all(tag == Path(real_path).name for tag in tags), f"配置目录名与浏览器实际目录不符：{tags}"
    dialog._on_cancel()


def test_the_stale_cookie_verdict_also_goes_into_the_run_log(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """登录验证未通过时，运行日志应保留具体原因，对话框保持打开。"""
    monkeypatch.setattr(
        gui, "verify_userhash_live", lambda client, value: gui.BROWSER_STALE_COOKIE_MESSAGE
    )
    lines: list[str] = []
    dialog = open_dialog(log=lines.append)

    def saw_it() -> bool:
        for session in _dialog_sessions():
            session.cookies = [{"name": "userhash", "value": FAKE_USERHASH}]
        return any("登录验证：" in line for line in lines)

    assert _wait_for(root_window, saw_it, timeout=15.0), f"运行日志缺少饼干验证结果：{lines!r}"
    assert any(
        gui.BROWSER_STALE_COOKIE_MESSAGE in line for line in lines
    ), f"运行日志缺少饼干失效提示：{lines!r}"
    # 对话框还应显示验证状态，避免用户误以为程序仍在等待登录。
    assert _wait_for(
        root_window,
        lambda: "登录验证未通过" in dialog.hint_var.get(),
        timeout=5.0,
    ), f"未显示登录验证失败提示：{dialog.hint_var.get()!r}"
    assert dialog.winfo_exists(), "验证失败后应保留登录窗口"
    dialog._on_cancel()


def test_closing_the_window_before_the_timeout_still_leaves_the_jar_dump(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """超时前关闭窗口也应保存匿名诊断摘要，并将路径写入运行日志。"""
    dump_path = Path(tempfile.gettempdir()) / "xdao-登录诊断-关闭窗口.json"
    monkeypatch.setattr(browser_login, "write_jar_dump", lambda data, *, stamp: dump_path)
    real_dump = gui.BrowserLoginDialog._write_jar_dump
    calls: list[tuple[str, str]] = []

    def spy(backend, session, browser, stamp, jar_path):  # noqa: ANN001
        calls.append((str(stamp), str(jar_path)))
        return real_dump(backend, session, browser, stamp, jar_path)

    monkeypatch.setattr(gui.BrowserLoginDialog, "_write_jar_dump", staticmethod(spy))
    lines: list[str] = []
    dialog = open_dialog(log=lines.append)
    assert _wait_for(root_window, lambda: bool(_dialog_sessions())), "未建立浏览器会话"
    session = _dialog_sessions()[0]
    session.cookies = [{"name": "PHPSESSID", "value": "abc123"}]
    _pump(root_window, 0.5)
    dialog._on_cancel()
    assert calls, "关闭窗口前未保存诊断摘要"
    assert calls[-1][0] == dialog._stamp, "保存接口应保留兼容参数 stamp"
    joined = "\n".join(lines)
    assert "登录诊断摘要已保存至" in joined and str(dump_path) in joined, (
        f"运行日志中缺少诊断摘要路径：{lines!r}"
    )


def test_the_whole_browser_jar_is_carried_before_verifying(
    root_window, browser_shim, open_dialog, monkeypatch
):
    """验证登录时，模拟客户端应收到站点会话信息，日志应记录条目数。"""
    client = XdaoClient()
    seen: list[list[dict]] = []
    real_import = client.import_cookies

    def spy(items):  # noqa: ANN001
        seen.append([item for item in items])
        return real_import(items)

    monkeypatch.setattr(client, "import_cookies", spy)
    lines: list[str] = []
    dialog = open_dialog(client_for_dialog=client, log=lines.append)

    def landed() -> bool:
        for session in _dialog_sessions():
            session.cookies = [
                {"name": "userhash", "value": FAKE_USERHASH, "domain": ".nmbxd1.com", "path": "/"},
                {
                    "name": "PHPSESSID",
                    "value": "9t9er8js904bjbq191piiltf07",
                    "domain": "www.nmbxd1.com",
                    "path": "/",
                },
                {
                    "name": "memberUserspapapa",
                    "value": "%F8O%E0%92%8DRx",
                    "domain": "www.nmbxd1.com",
                    "path": "/",
                },
            ]
        return bool(seen)

    assert _wait_for(root_window, landed, timeout=15.0), "验证前未导入站点会话信息"
    names = {str(item.get("name")) for item in seen[0]}
    assert {"PHPSESSID", "memberUserspapapa"} <= names, f"导入的会话饼干不完整：{seen[0]!r}"
    jar = {(cookie.name, cookie.domain) for cookie in client._jar}
    assert ("PHPSESSID", "www.nmbxd1.com") in jar, f"客户端缺少导入的会话饼干：{jar!r}"
    assert _wait_for(
        root_window,
        lambda: any("项站点会话信息" in line for line in lines),
        timeout=5.0,
    ), f"运行日志缺少会话导入记录：{lines!r}"
    try:
        dialog._on_cancel()
    except tk.TclError:  # pragma: no cover - 登录成功后窗口已关闭
        pass


def test_fake_session_covers_every_method_the_library_calls_on_a_session():
    """会话替身应支持浏览器模块调用的所有方法及上下文管理协议。"""
    used = _session_methods_used_by_library()
    # 用已知方法确认语法树匹配仍然有效。
    assert {"call", "current_url", "evaluate", "read_cookies"} <= used, used
    missing = sorted(name for name in used if not callable(getattr(_FakeSession, name, None)))
    assert not missing, f"模拟会话缺少被调用的方法：{missing}"
    assert hasattr(_FakeSession, "__enter__") and hasattr(_FakeSession, "__exit__")


def test_library_does_not_open_its_own_session_while_starting_the_browser(
    browser_shim, monkeypatch, tmp_path
):
    """CDP 会话由界面层管理，``LoginBrowser.start()`` 只负责启动浏览器。"""
    opened: list[str] = []
    monkeypatch.setattr(
        browser_login, "CDPSession", lambda *args, **kwargs: opened.append("opened")
    )
    browser = browser_login.LoginBrowser(
        browser_login.BrowserInfo(name="Fake", path="fake-browser.exe"),
        Path(tmp_path) / "profile",
    )
    browser.start()
    assert opened == [], "启动浏览器时不应额外创建 CDP 会话"
    browser.stop()

# ---------- 登录对话框主线程轮询的异常处理 ----------


class _Value:
    def __init__(self, value="") -> None:
        self._value = value

    def get(self):  # noqa: ANN201
        return self._value

    def set(self, value):  # noqa: ANN001, ANN201
        self._value = value


class _Button:
    def __init__(self) -> None:
        self.state = "disabled"
        self.text = ""

    def config(self, **kwargs) -> None:
        if "state" in kwargs:
            self.state = kwargs["state"]
        if "text" in kwargs:
            self.text = kwargs["text"]


class _PollDialog:
    """仅初始化 ``BrowserLoginDialog._poll()`` 所需的属性。"""

    def __init__(self, messages, *, log=None, closing: bool = False, client=None) -> None:
        import queue as _queue

        dialog = object.__new__(gui.BrowserLoginDialog)
        dialog._queue = _queue.Queue()
        for item in messages:
            dialog._queue.put(item)
        dialog._ui_job = "旧的 after 令牌"
        dialog._closing = closing
        dialog._paste_nudges = 0
        dialog.status_var = _Value()
        dialog.tip_var = _Value()
        dialog.failure = ""
        dialog._log = log
        dialog.client = client or _ImportClient()
        dialog.retry_button = _Button()
        dialog.paste_button = _Button()
        dialog.scheduled = []
        dialog.shut_down = []
        dialog.destroyed = []
        dialog.notes = {}
        dialog._set_status = lambda text: dialog.status_var.set(text)
        dialog._set_browser_note = lambda text: dialog.notes.__setitem__("browser", text)
        dialog._set_hint = lambda text: dialog.notes.__setitem__("hint", text)
        dialog._set_http_note = lambda text: dialog.notes.__setitem__("http", text)
        dialog._diagnosis = lambda: "诊断内容。"
        dialog._shutdown = lambda: dialog.shut_down.append(True)
        dialog.destroy = lambda: dialog.destroyed.append(True)
        dialog.after = lambda delay, func: dialog.scheduled.append(delay)
        self.dialog = dialog

    def run(self):
        gui.BrowserLoginDialog._poll(self.dialog)
        return self.dialog


class _ImportClient:
    def __init__(self, value: str = "新的饼干", error: Exception | None = None) -> None:
        self.value = value
        self.error = error
        self.imported: list[str] = []

    def import_userhash(self, value: str) -> str:
        self.imported.append(value)
        if self.error is not None:
            raise self.error
        return self.value


def test_login_poll_reports_a_cookie_it_cannot_apply() -> None:
    """失败时保留错误详情并允许重试。"""
    client = _ImportClient(error=ValueError("格式不对"))
    dialog = _PollDialog([("ok", "坏饼干")], client=client).run()

    assert dialog.status_var.get() == "无法应用登录饼干。"
    assert "格式不对" in dialog.failure
    assert str(dialog.retry_button.state) == "normal"
    assert dialog.destroyed == [], "设置失败后应保留窗口以便重试"
    assert dialog.scheduled, "窗口保持打开时应继续安排轮询"


def test_login_poll_shuts_the_browser_down_before_closing() -> None:
    dialog = _PollDialog([("ok", "好饼干")], client=_ImportClient("好饼干")).run()

    assert dialog.shut_down == [True]
    assert dialog.destroyed == [True]
    assert dialog.scheduled == [], "登录成功后应停止轮询"


def test_login_poll_survives_a_broken_run_log() -> None:
    """写入运行日志失败时，登录流程应能继续。"""
    calls: list[str] = []

    def broken(message: str) -> None:
        calls.append(message)
        raise RuntimeError("日志盘满了")

    dialog = _PollDialog([("forensics", "对账一行"), ("census", "普查一行")], log=broken).run()

    assert calls == ["登录诊断：对账一行", "普查一行"]
    assert dialog.status_var.get() == "", "诊断消息应只写入日志，不应更新状态栏"


def test_login_poll_survives_a_destroyed_paste_button() -> None:
    """提示到达时按钮可能已销毁，更新样式失败不应中断轮询。"""
    import tkinter as tk

    dialog = _PollDialog([("paste_nudge", "")]).dialog

    def boom(**kwargs):
        raise tk.TclError("窗口已经销毁")

    dialog.paste_button.config = boom
    gui.BrowserLoginDialog._poll(dialog)

    assert dialog._paste_nudges == 1
    assert dialog.tip_var.get() == gui.BROWSER_PASTE_NUDGE


def test_login_poll_says_the_browser_window_was_closed() -> None:
    dialog = _PollDialog([("browser_closed", "")]).run()

    assert "浏览器窗口已关闭" in dialog.status_var.get()
    assert dialog.failure == "浏览器窗口已关闭，登录未完成。\n诊断内容。"


def test_login_poll_writes_other_errors_into_the_failure_line() -> None:
    dialog = _PollDialog([("fail", "读不到调试端口")]).run()

    assert dialog.status_var.get() == "读不到调试端口"
    assert dialog.failure == "读不到调试端口\n诊断内容。"
    assert str(dialog.retry_button.state) == "normal"


def test_login_poll_appends_only_missing_diagnostics() -> None:
    dialog = _PollDialog([("error", "登录超时。\n检查结果：诊断内容。")]).run()
    assert dialog.failure == "登录超时。\n检查结果：诊断内容。"
    assert dialog.status_var.get() == "登录超时。"

    pending = _PollDialog([("error", "登录未完成。")])
    pending.dialog._diagnosis = lambda: ""
    assert pending.run().failure == "登录未完成。"


def test_login_poll_does_not_schedule_after_the_window_is_closing() -> None:
    dialog = _PollDialog([], closing=True).run()

    assert dialog.scheduled == []


def test_login_details_are_collapsed_and_bounded(root_window, browser_shim, open_dialog):
    """主提示始终可读，长诊断不会把窗口撑到屏幕外。"""
    dialog = open_dialog()
    assert _wait_for(root_window, lambda: "窗口号" in dialog.status_var.get())
    root_window.update_idletasks()
    initial = dialog.winfo_reqheight()
    dialog._set_http_note("HTTP " + "测试" * 500)
    dialog._set_hint("等待验证")
    root_window.update_idletasks()
    assert not dialog.details.winfo_manager()
    assert dialog.winfo_reqheight() == initial
    summary = dialog.status_var.get() + dialog.tip_var.get()
    assert all(word not in summary for word in (".exe", "userhash", "HTTP", "fetch", "重放", "读取"))
    dialog.details_button.invoke()
    root_window.update_idletasks()
    text = dialog.detail_text.get("1.0", "end-1c")
    assert dialog.details.winfo_manager() and ".exe" in text and "HTTP" in text
    assert gui.BROWSER_SUPPORT in text
    assert "等待验证" in text and str(dialog.detail_text.cget("state")) == "disabled"
    assert dialog.winfo_reqheight() < 550
    dialog.details_button.invoke()
    root_window.update_idletasks()
    assert dialog.winfo_reqheight() == initial
    dialog._on_cancel()


def test_long_browser_failure_stays_in_details():
    failure = "启动失败 " + "路径" * 600
    dialog = _PollDialog([("error", failure)]).run()
    assert dialog.status_var.get() == "登录未完成，请查看详情。"
    assert dialog.failure.startswith(failure)
    assert str(dialog.retry_button.state) == "normal"
