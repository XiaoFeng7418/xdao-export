# -*- coding: utf-8 -*-
"""登录界面与文档中的浏览器支持范围须与候选列表一致。"""

from __future__ import annotations

from pathlib import Path

from xdao import browser_login

ROOT = Path(__file__).resolve().parents[1]

README = (ROOT / "README.md").read_text(encoding="utf-8")
MANUAL = (ROOT / "packaging" / "使用说明.txt").read_text(encoding="utf-8-sig")


def test_the_login_window_says_firefox_cannot_be_used() -> None:
    """窗口中两处提示共用同一份支持范围，显示位置由窗口测试验证。"""
    from xdao import gui

    assert gui.BROWSER_SUPPORT == "支持 Edge、Chrome、Chromium 和 Brave，不支持 Firefox。"


def test_public_documents_say_firefox_cannot_be_used() -> None:
    for document in (README, MANUAL):
        assert "支持 Edge、Chrome、Chromium 和 Brave，不支持 Firefox" in document


def test_the_candidate_list_really_has_no_firefox() -> None:
    names = {name for name, _env, _relative in browser_login._CANDIDATES}
    assert names == {"Edge", "Chrome", "Chromium", "Brave"}
