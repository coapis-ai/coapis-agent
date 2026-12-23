# -*- coding: utf-8 -*-
"""B2b：循环三件套迁原生 on_reasoning/on_reply/on_acting 中间件（红测试）.

承接 v1 三件（react_agent.py，2026-12-23 实测锚点）：
1. ``_auto_continue_if_text_only``（2506）→ on_reasoning：text-only 时注入
   HintBlock（原生官方 hint 通道 ``state.append_context``）并**重入**
   ``next_handler``（原生 2.x 实测可重入且可覆盖 kwargs，_agent.py:1694）；
2. ``_observe_loop_stop_phrase``（3363）→ 每轮 reasoning 结束后喂
   ``_loop_gate_chain.observe_stop_phrase``；
3. ``_reset_loop_gates``（3375）→ on_reply 开头复位观察链。

外加收尾两件：
4. trigger tracker ``begin_turn``（v1 react_agent:757）→ on_reply 开轮；
5. 原生 Skill viewer 命中记账 → on_acting（native 轨技能命中的对拍台账，
   trigger_method="native_skill_viewer"）。

重复工具失败检测**不自建**：原生 ``InjectionConfig.tool_retries_limit``
（默认 3，_config.py:289）已在轨，见 test_explicit_injection_config。
"""
import json
from types import SimpleNamespace

import pytest

from agentscope.message import Msg, TextBlock, HintBlock
from agentscope.message._block import ToolCallBlock
from agentscope.state import AgentState

from coapis.agents.loop_guard_middleware import LoopGuardMiddleware


# ── 假件 ────────────────────────────────────────────────────────────

class FakeChain:
    def __init__(self):
        self.flushed = 0
        self.new_rounds = 0
        self.stop_phrases = []
        self.session_id = ""

    def flush(self):
        self.flushed += 1

    def new_round(self):
        self.new_rounds += 1

    def observe_stop_phrase(self, text, tool_name):
        self.stop_phrases.append((text, tool_name))


class FakeRunning:
    def __init__(self, auto_continue=True, language="zh"):
        self.auto_continue_on_text_only = auto_continue
        self.language = language


class FakeAgentConfig:
    def __init__(self, auto_continue=True, language="zh"):
        self.running = FakeRunning(auto_continue, language)
        self.language = language


class FakeTracker:
    def __init__(self):
        self.begins = 0
        self.events = []

    def begin_turn(self):
        self.begins += 1

    def record_trigger_event(self, **kwargs):
        self.events.append(kwargs)
        return "tr-1"


class FakeAgent:
    def __init__(self, auto_continue=True, language="zh", with_chain=True,
                 plan_notebook=None):
        self.name = "test-agent"
        self.state = AgentState()
        self._agent_config = FakeAgentConfig(auto_continue, language)
        self._loop_gate_chain = FakeChain() if with_chain else None
        self._request_context = {
            "session_id": "s1", "chat_id": "c1",
            "user_id": "u1", "agent_id": "a1", "scene_id": "",
            "workspace_id": "w1", "username": "bee",
        }
        self.plan_notebook = plan_notebook
        self.toolkit = SimpleNamespace(
            builtin_skill_viewer=SimpleNamespace(
                tool=SimpleNamespace(name="Skill"),
            ),
        )
        self._current_query = "帮我做事"


def text_msg(text="只做完了计划，还没动手。", name="assistant"):
    return Msg(name=name,
               content=[TextBlock(type="text", text=text)],
               role="assistant" if name == "assistant" else "user")


def tool_msg(tool_name="execute_shell_command"):
    return Msg(name="assistant",
               content=[ToolCallBlock(id="tc1", name=tool_name, input="{}")],
               role="assistant")


def scripted_next_handler(script):
    """按脚本逐次产出 Msg 的 next_handler；记录调用次数。"""
    calls = {"n": 0}

    async def next_handler(**kwargs):
        idx = min(calls["n"], len(script) - 1)
        calls["n"] += 1
        item = script[idx]
        if isinstance(item, Exception):
            raise item
        yield item

    return next_handler, calls


async def drain(gen):
    out = []
    async for item in gen:
        out.append(item)
    return out


def hint_blocks(agent):
    return [b for m in agent.state.context for b in m.content
            if isinstance(b, HintBlock)]


# ── 1. auto-continue：text-only 重入 ───────────────────────────────

@pytest.mark.asyncio
async def test_auto_continue_text_only_reenters_with_hint():
    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    nh, calls = scripted_next_handler([text_msg(), tool_msg()])
    out = await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))

    assert calls["n"] == 2, "text-only 后应重入一次拿到 tool_call"
    hints = hint_blocks(agent)
    assert len(hints) == 1
    assert "previous-assistant-tail" in hints[0].hint
    assert any(isinstance(i, Msg) for i in out)


@pytest.mark.asyncio
async def test_auto_continue_cap_two_extra_passes():
    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    nh, calls = scripted_next_handler([text_msg()])  # 永远 text-only
    await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))
    # 1 次原始 + 2 次额外（v1 _AUTO_CONTINUE_MAX_EXTRA=2 对拍）
    assert calls["n"] == 3
    assert len(hint_blocks(agent)) == 2


@pytest.mark.asyncio
async def test_auto_continue_disabled_by_config():
    mw = LoopGuardMiddleware()
    agent = FakeAgent(auto_continue=False)
    nh, calls = scripted_next_handler([text_msg()])
    await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))
    assert calls["n"] == 1
    assert not hint_blocks(agent)


@pytest.mark.asyncio
async def test_tool_call_msg_no_reenter():
    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    nh, calls = scripted_next_handler([tool_msg()])
    await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))
    assert calls["n"] == 1
    assert not hint_blocks(agent)


