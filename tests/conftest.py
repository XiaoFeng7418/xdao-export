"""公共测试夹具，负责隔离配置、管理临时目录和清理 Tk 资源。"""

from __future__ import annotations

import gc
import os
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

ARTIFACTS_ROOT = Path(__file__).resolve().parent.parent / ".test-artifacts"

# 按跳过原因的子串匹配，忽略大小写。使用 skipif 时需明确填写 reason。
# 限制允许的原因，避免 Tk 初始化故障导致整组界面测试被静默跳过。
_SKIP_REASONS_ALLOWED = (
    "XDAO_BROWSER_TEST",
    "XDAO_LIVE_NOTIFY",
    "XDAO_PDF_TEST",
    "没有可用的显示环境",  # 仅在明确声明无显示环境时允许跳过
    "不给普通用户建符号链接",  # 仅该权限用例允许按账户权限跳过
    "No packaged artifact for",  # 仅当前版本 PE 检查在干净源码树里允许跳过
    "PATH 与 Git 安装目录里都没有 sh",  # 两项 shell 权限检查在缺少兼容 shell 时允许跳过
    "只有 Windows",
    "只有 macOS",
    "需要 Windows",
)
_skips: list[tuple[str, str]] = []


def pytest_report_teststatus(report, config):
    """记录各阶段的跳过原因，包括夹具触发的整组跳过。"""
    if report.skipped:
        reason = ""
        if isinstance(report.longrepr, tuple) and len(report.longrepr) == 3:
            reason = str(report.longrepr[2])
        else:
            reason = str(report.longrepr).removeprefix("Skipped: ").strip()
        _skips.append((report.nodeid, reason))
    return None


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """未获准的跳过会使测试失败。无显示环境时需显式设置 XDAO_HEADLESS=1。"""
    if not _skips:
        return
    unexpected = [
        (node, reason)
        for node, reason in _skips
        if not any(token.lower() in reason.lower() for token in _SKIP_REASONS_ALLOWED)
    ]
    if unexpected:
        lines = "\n".join(f"  - {node}：{reason}" for node, reason in unexpected)
        raise pytest.UsageError(
            "有测试被意外跳过——这类跳过会让「0 failed」名不副实，请先查清原因：\n" + lines
        )
    # 单独统计因显示环境跳过的用例。
    display_skips = [
        (node, reason)
        for node, reason in _skips
        if "没有可用的显示环境" in reason
    ]
    if not display_skips:
        return
    print(
        f"\n[conftest] 本次跳过了 {len(display_skips)} 条界面用例，未计入通过数。"
    )
    if os.environ.get("XDAO_HEADLESS") == "1":
        return
    listed = "\n".join(f"  - {node}" for node, _ in display_skips[:8])
    more = f"\n  …另有 {len(display_skips) - 8} 条" if len(display_skips) > 8 else ""
    print(f"[conftest] 被跳过的用例：\n{listed}{more}")
    print("[conftest] Windows 桌面用例未能运行；请检查 Tk 显示环境。")
    session.exitstatus = 1


def _real_user_config_path() -> Path | None:
    """按应用的目录规则解析用户配置路径。路径不可解析时返回 None。"""
    try:
        from xdao.settings import app_config_dir

        return (app_config_dir() / "config.json").resolve()
    except OSError:  # pragma: no cover - 路径不可解析
        return None


@pytest.fixture(autouse=True)
def _forbid_writing_the_real_user_config():
    """允许构造默认设置，拦截对用户配置文件的读写。

    需要读写时，请显式传入临时文件路径或在测试子类中覆盖 _path。
    数据类在定义时已绑定默认工厂，事后替换模块中的函数名不会改变默认路径。
    """
    _install_config_guard()
    yield


def _install_config_guard() -> None:
    """为 AppSettings.load 和 save 安装用户配置路径检查，避免重复包装。

    保护在夹具清理期间仍需生效。这样 monkeypatch 恢复类方法后，
    其他夹具的清理代码也不会意外访问用户配置。
    """
    from xdao import settings as settings_module

    real = _real_user_config_path()
    if real is None:
        return

    current_load = settings_module.AppSettings.load.__func__
    if getattr(current_load, "_xdao_config_guard", False):
        return
    if current_load.__name__ != "load":
        # 其他夹具可能已将 load 替换为临时配置实现，保留其作用域和恢复顺序。
        return

    def _is_real(path) -> bool:
        try:
            return Path(path).resolve() == real
        except OSError:  # pragma: no cover
            return False

    def guarded_load(cls):
        settings = cls()
        if _is_real(settings._path):
            raise AssertionError(
                "测试要读用户真实配置了，这是被禁止的：\n"
                f"  {settings._path}\n"
                "请把配置落到临时目录：AppSettings(_path=...)，"
                "或像 tests/test_settings.py 那样派生出 _path 指向临时目录的子类。"
            )
        return current_load(cls)

    guarded_load._xdao_config_guard = True  # type: ignore[attr-defined]

    real_save = settings_module.AppSettings.save

    def guarded_save(self) -> None:
        if _is_real(self._path):
            raise AssertionError(
                "测试要写用户真实配置了，这是被禁止的：\n"
                f"  {self._path}\n"
                "上一次这么干直接毁掉了用户的登录状态。请把配置落到临时目录。"
            )
        return real_save(self)

    guarded_save._xdao_config_guard = True  # type: ignore[attr-defined]

    settings_module.AppSettings.load = classmethod(guarded_load)
    settings_module.AppSettings.save = guarded_save


