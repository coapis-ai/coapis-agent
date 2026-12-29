# -*- coding: utf-8 -*-
"""B3：决策中枢 native 对位 DecisionHubMiddleware（红测试）.

承接 v1 三件（react_agent.py，锚点用前 grep 现取）：
1. ``_hub_fire_tool_gate`` → on_acting：发射即忘，判定逻辑全在
   decision.hub_tool_gate（零复制），本件只管发射与 reroute 回调；
2. ``_hub_turn_clock_hook`` → on_reply：轮次 +1，坏数据当 1 重起；
3. ``_note_turn_tool_call`` → on_acting：本轮工具记账（前 8 个）。

预取编排基座（spawn/await/cancel）同步验收：spawn 后 await 不阻塞主流、
预判失败原路补判（决策模型依赖铁律消费侧）。

**每闸一条反证**（决策模型依赖铁律）：hub 关闭/配置异常/身份缺失时，
工具执行链原样通过，绝不因决策中枢挂掉。
"""
import asyncio
from types import SimpleNamespace

import pytest

from agentscope.message import HintBlock
from agentscope.message._block import ToolCallBlock
from agentscope.state import AgentState

from coapis.agents import decision_hub_middleware as dhm
from coapis.agents.decision_hub_middleware import DecisionHubMiddleware


# ── 假件 ────────────────────────────────────────────────────────────

class FakeAgent:
    def __init__(self, with_context=True):
        self.name = "test-agent"
        self.state = AgentState()
        self._request_context = (
            {
                "session_id": "s1", "chat_id": "c1",
                "user_id": "u1", "agent_id": "a1", "username": "bee",
            }
            if with_context
            else {}
        )
        self._hub_goal = "帮我查资料"


def tool_call(name="execute_shell_command", input_str="{}"):
    return ToolCallBlock(id="tc1", name=name, input=input_str)


@pytest.fixture
def gate_env(monkeypatch):
    """接管 hub 配置与 fire_tool_gate：默认 enabled + 记录发射."""
    fired = []

    class Hub:
        enabled = True

    monkeypatch.setattr(
        "coapis.decision.config.get_hub_config", lambda: Hub(),
    )
    monkeypatch.setattr(
        "coapis.decision.hub_tool_gate.should_gate",
        lambda hub, tool_name: True,
    )

    def fake_fire(**kwargs):
        fired.append(kwargs)
        return None

    monkeypatch.setattr(
        "coapis.decision.hub_tool_gate.fire_tool_gate", fake_fire,
    )
    return fired


# ── on_acting：工具闸发射 ───────────────────────────────────────────

async def _act(mw, agent, tc):
    async def next_handler():
        yield "tool-result"
    return [item async for item in mw.on_acting(agent, {"tool_call": tc},
                                                next_handler)]


@pytest.mark.asyncio
async def test_fire_passes_through_when_hub_disabled(gate_env, monkeypatch):
    """反证铁律：hub 关闭 → 不发射，工具执行链原样通过."""
    class Hub:
        enabled = False

    monkeypatch.setattr("coapis.decision.config.get_hub_config", lambda: Hub())
    monkeypatch.setattr(
        "coapis.decision.hub_tool_gate.should_gate",
        lambda hub, tool_name: False,
    )
    mw = DecisionHubMiddleware()
    agent = FakeAgent()
    out = await _act(mw, agent, tool_call())
    assert out == ["tool-result"]
    assert gate_env == []


@pytest.mark.asyncio
async def test_fire_swallows_config_error(gate_env, monkeypatch):
    """反证铁律：hub 配置读取抛异常 → 静默放行，工具照跑."""
    def boom():
        raise RuntimeError("hub config down")

    monkeypatch.setattr("coapis.decision.config.get_hub_config", boom)
    mw = DecisionHubMiddleware()
    out = await _act(mw, FakeAgent(), tool_call())
    assert out == ["tool-result"]
    assert gate_env == []


@pytest.mark.asyncio
async def test_fire_passes_expected_arguments(gate_env):
    """发射参数对拍 v1：goal/tool_name/digest/recent/scope 全带上."""
    mw = DecisionHubMiddleware()
    agent = FakeAgent()
    await _act(mw, agent, tool_call(name="web_search", input_str='{"q":"x"}'))
    assert len(gate_env) == 1
    call = gate_env[0]
    assert call["tool_name"] == "web_search"
    assert call["goal"] == "帮我查资料"
    assert call["scope"]["user_id"] == "u1"
    assert call["recent"] == []  # 首次发射时本轮流水为空
    assert isinstance(call["digest"], str) and call["digest"]


@pytest.mark.asyncio
async def test_fire_skipped_without_user_id(gate_env):
    """反证：身份取不到（无 user_id）→ 整段跳过（v1 同款闸门）."""
    mw = DecisionHubMiddleware()
    agent = FakeAgent(with_context=False)
    out = await _act(mw, agent, tool_call())
    assert out == ["tool-result"]
    assert gate_env == []


