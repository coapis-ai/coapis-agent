# -*- coding: utf-8 -*-
"""B5b W1.2 回归测试：原生 Msg 块尺子的卸载机制（shared-code 保护）.

尺子（compat/msg.py `_install_native_block_ruler`）把 tool_call.input 归一成
dict，会打断原生 Agent 的工具执行（_json_loads_with_repair 要 JSON 字符串）。
`uninstall_native_block_ruler` 是其可逆卸载，供 B5b 原生内核（W1.8 loader 切轨）
使用。本测试锁死：卸载恢复原生行为、重装幂等、v1 路径不回退。

⚠️ 本测试改动全局 Msg 类状态，用 fixture 保证测前测后尺子均为默认安装态。
"""
from __future__ import annotations

import json

import pytest

from agentscope.message import Msg as NativeMsg, ToolCallBlock
from coapis.compat.msg import (
    _install_native_block_ruler,
    uninstall_native_block_ruler,
)


@pytest.fixture
def ruler_installed():
    """测前确保尺子安装，测后恢复默认安装态（不污染其他测试）。"""
    _install_native_block_ruler()
    yield
    _install_native_block_ruler()


def _toolcall_msg(i: str):
    return NativeMsg(
        name="Friday", role="assistant",
        content=[ToolCallBlock(id=i, name="calc", input=json.dumps({"a": 1}))],
    )


# ── 默认态：尺子装着，v1 路径正常 ────────────────────────────────────

def test_默认装尺子_v1路径归一(ruler_installed):
    assert getattr(NativeMsg, "_coapis_block_ruler", False) is True
    uses = _toolcall_msg("c1").get_content_blocks("tool_use")
    assert len(uses) == 1
    block = uses[0]
    inp = block.get("input") if isinstance(block, dict) \
        else getattr(block, "input", None)
    assert isinstance(inp, dict), "尺子态下 v1 块 input 应为 dict"


# ── 卸载：恢复原生行为 ──────────────────────────────────────────────

def test_卸载后_尺子标志清除(ruler_installed):
    uninstall_native_block_ruler()
    assert getattr(NativeMsg, "_coapis_block_ruler", False) is False


def test_卸载后_原生tool_call块可读(ruler_installed):
    uninstall_native_block_ruler()
    calls = _toolcall_msg("c2").get_content_blocks("tool_call")
    assert len(calls) == 1
    block = calls[0]
    assert isinstance(block, ToolCallBlock), "卸载后应返回原生 ToolCallBlock"
    assert isinstance(block.input, str), "原生契约：input 是 JSON 字符串"
    assert json.loads(block.input) == {"a": 1}
    assert hasattr(block, "state"), "原生块有 state 属性"


def test_卸载后_input可被原生工具执行解析(ruler_installed):
    """W1.2 根因验收：_execute_tool_call 的 _json_loads_with_repair 路径。"""
    from agentscope._utils._common import _json_loads_with_repair
    uninstall_native_block_ruler()
    block = _toolcall_msg("c3").get_content_blocks("tool_call")[0]
    parsed = _json_loads_with_repair(block.input, {"type": "object"})
    assert parsed == {"a": 1}


def test_卸载幂等_重复调用不炸(ruler_installed):
    uninstall_native_block_ruler()
    uninstall_native_block_ruler()  # 第二次应为 no-op
    assert getattr(NativeMsg, "_coapis_block_ruler", False) is False


# ── 重装：幂等 + v1 不回退 ──────────────────────────────────────────

def test_重装后_v1路径恢复(ruler_installed):
    uninstall_native_block_ruler()
    _install_native_block_ruler()
    assert getattr(NativeMsg, "_coapis_block_ruler", False) is True
    uses = _toolcall_msg("c4").get_content_blocks("tool_use")
    assert len(uses) == 1