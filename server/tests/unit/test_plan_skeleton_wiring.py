# -*- coding: utf-8 -*-
"""Plan-skeleton wiring tests.

Why: ``ComplexityClassifier`` shipped calibrated (20 cases, 80% agreement)
with **zero consumers** - a ghost module.  A multi-step request therefore
ran as ad-hoc tool calls with no written plan, and after compaction rolled
the early turns away the agent could not say which subtasks were done.

Contract:
- a multi-step request arms the skeleton (hint injected) when the plan tools
  exist and no plan is active;
- a simple request does not;
- an active plan is never re-armed;
- no plan tools -> nothing happens;
- the gate is rule-based: no model call, and a gate failure never breaks
  the reply.
"""

import asyncio
from types import SimpleNamespace

from coapis.compat import MemoryMark as _MemoryMark
from coapis.compat import Msg

from coapis.agents.react_agent import CoApisAgent as CoPawAgent
from coapis.agents.plan_gate import COMPLEX, SIMPLE, ComplexityClassifier
from coapis.decision.config import DecisionHubConfig

MULTI_STEP = (
    "请全面分析这个模块的实现，找出所有问题，然后给出方案，"
    "逐条修复并测试验证，最后部署到开发环境并检查运行状态，"
    "把结果整理成文档，包含每一步的证据和数据，"
    "并对比修复前后的指标变化，列出剩余的决策点等待拍板。"
)

SIMPLE_ASK = "今天几号？"


class _FakeMemory:
    def __init__(self):
        self.added = []

    async def add(self, msg, marks=None):
        self.added.append((msg, marks))


def _stub(notebook, memory):
    """A bare object exercising the agent's plan-skeleton method."""
    stub = SimpleNamespace(
        plan_notebook=notebook,
        memory=memory,
        _complexity_classifier=None,
    )
    stub._gate_text = CoPawAgent._gate_text
    stub._PLAN_SKELETON_HINT = CoPawAgent._PLAN_SKELETON_HINT
    # 真实实现从 request_context 取台账作用域；桩里返回空 scope 即可
    # （只影响判级入账，不影响判档与骨架注入本身）。
    stub._decision_scope = lambda: {}
    # 判断中枢配置：桩里给默认值（总开关开、plan_gate 岗位开），
    # 与真实智能体的 _decision_hub() 同形。
    stub._decision_hub = lambda: DecisionHubConfig.from_dict({})
    stub._maybe_arm_plan = lambda msg: CoPawAgent._maybe_arm_plan(stub, msg)
    # v19 P1-1：判档拆成「前置准备 / 判断 / 消费预判」三段，桩要把新方法一并
    # 绑上——否则 _maybe_arm_plan 落到不存在的方法上，测试全部哑弹。
    stub._workspace_dir = ""
    stub._prefetch_tasks = {}
    stub._prefetch_wait_ms = {}
    stub._prefetch_plan_level = None
    # 2026-12-12 批次1：意图锚点刷新是新链路的一环，桩要绑上真实实现。
    stub._refresh_intent_anchor = lambda text: CoPawAgent._refresh_intent_anchor(
        stub, text
    )
    stub._prepare_plan_gate = lambda msg: CoPawAgent._prepare_plan_gate(stub, msg)
    # P0-3：_prepare_plan_gate 新增调用归档同步入口，桩不绑则 AttributeError
    # （2026-12-18 全量 9 红同因）。真实实现自带 getattr 防御，可安全绑。
    stub._maybe_archive_stale_plan = lambda text, prev_goal: (
        CoPawAgent._maybe_archive_stale_plan(stub, text, prev_goal)
    )
    stub._classify_plan_level = lambda text: CoPawAgent._classify_plan_level(stub, text)
    stub._await_prefetch = lambda key, fb: CoPawAgent._await_prefetch(stub, key, fb)
    return stub


