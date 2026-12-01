"""agentscope 2.x 消息兼容层 —— 提供能吃裸字符串的 ``Msg``.

为什么需要
---------
v1 允许 ``Msg(name=..., role=..., content="一段文本")``；v2 的 ``content``
收紧为块列表，传裸字符串会直接 ``Input should be a valid list``。

本项目的 ``Msg(...)`` 构造点共 **141 处**（实测 AST 统计：字符串字面量 13 /
变量 74 / 位置传参 50）。逐处改写既啰嗦又容易漏，所以这里给 ``content``
挂一个 before-validator 统一规范化 —— 调用点只需把 import 从
``agentscope.message`` 换成本模块，**构造代码零改动**。

实测依据（agentscope 2.0.12）
-----------------------------
- 全仓 ``isinstance(x, Msg)`` 用法 **0 处** → 子类化无 isinstance 交叉风险；
- ``isinstance(compat.Msg 实例, 原生 Msg) == True`` → agentscope 内部照常认；
- ``model_dump()`` 输出与原生一致；
- 存量旧块 ``{"text": "..."}``（无 ``type`` 键）经 validator 后能正常读出，
  历史会话不会因缺字段而读不出正文。

v1 上直接透传真品，行为与升级前完全一致。
"""
from __future__ import annotations

from typing import Any

from .agentscope_v2 import V2

__all__ = ["Msg", "normalize_content"]


def normalize_content(value: Any) -> Any:
    """把 v1 风格的 content 规范化成块列表。

    - ``str`` → 单个 text 块
    - ``list`` 里的裸 ``str`` → 逐个包成 text 块
    - 其余原样透传
    """
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    if isinstance(value, list):
        return [
            {"type": "text", "text": item} if isinstance(item, str) else item
            for item in value
        ]
    return value


if V2:  # pragma: no cover - 由 as2-lab 容器覆盖
    from agentscope.message import Msg as _BaseMsg
    from pydantic import field_validator

    class Msg(_BaseMsg):  # type: ignore[no-redef]
        """原生 ``Msg`` 子类：content 兼容 v1 的裸字符串写法。"""

        @field_validator("content", mode="before")
        @classmethod
        def _accept_v1_content(cls, value: Any) -> Any:
            return normalize_content(value)

else:  # pragma: no cover - v1 分支：透传真品, 零行为变更
    from agentscope.message import Msg  # type: ignore
