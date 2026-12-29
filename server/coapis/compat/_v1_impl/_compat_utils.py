# -*- coding: utf-8 -*-
"""v1 内核移植所需的零碎工具承接件。

agentscope 2.x 删掉了 ``agentscope._utils`` 里的若干私有辅助函数，而 v1 内核
（``v1_agent_base`` / ``v1_agent_meta`` / ``v1_react_agent``）在模块级就 import
它们。这里按 1.0.21 的行为等价重建，逻辑逐条对照上游源码，不做"改进"。

来源：agentscope 1.0.21 ``_utils/_common.py``（Apache-2.0）。
"""
from __future__ import annotations

import datetime
import inspect
import os
import types
from typing import Any, Callable

from agentscope._logging import logger  # v2 仍在，直接复用

__all__ = [
    "logger",
    "_get_timestamp",
    "_is_async_func",
    "_execute_async_or_sync_func",
    "_AsyncNullContext",
]


def _get_timestamp(add_random_suffix: bool = False) -> str:
    """``YYYY-MM-DD HH:MM:SS.sss``，可选随机后缀（对齐 1.0.21）。"""
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if add_random_suffix:
        timestamp += f"_{os.urandom(3).hex()}"
    return timestamp


async def _is_async_func(func: Any) -> bool:
    """是否异步函数/异步生成器/协程对象（对齐 1.0.21）。"""
    return (
        inspect.iscoroutinefunction(func)
        or inspect.isasyncgenfunction(func)
        or isinstance(func, types.CoroutineType)
        or isinstance(func, types.AsyncGeneratorType)
    )


async def _execute_async_or_sync_func(
    func: Callable,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """异步函数就 await，同步函数就直接调（对齐 1.0.21）。"""
    if await _is_async_func(func):
        return await func(*args, **kwargs)
    return func(*args, **kwargs)


class _AsyncNullContext:
    """空异步上下文管理器（v1 里给 tracing 用的占位）。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs

    async def __aenter__(self) -> "_AsyncNullContext":
        return self

    async def __aexit__(self, *args: Any, **kwargs: Any) -> None:
        return None
