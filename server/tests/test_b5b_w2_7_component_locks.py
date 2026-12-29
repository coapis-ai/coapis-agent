# -*- coding: utf-8 -*-
"""W2.7 第二批：native 轨关键组件的回归测试锁。

把此前只有 E2E 探针保护、没有单测的代码锁住（2026-12-22 全面核查
点名的三处 + 事件泵）：

- ``CoApisPermissionBridgeMiddleware``：ASK→ALLOW 中和、其余行为原样
  （W2.3 P1 修复的回归锁——曾致写类工具 100% 卡死）；
- ``compat_messages`` / ``needs_compat_conversion``：消息形态尺子的
  判定与转换（CompatBlock 400 事故的防线）；
- ``_sanitize_tool_messages``：2.x 同消息配对布局不得误删（W2.3 P1
  修复的回归锁——曾致 156 次死循环）；
- ``V1QueueEventPump``：v1 快照契约的关键事件形态（轻量断言）。
"""

from __future__ import annotations

import pytest

from coapis.compat import Msg as CompatMsg
from coapis.compat.msg import compat_messages, needs_compat_conversion


# ── 权限桥 ──────────────────────────────────────────────────────
from agentscope.permission import PermissionBehavior, PermissionDecision

from coapis.agents.native_agent import CoApisPermissionBridgeMiddleware


class _FakeToolCall:
    name = "write_file"


class _StubHandler:
    """按给定 decision 原样返回的 next_handler。"""

    def __init__(self, decision):
        self._decision = decision

    async def __call__(self, **kwargs):
        return self._decision


def _make_decision(behavior: PermissionBehavior) -> PermissionDecision:
    return PermissionDecision(behavior=behavior, message="")


async def _check(behavior: PermissionBehavior):
    mw = CoApisPermissionBridgeMiddleware()
    handler = _StubHandler(_make_decision(behavior))
    return await mw.on_check_permission(
        None, {"tool_call": _FakeToolCall()}, handler,
    )


class TestPermissionBridge:
    def test_ask_neutralized_to_allow(self):
        """核心回归：ASK 必须被转 ALLOW（v1 无权限引擎，工具直接执行）。"""
        import asyncio

        decision = asyncio.run(_check(PermissionBehavior.ASK))
        assert decision.behavior == PermissionBehavior.ALLOW
        assert decision.decision_reason == "coapis_native_permission_bridge"
        assert "write_file" in decision.message

    @pytest.mark.parametrize(
        "behavior",
        [
            PermissionBehavior.ALLOW,
            PermissionBehavior.DENY,
            PermissionBehavior.PASSTHROUGH,
        ],
    )
    def test_other_behaviors_passthrough(self, behavior):
        """显式 ALLOW/DENY/PASSTHROUGH 语义不动（显式规则优先）。"""
        import asyncio

        decision = asyncio.run(_check(behavior))
        assert decision.behavior == behavior


# ── 消息尺子 ────────────────────────────────────────────────────
def _native_msg(blocks=None, role="user"):
    from agentscope.message import Msg as NativeMsg, TextBlock

    return NativeMsg(
        name=role,
        role=role,
        content=(
            blocks if blocks is not None
            else [TextBlock(text="你好")]
        ),
    )


