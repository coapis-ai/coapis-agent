# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""轮初置进行 + 轮末收口补勾（2026-11-28 用户拍板 B 方案）。

锁四件事：
1. 前置计划建好时，第一步就是 in_progress（不留全灰点的第一眼）；
2. 轮末收口只在"本轮有真实执行类工具"时补勾，且每轮最多一步；
3. 补勾的 outcome 必须带"系统收口"字样——用户悬停卡片能分清
   勾是模型打的还是系统兜的；
4. 收口发生在 reply() 返回之前，runner 的 turn_plan_snapshot 才看得见。
"""
import ast
import asyncio
import inspect
from types import SimpleNamespace

from coapis.agents.react_agent import CoApisAgent
from coapis.plan import compose as compose_mod

from coapis.plan.lifecycle import claim_plan_for_turn, mark_plan_turn_now


def _agent(turn_calls, subtasks):
    """最小可调用体：只装收口用到的那几个属性。"""
    agent = CoApisAgent.__new__(CoApisAgent)
    agent._turn_tool_calls = list(turn_calls)
    agent._plan_closeout_done = False
    steps = [
        SimpleNamespace(
            name=f"步骤{i}",
            state=st,
            outcome=None,
            finished_at=None,
        )
        for i, st in enumerate(subtasks)
    ]
    plan = SimpleNamespace(subtasks=steps)
    agent.plan_notebook = SimpleNamespace(current_plan=plan)
    # 本轮的计划要盖章，收口才认它——与运行时同一条尺子。
    mark_plan_turn_now(agent.plan_notebook, 1)
    claim_plan_for_turn(agent.plan_notebook, plan, 1)
    return agent, steps


def test_closeout_marks_first_unfinished_step():
    agent, steps = _agent(
        ["execute_shell_command", "write_file"],
        ["in_progress", "todo", "todo"],
    )
    asyncio.run(agent._closeout_plan_progress())
    assert steps[0].state == "done"
    assert "系统收口" in (steps[0].outcome or "")
    assert steps[0].finished_at
    # 每轮最多一步：其余保持原样，不许连坐
    assert steps[1].state == "todo" and steps[2].state == "todo"


def test_closeout_skips_without_real_tool_calls():
    for calls in ([], ["view_subtasks", "finish_subtask"], ["finish_plan"]):
        agent, steps = _agent(calls, ["in_progress", "todo"])
        asyncio.run(agent._closeout_plan_progress())
        assert steps[0].state == "in_progress", calls
        assert steps[0].outcome is None, calls


def test_closeout_fires_once_per_turn():
    agent, steps = _agent(["execute_shell_command"], ["todo", "todo"])
    asyncio.run(agent._closeout_plan_progress())
    asyncio.run(agent._closeout_plan_progress())
    assert steps[0].state == "done"
    assert steps[1].state == "todo"


def test_closeout_skips_steps_done_by_model():
    agent, steps = _agent(["execute_shell_command"], ["done", "in_progress", "todo"])
    steps[0].outcome = "模型自己写的结果"
    asyncio.run(agent._closeout_plan_progress())
    assert steps[0].outcome == "模型自己写的结果"
    assert steps[1].state == "done" and "系统收口" in steps[1].outcome
    assert steps[2].state == "todo"


def test_closeout_no_plan_is_noop():
    agent, _ = _agent(["execute_shell_command"], ["todo"])
    agent.plan_notebook = SimpleNamespace(current_plan=None)
    asyncio.run(agent._closeout_plan_progress())  # 不许炸


def test_closeout_all_done_is_noop():
    agent, steps = _agent(["execute_shell_command"], ["done", "done"])
    asyncio.run(agent._closeout_plan_progress())
    assert all(s.state == "done" for s in steps)
    assert all("系统收口" not in (s.outcome or "") for s in steps)


def test_front_plan_marks_first_step_in_progress(monkeypatch):
    """前置计划建好时第一步就 in_progress（A 方案）。"""

    async def fake_steps(goal, chat_model, max_steps=5, **kw):
        return [
            {"name": "查", "description": "d1", "expected_outcome": "e1"},
            {"name": "写", "description": "d2", "expected_outcome": "e2"},
        ]

    monkeypatch.setattr(compose_mod, "compose_plan_steps", fake_steps)

    agent = CoApisAgent.__new__(CoApisAgent)
    agent._plan_compose_attempts = []
    captured = {}

    class _NB:
        hints = []
        notes = []
        current_plan = None

        async def create_plan(self, name, description, expected_outcome, subtasks):
            captured["subtasks"] = subtasks

    agent.plan_notebook = _NB()
    ok = asyncio.run(agent._compose_front_plan("做个调研报告"))
    assert ok is True
    subs = captured["subtasks"]
    assert subs[0].state == "in_progress"
    assert all(s.state == "todo" for s in subs[1:])


def test_reply_calls_closeout_before_return():
    """时序契约：收口必须在 reply 返回前——runner 在那之后才算快照。"""
    import textwrap

    src = textwrap.dedent(inspect.getsource(CoApisAgent.reply))
    tree = ast.parse(src)
    closeout_line = None
    return_line = None
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_closeout_plan_progress"
        ):
            closeout_line = node.lineno
        if isinstance(node, ast.Return):
            return_line = max(return_line or 0, node.lineno)
    assert closeout_line is not None, "reply() 里没有调用 _closeout_plan_progress"
    assert return_line is not None
    assert closeout_line < return_line, "收口必须发生在 reply 返回之前"


def test_closeout_prefers_notebook_channel():
    """2026-12-08 进度卡收尾修复：收口必须走 notebook 正规通道。

    手改 target.state/.outcome 会绕过 notebook._trigger_plan_change_hooks()，
    runner._on_plan_change 不触发 → 不落盘不广播 → 前端进度条停在上一次落盘
    的旧状态。notebook 有 finish_subtask 时必须用它，且不得再直写 state。
    """
    agent, steps = _agent(
        ["execute_shell_command"],
        ["in_progress", "todo"],
    )
    calls = []

    async def fake_finish(idx, outcome):
        calls.append((idx, outcome))
        steps[idx].state = "done"
        steps[idx].outcome = outcome

    agent.plan_notebook.finish_subtask = fake_finish
    asyncio.run(agent._closeout_plan_progress())
    assert calls, "收口没走 notebook.finish_subtask 正规通道"
    assert calls[0][0] == 0
    assert "系统收口" in calls[0][1]
    # 正规通道成功后不得再直写（避免双重记账）
    assert steps[1].state == "todo"
