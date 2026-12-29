# -*- coding: utf-8 -*-
"""LoopGateChain native 组装 + 失败签名闸 / 每轮预算接线测试。

2026-12-26 审计补迁的对位测试：compat 轨的链装配长在 ToolGuardMixin
里，native agent 不继承该 mixin，``agent._loop_gate_chain`` 此前永远为
None——loop_guard_middleware 的停止句观察 / 回合复位代码空转，失败签名
闸（fail_streak）与每轮预算（round_budget）在 native 轨没有接线。

既有 test_b5b_b2b_loop_guard.py 用 FakeChain 自喂，测不到"链从未组装"
（单测盲区）；本文件的 FakeAgent **不带链**，验证运行时真组装。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from agentscope.formatter import OpenAIChatFormatter  # noqa: F401  (导入即证依赖在场)
from agentscope.message import HintBlock, Msg, TextBlock, ToolCallBlock
from agentscope.state import AgentState
from agentscope.tool import ToolResponse

from coapis.agents import native_loop_detection as _nld
from coapis.agents.loop_gates import LoopGateChain
from coapis.agents.loop_guard_middleware import LoopGuardMiddleware


# ── 假件（刻意不预挂链——链必须由被测代码组装） ─────────────────────

class FakeAgent:
    def __init__(self, with_plan=False):
        self.name = "test-agent"
        self.state = AgentState()
        self._request_context = {
            "session_id": "s1", "chat_id": "c1",
            "user_id": "u1", "agent_id": "a1",
        }
        self.plan_notebook = None if not with_plan else SimpleNamespace()


def hint_blocks(agent):
    return [b for m in agent.state.context for b in m.content
            if isinstance(b, HintBlock)]


def fail_response(text="bash: foo: command not found"):
    """稳定命中 missing_dep 签名的工具结果。"""
    return ToolResponse(content=[TextBlock(type="text", text=text)],
                        state="error")


def ok_response(text="一切正常"):
    return ToolResponse(content=[TextBlock(type="text", text=text)],
                        state="success")


# ── ensure_loop_chain ────────────────────────────────────────────────

def test_ensure_loop_chain_attaches_real_chain():
    agent = FakeAgent()
    chain = _nld.ensure_loop_chain(agent)
    assert isinstance(chain, LoopGateChain)
    assert agent._loop_gate_chain is chain
    # 幂等：再取一次是同一实例（per-session 单例语义）
    assert _nld.ensure_loop_chain(agent) is chain


def test_ensure_loop_chain_identity_from_request_context():
    agent = FakeAgent()
    chain = _nld.ensure_loop_chain(agent)
    assert chain.session_id == "s1"
    assert chain.chat_id == "c1"
    assert chain.user_id == "u1"
    assert chain.agent_id == "a1"


def test_ensure_loop_chain_survives_broken_state(monkeypatch):
    """链组装内部故障 → 返回 None，不抛（增强项不炸主链）。"""
    agent = FakeAgent()

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(LoopGateChain, "__init__", boom)
    assert _nld.ensure_loop_chain(agent) is None
    assert getattr(agent, "_loop_gate_chain", None) is None


# ── observe_tool_failure：失败签名闸 ────────────────────────────────

def test_observe_tool_failure_injects_hint_on_streak():
    """同签名连败达 fail_streak（默认 2）→ 诊断提示进上下文；首败不提示。"""
    agent = FakeAgent()
    _nld.observe_tool_failure(agent, "execute_shell_command",
                              "bash: foo: command not found")
    assert hint_blocks(agent) == []  # 第 1 次：未达阈值
    _nld.observe_tool_failure(agent, "execute_shell_command",
                              "bash: foo: command not found")
    hints = hint_blocks(agent)
    assert len(hints) == 1  # 第 2 次：达阈值，恰好一条
    # hint_text 用签名的中文 label（missing_dep → 「依赖或命令缺失」）
    assert "依赖或命令缺失" in hints[0].hint


def test_observe_tool_failure_success_resets_streak():
    """失败→成功→失败：换成功归零，不凑满连击，不提示。"""
    agent = FakeAgent()
    _nld.observe_tool_failure(agent, "execute_shell_command",
                              "bash: foo: command not found")
    _nld.observe_tool_failure(agent, "execute_shell_command", "一切正常")
    _nld.observe_tool_failure(agent, "execute_shell_command",
                              "bash: foo: command not found")
    assert hint_blocks(agent) == []


def test_observe_tool_failure_empty_tool_name_noop():
    agent = FakeAgent()
    _nld.observe_tool_failure(agent, "", "command not found")
    assert hint_blocks(agent) == []
    assert getattr(agent, "_loop_gate_chain", None) is None  # 连链都不装


# ── check_round_budget：每轮调用预算 ────────────────────────────────

def test_round_budget_default_counts_only(monkeypatch):
    """默认预算 0：只计数不拦。"""
    monkeypatch.delenv("COAPIS_LOOP_GATE_ROUND_BUDGET", raising=False)
    agent = FakeAgent()
    for _ in range(5):
        assert _nld.check_round_budget(agent, "read_file") is False


def test_round_budget_blocks_when_exhausted(monkeypatch):
    """预算 2：计数 >= 预算即拦（compat ``gate_round_budget`` 口径）。"""
    monkeypatch.setenv("COAPIS_LOOP_GATE_ROUND_BUDGET", "2")
    agent = FakeAgent()
    assert _nld.check_round_budget(agent, "read_file") is False  # 1 < 2
    assert _nld.check_round_budget(agent, "read_file") is True   # 2 >= 2


# ── LoopGuardMiddleware.on_reply：链真组装（治空转） ───────────────

@pytest.mark.asyncio
async def test_on_reply_assembles_real_chain():
    """on_reply 后 agent._loop_gate_chain 是真链（不是 None、不是假件）。"""
    agent = FakeAgent()
    mw = LoopGuardMiddleware()

    async def next_handler(**kwargs):
        yield Msg(name="assistant",
                  content=[TextBlock(type="text", text="好")],
                  role="assistant")

    async for _ in mw.on_reply(agent, {}, next_handler):
        pass
    assert isinstance(agent._loop_gate_chain, LoopGateChain)
    assert agent._loop_gate_chain.session_id == "s1"


# ── acting_middleware._postprocess：失败闸接线 ─────────────────────

@pytest.mark.asyncio
async def test_acting_postprocess_wires_failure_gate():
    """_postprocess 两次失败结果 → 失败签名闸提示进上下文（接线自证）。"""
    from coapis.agents.acting_middleware import CoApisActingMiddleware

    agent = FakeAgent()
    mw = CoApisActingMiddleware()
    for _ in range(2):
        mw._postprocess(agent, "execute_shell_command", {},
                        fail_response(), None)
    hints = hint_blocks(agent)
    assert len(hints) == 1
    assert agent._loop_gate_chain is not None  # 链由失败闸路径顺带组装