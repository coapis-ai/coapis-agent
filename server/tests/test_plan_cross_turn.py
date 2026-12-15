"""计划本跨轮持久化/恢复的回归测试（2026-11-20）。

背景：agentscope 的 ``ReActAgent`` 把 ``plan_notebook`` 当普通属性挂着，没有
``register_state``，所以 ``agent.state_dict()`` / ``load_session_state`` 都不会
带上它。实测 32 个会话文件里 ``current_plan`` 全是 None —— 计划只在单轮内存里
活着。用户回复"确认"的那一轮拿不到计划，模型把三步全跑完，``finish_plan`` 仍
报 "There is no plan to finish"，前端卡片永远停在 0/3。

这里锁两件事：
1. ``notebook_state_payload`` / ``restore_notebook_state`` 能落盘并装回计划；
2. runner 真的把这两个函数接进了主链（防止以后重构把接线弄丢）。
"""

from __future__ import annotations

import copy
import io
import os

import pytest
from coapis.compat.plan import (
    InMemoryPlanStorage,
    Plan,
    PlanNotebook,
    SubTask,
)

from coapis.plan.hints import SimplePlanToHint
from coapis.plan.lifecycle import (
    current_plan_for_turn,
    notebook_state_payload,
    plan_resume_allowed,
    restore_notebook_state,
)


def _sub(name: str) -> SubTask:
    return SubTask(name=name, description="do it", expected_outcome="done")


async def _make_notebook() -> PlanNotebook:
    nb = PlanNotebook(storage=InMemoryPlanStorage())
    await nb.create_plan(
        name="跨轮计划",
        description="验证计划能跨轮恢复",
        expected_outcome="产出三个文件",
        subtasks=[_sub("步骤一"), _sub("步骤二"), _sub("步骤三")],
    )
    return nb


# ---------------------------------------------------------------- 落盘侧


def test_payload_empty_when_nothing_to_save() -> None:
    assert notebook_state_payload(None) == {}


async def test_payload_carries_current_plan() -> None:
    nb = await _make_notebook()
    payload = notebook_state_payload(nb)
    assert isinstance(payload, dict)
    current = payload.get("current_plan")
    assert isinstance(current, dict)
    assert current["name"] == "跨轮计划"
    assert current["state"] in ("todo", "in_progress")
    assert len(current.get("subtasks") or []) == 3


# ---------------------------------------------------------------- 恢复侧


@pytest.mark.parametrize(
    "saved",
    [
        None,
        {},
        "not-a-dict",
        {"current_plan": None},
        {"current_plan": {"name": "x", "state": "done"}},
        {"current_plan": {"name": "x", "state": "abandoned"}},
    ],
)
def test_restore_rejects_nothing_to_resume(saved) -> None:
    assert restore_notebook_state(PlanNotebook(), saved) is False


def test_restore_rejects_broken_notebook() -> None:
    assert restore_notebook_state(None, {"current_plan": {"state": "todo"}}) is False


async def test_restore_brings_the_plan_back() -> None:
    nb = await _make_notebook()
    saved = copy.deepcopy(notebook_state_payload(nb))

    fresh = PlanNotebook(storage=InMemoryPlanStorage())
    assert fresh.current_plan is None
    assert restore_notebook_state(fresh, saved) is True
    assert fresh.current_plan is not None
    assert fresh.current_plan.name == "跨轮计划"
    assert len(fresh.current_plan.subtasks or []) == 3


async def test_restored_plan_accepts_plan_tool_calls() -> None:
    """恢复出来的计划必须还能被计划工具操作——这才是"确认"那一轮真正要的。"""
    nb = await _make_notebook()
    saved = copy.deepcopy(notebook_state_payload(nb))

    fresh = PlanNotebook(storage=InMemoryPlanStorage())
    assert restore_notebook_state(fresh, saved) is True

    # 恢复前这些调用只会得到 "There is no plan"。
    # 注意 SDK 的签名是 ``update_subtask_state(subtask_idx: int, state)``，
    # 且要求按顺序推进（上一步没 done 就不许动下一步）。
    upd = await fresh.update_subtask_state(0, "in_progress")
    assert "There is no plan" not in str(getattr(upd, "content", upd))
    assert fresh.current_plan.subtasks[0].state == "in_progress"

    fin = await fresh.finish_plan(state="done", outcome="三个文件已产出")
    assert "no plan" not in str(getattr(fin, "content", fin)).lower()
    assert fresh.current_plan is None


# ---------------------------------------------------------------- 主链接线


