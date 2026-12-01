"""vendored 代码所需的异常兼容垫片.

``ToolInvalidArgumentsError`` 在 agentscope 2.x 已不存在; v1 下透传真品,
v2 下用等价 ValueError 子类(仅用于参数校验报错, 不参与业务分支)。
"""
from __future__ import annotations

try:
    from agentscope.exception import ToolInvalidArgumentsError
except ImportError:  # agentscope 2.x

    class ToolInvalidArgumentsError(ValueError):
        """v2 下替代 v1 的 ``agentscope.exception.ToolInvalidArgumentsError``。"""

        def __init__(self, tool_name: str = "", message: str = "") -> None:
            self.tool_name = tool_name
            self.message = message
            super().__init__(f"[{tool_name}] {message}" if tool_name else message)
