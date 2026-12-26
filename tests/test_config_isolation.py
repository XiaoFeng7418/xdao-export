"""「测试绝不许碰用户真实配置」这条铁律，以及守卫本身没坏。

起因是一件真事故：2026-10-01 新增的用例没隔离配置路径（``monkeypatch`` 改
``_default_config_path`` 对 dataclass 字段无效），测试直接读写用户的
``%APPDATA%\\xdao-export\\config.json``，把登录饼干连同偏好写成了测试值 ——
那份配置拿不回来了，用户得重新登录一次。

守卫本体在 ``tests/conftest.py`` 的 ``_forbid_writing_the_real_user_config``，
拦的边界是「**写**到用户那份文件」与「**读**用户那份文件」：

- 用默认落点**构造** ``AppSettings()`` 是允许的 —— 默认路径指向用户配置这件事
  本身是要被测的行为（``tests/test_settings.py`` 里就有一条断言它）；
  把构造拦死只会打死正常用例，却挡不住任何真实写入。
- 真正危险的动作是 ``save()`` 与 ``load()``，它们必须在动文件之前报错。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from xdao.settings import AppSettings, app_config_dir

from . import conftest


def temp_settings(path: Path) -> type[AppSettings]:
    """派生一个 ``_path`` 指向临时目录的设置类（与 tests/test_settings.py 同一手法）。

    ``_path`` 必须是 **default_factory**：``load()`` 会用 ``cls()`` 现造一个对象，
    写成普通默认值时 ``cls()`` 落在当前目录上，读的就不是这份文件了。
    """

    @dataclass
    class _TempSettings(AppSettings):
        _path: Path = field(default_factory=lambda: path)

    return _TempSettings


def test_temp_apdata_is_still_recognised_as_the_real_config(
    tmp_path, monkeypatch
) -> None:
    """守卫在「没有 APPDATA 的平台」上也必须装上（照抄库的路径规则）。

    2026-10-01 的 CI 上 Linux 两个矩阵红了三条用例，根因就是守卫的
    ``_real_user_config_path()`` 原先写成「没有 ``APPDATA`` 就返回 None」——
    Linux 上 APPDATA 本来就不存在，守卫于是整个没装，等着报错的用例全成了
    ``DID NOT RAISE``。本地 Windows 永远复现不出来。这里把 ``APPDATA``
    临时改到别处，验证落点会跟着变（而不是「有 APPDATA 就只认本机那一份」）。
    """
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert app_config_dir() == tmp_path / "xdao-export"
    assert AppSettings().config_path == tmp_path / "xdao-export" / "config.json"


def test_constructing_with_the_real_config_path_is_allowed():
    """构造本身不拦：默认落点指向用户配置是要被测的行为。"""
    settings = AppSettings()
    assert settings.config_path == app_config_dir() / "config.json"


def test_saving_the_real_config_path_is_forbidden():
    """``AppSettings().save()`` —— 事故原句，必须报错而不是默默写下去。"""
    settings = AppSettings()  # 构造允许
    with pytest.raises(AssertionError, match="真实配置"):
        settings.save()


def test_loading_the_real_config_path_is_forbidden_too():
    """``load()`` 会吞异常，守卫要让它冒出来（否则「读到默认值」看着像是正常的）。"""
    with pytest.raises(AssertionError, match="真实配置"):
        AppSettings.load()


def test_temporary_config_still_round_trips(artifacts_dir):
    """落到临时目录的用法照常工作 —— 守卫不能把正常用例一起拦掉。"""
    path = artifacts_dir / "config.json"
    settings = temp_settings(path)()
    assert settings.config_path == path, "临时配置的落点跑偏了"
    settings.pdf_paper = "a3"
    settings.save()

    assert path.exists()
    assert temp_settings(path).load().pdf_paper == "a3"


def test_the_real_config_file_is_not_touched_by_this_module():
    """这条用例本身也不许动用户配置：读一遍，文件必须没变。"""
    path = app_config_dir() / "config.json"
    before = path.read_bytes() if path.exists() else None
    with pytest.raises(AssertionError):
        AppSettings.load()
    after = path.read_bytes() if path.exists() else None
    assert before == after


def _tk_or_skip():
    """拿一个真 Tk 根窗口；这机器上起不来就跳过（CI 的 Linux 矩阵就是这样）。"""
    tkinter = pytest.importorskip("tkinter", reason="没有可用的显示环境")
    root = conftest.make_root()
    root.withdraw()
    return tkinter, root


def test_leftover_tk_widgets_are_destroyed_before_the_interpreter_goes_away():
    """收尾清理要真的动手（2026-10-01 CI 红过的那条路径）。

    界面用例真开过 Tk，退出时那些 ``Variable`` 才被 GC 到 —— 那时主线程已经
    不在，``__del__`` 去调 Tcl 抛 ``RuntimeError``，异常文本再往 stderr 写就撞上
    后台线程占着输出锁，报 ``Fatal Python error: _enter_buffered_busy``：**测试
    全绿，CI 退出码却是 1**。所以要在解释器还完好的时候就把遗留部件销毁。
    """
    tkinter, root = _tk_or_skip()
    variable = tkinter.StringVar(master=root, value="留着")
    assert variable.get() == "留着"
    tcl_name = str(variable)

    destroyed = conftest._destroy_leftover_tk()

    assert destroyed >= 1, "遗留的 Tk 部件一个都没收掉"
    # 销毁过之后不能再问 winfo_exists（会抛 TclError: application has been
    # destroyed），只能回收掉手里的引用，再看那个变量还在不在名单里。
    del root, variable
    assert not [
        obj for obj in conftest._tk_objects() if str(obj) == tcl_name
    ]


def test_silence_tk_variables_replaces_the_destructor():
    """兜底：即便还剩几个变量，也别让它们在收尾阶段去调 Tcl。"""
    tkinter, root = _tk_or_skip()
    try:
        variable = tkinter.StringVar(master=root, value="x")
        assert variable is not None

        conftest._silence_tk_variables()

        assert tkinter.Variable.__del__(variable) is None, "兜底实现不该调 Tcl"
    finally:
        root.destroy()


# ---------------------------------------------------------------- display probe
#
# 这两条钉住的是「无头机器上只探一次显示环境」这个优化本身：它把 CI 的 ubuntu
# 矩阵从 12 分钟压到 2 分钟（110 条用例各空转 5 秒 → 只探一次）。写坏的后果是
# 整组界面用例被静默跳过，比慢更糟，所以单独钉住。


class _NoDisplayTk:
    """只会抛 ``TclError`` 的假 tkinter 模块（模拟没有 $DISPLAY 的机器）。"""

    TclError = RuntimeError

    def __init__(self) -> None:
        self.attempts = 0

    def Tk(self):  # noqa: N802 —— 照着真模块的方法名
        self.attempts += 1
        raise RuntimeError("no display name and no $DISPLAY environment variable")


class _FakeWindow:
    def withdraw(self) -> None:
        return None

    def destroy(self) -> None:
        return None


class _WorkingTk:
    """能建窗口的假 tkinter 模块。"""

    TclError = RuntimeError

    def __init__(self) -> None:
        self.attempts = 0

    def Tk(self):  # noqa: N802
        self.attempts += 1
        return _FakeWindow()


def test_display_skips_in_gui_calls_fail_only_on_non_headless_runners(monkeypatch, capsys):
    """Tk call-phase display failures fail Windows but not declared headless CI."""
    from types import SimpleNamespace

    monkeypatch.setattr(conftest, "_skips", [])
    monkeypatch.setenv("XDAO_HEADLESS", "0")
    display = SimpleNamespace(
        when="call",
        skipped=True,
        longrepr=("tests/test_window.py", 1, "没有可用的显示环境：临时回归探针"),
        nodeid="tests/test_window.py::test_tk_call",
    )
    clean_tree = SimpleNamespace(
        when="call",
        skipped=True,
        longrepr="Skipped: No packaged artifact for v0.25.1 is available to inspect.",
        nodeid="tests/test_build_zip.py::test_pe_product_version_reads_the_exe_of_this_repository_when_there_is_one",
    )
    conftest.pytest_report_teststatus(display, None)
    conftest.pytest_report_teststatus(clean_tree, None)

    session = SimpleNamespace(exitstatus=0)
    conftest.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 1
    assert "test_tk_call" in capsys.readouterr().out

    monkeypatch.setattr(conftest, "_skips", [])
    monkeypatch.setenv("XDAO_HEADLESS", "1")
    conftest.pytest_report_teststatus(display, None)
    conftest.pytest_report_teststatus(clean_tree, None)
    headless = SimpleNamespace(exitstatus=0)
    conftest.pytest_sessionfinish(headless, 0)
    assert headless.exitstatus == 0


def test_display_problem_remembers_a_missing_display(monkeypatch):
    """探到没有显示环境就把结论存住：第二次直接返回，不再去建窗口。"""
    fake = _NoDisplayTk()
    monkeypatch.setattr(conftest, "_DISPLAY_PROBE", {})
    monkeypatch.setattr(conftest, "_tk_module", lambda: fake)

    first = conftest.display_problem(timeout=0.0)
    second = conftest.display_problem(timeout=0.0)

    assert first and "DISPLAY" in first
    assert second == first, "第二次拿到的该是同一个理由"
    assert fake.attempts == 1, f"只该探一次，实际试了 {fake.attempts} 次"


def test_display_problem_remembers_a_working_display_too(monkeypatch):
    """能建窗口时也把结论存住，避免每条界面用例都另开一个探针窗口。"""
    fake = _WorkingTk()
    monkeypatch.setattr(conftest, "_DISPLAY_PROBE", {})
    monkeypatch.setattr(conftest, "_tk_module", lambda: fake)

    assert conftest.display_problem(timeout=0.0) is None
    assert conftest.display_problem(timeout=0.0) is None
    assert fake.attempts == 1, f"只该探一次，实际试了 {fake.attempts} 次"


def test_tk_root_retries_after_a_successful_display_probe(monkeypatch):
    """探针通过后偶尔读不到 Tk 脚本，重试应拿到真窗口或抛出最后一次异常。"""
    from unittest.mock import Mock

    fake = _WorkingTk()
    window = _FakeWindow()
    create = Mock(side_effect=[fake.TclError("spinbox.tcl"), window, fake.TclError("tk.tcl")])
    monkeypatch.setattr(fake, "Tk", create)
    monkeypatch.setattr(conftest, "_DISPLAY_PROBE", {"reason": None})
    monkeypatch.setattr(conftest, "_tk_module", lambda: fake)
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)

    assert conftest.make_root() is window
    assert len(waits) == 1
    with pytest.raises(fake.TclError, match="tk.tcl"):
        conftest.make_root(timeout=0.0)
    assert create.call_count == 3