@pytest.fixture
def artifacts_dir() -> Path:
    """在工作区为当前用例创建独立目录，结束时尝试删除。"""
    path = ARTIFACTS_ROOT / f"case-{uuid.uuid4().hex[:12]}"
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _tk_module():
    """延迟导入 tkinter，让纯逻辑测试可在未安装 Tk 的环境中运行。"""
    import tkinter

    return tkinter


# 空字典表示尚未探测，reason 为 None 表示可用。
_DISPLAY_PROBE: dict[str, str | None] = {}


def _create_tk_root(timeout: float):
    """Windows 反复建窗时偶尔读不到 Tk 脚本，只重试 Tk 初始化。"""
    tkinter = _tk_module()
    deadline = time.monotonic() + timeout
    while True:
        try:
            return tkinter.Tk()
        except tkinter.TclError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def display_problem(timeout: float = 5.0) -> str | None:
    """缓存首次建窗的探测结果，避免无显示环境时每个用例都等待超时。

    可用时返回 None，否则返回 Tk 初始化失败的原因。
    """
    if "reason" in _DISPLAY_PROBE:
        return _DISPLAY_PROBE["reason"]
    tkinter = _tk_module()
    try:
        root = _create_tk_root(timeout)
    except tkinter.TclError as exc:
        _DISPLAY_PROBE["reason"] = str(exc)
    else:
        try:
            root.withdraw()
            root.destroy()
        except tkinter.TclError:  # pragma: no cover - 探测窗口已销毁
            pass
        _DISPLAY_PROBE["reason"] = None
    return _DISPLAY_PROBE["reason"]


def make_root(timeout: float = 5.0):
    """无显示环境时整组跳过。探测成功后，建窗持续失败必须报错。"""
    problem = display_problem(timeout)
    if problem is not None:
        pytest.skip(f"没有可用的显示环境：{problem}")
    return _create_tk_root(timeout)


def _tk_objects() -> list:
    """列出垃圾回收器仍在跟踪的 Tk 部件和变量。"""
    tkinter = _tk_module()
    found = []
    for obj in gc.get_objects():
        try:
            if isinstance(obj, (tkinter.Misc, tkinter.Variable)):
                found.append(obj)
        except Exception:  # pragma: no cover - 某些代理对象在检查类型时会抛异常
            continue
    return found


def _destroy_leftover_tk(limit: int = 5) -> int:
    """在主线程仍可调用 Tcl 时清理残留的 Tk 部件，返回成功销毁的数量。"""
    tkinter = _tk_module()
    destroyed = 0
    for _ in range(limit):
        gc.collect()
        leftovers = _tk_objects()
        if not leftovers:
            break
        for obj in leftovers:
            try:
                obj.destroy()
                destroyed += 1
            except Exception:  # pragma: no cover - 部件已销毁或对象不支持 destroy
                pass
    # 解除 tkinter 对默认根窗口及其关联变量的全局引用。
    tkinter._default_root = None
    tkinter._default_root_set = None
    gc.collect()
    return destroyed


def _silence_tk_variables() -> None:
    """禁用已加载的 Tk 变量析构方法，避免解释器退出时访问已关闭的 Tcl。"""

    def _quiet_del(self) -> None:  # pragma: no cover
        return None

    if "tkinter" not in sys.modules:
        return
    try:
        _tk_module().Variable.__del__ = _quiet_del
    except Exception:  # pragma: no cover
        pass


@pytest.fixture(autouse=True)
def _collect_garbage_on_the_main_thread():
    """在主线程回收每个用例遗留的循环引用。

    销毁窗口后，部件之间仍可能互相引用。若后台线程触发垃圾回收，
    Tk 对象可能在错误的线程中调用 Tcl，导致 Windows 进程崩溃。
    """
    yield
    gc.collect()


@pytest.fixture(scope="session", autouse=True)
def _make_tk_variables_safe_to_collect():
    """会话开始时处理已加载的 Tk 变量。稍后才导入的 Tk 由会话清理夹具处理。"""
    _silence_tk_variables()
    yield


@pytest.fixture(scope="session", autouse=True)
def _settle_threads_before_interpreter_shutdown():
    """退出前清理 Tk 部件，限时等待后台线程，并刷新输出流。

    此时主线程仍可调用 Tcl。提前清理可避免对象析构时向 stderr 写入异常，
    与仍在运行的后台线程争用输出锁。
    """
    yield
    # 纯命令行测试可能未安装 Tk，清理时避免主动导入。
    destroyed = _destroy_leftover_tk() if "tkinter" in sys.modules else 0

    for _ in range(3):
        alive = [
            thread
            for thread in threading.enumerate()
            if thread is not threading.main_thread()
        ]
        if not alive:
            break
        for thread in alive:
            thread.join(timeout=1.0)
        gc.collect()
    gc.collect()

    _silence_tk_variables()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # pragma: no cover - 输出流已关闭
            pass
    if destroyed:
        print(f"[conftest] 退出前收掉 {destroyed} 个遗留 Tk 部件。", file=sys.stderr)
