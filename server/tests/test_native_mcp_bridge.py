"""MCP 桥接回归测试（2026-12-24「MCP 配置了为什么不进入」断根验收）。

覆盖三条基础保障：
1. native 轨 register_mcp_clients 真把客户端工具注册进 toolkit（mcp_ 前缀可见）；
2. 组描述带工具名清单（模型发现 MCP 工具的唯一前置依据）；
3. apply_query_preactivation 关键词命中 → MCP 组被激活。
"""
from __future__ import annotations

import pytest

from coapis.agents.native_runner_compat import NativeRunnerCompatMixin


class _FakeMcpTool:
    def __init__(self, name: str, description: str = ""):
        self.name = name
        self.description = description
        self.inputSchema = {"type": "object", "properties": {}}


class _FakeMcpClient:
    """最小 MCP 客户端：list_tools 返回工具，无 get_callable_function（走 v2 分支）。"""

    def __init__(self, name: str, tools: list):
        self.name = name
        self._tools = tools
        self.timeout = None

    async def list_tools(self):
        return list(self._tools)


class _Host(NativeRunnerCompatMixin):
    """只装 MCP 桥接所需的最小宿主。"""

    def __init__(self, toolkit, clients):
        self.toolkit = toolkit
        self._mcp_clients = clients
        self._mcp_group_keywords = {}
        self._agent_config = None


def _make_toolkit():
    from agentscope.tool import Toolkit  # compat 补丁后 = CompatToolkit

    return Toolkit()


@pytest.mark.asyncio
async def test_native_register_mcp_clients_registers_tools():
    tk = _make_toolkit()
    client = _FakeMcpClient("demo_server", [_FakeMcpTool("demo_echo", "回显")])
    host = _Host(tk, [client])

    await host.register_mcp_clients()

    assert "demo_echo" in tk.tools, f"MCP 工具未入册: {sorted(tk.tools)}"
    reg = tk.tools["demo_echo"]
    assert reg.source == "mcp"
    assert reg.mcp_name == "demo_server"


@pytest.mark.asyncio
async def test_native_register_mcp_clients_group_description_lists_tools():
    tk = _make_toolkit()
    client = _FakeMcpClient("oa_system", [_FakeMcpTool("oa_report", "报告")])
    host = _Host(tk, [client])

    await host.register_mcp_clients()

    group = tk.groups.get("mcp_oa_system")
    assert group is not None, f"MCP 组未创建: {sorted(tk.groups)}"
    assert group.active is False, "MCP 组默认不应激活（v1 语义：关键词/ResetTools 激活）"
    assert "oa_report" in (group.description or ""), (
        f"组描述未含工具名清单: {group.description!r}"
    )


@pytest.mark.asyncio
async def test_native_preactivation_activates_mcp_group_on_keyword():
    tk = _make_toolkit()
    client = _FakeMcpClient("oa_system", [_FakeMcpTool("oa_report")])
    host = _Host(tk, [client])
    await host.register_mcp_clients()

    # v1 关键词语义 = server 名 token（"oa_system" → {"system", "oa_system"}）
    activated = host.apply_query_preactivation("帮我看看 oa_system 里的审批")

    assert "mcp_oa_system" in activated
    assert tk.groups["mcp_oa_system"].active is True


@pytest.mark.asyncio
async def test_native_preactivation_no_match_stays_inactive():
    tk = _make_toolkit()
    client = _FakeMcpClient("oa_system", [_FakeMcpTool("oa_report")])
    host = _Host(tk, [client])
    await host.register_mcp_clients()

    activated = host.apply_query_preactivation("今天天气怎么样")

    assert activated == []
    assert tk.groups["mcp_oa_system"].active is False


@pytest.mark.asyncio
async def test_native_register_mcp_clients_survives_broken_client(caplog):
    """单客户端炸不影响其余（与 v1 一致），且 0 入册时不留假象。"""

    class _Broken:
        name = "broken_server"

        async def list_tools(self):
            raise RuntimeError("connection reset")

    tk = _make_toolkit()
    good = _FakeMcpClient("good_server", [_FakeMcpTool("good_echo")])
    host = _Host(tk, [_Broken(), good])

    await host.register_mcp_clients()

    assert "good_echo" in tk.tools
    assert "broken_server" not in {
        getattr(r, "mcp_name", None) for r in tk.tools.values()
    }


@pytest.mark.asyncio
async def test_native_register_mcp_clients_no_clients_is_noop():
    tk = _make_toolkit()
    host = _Host(tk, [])
    await host.register_mcp_clients()  # 不炸即可
    assert not any(t.startswith("mcp_") for t in tk.tools)

# ── 2026-12-27 W2.0 原生 Toolkit 分支（真·agentscope Toolkit，无 compat 补丁）──


class _FakeNativeToolkit:
    """最小原生 Toolkit 替身：有 tool_groups 列表，无 register_mcp_client/
    groups/create_tool_group——与真·agentscope.tool.Toolkit 的探测面一致。"""

    def __init__(self):
        from agentscope.tool import ToolGroup

        self.tool_groups = [ToolGroup(name="basic", description="base tools")]


@pytest.mark.asyncio
async def test_native_toolkit_clients_attached_to_group_mcps():
    tk = _FakeNativeToolkit()
    client = _FakeMcpClient("oa_server", [_FakeMcpTool("oa_create")])
    host = _Host(tk, [client])

    await host.register_mcp_clients()

    grp = next((g for g in tk.tool_groups if g.name == "mcp_oa_server"), None)
    assert grp is not None, "MCP 组未创建"
    names = {getattr(c, "name", "") for c in grp.mcps}
    assert "oa_server" in names, f"客户端未挂入 group.mcps: {names}"
    assert "oa_create" in grp.description, f"组描述缺工具名单: {grp.description}"


@pytest.mark.asyncio
async def test_native_toolkit_registration_idempotent():
    tk = _FakeNativeToolkit()
    client = _FakeMcpClient("dup_server", [_FakeMcpTool("dup_echo")])
    host = _Host(tk, [client])

    await host.register_mcp_clients()
    await host.register_mcp_clients()  # 第二轮：不重复挂

    grp = next((g for g in tk.tool_groups if g.name == "mcp_dup_server"), None)
    mcps = [getattr(c, "name", "") for c in grp.mcps]
    assert mcps.count("dup_server") == 1, f"重复挂载: {mcps}"


@pytest.mark.asyncio
async def test_native_toolkit_broken_client_does_not_block_others():
    class _Broken:
        name = "broken_native"

        async def list_tools(self):
            raise RuntimeError("reset")

    tk = _FakeNativeToolkit()
    good = _FakeMcpClient("good_native", [_FakeMcpTool("good_echo")])
    host = _Host(tk, [_Broken(), good])

    await host.register_mcp_clients()

    grp = next((g for g in tk.tool_groups if g.name == "mcp_good_native"), None)
    assert grp is not None and any(
        getattr(c, "name", "") == "good_native" for c in grp.mcps
    )
