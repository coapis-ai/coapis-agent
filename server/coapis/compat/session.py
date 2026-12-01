"""agentscope 2.x 会话兼容层.

2.x 删了 ``agentscope.session``；会话状态改由 ``agentscope.state.AgentState``
(pydantic) 承载。本项目的会话存储是自己实现的 ``SessionBase`` 子类
(``SafeJSONSession``)，只依赖这个基类的两个协程方法签名，所以 v2 下给出
同名同签名的 ABC 即可，**不改变任何持久化行为**。
"""
from __future__ import annotations

from abc import abstractmethod
from typing import Any

from .agentscope_v2 import V2

__all__ = ["SessionBase"]

if V2:  # pragma: no cover - 由 as2-lab 容器覆盖

    class SessionBase:
        """v1 ``agentscope.session.SessionBase`` 的等价基类（仅签名对齐）。"""

        @abstractmethod
        async def save_session_state(
            self,
            session_id: str,
            user_id: str = "",
            **state_modules_mapping: Any,
        ) -> None:
            """保存会话状态。"""

        @abstractmethod
        async def load_session_state(
            self,
            session_id: str,
            user_id: str = "",
            allow_not_exist: bool = True,
            **state_modules_mapping: Any,
        ) -> None:
            """载入会话状态。"""

else:  # pragma: no cover - v1 分支: 透传真品
    from agentscope.session import SessionBase  # type: ignore
