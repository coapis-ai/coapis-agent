# -*- coding: utf-8 -*-
"""tracing 承接件（agentscope 2.x 已整删 ``agentscope.tracing``）。

v1 内核用 ``@trace_reply`` / ``@trace_llm`` 等装饰器挂 OpenTelemetry span。
2.x 换成自带的事件流观测，私有 tracing 模块整体不存在。

这里的策略是**显式 no-op 透传**，而不是假装还原 span 语义：
装饰器只做 ``functools.wraps`` 后原样返回被装饰对象，因此被装饰函数的
入参、返回、异常传播全部不变，唯一损失是"没有 span"。观测口径的缺口是
有意记录的，不在本批次补（B2 只保证功能，不保证观测）。
"""
from __future__ import annotations

import functools
from typing import Any, Callable

__all__ = ["trace_reply", "trace_llm", "trace_format", "trace_tool_execution"]


def _passthrough(func: Callable) -> Callable:
    return func


def trace_reply(*args: Any, **kwargs: Any) -> Callable:  # noqa: D401
    """no-op：兼容 ``@trace_reply`` 与 ``@trace_reply(...)`` 两种用法。"""
    if len(args) == 1 and callable(args[0]) and not kwargs:
        return _passthrough(args[0])

    def deco(func: Callable) -> Callable:
        return _passthrough(func)

    return deco


trace_llm = trace_reply
trace_format = trace_reply
trace_tool_execution = trace_reply
