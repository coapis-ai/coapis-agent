# -*- coding: utf-8 -*-
"""B4 工作项 4：native 侧注入时序契约（把 v1 AST 时序测试延续过来）.

v1 契约测试在 test_memory_prompt_refresh_timing.py（react_agent.py 的
reply()）。native 轨不覆写 reply，等价时序由
ExperienceInjectionMiddleware.on_reply 承接（AGENTS.md 陷阱 5 的 native
对位）：必须**先**把本轮 query 放进 ``_current_query``，**再**重建
``_system_prompt``，最后才放行 reasoning——否则经验块与问题错位。

三把锁：
1. AST 行号序：_current_query 赋值 < _build_sys_prompt 调用 < next_handler；
2. 运行时时序：on_reply 真的在放行前完成备料；
3. 失败不断链：重建炸了沿用旧 prompt，reply 事件原样通过。
"""
import ast
from pathlib import Path

import pytest
from agentscope.message import Msg, TextBlock


def user_msg(text):
    return Msg(name="user", content=[TextBlock(type="text", text=text)],
               role="user")

from coapis.agents.native_agent import (
    ExperienceInjectionMiddleware,
    _extract_query_text,
)

NATIVE_AGENT = (
    Path(__file__).resolve().parents[1] / "coapis" / "agents"
    / "native_agent.py"
)


def _on_reply_node():
    tree = ast.parse(NATIVE_AGENT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == (
            "ExperienceInjectionMiddleware"
        ):
            for sub in node.body:
                if getattr(sub, "name", "") == "on_reply":
                    return sub
    raise AssertionError("找不到 ExperienceInjectionMiddleware.on_reply")


def _first_positions(body):
    """取三个锚点各自最早出现的行号（赋值/调用各一次即够）."""
    pos_query = pos_build = pos_next = None
    for node in ast.walk(body):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if (
                    isinstance(t, ast.Attribute)
                    and t.attr == "_current_query"
                    and (pos_query is None or node.lineno < pos_query)
                ):
                    pos_query = node.lineno
        if isinstance(node, ast.Call):
            f = node.func
            name = getattr(f, "attr", None) or getattr(f, "id", None)
            if name == "_build_sys_prompt":
                if pos_build is None or node.lineno < pos_build:
                    pos_build = node.lineno
            if name == "next_handler":
                if pos_next is None or node.lineno < pos_next:
                    pos_next = node.lineno
    return pos_query, pos_build, pos_next


def test_ast_order_query_before_build_before_next():
    pos_query, pos_build, pos_next = _first_positions(_on_reply_node())
    assert pos_query is not None, "on_reply 没设 _current_query"
    assert pos_build is not None, "on_reply 没调 _build_sys_prompt"
    assert pos_next is not None, "on_reply 没调 next_handler"
    assert pos_query < pos_build, (
        "_current_query 赋值必须先于 prompt 重建（AGENTS.md 陷阱5）"
    )
    assert pos_build < pos_next, "prompt 重建必须先于放行 reasoning"


def _fake_agent(build_result="sys-prompt", build_exc=None):
    class A:
        _current_query = ""
        _system_prompt = "old"

        def _build_sys_prompt(self):
            if build_exc is not None:
                raise build_exc
            return build_result

    return A()


async def _drive(mw, agent, inputs):
    async def next_handler():
        yield "evt1"
        yield "evt2"

    return [e async for e in mw.on_reply(agent, {"inputs": inputs},
                                         next_handler)]


@pytest.mark.asyncio
async def test_runtime_order_query_set_before_next():
    """运行时：放行前 _current_query 已是本轮问题、prompt 已重建."""
    seen = {}

    class A:
        _current_query = ""
        _system_prompt = "old"

        def _build_sys_prompt(self):
            seen["query_at_build"] = self._current_query
            return "new"

    mw = ExperienceInjectionMiddleware()
    msg = user_msg("帮我查天气")
    events = await _drive(mw, A(), [msg])
    assert events == ["evt1", "evt2"]
    assert seen["query_at_build"] == "帮我查天气"


@pytest.mark.asyncio
async def test_build_failure_keeps_reply_alive():
    """重建炸了 → 沿用旧 prompt，事件原样通过（不断链）."""
    agent = _fake_agent(build_exc=RuntimeError("boom"))
    mw = ExperienceInjectionMiddleware()
    events = await _drive(mw, agent, [user_msg("hi")])
    assert events == ["evt1", "evt2"]
    assert agent._system_prompt == "old"


@pytest.mark.asyncio
async def test_unextractable_inputs_keep_previous_query():
    """提取不出文本（resumption 事件）→ 保持上一轮 query，不得清空."""
    agent = _fake_agent()
    agent._current_query = "上一轮问题"
    mw = ExperienceInjectionMiddleware()
    events = await _drive(mw, agent, None)
    assert events == ["evt1", "evt2"]
    assert agent._current_query == "上一轮问题"


def test_extract_query_text_none_preserves_contract():
    assert _extract_query_text(None) is None
    assert _extract_query_text([]) is None