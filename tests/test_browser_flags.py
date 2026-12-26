"""验证浏览器兼容参数只在打包版启用，无需启动浏览器。"""

from __future__ import annotations

import sys

import pytest

from xdao import browser_flags as bf


def test_the_only_frozen_flag_is_no_sandbox() -> None:
    assert bf.FROZEN_EXTRA_FLAGS == ("--no-sandbox",)


def test_launch_flags_are_empty_for_source_runs() -> None:
    assert bf.launch_flags(frozen=False) == []


def test_launch_flags_carry_no_sandbox_when_frozen() -> None:
    assert bf.launch_flags(frozen=True) == ["--no-sandbox"]


def test_launch_flags_return_a_fresh_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """调用方追加参数不会影响后续启动。"""
    first = bf.launch_flags(frozen=True)
    first.append("--whatever")
    assert bf.launch_flags(frozen=True) == ["--no-sandbox"]
    assert bf.FROZEN_EXTRA_FLAGS == ("--no-sandbox",)


def test_is_frozen_follows_sys_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert bf.is_frozen() is True
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert bf.is_frozen() is False


def test_launch_flags_default_to_the_current_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """省略 frozen 时，每次调用都重新读取 sys.frozen。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert bf.launch_flags() == ["--no-sandbox"]
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert bf.launch_flags() == []
    # 源码运行时连续调用也应保留浏览器默认设置。
    assert bf.launch_flags() == []
    assert bf.is_frozen() is False


def test_is_frozen_ignores_a_frozen_attribute_that_is_falsy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert bf.is_frozen() is False
    assert bf.launch_flags() == []
