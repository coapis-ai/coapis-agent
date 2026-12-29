# -*- coding: utf-8 -*-
"""B4 工作项 1：MCP 断线恢复（v1 四件套搬为独立模块 + 通用包装壳）.

原生 2.x ``MCPClient`` 三轮探针实锤**无断线重连**（连接断后所有操作抛错直至
进程重启），韧性层必须自有。v1 的四件套在 ``react_agent.py``（2007/2057/2086/
2025 一带）只服务于 v1 轨；本模块把它们搬成**纯函数**（不依赖 CoApisAgent
类），native 轨经 ``ResilientMCPClient`` 包装壳复用同一恢复语义：

    recover = reconnect → rebuild → reconnect → reuse_shared_reference

- 自有 client（``coapis.app.mcp`` 的 StatefulClient 系）：重建走
  ``_coapis_rebuild_info`` 元数据（v1 同款路径）；
- 原生 ``MCPClient``：重建走 ``client.mcp_config``（StdioMCPConfig/
  HttpMCPConfig 原样保留）+ ``is_stateful``，构造新实例后同样带 rebuild_info。

**接线边界**（本批不含，B4b）：native runner ``register_mcp_clients`` 仍是
no-op——原生 Toolkit 无 ``register_mcp_client`` API（构造期 mcps 参数 +
stateful 必须先 connected 实锤，_toolkit.py:145），动态注册需自建
list_tools→add_tool 路由桥，且 dev 现无真实 MCP 场景可验收。本模块先行
落盘并有全链仿真测试，接线批次随真实场景交付。

决策模型无关：全程不触碰判官/决策模型任何属性。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def should_propagate_cancelled_error(error: BaseException) -> bool:
    """Only swallow MCP-internal cancellations, not task cancellation.

    （v1 ``_should_propagate_cancelled_error`` 逐字搬运。）
    """
    if not isinstance(error, asyncio.CancelledError):
        return False
    task = asyncio.current_task()
    if task is None:
        return False
    cancelling = getattr(task, "cancelling", None)
    if callable(cancelling):
        return cancelling() > 0
    # Python < 3.11: Task.cancelling() 不可用 → 传播，防吞真取消。
    return True


async def reconnect_mcp_client(client: Any, timeout: float = 60.0) -> bool:
    """Best-effort reconnect for stateful MCP clients.（v1 同款）"""
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        try:
            await close_fn()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    connect_fn = getattr(client, "connect", None)
    if not callable(connect_fn):
        return False
    try:
        await asyncio.wait_for(connect_fn(), timeout=timeout)
        return True
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        return False
    except Exception:  # noqa: BLE001
        return False


def _rebuild_own_client(client: Any) -> Any:
    """从 ``_coapis_rebuild_info`` 重建自有 StatefulClient（v1 路径）."""
    rebuild_info = getattr(client, "_coapis_rebuild_info", None)
    if not isinstance(rebuild_info, dict):
        return None
    from coapis.app.mcp import HttpStatefulClient, StdIOStatefulClient

    transport = rebuild_info.get("transport")
    name = rebuild_info.get("name")
    client_key = rebuild_info.get("client_key")
    try:
        if transport == "stdio":
            rebuilt = StdIOStatefulClient(
                name=name,
                command=rebuild_info.get("command"),
                args=rebuild_info.get("args", []),
                env=rebuild_info.get("env", {}),
                cwd=rebuild_info.get("cwd"),
            )
        else:
            import os

            raw_headers = rebuild_info.get("headers") or {}
            headers = (
                {k: os.path.expandvars(v) for k, v in raw_headers.items()}
                if raw_headers
                else None
            )
            rebuilt = HttpStatefulClient(
                name=name,
                transport=transport,
                url=rebuild_info.get("url"),
                headers=headers,
            )
    except Exception as exc:  # noqa: BLE001 - 配置坏就重建失败
        logger.debug("MCP rebuild failed for %r: %s", name, exc)
        return None
    setattr(rebuilt, "_coapis_rebuild_info", rebuild_info)
    if client_key:
        setattr(rebuilt, "client_key", client_key)
    return rebuilt


def _rebuild_native_client(client: Any) -> Any:
    """从 ``mcp_config`` 重建原生 MCPClient（B4 泛化，v1 无此路径）."""
    mcp_config = getattr(client, "mcp_config", None)
    if mcp_config is None:
        return None
    try:
        from agentscope.mcp import MCPClient

        rebuilt = MCPClient(
            name=getattr(client, "name", "mcp"),
            is_stateful=bool(getattr(client, "is_stateful", False)),
            mcp_config=mcp_config,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Native MCP rebuild failed: %s", exc)
        return None
    # 让二次故障还能再重建（原生实例也带 rebuild_info）。
    setattr(rebuilt, "_coapis_rebuild_info", {
        "transport": getattr(mcp_config, "type", None)
        or ("stdio" if hasattr(mcp_config, "command") else "http"),
        "name": getattr(client, "name", None),
    })
    return rebuilt


def rebuild_mcp_client(client: Any) -> Any:
    """Rebuild a fresh MCP client instance; None when unrebuildable."""
    rebuilt = _rebuild_own_client(client)
    if rebuilt is not None:
        return rebuilt
    return _rebuild_native_client(client)


def reuse_shared_client_reference(
    original_client: Any,
    rebuilt_client: Any,
) -> Any:
    """Keep manager-shared client reference stable after rebuild.（v1 同款）"""
    original_dict = getattr(original_client, "__dict__", None)
    rebuilt_dict = getattr(rebuilt_client, "__dict__", None)
    if isinstance(original_dict, dict) and isinstance(rebuilt_dict, dict):
        original_dict.update(rebuilt_dict)
        return original_client
    return rebuilt_client


async def recover_mcp_client(client: Any) -> Any:
    """Recover MCP client from broken session; None when unrecoverable."""
    if await reconnect_mcp_client(client):
        return client
    rebuilt_client = rebuild_mcp_client(client)
    if rebuilt_client is None:
        return None
    if await reconnect_mcp_client(rebuilt_client):
        return reuse_shared_client_reference(
            original_client=client,
            rebuilt_client=rebuilt_client,
        )
    return None


class ResilientMCPClient:
    """通用 MCP 客户端包装壳：操作失败走恢复链、单次重试.

    包住任何具备 ``connect/close/list_tools/get_tool/call_tool`` 形状的
    client（原生 MCPClient 或自有 StatefulClient）。除恢复语义外全部
    ``__getattr__`` 透明委托（name/timeout/is_connected 等属性原样可见）。

    恢复失败不抛恢复层异常——操作原样抛出**首次**异常，由上层
    （注册循环/调用方）按 v1 契约 skip 该 client。
    """

    def __init__(self, client: Any) -> None:
        object.__setattr__(self, "_client", client)
        # rebuild_info 透传：包装壳自身也带上，恢复链可识别。
        info = getattr(client, "_coapis_rebuild_info", None)
        if info is not None:
            object.__setattr__(self, "_coapis_rebuild_info", info)

    @property
    def client(self) -> Any:
        return object.__getattribute__(self, "_client")

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_client"), name)

    async def _with_recovery(self, op: str, *args: Any, **kwargs: Any):
        inner = self.client
        method = getattr(inner, op)
        first: Optional[BaseException] = None
        try:
            return await method(*args, **kwargs)
        except asyncio.CancelledError as cancel:
            # 真任务取消照传（v1 契约）；MCP 内部取消进恢复链。
            if should_propagate_cancelled_error(cancel):
                raise
            first = cancel
        except Exception as exc:  # noqa: BLE001 - 进入恢复链
            first = exc
        logger.warning(
            "MCP client '%s' op %s failed (%s); trying recovery",
            getattr(inner, "name", "?"), op, first,
        )
        recovered = await recover_mcp_client(inner)
        if recovered is None:
            raise first
        object.__setattr__(self, "_client", recovered)
        return await getattr(recovered, op)(*args, **kwargs)

    async def connect(self) -> None:
        await self._with_recovery("connect")

    async def list_tools(self, *args: Any, **kwargs: Any):
        return await self._with_recovery("list_tools", *args, **kwargs)

    async def get_tool(self, *args: Any, **kwargs: Any):
        return await self._with_recovery("get_tool", *args, **kwargs)

    async def call_tool(self, *args: Any, **kwargs: Any):
        return await self._with_recovery("call_tool", *args, **kwargs)

    async def close(self) -> None:
        close_fn = getattr(self.client, "close", None)
        if callable(close_fn):
            await close_fn()