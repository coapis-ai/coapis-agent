# -*- coding: utf-8 -*-
"""B5b B1 测试：native 轨文件/shell/代码执行能力自足（修订版 B1 锁账）.

背景（2026-12-23 实测定案）：原 B1 计划「用原生 Read/Write/Edit/Bash 替换
execute_python_code/view_text_file/write_text_file」**前提被证伪**——三件套
从未注册进 registry（``coapis/compat/tools.py`` 与 ``agents/tools/__init__.py``
的导出为零消费门面残留，清理归 B7）。native 轨的文件与代码执行能力由
CoApis registry 套件承担，本测试锁定以下事实防回归：

  1. basic 组含文件四件套（write/read/edit/append_file）且真写盘；
  2. shell/code 工具在 on-demand ``shell`` 组：默认 schema 不可见，
     未激活直调得到 ``ToolGroupInactiveError`` + ``reset_tools`` 指引；
  3. ``reset_tools({组名: true})`` 激活后工具真跑（激活态存
     ``state.tool_context.activated_groups``，native 2.0.12 契约）；
  4. v1 三件套不在 registry（死代码事实锁账；B7 清理时此测试提醒）。

所有符号均经容器探针实测（2026-12-23），非凭记忆。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from agentscope.message import ToolCallBlock
from agentscope.state import AgentState

from coapis.agents.native_agent import CoApisAgentNative


def _make_agent() -> CoApisAgentNative:
    agent = CoApisAgentNative()
    agent._language = "zh"
    agent._agent_config = SimpleNamespace(
        id="b1-test",
        language="zh",
        running=SimpleNamespace(tool_groups_enabled=True),
    )
    return agent


async def _schema_names(toolkit) -> list[str]:
    schemas = await toolkit.get_tool_schemas()
    return sorted(s["function"]["name"] for s in schemas)


async def _call(toolkit, state, name: str, args: dict, cid: str = "1") -> str:
    """调工具并把所有 text 块拼成字符串（native call_tool 契约）."""
    tc = ToolCallBlock(
        type="tool_call", id=f"call_{cid}", name=name, input=json.dumps(args),
    )
    texts: list[str] = []
    async for ch in toolkit.call_tool(tc, state):
        for blk in getattr(ch, "content", None) or []:
            if getattr(blk, "type", "") == "text":
                texts.append(getattr(blk, "text", "") or "")
    return "\n".join(texts)


# ── 1. basic 组文件四件套 + 真写盘 ────────────────────────────────────

def test_basic组含文件四件套且edit真写盘(tmp_path):
    toolkit = _make_agent()._create_native_toolkit()
    names = asyncio.run(_schema_names(toolkit))
    for w in ("write_file", "read_file", "edit_file", "append_file"):
        assert w in names, f"basic 组缺文件工具 {w}"

    fpath = str(tmp_path / "b1.txt")
    state = AgentState(session_id="b1-t1")

    async def _run():
        await _call(toolkit, state, "write_file",
                    {"file_path": fpath, "content": "line1\nline2\n"}, "w")
        await _call(toolkit, state, "edit_file",
                    {"file_path": fpath, "old_text": "line1",
                     "new_text": "LINE1-EDITED"}, "e")
        return await _call(toolkit, state, "read_file",
                           {"file_path": fpath}, "r")

    read_back = asyncio.run(_run())
    assert "LINE1-EDITED" in read_back
    # 盘上真值（不信工具回显，信盘）
    with open(fpath, encoding="utf-8") as f:
        assert "LINE1-EDITED" in f.read()


# ── 2. on-demand shell 组：默认不可见 + 未激活直调有指引 ──────────────

def test_shell组工具默认不在schema_未激活直调给指引():
    toolkit = _make_agent()._create_native_toolkit()
    names = asyncio.run(_schema_names(toolkit))
    # on-demand 组工具不进默认 schema（与 v1 轨同源分组设计）
    assert "execute_shell_command" not in names
    assert "code_exec" not in names

    state = AgentState(session_id="b1-t2")
    txt = asyncio.run(_call(
        toolkit, state, "execute_shell_command",
        {"command": "echo x"}, "s",
    ))
    # native 契约：ERROR 块带组名 + reset_tools 激活指引（2.0.12 _toolkit.py:265）
    assert "ToolGroupInactiveError" in txt
    assert "shell" in txt
    assert "reset_tools" in txt


# ── 3. reset_tools 激活链路真跑 ───────────────────────────────────────

def test_reset_tools激活shell组后工具真跑():
    toolkit = _make_agent()._create_native_toolkit()
    state = AgentState(session_id="b1-t3")

    async def _run():
        # 元工具语义（2.0.12 实测）：kwargs 键即组名、值即开关
        out = await _call(toolkit, state, "reset_tools",
                          {"shell": True}, "m")
        assert "shell" in out
        assert state.tool_context.activated_groups == ["shell"]
        return await _call(toolkit, state, "execute_shell_command",
                           {"command": "echo b1-activated-ok"}, "s")

    txt = asyncio.run(_run())
    assert "b1-activated-ok" in txt


# ── 4. v1 三件套死代码事实锁账 ────────────────────────────────────────

def test_v1三件套不在registry_死代码事实():
    from coapis.agents.tools.registry import get_registered_tools

    regs = get_registered_tools()
    trio = ("execute_python_code", "view_text_file", "write_text_file")
    for name in trio:
        assert name not in regs, (
            f"{name} 出现在 registry——若 B7 清理时复活了门面导出，此断言提醒核对"
        )