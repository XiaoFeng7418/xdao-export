"""用本机 Chrome 或 Edge 验证打印效果。设置 XDAO_PDF_TEST=1 后运行。"""

from __future__ import annotations

import os
import re
import zlib
from pathlib import Path

import pytest

from tests import FakeClient, sample_thread
from xdao.exporters.pdf import PdfBuilder, PdfError, find_browser, render_html_to_pdf
from xdao.pdf_opts import PdfOptions

SAMPLE_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>纸张测试</title>
<style>@page { size: A4; margin: 20mm; } body { font-family: sans-serif; }</style>
</head><body><h1>介质尺寸测试</h1><p>这一段用来确认纸张参数真的传给了浏览器。</p>
</body></html>
"""

MEDIABOX_RE = re.compile(rb"/MediaBox\s*\[\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s*\]")

# A4 与 A3 的宽度（点，1 英寸 = 72 点）。浏览器给的是带小数的近似值，所以留 3 点余量。
A4_WIDTH_PT = 595.0
A3_WIDTH_PT = 842.0
TOLERANCE_PT = 3.0

_INTEGRATION_ENABLED = os.environ.get("XDAO_PDF_TEST") == "1"

try:
    _REAL_BROWSER = find_browser()
except PdfError:  # pragma: no cover - 没装浏览器
    _REAL_BROWSER = None


pytestmark = pytest.mark.skipif(
    not (_REAL_BROWSER and _INTEGRATION_ENABLED),
    reason="需要本机 Chrome 或 Edge 并设置 XDAO_PDF_TEST=1",
)


def media_box(path: Path) -> tuple[float, float, float, float]:
    """读出 PDF 第一页的 MediaBox（纯标准库：正则扫裸字节）。"""
    data = path.read_bytes()
    match = MEDIABOX_RE.search(data)
    if match is None:
        # 对象流可能被 FlateDecode 压着，解一层再找。
        for chunk in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
            if not chunk:
                continue
            try:
                plain = zlib.decompress(chunk)
            except zlib.error:
                continue
            match = MEDIABOX_RE.search(plain)
            if match is not None:
                break
    assert match is not None, "PDF 里没有 MediaBox，产物可能不完整"
    x0, y0, x1, y1 = (float(item) for item in match.groups())
    return x0, y0, x1, y1


def test_real_browser_honours_the_paper_size(artifacts_dir: Path) -> None:
    """显式设置 A3 时，页面应采用 A3 纵向尺寸。"""
    assert _REAL_BROWSER is not None
    target = artifacts_dir / "a3.pdf"
    render_html_to_pdf(
        SAMPLE_HTML,
        target,
        browser_path=str(_REAL_BROWSER.path),
        options=PdfOptions(paper="a3"),
        timeout=180,
    )
    assert target.read_bytes()[:4] == b"%PDF"
    _, _, width, height = media_box(target)
    assert abs(width - A3_WIDTH_PT) <= TOLERANCE_PT, (width, height)
    assert width < height, "默认是纵向"


def test_real_browser_default_keeps_the_page_style(artifacts_dir: Path) -> None:
    """默认设置沿用网页的 A4 样式。"""
    assert _REAL_BROWSER is not None
    target = artifacts_dir / "default.pdf"
    render_html_to_pdf(
        SAMPLE_HTML,
        target,
        browser_path=str(_REAL_BROWSER.path),
        timeout=180,
    )
    assert target.read_bytes()[:4] == b"%PDF"
    _, _, width, height = media_box(target)
    assert abs(width - A4_WIDTH_PT) <= TOLERANCE_PT, (width, height)


# 265 mm 的正文在 A4 无边距时可放入一页，宽边距时会排到第二页。
MARGIN_SENSITIVE_BLOCK_MM = 265
MARGIN_SAMPLE_HTML = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<style>@page {{ size: A4; }} html, body {{ margin: 0; padding: 0; }}
.block {{ height: {MARGIN_SENSITIVE_BLOCK_MM}mm; background: #eef; }}</style></head>
<body><div class="block">边距测试</div></body></html>
"""

PAGE_OBJECT_RE = re.compile(rb"/Type\s*/Page[^s]")