class TestGateText:
    def test_string_content(self):
        assert CoPawAgent._gate_text(Msg("user", "hello", "user")) == "hello"

    def test_block_content(self):
        msg = Msg(
            "user",
            [{"type": "text", "text": "a"}, {"type": "image", "source": {}}],
            "user",
        )
        assert CoPawAgent._gate_text(msg) == "a"

    def test_list_and_none(self):
        assert CoPawAgent._gate_text(None) == ""
        msgs = [Msg("user", "a", "user"), Msg("user", "b", "user")]
        assert CoPawAgent._gate_text(msgs) == "a\nb"


class TestSkeletonArming:
    def test_multi_step_request_arms_the_skeleton(self):
        memory = _FakeMemory()
        stub = _stub(SimpleNamespace(plan=None), memory)
        asyncio.run(stub._maybe_arm_plan(Msg("user", MULTI_STEP, "user")))
        assert len(memory.added) == 1
        msg, marks = memory.added[0]
        assert marks == _MemoryMark.HINT
        assert "<plan-skeleton>" in msg.content
        assert "plan tool" in msg.content

    def test_simple_request_is_left_alone(self):
        memory = _FakeMemory()
        stub = _stub(SimpleNamespace(plan=None), memory)
        asyncio.run(stub._maybe_arm_plan(Msg("user", SIMPLE_ASK, "user")))
        assert memory.added == []

    def test_active_plan_is_not_rearmed(self):
        memory = _FakeMemory()
        stub = _stub(SimpleNamespace(plan=SimpleNamespace(id="p1")), memory)
        asyncio.run(stub._maybe_arm_plan(Msg("user", MULTI_STEP, "user")))
        assert memory.added == []

    def test_no_plan_tools_means_no_injection(self):
        memory = _FakeMemory()
        stub = _stub(None, memory)
        asyncio.run(stub._maybe_arm_plan(Msg("user", MULTI_STEP, "user")))
        assert memory.added == []

    def test_empty_message_is_ignored(self):
        memory = _FakeMemory()
        stub = _stub(SimpleNamespace(plan=None), memory)
        asyncio.run(stub._maybe_arm_plan(None))
        assert memory.added == []

    def test_classifier_is_cached_and_judge_wired(self):
        memory = _FakeMemory()
        stub = _stub(SimpleNamespace(plan=None), memory)
        asyncio.run(stub._maybe_arm_plan(Msg("user", MULTI_STEP, "user")))
        classifier = stub._complexity_classifier
        assert isinstance(classifier, ComplexityClassifier)
        # v13 D1：判级模型跟随会话激活模型，由中枢开关控制（不再硬编码 False）。
        hub = DecisionHubConfig.from_dict({})
        assert classifier.judge_enabled is hub.post_enabled("plan_gate")
        assert classifier.judge_timeout == hub.llm_timeout_ms / 1000
        assert classifier.judge_max_tokens == hub.llm_max_tokens
        # 规则层非 medium 直通：MULTI_STEP 判 complex，零模型调用。
        assert asyncio.run(classifier.classify_smart(MULTI_STEP)) == COMPLEX
        # Second call reuses the same classifier instance.
        asyncio.run(stub._maybe_arm_plan(Msg("user", MULTI_STEP, "user")))
        assert stub._complexity_classifier is classifier

    def test_gate_failure_never_breaks_the_reply(self):
        memory = _FakeMemory()
        stub = _stub(SimpleNamespace(plan=None), memory)

        async def _boom(_text):
            raise RuntimeError("boom")

        stub._complexity_classifier = SimpleNamespace(classify_smart=_boom)
        asyncio.run(stub._maybe_arm_plan(Msg("user", MULTI_STEP, "user")))
        assert memory.added == []

    def test_classifier_rules_are_calibrated_on_the_two_poses(self):
        clf = ComplexityClassifier(judge_enabled=False)
        assert clf.classify(MULTI_STEP) == COMPLEX
        assert clf.classify(SIMPLE_ASK) == SIMPLE
