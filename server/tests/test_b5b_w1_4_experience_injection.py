# -*- coding: utf-8 -*-
"""B5b W1.4 回归测试：ExperienceInjectionMiddleware（native 每轮经验注入）.

清单验收口径：「``[Evolution] Injected`` / ``[P5] Filtered`` 特征行出现；注入时序
契约（AGENTS.md 陷阱5）在 middleware 链重验」。

背景（实测 2026-12-21）：经验块注入本体在共用 mixin ``_build_sys_prompt``，native
装配时已建一次；但「问什么注入什么」的意图过滤依赖每轮把当前 query 放进
``_current_query`` 再重建 prompt。v1 在 ``reply()`` 里做，native 不覆写 reply →
``_current_query`` 恒空 → P5 整轮失效。本 middleware 在 ``on_reply`` 补上该时序。

本文件锁五件事：
1. **核心行为**：on_reply 从 inputs 提取 query 设 ``_current_query``，并调用
   ``_build_sys_prompt`` 重建 ``_system_prompt``。
2. **时序契约**：``_current_query`` 赋值**先于** ``_build_sys_prompt`` 调用（否则
   经验块用上一轮问题），且重建包在 try 里（失败降级沿用旧 prompt，不断 reply）。
   用 AST 静态重验，与 v1 ``test_memory_prompt_refresh_timing.py`` 同款尺子。
3. **安全降级**：``_build_sys_prompt`` 抛异常不得中断 reply（事件照常透传）。
4. **决策模型无关（反证）**：本路径纯「读经验文件 + 规则过滤」，不触碰判官/决策
   模型/预取任何属性——满足「决策模型 100% 不可用时功能仍成立」。
5. **分链隔离**：``is_implemented`` 只认领 on_reply，不认领 on_reasoning/on_model_call。

⚠️ 范围边界：prefetch 发起/收割与媒体剥离**不在本件**（决策模型依赖项需单独保底、
媒体操作 self.memory 而 native 用 state.context），均另批处理，勿误读为 W1.4 全部。
"""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

from coapis.agents.native_agent import (
    ExperienceInjectionMiddleware,
    _extract_query_text,
    _msg_to_text,
)

AGENT = (Path(__file__).resolve().parents[1] / "coapis" / "agents"
         / "native_agent.py")


# ---------------------------------------------------------------- 替身

class FakeMsg:
    """最小 Msg 替身：只提供 ``content``（str 或块列表）。"""

    def __init__(self, content, role="user"):
        self.content = content
        self.role = role


class FakeState:
    def __init__(self, context):
        self.context = context


class FakeAgent:
    """只提供 middleware 会读写的属性：``_current_query`` / ``_system_prompt`` /
    ``_build_sys_prompt()`` / ``state.context``。

    ``_build_sys_prompt`` 把**调用时刻**的 ``_current_query`` 记进 ``build_seen_query``
    并回构 prompt——若 on_reply 把赋值放在重建之后，``build_seen_query`` 会是旧值，
    从而暴露时序错误。
    """

    def __init__(self, prompt_builder=None, initial_query="", initial_prompt="old"):
        self._current_query = initial_query
        self._system_prompt = initial_prompt
        self._prompt_builder = prompt_builder
        self.build_calls = 0
        self.build_seen_query = None
        self.state = FakeState([])

    def _build_sys_prompt(self):
        self.build_calls += 1
        self.build_seen_query = self._current_query
        if self._prompt_builder is not None:
            return self._prompt_builder()
        return f"prompt-for[{self._current_query}]"


def _make_next(events):
    """构造 next_handler：被调用时返回一个产出 events 的异步生成器。"""
    def _call():
        async def _gen():
            for e in events:
                yield e
        return _gen()
    return _call


def _run_on_reply(mw, agent, inputs, events=("e1", "e2")):
    """驱动 on_reply 异步生成器，返回收集到的事件列表。"""
    async def _drive():
        out = []
        async for ev in mw.on_reply(agent, {"inputs": inputs}, _make_next(list(events))):
            out.append(ev)
        return out
    return asyncio.run(_drive())


