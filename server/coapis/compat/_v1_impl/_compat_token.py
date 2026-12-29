# -*- coding: utf-8 -*-
"""token 承接件（agentscope 2.x 已整删 ``agentscope.token``）。

只承接 v1 内核引用的抽象基类，行为与 1.0.21 逐字一致
（``TokenCounterBase.count`` 是 async 抽象方法）。具体计数器仍由调用方提供，
这里不新增任何计数实现。

来源：agentscope 1.0.21 ``token/_token_base.py``（Apache-2.0）。
"""
from __future__ import annotations

from abc import abstractmethod
from typing import Any

__all__ = ["TokenCounterBase"]


class TokenCounterBase:
    """The base class for token counting."""

    @abstractmethod
    async def count(
        self,
        messages: list[dict],
        **kwargs: Any,
    ) -> int:
        """Count the number of tokens by the given model and messages."""
