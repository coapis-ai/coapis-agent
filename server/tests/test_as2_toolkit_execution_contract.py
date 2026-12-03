# -*- coding: utf-8 -*-
"""as2 工具执行契约回归锁（2026-12-04 实锤）。

根因：``CompatToolkit(_NativeToolkit, _BaseCompatToolkit)`` 的基类顺序，让
2.x 原生 ``Toolkit.call_tool(tool_call, state)`` 在 MRO 上盖掉适配层实现；
v1 内圈（``_v1_impl/v1_react_agent.py``）唯一的工具入口
``await toolkit.call_tool_function(tool_call)`` 于是每次都抛
``TypeError: call_tool() missing 1 required positional argument: 'state'``，
被 ``ToolGuardMixin`` 吞成错误结果 —— UI 上的表现就是"工具结果永远为空"。

这里锁死四件事：
1. 两个入口在 ``CompatToolkit`` 上必须解析到适配层，而不是 2.x 原生；
2. 消费形状符合 v1 约定：``await`` 得到异步生成器，逐块累积 ``content``，
   最后一块 ``is_last=True``；
3. 流式工具（async generator）同样跑得通；
4. 工具异常按 v1 语义上抛，交给 ``ToolGuardMixin`` 统一收口。
"""
from __future__ import annotations

import asyncio

import pytest
from agentscope.tool import ToolResponse

from coapis.compat import TextBlock
from coapis.compat.agentscope_v2 import V2
from coapis.compat.toolkit import (
    CompatToolkit,
    RegisteredToolFunction,
    _BaseCompatToolkit,
)

if not V2:
    # 1.x 下 CompatToolkit 直接就是原生 Toolkit，本文件锁的是 2.x 适配层的形状。
    pytest.skip(
        "agentscope 1.x 无需适配层工具执行契约，跳过",
        allow_module_level=True,
    )


def _toolkit_with(**tools) -> CompatToolkit:
    """绕开 schema 生成，直接按适配层的注册表结构塞工具。"""
    tk = CompatToolkit()
    for name, func in tools.items():
        tk.tools[name] = RegisteredToolFunction(
            tool_func=func,
            original_func=func,
        )
    return tk


def _sync_tool() -> ToolResponse:
    return ToolResponse(content=[TextBlock(type="text", text="TICK")])


async def _stream_tool():
    yield ToolResponse(content=[TextBlock(type="text", text="A")])
    yield ToolResponse(content=[TextBlock(type="text", text="B")])


def _boom_tool() -> ToolResponse:
    raise RuntimeError("kaboom")


def _texts(chunk) -> str:
    out = []
    for block in chunk.content or []:
        out.append(getattr(block, "text", None) or (block.get("text") if isinstance(block, dict) else ""))
    return " ".join(t for t in out if t)


async def _drain(tk, name, tool_input=None):
    gen = await tk.call_tool_function(
        {"name": name, "input": tool_input or {}, "id": "call-1"},
    )
    return [chunk async for chunk in gen]


def test_entries_bind_to_compat_not_native():
    """MRO 反证：一旦回落到 2.x 原生签名，v1 内圈必然因缺 state 崩。"""
    assert CompatToolkit.call_tool is _BaseCompatToolkit.call_tool
    assert CompatToolkit.call_tool_function is _BaseCompatToolkit.call_tool_function


def test_sync_tool_yields_non_empty_last_chunk():
    tk = _toolkit_with(ping=_sync_tool)
    chunks = asyncio.run(_drain(tk, "ping"))

    assert chunks, "工具结果不得为空（本次回归的原始症状）"
    assert chunks[-1].is_last is True
    assert "TICK" in _texts(chunks[-1])
    assert chunks[-1].is_interrupted is False


def test_streaming_tool_accumulates_then_marks_last():
    tk = _toolkit_with(stream=_stream_tool)
    chunks = asyncio.run(_drain(tk, "stream"))

    # 两块增量 + 一块收尾
    assert len(chunks) == 3
    assert _texts(chunks[0]) == "A"
    assert chunks[0].is_last is False
    assert "A" in _texts(chunks[1]) and "B" in _texts(chunks[1])
    assert chunks[-1].is_last is True
    assert "A" in _texts(chunks[-1]) and "B" in _texts(chunks[-1])


def test_call_tool_accepts_v1_name_and_args_form():
    tk = _toolkit_with(ping=_sync_tool)

    async def run():
        return await tk.call_tool("ping", {})

    final = asyncio.run(run())
    assert final is not None
    assert final.is_last is True
    assert "TICK" in _texts(final)


def test_unknown_tool_returns_error_result_instead_of_raising():
    tk = _toolkit_with()
    chunks = asyncio.run(_drain(tk, "nope"))
    assert len(chunks) == 1
    assert chunks[0].is_last is True
    assert "not found" in _texts(chunks[0])


def test_tool_exception_propagates_to_caller():
    """异常不在此层吞掉：ToolGuardMixin 才是错误结果的收口点。"""
    tk = _toolkit_with(boom=_boom_tool)
    with pytest.raises(RuntimeError, match="kaboom"):
        asyncio.run(_drain(tk, "boom"))
