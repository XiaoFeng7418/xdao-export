"""Exercise and capture the actual WebView2 document with synthetic, offline data."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from xdao.cache import CachedThread, ThreadMeta  # noqa: E402
from xdao.client import Post  # noqa: E402
from xdao.desktop import launcher, tasks  # noqa: E402
from xdao.exporters import PdfBuilder, PdfError  # noqa: E402
from xdao.settings import AppSettings  # noqa: E402

SAMPLE = {
    "site": "xdao", "id": "12345678", "title": "海边的日子，和一座白色灯塔", "pages": 3, "replies": 47,
    "posts": [
        dict(author="7uNew", time="06-01  17:28", po=True, floor=1,
             text="六月的第一天，搬到了海边。\n\n傍晚沿着防波堤散步，遇见一座白色的灯塔。太阳快落下去的时候，整片海都变成了橘子汽水的颜色。", images=2),
        dict(author="6vQxA", time="06-01  18:03", po=False, floor=2,
             text=">>12345678\n想起以前住过的小岛。晚上开着窗，就能听见很远的汽笛声。", images=0),
        dict(author="7uNew", time="06-01  18:19", po=True, floor=3,
             text="明天打算早起，去码头看第一班渡船。", images=0),
    ],
}


def capture(window, target: Path) -> None:
    from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
    from System import Func, Object
    from System.IO import MemoryStream

    view = window.native.webview
    stream = MemoryStream()
    try:
        task = view.Invoke(Func[Object](lambda: view.CoreWebView2.CapturePreviewAsync(
            CoreWebView2CapturePreviewImageFormat.Png, stream)))
        if not task.Wait(5000):
            raise TimeoutError("WebView2 截图超时")
        data = bytes(stream.ToArray())
        assert data.startswith(b"\x89PNG") and len(data) > 6000
        target.write_bytes(data)
        print(target.name, len(data), flush=True)
    finally:
        stream.Dispose()


def wait_for(window, expression: str) -> None:
    for _ in range(120):
        if window.evaluate_js(expression):
            return
        time.sleep(0.05)
    detail = window.evaluate_js('[ $("#toast").textContent, $("output").textContent ]')
    raise TimeoutError(f"{expression} {detail}")


def exercise_active_options(window, out: Path) -> None:
    read, run = window.evaluate_js, window.run_js
    run('''populate("#export", {scope:"po", include_hashes:"Example", max_pages:100, until_thread_id:"1000",
           skip_existing:true, merge_export:true, use_cache:false}); formatChanged();''')
    assert read('$("#scope").hidden && !$("#editAuthors").hidden && !$("#advanced").open')
    assert read('payload().options.scope === "po" && payload().options.include_hashes === "Example"')
    assert read('''["最多 100 页","已设截止串号","跳过已有","合并导出","缓存已关"].every(
        text => $("#activeOptions").textContent.includes(text))''')
    assert read('!$("#activeOptions").textContent.includes("Example")')
    assert read('$("#advanced").scrollWidth <= $("#advanced").clientWidth')
    time.sleep(0.2)
    capture(window, out / "active-options.png")
    run('$("#editAuthors").click()')
    assert read('$("#advanced").open && document.activeElement.name === "include_hashes"')
    run('''for (const [name, value] of Object.entries({include_hashes:" , ", max_pages:0, until_thread_id:""})) {
        const field = $("#export").elements[name];
        field.value = value;
        field.dispatchEvent(new Event("input", {bubbles:true}));
    }
    for (const name of ["skip_existing","merge_export","use_cache"]) $("#export").elements[name].click();''')
    assert read('!$("#scope").hidden && $("#scope").value === "po" && $("#editAuthors").hidden')
    assert read('!$("#activeOptions").textContent')
    run('populate("#export", {scope:"all",include_hashes:""}); $("#advanced").open=false; $(".form-body").scrollTop=0')
    print("PASS: restored filters, range summary, author edit and reset", flush=True)


def exercise_export_range(window) -> None:
    """核对原始输入、折叠提示和提交失败后的焦点，确保错误范围不会写入监控。"""
    read, run = window.evaluate_js, window.run_js

    def enter(name, value):
        run(f'''{{
          const field = $("#export").elements.{name};
          field.value = {json.dumps(value)};
          field.dispatchEvent(new Event("input", {{bubbles:true}}));
          $("#advanced").open = false;
          $("#toast").hidden = true;
        }}''')

    def check_error(name, label):
        wait_for(window, f'''!$("#monitor").open && $("#advanced").open && !$("#start").disabled &&
            document.activeElement.name === "{name}" && !$("#toast").hidden &&
            $("#toast").textContent.includes("{label}")''')
        assert read(f'''!$("#targets").children.length && !reading &&
            !document.activeElement.validity.valid && document.activeElement.selectionStart === 0 &&
            document.activeElement.selectionEnd === document.activeElement.value.length &&
            $("#activeOptions").textContent.includes("{label}无效")''')
        assert not AppSettings.load().watch_targets

    for value in ("1e2", "1e-999", "2.0", "1.5", "1.999999999999999999", "-1", "2页", "1000001"):
        enter("max_pages", value)
        assert read('$("[name=max_pages]").value') == value
        assert read('''!$("#advanced").open && $("#activeOptions").textContent === "页数无效" &&
            !$("[name=max_pages]").validity.valid''')

    for action in ('$("#preview").click()', 'window.dispatchEvent(new KeyboardEvent("keydown",{ctrlKey:true,key:"Enter"}))',
                   '$("#watch").click(); $("#add").click()'):
        enter("max_pages", "1e-999")
        run(action)
        check_error("max_pages", "页数")
    for value, expected in ((" ００８ ", 8), ("1000000", 1000000), ("0", 0), ("", 0)):
        enter("max_pages", value)
        assert read('payload().options.max_pages') == expected
        assert read('$("#activeOptions").textContent') == (f"最多 {expected} 页" if expected else "")

    enter("until_thread_id", "1000.5")
    run('$("#watch").click(); $("#add").click()')
    check_error("until_thread_id", "截止串号")
    assert read('$("[name=until_thread_id]").value === "1000.5"')
    enter("until_thread_id", "https://www.nmbxd.com/t/1000?page=2")
    run('$("#preview").click()')
    wait_for(window, '!!reading && reading.id === "1000" && !$("#start").disabled')
    enter("until_thread_id", "")
    assert read('!reading && !$("#activeOptions").textContent')
    print("PASS: strict page limits, range errors and watch list unchanged after invalid input", flush=True)


def inspect_window(window, out: Path) -> None:
    read, run = window.evaluate_js, window.run_js
    wait_for(window, '!document.querySelector("#theme").disabled')
    run('$("#folder span").textContent = "文档 / X岛备份";')
    for width, height in [(940, 680), (984, 688), (1160, 780)]:
        window.resize(width, height)
        time.sleep(0.35)
        actual = read('''[innerWidth,innerHeight,document.documentElement.scrollWidth,
            document.documentElement.scrollHeight,$("#start").getBoundingClientRect().bottom,
            $(".form-body").scrollHeight-$(".form-body").clientHeight]''')
        print((width, height), actual, flush=True)
        assert actual[:2] == actual[2:4] and actual[4] <= actual[1] and actual[5] <= 1
        if width == 940:
            capture(window, out / "empty.png")
            exercise_active_options(window, out)
            for name in ("watch", "settings"):
                run(f'$("#{name}").click()')
                assert read('$("dialog[open]").getBoundingClientRect().bottom <= innerHeight')
                run('$("dialog[open]").close()')
            run('$("#advanced").open = true; $("[value=pdf]").click()')
            assert read('$("[value=folder]").disabled && $("#start").getBoundingClientRect().bottom <= innerHeight')
            assert read('$("[name=max_pages]").offsetTop === $("[name=until_thread_id]").offsetTop')
            run('$("[name=merge_export]").click(); $("[value=epub]").click()')
            assert read('$("[name=merge_export]").disabled && !payload().options.merge_export && '
                        '$("#mergeLabel").textContent.includes("逐串保存") && !$("#activeOptions").textContent')
            run('$("[value=html]").click()')
            assert read('!$("[name=merge_export]").disabled && payload().options.merge_export')
            assert read('$("#activeOptions").textContent.includes("合并导出")')
            run('$("[name=merge_export]").click(); $("#advanced").open = false')
            run('$("#expand").click()')
            assert read('document.body.classList.contains("focus")')
            run('$("#expand").click()')
    run('$("#thread").value="https://www.nmbxd.com/t/12345678"')
    run('$("#preview").click()')
    wait_for(window, '!!reading && !$("#start").disabled')
    assert read('reading.id === "12345678" && !!$("iframe").srcdoc')
    for theme, suffix in [("light", ""), ("dark", "-dark")]:
        if read('document.documentElement.dataset.theme') != theme:
            run('$("#theme").click()')
        time.sleep(0.55)
        assert read(f'document.documentElement.dataset.theme === "{theme}"')
        capture(window, out / f"screenshot{suffix}.png")
    run('$("[name=until_thread_id]").value="1000"; $("[name=until_thread_id]").dispatchEvent(new Event("input"))')
    assert read('!reading && $("iframe").hidden && !$("iframe").hasAttribute("srcdoc")')
    run('$("#thread").value="1002\\n1000"; $("#thread").dispatchEvent(new Event("input"))')
    assert read('!reading && $("iframe").hidden')
    run('$("#preview").click()')
    wait_for(window, '!!reading && !$("#start").disabled')
    time.sleep(0.18)
    assert read('''$("iframe").contentDocument === null && !$("iframe").sandbox.length &&
        reading.id === "1000" && $("iframe").srcdoc.includes("&lt;b&gt;Title") &&
        $("iframe").srcdoc.includes("<blockquote>&gt;&gt;No.12\\n&gt;&gt;Po.34\\n&gt;&gt;56</blockquote>") &&
        $("iframe").srcdoc.includes("<p>&gt;&gt;No.78 is text\\n&lt;em&gt;Post") &&
        $("iframe").srcdoc.includes("本页有 31 层符合条件，仅预览前 30 层")''')
    run('$("#preview").click(); $("[name=until_thread_id]").value=""; '
        '$("[name=until_thread_id]").dispatchEvent(new Event("input"))')
    wait_for(window, '!$("#start").disabled')
    assert read('!reading && $("iframe").hidden && $("#status").hidden')
    run('$("#thread").value="1000"; $("#thread").dispatchEvent(new Event("input"))')
    exercise_export_range(window)


def exercise_login(window, attempts) -> None:
    """Cancel, then complete a native dialog without losing the current workspace."""
    read, run = window.evaluate_js, window.run_js
    run('$("#preview").click()')
    wait_for(window, '!!reading && !$("#start").disabled')
    run('$("#account").click(); $("#account").click()')
    wait_for(window, '!$("#account").disabled')
    assert attempts == [True] and window.native.Enabled
    assert read('!!reading && !prefs.signed_in && $("#thread").value === "1000"')
    run('$("#settings").click(); $("[name=export_font_size]").value=17; $("#login").click()')
    wait_for(window, '!$("#login").disabled && prefs.temporary_login')
    assert attempts == [True, True] and window.native.Enabled
    assert read('''$("#preferences").open && $("[name=export_font_size]").value === "17" &&
        $("#thread").value === "1000" && !reading && $("#account").textContent === "本次登录"''')
    assert not AppSettings.load().userhash
    print("PASS: native login, cancellation, workspace and unsaved settings preserved", flush=True)


def exercise_relogin(window, attempts, exports) -> None:
    """缺页后在专注阅读中重新登录，保留输入并等待用户手动重试。"""
    read, run = window.evaluate_js, window.run_js
    assert read('$("#relogin").hidden')
    run('$("#thread").value="1001"; $("#thread").dispatchEvent(new Event("input")); $("#start").click()')
    wait_for(window, '!$("#relogin").hidden && !$("#start").disabled')
    assert read('$("output").textContent.includes("第 101 页") && $("#cancel").hidden')
    run('$("#expand").click()')
    assert read('$("#start").offsetWidth === 0 && $("#relogin").offsetWidth > 0')
    run('$("#relogin").click()')
    wait_for(window, '!$("#start").disabled')
    assert attempts == [True] * 3 and read('!$("#relogin").hidden && $("#thread").value === "1001"')
    assert read('document.body.classList.contains("focus") && $("#start").offsetWidth === 0')
    run('$("#relogin").click()')
    wait_for(window, '$("#relogin").hidden && !$("#start").disabled && $("output").textContent.includes("同一窗口")')
    assert read('!document.body.classList.contains("focus") && $("#start").offsetWidth > 0')
    assert read('$("#thread").value === "1001" && $("[value=txt]").checked')
    assert read('$("output").textContent.includes("第 101 页") && $("output").dataset.level === "warn"')
    assert attempts == [True] * 4 and exports == ["1000", "1001"] and window.native.Enabled
    run('$("#thread").value="1000"; $("#thread").dispatchEvent(new Event("input"))')
    assert read('''$("#thread").value === "1000" && $("#relogin").hidden && $("output").dataset.level === "warn" &&
        $("output").textContent.includes("第 101 页") && !$("output").textContent.includes("同一窗口")''')
    print("PASS: incomplete export, cancel login, reveal manual retry and clear it on list edit", flush=True)


def exercise_export_warnings(window, output: Path) -> None:
    """核对 PDF 回退、部分失败、跳过已有、作者无匹配和重试时的提示。"""
    run, read = window.run_js, window.evaluate_js
    run('$("[value=pdf]").click(); $("#start").click()')
    wait_for(window, '!$("#start").disabled && $("output").textContent.includes("改存 HTML 1 份")')
    assert read('$("output").dataset.level === "warn"')
    assert len(list(output.glob("*.html"))) == 1 and not list(output.glob("*.pdf"))
    run('$("#level").value="warn"; $("#level").dispatchEvent(new Event("change"))')
    assert read('all("#logs li").some(li => !li.hidden && li.textContent.includes("改存 HTML"))')
    run('$("#level").value="all"; $("#level").dispatchEvent(new Event("change"))')
    run('$("[value=txt]").click(); $("[name=skip_existing]").checked=true; '
        '$("#thread").value="1000\\n1002"; $("#thread").dispatchEvent(new Event("input")); $("#start").click()')
    wait_for(window, '!$("#start").disabled && $("output").textContent.includes("跳过已有成品 1 个串")')
    assert read('$("output").dataset.level === "warn" && $("output").textContent.includes("失败 1 个")')
    previous = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.glob("*.txt")}
    assert previous
    run('$("#thread").value="1000"; $("#thread").dispatchEvent(new Event("input")); $("#start").click()')
    wait_for(window, '!$("#start").disabled && $("output").textContent.includes("全部跳过")')
    assert read('!$("output").dataset.level && $("output").textContent.includes("取消「跳过已有」") && $("#relogin").hidden')
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.glob("*.txt")} == previous
    run('$("[name=skip_existing]").checked=false; $("[name=include_hashes]").value="Absent"; '
        '$("[name=include_hashes]").dispatchEvent(new Event("input")); $("#start").click()')
    wait_for(window, '!$("#start").disabled && $("output").textContent.includes("已保留同名文件")')
    assert read('$("output").dataset.level === "error" && $("#relogin").hidden')
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.glob("*.txt")} == previous
    run('$("[name=include_hashes]").value=""; $("[name=include_hashes]").dispatchEvent(new Event("input")); '
        '$("#start").click()')
    wait_for(window, '!$("#start").disabled && $("output").textContent.includes("成功 1 个串")')
    assert read('!$("output").dataset.level')
    print("PASS: PDF fallback, skipped output, partial failure, empty author filter protection and successful retry", flush=True)


def exercise_controls(window, output: Path, watching: threading.Event, attempts, exports) -> None:
    run = window.run_js
    run('$("#save").click()')
    wait_for(window, '!$("#preferences").open')
    assert AppSettings.load().export_font_size == 17
    run('$("#preview").click()')
    wait_for(window, '!!reading && !$("#start").disabled')
    run('$("[value=txt]").click(); window.dispatchEvent(new KeyboardEvent("keydown",{ctrlKey:true,key:"Enter"}))')
    wait_for(window, '!$("#start").disabled && $("output").textContent.includes("成功 1 个串")')
    assert len(list(output.glob("*.txt"))) == 1
    exercise_relogin(window, attempts, exports)
    exercise_export_warnings(window, output)
    assert AppSettings.load().use_cache
    run('$("[name=verify_cached]").checked=true; $("[name=use_cache]").click(); $("#watch").click(); $("#add").click()')
    assert window.evaluate_js('$("[name=verify_cached]").disabled && $("#watchNoCache").offsetWidth > 0')
    wait_for(window, '!$("#loop").disabled && $("#targets").children.length === 1')
    run('$("[name=notify]").checked=false; $("#loop").click()')
    assert watching.wait(5)
    assert not AppSettings.load().use_cache
    wait_for(window, '!$("#cancel").hidden && !$("#monitor").open')
    run('$("#cancel").click()')
    wait_for(window, '!$("#start").disabled && $("output").textContent === "已停止监控"')
    run('$("[name=use_cache]").click(); $("#watch").click(); $("#targets button").click()')
    assert window.evaluate_js('$("#watchNoCache").hidden && !$("[name=verify_cached]").disabled && '
                              '$("[name=verify_cached]").checked && $("[name=verify_cached]").offsetWidth > 0')
    wait_for(window, '$("#loop").disabled && !$("#targets").children.length')
    assert not AppSettings.load().watch_targets and not AppSettings.load().userhash
    run('$("#monitor").close(); $("#settings").click(); $("#classic").click()')
    if not window.events.closed.wait(10):
        raise TimeoutError("切换经典界面超时")
    print("PASS: preview, isolation, themes, preferences, Ctrl+Enter export, monitoring and cancellation", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / ".test-artifacts" / "desktop-shot")
    args = parser.parse_args()
    import webview

    args.out.mkdir(parents=True, exist_ok=True)
    create = webview.create_window
    errors = []
    loaded = threading.Event()
    watching = threading.Event()
    classic = []
    confirmations = []
    attempts = []
    active_client = None

    def offline_dialog(dialog):
        nonlocal active_client
        # 替代登录表单请求，保留在 Tk 线程中关闭对话框的流程。
        try:
            attempts.append(bool(dialog.winfo_viewable() and dialog.master.state() == "withdrawn"))
            if len(attempts) in (2, 4):
                dialog.remember_var.set(False)
                dialog.userhash = "offline-example"
                active_client = dialog.client
        except Exception as exc:
            errors.append(AssertionError(type(exc).__name__))
        finally:
            dialog.destroy()

    def preview(settings, entry, *, client=None):
        assert client is active_client
        if entry == "1000":
            text = ">>No.12\n>>Po.34\n>>56\n>>No.78 is text\n<em>Post</em>"
            posts = [dict(SAMPLE["posts"][0], text=text, floor=i) for i in range(1, 31)]
            return dict(SAMPLE, id=entry, title="<b>Title</b>", posts=posts, matched=31)
        assert entry == SAMPLE["id"]
        return SAMPLE

    requests = []
    exports = []

    class SampleFetcher(tasks.CachedThreadFetcher):
        def fetch(self, entry, **kwargs):
            exports.append(entry)
            if entry == "1002":
                raise OSError("离线模拟单串读取失败")
            post = Post(int(entry), "Alpha", "", "", "离线导出样本", "", "", "", 0, is_po=True)
            if entry == "1001":
                return CachedThread(ThreadMeta(1001, "测试", "Alpha", 2000, pages=100), [post],
                                    truncated=True, failed_pages=[101], suggest_login=True)
            return CachedThread(ThreadMeta(int(entry), "测试", "Alpha", 1), [post])

    class WatchFetcher(tasks.CachedThreadFetcher):
        # 保留真实的监控、抓页与停止逻辑，只替换网络请求。等界面发出停止信号才返回首页。
        def fetch(self, entry, **kwargs):
            if self.use_cache or self._client.image_cache_dir is not None:
                errors.append(AssertionError("监控未采用主窗口中刚关闭的缓存选项"))

            def page(thread_id, page):
                requests.append((thread_id, page))
                watching.set()
                if self.stop is None or not self.stop.wait(12):
                    errors.append(TimeoutError("停止信号未传到正在抓取的页面"))
                return {"id": thread_id, "ReplyCount": 47, "Replies": []}

            with patch.object(self._client, "fetch_thread_page", page):
                return super().fetch(entry, **kwargs)

    def classic_app(root):
        app = original_app(root, maintenance=False)
        root.after(350, root.destroy)
        classic.append(True)
        return app

    def create_test_window(*a, **kw):
        window = create(*a, **kw)
        def confirm(title, message):
            confirmations.append(message)
            return True

        window.create_confirmation_dialog = confirm

        def inspect():
            loaded.set()
            print("WebView2: document loaded", flush=True)
            try:
                inspect_window(window, args.out)
                exercise_login(window, attempts)
                exercise_controls(window, output, watching, attempts, exports)
            except Exception as exc:
                errors.append(exc)
                window.destroy()

        window.events.loaded += inspect
        return window

    from xdao import gui

    original_app = gui.App
    with tempfile.TemporaryDirectory() as appdata, patch.dict(os.environ, APPDATA=appdata), \
            patch.object(webview, "create_window", create_test_window), patch.object(gui, "App", classic_app), \
            patch.object(PdfBuilder, "render_pdf", side_effect=PdfError("离线模拟 PDF 失败")), \
            patch.object(gui.LoginDialog, "_load_form", offline_dialog), \
            patch.object(tasks, "preview", preview), patch.object(tasks, "CachedThreadFetcher", SampleFetcher), \
            patch.object(tasks.watcher, "CachedThreadFetcher", WatchFetcher):
        output = Path(appdata) / "output"
        if not AppSettings(output_dir=str(output)).save():
            raise RuntimeError("无法初始化演示配置")
        status = launcher.run_desktop()
    if errors:
        raise errors[0]
    if status:
        stage = "界面握手" if loaded.is_set() else "文档加载"
        raise RuntimeError(f"WebView2 启动失败（{stage}，退出码 {status}）")
    assert requests == [(1000, 1)], requests
    assert "临时登录将结束" in confirmations[-1]
    if not classic:
        raise RuntimeError("未能切换至经典界面")
    print("PASS: WebView2 to Tk", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