# ---------------------------------------------------------------- 1. 核心行为

def test_on_reply_sets_current_query_and_rebuilds_prompt():
    agent = FakeAgent(initial_query="stale", initial_prompt="old")
    mw = ExperienceInjectionMiddleware()
    out = _run_on_reply(mw, agent, FakeMsg("今天天气如何"))
    assert agent._current_query == "今天天气如何"
    assert agent.build_calls == 1
    assert agent._system_prompt == "prompt-for[今天天气如何]"
    assert out == ["e1", "e2"], "事件必须原样透传，一个不丢"


def test_rebuild_sees_fresh_query_not_stale():
    """时序核心：重建时读到的必须是本轮 query，不是上一轮残留。"""
    agent = FakeAgent(initial_query="上一轮的问题")
    mw = ExperienceInjectionMiddleware()
    _run_on_reply(mw, agent, FakeMsg("这一轮的问题"))
    assert agent.build_seen_query == "这一轮的问题", (
        "_build_sys_prompt 必须在本轮 _current_query 赋值之后调用，否则经验块错配"
    )


def test_extracts_query_from_msg_list():
    agent = FakeAgent()
    mw = ExperienceInjectionMiddleware()
    _run_on_reply(mw, agent, [FakeMsg("第一条"), FakeMsg("最后一条有效")])
    assert agent._current_query == "最后一条有效"


def test_extracts_query_from_block_list_content():
    agent = FakeAgent()
    mw = ExperienceInjectionMiddleware()
    blocks = [{"type": "text", "text": "块"}, {"type": "image"}, {"type": "text", "text": "文本"}]
    _run_on_reply(mw, agent, FakeMsg(blocks))
    assert agent._current_query == "块文本"


def test_none_inputs_keeps_previous_query_but_still_rebuilds():
    """resumption 事件（inputs=None）不得误清空上一轮 query，但仍重建 prompt。"""
    agent = FakeAgent(initial_query="上一轮")
    mw = ExperienceInjectionMiddleware()
    _run_on_reply(mw, agent, None)
    assert agent._current_query == "上一轮", "inputs=None 时不得把 query 清空"
    assert agent.build_calls == 1


# ---------------------------------------------------------------- 2. 安全降级

def test_rebuild_failure_does_not_break_reply():
    """_build_sys_prompt 抛异常：降级沿用旧 prompt，reply 事件照常透传。"""
    def boom():
        raise RuntimeError("prompt build exploded")
    agent = FakeAgent(prompt_builder=boom, initial_prompt="keep-me")
    mw = ExperienceInjectionMiddleware()
    out = _run_on_reply(mw, agent, FakeMsg("问题"))
    assert out == ["e1", "e2"], "重建失败绝不能吞掉 reply 事件"
    assert agent._system_prompt == "keep-me", "重建失败应沿用旧 prompt"


# ---------------------------------------------------------------- 3. 决策模型无关（反证）

def test_no_judge_dependency_on_bare_agent():
    """反证：agent 上没有任何判官/决策模型/预取属性，经验注入仍成立。

    决策模型依赖铁律要求核心路径不得以决策模型为前置。本 middleware 若哪天偷偷
    碰了判官属性，这条会在裸 agent 上直接 AttributeError 而失败。
    """
    agent = FakeAgent()  # 只有 _current_query/_system_prompt/_build_sys_prompt/state
    assert not hasattr(agent, "judge")
    assert not hasattr(agent, "_start_judge_prefetch")
    mw = ExperienceInjectionMiddleware()
    out = _run_on_reply(mw, agent, FakeMsg("问题"))
    assert out == ["e1", "e2"]
    assert agent._current_query == "问题"


