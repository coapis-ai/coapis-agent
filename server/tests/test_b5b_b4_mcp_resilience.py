# -*- coding: utf-8 -*-
"""B4 工作项 1：MCP 断线恢复仿真测试（四件套 + ResilientMCPClient 包装壳）."""
import asyncio

import pytest

import coapis.agents.mcp_resilience as mr
from coapis.agents.mcp_resilience import (
    ResilientMCPClient,
    recover_mcp_client,
    reconnect_mcp_client,
    rebuild_mcp_client,
    reuse_shared_client_reference,
    should_propagate_cancelled_error,
)


class FakeClient:
    """形状对齐 MCP client：connect/close/list_tools/get_tool/call_tool."""

    def __init__(self, connect_ok=True, broken=False):
        self.name = "fake-mcp"
        self.connect_ok = connect_ok
        self.broken = broken
        self.connect_calls = 0
        self.close_calls = 0
        self.list_tools_calls = 0

    async def connect(self):
        self.connect_calls += 1
        if not self.connect_ok:
            raise ConnectionError("server down")
        self.broken = False

    async def close(self):
        self.close_calls += 1

    async def list_tools(self):
        self.list_tools_calls += 1
        if self.broken:
            raise RuntimeError("session closed")
        return ["tool-a"]


# ── 四件套纯函数 ──

@pytest.mark.asyncio
async def test_reconnect_success():
    c = FakeClient()
    c.broken = True
    assert await reconnect_mcp_client(c, timeout=5) is True
    assert c.close_calls == 1 and c.connect_calls == 1


@pytest.mark.asyncio
async def test_reconnect_failure_returns_false():
    c = FakeClient(connect_ok=False)
    assert await reconnect_mcp_client(c, timeout=5) is False


@pytest.mark.asyncio
async def test_recover_via_reconnect_only():
    c = FakeClient()
    c.broken = True
    assert await recover_mcp_client(c) is c


@pytest.mark.asyncio
async def test_recover_via_rebuild_and_reference_reuse(monkeypatch):
    """reconnect 失败 → rebuild（own 路径）→ reconnect 成功 → 引用合并."""
    broken = FakeClient(connect_ok=False)
    broken._coapis_rebuild_info = {
        "transport": "stdio", "name": "fake-mcp",
        "command": "echo", "args": [], "env": {}, "cwd": None,
    }

    class FakeRebuilt(FakeClient):
        def __init__(self, *a, **kw):
            super().__init__(connect_ok=True)
            self.name = "fake-mcp"

    monkeypatch.setattr("coapis.app.mcp.StdIOStatefulClient", FakeRebuilt)
    recovered = await recover_mcp_client(broken)
    # reuse_shared 把 rebuilt 状态并回 original 引用
    assert recovered is broken
    assert broken.connect_calls >= 1


@pytest.mark.asyncio
async def test_rebuild_native_mcp_client():
    """原生 MCPClient 路径：从 mcp_config 重建（B4 泛化）."""
    try:
        from agentscope.mcp import HttpMCPConfig, MCPClient
    except Exception:
        pytest.skip("agentscope MCP unavailable")
    original = MCPClient(
        name="weather",
        is_stateful=False,
        mcp_config=HttpMCPConfig(url="https://example.com/mcp"),
    )
    rebuilt = rebuild_mcp_client(original)
    assert rebuilt is not None
    assert rebuilt.name == "weather"
    assert rebuilt.is_stateful is False
    assert getattr(rebuilt, "_coapis_rebuild_info", None) is not None


def test_rebuild_unrebuildable_returns_none():
    assert rebuild_mcp_client(FakeClient()) is None


def test_reuse_shared_merges_dict():
    a, b = FakeClient(), FakeClient()
    b.extra_attr = 42
    out = reuse_shared_client_reference(a, b)
    assert out is a and a.extra_attr == 42


@pytest.mark.asyncio
async def test_should_propagate_cancelled_basic():
    # 非 CancelledError → False
    assert should_propagate_cancelled_error(ValueError()) is False
    # 在 task 内但未被取消（cancelling()==0）→ False
    assert should_propagate_cancelled_error(asyncio.CancelledError()) is False


# ── ResilientMCPClient 包装壳 ──

@pytest.mark.asyncio
async def test_wrapper_happy_path_no_recovery():
    inner = FakeClient()
    wrapper = ResilientMCPClient(inner)
    assert await wrapper.list_tools() == ["tool-a"]
    assert inner.connect_calls == 0, "正常路径不触发恢复"
    assert wrapper.name == "fake-mcp", "__getattr__ 透传"


@pytest.mark.asyncio
async def test_wrapper_recovers_then_retries():
    inner = FakeClient(connect_ok=True)
    inner.broken = True  # list_tools 会炸，但 reconnect 能救
    wrapper = ResilientMCPClient(inner)
    assert await wrapper.list_tools() == ["tool-a"]
    assert inner.list_tools_calls == 2, "失败一次 + 恢复后重试一次"


@pytest.mark.asyncio
async def test_wrapper_reraises_when_unrecoverable():
    inner = FakeClient(connect_ok=False)
    inner.broken = True
    wrapper = ResilientMCPClient(inner)
    with pytest.raises(RuntimeError, match="session closed"):
        await wrapper.list_tools()


@pytest.mark.asyncio
async def test_wrapper_propagates_real_task_cancel():
    inner = FakeClient()

    async def hang():
        await asyncio.sleep(10)

    async def slow_list_tools():
        await hang()

    inner.list_tools = slow_list_tools
    wrapper = ResilientMCPClient(inner)
    task = asyncio.create_task(wrapper.list_tools())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task