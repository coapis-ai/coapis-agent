# -*- coding: utf-8 -*-
"""原生轨循环闸迁移回归测试：ToolCallGuard + ReasoningLoopDetector 接线.

迁移来源（compat 轨）：
- ``tool_guard_mixin._acting``：``check_and_dedup`` 前置短路 + ``record`` /
  ``observe_result`` 后置记账 → 现由 ``CoApisActingMiddleware`` 4.5 闸与
  ``_postprocess`` 承载。
- ``react_agent.py`` Reasoning loop detection 段：``check_and_detect`` →
  hint / force_exit（剥 tool_use + tool_choice=none）→ 现由
  ``LoopGuardMiddleware.on_reasoning`` + ``native_loop_detection`` 承载。

验收口径：循环保护卡片 5 个旋钮在 native 轨真实生效——
``exact_dedup`` / ``empty_streak`` / ``session_warn``（ToolCallGuard）与
``cycle_hint`` / ``cycle_exit``（ReasoningLoopDetector，经 check_and_detect
消费 stagnation/cycle 全部阈值）。

闸序契约（镜像 v1）：ToolCallGuard 位于循环保护闸**之前**——被 guard
短路的调用不消耗循环闸计数。
"""
from __future__ import annotations

import json

import pytest

from agentscope.message import (
    HintBlock,
    Msg,
    TextBlock,
    ToolCallBlock,
)
from agentscope.tool import ToolResponse
from agentscope.state import AgentState

from coapis.agents import native_loop_detection as nld
from coapis.agents.acting_middleware import CoApisActingMiddleware
from coapis.agents.loop_guard_middleware import LoopGuardMiddleware
from coapis.agents.utils.tool_call_guard import ReasoningLoopDetector


# ---------------------------------------------------------------- 替身

class FakeRunning:
    def __init__(self):
        self.loop_protection_threshold = None
        self.auto_continue_on_text_only = False


class FakeAgentConfig:
    id = "agent-loopmig"
    language = "zh"
    modes = []
    skills = []
    features = []

    def __init__(self):
        self.running = FakeRunning()


class FakeAgent:
    """只提供中间件/判定模块会读到的属性."""

    def __init__(self):
        self.name = "test-agent"
        self.state = AgentState()
        self._agent_config = FakeAgentConfig()
        self._request_context = {"username": "u", "agent_id": "a"}
        self.plan_notebook = None
        self._policy_engine = None
        self.toolkit = None


def make_tool_call(name="probe_tool", params=None, tc_id="tc1"):
    if params is None:
        params = {"q": "x"}
    return ToolCallBlock(
        id=tc_id, name=name,
        input=json.dumps(params, ensure_ascii=False),
    )


def ok_response(text="result-ok"):
    return ToolResponse(content=[TextBlock(type="text", text=text)],
                        state="success")


def text_msg_with_tool(text="在想了想……", tool="probe_tool"):
    return Msg(
        name="assistant",
        content=[
            TextBlock(type="text", text=text),
            ToolCallBlock(id="tc9", name=tool, input="{}"),
        ],
        role="assistant",
    )


def hint_texts(agent):
    return [b.hint for m in agent.state.context for b in m.content
            if isinstance(b, HintBlock)]


def _has_tool_call(msg):
    """双判据：原生 ToolCallBlock + compat 尺子归一后的 CompatBlock
    （dict，tool_call 的 type 被归一为 tool_use）。运行期两种形态都出现。"""
    for b in msg.content:
        if isinstance(b, ToolCallBlock):
            return True
        if isinstance(b, dict) and str(b.get("type", "")) in (
            "tool_call", "tool_use",
        ):
            return True
    return False


@pytest.fixture
def usage_recorder(monkeypatch):
    from coapis.agents import acting_middleware as am
    calls = []
    monkeypatch.setattr(am, "record_tool_call", lambda **kw: calls.append(kw))
    return calls


async def drain(agen):
    return [item async for item in agen]


# ---------------------------------------------------------------- acting 侧

async def _call_acting(mw, agent, tc, result_text="result-ok"):
    """跑一次 on_acting，返回 (产出列表, next_handler 实际执行次数)."""
    called = {"n": 0}

    async def next_handler(tool_call=None):
        called["n"] += 1
        yield ok_response(result_text)

    out = await drain(mw.on_acting(agent=agent,
                                   input_kwargs={"tool_call": tc},
                                   next_handler=next_handler))
    return out, called["n"]


async def test_exact_dedup_blocks_third_identical_call(usage_recorder):
    """默认 exact_dedup=2：第 3 次同参调用被 [策略提示] 短路，不执行."""
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    tc = make_tool_call()

    out1, n1 = await _call_acting(mw, agent, tc)
    out2, n2 = await _call_acting(mw, agent, tc)   # 缓存重命中（不阻断）
    out3, n3 = await _call_acting(mw, agent, tc)   # 应被 [策略提示] 阻断

    assert n1 == 1 and n2 == 0 and n3 == 0  # 仅第一次真实执行
    assert "result-ok" in out2[0].content[0].text          # 第2次给缓存
    assert "[策略提示]" in out3[0].content[0].text          # 第3次阻断
    assert "probe_tool" in out3[0].content[0].text