def test_middleware_source_references_no_judge_or_prefetch():
    """结构反证：on_reply 源码不得出现判官/预取/模型调用符号。"""
    tree = ast.parse(AGENT.read_text(encoding="utf-8"))
    on_reply_src = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ExperienceInjectionMiddleware":
            for sub in node.body:
                if getattr(sub, "name", "") == "on_reply":
                    on_reply_src = ast.get_source_segment(
                        AGENT.read_text(encoding="utf-8"), sub)
    assert on_reply_src is not None, "找不到 on_reply 源码"
    for banned in ("judge", "prefetch", "_start_judge", "decision", "判官", "预取"):
        assert banned not in on_reply_src, (
            f"on_reply 出现决策模型/预取相关符号 {banned!r}，违反决策模型依赖铁律"
        )


# ---------------------------------------------------------------- 4. 分链隔离

def test_only_on_reply_is_implemented():
    mw = ExperienceInjectionMiddleware()
    assert mw.is_implemented("on_reply") is True
    assert mw.is_implemented("on_reasoning") is False
    assert mw.is_implemented("on_acting") is False
    assert mw.is_implemented("on_model_call") is False
    assert mw.is_implemented("on_system_prompt") is False


# ---------------------------------------------------------------- 5. 时序契约（AST）

def _on_reply_body():
    tree = ast.parse(AGENT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ExperienceInjectionMiddleware":
            for sub in node.body:
                if isinstance(sub, (ast.AsyncFunctionDef, ast.FunctionDef)) \
                        and sub.name == "on_reply":
                    return sub
    raise AssertionError("找不到 ExperienceInjectionMiddleware.on_reply")


def _assigned_before(body, target, anchor):
    """target 属性赋值必须发生在调用 anchor 之前（按源码行号比先后）。"""
    pos_target = None
    pos_anchor = None
    for node in ast.walk(body):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Attribute) and t.attr == target:
                    if pos_target is None or node.lineno < pos_target:
                        pos_target = node.lineno
        if isinstance(node, ast.Call):
            f = node.func
            name = getattr(f, "attr", None) or getattr(f, "id", None)
            if name == anchor:
                if pos_anchor is None or node.lineno < pos_anchor:
                    pos_anchor = node.lineno
    assert pos_target is not None, f"on_reply 里没有给 {target} 赋值"
    assert pos_anchor is not None, f"on_reply 里没调用 {anchor}"
    return pos_target < pos_anchor


def test_timing_contract_query_set_before_rebuild():
    body = _on_reply_body()
    assert _assigned_before(body, "_current_query", "_build_sys_prompt"), (
        "_build_sys_prompt 必须在 _current_query 赋值之后调用，"
        "否则经验块用的是上一轮的问题（AGENTS.md 陷阱5）"
    )


def test_timing_contract_rebuild_is_wrapped_in_try():
    """重建必须包在 try 里：失败只能降级沿用旧 prompt，不能把整轮问答带崩。"""
    body = _on_reply_body()
    has_try = any(isinstance(n, ast.Try) for n in ast.walk(body)
                  if any(isinstance(c, ast.Call)
                         and (getattr(c.func, "attr", "") == "_build_sys_prompt")
                         for c in ast.walk(n)))
    assert has_try, "_build_sys_prompt 调用必须包在 try 里"


# ---------------------------------------------------------------- 6. helper 单测

def test_msg_to_text_variants():
    assert _msg_to_text(FakeMsg("纯文本")) == "纯文本"
    assert _msg_to_text(FakeMsg([{"type": "text", "text": "a"}, {"type": "image"}])) == "a"

    class WithGetter:
        def get_text_content(self):
            return "来自getter"
    assert _msg_to_text(WithGetter()) == "来自getter"
    assert _msg_to_text(object()) == ""


def test_extract_query_text_none_and_empty():
    assert _extract_query_text(None) is None
    assert _extract_query_text([FakeMsg(""), FakeMsg("")]) is None
    assert _extract_query_text("不是Msg") is None
    assert _extract_query_text(FakeMsg("有内容")) == "有内容"