"""Exercise and capture the actual WebView2 document with synthetic, offline data."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from xdao.desktop import launcher  # noqa: E402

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
    raise TimeoutError(expression)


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
            for name in ("watch", "settings"):
                run(f'$("#{name}").click()')
                assert read('$("dialog[open]").getBoundingClientRect().bottom <= innerHeight')
                run('$("dialog[open]").close()')
            run('$("#advanced").open = true; $("[value=pdf]").click()')
            assert read('$("[value=folder]").disabled && $("#start").getBoundingClientRect().bottom <= innerHeight')
            run('$("#advanced").open = false; $("[value=html]").click()')
            run('$("#expand").click()')
            assert read('document.body.classList.contains("focus")')
            run('$("#expand").click()')
    run('$("#thread").value="https://www.nmbxd.com/t/12345678"')
    run('showPreview(' + json.dumps(SAMPLE) + ')')
    for theme, suffix in [("light", ""), ("dark", "-dark")]:
        run(f'mode="{theme}"; applyTheme()')
        time.sleep(0.55)
        assert read(f'document.documentElement.dataset.theme === "{theme}"')
        capture(window, out / f"screenshot{suffix}.png")
    run('showPreview({...reading, title:"<b>Title</b>", posts:[{text:"<em>Post</em>"}]})')
    time.sleep(0.18)
    assert read('''$("iframe").contentDocument === null && !$("iframe").sandbox.length &&
        $("iframe").srcdoc.includes("&lt;b&gt;Title") && $("iframe").srcdoc.includes("&lt;em&gt;Post")''')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / ".test-artifacts" / "desktop-shot")
    args = parser.parse_args()
    import webview

    args.out.mkdir(parents=True, exist_ok=True)
    create = webview.create_window
    errors = []

    def create_test_window(*a, **kw):
        window = create(*a, **kw)

        def inspect():
            try:
                inspect_window(window, args.out)
            except Exception as exc:
                errors.append(exc)
            finally:
                window.destroy()

        window.events.loaded += inspect
        return window

    with tempfile.TemporaryDirectory() as appdata, patch.dict(os.environ, APPDATA=appdata), \
            patch.object(webview, "create_window", create_test_window):
        launcher._open(webview, "")
    if errors:
        raise errors[0]
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
