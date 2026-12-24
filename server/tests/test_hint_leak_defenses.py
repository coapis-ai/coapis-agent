"""内部提示泄漏三重防御回归测试（2026-12-24 JSON 泄漏断根）。

防御点：
1. 泵出口（_assistant_snapshot）：hint JSON / <system-reminder> 文本块不进前端流；
2. 落盘（_NativeMemoryBridge.state_dict）：stringified hint 文本孪生不落盘
   （阻断 load_state_dict 传染下一轮），真 HintBlock 保留；
3. 写侧取证探针可安装（pydantic object.__setattr__ 路径）。
"""
from __future__ import annotations

import json

import pytest


HINT_JSON_TEXT = json.dumps(
    {
        "type": "hint",
        "hint": "<system-reminder>Current time: ...</system-reminder>",
        "id": "abc123",
        "source": '{"label": "System", "sublabel": "Runtime State"}',
    },
    ensure_ascii=False,
)


# ── 1. 泵出口过滤 ──────────────────────────────────────────────

def test_pump_snapshot_filters_internal_hint_text():
    from agentscope.message._block import TextBlock
    from coapis.agents.native_stream_pump import V1QueueEventPump

    pump = V1QueueEventPump.__new__(V1QueueEventPump)
    pump._name = "Friday"
    acc = {
        "blocks": [TextBlock(text=HINT_JSON_TEXT), TextBlock(text="正常回复")],
        "id": "m1",
    }
    msg = pump._assistant_snapshot(acc, last=True)
    texts = [b.text for b in msg.content]
    assert texts == ["正常回复"], f"hint 文本未被过滤: {texts}"


def test_pump_snapshot_filters_system_reminder_text():
    from agentscope.message._block import TextBlock
    from coapis.agents.native_stream_pump import V1QueueEventPump

    pump = V1QueueEventPump.__new__(V1QueueEventPump)
    pump._name = "Friday"
    acc = {
        "blocks": [TextBlock(text="前文 <system-reminder>Current time</system-reminder> 后文")],
        "id": "m2",
    }
    msg = pump._assistant_snapshot(acc, last=True)
    # 内容过滤模式与 kb_hint_guard 一致：宁严勿漏，含 marker 即滤
    assert all("system-reminder" not in b.text for b in msg.content)


# ── 2. 落盘 scrub ──────────────────────────────────────────────

def _make_bridge_with_state(context_msgs):
    from coapis.agents.native_runner_compat import _NativeMemoryBridge

    class _St:
        pass

    st = _St()
    st.context = context_msgs
    st.cur_iter = 3

    class _Agent:
        state = st

    bridge = _NativeMemoryBridge.__new__(_NativeMemoryBridge)
    bridge._agent = _Agent()
    return bridge


def test_state_dict_scrubs_twin_keeps_real_hint():
    from agentscope.message._block import HintBlock, TextBlock, ToolResultBlock

    class _M:
        role = "assistant"
        id = "msg-1"
        content = [
            HintBlock(hint="<system-reminder>x</system-reminder>", source="s"),
            TextBlock(text="模型正文"),
            {"type": "text", "text": HINT_JSON_TEXT, "id": "twin-1"},
        ]

    bridge = _make_bridge_with_state([_M()])
    # _view 走 to_compat_msg；直接喂 native Msg 形态给 state_dict 路径的核心
    d = {"id": "msg-1", "role": "assistant", "content": [
        {"type": "hint", "hint": "x", "id": "h1"},
        {"type": "text", "text": "模型正文", "id": "t0"},
        {"type": "text", "text": HINT_JSON_TEXT, "id": "twin-1"},
    ]}
    out = bridge._scrub_internal_hint_twins(d)
    types = [b["type"] for b in out["content"]]
    assert types == ["hint", "text"], f"scrub 形态错误: {types}"
    assert "模型正文" == out["content"][1]["text"]


def test_state_dict_no_op_when_clean():
    bridge = _make_bridge_with_state([])
    d = {"id": "m", "content": [{"type": "text", "text": "干净"}]}
    out = bridge._scrub_internal_hint_twins(d)
    assert out is d and len(out["content"]) == 1


# ── 3. 写侧取证探针 ────────────────────────────────────────────

def test_twin_write_trace_installable_on_pydantic_state():
    from coapis.compat.msg import uninstall_native_block_ruler
    uninstall_native_block_ruler()
    from agentscope.state._state import AgentState
    from coapis.agents.native_agent import CoApisAgentNative

    state = AgentState()
    agent = CoApisAgentNative.__new__(CoApisAgentNative)
    agent.state = state
    agent._install_twin_write_trace()

    assert getattr(state, "_coapis_twin_traced", False) is True
    # wrapped 后正常调用仍工作（返回原语义）
    state.append_context("Friday", [])
    # 双装防重入
    agent._install_twin_write_trace()
    assert getattr(state, "_coapis_twin_traced", False) is True