"""Desktop task state across login, incomplete exports and retries."""

from types import SimpleNamespace

import pytest

from xdao import cache
from xdao.cache import CachedThread, ThreadMeta
from xdao.client import Post
from xdao.desktop import tasks
from xdao.desktop.service import Task
from xdao.exporters import PdfBuilder, PdfError
from xdao.settings import AppSettings
from xdao.sites import ThreadPage
from xdao.watcher import WatchResult, WatchTarget


def example(number):
    return CachedThread(ThreadMeta(number, '标题', 'A', 0),
                        [Post(number, 'A', '', '', '正文', '', '', '', 0, is_po=True)])


@pytest.mark.parametrize('kind', ['preview', 'export', 'once', 'watch'])
def test_each_task_uses_the_native_login_client_and_current_network_settings(kind, tmp_path, monkeypatch):
    settings = AppSettings(timeout=31, notify=False, use_cache=False, image_mode='drop')
    task = Task(kind, settings)
    configured, used = [], []
    task.client = SimpleNamespace(apply_config=configured.append)
    monkeypatch.setattr(tasks, 'make_client', lambda s: pytest.fail('lost the native login client'))
    if kind == 'preview':
        def fetch(client, number, page):
            used.append(client)
            return ThreadPage(number, '标题', 'A', 0, 1, example(number).posts).to_payload()

        adapter = SimpleNamespace(fetch_page=fetch, raise_for_error=lambda *_: None)
        monkeypatch.setattr(tasks, 'get_site_adapter', lambda site: adapter)
        tasks.preview(settings, '1000', client=task.client)
    elif kind == 'export':
        def fetch(fetcher, entry, **kwargs):
            used.append(fetcher._client)
            return example(int(entry))

        monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
        tasks.export(settings, ['1000'], tmp_path, True, task)
    else:
        def check(client, target, *args, **kwargs):
            used.append(client)
            return WatchResult(target=target)

        monkeypatch.setattr(tasks.watcher, 'check_once', check)
        monkeypatch.setattr(tasks.watcher, 'watch_forever', check)
        target = WatchTarget('1000', max_pages=2, state='完成')
        tasks.monitor(settings, [target], tmp_path, True, task)
        if kind == 'once':
            assert task.snapshot()['events'][-1][2:] == ('ok', 'No.1000（最多 2 页） · 完成')
    assert configured == [settings] and used == [task.client]
    assert 'client' not in task.snapshot()


@pytest.mark.parametrize('merge', [False, True])
def test_partial_count_does_not_include_recovered_retries(tmp_path, monkeypatch, merge):
    def fetch(fetcher, entry, **kwargs):
        item = example(int(entry))
        if entry == '1000':
            item.retry_note = '补抓成功。'
        else:
            item.truncated = True
            item.failed_pages = [101]
            item.retry_note = '第 101 页重复，只保存到第 100 页。'
        return item

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    settings = AppSettings(merge_export=merge, format_key='html', image_mode='drop')
    task = Task('export', settings)
    tasks.export(settings, ['1000', '1001'], tmp_path, True, task)
    state = task.snapshot()
    assert '成功 1 个串' in state['message'] and '不完整 1 个' in state['message']
    assert state['incomplete'] and state['events'][-1][2] == 'warn'
    report, = tmp_path.glob('导出报告-*.txt')
    text = report.read_text(encoding='utf-8')
    assert '第 101 页重复' in text and '补抓成功' not in text
    assert any(e[2:] == ('info', '补抓成功。') for e in state['events'])
    warning, = [e[3] for e in state['events'] if '未登录' in e[3]]
    assert '可能受限' in warning and '前 100 页' not in warning


@pytest.mark.parametrize('suggest', [True, False])
def test_incomplete_single_thread_names_last_page_in_summary(tmp_path, monkeypatch, suggest):
    item = example(1000)
    item.meta.pages = 100
    item.truncated = True
    item.suggest_login = suggest
    item.failed_pages = [101]
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', lambda *a, **k: item)
    settings = AppSettings(format_key='html', image_mode='drop')
    task = Task('export', settings)
    tasks.export(settings, ['1000'], tmp_path, True, task)
    state = task.snapshot()
    assert '不完整' in state['message'] and '第 100 页' in state['message']
    assert state.get('suggest_login', False) is suggest
    assert '成功' not in state['message']
    assert list(tmp_path.glob('导出报告-*.txt'))


