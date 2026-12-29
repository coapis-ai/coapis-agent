# -*- coding: utf-8 -*-
"""Intent-anchor tests (批次1 规则层).

Why: 全链路的"意图"一直是最后一条消息的裸文本（``_hub_goal = text``）。
用户中途纠正（"不是这个，我要的是X"）时 ``_prepare_plan_gate`` 因已有
活动计划直接 return，纠正永远进不了验收岗的目标；计划名取 goal[:40]
截断后用户看不懂。

Contract（决策模型依赖铁律：以下全部零模型调用，模型 100% 不可用时
链路必须照样成立）：
- 首见即建：目标 = 用户第一条消息原文，不截断；
- 每轮刷新：纠正信号命中的原话追加进 corrections，goal 不动；
- 幂等：同一文本重复刷新不重复记账；
- ``_hub_goal`` 消费的是锚点全文（目标+验收口径+纠正记录），
  且「已有活动计划」时也刷；
- 落盘/恢复：attach→from_dict 往返无损；坏形状返回 None 走保底；
- 锚点缺失/异常时退回旧行为，绝不炸主链。
"""

import asyncio
from types import SimpleNamespace

from coapis.compat import Msg

from coapis.agents.react_agent import CoApisAgent as CoPawAgent
from coapis.decision.config import DecisionHubConfig
from coapis.plan.anchor import (
    IntentAnchor,
    anchor_from_payload,
    attach_to_payload,
    looks_like_correction,
)

CORRECTION_TEXT = "不是这个，我要的是周报不是月报"
FIRST_MSG = "帮我分析一下这个模块的实现然后整理成文档"


class _FakeMemory:
    def __init__(self):
        self.added = []

    async def add(self, msg, marks=None):
        self.added.append((msg, marks))


def _stub(notebook, memory=None):
    stub = SimpleNamespace(
        plan_notebook=notebook,
        memory=memory or _FakeMemory(),
        _complexity_classifier=None,
        _decision_hub=lambda: DecisionHubConfig.from_dict({}),
    )
    stub._gate_text = CoPawAgent._gate_text
    stub._refresh_intent_anchor = lambda text: CoPawAgent._refresh_intent_anchor(
        stub, text
    )
    stub._prepare_plan_gate = lambda msg: CoPawAgent._prepare_plan_gate(stub, msg)
    # P0-3：_prepare_plan_gate 新增调用归档同步入口，桩不绑则 AttributeError
    # （2026-12-18 全量 9 红同因）。真实实现自带 getattr 防御，可安全绑。
    stub._maybe_archive_stale_plan = lambda text, prev_goal: (
        CoPawAgent._maybe_archive_stale_plan(stub, text, prev_goal)
    )
    return stub


class TestCorrectionSignals:
    def test_correction_patterns_hit(self):
        for t in (CORRECTION_TEXT, "不对，重来", "我要的是图片附件",
                  "还是不行", "说了很多次了", "改成 PDF 格式"):
            assert looks_like_correction(t), t

    def test_plain_text_no_hit(self):
        for t in ("", "好的", "继续", "现在几点了", "帮我查下天气"):
            assert not looks_like_correction(t), t


class TestAnchorUnit:
    def test_new_keeps_full_text_untruncated(self):
        long_msg = "分" * 120
        anchor = IntentAnchor.new(long_msg)
        assert anchor.goal == long_msg
        assert len(anchor.goal) == 120  # 旧链路 goal[:40] 的病根：截断
        assert anchor.turn_count == 1

    def test_refresh_appends_correction_and_keeps_goal(self):
        anchor = IntentAnchor.new(FIRST_MSG)
        anchor.refresh("继续")
        anchor.refresh(CORRECTION_TEXT)
        assert anchor.goal == FIRST_MSG  # 目标是底座，不被纠正替换
        assert anchor.turn_count == 3
        assert len(anchor.corrections) == 1
        assert CORRECTION_TEXT in anchor.corrections[0]

    def test_duplicate_correction_entry_dedup(self):
        # append-only 去重是最后一道闸：同一轮次同一纠正文本不重复记账
        # （正常情况轮次号不同不会撞，这里锁的是去重闸本身有效）。
        anchor = IntentAnchor.new(FIRST_MSG)
        anchor.refresh("不对，是A")
        first = list(anchor.corrections)
        anchor.turn_count -= 1  # 人为构造同轮次重放
        anchor.refresh("不对，是A")
        assert anchor.corrections == first  # 去重闸生效，条目没翻倍

    def test_round_trip(self):
        anchor = IntentAnchor.new(FIRST_MSG)
        anchor.refresh(CORRECTION_TEXT)
        anchor.acceptance = "文档包含证据与指标对比"
        anchor.deliverables = ["分析文档"]
        got = IntentAnchor.from_dict(anchor.to_dict())
        assert got is not None
        assert got.goal == anchor.goal
        assert got.corrections == anchor.corrections
        assert got.acceptance == anchor.acceptance
        assert got.deliverables == anchor.deliverables
        assert got.turn_count == anchor.turn_count

    def test_from_dict_bad_shapes(self):
        for bad in (None, 42, [], {}, {"goal": ""}, {"goal": None}, "x"):
            assert IntentAnchor.from_dict(bad) is None, bad

    def test_as_goal_text_compat_when_bare(self):
        # 无纠正无验收 → 与旧行为逐字兼容（就是目标原话）
        anchor = IntentAnchor.new(FIRST_MSG)
        assert anchor.as_goal_text() == FIRST_MSG

    def test_as_goal_text_full_form(self):
        anchor = IntentAnchor.new(FIRST_MSG)
        anchor.acceptance = "每条结论带证据"
        anchor.refresh(CORRECTION_TEXT)
        text = anchor.as_goal_text()
        assert text.startswith(FIRST_MSG)
        assert "验收口径：每条结论带证据" in text
        assert "用户中途纠正" in text and CORRECTION_TEXT in text


