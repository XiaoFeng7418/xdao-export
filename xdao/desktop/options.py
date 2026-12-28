"""桌面表单可读写的设置项及校验规则。"""

from __future__ import annotations

import math
from dataclasses import replace

from .. import pdf_opts
from ..cache import PAGE_WORKERS_MAX, until_thread_text
from ..exporters import EXPORTERS
from ..post_limit import parse_post_limit
from ..settings import (
    EXPORT_FONT_SIZE_MAX, EXPORT_FONT_SIZE_MIN, MAX_WATCH_INTERVAL, AppSettings, _as_bool, normalize_watch_interval,
)
from ..threadlist import ThreadListError, parse_thread_list
from .bridge import identify

EXPORT = ('format_key', 'scope', 'image_mode', 'max_pages', 'until_floor', 'until_post_id', 'until_thread_id',
          'include_hashes', 'filename_template', 'merge_export', 'skip_existing', 'use_cache')
PREFERENCES = ('export_font_size', 'cache_dir', 'page_workers', 'retries', 'timeout', 'throttle',
               'pdf_paper', 'pdf_orientation', 'pdf_margin', 'pdf_margin_mm', 'pdf_scale',
               'pdf_page_ranges', 'pdf_background')
WATCH = ('watch_interval', 'use_cache', 'verify_cached', 'notify', 'notify_interval')
LIMITS = {
    'export_font_size': (EXPORT_FONT_SIZE_MIN, EXPORT_FONT_SIZE_MAX), 'page_workers': (1, PAGE_WORKERS_MAX),
    'max_pages': (0, 1000000), 'timeout': (1, 3600), 'retries': (0, 100), 'throttle': (0.001, 3600),
    'watch_interval': (15, MAX_WATCH_INTERVAL), 'notify_interval': (1, 365 * 24 * 60 * 60),
}
FIELD_LABELS = {
    'export_font_size': '正文字号（px）', 'page_workers': '同时读取页数', 'max_pages': '每串最多页数',
    'timeout': '超时（秒）', 'retries': '重试次数', 'throttle': '请求间隔（秒）',
    'watch_interval': '检查间隔（秒）', 'notify_interval': '通知间隔（秒）',
}
CHOICES = {'format_key': tuple(EXPORTERS), 'scope': ('all', 'po'), 'image_mode': ('embed', 'url', 'drop', 'folder')}
MAX_INPUT = 131072


class CutoffError(ValueError):
    """截止条件输入无效，界面可定位到对应的输入框。"""

    def __init__(self, message: str, field: str = 'until_thread_id') -> None:
        super().__init__(message)
        self.field = field


def parse_entries(text: str) -> list[str]:
    if not isinstance(text, str) or len(text) > MAX_INPUT:
        raise ValueError('清单过长，请分批导出。')
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line and not line.startswith(('#', '//')) and not identify(line):
            raise ValueError(f'无法识别第 {number} 行的串号或链接。')
    try:
        entries = parse_thread_list(text)
    except ThreadListError as exc:
        raise ValueError(str(exc)) from exc
    return entries


def appearance(settings: AppSettings) -> str:
    extra = settings.extra if isinstance(settings.extra, dict) else {}
    if _as_bool(extra.get('desktop_follow_system'), not settings.config_path.exists()):
        return 'system'
    return settings.theme_name


def set_mode(settings: AppSettings, mode: str) -> AppSettings:
    if mode not in ('light', 'dark', 'system'):
        raise ValueError('无效的外观设置。')
    extra = dict(settings.extra) if isinstance(settings.extra, dict) else {}
    extra['desktop_follow_system'] = mode == 'system'
    return replace(settings, extra=extra, theme_name=settings.theme_name if mode == 'system' else mode)


def public_settings(settings: AppSettings) -> dict:
    data = {key: getattr(settings, key) for key in EXPORT + PREFERENCES + WATCH}
    for key in ('until_floor', 'until_post_id'):
        if data[key] >= 2**53:  # 超出 JavaScript 安全整数范围，避免回填输入框时丢失精度。
            data[key] = str(data[key])
    for key, options in CHOICES.items():
        if data[key] not in options:
            data[key] = options[0]
    data['watch_interval'] = normalize_watch_interval(settings.watch_interval)
    return dict(data, appearance=appearance(settings), signed_in=bool(settings.userhash))


def validated(current: AppSettings, data: dict, fields: tuple[str, ...]) -> AppSettings:
    if not isinstance(data, dict) or data.keys() - set(fields):
        raise ValueError('不支持的设置项。')
    clean = {}
    for key, value in data.items():
        if key in ('until_floor', 'until_post_id'):
            try:
                value = parse_post_limit(value, floor=key == 'until_floor')
            except ValueError as exc:
                raise CutoffError(str(exc), key) from exc
        elif key in LIMITS:
            low, high = LIMITS[key]
            if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
                raise ValueError(f'「{FIELD_LABELS[key]}」应在 {low} 到 {high} 之间。')
            if key in ('export_font_size', 'page_workers', 'max_pages', 'retries') and not isinstance(value, int):
                raise ValueError(f'「{FIELD_LABELS[key]}」必须是整数。')
        elif isinstance(getattr(current, key), bool):
            if not isinstance(value, bool):
                raise ValueError('开关值无效。')
        elif not isinstance(value, str) or len(value) > 4096 or '\x00' in value:
            if key == 'until_thread_id':
                raise CutoffError('「截止串号」请填写不超过 4096 个字符的串号或串网址。')
            raise ValueError('文本设置无效。')
        else:
            value = value.strip()
            if key in CHOICES and value not in CHOICES[key]:
                raise ValueError('选项无效。')
        clean[key] = value
    settings = replace(current, **clean)
    if fields == EXPORT:
        try:
            settings.until_thread_id = until_thread_text(settings.until_thread_id)
        except ValueError as exc:
            raise CutoffError(str(exc)) from exc
        if settings.image_mode == 'folder' and settings.format_key not in ('html', 'markdown'):
            raise ValueError('只有 HTML 和 Markdown 支持将图片保存到同名目录。')
    if fields == PREFERENCES:
        pdf_opts.require_valid_pdf_options(settings.pdf_paper, settings.pdf_orientation, settings.pdf_margin,
                                           settings.pdf_margin_mm, settings.pdf_scale, settings.pdf_page_ranges)
    return settings
