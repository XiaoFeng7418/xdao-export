"""Desktop task state across login, incomplete exports and retries."""

from types import SimpleNamespace

import pytest

from xdao.cache import CachedThread, ThreadMeta
from xdao.client import Post
from xdao.desktop import tasks
from xdao.desktop.service import Task
from xdao.settings import AppSettings
from xdao.sites import ThreadPage
from xdao.watcher import WatchResult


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
        tasks.monitor(settings, [SimpleNamespace(label='串', state='完成')], tmp_path, True, task)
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


def test_incomplete_single_thread_names_last_page_in_summary(tmp_path, monkeypatch):
    item = example(1000)
    item.meta.pages = 100
    item.truncated = True
    item.failed_pages = [101]
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', lambda *a, **k: item)
    settings = AppSettings(format_key='html', image_mode='drop')
    task = Task('export', settings)
    tasks.export(settings, ['1000'], tmp_path, True, task)
    state = task.snapshot()
    assert '不完整' in state['message'] and '第 100 页' in state['message']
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
