# -*- coding: utf-8 -*-
"""波次 1+2：prestop（防提前收工自检闸）红测试。

对拍 QwenPaw qualitative_rubric 配方，但按 CoApis 特性做了两处实证偏离：

* **单字契约**（对齐 hub_advisor D5·A3 的教训）：判官槽位常跑 0.6B~7B
  小模型，JSON 三字段是失败常态；自检辅助只要求 ``DONE`` / ``CONTINUE: 句子``。
* **不做 reset_peers**：我方停滞/打转计数由**工具结果**喂数
  （ReasoningLoopDetector.observe_result），text-only 续跑不产生工具调用，
  天然不滚雪球——对面的子轮重置是它按迭代计数架构的补丁，我方搬了是伪需求。

三态灰度（D1 拍板：默认 shadow 起步）：

* ``off``     —— 与改动前逐字节一致（generic hint，最多 2 次续跑）；
* ``shadow``  —— 行为与 off 一致 + 决策辅助后台跑（fire-and-forget 零延迟），
                 判定入账 ``premature_stop`` 桶攒灰度数据；
* ``enforce`` —— 判 done → 跳过续跑直接收尾（台账 action=finalize）；
                 判 continue/弃权 → 完成标准自检提示（含证据）后续跑。

决策模型依赖铁律：槽位空 → 结构性不发射（0 白跑行）；超时/解析失败 →
fail-open 回退现行为（宁可多跑一轮，不漏掉用户要的东西）。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agentscope.message import Msg, TextBlock, HintBlock
from agentscope.message._block import ToolCallBlock
from agentscope.state import AgentState

from coapis.agents.loop_gates import (
    GATE_CODES,
    GATE_LABELS,
    GATE_PRESTOP,
    GateThresholds,
    LoopGateChain,
    threshold_sources,
)
from coapis.agents.loop_guard_middleware import LoopGuardMiddleware


# ── 假件（与 test_b5b_b2b_loop_guard 同款骨架 + prestop 观察记录）──

class FakeChain:
    def __init__(self):
        self.stop_phrases = []
        self.prestop_calls = []
        self.session_id = ""

    def flush(self):
        pass

    def new_round(self):
        pass

    def observe_stop_phrase(self, text, tool_name):
        self.stop_phrases.append((text, tool_name))

    def observe_prestop(self, **kwargs):
        self.prestop_calls.append(kwargs)
        return SimpleNamespace(action="finalize" if kwargs.get("gated") else "observe")


class FakeRunning:
    def __init__(self, auto_continue=True, language="zh"):
        self.auto_continue_on_text_only = auto_continue
        self.language = language


class FakeAgentConfig:
    def __init__(self, auto_continue=True, language="zh"):
        self.running = FakeRunning(auto_continue, language)
        self.language = language


class FakeAgent:
    def __init__(self, auto_continue=True, language="zh", with_chain=True):
        self.name = "test-agent"
        self.state = AgentState()
        self._agent_config = FakeAgentConfig(auto_continue, language)
        self._loop_gate_chain = FakeChain() if with_chain else None
        self._request_context = {
            "session_id": "s1", "chat_id": "c1",
            "user_id": "u1", "agent_id": "a1",
        }
        self.plan_notebook = None
        self._current_query = "帮我修复登录页的报错"


def text_msg(text="任务已完成。", name="assistant"):
    return Msg(name=name,
               content=[TextBlock(type="text", text=text)],
               role="assistant")


def tool_msg(tool_name="execute_shell_command"):
    return Msg(name="assistant",
               content=[ToolCallBlock(id="tc1", name=tool_name, input="{}")],
               role="assistant")


def scripted_next_handler(script):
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


def _patch_prestop(monkeypatch, *, mode="off", max_extra=2, ready=True,
                   judge_result=None, fires=None):
    """把 loop_prestop 的四个外联点全部换成探针（测试保持密闭）。"""
    from coapis.agents import loop_prestop

    monkeypatch.setattr(
        loop_prestop, "current_thresholds",
        lambda agent: SimpleNamespace(prestop_mode=mode, prestop_max=max_extra),
    )
    monkeypatch.setattr(loop_prestop, "prestop_ready", lambda agent: ready)

    async def _judge(agent, tail_text, **kw):
        if fires is not None:
            fires.append(tail_text)
        return judge_result

    def _fire(agent, tail_text, chain):
        if fires is not None:
            fires.append(tail_text)

    monkeypatch.setattr(loop_prestop, "judge_prestop", _judge)
    monkeypatch.setattr(loop_prestop, "fire_prestop_shadow", _fire)


# ── A. GateThresholds：默认 / env / hub ────────────────────────────

def test_prestop_defaults_shadow_start(monkeypatch):
    """D1 拍板：默认 shadow 起步（行为中性 + 攒灰度数据）。"""
    for k in ("COAPIS_LOOP_GATE_PRESTOP_MODE", "COAPIS_LOOP_GATE_PRESTOP_MAX"):
        monkeypatch.delenv(k, raising=False)
    th = GateThresholds.from_env()
    assert th.prestop_mode == "shadow"
    assert th.prestop_max == 2


def test_prestop_env_override(monkeypatch):
    monkeypatch.setenv("COAPIS_LOOP_GATE_PRESTOP_MODE", "enforce")
    monkeypatch.setenv("COAPIS_LOOP_GATE_PRESTOP_MAX", "1")
    th = GateThresholds.from_env()
    assert th.prestop_mode == "enforce"
    assert th.prestop_max == 1


def test_prestop_env_garbage_falls_off(monkeypatch):
    """拼错的档位一律 off——宁可没数据，不能让 typo 把主链接进不可控档。"""
    monkeypatch.setenv("COAPIS_LOOP_GATE_PRESTOP_MODE", "shaddow")
    assert GateThresholds.from_env().prestop_mode == "off"


def test_prestop_hub_override(monkeypatch):
    for k in ("COAPIS_LOOP_GATE_PRESTOP_MODE", "COAPIS_LOOP_GATE_PRESTOP_MAX"):
        monkeypatch.delenv(k, raising=False)
    hub = SimpleNamespace(
        loop_gate_prestop_mode="enforce",
        loop_gate_prestop_max=3,
    )
    th = GateThresholds.effective(hub)
    assert th.prestop_mode == "enforce"
    assert th.prestop_max == 3


def test_prestop_hub_default_does_not_mute_env(monkeypatch):
    """hub 字段永远有值：等于 DEFAULTS 就不覆盖 env（effective 的既定坑位）。"""
    monkeypatch.setenv("COAPIS_LOOP_GATE_PRESTOP_MODE", "enforce")
    hub = SimpleNamespace(loop_gate_prestop_mode="shadow")  # = DEFAULTS
    assert GateThresholds.effective(hub).prestop_mode == "enforce"


# ── B. observe_prestop：分桶 + 台账格式 ────────────────────────────

def test_observe_prestop_gated_finalize():
    chain = LoopGateChain(ledger_enabled=False)
    verdict = chain.observe_prestop(
        judgment="done", layer="rule", evidence="", gated=True, mode="enforce",
    )
    assert verdict is not None
    assert verdict.action == "finalize"
    assert chain.hits()[GATE_PRESTOP] == 1
    assert "done" in verdict.detail


def test_observe_prestop_shadow_observe():
    chain = LoopGateChain(ledger_enabled=False)
    verdict = chain.observe_prestop(
        judgment="continue", layer="model", evidence="缺测试", gated=False,
        mode="shadow",
    )
    assert verdict.action == "observe"
    assert "缺测试" in verdict.detail


def test_observe_prestop_ledger_reason_prefix(monkeypatch):
    """闸码必须活在 reason 的 `[闸码]` 前缀里——端点靠它分桶（实测口径）。"""
    captured = {}

    def _fake_write(**kwargs):
        captured.update(kwargs)

    import coapis.decision.ledger_contract as lc
    monkeypatch.setattr(lc, "write_ledger", _fake_write)
    chain = LoopGateChain(ledger_enabled=True)
    chain.observe_prestop(judgment="done", layer="rule", gated=True,
                          mode="enforce")
    assert str(captured.get("reason", "")).startswith("[premature_stop]")
    assert captured.get("action") == "finalize"


def test_prestop_gate_registered():
    assert GATE_PRESTOP in GATE_CODES
    assert GATE_LABELS.get(GATE_PRESTOP)


# ── C. threshold_sources：生效来源层（治理卡徽标的数据源）──────────

def test_threshold_sources_all_default(monkeypatch):
    import os
    # 清掉全部循环闸 env，保证纯默认
    from coapis.agents.loop_gates import _THRESHOLD_META
    for _api, _field, _hub_key, env_name in _THRESHOLD_META:
        os.environ.pop(env_name, None)
    src = threshold_sources(None)
    assert src and all(v == "default" for v in src.values())


def test_threshold_sources_env_and_hub(monkeypatch):
    monkeypatch.setenv("COAPIS_LOOP_GATE_DEDUP", "5")
    hub = SimpleNamespace(loop_gate_cycle_exit=9)
    src = threshold_sources(hub)
    assert src["dedup"] == "env"
    assert src["cycle_exit"] == "hub"
    assert src["empty_streak"] == "default"


def test_threshold_meta_env_drift_lock(monkeypatch):
    """防漂移锁：meta 表里每个 env 名都必须真的喂得动 from_env。

    这张表若与 from_env 各认一套名字，治理卡的来源徽标就会撒谎
    （显示 env 生效、实际读的是默认值）——用参数化断言钉死。
    """
    from coapis.agents.loop_gates import _THRESHOLD_META

    probe = {
        "exact_dedup": ("COAPIS_LOOP_GATE_DEDUP", "7"),
        "dup_global": ("COAPIS_LOOP_GATE_DUP_GLOBAL", "8"),
        "empty_streak": ("COAPIS_LOOP_GATE_EMPTY", "4"),
        "session_warn": ("COAPIS_LOOP_GATE_SESSION_WARN", "31"),
        "stagnation_similarity": ("COAPIS_LOOP_GATE_STAGNANT", "11"),
        "stagnation_force_exit": ("COAPIS_LOOP_GATE_FORCE_EXIT", "21"),
        "round_budget": ("COAPIS_LOOP_GATE_ROUND_BUDGET", "13"),
        "fail_streak": ("COAPIS_LOOP_GATE_FAIL_STREAK", "6"),
        "fail_cooldown_s": ("COAPIS_LOOP_GATE_FAIL_COOLDOWN", "77"),
        "cycle_hint": ("COAPIS_LOOP_GATE_CYCLE_HINT", "3"),
        "cycle_exit": ("COAPIS_LOOP_GATE_CYCLE_EXIT", "5"),
        "loop_protection": ("COAPIS_LOOP_GATE_LOOP_PROTECTION", "9"),
        "stop_phrase_mode": ("COAPIS_LOOP_GATE_STOP_PHRASE", "1"),
        "prestop_mode": ("COAPIS_LOOP_GATE_PRESTOP_MODE", "enforce"),
        "prestop_max": ("COAPIS_LOOP_GATE_PRESTOP_MAX", "1"),
    }
    meta_fields = {row[1]: (row[3]) for row in _THRESHOLD_META}
    assert set(meta_fields) == set(probe), "meta 表与探针清单必须同集合"
    import os
    for field, (env_name, value) in probe.items():
        assert meta_fields[field] == env_name, f"{field} 的 env 名漂移"
        for other_env, _v in probe.values():
            os.environ.pop(other_env, None)
        monkeypatch.setenv(env_name, value)
        th = GateThresholds.from_env()
        got = getattr(th, field)
        want = value if field.endswith("_mode") else int(value)
        if field == "stop_phrase_mode":
            want = "enforce"  # 旧旋钮 =1 语义为 enforce
        assert str(got) == str(want), f"{field} 未被 {env_name} 驱动"


# ── D. parse_prestop：单字契约 ─────────────────────────────────────

def test_parse_prestop_done():
    from coapis.agents.loop_prestop import parse_prestop
    assert parse_prestop("DONE")[0] == "done"


def test_parse_prestop_continue_evidence():
    from coapis.agents.loop_prestop import parse_prestop
    judgment, evidence = parse_prestop("CONTINUE: 还缺回归测试没跑")
    assert judgment == "continue"
    assert "回归测试" in evidence


def test_parse_prestop_ambiguous_is_abstain():
    from coapis.agents.loop_prestop import parse_prestop
    assert parse_prestop("DONE 还是 CONTINUE") is None
    assert parse_prestop("") is None
    assert parse_prestop("嗯……我觉得吧") is None


# ── E. 中间件：三态行为 ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_prestop_off_is_byte_identical(monkeypatch):
    """off 档：自检外联点一个都不碰，行为与改动前一致。"""
    agent = FakeAgent()
    mw = LoopGuardMiddleware()

    async def _boom(*a, **k):
        raise AssertionError("off 档不得触碰自检外联点")

    from coapis.agents import loop_prestop
    monkeypatch.setattr(loop_prestop, "judge_prestop", _boom)
    monkeypatch.setattr(loop_prestop, "fire_prestop_shadow",
                        lambda *a, **k: _boom())
    _patch_prestop(monkeypatch, mode="off")

    nh, calls = scripted_next_handler([text_msg(), tool_msg()])
    await drain(mw.on_reasoning(agent, {}, nh))
    assert calls["n"] == 2  # 续跑照旧
    assert not agent._loop_gate_chain.prestop_calls


@pytest.mark.asyncio
async def test_prestop_shadow_fires_and_continues(monkeypatch):
    """shadow：行为不变（续跑照旧、generic hint），自检后台发射攒数据。"""
    agent = FakeAgent()
    mw = LoopGuardMiddleware()
    fires = []
    _patch_prestop(monkeypatch, mode="shadow", fires=fires)

    nh, calls = scripted_next_handler([text_msg(), tool_msg()])
    await drain(mw.on_reasoning(agent, {}, nh))
    assert calls["n"] == 2
    assert fires and "任务已完成" in fires[0]
    # shadow 不落闸桶行（入账在后台任务里，不占主链）
    assert not agent._loop_gate_chain.prestop_calls
    # hint 保持 generic（shadow 不改行为）
    from coapis.agents.loop_guard_middleware import _HINT_ZH
    hints = hint_blocks(agent)
    assert hints and _HINT_ZH in hints[0].hint


@pytest.mark.asyncio
async def test_prestop_enforce_done_stops_continuation(monkeypatch):
    """enforce + 判 done：跳过续跑，text-only 即本轮结论，台账 finalize。"""
    agent = FakeAgent()
    mw = LoopGuardMiddleware()
    _patch_prestop(
        monkeypatch, mode="enforce",
        judge_result={"judgment": "done", "evidence": "", "layer": "model"},
    )

    nh, calls = scripted_next_handler([text_msg(), tool_msg()])
    out = await drain(mw.on_reasoning(agent, {}, nh))
    assert calls["n"] == 1  # 没有重入
    assert out and out[-1].get_text_content() == "任务已完成。"
    calls_ = agent._loop_gate_chain.prestop_calls
    assert calls_ and calls_[0]["gated"] is True


@pytest.mark.asyncio
async def test_prestop_enforce_continue_injects_criteria_hint(monkeypatch):
    """enforce + 判 continue：完成标准自检提示（含证据）后续跑。"""
    agent = FakeAgent()
    mw = LoopGuardMiddleware()
    _patch_prestop(
        monkeypatch, mode="enforce",
        judge_result={"judgment": "continue", "evidence": "缺回归测试",
                      "layer": "model"},
    )

    nh, calls = scripted_next_handler([text_msg(), tool_msg()])
    await drain(mw.on_reasoning(agent, {}, nh))
    assert calls["n"] == 2
    hints = hint_blocks(agent)
    assert hints and "自检" in hints[0].hint
    assert "缺回归测试" in hints[0].hint
    calls_ = agent._loop_gate_chain.prestop_calls
    assert calls_ and calls_[0]["gated"] is False


@pytest.mark.asyncio
async def test_prestop_enforce_abstain_fail_open(monkeypatch):
    """enforce + 解析失败/弃权：回退现行为（续跑），不拦、不炸。"""
    agent = FakeAgent()
    mw = LoopGuardMiddleware()
    _patch_prestop(
        monkeypatch, mode="enforce",
        judge_result={"judgment": "abstain", "evidence": "", "layer": "parse_fail"},
    )
    nh, calls = scripted_next_handler([text_msg(), tool_msg()])
    await drain(mw.on_reasoning(agent, {}, nh))
    assert calls["n"] == 2
    assert agent._loop_gate_chain.prestop_calls  # 弃权也要留痕


@pytest.mark.asyncio
async def test_prestop_enforce_slot_empty_structural_skip(monkeypatch):
    """槽位空：结构性不发射（0 白跑行），行为与 off 完全一致。"""
    agent = FakeAgent()
    mw = LoopGuardMiddleware()
    _patch_prestop(monkeypatch, mode="enforce", judge_result=None)

    nh, calls = scripted_next_handler([text_msg(), tool_msg()])
    await drain(mw.on_reasoning(agent, {}, nh))
    assert calls["n"] == 2
    assert not agent._loop_gate_chain.prestop_calls
    from coapis.agents.loop_guard_middleware import _HINT_ZH
    hints = hint_blocks(agent)
    assert hints and _HINT_ZH in hints[0].hint  # generic，不上自检提示


@pytest.mark.asyncio
async def test_prestop_max_from_thresholds(monkeypatch):
    """prestop_max=1：自检开启后续跑上限跟着阈值走（防自检自身成循环）。"""
    agent = FakeAgent()
    mw = LoopGuardMiddleware()
    _patch_prestop(
        monkeypatch, mode="enforce", max_extra=1,
        judge_result={"judgment": "continue", "evidence": "", "layer": "model"},
    )
    nh, calls = scripted_next_handler([text_msg()])  # 永远 text-only
    await drain(mw.on_reasoning(agent, {}, nh))
    assert calls["n"] == 2  # 首轮 + 1 次续跑


@pytest.mark.asyncio
async def test_prestop_no_chain_no_crash(monkeypatch):
    """链装配失败：gating 照常（行为优先），台账留白不炸。"""
    agent = FakeAgent(with_chain=False)
    mw = LoopGuardMiddleware()
    _patch_prestop(
        monkeypatch, mode="enforce",
        judge_result={"judgment": "done", "evidence": "", "layer": "model"},
    )
    nh, calls = scripted_next_handler([text_msg(), tool_msg()])
    out = await drain(mw.on_reasoning(agent, {}, nh))
    assert calls["n"] == 1
    assert out and out[-1].get_text_content() == "任务已完成。"


# ── F. 端点：enabled 现状对象带 prestop 与来源层 ───────────────────

def test_enabled_flag_carries_prestop_and_sources(monkeypatch):
    import os
    monkeypatch.setenv("COAPIS_LOOP_GATE_PRESTOP_MODE", "enforce")
    from coapis.app.routers.decisions import _loop_gate_enabled_flag
    flag = _loop_gate_enabled_flag()
    assert flag.get("prestop_mode") == "enforce"
    assert flag.get("prestop_max") == 2
    sources = flag.get("sources") or {}
    assert sources.get("prestop_mode") == "env"
    assert sources  # 其余字段的来源层也要在（治理卡徽标数据源）
    os.environ.pop("COAPIS_LOOP_GATE_PRESTOP_MODE", None)


# ── F2. prestop_ready：结构性发射判据（防幽灵字段复发）─────────────

def test_prestop_ready_requires_slot(monkeypatch):
    """槽位判据只认 post_enabled + provider 解析两关。

    本测试是 2026-12-26 容器探针抓出幽灵字段（judge_enabled 不存在，
    getattr 默认值恒 False → 闸永远不发射）后补的锁：判据里的每个属性
    都必须在真 DecisionHubConfig 上存在，且槽位解析必须真被消费。
    """
    import coapis.decision.config as dc
    import coapis.decision.resolver as rs
    from coapis.agents.loop_prestop import prestop_ready

    # 真配置类上必须有 post_enabled（别再写 getattr 猜出来的字段）
    assert hasattr(dc.DecisionHubConfig(), "post_enabled")

    hub = SimpleNamespace(post_enabled=lambda s: True)
    monkeypatch.setattr(dc, "get_hub_config", lambda: hub)
    monkeypatch.setattr(rs, "get_judge_provider_config", lambda h: None)
    assert prestop_ready(FakeAgent()) is False
    monkeypatch.setattr(
        rs, "get_judge_provider_config",
        lambda h: {"provider_id": "p", "model": "m"},
    )
    assert prestop_ready(FakeAgent()) is True


def test_prestop_ready_post_switch_off(monkeypatch):
    import coapis.decision.config as dc
    from coapis.agents.loop_prestop import prestop_ready

    hub = SimpleNamespace(post_enabled=lambda s: False)
    monkeypatch.setattr(dc, "get_hub_config", lambda: hub)
    assert prestop_ready(FakeAgent()) is False


def test_prestop_no_phantom_attrs_on_real_config():
    """prestop_ready 链路引用的 hub 成员必须在真配置类上存在。"""
    from coapis.decision.config import DecisionHubConfig

    hub = DecisionHubConfig()
    assert hasattr(hub, "post_enabled")
    # effective() 消费的 loop_gate_* 字段也逐个点名（防拼错字段名）
    for field in (
        "loop_gate_prestop_mode", "loop_gate_prestop_max",
        "loop_gate_exact_dedup", "loop_gate_stop_phrase_mode",
    ):
        assert hasattr(hub, field), f"DecisionHubConfig 缺字段 {field}"


# ── G. hub 断链修复：native 轨 agent 无 _decision_hub 时回落全局 ──

def test_current_thresholds_falls_back_to_global_hub(monkeypatch):
    """native 轨实证：agent 没有 _decision_hub 方法（MRO 0 命中）→
    current_thresholds 必须回落 get_hub_config()，否则治理卡的阈值
    永远到不了 native 轨的闸（本波搭车修复的真缺陷）。"""
    from coapis.agents import loop_prestop
    import coapis.decision.config as dc

    fake_hub = SimpleNamespace(
        loop_gate_prestop_mode="enforce",
        loop_gate_prestop_max=1,
    )
    monkeypatch.setattr(dc, "get_hub_config", lambda: fake_hub)
    agent = FakeAgent()  # 无 _decision_hub
    th = loop_prestop.current_thresholds(agent)
    assert th.prestop_mode == "enforce"
    assert th.prestop_max == 1


def test_ensure_loop_chain_hub_fallback(monkeypatch):
    """ensure_loop_chain 同款回落：治理卡阈值真正接进 native 闸链。"""
    from coapis.agents import native_loop_detection as _nld
    import coapis.decision.config as dc

    fake_hub = SimpleNamespace(loop_gate_exact_dedup=7)
    monkeypatch.setattr(dc, "get_hub_config", lambda: fake_hub)
    agent = FakeAgent()
    agent._loop_gate_chain = None
    chain = _nld.ensure_loop_chain(agent)
    assert chain is not None
    assert chain.thresholds.exact_dedup == 7