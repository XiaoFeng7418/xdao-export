"""手动导出与预览共用的串内截止条件。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .client import Post, XdaoError

if TYPE_CHECKING:
    from .settings import AppSettings


def parse_post_limit(value: object, *, floor: bool) -> int:
    """空值或 0 取消限制。允许直接粘贴 #楼层、No.回复号。"""
    if value is None:
        return 0
    if type(value) is int and 0 <= value < 10**19:
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        prefix = r"[#＃]" if floor else r"No[.．]"
        match = re.fullmatch(rf"(?:{prefix}\s*)?(\d{{1,19}})", text, re.IGNORECASE)
        if match:
            return int(match[1])
    field, example = ("截止楼层", "#12") if floor else ("截止回复号", "No.12345678")
    raise ValueError(f"「{field}」请填写最多 19 位的正整数，如 {example}，留空或填 0 取消限制。")


@dataclass(frozen=True)
class PostLimit:
    until_floor: int = 0
    until_post_id: int = 0

    def __bool__(self) -> bool:
        return bool(self.until_floor or self.until_post_id)

    def reached(self, floor: int, post_id: int) -> bool:
        """按首次出现的顺序计楼。回复号可能不连续，越过指定编号也要停止。"""
        if floor == 1 and 0 < self.until_post_id < post_id:
            raise XdaoError(f"截止回复号 No.{self.until_post_id} 小于主帖号 No.{post_id}，请检查输入。")
        return floor == self.until_floor or 0 < self.until_post_id <= post_id

    def select(self, posts: list[Post]) -> list[Post]:
        if not self:
            return posts
        selected = {}
        for post in posts:
            if post.id in selected:
                continue
            selected[post.id] = post
            if self.reached(len(selected), post.id):
                if 0 < self.until_post_id < post.id:
                    del selected[post.id]
                break
        return list(selected.values())

    def note(self, posts: list[Post], reached: bool) -> str:
        if not self or not posts:
            return ""
        last = f"第 {len(posts)} 楼（No.{posts[-1].id}）"
        if not reached:
            return f"未达到指定截止位置，已抓取到{last}。"
        if len(posts) != self.until_floor and posts[-1].id != self.until_post_id:
            return f"未找到回复 No.{self.until_post_id}，已截止到此前的{last}。"
        return f"已按指定范围截止到{last}。"


def post_limit_kwargs(settings: AppSettings | PostLimit) -> dict[str, int]:
    return {key: value for key in ("until_floor", "until_post_id") if (value := getattr(settings, key, 0))}


def limit_suffix(settings: AppSettings | PostLimit) -> str:
    parts = []
    if settings.until_floor:
        parts.append(f"第{settings.until_floor}楼")
    if settings.until_post_id:
        parts.append(f"No.{settings.until_post_id}")
    return "（截至" + "或".join(parts) + "）" if parts else ""