@pytest.mark.asyncio
async def test_plan_just_mutated_skips_once():
    mw = LoopGuardMiddleware()
    nb = SimpleNamespace(_plan_just_mutated=True, _plan_recently_finished=False,
                         _plan_tool_gate=False, current_plan=None)
    agent = FakeAgent(plan_notebook=nb)
    nh, calls = scripted_next_handler([text_msg()])
    await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))
    # 计划刚变更：跳过注入（should_skip_auto_continue 消费标志位）
    assert calls["n"] == 1
    assert not hint_blocks(agent)
    assert nb._plan_just_mutated is False


@pytest.mark.asyncio
async def test_reentry_exception_keeps_first_response():
    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    nh, calls = scripted_next_handler([text_msg(), RuntimeError("boom")])
    out = await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))
    # 重入炸了不能炸会话：吞掉、保留首轮响应（v1 except 语义对拍）
    assert calls["n"] == 2
    assert any(isinstance(i, Msg) for i in out)


@pytest.mark.asyncio
async def test_english_hint_for_non_zh():
    mw = LoopGuardMiddleware()
    agent = FakeAgent(language="en")
    nh, _ = scripted_next_handler([text_msg(), tool_msg()])
    await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))
    hints = hint_blocks(agent)
    assert len(hints) == 1
    assert "previous assistant turn had text only" in hints[0].hint


# ── 2. 停止句观察 ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stop_phrase_observed_per_tool_call():
    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    msg = Msg(name="assistant",
              content=[TextBlock(type="text", text="已完成"),
                       ToolCallBlock(id="t1", name="write_file", input="{}")],
              role="assistant")
    nh, _ = scripted_next_handler([msg])
    await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))
    assert agent._loop_gate_chain.stop_phrases == [("已完成", "write_file")]


@pytest.mark.asyncio
async def test_no_chain_no_crash():
    mw = LoopGuardMiddleware()
    agent = FakeAgent(with_chain=False)
    nh, _ = scripted_next_handler([tool_msg()])
    out = await drain(mw.on_reasoning(agent, {"tool_choice": None}, nh))
    assert any(isinstance(i, Msg) for i in out)


# ── 3. on_reply：复位 + begin_turn ─────────────────────────────────

@pytest.mark.asyncio
async def test_reply_resets_chain_and_tracker(monkeypatch):
    from coapis.agents import loop_guard_middleware as lg

    tracker = FakeTracker()
    monkeypatch.setattr(lg, "get_trigger_tracker", lambda: tracker)

    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    agent._loop_gate_chain.session_id = "stale"
    nh, calls = scripted_next_handler(["reply-done"])

    async def reply_nh(**kwargs):
        calls["n"] += 1
        yield "reply-done"

    out = await drain(mw.on_reply(agent, {"msg": "hi"}, reply_nh))
    assert out == ["reply-done"]
    chain = agent._loop_gate_chain
    assert chain.flushed == 1 and chain.new_rounds == 1
    assert chain.session_id == "s1"
    assert tracker.begins == 1


@pytest.mark.asyncio
async def test_reply_tracker_failure_not_fatal(monkeypatch):
    from coapis.agents import loop_guard_middleware as lg

    def boom():
        raise RuntimeError("no tracker")

    monkeypatch.setattr(lg, "get_trigger_tracker", boom)
    mw = LoopGuardMiddleware()
    agent = FakeAgent()

    async def reply_nh(**kwargs):
        yield "ok"

    out = await drain(mw.on_reply(agent, {"msg": "hi"}, reply_nh))
    assert out == ["ok"]


# ── 4. Skill viewer 命中记账 ───────────────────────────────────────

@pytest.mark.asyncio
async def test_skill_viewer_hit_recorded(monkeypatch):
    from coapis.agents import loop_guard_middleware as lg

    tracker = FakeTracker()
    monkeypatch.setattr(lg, "get_trigger_tracker", lambda: tracker)

    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    tc = ToolCallBlock(id="t1", name="Skill",
                       input=json.dumps({"skill": "pdf"}))

    async def acting_nh(**kwargs):
        yield "skill-body"

    out = await drain(mw.on_acting(
        agent, {"tool_call": tc}, acting_nh))
    assert out == ["skill-body"]
    assert len(tracker.events) == 1
    evt = tracker.events[0]
    assert evt["skill_name"] == "pdf"
    assert evt["trigger_method"] == "native_skill_viewer"
    assert evt["session_id"] == "s1"


@pytest.mark.asyncio
async def test_other_tool_not_recorded(monkeypatch):
    from coapis.agents import loop_guard_middleware as lg

    tracker = FakeTracker()
    monkeypatch.setattr(lg, "get_trigger_tracker", lambda: tracker)
    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    tc = ToolCallBlock(id="t1", name="execute_shell_command", input="{}")

    async def acting_nh(**kwargs):
        yield "ok"

    await drain(mw.on_acting(agent, {"tool_call": tc}, acting_nh))
    assert tracker.events == []


@pytest.mark.asyncio
async def test_skill_record_bad_input_not_fatal(monkeypatch):
    from coapis.agents import loop_guard_middleware as lg

    tracker = FakeTracker()
    monkeypatch.setattr(lg, "get_trigger_tracker", lambda: tracker)
    mw = LoopGuardMiddleware()
    agent = FakeAgent()
    tc = ToolCallBlock(id="t1", name="Skill", input="not-json{{{")

    async def acting_nh(**kwargs):
        yield "ok"

    out = await drain(mw.on_acting(agent, {"tool_call": tc}, acting_nh))
    assert out == ["ok"]  # 记账炸不了工具执行