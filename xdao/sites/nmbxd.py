"""X 岛适配器：保留既有客户端接口和原始缓存读取能力。"""

from __future__ import annotations

from ..client import XdaoClient, XdaoError, reply_count
from .base import NormalizedAdapter, ThreadPage, positive_int


class NmbxdSiteAdapter(NormalizedAdapter):
    site = "xdao"
    name = site
    display_name = "X岛"
    cache_prefix = ""
    requires_login = True
    site_url = "https://www.nmbxd1.com"

    def thread_url(self, thread_id: int) -> str:
        return f"{self.site_url}/t/{thread_id}"

    def cache_key(self, thread_id: int) -> str:
        return f"{self.cache_prefix}{int(thread_id)}"

    def fetch_page(self, client, thread_id: int, page: int = 1) -> dict:
        payload = client.fetch_thread_page(thread_id, page)
        if not isinstance(payload, dict) or payload.get("success") is False:
            return payload
        return self.normalize_page(client, payload, page)

    def raise_for_error(self, payload, thread_id: int) -> None:
        super().raise_for_error(payload, thread_id)
        if positive_int(payload.get("id")) != thread_id:
            raise XdaoError(f"返回的串号与请求的串号 {thread_id} 不一致")
        if payload.get("_normalized_page") == 1:
            posts = payload.get("posts")
            main = posts[0] if isinstance(posts, list) and posts else None
            main_id = main.get("id") if isinstance(main, dict) else getattr(main, "id", None)
            if positive_int(main_id) != thread_id:
                raise XdaoError(f"主帖编号与请求的串号 {thread_id} 不一致")
            # 缺失的编号会使整页去重失效。新响应和缓存页使用同一校验。
            for reply in posts[1:]:
                value = reply.get("id") if isinstance(reply, dict) else getattr(reply, "id", None)
                if positive_int(value) in (0, thread_id):
                    raise XdaoError("回复编号无效或与主帖编号相同")

    @staticmethod
    def normalize_page(client, payload: dict, page: int = 1) -> dict:
        if isinstance(payload, str):
            raise XdaoError(payload)
        if not isinstance(payload, dict):
            raise XdaoError(f"接口返回了非预期内容：{type(payload).__name__}")
        if payload.get("_normalized_page") == 1:
            return payload
        if payload.get("success") is False:
            raise XdaoError(str(payload.get("error") or "无法访问串"))
        parsed = client.parse_thread_page(payload, page)
        return ThreadPage(
            thread_id=int(parsed.get("id") or payload.get("id") or 0),
            title=parsed["title"],
            po_hash=parsed.get("po_hash") or "",
            reply_count=reply_count(payload),
            pages=XdaoClient._extract_page_count(payload),
            posts=parsed["posts"],
            has_more=bool(parsed.get("has_more")),
        ).to_payload()

    @staticmethod
    def image_url(client, img: str, ext: str, thumb: bool = False) -> str:
        return client.image_url(img, ext, thumb)
