"""Exercise desktop tasks offline without a renderer or a real user profile."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from xdao import cancel
from xdao.cache import CachedThread, ThreadMeta
from xdao.client import Post
from xdao.desktop import options, tasks
from xdao.desktop.service import Service, Task
from xdao.exporters import PdfBuilder, PdfError
from xdao.settings import AppSettings
from xdao.sites import ThreadPage
from xdao.watcher import WatchResult


@pytest.fixture
def desktop(artifacts_dir):
    config = AppSettings(output_dir=str(artifacts_dir), _path=artifacts_dir / 'config.json')
    return Service(config, lambda action: None)


def result(service, action, **data):
    reply = service.command(action, data)
    assert 'error' not in reply, reply
    return reply['result']


def join(service):
    service.worker.join(5)
    assert not service.worker.is_alive()
    return result(service, 'poll')


def posts():
    return [Post(1000, 'Alpha', '', '', '正文<br>正文', '', '', '', 0, is_po=True),
            Post(1001, 'Beta', '', '', '另一条回复', '', '', '', 0)]


def fetched(_self, entry, **kwargs):
    return CachedThread(ThreadMeta(int(entry), '标题' + entry, 'Alpha', 1), posts())


def test_init_and_logs_only_expose_public_fields(desktop):
    desktop.settings.userhash = 'private-value'
    desktop.settings.proxy = 'private-address'
    desktop.settings.extra = {'private-field': True}
    data = result(desktop, 'init')
    assert data['settings']['signed_in']
    assert 'private' not in json.dumps(data)
    task = Task('preview', desktop.settings)
    for _ in range(510):
        task.log('private-value private-address' + 'a' * 2000)
    assert len(task.snapshot()['events']) == 500
    events = task.snapshot(509)['events']
    assert len(events) == 1 and 'private' not in events[0][3] and len(events[0][3]) == 1024


@pytest.mark.parametrize('remember', [False, True])
def test_login_reuses_native_client_without_exposing_or_implicitly_saving_it(desktop, monkeypatch, remember):
    desktop.settings.userhash = 'previous-private'
    desktop.settings.proxy = 'local-proxy'
    desktop.settings.save()
    clients, calls = [], []

    def login(client, settings):
        assert settings.userhash is None and settings.proxy == 'local-proxy'
        clients.append(client)
        return 'current-private', remember

    def preview(settings, entry, *, client):
        calls.append(('preview', settings.userhash, client))
        return dict(id=entry)

    def run(settings, entries, directory, pinned, task):
        calls.append((task.kind, settings.userhash, task.client))
        task.log('current-private local-proxy')
        task.update(workers=1)

    desktop.login = login
    monkeypatch.setattr(tasks, 'preview', preview)
    monkeypatch.setattr(tasks, 'export', run)
    monkeypatch.setattr(tasks, 'monitor', run)
    status = result(desktop, 'login')
    assert status == dict(signed_in=True, temporary_login=not remember)
    assert not desktop.switch_to_classic and not desktop.closing
    result(desktop, 'preferences', options={'timeout': 31}, mode='light')
    result(desktop, 'add', text='1000', options={})
    for action in ['preview', 'export', 'once', 'watch']:
        result(desktop, action, text='1000', options={})
        state = join(desktop)
        assert not state.get('failed') and calls[-1] == (action, 'current-private', clients[0])
        public = json.dumps([state, result(desktop, 'init')])
        assert 'private' not in public and 'local-proxy' not in public
    data = json.loads(desktop.settings.config_path.read_text(encoding='utf-8'))
    assert data['userhash'] == ('current-private' if remember else 'previous-private')
    assert data['page_workers'] == 1 and data['timeout'] == 31


def test_reopening_native_login_cancel_and_failure_keep_active_client(desktop, monkeypatch):
    desktop.login = lambda *args: ('temporary-private', False)
    status = result(desktop, 'login')
    client = desktop._client
    assert not desktop.settings.config_path.exists()

    def fail(candidate, settings):
        assert candidate is not client
        raise OSError('private dialog details')

    desktop.login = lambda *args: None
    assert result(desktop, 'login') is None
    desktop.login = fail
    assert 'private' not in desktop.command('login', {})['error']
    desktop.login = lambda *args: ('', True)
    assert 'error' in desktop.command('login', {})
    desktop.login = lambda *args: ('another-private', True)
    monkeypatch.setattr(AppSettings, 'save', lambda settings: False)
    assert '设置写入失败' in desktop.command('login', {})['error']
    assert desktop._client is client and desktop._login_status() == status
    assert not desktop.settings.config_path.exists()


def test_login_refuses_web_input_and_shutdown(desktop):
    assert 'error' in desktop.command('login', {})
    calls = []
    desktop.login = lambda *args: calls.append(True)
    assert 'error' in desktop.command('login', {'value': 'ignored'})
    result(desktop, 'classic')
    assert '等待' in desktop.command('login', {})['error']
    assert not calls


def test_appearance_and_preferences_preserve_unknown_fields(desktop):
    desktop.settings.extra = {'existing': 41}
    desktop.settings.userhash = 'local-only'
    result(desktop, 'preferences', options={'pdf_paper': 'a4', 'page_workers': 1}, mode='dark')
    assert result(desktop, 'init')['settings']['appearance'] == 'dark'
    result(desktop, 'theme', mode='system')
    assert result(desktop, 'init')['settings']['appearance'] == 'system'
    disk = json.loads(desktop.settings.config_path.read_text(encoding='utf-8'))
    assert disk['extra']['existing'] == 41 and disk['userhash'] == 'local-only'
    assert disk['theme'] == 'dark' and disk['pdf_paper'] == 'a4' and disk['page_workers'] == 1


@pytest.mark.parametrize('field,value', [
    ('proxy', 'unknown'), ('extra', {}), ('userhash', ''), ('output_dir', 'elsewhere'),
    ('page_workers', True), ('page_workers', 7), ('timeout', float('nan')),
    ('pdf_scale', '4'), ('pdf_page_ranges', 'abc'), ('pdf_background', 'false'),
])
def test_invalid_settings_do_not_write_anything(desktop, field, value):
    assert 'error' in desktop.command('preferences', {'options': {field: value}, 'mode': 'light'})
    assert not desktop.settings.config_path.exists()


@pytest.mark.parametrize('text', ['0', '²', 'bad', 'https://example.org/t/12345', '1' * 2049, {}, None])
def test_bad_lists_do_not_create_workers(desktop, text):
    assert 'error' in desktop.command('export', dict(text=text, options={}))
    assert desktop.task is None


def test_preview_one_page_respects_scope_and_does_not_write(desktop, monkeypatch):
    calls = []

    def fetch(client, number, page):
        calls.append((number, page))
        return ThreadPage(number, '标题', 'Alpha', 1, 2, posts()).to_payload()

    adapter = SimpleNamespace(fetch_page=fetch, raise_for_error=lambda *a: None)
    monkeypatch.setattr(tasks, 'get_site_adapter', lambda site: adapter)
    result(desktop, 'preview', text='1000\n1001', options={'scope': 'po'})
    state = join(desktop)
    assert calls == [(1000, 1)]
    assert len(state['preview']['posts']) == 1
    assert state['preview']['posts'][0]['text'] == '正文\n正文'
    assert not list(desktop.directory.iterdir())


def test_late_cancel_cannot_stop_the_next_task(desktop, monkeypatch):
    release = threading.Event()

    def delayed(settings, entry):
        if entry == '1001':
            assert release.wait(5)
        return dict(id=entry)

    monkeypatch.setattr(tasks, 'preview', delayed)
    first = result(desktop, 'preview', text='1000', options={})
    assert join(desktop)['preview']['id'] == '1000'
    second = result(desktop, 'preview', text='1001', options={})
    try:
        result(desktop, 'cancel', taskId=first['taskId'])
        assert not desktop.task.stop.is_set()
        assert first['taskId'] and first['taskId'] != second['taskId']
        result(desktop, 'cancel', taskId=second['taskId'])
        assert desktop.task.stop.is_set()
    finally:
        release.set()
    assert join(desktop)['cancelled']


@pytest.fixture
def export_states(monkeypatch):
    states = []
    update = Task.update

    def track(task, **data):
        update(task, **data)
        if 'message' in data:
            states.append(task.state.copy())

    monkeypatch.setattr(Task, 'update', track)
    return states


def test_long_export_reports_pages_before_completion(desktop, monkeypatch, export_states):
    from tests.test_cache import FakeApi, long_thread_pages

    api = FakeApi(long_thread_pages(281))
    monkeypatch.setattr(tasks, 'make_client', lambda settings: api)
    result(desktop, 'export', text='7001', options={'format_key': 'txt', 'use_cache': False})
    end = join(desktop)
    assert not end['failed'] and end['done'] == end['total'] == 1
    assert end.get('progress') is None
    assert any('101/281 页' in s['message'] and s['done'] == 0 and 30 < s['progress'] < 40 for s in export_states)
    assert any('正在写入文件' in s['message'] and s['progress'] == 99 for s in export_states)
    assert all(0 <= s['progress'] < 100 for s in export_states if s.get('progress') is not None)
    assert len(api.requests) == 281


@pytest.mark.parametrize('merge', [True, False])
def test_batch_export_keeps_counts_separate_from_page_progress(desktop, monkeypatch, merge, export_states):
    from tests.test_cache import build_three_page_api

    api = build_three_page_api()
    fetch = api.fetch_thread_page
    api.fetch_thread_page = lambda thread_id, page=1: dict(fetch(thread_id, page), id=thread_id)
    monkeypatch.setattr(tasks, 'make_client', lambda settings: api)
    options = {'format_key': 'txt', 'use_cache': False, 'merge_export': merge, 'max_pages': 2}
    result(desktop, 'export', text='7001\n7002', options=options)
    end = join(desktop)
    assert not end['failed'] and end['done'] == end['total'] == 2
    assert end.get('progress') is None
    pages = [s for s in export_states if '1/2 页' in s['message']]
    assert [(s['done'], s['total'], s['progress']) for s in pages] == [(0, 2, 25), (1, 2, 75)]
    assert '2/2 串' in pages[-1]['message']
    assert [s['progress'] for s in export_states if '正在写入合并文件' in s['message']] == ([99] if merge else [])


def test_cancelled_preview_discards_late_results_and_allows_retry(desktop, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def delayed(settings, entry):
        started.set()
        assert release.wait(5)
        return dict(id=entry)

    monkeypatch.setattr(tasks, 'preview', delayed)
    result(desktop, 'preview', text='1000', options={})
    try:
        assert started.wait(5)
        result(desktop, 'cancel', taskId=desktop.task.task_id)
    finally:
        release.set()
    state = join(desktop)
    assert state['cancelled'] and not state.get('failed') and 'preview' not in state
    assert state['message'] == '已取消' and state['events'][-1][2:] == ('warn', '已取消')

    result(desktop, 'preview', text='1001', options={})
    retry = join(desktop)
    assert retry['preview']['id'] == '1001' and not retry.get('cancelled')
    assert retry['message'] == '预览已就绪' and not retry['events']


@pytest.mark.parametrize('cutoff,expected', [('1001', '1001'), ('https://www.nmbxd.com/t/1000', '1000')])
def test_preview_applies_inclusive_cutoff_before_choosing_first_entry(desktop, monkeypatch, cutoff, expected):
    calls = []
    monkeypatch.setattr(tasks, 'preview', lambda settings, entry: calls.append(entry) or dict(id=entry))
    result(desktop, 'preview', text='1002\n1001\n1000', options={'until_thread_id': cutoff})
    state = join(desktop)
    assert calls == [expected]
    assert state['preview']['id'] == expected
    assert not list(desktop.directory.iterdir())


@pytest.mark.parametrize('action', ['preview', 'export'])
def test_empty_range_fails_before_creating_a_client(desktop, monkeypatch, action):
    clients = []
    monkeypatch.setattr(tasks, 'make_client', lambda settings: clients.append(settings))
    result(desktop, action, text='1002\n1001', options={'until_thread_id': '1000'})
    state = join(desktop)
    assert not clients
    assert state['failed'] and '截止范围内没有可导出的串' in state['message'] and 'preview' not in state
    assert any(event[2:] == ('warn', '按截止串号跳过 2 个串。') for event in state['events'])


@pytest.mark.parametrize('size', [0, 1, 30, 31])
def test_preview_reports_matching_page_size_not_whole_thread(desktop, monkeypatch, size):
    page = ThreadPage(1000, '标题', 'Alpha', 100, 4, posts() * size)
    adapter = SimpleNamespace(fetch_page=lambda *a: page.to_payload(), raise_for_error=lambda *a: None)
    monkeypatch.setattr(tasks, 'get_site_adapter', lambda site: adapter)
    result(desktop, 'preview', text='1000', options={'scope': 'po'})
    data = join(desktop)['preview']
    assert data['matched'] == size and len(data['posts']) == min(size, 30)


def test_preview_caps_data_and_filters_author_without_renumbering(desktop, monkeypatch):
    many = posts() * 50
    many[1].content = '字' * 20000
    page = ThreadPage(1000, '标题', 'Alpha', 100, 4, many)
    adapter = SimpleNamespace(fetch_page=lambda *a: page.to_payload(), raise_for_error=lambda *a: None)
    monkeypatch.setattr(tasks, 'get_site_adapter', lambda site: adapter)
    result(desktop, 'preview', text='https://bog.ac/t/1000', options={'include_hashes': 'Beta'})
    data = join(desktop)['preview']
    assert data['site'] == 'bog' and len(data['posts']) == 30 and data['matched'] == 50
    assert data['posts'][0]['floor'] == 2 and len(data['posts'][0]['text']) == 4001


@pytest.fixture
def post_limit_api(monkeypatch):
    from tests.test_cache import post_limit_api as make_api

    api = make_api()
    monkeypatch.setattr(tasks, 'make_client', lambda settings: api)
    return api


@pytest.mark.parametrize('limit', [{'until_floor': 2}, {'until_post_id': 'No.7002'}])
def test_preview_applies_post_limit_before_filtering_authors(desktop, post_limit_api, limit):
    result(desktop, 'preview', text='7001', options=dict(limit, include_hashes='userA'))
    data = join(desktop)['preview']
    assert post_limit_api.requests == [(7001, 1)]
    assert data['matched'] == 1
    assert [(p['floor'], p['id'], p['text']) for p in data['posts']] == [(2, '7002', '回复 7002')]
    assert not desktop.settings.config_path.exists()


def test_post_limit_keeps_large_reply_number_exact_in_web_form(desktop):
    value = 2**53 + 1
    desktop.settings.until_post_id = value
    data = result(desktop, 'init')['settings']
    assert data['until_post_id'] == str(value)
    restored = options.validated(desktop.settings, {'until_post_id': data['until_post_id']}, options.EXPORT)
    assert restored.until_post_id == value


@pytest.mark.parametrize('floor,post_id', [('#4', ''), ('', 'No.7005'), (4, 7007), (6, 7005)])
def test_export_stops_at_first_post_limit_and_can_resume_full_export(desktop, post_limit_api, floor, post_id):
    desktop.settings.page_workers = 4
    opts = dict(format_key='txt', filename_template='{id}', use_cache=False, until_thread_id='7001')
    result(desktop, 'export', text='7002\n7001', options=dict(opts, until_floor=floor, until_post_id=post_id))
    state = join(desktop)
    assert state['done'] == state['total'] == 1 and not state['failed'] and not state['incomplete'], state
    assert '第 4 楼' in state['message'] and 'No.7005' in state['message']
    assert post_limit_api.requests == [(7001, 1), (7001, 2)]
    assert desktop.settings.page_workers == 4
    limited, = desktop.directory.glob('*.txt')
    text = limited.read_text(encoding='utf-8')
    assert '楼层数：4' in text and '回复 7005' in text and '回复 7006' not in text
    assert not list(desktop.directory.glob('导出报告-*.txt'))

    post_limit_api.requests.clear()
    result(desktop, 'export', text='7001', options=dict(opts, until_floor='', until_post_id='0'))
    assert not join(desktop)['failed']
    assert sorted(post_limit_api.requests) == [(7001, 1), (7001, 2), (7001, 3)]
    full = desktop.directory / '7001.txt'
    assert '回复 7008' in full.read_text(encoding='utf-8')
    assert limited != full and limited.read_text(encoding='utf-8') == text
    saved = result(desktop, 'init')['settings']
    assert saved['until_floor'] == saved['until_post_id'] == 0


def test_missing_post_limit_reports_the_actual_final_floor(desktop, post_limit_api):
    result(desktop, 'export', text='7001', options=dict(format_key='txt', use_cache=False, until_post_id='No.7004'))
    state = join(desktop)
    assert not state['failed'] and not state['incomplete']
    assert '未找到' in state['message'] and '第 3 楼' in state['message'] and 'No.7003' in state['message']
    assert post_limit_api.requests == [(7001, 1), (7001, 2)]
    limited, = desktop.directory.glob('*.txt')
    text = limited.read_text(encoding='utf-8')
    assert '回复 7003' in text and '回复 7005' not in text


@pytest.mark.parametrize('field', ['until_floor', 'until_post_id'])
@pytest.mark.parametrize('value', [-1, '2.5', '1e3', True])
def test_invalid_post_limit_identifies_field_without_starting_export(desktop, post_limit_api, field, value):
    reply = desktop.command('export', dict(text='7001', options={field: value}))
    assert reply.get('error') and reply.get('field') == field
    assert desktop.task is None and not post_limit_api.requests and not desktop.settings.config_path.exists()


@pytest.mark.parametrize(('fmt', 'extension'), [('html', 'html'), ('txt', 'txt'), ('markdown', 'md'), ('epub', 'epub')])
def test_real_offline_export_and_inclusive_cutoff(desktop, monkeypatch, fmt, extension):
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetched)
    result(desktop, 'export', text='1000\n1000\n1001\n1002', options={
        'format_key': fmt, 'until_thread_id': '1001', 'filename_template': '{id}', 'image_mode': 'drop',
    })
    state = join(desktop)
    assert state['done'] == state['total'] == 2, state
    assert {p.stem for p in desktop.directory.glob('*.' + extension)} == {'1000', '1001'}, state


def test_merged_export_report_and_worker_fallback(desktop, monkeypatch):
    def partial(fetcher, entry, **kwargs):
        item = fetched(fetcher, entry)
        item.truncated = True
        item.retry_note = '达到页数上限'
        fetcher.page_workers = 1
        assert kwargs['max_pages'] == 2
        return item

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', partial)
    result(desktop, 'export', text='1000\n1001', options={'format_key': 'html', 'merge_export': True, 'max_pages': 2})
    state = join(desktop)
    assert '不完整' in state['message'] and state['workers'] == 1, state
    assert len(list(desktop.directory.glob('*.html'))) == 1
    assert len(list(desktop.directory.glob('*.txt'))) == 1
    assert json.loads(desktop.settings.config_path.read_text(encoding='utf-8'))['page_workers'] == 1


def test_merged_images_are_not_counted_as_an_extra_thread(desktop, monkeypatch):
    def partial(fetcher, entry, **kwargs):
        item = fetched(fetcher, entry)
        item.truncated = True
        item.retry_note = '达到页数上限'
        return item

    class Exporter:
        supports_merge = True

        def save_many(self, pending, scope, output, **kwargs):
            self.missing_images = ['https://cdn.example/a.jpg'] * 2
            return output / 'merged.html'

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', partial)
    monkeypatch.setattr(tasks, 'create_exporter', lambda *a, **k: Exporter())
    result(desktop, 'export', text='1000\n1001', options={'format_key': 'html', 'merge_export': True})
    assert '不完整' in join(desktop)['message']
    report, = desktop.directory.glob('导出报告-*.txt')
    text = report.read_text(encoding='utf-8')
    assert '这次有 2 个串没能完整导出。' in text
    assert '── 合并文件' in text and text.count('https://cdn.example/a.jpg') == 1


@pytest.mark.parametrize('merge', [True, False])
def test_desktop_skip_keeps_old_file_out_of_incomplete_report(desktop, monkeypatch, merge):
    def partial(fetcher, entry, **kwargs):
        item = fetched(fetcher, entry)
        item.truncated = True
        item.retry_note = '达到页数上限'
        return item

    opts = {'format_key': 'html', 'merge_export': merge, 'skip_existing': True}
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetched)
    result(desktop, 'export', text='1000\n1001', options=opts)
    join(desktop)
    assert len(list(desktop.directory.glob('*.html'))) == (1 if merge else 2)
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', partial)
    result(desktop, 'export', text='1000\n1001', options=opts)
    state = join(desktop)
    assert not state['failed'] and not state['incomplete'] and not state.get('suggest_login')
    assert '全部跳过' in state['message'] and '2 个串' in state['message'] and '未更新' in state['message']
    assert '不完整' not in state['message'] and '取消「跳过已有」' in state['message']
    assert state['events'][-1][2:] == ('info', state['message'])
    assert not list(desktop.directory.glob('导出报告-*.txt'))


@pytest.mark.parametrize('skip', [True, False])
def test_merge_omits_failed_threads_without_overwriting_the_survivor(desktop, monkeypatch, skip):
    def fail_first(fetcher, entry, **kwargs):
        if entry != '1001':
            raise OSError('unavailable')
        return fetched(fetcher, entry)

    original = desktop.directory / '标题1001.html'
    original.write_bytes(b'complete')
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fail_first)
    result(desktop, 'export', text='1000\n1001\nhttps://bog.ac/t/1000', options={
        'format_key': 'html', 'merge_export': True, 'skip_existing': skip,
    })
    state = join(desktop)
    assert original.read_bytes() == b'complete' and not state['failed']
    assert state['warning']
    assert state['done'] == state['total'] == 3 and '失败 2 个' in state['message']
    assert state['incomplete'] is not skip
    logs = '\n'.join(event[3] for event in state['events'])
    assert '合并完成' not in logs and 'B岛 No.1000' in logs
    if skip:
        assert '跳过' in state['message'] and '不完整' not in state['message'] and '全部跳过' not in state['message']
        assert not list(desktop.directory.glob('导出报告-*.txt'))
        return
    assert '合并文件不完整' in state['message'] and '缺图' not in logs
    copy = desktop.directory / '标题1001（未完整）.html'
    assert copy.is_file() and copy.name in logs
    report, = desktop.directory.glob('导出报告-*.txt')
    text = report.read_text(encoding='utf-8')
    assert copy.name in text and 'No.1000、B岛 No.1000' in text
    assert '缺页：' not in text and '合并文件有缺图' not in text


def test_failure_on_one_thread_does_not_abort_batch(desktop, monkeypatch):
    def fail_first(fetcher, entry, **kwargs):
        if entry == '1000':
            raise OSError('unavailable')
        return fetched(fetcher, entry)

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fail_first)
    result(desktop, 'export', text='1000\n1001', options={'format_key': 'txt'})
    state = join(desktop)
    assert '成功 1 个串，失败 1 个' in state['message']
    assert state['warning'] and not state['failed'] and not state['incomplete']
    assert any(level == 'error' for _, _, level, _ in state['events'])


@pytest.mark.parametrize('merge', [False, True])
@pytest.mark.parametrize('skip', [False, True])
def test_pdf_fallback_warns_even_when_reusing_an_existing_html(desktop, monkeypatch, merge, skip):
    def unavailable(*args, **kwargs):
        raise PdfError('offline')

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetched)
    monkeypatch.setattr(PdfBuilder, 'render_pdf', unavailable)
    options = {'format_key': 'pdf', 'merge_export': merge, 'skip_existing': skip, 'image_mode': 'drop'}
    if skip:
        result(desktop, 'export', text='1000\n1001', options={**options, 'format_key': 'html'})
        assert not join(desktop).get('warning')
    result(desktop, 'export', text='1000\n1001', options=options)
    state = join(desktop)
    assert not state['failed'] and not state['incomplete'] and state['warning']
    assert state['done'] == state['total'] == 2
    files = 1 if merge else 2
    assert len(list(desktop.directory.glob('*.html'))) == files
    assert not list(desktop.directory.glob('*.pdf'))
    assert 'PDF 渲染失败' in state['message']
    if skip:
        assert '成功 0 个串' in state['message'] and '跳过已有成品 2 个串' in state['message']
        assert f'跳过已有 HTML {files} 份' in state['message'] and '改存' not in state['message']
    else:
        assert '成功 2 个串' in state['message'] and f'改存 HTML {files} 份' in state['message']
    assert not any(level == 'ok' for _, _, level, _ in state['events'])
    assert state['events'][-1][2:] == ('warn', state['message'])


def test_cancel_keeps_the_warning_when_html_was_already_saved(desktop, monkeypatch):
    def fetch(fetcher, entry, **kwargs):
        if entry == '1001':
            raise cancel.ExportCancelled
        return fetched(fetcher, entry)

    def unavailable(*args, **kwargs):
        raise PdfError('offline')

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    monkeypatch.setattr(PdfBuilder, 'render_pdf', unavailable)
    result(desktop, 'export', text='1000\n1001', options={'format_key': 'pdf', 'image_mode': 'drop'})
    state = join(desktop)
    assert state['cancelled'] and not state.get('failed') and not state.get('incomplete')
    assert state['warning'] and '已取消' in state['message'] and '改存 HTML 1 份' in state['message']
    assert state['events'][-1][2:] == ('warn', state['message'])


@pytest.mark.parametrize('stop_at', [
    'next_fetch', 'no_report', 'after_report', 'encoding_error', 'report_error', 'error_during_cancel',
])
def test_interruption_preserves_warning_for_written_copy(desktop, monkeypatch, stop_at):
    original = desktop.directory / '1000.html'
    original.write_bytes(b'keep')
    write_report = tasks.write_report

    def fetch(fetcher, entry, **kwargs):
        if entry == '1001':
            for _ in range(510):
                desktop.task.log('下一项')
            raise cancel.ExportCancelled
        item = fetched(fetcher, entry)
        item.meta.pages = 100
        item.truncated = True
        item.failed_pages = [101]
        return item

    def report(output, entries):
        if stop_at == 'no_report':
            raise OSError('写入受限')
        if stop_at == 'encoding_error':
            entries[0].title = '\ud800'
        path = write_report(output, entries)
        if stop_at in ('after_report', 'error_during_cancel'):
            result(desktop, 'cancel', taskId=desktop.task.task_id)
        if stop_at in ('report_error', 'error_during_cancel'):
            raise RuntimeError('报告处理异常')
        return path

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    monkeypatch.setattr(tasks, 'write_report', report)
    batch = stop_at in ('next_fetch', 'no_report')
    text = '1000\n1001' if batch else '1000'
    result(desktop, 'export', text=text, options={'format_key': 'html', 'filename_template': '{id}'})
    state = join(desktop)
    assert original.read_bytes() == b'keep'
    assert (desktop.directory / '1000（未完整）.html').is_file()
    if stop_at in ('no_report', 'encoding_error'):
        assert not list(desktop.directory.glob('导出报告-*.txt'))
    else:
        report_path, = desktop.directory.glob('导出报告-*.txt')
        assert '1000（未完整）.html' in report_path.read_text(encoding='utf-8')
    assert not state.get('failed') and state['warning'], state
    assert state['incomplete'] and '不完整' in state['message']
    assert '不完整' in state['events'][-1][3]
    if not batch:
        assert '第 101 页' in state['message']
    if stop_at in ('report_error', 'encoding_error'):
        assert not state.get('cancelled') and state['done'] == state['total'] == 1
    else:
        assert state['cancelled'] and '已取消' in state['message']
    if stop_at in ('no_report', 'encoding_error', 'report_error', 'error_during_cancel'):
        warning, = (event for event in state['events'] if '报告写入失败' in event[3])
        assert warning[2] == 'warn' and '1000（未完整）.html' in warning[3]


@pytest.mark.parametrize('error', [cancel.ExportCancelled, OSError])
def test_interrupted_merge_does_not_claim_that_a_pending_file_was_saved(desktop, monkeypatch, error):
    def fetch(fetcher, entry, **kwargs):
        item = fetched(fetcher, entry)
        item.truncated = True
        item.failed_pages = [2]
        return item

    def fail(*args, **kwargs):
        raise error('没有写入')

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    monkeypatch.setattr(tasks, 'create_exporter', lambda *a, **k: SimpleNamespace(supports_merge=True, save_many=fail))
    result(desktop, 'export', text='1000\n1001', options={'format_key': 'html', 'merge_export': True})
    state = join(desktop)
    assert state.get('cancelled') or state.get('failed')
    assert not state.get('incomplete') and '已保存' not in state['message']
    assert not list(desktop.directory.glob('导出报告-*.txt'))


def test_cancel_excludes_other_writers_until_worker_exits(desktop, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def delayed(settings, entries, directory, pinned, task):
        started.set()
        release.wait(4)

    monkeypatch.setattr(tasks, 'export', delayed)
    result(desktop, 'export', text='1000', options={})
    assert started.wait(3)
    try:
        result(desktop, 'cancel', taskId=desktop.task.task_id)
        for action in ('watch', 'export', 'folder', 'add', 'classic', 'login'):
            assert '等待' in desktop.command(action, {})['error']
    finally:
        release.set()
    assert join(desktop)['cancelled']
    assert not desktop.busy


def test_unreadable_config_allows_temporary_export_folder(desktop, monkeypatch):
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetched)
    desktop.settings.load_failed = True
    original, path = desktop.directory, desktop.settings.config_path
    path.write_bytes(b'{')
    folder = original / 'chosen'
    folder.mkdir()
    desktop.choose = lambda action: folder
    assert result(desktop, 'folder') == str(folder) and desktop.pinned
    assert desktop.settings.output_dir == str(folder) and desktop.settings.load_failed
    result(desktop, 'export', text='1000', options={'format_key': 'html', 'image_mode': 'drop'})
    state = join(desktop)
    assert state['done'] == 1 and len(list(folder.glob('*.html'))) == 1
    assert not list(original.glob('*.html')) and path.read_bytes() == b'{'
    assert '读取失败' in str(state['events'])


def test_pickers_use_native_choices_and_preserve_folder(desktop):
    path = desktop.directory / 'list.txt'
    path.write_text('1000\n1000\n# sample\n1001', encoding='utf-8-sig')
    desktop.choose = lambda action: path if action == 'import' else path.parent
    assert result(desktop, 'import') == '1000\n1001'
    assert str(result(desktop, 'cacheFolder')) == str(path.parent) and not desktop.pinned
    assert result(desktop, 'folder') == str(path.parent) and desktop.pinned
    opened = []
    desktop.open_folder = opened.append
    result(desktop, 'open', path='ignored')
    assert opened == [str(path.parent.resolve())]


@pytest.mark.parametrize('kind', ['once', 'watch'])
def test_watch_applies_and_persists_cache_choice_without_export(desktop, monkeypatch, kind):
    cache = desktop.directory / 'cache'
    desktop.settings.cache_dir = str(cache)
    result(desktop, 'add', text='7001', options={})
    calls = []

    def check(client, target, output, *args, **kwargs):
        calls.append((kwargs.get('use_cache'), kwargs['cache_dir'], client.image_cache_dir))
        return WatchResult(target)

    monkeypatch.setattr(tasks.watcher, 'check_once' if kind == 'once' else 'watch_forever', check)
    for enabled in (False, True):
        result(desktop, kind, options={'use_cache': enabled, 'notify': False})
        assert not join(desktop).get('failed')
        assert calls == [(enabled, cache, cache / 'images' if enabled else None)]
        calls.clear()
        assert result(desktop, 'init')['settings']['use_cache'] is enabled
        assert json.loads(desktop.settings.config_path.read_text(encoding='utf-8'))['use_cache'] is enabled


def test_watch_two_manual_checks_do_not_rewrite_the_same_file(desktop, monkeypatch):
    from tests.test_cache import build_three_page_api

    api = build_three_page_api()
    monkeypatch.setattr(tasks, 'make_client', lambda settings: api)
    desktop.settings.cache_dir = str(desktop.directory / 'cache')
    result(desktop, 'add', text='7001', options={'format_key': 'txt'})
    for expected in ('已导出', '无更新'):
        result(desktop, 'once', options={'notify': False})
        state = join(desktop)
        assert state['done'] == 1 and expected in str(state['events']), state
    assert len(api.requests) == 4 and api.requests[-1] == (7001, 1)


def test_watch_list_cutoff_filters_only_new_entries(desktop):
    result(desktop, 'add', text='1009', options={})
    state = result(desktop, 'add', text='1002\n1001\n1000\nhttps://bog.ac/t/1001\nhttps://bog.ac/t/1002',
                   options={'until_thread_id': 'https://www.nmbxd.com/t/1001'})
    assert '新增 3 条监控' in state['note'] and '按截止串号跳过 2 个串' in state['note']
    assert len(state['targets']) == 4
    saved = json.loads(desktop.settings.config_path.read_text(encoding='utf-8'))
    assert [t['url_or_id'] for t in saved['watch_targets']] == ['1009', '1001', '1000', 'https://bog.ac/t/1001']


def test_watch_list_warns_and_ignores_post_limits(desktop):
    state = result(desktop, 'add', text='7001\n7002', options={
        'until_floor': '#4', 'until_post_id': 'No.7004', 'until_thread_id': '7001',
    })
    assert '监控不使用' in state['note'] and '截止楼层' in state['note'] and '截止回复号' in state['note']
    target, = desktop.settings.watch_targets
    assert target['url_or_id'] == '7001'
    assert 'until_floor' not in target and 'until_post_id' not in target


@pytest.mark.parametrize('raw', ['1001.5', '1001页', 'https://bog.ac/t/1001.5', '-1', '1' * 4097])
def test_invalid_cutoff_does_not_change_watch_list(desktop, raw):
    reply = desktop.command('add', dict(text='1001\n1002', options={'until_thread_id': raw}))
    assert '截止串号' in reply.get('error', '')
    assert reply.get('field') == 'until_thread_id'
    assert not desktop.settings.watch_targets and not desktop.settings.config_path.exists()


def test_zero_cutoff_keeps_all_entries(desktop):
    state = result(desktop, 'add', text='1001\n1002', options={'until_thread_id': '0'})
    assert len(state['targets']) == 2


def test_watch_list_empty_range_does_not_save(desktop):
    reply = desktop.command('add', dict(text='1002\n1003', options={'until_thread_id': '1001'}))
    assert '截止范围内没有可添加的串' in reply['error']
    assert 'field' not in reply
    assert not desktop.settings.watch_targets
    assert not desktop.settings.config_path.exists()


def test_watch_list_separates_and_labels_page_limits(desktop):
    result(desktop, 'add', text='7001', options={'max_pages': 0})
    for value in ('7001', 'https://www.nmbxd1.com/t/7001'):
        state = result(desktop, 'add', text=value, options={'max_pages': 1})
        assert len(state['targets']) == 2
        full, short = state['targets']
        assert '最多' not in full and '最多 1 页' in short
    assert result(desktop, 'init')['targets'] == [full, short]
    assert result(desktop, 'remove', index=1)['targets'] == [full]


def test_watch_list_round_trip_and_one_check(desktop, monkeypatch):
    path = desktop.directory / 'watch.json'
    desktop.choose = lambda action: path
    for _ in range(2):
        state = result(desktop, 'add', text='1000\nhttps://bog.ac/t/1000', options={'format_key': 'txt'})
        assert len(state['targets']) == 2
    assert result(desktop, 'init')['settings']['appearance'] == 'system'
    result(desktop, 'saveWatch')
    result(desktop, 'remove', index=0)
    assert len(result(desktop, 'loadWatch')['targets']) == 2
    calls = []

    def once(client, target, output, **kwargs):
        calls.append((target.resolved_site, target.format_key, kwargs['verify_cached']))
        return WatchResult(target=target)

    monkeypatch.setattr(tasks.watcher, 'check_once', once)
    result(desktop, 'once', options={'verify_cached': True, 'notify': False})
    assert join(desktop)['done'] == 2
    assert sorted(calls) == [('bog', 'txt', True), ('xdao', 'txt', True)]


def test_watch_list_keeps_original_indices_and_exports_only_valid_rules(desktop):
    from tests.test_settings import load_config

    legacy = {'url_or_id': '1000', 'image_mode': 'dir', 'max_pages': 'old'}
    bad = {'url_or_id': '1001', 'site': 'private-site'}
    other = {'url_or_id': '1002', 'hashes': ['private-author']}
    desktop.settings.watch_targets = [legacy, bad, other, None]
    assert desktop.settings.save()
    desktop.settings = load_config(desktop.settings.config_path)
    initial = result(desktop, 'init')
    first, invalid, third, last = initial['targets']
    assert '1000' in first and '1002' in third and '筛选作者' in third
    assert '无效' in invalid and '无效' in last and 'private' not in str(initial)

    added = result(desktop, 'add', text='1000\n1003\n1004', options={'image_mode': 'folder', 'until_thread_id': '1003'})
    assert '新增 1 条监控' in added['note'] and '按截止串号跳过 1 个串' in added['note']
    assert '跳过 2 条无效' in added['note'] and 'private' not in str(added)
    path = desktop.directory / 'watch.json'
    desktop.choose = lambda action: path
    path.write_text(json.dumps({'targets': [other, {'url_or_id': '1005'}, {'site': 'private-bad'}]}), encoding='utf-8')
    imported = result(desktop, 'loadWatch')
    assert '新增 1 条' in imported['note'] and '原本就有 1 条' in imported['note']
    assert '跳过 2 条无效' in imported['note'] and '原记录已保留' in imported['note'] and 'private' not in str(imported)
    saved = result(desktop, 'saveWatch')
    assert '跳过 2 条无效' in saved['note'] and 'private' not in str(saved)
    exported = json.loads(path.read_text(encoding='utf-8'))['targets']
    assert [t['thread_id'] for t in exported] == [1000, 1002, 1003, 1005]
    assert exported[0]['image_mode'] == 'folder' and exported[0]['max_pages'] == 0

    assert result(desktop, 'remove', index=2)['targets'][:3] == [first, invalid, last]
    assert desktop.settings.watch_targets[:3] == [legacy, bad, None]
    result(desktop, 'remove', index=1)
    desktop.settings = load_config(desktop.settings.config_path)
    assert desktop.settings.watch_targets[:2] == [legacy, None]
    assert len(result(desktop, 'remove', index=1)['targets']) == 3


@pytest.mark.parametrize('kind', ['once', 'watch'])
def test_watch_skips_invalid_rules_and_keeps_warning(desktop, monkeypatch, kind):
    desktop.settings.watch_targets = [None, {'url_or_id': '1000', 'image_mode': 'dir'}, {'scope': 'private'}]
    calls = []

    def monitor(settings, targets, output, pinned, task):
        calls.extend((t.thread_id, t.image_mode) for t in targets)
        task.update(message='已检查 1 个串', warning=False)
        if kind == 'watch':
            task.stop.set()

    monkeypatch.setattr(tasks, 'monitor', monitor)
    result(desktop, kind, options={})
    state = join(desktop)
    assert calls == [(1000, 'folder')] and 'private' not in str(state)
    assert state['warning'] and '跳过 2 条无效' in state['message']
    assert ('已检查 1 个串' if kind == 'once' else '已停止监控') in state['message']
    assert any(level == 'warn' and '跳过 2 条无效' in text for _, _, level, text in state['events'])


def test_invalid_watch_list_never_overwrites_a_backup_or_starts_a_worker(desktop):
    backup = desktop.directory / 'backup.json'
    backup.write_bytes(b'original')
    chosen = []
    desktop.choose = lambda action: chosen.append(action) or backup
    desktop.settings.watch_targets = [None, {'url_or_id': 'private-link'}]
    for action in ('saveWatch', 'watch', 'once'):
        error = desktop.command(action, {'options': {}})['error']
        assert '2 条' in error and '无效' in error and 'private' not in error
    assert not chosen and backup.read_bytes() == b'original' and desktop.task is None
    assert len(result(desktop, 'add', text='1000', options={})['targets']) == 3


def test_watch_export_refuses_to_overwrite_settings(desktop):
    desktop.settings.watch_targets = [{'url_or_id': '1000'}]
    assert desktop.settings.save()
    path = desktop.settings.config_path
    before = path.read_bytes()
    desktop.choose = lambda action: path
    response = desktop.command('saveWatch', {})
    assert path.read_bytes() == before
    assert '配置文件' in response['error']


@pytest.mark.parametrize('action', ['add', 'loadWatch'])
def test_duplicate_rule_does_not_require_a_settings_write(desktop, action):
    desktop.settings.watch_targets = [{'url_or_id': '1000'}]
    path = desktop.directory / 'list.json'
    path.write_text(json.dumps({'targets': desktop.settings.watch_targets}), encoding='utf-8')
    desktop.choose = lambda action: path
    response = result(desktop, action, options={}, text='1000')
    assert '新增 0 条' in response['note']
    assert not desktop.settings.config_path.exists()


def test_watch_list_errors_do_not_expose_schema_paths_or_worker_errors(desktop, monkeypatch):
    desktop.settings.watch_targets = [{'url_or_id': '1000'}]
    path = desktop.directory / 'private-path.json'
    desktop.choose = lambda action: path
    path.write_text(json.dumps({'schema': 'private-schema', 'targets': []}), encoding='utf-8')
    error = desktop.command('loadWatch', {})['error']
    assert '导入' in error and 'private' not in error

    def fail(*args, **kwargs):
        raise OSError('private-error')

    monkeypatch.setattr('xdao.watch_list.export_targets', fail)
    error = desktop.command('saveWatch', {})['error']
    assert '导出' in error and 'private' not in error
    monkeypatch.setattr(tasks, 'monitor', fail)
    result(desktop, 'once', options={})
    state = join(desktop)
    assert state['failed'] and 'private' not in str(state)


def test_unreadable_settings_protect_watch_backup_and_explain_save_failures(artifacts_dir, monkeypatch):
    from tests.test_settings import load_config

    path = artifacts_dir / 'config.json'
    path.write_bytes(b'{"private":')
    backup = artifacts_dir / 'backup.json'
    backup.write_bytes(b'original')
    chosen = []
    desktop = Service(load_config(path), lambda action: chosen.append(action) or backup)
    desktop.directory = artifacts_dir
    initial = result(desktop, 'init')
    assert '配置文件读取失败' in initial['note'] and 'private' not in str(initial)
    desktop.login = lambda *args: ('private-login', True)
    for action in ('saveWatch', 'loadWatch', 'add', 'remove', 'once', 'watch', 'theme', 'preferences', 'login'):
        error = desktop.command(action, dict(text='1000', options={}, mode='dark') if action != 'login' else {})['error']
        assert '配置文件读取失败' in error and 'private' not in error
    assert not chosen and desktop.task is None
    desktop.login = lambda *args: ('private-login', False)
    assert result(desktop, 'login')['temporary_login']
    monkeypatch.setattr(tasks, 'export', lambda *args: args[-1].update(workers=1))
    result(desktop, 'export', text='1000', options={})
    state = join(desktop)
    assert not state.get('failed') and 'private' not in str(state)
    assert any(level == 'warn' and '配置文件读取失败' in text for _, _, level, text in state['events'])
    assert backup.read_bytes() == b'original' and path.read_bytes() == b'{"private":'


def test_cancel_single_watch_check_reaches_active_target(desktop, monkeypatch):
    started = threading.Event()
    calls = []

    def once(client, target, output, **kwargs):
        calls.append(kwargs.get('stop_event'))
        started.set()
        if calls[-1]:
            calls[-1].wait(3)
        cancel.check(calls[-1])
        return WatchResult(target=target)

    monkeypatch.setattr(tasks.watcher, 'check_once', once)
    result(desktop, 'add', text='1000\n1001', options={})
    result(desktop, 'once', options={'notify': False})
    assert started.wait(2)
    result(desktop, 'cancel', taskId=desktop.task.task_id)
    state = join(desktop)
    assert calls == [desktop.task.stop]
    assert state['cancelled'] and not state.get('failed') and not state['done']
    assert not any(event[2] == 'error' for event in state['events'])


def test_monitor_stops_and_respects_interval(desktop, monkeypatch):
    active = threading.Event()

    def watch(client, targets, output, interval, stop_event, **kwargs):
        assert interval == 18 and len(targets) == 1
        active.set()
        stop_event.wait(3)

    monkeypatch.setattr(tasks.watcher, 'watch_forever', watch)
    result(desktop, 'add', text='1000', options={'image_mode': 'folder'})
    assert desktop._targets()[0].image_mode == 'folder'
    result(desktop, 'watch', options={'watch_interval': 18, 'notify': False})
    assert active.wait(2)
    result(desktop, 'cancel', taskId=desktop.task.task_id)
    assert join(desktop)['message'] == '已停止监控'


def test_unknown_commands_and_invalid_selections_are_rejected(desktop):
    assert 'error' in desktop.command('unknown', {})
    assert 'error' in desktop.command('remove', {'index': -1})
    assert 'error' in desktop.command('once', {'options': {}})
    assert 'error' in desktop.command('poll', {'after': -1})
    assert 'error' in desktop.command('export', {'options': {'format_key': 'pdf', 'image_mode': 'folder'}, 'text': '1000'})
    assert options.parse_entries('1000\n1000\nhttps://bog.ac/t/1000') == ['1000', 'https://bog.ac/t/1000']


def test_bad_preferences_cannot_replace_an_existing_file(desktop):
    old = desktop.settings
    old._path = Path(old.output_dir)
    assert 'error' in desktop.command('theme', {'mode': 'dark'})
    assert desktop.settings is old and old.theme_name == 'light'


@pytest.mark.parametrize(('fmt', 'extension'), [('html', 'html'), ('txt', 'txt'), ('markdown', 'md'), ('epub', 'epub')])
@pytest.mark.parametrize('skip', [False, True])
def test_batch_collision_keeps_both_documents(desktop, monkeypatch, fmt, extension, skip):
    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetched)
    result(desktop, 'export', text='1000\n1001', options={
        'format_key': fmt, 'filename_template': '同名', 'image_mode': 'drop', 'skip_existing': skip,
    })
    state = join(desktop)
    assert state['done'] == state['total'] == 2, state
    docs = list(desktop.directory.glob('*.' + extension))
    assert len(docs) == 2 and all(p.stat().st_size for p in docs)
    assert {p.stem for p in docs} == {'同名', 'No.1001 同名'}


@pytest.mark.parametrize(('skip', 'first_error', 'retry_error'), [(True, '1000', None), (False, '1001', '1000')])
def test_retry_keeps_same_title_files_with_their_original_threads(desktop, monkeypatch, skip, first_error, retry_error):
    def fetch(_self, entry, **kwargs):
        if entry == unavailable:
            raise OSError('unavailable')
        items = posts()
        items[0].content = '正文编号' + entry
        return CachedThread(ThreadMeta(int(entry), '同名', 'Alpha', 1), items)

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    monkeypatch.setattr(tasks, 'preview', lambda settings, entry: {'id': entry})
    data = dict(text='1000\n1001', options={'format_key': 'txt', 'skip_existing': skip, 'use_cache': False})
    unavailable = first_error
    result(desktop, 'export', **data)
    assert '失败 1 个' in join(desktop)['message']
    original, = desktop.directory.glob('*.txt')
    saved = original.read_bytes()

    result(desktop, 'preview', **data)
    assert join(desktop)['preview']['id'] == '1000'
    unavailable = retry_error
    result(desktop, 'export', **data)
    state = join(desktop)
    assert state['warning'] is bool(retry_error), state
    assert ('跳过已有成品 1 个串' if skip else '失败 1 个') in state['message']
    assert original.read_bytes() == saved
    other, = (path for path in desktop.directory.glob('*.txt') if path != original)
    assert '正文编号' + first_error in other.read_text(encoding='utf-8')


@pytest.mark.parametrize('skip', [False, True])
def test_reexport_protects_report_and_names_across_cutoff_changes(desktop, monkeypatch, skip):
    def fetch(fetcher, entry, **kwargs):
        item = fetched(fetcher, entry)
        item.meta.title = report.stem if entry == '1002' else '同名'
        item.posts[0].content = '正文' + entry
        item.truncated = entry == '1000' and not report
        return item

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', fetch)
    text = '1002\n1001\n1000'
    opts = {'format_key': 'txt', 'skip_existing': skip, 'use_cache': False}
    report = None
    result(desktop, 'export', text=text, options={**opts, 'until_thread_id': '1000'})
    state = join(desktop)
    assert state['total'] == 1 and state['incomplete'], state
    report, = desktop.directory.glob('导出报告-*.txt')
    before = report.read_bytes()

    with monkeypatch.context() as patch:
        def unavailable(_worker):
            raise RuntimeError('无法启动')

        patch.setattr(threading.Thread, 'start', unavailable)
        assert 'error' in desktop.command('export', dict(text='2000', options=opts))
    result(desktop, 'export', text='2001\n2002', options={**opts, 'until_thread_id': '1000'})
    assert join(desktop)['failed']
    result(desktop, 'export', text=text, options={**opts, 'until_thread_id': ''})
    state = join(desktop)
    assert state['done'] == 3 and '成功 3 个串' in state['message'], state
    assert report.read_bytes() == before
    for name, entry in [('同名.txt', '1000'), ('No.1001 同名.txt', '1001'), ('No.1002 ' + report.name, '1002')]:
        assert '正文' + entry in (desktop.directory / name).read_text(encoding='utf-8')

    result(desktop, 'export', text='2000', options={**opts, 'skip_existing': False})
    assert not join(desktop)['failed']
    assert '正文2000' in (desktop.directory / '同名.txt').read_text(encoding='utf-8')


def test_batch_collision_report_names_the_incomplete_file(desktop, monkeypatch):
    def partial(fetcher, entry, **kwargs):
        item = fetched(fetcher, entry)
        if entry == '1001':
            item.truncated = True
            item.retry_note = '达到页数上限'
        return item

    monkeypatch.setattr(tasks.CachedThreadFetcher, 'fetch', partial)
    result(desktop, 'export', text='1000\n1001', options={'format_key': 'html', 'filename_template': '同名'})
    state = join(desktop)
    assert '不完整' in state['message'], state
    report, = desktop.directory.glob('导出报告-*.txt')
    partial_name = 'No.1001 同名（未完整）.html'
    assert {path.name for path in desktop.directory.glob('*.html')} == {'同名.html', partial_name}
    assert partial_name in report.read_text(encoding='utf-8')
    assert any(partial_name in event[3] for event in state['events'])


def test_preview_preserves_body_block_boundaries(desktop, monkeypatch):
    sample = posts()
    sample[0].content = '<p>第一段</p><p>第二段</p><ul><li>甲</li><li>乙</li></ul>'
    page = ThreadPage(1000, '标题', 'Alpha', 1, 1, sample)
    adapter = SimpleNamespace(fetch_page=lambda *a: page.to_payload(), raise_for_error=lambda *a: None)
    monkeypatch.setattr(tasks, 'get_site_adapter', lambda site: adapter)
    result(desktop, 'preview', text='1000', options={})
    assert join(desktop)['preview']['posts'][0]['text'] == '第一段\n\n第二段\n\n• 甲\n• 乙'