class TestPayloadWiring:
    def test_attach_and_restore_round_trip(self):
        anchor = IntentAnchor.new(FIRST_MSG)
        anchor.refresh(CORRECTION_TEXT)
        payload = {"plan": {"name": "x"}}
        attach_to_payload(payload, anchor)
        assert payload["intent_anchor"]["goal"] == FIRST_MSG
        got = anchor_from_payload(payload)
        assert got is not None and got.corrections == anchor.corrections

    def test_attach_none_anchor_is_noop(self):
        payload = {"plan": {"name": "x"}}
        attach_to_payload(payload, None)
        assert "intent_anchor" not in payload

    def test_anchor_from_payload_missing(self):
        assert anchor_from_payload({}) is None
        assert anchor_from_payload(None) is None
        assert anchor_from_payload("junk") is None


class TestPreparePlanGateWiring:
    def test_first_turn_sets_hub_goal_from_anchor(self):
        stub = _stub(SimpleNamespace(plan=None))
        stub._prepare_plan_gate(Msg("user", FIRST_MSG, "user"))
        assert stub._hub_goal == FIRST_MSG

    def test_correction_updates_hub_goal_even_with_active_plan(self):
        """核心回归：旧实现在已有计划时直接 return，纠正永远进不了
        _hub_goal——这是"说过很多次都没修"的 5661 行病灶。"""
        stub = _stub(SimpleNamespace(plan=object()))  # 已有活动计划
        stub._prepare_plan_gate(Msg("user", FIRST_MSG, "user"))
        assert stub._hub_goal == FIRST_MSG
        # 第二轮纠正：plan 已存在，_prepare_plan_gate 会提前 return None，
        # 但锚点必须已经刷过、_hub_goal 必须带上纠正记录。
        out = stub._prepare_plan_gate(Msg("user", CORRECTION_TEXT, "user"))
        assert out is None  # 返回语义不变：不注入骨架
        assert CORRECTION_TEXT in stub._hub_goal
        assert FIRST_MSG in stub._hub_goal  # 底座还在
        assert "用户中途纠正" in stub._hub_goal

    def test_duplicate_prepare_is_idempotent(self):
        # 预判 + 发起调用两次进入 _prepare_plan_gate（v19 P1-1），
        # 同一文本不得把 turn_count 记重。
        stub = _stub(SimpleNamespace(plan=object()))
        stub._prepare_plan_gate(Msg("user", CORRECTION_TEXT, "user"))
        stub._prepare_plan_gate(Msg("user", CORRECTION_TEXT, "user"))
        anchor = stub._intent_anchor
        # 首次见文本 = new()（turn_count=1）；第二次同文本被幂等跳过。
        assert anchor.turn_count == 1
        # 首见即建只记目标（new 不记纠正）；纠正记录发生在 refresh()。
        assert anchor.goal == CORRECTION_TEXT
        assert anchor.corrections == []

    def test_anchor_failure_falls_back_to_raw_text(self):
        """保底：锚点链路炸了也退回旧行为（_hub_goal = 原话），不炸主链。"""
        stub = _stub(SimpleNamespace(plan=None))

        def boom(text):
            raise RuntimeError("anchor exploded")

        stub._refresh_intent_anchor = boom
        # _prepare_plan_gate 内部不捕获 _refresh 的异常？——不，真实实现里
        # _refresh_intent_anchor 自带 try/except 返回 None；这里模拟
        # "桩层直接抛" 验证调用方不接住也不该发生：真实方法永不抛。
        # 直接测真实方法的保底：注入坏 goal 形状。
        stub._refresh_intent_anchor = (
            lambda text: CoPawAgent._refresh_intent_anchor(stub, text)
        )
        stub._intent_anchor = SimpleNamespace(goal="", as_goal_text=lambda: "")
        stub._anchor_refresh_text = FIRST_MSG  # 强制命中"同文本"分支
        out = stub._prepare_plan_gate(Msg("user", FIRST_MSG, "user"))
        assert out == FIRST_MSG
        assert stub._hub_goal == FIRST_MSG  # 退回旧行为：原话