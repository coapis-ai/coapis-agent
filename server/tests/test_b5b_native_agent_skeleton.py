# -*- coding: utf-8 -*-
"""B5b W1.1 骨架测试：CoApisAgentNative 原生契约装配 + 适配 helper.

验证范围（W1.1 = 骨架，只证「原生契约可装配」）：
  1. 构造不报错，formatter 挂到 model 包装链（原生 Agent 读 model.formatter）
  2. max_iters 进 react_config（不是实例属性）
  3. toolkit / state / middlewares 装配正确
  4. attach_formatter 沿 _inner 链每层都挂
  5. normalize_tool_blocks 把 tool_use(dict) 归一为 ToolCallBlock(JSON str)

真模型 reply_stream E2E 属 W1.2（模型适配层），W0 spike 已实证原生链路可跑
（analysis/scripts/b5b_w0_spike_as2_agent.py 6/6 全绿）。
"""
from __future__ import annotations

import json

import pytest

from agentscope.agent import Agent
from agentscope.message import Msg, TextBlock, ToolCallBlock, ToolResultBlock
from agentscope.state import AgentState
from agentscope.tool import Toolkit

from coapis.agents.native_agent import (
    CoApisAgentNative,
    attach_formatter,
    normalize_tool_blocks,
)


class _FakeFormatter:
    """伪装 formatter：原生 Agent 读 model.formatter，只需可挂载。"""

    async def format(self, messages, **kwargs):  # pragma: no cover - 占位
        return messages


class _FakeModel:
    """伪装聊天模型：构造期只被存引用，不被调用。"""

    def __init__(self):
        self.model = "fake/model"

    async def __call__(self, messages=None, tools=None, tool_choice=None,
                       **kwargs):  # pragma: no cover - W1.1 不触发
        raise AssertionError("W1.1 骨架测试不应调用模型")


# ── 1. 构造 + 契约装配 ────────────────────────────────────────────────

def test_骨架构造_继承原生Agent():
    agent = CoApisAgentNative(name="测试", system_prompt="你是测试助手")
    assert isinstance(agent, Agent)
    assert agent.name == "测试"
    assert agent._system_prompt == "你是测试助手"


def test_骨架_formatter挂到model包装链():
    model = _FakeModel()
    formatter = _FakeFormatter()
    agent = CoApisAgentNative(model=model, formatter=formatter)
    # 原生契约：Agent 读 model.formatter（_agent.py L2089）
    assert agent.model.formatter is formatter


def test_骨架_max_iters进react_config():
    agent = CoApisAgentNative(max_iters=7)
    assert agent.react_config.max_iters == 7
    # 不再是 v1 的实例属性
    assert not hasattr(agent, "max_iters") or agent.max_iters != 7


def test_骨架_默认toolkit与state():
    agent = CoApisAgentNative()
    assert isinstance(agent.toolkit, Toolkit)
    assert isinstance(agent.state, AgentState)
    assert agent.state.context == []


def test_骨架_注入state与middlewares():
    state = AgentState(session_id="sess-1")
    agent = CoApisAgentNative(state=state, middlewares=[])
    assert agent.state is state
    assert agent.state.session_id == "sess-1"


# ── 2. attach_formatter 链式挂载 ──────────────────────────────────────

def test_attach_formatter_沿inner链每层都挂():
    inner = _FakeModel()
    mid = type("Mid", (), {})()
    mid._inner = inner
    outer = type("Outer", (), {})()
    outer._inner = mid
    formatter = _FakeFormatter()
    attach_formatter(outer, formatter)
    assert outer.formatter is formatter
    assert mid.formatter is formatter
    assert inner.formatter is formatter


def test_attach_formatter_None安全():
    attach_formatter(None, _FakeFormatter())  # 不抛即可


# ── 3. normalize_tool_blocks 块归一 ───────────────────────────────────

def test_normalize_tool_use_dict转ToolCallBlock_json():
    tool_use = type("ToolUseBlock", (), {
        "type": "tool_use",
        "id": "call_1",
        "name": "calc",
        "input": {"a": 1},
    })()
    out = normalize_tool_blocks([tool_use])
    assert len(out) == 1
    block = out[0]
    assert isinstance(block, ToolCallBlock)
    assert block.type == "tool_call"
    assert block.id == "call_1"
    assert block.name == "calc"
    # 2.x 契约：input 是 JSON 字符串
    assert isinstance(block.input, str)
    assert json.loads(block.input) == {"a": 1}


def test_normalize_tool_use_str_input原样保留():
    tool_use = type("ToolUseBlock", (), {
        "type": "tool_use",
        "id": "call_2",
        "name": "calc",
        "input": '{"a": 1}',
    })()
    out = normalize_tool_blocks([tool_use])
    assert out[0].input == '{"a": 1}'


def test_normalize_非tool_use块透传():
    text = TextBlock(type="text", text="你好")
    result = ToolResultBlock(type="tool_result", id="r1",
                             name="calc", output="42")
    out = normalize_tool_blocks([text, result])
    assert out[0] is text
    assert out[1] is result


def test_normalize_空输入安全():
    assert normalize_tool_blocks([]) == []
    assert normalize_tool_blocks(None) is None