@pytest.mark.asyncio
async def test_gate_cap_per_turn(gate_env):
    """一轮最多过闸 12 次（v1 _HUB_TOOL_GATE_CAP 对拍）."""
    mw = DecisionHubMiddleware()
    agent = FakeAgent()
    for _ in range(14):
        await _act(mw, agent, tool_call())
    assert len(gate_env) == dhm._HUB_TOOL_GATE_CAP


def _hint_blocks(agent):
    return [b for m in agent.state.context for b in m.content
            if isinstance(b, HintBlock)]


@pytest.mark.asyncio
async def test_reroute_verdict_injects_hint_block(gate_env):
    """reroute 回调 → HintBlock 进上下文；非 reroute 不注入."""
    mw = DecisionHubMiddleware()
    agent = FakeAgent()
    mw._on_tool_gate_hint(
        {"verdict": "reroute", "why": "绕远了", "tool": "web_search"}, agent,
    )
    blocks = _hint_blocks(agent)
    assert len(blocks) == 1
    assert blocks[0].source == "hub_tool_gate"
    assert "web_search" in blocks[0].hint
    # 非 reroute → 不注入
    mw._on_tool_gate_hint({"verdict": "continue"}, agent)
    assert len(_hint_blocks(agent)) == 1


@pytest.mark.asyncio
async def test_hint_injection_failure_is_swallowed():
    """注入通道坏了也不许炸回调侧（网关后台任务）."""
    mw = DecisionHubMiddleware()
    agent = FakeAgent()

    class BrokenState:
        def append_context(self, name, blocks):
            raise RuntimeError("state down")

    agent.state = BrokenState()
    mw._on_tool_gate_hint(
        {"verdict": "reroute", "why": "x", "tool": "y"}, agent,
    )  # 不抛即过


# ── on_reply：轮次时钟 + 开轮复位 ───────────────────────────────────

async def test_turn_clock_and_reset():
    mw = DecisionHubMiddleware()
    agent = FakeAgent()
    agent._turn_seq = 5
    agent._hub_tool_calls = [("stale", "x")]

    async def next_handler():
        yield "ok"

    out = [item async for item in mw.on_reply(agent, {}, next_handler)]
    assert out == ["ok"]
    assert agent._turn_seq == 6
    assert agent._hub_tool_calls == []


async def test_turn_clock_recovers_from_bad_data():
    """坏数据（非数字）当新账重起，绝不抛（v1 对拍铁律）."""
    mw = DecisionHubMiddleware()
    agent = FakeAgent()
    agent._turn_seq = "不是数字"

    async def next_handler():
        yield "ok"

    async for _ in mw.on_reply(agent, {}, next_handler):
        pass
    assert agent._turn_seq == 1


# ── on_acting：本轮工具记账 ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_turn_tool_calls_capped_at_8():
    mw = DecisionHubMiddleware()
    agent = FakeAgent()
    for i in range(10):
        await _act(mw, agent, tool_call(name=f"tool_{i}"))
    assert len(agent._turn_tool_calls) == 8
    assert agent._turn_tool_calls[0] == "tool_0"


# ── 预取编排基座 ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_spawn_then_await_does_not_block_main_flow():
    """时序测试：spawn 后主流先跑，await 时预判早已在手（近零等待）."""
    agent = FakeAgent()

    async def slow_judge():
        await asyncio.sleep(0.05)
        return "verdict"

    task = dhm.spawn_prefetch(agent, "k1", slow_judge())
    assert task is not None
    await asyncio.sleep(0.08)  # 主流干别的活
    result = await dhm.await_prefetch(agent, "k1", fallback=_never)
    assert result == "verdict"
    assert agent._prefetch_wait_ms["k1"] < 20  # 已跑完 → 几乎零前摇


async def _never():
    raise AssertionError("fallback 不应被调用（预判在手）")


@pytest.mark.asyncio
async def test_await_falls_back_when_prefetch_failed():
    """反证铁律消费侧：预判自身出问题 → 原路补判，绝不少判一次."""
    agent = FakeAgent()

    async def bad_judge():
        raise RuntimeError("judge down")

    dhm.spawn_prefetch(agent, "k2", bad_judge())
    await asyncio.sleep(0.02)

    async def fallback():
        return "补判结果"

    result = await dhm.await_prefetch(agent, "k2", fallback=fallback)
    assert result == "补判结果"


@pytest.mark.asyncio
async def test_await_without_prefetch_uses_fallback():
    """没有预判 → 直接补判（功能不因预判缺失而少判）."""
    agent = FakeAgent()

    async def fallback():
        return "同步判"

    assert await dhm.await_prefetch(agent, "missing", fallback=fallback) == "同步判"


@pytest.mark.asyncio
async def test_cancel_prefetch():
    agent = FakeAgent()

    async def forever():
        await asyncio.sleep(10)

    task = dhm.spawn_prefetch(agent, "k3", forever())
    dhm.cancel_prefetch(agent, "k3", "关键词层已命中")
    await asyncio.sleep(0.01)
    assert task.cancelled()
    assert "k3" not in agent._prefetch_tasks