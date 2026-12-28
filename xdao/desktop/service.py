"""处理桌面工作区的操作请求。"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .. import cancel, pdf_opts, watch_list
from ..appinfo import VERSION
from ..cache import filter_until_thread_id, parse_thread_id
from ..exporters import ExportBatch
from ..settings import AppSettings
from ..threadlist import ThreadListError, read_thread_list
from ..watcher import WatchTarget, target_key
from . import options, tasks

_CONFIG_UNREADABLE = '配置文件读取失败，已暂停保存设置和导出监控列表。导出目录仅在当前窗口有效。请修复配置文件后重新启动。'


def _clean(text, private) -> str:
    value = str(text)
    for item in private:
        if item and isinstance(item, str):
            value = value.replace(item, '…')
    return value[:1024]


class Task:
    """每个窗口一次只运行一个任务。保留最近 500 条日志，按序号增量读取。"""

    def __init__(self, kind: str, settings: AppSettings, client=None, *, saved_login=None, notice=''):
        self.task_id = uuid4().hex
        self.kind = kind
        self.client = client
        self.batch: ExportBatch | None = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.events = deque(maxlen=500)
        self.sequence = 0
        self.state = dict(kind=kind, running=True, message='正在准备…', done=0, total=0)
        self._private = (settings.userhash, saved_login, settings.proxy)
        self.notice = notice
        if notice:
            self.log(notice, 'warn')

    def clean(self, text) -> str:
        return _clean(text, self._private)

    def log(self, text, level='info'):
        with self.lock:
            self.sequence += 1
            self.events.append((self.sequence, time.strftime('%H:%M:%S'), level, self.clean(text)))

    def update(self, **data):
        with self.lock:
            self.state.update(data)

    def snapshot(self, after=0):
        with self.lock:
            state = dict(self.state, events=[entry for entry in self.events if entry[0] > after])
            # 持续监控时，跳过记录的提示可能已滚出日志。
            if self.notice:
                state.update(warning=True, message=f"{state['message']} · {self.notice}")
            return state


class Service:
    def __init__(self, settings: AppSettings, choose, open_folder=None, *, login=None):
        # 首次启动时，须在配置文件创建前确定默认外观。
        self.settings = options.set_mode(settings, options.appearance(settings))
        self.directory = Path(settings.output_dir or Path.home() / 'Documents' / 'X岛备份')
        self.pinned = False
        self.choose = choose
        self.open_folder = open_folder
        self.login = login
        self._client = None
        self._temporary_login = None
        self.task: Task | None = None
        self._export_batch: ExportBatch | None = None
        self.worker: threading.Thread | None = None
        self.lock = threading.RLock()
        self.switch_to_classic = False
        self.closing = False

    def _targets(self) -> list[WatchTarget | None]:
        return watch_list.saved_targets(self.settings.watch_targets)

    def _valid_targets(self, *, required: bool) -> tuple[list[WatchTarget], str]:
        if self.settings.load_failed:
            raise ValueError(_CONFIG_UNREADABLE)
        targets = [target for target in self._targets() if target is not None]
        skipped = len(self.settings.watch_targets) - len(targets)
        if required and not targets:
            if skipped:
                raise ValueError(f'列表中的 {skipped} 条监控均无效，请移除后重新添加。')
            raise ValueError('请先添加要监控的串。')
        return targets, f'已跳过 {skipped} 条无效监控记录' if skipped else ''

    def _summary(self):
        labels = []
        for target in self._targets():
            if target is None:
                labels.append('此条目无效，请移除后重新添加')
                continue
            scope = '筛选作者' if target.include_hashes else '只看 PO' if target.scope == 'po' else '全部楼层'
            limit = f' · 最多 {target.max_pages} 页' if target.max_pages else ''
            labels.append(f'{target.label} · {target.format_key.upper()} · {scope}{limit}')
        public = options.public_settings(self.settings)
        public.update(self._login_status())
        summary = dict(version=VERSION, settings=public, directory=str(self.directory), targets=labels)
        if self.settings.load_failed:
            summary['note'] = _CONFIG_UNREADABLE
        return summary

    @property
    def temporary_login(self) -> bool:
        return bool(self._temporary_login)

    def _login_status(self):
        return dict(signed_in=bool(self._temporary_login or self.settings.userhash),
                    temporary_login=self.temporary_login)

    def _open_login(self, data):
        if data or not self.login:
            raise ValueError('登录操作不可用。')
        # 登录用独立客户端，取消后仍可沿用原会话。异常可能包含新饼干，不能原样返回界面。
        try:
            candidate = replace(self.settings, userhash=None)
            client = tasks.make_client(candidate)
            result = self.login(client, candidate)
            if not result:
                return None
            value, remember = result
            if not isinstance(value, str) or not value.strip() or not isinstance(remember, bool):
                raise ValueError
        except Exception:
            raise ValueError('登录未完成，请重新打开登录窗口。') from None
        if remember:
            if self.settings.load_failed:
                raise ValueError(_CONFIG_UNREADABLE + '取消勾选「记住登录状态」后可临时登录。')
            try:
                self._save(replace(self.settings, userhash=value))
            except Exception:
                raise ValueError('设置写入失败。请检查配置目录权限，或取消勾选「记住登录状态」后重试。') from None
        self._temporary_login = None if remember else value
        self._client = client
        return self._login_status()

    def _save(self, settings):
        if settings.load_failed:
            raise ValueError(_CONFIG_UNREADABLE)
        if not settings.save():
            raise ValueError('设置写入失败，请检查配置目录权限。')
        self.settings = settings

    def _watch_list(self, action, data):
        records = list(self.settings.watch_targets)
        if action == 'remove':
            if self.settings.load_failed:
                raise ValueError(_CONFIG_UNREADABLE)
            index = data.get('index')
            if type(index) is not int or not 0 <= index < len(records):
                raise ValueError('监控条目不存在。')
            del records[index]
            self._save(replace(self.settings, watch_targets=records))
            return dict(targets=self._summary()['targets'], note='')

        targets, notice = self._valid_targets(required=action == 'saveWatch')
        if action == 'add':
            prefs = options.validated(self.settings, data.get('options'), options.EXPORT)
            entries = options.parse_entries(data.get('text'))
            entries, skipped = filter_until_thread_id(entries, parse_thread_id(prefs.until_thread_id))
            if not entries:
                raise ValueError('截止范围内没有可添加的串。请调大或清空「截止串号」后重试。')
            keys = {target_key(t) for t in targets}
            for value in entries:
                target = WatchTarget(value, prefs.scope, prefs.format_key, prefs.parse_hashes(),
                                     prefs.image_mode, prefs.max_pages)
                if target_key(target) not in keys:
                    records.append(target.to_dict())
                    keys.add(target_key(target))
            note = f'新增 {len(records) - len(self.settings.watch_targets)} 条监控'
            if skipped:
                note += f'，按截止串号跳过 {len(skipped)} 个串'
            if prefs.until_floor or prefs.until_post_id:
                note += '。监控不使用截止楼层和截止回复号'
        else:
            try:
                path = self.choose(action)
                if not path:
                    return None
                if action == 'saveWatch':
                    watch_list.export_targets(targets, path, config_path=self.settings.config_path)
                    note = f'已导出 {len(targets)} 条监控'
                    return dict(note=f'{note}，{notice}' if notice else note)
                result = watch_list.import_targets(targets, path)
            except watch_list.WatchListDestinationError as exc:
                raise ValueError(str(exc)) from None
            except (watch_list.WatchListError, OSError, ValueError):
                if action == 'saveWatch':
                    raise ValueError('监控列表导出失败，请检查目标位置的写入权限。') from None
                raise ValueError('监控列表导入失败，请检查文件格式、大小和读取权限。') from None
            records.extend(target.to_dict() for target in result.added)
            note = result.summary
        if len(records) != len(self.settings.watch_targets):
            self._save(replace(self.settings, watch_targets=records))
        if notice:
            note += f'。{notice}，原记录已保留'
        return dict(targets=self._summary()['targets'], note=note)

    @property
    def busy(self):
        return self.task is not None and self.task.state['running']

    def _start(self, kind, data):
        settings = self.settings
        notice = ''
        if kind in ('preview', 'export'):
            entries = options.parse_entries(data.get('text'))
            settings = options.validated(settings, data.get('options'), options.EXPORT)
        else:
            targets, notice = self._valid_targets(required=True)
            settings = options.validated(settings, data.get('options'), options.WATCH)
        # 临时饼干只传给当前任务，避免保存偏好或自动调整并发时写入配置文件。
        active = replace(settings, userhash=self._temporary_login) if self._temporary_login else settings
        task = Task(kind, active, self._client, saved_login=settings.userhash, notice=notice)
        if kind != 'preview':
            if settings.load_failed:
                task.log(_CONFIG_UNREADABLE, 'warn')
            elif not settings.save():
                task.log('设置未能保存，本次仍然生效。', 'warn')
            self.settings = settings
        settings = active
        directory, pinned = self.directory, self.pinned

        def run():
            failure = ''
            try:
                if kind == 'preview':
                    task.update(message='正在读取第一页…')
                    first = tasks.in_range(settings, entries, task)[0]
                    if task.client is None:
                        result = tasks.preview(settings, first)
                    else:
                        result = tasks.preview(settings, first, client=task.client)
                    cancel.check(task.stop)
                    task.update(preview=result, message='预览已就绪')
                elif kind == 'export':
                    task.batch = self._export_batch
                    tasks.export(settings, entries, directory, pinned, task)
                else:
                    tasks.monitor(settings, targets, directory, pinned, task)
            except cancel.ExportCancelled:
                task.stop.set()
            except Exception as exc:
                failure = '监控检查失败，请检查网络和导出目录。' if kind in ('once', 'watch') else f'任务失败 · {exc}'
                if task.state.get('incomplete') or task.state.get('warning'):
                    failure = f"{task.state['message']}。{failure}"
                task.update(message=task.clean(failure), failed=True)
            finally:
                with self.lock:
                    if kind == 'export':
                        self._export_batch = task.batch
                    if task.stop.is_set():
                        status = '已停止监控' if kind == 'watch' else '已取消'
                        if task.state.get('incomplete') or task.state.get('warning') or task.state.get('failed'):
                            status += f" · {task.state['message']}"
                        task.update(message=task.clean(status), cancelled=True)
                    if failure or task.state.get('cancelled'):
                        task.log(task.state['message'], 'error' if task.state.get('failed') else 'warn')
                    if task.state.get('workers'):
                        self.settings.page_workers = task.state['workers']
                        if not self.settings.load_failed and not self.settings.save():
                            task.log('未能保存调整后的「同时读取页数」。', 'warn')
                    if task.state.get('directory'):
                        self.directory = Path(task.state['directory'])
                    task.update(running=False, progress=None)

        self.worker = threading.Thread(target=run, name=f'desktop-{kind}', daemon=True)
        self.task = task
        try:
            self.worker.start()
        except RuntimeError:
            self.task = None
            raise
        return dict(started=True, taskId=task.task_id)

    def _command(self, action, data):
        if action == 'init':
            return self._summary()
        if action == 'poll':
            after = data.get('after', 0)
            if not self.task or type(after) is not int or after < 0:
                raise ValueError('当前没有任务。')
            return self.task.snapshot(after)
        if action == 'cancel':
            # 迟到的取消请求只属于发起它的那次任务。
            if self.busy and data.get('taskId') == self.task.task_id:
                self.task.stop.set()
            return None
        if action == 'theme':
            self._save(options.set_mode(self.settings, data.get('mode')))
            return None
        if self.busy or self.closing:
            raise ValueError('请等待当前任务结束。')
        if action == 'login':
            return self._open_login(data)
        if action in ('export', 'preview', 'watch', 'once'):
            return self._start(action, data)
        if action == 'preferences':
            settings = options.validated(self.settings, data.get('options'), options.PREFERENCES)
            self._save(options.set_mode(settings, data.get('mode')))
            return None
        if action in ('add', 'remove', 'loadWatch', 'saveWatch'):
            return self._watch_list(action, data)
        if action == 'cacheFolder':
            return self.choose('folder') or None
        if action == 'folder':
            path = self.choose('folder')
            if path:
                updated = replace(self.settings, output_dir=str(path))
                if updated.load_failed:
                    self.settings = updated
                else:
                    self._save(updated)
                self.directory = Path(path)
                self.pinned = True
            return str(self.directory)
        if action == 'import':
            path = self.choose('import')
            if not path:
                return None
            if Path(path).stat().st_size > 4 * options.MAX_INPUT:
                raise ValueError('清单文件过大，请分批导入。')
            text = '\n'.join(read_thread_list(path))
            return '\n'.join(options.parse_entries(text))
        if action == 'open':
            if not self.directory.is_dir():
                raise ValueError('导出目录不存在，请先导出或另选目录。')
            (self.open_folder or os.startfile)(str(self.directory.resolve()))
            return None
        if action == 'classic':
            self.switch_to_classic = True
            self.closing = True
            return None
        raise ValueError('不支持的操作。')

    def command(self, action, data):
        if not isinstance(action, str) or not isinstance(data, dict):
            return dict(error='请求参数无效。')
        try:
            with self.lock:
                return dict(result=self._command(action, data))
        except (ValueError, ThreadListError, watch_list.WatchListError, pdf_opts.PdfOptionsError, OSError) as exc:
            message = _clean(exc, (self._temporary_login, self.settings.userhash, self.settings.proxy))[:512]
            if isinstance(exc, options.CutoffError):
                return dict(error=message, field=exc.field)
            return dict(error=message)
        except Exception:
            return dict(error='操作失败，请重试。')
