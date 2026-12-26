"""Desktop task state across login, incomplete exports and retries."""

from types import SimpleNamespace

import pytest

from xdao import cache, cancel
from xdao.cache import CachedThread, ThreadMeta
from xdao.client import Post
from xdao.desktop import tasks
from xdao.desktop.service import Service, Task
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


@pytest.fixture
def check_rules(artifacts_dir, monkeypatch):
    from tests.test_cache import build_three_page_api

    api = build_three_page_api()
    api.pages[1]['Replies'][0].update(img='photo', ext='.jpg')
    api.download_image = lambda url: None
    monkeypatch.setattr(tasks, 'make_client', lambda settings: api)
    settings = AppSettings(output_dir=str(artifacts_dir), cache_dir=str(artifacts_dir / 'cache'),
                           _path=artifacts_dir / 'config.json', notify=False)
    service = Service(settings, lambda action: None)

    def run(*targets):
        service.settings.watch_targets = [target.to_dict() for target in targets]
        assert service.command('once', {'options': {}}) == {'result': {'started': True}}
        service.worker.join(5)
        assert not service.worker.is_alive()
        state = service.command('poll', {})['result']
        assert not state['running'] and state['total'] == len(targets)
        return state

    return run


@pytest.mark.parametrize('other', [None, 'txt', 'html'])
def test_single_check_distinguishes_failed_and_mixed_results(check_rules, other):
    rules = [WatchTarget('7001', max_pages=2, include_hashes=['no-match'])]
    if other:
        rules.append(WatchTarget('7001', format_key=other, image_mode='folder' if other == 'html' else 'url'))
    state = check_rules(*rules)

    assert state['done'] == len(rules) and '失败 1 个' in state['message']
    assert state['failed'] is (other is None) and state['warning']
    assert ('1 个串缺图' in state['message']) == (other == 'html')
    results = [event[2:] for event in state['events'] if event[3].startswith('No.7001')]
    assert results[0][0] == 'error' and '最多 2 页' in results[0][1] and '筛选范围内没有楼层' in results[0][1]
    if other:
        assert results[1][0] == ('warn' if other == 'html' else 'ok')
        assert '已导出' in results[1][1]


def test_single_check_reports_missing_images_and_retry_status(check_rules):
    rule = WatchTarget('7001', image_mode='folder')
    for level, detail in [('warn', '下次检查时重试'), ('error', '已保留原文档'), ('warn', '等待重试')]:
        state = check_rules(rule)
        assert state['done'] == 1 and state['warning'] and state['failed'] is (level == 'error')
        if level == 'warn':
            assert '失败 0 个' in state['message'] and '1 个串缺图' in state['message']
        else:
            assert '失败 1 个' in state['message']
        assert any(e[2] == level and '缺图 1 张' in e[3] and detail in e[3] for e in state['events'])

    clean = check_rules(WatchTarget('7001', format_key='txt'))
    assert not clean['warning'] and not clean['failed'] and '缺图' not in clean['message']


def test_cancel_single_check_keeps_earlier_image_warning(check_rules, monkeypatch):
    fetch = tasks.CachedThreadFetcher.fetch

    def cancel_second(fetcher, entry, **kwargs):
        if entry == '7002':
            raise cancel.ExportCancelled
        return fetch(fetcher, entry, **kwargs)

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', cancel_second)
    state = check_rules(WatchTarget('7001', image_mode='folder'), WatchTarget('7002'))
    assert state['cancelled'] and state['warning'] and not state.get('failed')
    assert state['done'] == 1 and '已取消' in state['message'] and '1 个串缺图' in state['message']
    assert state['events'][-1][2:] == ('warn', state['message'])


@pytest.mark.parametrize('merge,entries,filename', [
    (False, ['1000'], '1000.txt'),
    (True, ['1000', '1001'], '标题 等 2 个串.txt'),
])
def test_no_matching_posts_explains_why_the_file_was_preserved(artifacts_dir, monkeypatch, merge, entries, filename):
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', lambda _, entry, **kw: example(int(entry)))
    settings = AppSettings(format_key='txt', merge_export=merge, filename_template='{id}', include_hashes='B')
    previous = artifacts_dir / filename
    previous.write_bytes(b'keep')
    task = Task('export', settings)
    tasks.export(settings, entries, artifacts_dir, True, task)
    state = task.snapshot()
    assert previous.read_bytes() == b'keep' and not list(artifacts_dir.glob('导出报告-*.txt'))
    assert state['failed'] and state['warning'] and not state['incomplete']
    assert state['done'] == state['total'] == len(entries)
    assert f'失败 {len(entries)} 个' in state['message'] and '已保留同名文件' in state['message']
    assert '检查指定作者和抓取范围' in state['message'] and '跳过' not in state['message']
    assert state['events'][-1][2:] == ('error', state['message'])


def test_no_matching_posts_keeps_other_batch_results(artifacts_dir, monkeypatch):
    def fetch(fetcher, entry, **kwargs):
        item = example(int(entry))
        if entry in ('1000', '1001'):
            item.posts[0].user_hash = 'B'
            item.posts[0].is_po = False
        if entry == '1003':
            item.truncated = True
            item.failed_pages = [2]
        return item

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    settings = AppSettings(format_key='txt', filename_template='{id}', scope='po')
    for entry in ('1000', '1001'):
        (artifacts_dir / f'{entry}.txt').write_bytes(b'keep')
    task = Task('export', settings)
    tasks.export(settings, ['1000', '1001', '1002', '1003'], artifacts_dir, True, task)
    state = task.snapshot()
    assert not state['failed'] and state['warning'] and state['incomplete']
    assert state['message'].startswith('成功 1 个串，失败 2 个，不完整 1 个')
    assert state['message'].count('已保留同名文件') == 1 and '检查指定作者和抓取范围' in state['message']
    report, = artifacts_dir.glob('导出报告-*.txt')
    assert '1003（未完整）.txt' in report.read_text(encoding='utf-8')


def test_cancel_after_no_matching_posts_preserves_the_warning(artifacts_dir, monkeypatch):
    def fetch(fetcher, entry, **kwargs):
        if entry == '1001':
            raise cancel.ExportCancelled
        return example(int(entry))

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    settings = AppSettings(output_dir=str(artifacts_dir), _path=artifacts_dir / 'config.json',
                           format_key='txt', filename_template='{id}', include_hashes='B')
    (artifacts_dir / '1000.txt').write_bytes(b'keep')
    service = Service(settings, lambda action: None)
    assert service.command('export', {'text': '1000\n1001', 'options': {}}) == {'result': {'started': True}}
    service.worker.join(5)
    state = service.command('poll', {})['result']
    assert not state['running'] and state['cancelled'] and not state.get('failed')
    assert state['message'].startswith('已取消') and '失败 1 个' in state['message']
    assert '已保留同名文件' in state['message'] and '检查指定作者和抓取范围' in state['message']


def test_other_errors_do_not_trigger_the_filter_warning(artifacts_dir, monkeypatch):
    from xdao.exporters.base import NoMatchingPosts

    def fail(*args, **kwargs):
        raise OSError(str(NoMatchingPosts()))

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fail)
    settings = AppSettings(format_key='txt', include_hashes='B')
    task = Task('export', settings)
    tasks.export(settings, ['1000'], artifacts_dir, True, task)
    state = task.snapshot()
    assert state['failed'] and state['message'] == '成功 0 个串，失败 1 个'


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
    assert '全部跳过' in state['message'] and '1 个串' in state['message'] and '未更新' in state['message']
