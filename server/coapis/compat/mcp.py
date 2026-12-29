"""agentscope 2.x MCP 兼容层 —— ``StatefulClientBase`` 基类.

2.x 里 ``agentscope.mcp`` 被搬进 ``agentscope.tool._builtin._builtins`` 并且
形状变了（实测 2.0.12：``import agentscope.mcp`` → ModuleNotFoundError），
它的类不再以私有路径暴露。

而我方 ``coapis/app/mcp/stateful_client.py`` 里的
``HttpStatefulClient`` / ``StdIOStatefulClient`` 只把这个基类当**类型锚点**
用（实测：文件内不调 ``super().__init__``，``name / session / is_connected``
都是自己赋值的；连接、重试、reload 全是我方自己实现的），所以这里：

- v1：透传上游真品，行为与升级前一致；
- v2：给一个最小等价基类（只保证 ``name`` 属性和 connect/close 契约存在），
  避免为了一个空壳基类去内迁上游那 176 行带 MCPToolFunction 依赖的实现。
"""
from __future__ import annotations

from abc import abstractmethod
from typing import Any

__all__ = ["StatefulClientBase", "IS_V1_MCP"]


def _load_stateful_client_base() -> tuple[Any, bool]:
    """v1 取上游真品；v2 取最小等价基类."""
    try:
        from agentscope.mcp import StatefulClientBase as _Base  # type: ignore[import-not-found]

        return _Base, True
    except ImportError:
        pass

    class StatefulClientBase:  # type: ignore[no-redef]
        """长连接 MCP 客户端基类（v2 最小等价实现）.

        与 1.x 同名的类只提供同样的三件事：``name`` 属性、可选
        ``session`` / ``is_connected`` 占位、以及 ``connect`` /
        ``close`` 的抽象契约。真正的连接管理由我方子类负责。
        """

        def __init__(self, name: str = "", *args: Any, **kwargs: Any) -> None:
            self.name = name
            self.session: Any = None
            self.is_connected = False

        @abstractmethod
        async def connect(self, *args: Any, **kwargs: Any) -> None:
            """建立到 MCP 服务器的长连接。"""

        @abstractmethod
        async def close(self, *args: Any, **kwargs: Any) -> None:
            """关闭连接并清理会话。"""

    return StatefulClientBase, False


StatefulClientBase, IS_V1_MCP = _load_stateful_client_base()