async def test_exact_dedup_env_threshold_raises(usage_recorder, monkeypatch):
    """COAPIS_LOOP_GATE_DEDUP=4：3 次同参调用不触发策略阻断（阈值联动）."""
    monkeypatch.setenv("COAPIS_LOOP_GATE_DEDUP", "4")
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    tc = make_tool_call()

    await _call_acting(mw, agent, tc)
    await _call_acting(mw, agent, tc)
    out3, _ = await _call_acting(mw, agent, tc)
    assert "[策略提示]" not in out3[0].content[0].text


async def test_empty_result_hard_block(usage_recorder):
    """empty_streak 默认 2：连续空结果后第 3 次被 [策略阻断]."""
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    tc = make_tool_call()

    await _call_acting(mw, agent, tc, result_text="")      # 空 → ce=1
    await _call_acting(mw, agent, tc, result_text="")      # 空 → ce=2
    out3, n3 = await _call_acting(mw, agent, tc, result_text="")

    assert n3 == 0                                          # 未执行
    assert "[策略阻断]" in out3[0].content[0].text


async def test_record_after_passthrough(usage_recorder):
    """放行执行后置记账：guard 计数 + detector 实例建立（session_warn 数据面）."""
    mw = CoApisActingMiddleware()
    agent = FakeAgent()

    await _call_acting(mw, agent, make_tool_call())

    guard = getattr(agent, "_native_tool_call_guard", None)
    assert guard is not None and guard.get_stats().get("probe_tool") == 1
    det = getattr(agent, "_native_reasoning_loop_detector", None)
    assert isinstance(det, ReasoningLoopDetector)


# ---------------------------------------------------------------- reasoning 侧

def _primed_agent(noinfo_hits, monkeypatch, stagnant, force_exit):
    """构造已喂入 noinfo 次空结果结果的 agent + 阈值 env."""
    monkeypatch.setenv("COAPIS_LOOP_GATE_STAGNANT", str(stagnant))
    monkeypatch.setenv("COAPIS_LOOP_GATE_FORCE_EXIT", str(force_exit))
    agent = FakeAgent()
    det = ReasoningLoopDetector()
    agent._native_reasoning_loop_detector = det
    for _ in range(noinfo_hits):
        det.observe_result("probe_tool", {}, "")   # 空结果 = no-progress
    return agent


async def _run_reasoning(agent, msg):
    mw = LoopGuardMiddleware()

    async def next_handler(**kwargs):
        yield msg

    return await drain(mw.on_reasoning(agent, {"tool_choice": None},
                                       next_handler))


async def test_force_exit_strips_tool_calls(monkeypatch):
    """无进展达 force_exit 阈值：tool_call 块被剥 + 四段式汇报 hint."""
    agent = _primed_agent(2, monkeypatch, stagnant=2, force_exit=2)
    msg = text_msg_with_tool()

    out = await _run_reasoning(agent, msg)

    assert out, "on_reasoning 应有产出"
    final = out[-1]
    assert not _has_tool_call(final), \
        "force_exit 后消息不应再含 tool_call 块"
    hints = hint_texts(agent)
    assert any("已完成什么" in h for h in hints), "应注入四段式汇报提示"


async def test_hint_injects_without_strip(monkeypatch):
    """无进展达 hint 阈值（未达 exit）：注入换路提示但不剥 tool_call."""
    agent = _primed_agent(2, monkeypatch, stagnant=2, force_exit=99)
    msg = text_msg_with_tool()

    out = await _run_reasoning(agent, msg)

    final = out[-1]
    assert _has_tool_call(final), "hint 档不应剥 tool_call"
    assert any("换一种方式" in h for h in hint_texts(agent))


async def test_clean_agent_untouched(usage_recorder):
    """正常会话（无停滞）：产出原样、无 hint 注入."""
    agent = FakeAgent()
    msg = text_msg_with_tool()

    out = await _run_reasoning(agent, msg)

    final = out[-1]
    assert _has_tool_call(final)
    assert hint_texts(agent) == []


def test_detection_swallows_bad_agent():
    """agent 缺 state 等属性：判定吞异常、原样返回 msg，绝不炸主链."""
    class Broken:
        pass

    msg = text_msg_with_tool()
    out = nld.run_loop_detection(Broken(), msg)
    assert out is msg


def test_detector_shared_between_middlewares(usage_recorder):
    """acting 喂数与 reasoning 判定共享同一 detector 实例（跨中间件互链）."""
    import asyncio

    agent = FakeAgent()

    async def scenario():
        mw = CoApisActingMiddleware()
        called = {"n": 0}

        async def next_handler(tool_call=None):
            called["n"] += 1
            yield ok_response("")   # 空结果 → no-progress +1

        await drain(mw.on_acting(agent=agent,
                                 input_kwargs={"tool_call": make_tool_call()},
                                 next_handler=next_handler))
        det = agent._native_reasoning_loop_detector
        assert det._consecutive_noinfo == 1  # acting 已喂数

        msg = text_msg_with_tool()
        nld.run_loop_detection(agent, msg)
        assert det._total_iterations == 1    # reasoning 判定用同一实例

    asyncio.run(scenario())