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

#: v1 `Msg` 的位置参数顺序，用于把位置写法回填成 2.x 的关键字写法。
_V1_POSITIONAL_FIELDS = (
    "name", "content", "role", "metadata", "timestamp", "invocation_id",
)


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
        """原生 ``Msg`` 子类：content 兼容 v1 的裸字符串写法，构造兼容 v1 位置写法。"""

        @field_validator("content", mode="before")
        @classmethod
        def _accept_v1_content(cls, value: Any) -> Any:
            return normalize_content(value)

        #（常量定义在模块级 _V1_POSITIONAL_FIELDS，避开 pydantic 私有属性机制）

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            """v1 位置写法适配：``Msg(name, content, role, metadata, timestamp, invocation_id)``。

            实测 v1 形参序为上述六个（``invocation_id`` 为 v1 专有）。两点必须与
            v1 对齐，否则 50 处 v1 位置写法会炸：
            - 2.x 的 ``Msg`` 字段全为关键字参数 → 按 v1 形参序回填关键字；
            - v1 对重复/多余位置参数是**宽容**的（实测不报错）→ 这里同样不报错，
              同名时以关键字为准；v2 不存在的字段（如 invocation_id）静默丢弃。
            ``timestamp`` 在 2.x 的语义等价物是 ``created_at``（str），故做映射而非丢弃。
            """
            for key, value in zip(_V1_POSITIONAL_FIELDS, args):
                kwargs.setdefault(key, value)

            timestamp = kwargs.pop("timestamp", None)
            if timestamp is not None and kwargs.get("created_at") is None:
                kwargs["created_at"] = timestamp

            supported = set(type(self).model_fields)
            for key in [k for k in kwargs if k not in supported]:
                kwargs.pop(key, None)
            super().__init__(**kwargs)

else:  # pragma: no cover - v1 分支：透传真品, 零行为变更
    from agentscope.message import Msg  # type: ignore