@pytest.mark.parametrize('last,failed', [(100, [101]), (281, [81, 104])])
def test_missing_pages_keep_the_original_and_report_the_actual_gap(tmp_path, monkeypatch, last, failed):
    item = example(1000)
    item.meta.pages = last
    item.truncated = True
    item.failed_pages = failed
    item.retry_note = f'第 {failed[0]} 页未抓到，请保留缓存重试。'
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', lambda *a, **k: item)
    settings = AppSettings(format_key='html', image_mode='drop', filename_template='{id}')
    original = tmp_path / '1000.html'
    original.write_bytes(b'keep')
    task = Task('export', settings)
    tasks.export(settings, ['1000'], tmp_path, True, task)
    assert original.read_bytes() == b'keep'
    assert (tmp_path / '1000（未完整）.html').stat().st_size
    state = task.snapshot()
    assert state['incomplete'] and f'第 {failed[0]} 页' in state['message']
    assert any(item.retry_note in event[3] for event in state['events'][-2:])
    if failed[0] < last:
        assert '只保存到' not in state['message']


@pytest.mark.parametrize('limit,last,reason', [(2, 2, '页数上限'), (0, 5, '安全上限'), (0, 3, '未导出全部内容')])
def test_single_truncated_summary_identifies_the_actual_limit(tmp_path, monkeypatch, limit, last, reason):
    monkeypatch.setattr(cache, 'SAFETY_MAX_PAGES', 5)
    item = example(1000)
    item.meta.pages = last
    item.truncated = True
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', lambda *a, **k: item)
    settings = AppSettings(max_pages=limit, format_key='html', image_mode='drop', filename_template='{id}')
    normal = tmp_path / '1000.html'
    normal.write_bytes(b'previous export')
    task = Task('export', settings)
    tasks.export(settings, ['1000'], tmp_path, True, task)
    state = task.snapshot()
    assert state['incomplete'] is (limit == 0)
    assert bool(list(tmp_path.glob('导出报告-*.txt'))) is (limit == 0)
    assert reason in state['message'] and f'第 {last} 页' in state['message']
    assert ('安全上限' in state['message']) == (last == 5)
    assert ('页数上限' in state['message']) == (limit > 0)
    assert (normal.read_bytes() == b'previous export') is (limit == 0)
    assert (tmp_path / '1000（未完整）.html').is_file() is (limit == 0)


@pytest.mark.parametrize('merge', [False, True])
@pytest.mark.parametrize('missing_page', [False, True])
def test_single_image_warning_can_coexist_with_missing_pages(tmp_path, monkeypatch, merge, missing_page):
    item = example(1000)
    if missing_page:
        item.truncated = True
        item.failed_pages = [2]

    def save(*args, **kwargs):
        path = tmp_path / '1000.html'
        path.write_bytes(b'content')
        return path

    exporter = SimpleNamespace(supports_merge=True, save=save, save_many=save,
                               missing_images=['https://cdn.example/missing.jpg'])
    monkeypatch.setattr(tasks, 'create_exporter', lambda *a, **k: exporter)
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', lambda *a, **k: item)
    settings = AppSettings(format_key='html', merge_export=merge)
    task = Task('export', settings)
    tasks.export(settings, ['1000'], tmp_path, True, task)
    state = task.snapshot()
    assert state['incomplete'] and '部分图片未下载' in state['message']
    assert ('缺第 2 页' in state['message']) == missing_page
    assert '页数上限' not in state['message']


def test_pdf_fallback_counts_only_affected_files_and_preserves_missing_pages(artifacts_dir, monkeypatch):
    def fetch(fetcher, entry, **kwargs):
        item = example(int(entry))
        if entry == '1001':
            item.truncated = True
            item.failed_pages = [2]
        return item

    def unavailable(*args, **kwargs):
        raise PdfError('offline')

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    monkeypatch.setattr(PdfBuilder, 'render_pdf', unavailable)
    settings = AppSettings(format_key='pdf', image_mode='drop', filename_template='{id}', skip_existing=True)
    task = Task('export', settings)
    (artifacts_dir / '1000.html').write_bytes(b'keep')
    (artifacts_dir / '1002.pdf').write_bytes(b'keep')
    tasks.export(settings, ['1000', '1001', '1002'], artifacts_dir, True, task)
    state = task.snapshot()
    assert state['warning'] and state['incomplete'] and not state['failed']
    assert '成功 0 个串，失败 0 个，不完整 1 个，跳过已有成品 2 个串' in state['message']
    assert '改存 HTML 1 份，跳过已有 HTML 1 份' in state['message']
    report, = artifacts_dir.glob('导出报告-*.txt')
    assert '1001（未完整）.html' in report.read_text(encoding='utf-8')
    assert (artifacts_dir / '1000.html').read_bytes() == (artifacts_dir / '1002.pdf').read_bytes() == b'keep'

    # 跳过旧 PDF 时，抓取阶段的缺页不会变成对旧文件的警告。
    item = example(1000)
    item.failed_pages = [101]
    item.truncated = item.suggest_login = True
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', lambda *a, **k: item)
    task = Task('export', settings)
    (artifacts_dir / '1000.pdf').write_bytes(b'keep')
    tasks.export(settings, ['1000'], artifacts_dir, True, task)
    state = task.snapshot()
    assert not state['warning'] and not state.get('suggest_login') and not state['incomplete']
