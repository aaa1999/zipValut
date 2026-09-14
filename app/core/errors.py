"""引擎共用异常与回调类型。"""
from __future__ import annotations

from typing import Callable

# 进度回调：(当前条目名, 已处理字节, 总字节)
ProgressFn = Callable[[str, int, int], None]


class ArchiveError(Exception):
    """面向用户的可读错误（界面直接展示 message）。"""


class Cancelled(Exception):
    """用户主动取消。"""