def test_runner_wires_persist_and_restore() -> None:
    """runner 里两处接线不能被人重构掉（删一行这里就红）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.normpath(
        os.path.join(here, "..", "coapis", "app", "runner", "runner.py"),
    )
    src = io.open(path, encoding="utf-8").read()
    assert "_persist_finished_plans(_finished_plan_snapshots(nb))" in src
    assert "_persist_notebook(nb)" in src
    assert "def _persist_notebook(" in src
    # 恢复前必须先过闸：另起一件事时不继承上一轮的计划。
    # 无条件继承曾被实测证明有害——旧计划的授权域会替新任务放行工具，
    # 收口还会把不相干的步骤勾成已完成。
    assert "plan_resume_allowed(" in src
    assert "_resume_ok and restore_notebook_state(" in src
    # 簿记工具必须在恢复后补配，否则这一轮调 update_subtask_state 会
    # FunctionNotFoundError，卡片步骤永远 0/3。
    assert '_equip("restored plan")' in src


def test_runner_clears_zombie_plan_when_not_resuming() -> None:
    """2026-12-15 计划僵尸断根回归。

    本文件旧 docstring「load_session_state 不会带上 plan_notebook」已被实测
    证伪：``StateModule.__setattr__`` 会把 StateModule 型属性自动登记进
    ``_module_dict``，``load_state_dict`` 再把它装回。所以
    ``load_session_state(agent=agent)`` 会无条件恢复上一轮 current_plan——
    即便 runner 门禁 ``plan_resume_allowed`` 判"不续"。僵尸计划（步骤全 done
    但 finish_plan 从未调用）若不被清掉，会被 ``adopt_resumed_plan`` 认领并发
    出 at_the_end 提示污染新话题（2026-12-09 科技新闻僵尸挂了 6 天）。

    断根：门禁判"不续"后显式把 current_plan 置 None。这里锁住该清除逻辑在位。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.normpath(
        os.path.join(here, "..", "coapis", "app", "runner", "runner.py"),
    )
    src = io.open(path, encoding="utf-8").read()
    # 门禁判"不续"时清除 current_plan 的断根逻辑必须在（删了就红）。
    assert "清除越门恢复的旧计划" in src
    assert "plan_notebook.current_plan = None" in src


async def test_zombie_at_the_end_hint_suppressed_after_gate_clear() -> None:
    """运行时级僵尸回归：区分力验证"断根"真的能消掉僵尸提示。

    复现 2026-12-15 事故链路：一个"子任务全 done、但 finish_plan 从未调用、
    plan.state 仍是 todo"的僵尸计划被序列化落盘；下一轮是全新话题（PDF 解析），
    门禁 ``plan_resume_allowed`` 判"不续"。可 ``load_session_state`` 的
    ``agent.load_state_dict`` 不走任何门禁，会把僵尸 ``current_plan`` 越门装回
    ——装回的瞬间 ``get_current_hint`` 就会发出 at_the_end 提示（"Call
    'finish_plan'…"），污染新话题的模型。runner 的断根是判"不续"后把
    ``current_plan`` 置 None；本测试锁住"清除后僵尸提示消失、且确认路径不被误杀"。
    """
    hint_gen = SimplePlanToHint()
    nb = PlanNotebook(plan_to_hint=hint_gen, storage=InMemoryPlanStorage())
    hint_gen.bind_notebook(nb)

    # 僵尸：两个子任务全 done，但 plan.state 仍是 todo（finish_plan 从未调用）。
    plan = Plan(
        name="帮我搜索一下今天的科技新闻",
        description="搜索并整理当日科技新闻",
        expected_outcome="产出一份新闻摘要",
        state="todo",
        subtasks=[
            SubTask(name="搜索新闻", description="d", expected_outcome="e",
                    state="done"),
            SubTask(name="整理摘要", description="d", expected_outcome="e",
                    state="done"),
        ],
    )
    nb.current_plan = plan

    # 序列化落盘（与 runner 的 _persist 同一条路）。
    saved = notebook_state_payload(nb)
    assert saved.get("current_plan", {}).get("state") == "todo"

    # 门禁对全新话题判"不续"（与 runner 同一把尺子）。
    resume_ok, _why = plan_resume_allowed(saved, "帮我解析一下这个PDF文件讲了什么")
    assert resume_ok is False

    # 模拟越门：新建的计划本经 load_state_dict 把僵尸装了回来（load_session_state
    # 走的正是这条无门禁的路）。装回的当下僵尸提示必须真的会发出来——这是区分力。
    nb2 = PlanNotebook(plan_to_hint=hint_gen, storage=InMemoryPlanStorage())
    hint_gen.bind_notebook(nb2)
    nb2.load_state_dict(saved, strict=False)
    assert nb2.current_plan is not None, "僵尸应能越门装回（绕过正是根因）"

    hint_before = await nb2.get_current_hint()
    assert hint_before is not None
    assert "finish_plan" in str(getattr(hint_before, "content", hint_before))

    # runner 的断根：判"不续"且 current_plan 非空 → 置 None。
    resume_ok, _why = plan_resume_allowed(saved, "帮我解析一下这个PDF文件讲了什么")
    assert resume_ok is False
    if not resume_ok and getattr(nb2, "current_plan", None) is not None:
        nb2.current_plan = None

    # 清除后：僵尸的 at_the_end 提示消失，current_plan_for_turn 也判"没有计划"。
    hint_after = await nb2.get_current_hint()
    assert hint_after is None or "finish_plan" not in str(
        getattr(hint_after, "content", hint_after),
    )
    assert current_plan_for_turn(nb2) is None

    # 反证：确认/继续路径必须照常放行，计划不被误杀（断根不能误伤跨轮恢复）。
    confirm_ok, _why = plan_resume_allowed(saved, "确认")
    assert confirm_ok is True