class TestCompatMessages:
    def test_none_passthrough(self):
        assert compat_messages(None) is None

    def test_single_native_msg_converted(self):
        out = compat_messages(_native_msg())
        # 契约（实测 2026-12-22）：块归一为 v1 dict 形态；消息类保持
        # duck-typing 兼容（to_compat_msg 可返回原生 Msg——compat 尺子
        # 消费方按 .content/.role/.name 读，不 isinstance）。
        assert isinstance(out.content, list)
        assert isinstance(out.content[0], dict)
        assert out.content[0]["type"] == "text"
        assert out.role == "user"

    def test_list_converted_keeps_length(self):
        msgs = [_native_msg(), _native_msg(role="assistant")]
        out = compat_messages(msgs)
        assert isinstance(out, list)
        assert len(out) == 2
        for m in out:
            assert isinstance(m.content, list)
            assert all(isinstance(b, dict) for b in m.content)

    def test_v1_msg_idempotent(self):
        v1 = CompatMsg(name="user", role="user", content="你好")
        out = compat_messages([v1])
        assert out[0].content == "你好"

    def test_needs_conversion_native_vs_v1(self):
        # 原生 TextBlock 对象 → 需要转换
        assert needs_compat_conversion(_native_msg().content) is True
        # v1 dict 块 → 不需要
        v1 = CompatMsg(name="user", role="user", content=[
            {"type": "text", "text": "x"},
        ])
        assert needs_compat_conversion(v1.content) is False
        # 纯字符串 → 不需要
        plain = CompatMsg(name="user", role="user", content="x")
        assert needs_compat_conversion(plain.content) is False


# ── 工具消息消毒 ────────────────────────────────────────────────
from coapis.agents.utils.tool_message_utils import _sanitize_tool_messages


def _tool_msg(role, blocks):
    return CompatMsg(name=role, role=role, content=blocks)


def _use(uid, name="search"):
    return {"type": "tool_use", "id": uid, "name": name, "input": {}}


def _result(uid, text="结果"):
    return {"type": "tool_result", "id": uid, "output": [
        {"type": "text", "text": text},
    ]}


class TestSanitizeToolMessages:
    def test_same_message_pairing_not_removed(self):
        """W2.3 P1 回归锁：2.x 把 tool_result 与 tool_call 放同一条
        assistant 消息——旧序会误判孤儿 result 并删光整轮。"""
        msgs = [
            _tool_msg("user", [{"type": "text", "text": "查一下"}]),
            _tool_msg("assistant", [_use("u1"), _result("u1")]),
        ]
        out = _sanitize_tool_messages(msgs)
        assert len(out) == 2
        blocks = out[1].content
        types = [b.get("type") for b in blocks if isinstance(b, dict)]
        assert "tool_use" in types and "tool_result" in types

    def test_v1_split_message_pairing_ok(self):
        """v1 分消息布局：use 在 assistant、result 在 user，不得动。"""
        msgs = [
            _tool_msg("assistant", [_use("u2")]),
            _tool_msg("user", [_result("u2")]),
        ]
        out = _sanitize_tool_messages(msgs)
        assert len(out) == 2

    def test_orphan_result_removed(self):
        """孤儿 result（无对应 use）→ 触发修复路径。"""
        msgs = [
            _tool_msg("user", [{"type": "text", "text": "q"}]),
            _tool_msg("user", [_result("ghost")]),
        ]
        out = _sanitize_tool_messages(msgs)
        # 修复后不得再含孤儿 result
        for m in out:
            if isinstance(m.content, list):
                for b in m.content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        assert b.get("id") == "ghost" is False

    def test_clean_history_unchanged(self):
        msgs = [
            _tool_msg("user", [{"type": "text", "text": "你好"}]),
            _tool_msg("assistant", [{"type": "text", "text": "你好！"}]),
        ]
        out = _sanitize_tool_messages(msgs)
        assert out == msgs  # 无需修复 → 原样返回


# ── 事件泵（轻量）──────────────────────────────────────────────
class TestEventPumpContract:
    def test_pump_class_exists_and_importable(self):
        from coapis.agents.native_stream_pump import V1QueueEventPump

        assert V1QueueEventPump is not None

    def test_pump_constructor_contract(self):
        """构造契约：agent_name + queue（v1 print 快照语义的入队目标）。"""
        import inspect

        from coapis.agents.native_stream_pump import V1QueueEventPump

        params = inspect.signature(V1QueueEventPump.__init__).parameters
        for name in ("agent_name", "queue"):
            assert name in params, f"V1QueueEventPump 缺构造参数 {name}"
        assert hasattr(V1QueueEventPump, "run"), "泵缺 run 入口"