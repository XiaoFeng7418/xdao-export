"""HTML / EPUB 的内嵌图片：分批下载，按正文顺序写出，最后一次引用后释放。"""

from __future__ import annotations

import base64
from collections import Counter
from collections.abc import Callable, Iterable

from ..client import Post, XdaoClient
from ._shared import IMAGE_WORKERS, download_images, fetch_image, guess_mime, iter_post_image_urls


def fetch_data_uri(client: XdaoClient, url: str) -> str:
    """失败返回空串。由导出格式决定保留链接还是略过这张图。"""
    data = fetch_image(client, url)
    if not data:
        return ""
    payload = base64.b64encode(data).decode("ascii")
    return f"data:{guess_mime(url, data)};base64,{payload}"


class EmbeddedImages:
    """只在一份文档内复用已下载的图片，包括失败结果。"""

    def __init__(
        self,
        client: XdaoClient,
        cache: dict[str, str],
        remember: Callable[[str, str], str],
        notify: Callable[[str], None],
        check_cancel: Callable[[], None],
        *,
        limit: int | None = None,
    ) -> None:
        self.client = client
        self.cache = cache
        self.remember = remember
        self.notify = notify
        self.check_cancel = check_cancel
        self.limit = limit
        self.remaining: Counter[str] = Counter()

    def scan(self, posts: list[Post]) -> list[list[str]]:
        """累计图片引用次数。合并导出时先扫描所有串，最后一次引用后再释放缓存。"""
        rows = []
        for post in posts:
            self.check_cancel()
            urls = iter_post_image_urls(self.client, post, include_data=False)
            rows.append(urls)
            self.remaining.update(urls)
        return rows

    def prefetch(self, urls: Iterable[str], after_batch: Callable[[int], None] | None = None) -> None:
        pending: dict[str, str] = {}

        def fetch(url: str) -> None:
            pending[url] = fetch_data_uri(self.client, url)

        def commit(batch: list[str]) -> None:
            # 工作线程只下载、编码；缺图统计和缓存由写出线程按正文顺序更新。
            for url in batch:
                self.remember(url, pending.pop(url))
            if after_batch is not None:
                after_batch(len(batch))

        download_images(
            urls, fetch, self.notify, check_cancel=self.check_cancel,
            batch_size=IMAGE_WORKERS, after_batch=commit,
        )

    def write(self, rows: list[list[str]], write_post: Callable[[int], None]) -> None:
        """按楼层记录所需的累计预取图片数，每批下载完成后依次写出已就绪的楼层。"""
        wanted: dict[str, None] = {}
        required: list[int] = []
        capacity = None if self.limit is None else self.limit - len(self.cache)
        for urls in rows:
            for url in urls:
                # 超出容量的图片由渲染器按需下载，不能截断这一楼。
                if capacity is not None and len(wanted) >= capacity:
                    break
                if url not in self.cache:
                    wanted[url] = None
            required.append(len(wanted))

        written = ready = 0

        def flush(count: int) -> None:
            nonlocal written, ready
            ready += count
            while written < len(rows) and required[written] <= ready:
                self.check_cancel()
                write_post(written)
                for url in rows[written]:
                    self.remaining[url] -= 1
                    if not self.remaining[url]:
                        self.cache.pop(url, None)
                written += 1

        flush(0)
        if wanted:
            self.prefetch(wanted, flush)
