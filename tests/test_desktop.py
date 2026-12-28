"""Desktop contract tests run on both CI platforms without pywebview, .NET or a display."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import build_zip, desktop_probe
from xdao.desktop import bridge, launcher

ROOT = Path(__file__).resolve().parents[1]


def test_cli_dispatch_does_not_import_a_desktop_host():
    script = """
import main, sys
try:
    main.main(['--version'])
except SystemExit as done:
    assert done.code == 0
assert main.main(['--offline']) == 2
assert not set(sys.modules).intersection({'webview', 'pythonnet', 'clr', 'xdao.desktop.launcher', 'xdao.gui'})
"""
    subprocess.run([sys.executable, "-S", "-c", script], cwd=ROOT, check=True, timeout=30,
                   env=dict(os.environ, XDAO_UI="webview"))


@pytest.mark.parametrize(("mode", "platform", "version", "expected"), [
    (None, "win32", (3, 13), "auto"), ("auto", "win32", (3, 11), "auto"),
    ("webview", "win32", (3, 13), "explicit"), ("tk", "win32", (3, 13), "tk"),
    (None, "linux", (3, 13), "tk"), (None, "win32", (3, 10), "tk"),
])
def test_ui_selection_after_cli_dispatch(monkeypatch, mode, platform, version, expected):
    import main
    from xdao.settings import AppSettings

    monkeypatch.setattr(AppSettings, "load", lambda: AppSettings())
    monkeypatch.delenv("XDAO_DESKTOP_PROBE", raising=False)
    if mode is None:
        monkeypatch.delenv("XDAO_UI", raising=False)
    else:
        monkeypatch.setenv("XDAO_UI", mode)
    calls = []
    monkeypatch.setattr(main, "sys", SimpleNamespace(platform=platform, version_info=version))
    monkeypatch.setitem(sys.modules, "xdao.gui", SimpleNamespace(run=lambda: calls.append("tk")))
    monkeypatch.setattr(launcher, "run_desktop", lambda automatic: calls.append("auto" if automatic else "explicit") or 0)
    assert main.main([]) == 0
    assert calls == [expected]


@pytest.mark.parametrize(("mode", "extra", "probe", "expected"), [
    (None, {"prefer_classic": True}, "", "tk"),
    (" AUTO ", {"prefer_classic": True}, "", "tk"),
    ("webview", {"prefer_classic": True}, "", "explicit"),
    ("tk", {"prefer_classic": False}, "", "tk"),
    ("auto", {"prefer_classic": True}, "probe", "tk"),
    ("auto", {"prefer_classic": True}, "a" * 32, "auto"),
    ("auto", {"prefer_classic": True}, "!" * 32, "tk"),
    ("auto", {"prefer_classic": "true"}, "", "auto"),
    ("auto", {"prefer_classic": 1}, "", "auto"),
    ("auto", ["bad"], "", "auto"),
])
def test_classic_startup_preference(monkeypatch, mode, extra, probe, expected):
    import main
    from xdao.settings import AppSettings

    if mode is None:
        monkeypatch.delenv("XDAO_UI", raising=False)
    else:
        monkeypatch.setenv("XDAO_UI", mode)
    monkeypatch.setenv("XDAO_DESKTOP_PROBE", probe)
    monkeypatch.setattr(AppSettings, "load", lambda: AppSettings(extra=extra))
    calls = []
    monkeypatch.setattr(main, "sys", SimpleNamespace(platform="win32", version_info=(3, 13)))
    monkeypatch.setitem(sys.modules, "xdao.gui", SimpleNamespace(run=lambda: calls.append("tk")))
    monkeypatch.setattr(launcher, "run_desktop", lambda automatic: calls.append("auto" if automatic else "explicit") or 0)
    assert main.main([]) == 0
    assert calls == [expected]


@pytest.mark.parametrize("outcome", ["missing", "failed", "switch", "close"])
def test_automatic_fallback_does_not_mask_probe_errors(monkeypatch, outcome):
    calls = []
    monkeypatch.setitem(sys.modules, "xdao.gui", SimpleNamespace(run=lambda: calls.append("tk")))
    monkeypatch.setitem(sys.modules, "webview", None if outcome == "missing" else SimpleNamespace())
    monkeypatch.setattr(launcher, "sys", SimpleNamespace(platform="win32", version_info=(3, 13), stderr=sys.stderr))
    monkeypatch.delenv("XDAO_DESKTOP_PROBE", raising=False)

    def open_window(host, marker):
        if outcome == "failed":
            raise RuntimeError("Renderer unavailable")
        return outcome == "switch"

    monkeypatch.setattr(launcher, "_open", open_window)
    assert launcher.run_desktop(automatic=True) == 0
    assert calls == ([] if outcome == "close" else ["tk"])
    if outcome in ("failed", "missing"):
        assert launcher.run_desktop() == 1
        monkeypatch.setenv("XDAO_DESKTOP_PROBE", "a" * 32)
        assert launcher.run_desktop(automatic=True) == 1
        assert calls == ["tk"]


def test_host_is_lazy_and_reports_unavailable_platform(monkeypatch, capsys):
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    assert launcher.run_desktop() == 1
    assert "XDAO_UI" in capsys.readouterr().err


def test_failed_native_login_reenables_the_owner(monkeypatch):
    from xdao.desktop import login

    restored = []
    owner = SimpleNamespace(Enabled=True, Invoke=lambda action: action(), Activate=lambda: restored.append(owner.Enabled))

    def fail(*args):
        assert not owner.Enabled
        raise RuntimeError('native problem')

    monkeypatch.setitem(sys.modules, 'System', SimpleNamespace(Action=lambda f: f))
    monkeypatch.setattr(login, '_show_dialog', fail)
    with pytest.raises(RuntimeError, match='无法打开登录窗口'):
        login.open_login(owner, None, None, 'dark')
    assert owner.Enabled and restored == [True]


@pytest.mark.parametrize(("value", "expected"), [
    ("12345678", {"site": "xdao", "id": "12345678"}),
    ("https://bog.ac/t/12345678/2?q=sample", {"site": "bog", "id": "12345678"}),
    ("https://example.org/t/12345678", None), ("0", None), ("²", None),
    ("1" * 2049, None), (None, None), ({"site": "bog"}, None),
])
def test_identify_is_bounded_and_returns_only_normalized_fields(value, expected):
    assert bridge.identify(value) == expected


def test_window_size_clamps_on_small_monitors():
    assert launcher.geometry(1600, 900) == ((1160, 780), (940, 680))
    assert launcher.geometry(1024, 768) == ((984, 688), (940, 680))
    assert launcher.geometry(800, 600) == ((760, 520), (760, 520))


def test_document_only_loads_packaged_styles_and_scripts():
    doc = launcher.document()
    assert "{{app." not in doc
    for tag in ["style", "script"]:
        source, = re.findall(fr"<{tag}>(.*?)</{tag}>", doc, flags=re.S)
        digest = base64.b64encode(hashlib.sha256(source.encode()).digest()).decode()
        assert f"'sha256-{digest}'" in doc
    assert "default-src 'none'" in doc and "'unsafe-inline'" not in doc
    assert len(doc.encode()) < 2 * 1024 * 1024
    assert not any(key in doc.lower() for key in ('password', 'userhash', 'cookie', 'proxy'))


def test_export_range_matches_fetcher_default(monkeypatch):
    from xdao import cache

    monkeypatch.setattr(cache, "SAFETY_MAX_PAGES", 1234)
    doc = launcher.document()
    assert "{{max_pages}}" not in doc
    assert "每串最多抓取 1234 页，含首页" in doc
    assert "含该串，跳过更大串号" in doc
    assert "截止串号（仅筛清单）" in doc
    assert "主帖算第 1 楼" in doc and "包含该楼" in doc and "先到先停" in doc
    for name in ("until_floor", "until_post_id"):
        field, = re.findall(fr'<input [^>]*name="{name}"[^>]*>', doc)
        assert 'type="text"' in field and 'inputmode="numeric"' in field
        assert 'aria-describedby="postLimitHelp"' in field


def test_page_limit_preserves_input_until_integer_validation():
    from xdao.desktop import options

    doc = launcher.document()
    pages, = re.findall(r'<input [^>]*name="max_pages"[^>]*>', doc)
    assert 'type="text"' in pages and 'inputmode="numeric"' in pages
    assert f'data-limit="{options.LIMITS["max_pages"][1]}"' in pages
    assert 'maxlength=' not in pages and 'required' not in pages


def test_preview_is_opaque_and_uses_text_nodes():
    doc = launcher.document()
    assert 'sandbox=""' in doc and 'referrerpolicy="no-referrer"' in doc
    assert 'allow-scripts' not in doc and 'allow-same-origin' not in doc
    assert 'createHTMLDocument' in doc and '.textContent' in doc
    assert '.innerHTML' not in doc and 'insertAdjacentHTML' not in doc


def test_only_successful_preview_hides_the_live_status():
    doc = launcher.document()
    assert '<output aria-live="polite">' in doc
    success = doc.partition('if (kind === "preview" && !state.failed && !state.cancelled) {')[2].partition('}')[0]
    assert '$("#status").hidden = true' in success
    assert 'revision === version' in success and 'showPreview(state.preview)' in success
    assert 'if (state.failed) tab(true)' in doc


def test_relogin_tracks_the_submitted_list_and_cutoff():
    doc = launcher.document()
    result = doc.partition('if (kind === "export" && state.suggest_login && !state.cancelled && !state.failed) {')[2]
    assert 'text:data.text' in result and 'options:data.options' in result
    assert 'checkRetryTarget()' in result.partition('if (state.failed)')[0]
    assert 'checkRetryTarget()' in doc.partition('function invalidate() {')[2].partition('}')[0]
    assert 'invalidate()' in doc.partition('field.value = combined')[2].partition('}')[0]
    check = doc.partition('function checkRetryTarget() {')[2].partition('}')[0]
    assert '$("#thread").value' in check and 'cutoffFields.every' in check
    assert '$("#relogin").hidden = true' in check and 'retry.message' in check


def test_only_successful_relogin_reveals_the_export_form():
    login = launcher.document().partition('async function login() {')[2].partition('} finally')[0]
    success = login.partition('if (!status) return;')[2].partition('if (!$("#relogin").hidden) {')[2].partition('}')[0]
    assert 'focusReader(false)' in success and '同一窗口' in success
    assert '.focus()' not in login and '.click()' not in login


def test_only_the_initial_packaged_navigation_is_accepted():
    html = launcher.document()
    guard = launcher.navigation_guard(html)
    expected = 'data:text/html;charset=utf-8;base64,' + base64.b64encode(html.encode()).decode()
    for uri, user, redirect, cancel in [
        (expected, False, False, False), ('about:blank', False, False, False),
        (expected + 'x', False, False, True), ('about:blank', True, False, True),
        (expected, False, True, True), ('https://example.org/', False, False, True),
    ]:
        args = SimpleNamespace(Uri=uri, IsUserInitiated=user, IsRedirected=redirect, Cancel=False)
        guard(None, args)
        assert args.Cancel == cancel


@pytest.mark.parametrize('release_after', [0, 0.2, 2.5, 6, 9, None])
def test_runtime_cleanup_is_local_and_bounded(monkeypatch, artifacts_dir, release_after):
    import shutil

    calls, waits, pending = [], [], []
    original = shutil.rmtree
    neighbor = artifacts_dir / 'other'
    neighbor.mkdir()

    def remove(path, *, ignore_errors):
        assert ignore_errors
        calls.append(Path(path))
        if release_after is None or sum(waits) < release_after:
            raise PermissionError('busy')
        original(path)

    def defer(*, target, args, daemon):
        assert not daemon
        return SimpleNamespace(start=lambda: pending.append((target, args)))

    with monkeypatch.context() as patch:
        patch.setattr(launcher.tempfile, 'tempdir', str(artifacts_dir))
        patch.setattr(launcher.shutil, 'rmtree', remove)
        patch.setattr(launcher.time, 'sleep', waits.append)
        patch.setattr(launcher.threading, 'Thread', defer)
        with pytest.raises(RuntimeError, match='renderer failed'):
            with launcher._runtime_storage() as runtime:
                assert runtime.parent.parent == artifacts_dir
                runtime.mkdir()
                (runtime / 'cache').write_bytes(b'example')
                raise RuntimeError('renderer failed')
    assert neighbor.is_dir() and set(calls) == {runtime.parent}
    assert len(calls) == len(waits) + 1 <= 4 and sum(waits) < 0.6
    if release_after is not None and release_after <= 0.2:
        assert not pending and not runtime.parent.exists() and sum(waits) == release_after
        return

    # 模拟切换到经典版后才解除的文件占用，或整个重试期间都无法删除。
    assert 1 < len(calls) and runtime.exists()
    (target, args), = pending
    with monkeypatch.context() as patch:
        patch.setattr(launcher.shutil, 'rmtree', remove)
        patch.setattr(launcher.time, 'sleep', waits.append)
        target(*args)
    assert runtime.parent.exists() is (release_after is None)
    assert sum(waits) <= 10 and len(calls) == len(waits) + 1
    assert neighbor.is_dir() and set(calls) == {runtime.parent}


def test_runtime_cleanup_gives_up_on_persistent_lock(monkeypatch, artifacts_dir):
    waits = []
    def busy(path, **kwargs):
        raise PermissionError('busy')

    with monkeypatch.context() as patch:
        patch.setattr(launcher.shutil, 'rmtree', busy)
        patch.setattr(launcher.time, 'sleep', waits.append)
        assert not launcher._clear_runtime(artifacts_dir / 'locked', (0.25, 0.5))
    assert waits == [0.25, 0.5]


def test_runtime_cleanup_checks_root_when_a_child_disappears(monkeypatch, artifacts_dir):
    root = artifacts_dir / 'still-present'
    root.mkdir()
    def vanished(path, **kwargs):
        raise FileNotFoundError(path / 'child')

    with monkeypatch.context() as patch:
        patch.setattr(launcher.shutil, 'rmtree', vanished)
        assert not launcher._clear_runtime(root, (0,))


def test_runtime_cleanup_already_removed(monkeypatch):
    with launcher._runtime_storage() as runtime:
        runtime.parent.rmdir()
        monkeypatch.setattr(launcher.time, 'sleep', lambda _: pytest.fail('unexpected retry'))


def test_renderer_is_checked_and_native_chrome_is_preserved(monkeypatch, artifacts_dir):
    monkeypatch.setenv("APPDATA", str(artifacts_dir))

    class Event(list):
        def __iadd__(self, handler):
            self.append(handler)
            return self

    events = SimpleNamespace(initialized=Event(), before_show=Event(), closing=Event(), closed=Event())
    exposed = []

    def create_window(title, **kwargs):
        assert not kwargs['frameless'] and not kwargs['easy_drag'] and kwargs['resizable']
        return SimpleNamespace(events=events, expose=lambda *args: exposed.extend(args))

    def start(**kwargs):
        assert kwargs['gui'] == 'edgechromium' and kwargs['private_mode']
        assert not kwargs['http_server'] and not kwargs['debug']
        assert events.initialized[0]('edgechromium')
        assert not events.initialized[0]('mshtml')

    host = SimpleNamespace(create_window=create_window, start=start, settings={})
    monkeypatch.setattr(launcher, '_screen', lambda: (1024, 768))
    monkeypatch.setattr('xdao.dpi.enable_dpi_awareness', lambda: True)
    with pytest.raises(RuntimeError, match='WebView2 Runtime'):
        launcher._open(host, '')
    assert {fn.__name__ for fn in exposed} == {'identify', 'set_theme', 'rendered', 'desktop'}
    assert not host.settings['ALLOW_FILE_URLS'] and not host.settings['ALLOW_DOWNLOADS']
    assert not host.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER']


def test_classic_and_desktop_builds_are_separate():
    args = ('python', Path('version'), Path('work'), Path('out'))
    classic = build_zip.pyinstaller_command(*args)
    desktop = build_zip.pyinstaller_command(*args, desktop=True)
    assert classic[classic.index('--exclude-module') + 1] == 'webview'
    assert '--add-data' not in classic
    assert 'webview.platforms.edgechromium' in desktop
    assert desktop[desktop.index('--add-data') + 1] == f'{launcher.ASSETS}:xdao/web'


def test_incomplete_desktop_package_fails(artifacts_dir):
    with pytest.raises(SystemExit, match='index.html'):
        build_zip.verify_desktop_files(artifacts_dir)


def test_desktop_notices_follow_the_selected_interpreter(artifacts_dir):
    license_file = artifacts_dir / 'LICENSE'
    license_file.write_bytes(b'notice\n')
    env = dict(python='3.13', pyinstaller='6', python_license=str(license_file),
               pyinstaller_license=str(license_file), openssl='OpenSSL 3.0.21',
               desktop={n: ('1', [str(license_file)]) for n in build_zip.DESKTOP_PACKAGES})
    assert build_zip.copy_third_party_licenses(artifacts_dir, env) == []
    folder = artifacts_dir / 'THIRD_PARTY_LICENSES'
    for filename in ['pywebview-LICENSE', 'pythonnet-LICENSE', 'OpenSSL-LICENSE.txt']:
        assert (folder / filename).stat().st_size
    data = json.loads((ROOT / 'packaging/licenses/desktop/sources.json').read_text(encoding='utf-8'))
    for filename, info in data.items():
        assert build_zip.sha256_file(folder / filename) == info['sha256']
    env['desktop']['pythonnet'] = ('1', [])
    with pytest.raises(SystemExit, match='pythonnet'):
        build_zip.copy_third_party_licenses(artifacts_dir, env)


def test_probe_does_not_report_premature_exit_as_success(monkeypatch):
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: SimpleNamespace(poll=lambda: 1, returncode=1))
    with pytest.raises(RuntimeError, match='退出码 1'):
        desktop_probe.measure(['fake'], 1)


def test_probe_cleans_up_on_timeout(monkeypatch):
    stopped = []
    proc = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: proc)
    monkeypatch.setattr(desktop_probe, 'kill_tree', stopped.append)
    with pytest.raises(RuntimeError, match='WebView2'):
        desktop_probe.measure(['fake'], 0)
    assert stopped == [proc]


def test_runtime_cleanup_continues_past_a_locked_file(monkeypatch, artifacts_dir):
    runtime = artifacts_dir / 'runtime'
    runtime.mkdir()
    for name in ('metrics', 'cache', 'history'):
        (runtime / name).write_bytes(b'test')
    original = os.unlink
    attempts = []

    def lock_first(name, *args, **kwargs):
        attempts.append(Path(name).name)
        if len(attempts) == 1:
            raise PermissionError('busy')
        return original(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'unlink', lock_first)
        assert not launcher._clear_runtime(runtime, (0,))
    assert [p.name for p in runtime.iterdir()] == [attempts[0]]
    assert launcher._clear_runtime(runtime, (0,))
    assert not runtime.exists()


@pytest.mark.parametrize(('outcome', 'message'), [
    ('slow', ''), ('still_open', '窗口仍可见'), ('stuck', '进程仍未退出'),
    ('send_error', '发送关闭请求'), ('changed', '窗口已变化'), ('failed', '退出码 3'),
])
def test_probe_distinguishes_window_close_from_cleanup(monkeypatch, outcome, message):
    calls, waits = [], []

    def visible(title):
        assert title == 'unique ready'
        if not waits:
            return 43 if outcome == 'changed' else 42
        return 42 if outcome == 'still_open' else None

    def post(hwnd, msg, *args):
        calls.append((hwnd.value, msg))
        return outcome != 'send_error'

    def wait(timeout):
        waits.append(timeout)
        if outcome == 'failed':
            return 3
        if len(waits) == 1 or outcome == 'stuck':
            raise subprocess.TimeoutExpired('probe', timeout)
        return 0

    proc = SimpleNamespace(wait=wait)
    user = SimpleNamespace(PostMessageW=post)
    monkeypatch.setattr(desktop_probe.ctypes, 'windll', SimpleNamespace(user32=user), raising=False)
    monkeypatch.setattr(desktop_probe.time, 'sleep', lambda s: None)
    monkeypatch.setattr(desktop_probe, 'find_visible', visible)
    if message:
        with pytest.raises(RuntimeError, match=message):
            desktop_probe._close(proc, 'unique ready', 42)
    else:
        desktop_probe._close(proc, 'unique ready', 42)
    assert calls == ([] if outcome == 'changed' else [(42, 0x0010)])
    if outcome in ('slow', 'stuck'):
        assert len(waits) == 2 and 14 < sum(waits) <= 25
    elif outcome == 'still_open':
        assert len(waits) == 1 and waits[0] <= 5