def page_count(path: Path) -> int:
    """数产物里有几个页面对象（纯标准库）。"""
    return len(PAGE_OBJECT_RE.findall(path.read_bytes()))


def test_real_browser_honours_the_margins(artifacts_dir: Path) -> None:
    """用页数差异验证边距设置。"""
    assert _REAL_BROWSER is not None
    counts = {}
    for margin, expected in (("none", 1), ("wide", 2)):
        target = artifacts_dir / f"margin_{margin}.pdf"
        render_html_to_pdf(
            MARGIN_SAMPLE_HTML,
            target,
            browser_path=str(_REAL_BROWSER.path),
            options=PdfOptions(paper="a4", margin=margin),
            timeout=180,
        )
        counts[margin] = page_count(target)
        assert counts[margin] == expected, (margin, counts)
    assert counts["none"] < counts["wide"], counts


def test_real_export_template_respects_custom_margins(artifacts_dir: Path) -> None:
    """用实际导出样式打印等高正文，检查模板是否覆盖了用户的边距。"""
    assert _REAL_BROWSER is not None
    for mm, expected in ((4, 1), (34, 2)):
        options = PdfOptions(paper="a4", margin_mm=mm)
        builder = PdfBuilder(FakeClient(), pdf_options=options, browser_path=str(_REAL_BROWSER.path))
        head = builder._html.build(sample_thread()).split("</head>")[0]
        html = head + '</head><body><div style="height:250mm">正文</div></body></html>'
        target = artifacts_dir / f"export-{mm}.pdf"
        builder.render_pdf(html, artifacts_dir, target)
        assert page_count(target) == expected, mm


def test_real_export_landscape_with_default_paper(artifacts_dir: Path) -> None:
    assert _REAL_BROWSER is not None
    builder = PdfBuilder(
        FakeClient(), pdf_options=PdfOptions(orientation="landscape"), browser_path=str(_REAL_BROWSER.path)
    )
    target = builder.build(sample_thread(), output_pdf=artifacts_dir / "landscape.pdf")
    _, _, width, height = media_box(target)
    assert width > height, (width, height)


def test_real_browser_waits_for_the_requested_document(artifacts_dir: Path, monkeypatch) -> None:
    """先加载一页空白的中转页，确认打印的是后续两页正文。"""
    from xdao import browser_login

    assert _REAL_BROWSER is not None
    browser = browser_login.LoginBrowser

    def delayed_browser(info, profile, **options):
        source = profile.parent / "source.html"
        assert options["start_url"] == source.as_uri()
        assert options["headless"] and not options["attach_live"]
        initial = source.with_name("initial.html")
        initial.write_text(
            '<!DOCTYPE html><meta http-equiv="refresh" content="1;url=source.html"><body></body>',
            encoding="utf-8",
        )
        options["start_url"] = initial.as_uri()
        return browser(info, profile, **options)

    monkeypatch.setattr(browser_login, "LoginBrowser", delayed_browser)
    target = artifacts_dir / "路径 # 50%" / "结果.pdf"
    render_html_to_pdf(
        MARGIN_SAMPLE_HTML,
        target,
        browser_path=str(_REAL_BROWSER.path),
        options=PdfOptions(paper="a4", margin="wide"),
        timeout=180,
    )
    assert page_count(target) == 2


def test_real_browser_honours_the_page_ranges(artifacts_dir: Path) -> None:
    """同一份文档打印两次，指定范围后应只保留第一页。"""
    assert _REAL_BROWSER is not None
    full = artifacts_dir / "ranges_full.pdf"
    part = artifacts_dir / "ranges_first.pdf"
    common = dict(browser_path=str(_REAL_BROWSER.path), timeout=180)
    render_html_to_pdf(
        MARGIN_SAMPLE_HTML, full, options=PdfOptions(paper="a4", margin="wide"), **common
    )
    render_html_to_pdf(
        MARGIN_SAMPLE_HTML,
        part,
        options=PdfOptions(paper="a4", margin="wide", page_ranges="1"),
        **common,
    )
    assert page_count(full) == 2, page_count(full)
    assert page_count(part) == 1, "页码范围没生效，产物还是两页"


if __name__ == "__main__":  # pragma: no cover - 手动跑一把
    raise SystemExit(pytest.main([__file__, "-v", "-s"]))
