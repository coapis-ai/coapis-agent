# -*- coding: utf-8 -*-
"""计划的本轮归属：旧计划不许替新任务放行，也不许被新任务的证据勾掉步骤。

2026-11-29 企微真流量：同一个会话里连着问几件不相干的事，上一轮的计划跨轮
活了下来——本轮的 shell 被它的授权域免批放行，自动收口还把「读取服务运行
状态与配置」勾成了已完成。这里锁死三件事：

1. 新话题不继承旧计划（确认 / 继续这类回应才续跑）；
2. 计划只在对它有归属的那一轮里生效；
3. 记忆检索有硬预算，超时就不注入，不许拖慢首字。
"""
import asyncio
from types import SimpleNamespace

import pytest
from coapis.compat.plan import InMemoryPlanStorage, PlanNotebook, SubTask

from coapis.agents.react_agent import (
    CoApisAgent,
    _memory_retrieval_timeout_seconds,
)
from coapis.plan.lifecycle import (
    adopt_resumed_plan,
    claim_plan_for_turn,
    current_plan_for_turn,
    mark_plan_turn_now,
    plan_resume_allowed,
    request_is_new_topic,
    restore_notebook_state,
    wrap_plan_creation,
)


NEW_TASK = "请分析一下本项目的记忆和上下文机制，重点看注入链路"

# 会话里存下来的就是这副样子：``state_dict()`` 顶层只有 storage 与
# current_plan，计划本本（state/name）在 current_plan 底下。
OLD_PLAN = {
    "storage": {"plans": {}},
    "current_plan": {"name": "排查服务器负载高", "state": "in_progress"},
}


# ------------------------------------------------------------------ 话题尺子
def test_short_reply_is_not_a_new_topic():
    """确认、答复提问这类短回应，算上一轮的延续。"""
    for text in ("确认", "跑吧", "好的，就按这个来", "继续", "2", "第一个"):
        assert request_is_new_topic(text) is False, text


def test_a_fresh_request_is_a_new_topic():
    assert request_is_new_topic(NEW_TASK) is True


def test_short_task_request_is_still_a_new_topic():
    """真流量里被劫持的那句只有 18 个字：只看长度的尺子拦不住它。"""
    for text in ("请分析后端日志里的报错原因", "帮我看看磁盘为什么满了", NEW_TASK):
        assert request_is_new_topic(text) is True, text


def test_task_verb_beats_a_polite_word():
    """长句里混着「好」「可以」，也不能被当成答复。"""
    assert request_is_new_topic("正好，帮我看看磁盘是什么问题") is True


def test_long_reply_with_continuation_words_is_not_new_topic():
    text = "继续刚才的排查，但第二步先备份配置文件再动服务进程"
    assert request_is_new_topic(text) is False


def test_empty_text_is_not_a_new_topic():
    assert request_is_new_topic("") is False


# ------------------------------------------------------------------ 恢复闸门
def test_new_topic_does_not_inherit_the_old_plan():
    assert plan_resume_allowed(OLD_PLAN, NEW_TASK) == (False, "new_topic")


def test_confirmation_resumes_the_plan():
    assert plan_resume_allowed(OLD_PLAN, "确认") == (True, "continuation")


def test_finished_plan_is_never_resumed():
    done = {"current_plan": {"name": "排查服务器负载高", "state": "done"}}
    ok, why = plan_resume_allowed(done, "继续")
    assert ok is False
    assert why == "state=done"


def test_nothing_saved_means_nothing_to_resume():
    assert plan_resume_allowed(None, "继续")[0] is False
    assert plan_resume_allowed(
        {"storage": {"plans": {}}, "current_plan": None},
        "继续",
    )[0] is False


def test_pending_confirmation_resumes_even_after_a_long_reply():
    """上一轮在等确认时，用户说多长都是在答复这次确认。"""
    ok, why = plan_resume_allowed(
        OLD_PLAN,
        "确认执行，不过记得先把 /apps/ai/coapis 下的备份文件挪走再重启容器",
        awaiting_confirmation=True,
    )
    assert ok is True
    assert why == "awaiting_confirmation"


# ------------------------------------------------------------------ 本轮章
def _steps():
    return [
        SimpleNamespace(
            name="读取服务运行状态与配置",
            state="in_progress",
            outcome=None,
            finished_at=None,
        ),
    ]


def _notebook(turn):
    plan = SimpleNamespace(subtasks=_steps())
    notebook = SimpleNamespace(current_plan=plan)
    mark_plan_turn_now(notebook, turn)
    return notebook, plan


def test_plan_without_a_claim_is_not_this_turn():
    """没盖章的计划（来路不明）本轮一律当没有。"""
    notebook, _plan = _notebook(3)
    assert current_plan_for_turn(notebook) is None


def test_a_claim_only_counts_in_the_turn_it_was_made():
    notebook, plan = _notebook(3)
    assert claim_plan_for_turn(notebook, plan, 3) == 3
    assert current_plan_for_turn(notebook) is plan
    mark_plan_turn_now(notebook, 4)          # 下一轮
    assert current_plan_for_turn(notebook) is None


def test_adopt_resumed_plan_claims_once():
    """续跑的计划认领一次就够，后面几轮不能靠它反复续命。"""
    notebook, plan = _notebook(2)
    assert adopt_resumed_plan(notebook, 2) == 2
    assert current_plan_for_turn(notebook) is plan
    mark_plan_turn_now(notebook, 3)
    assert adopt_resumed_plan(notebook, 3) is None
    assert current_plan_for_turn(notebook) is None


@pytest.mark.asyncio
async def test_plan_made_by_the_model_is_claimed_too():
    """模型自己调 create_plan 建的那条路也得盖章，否则授权域认不出它。"""
    notebook = PlanNotebook(storage=InMemoryPlanStorage())
    assert wrap_plan_creation(notebook) is True
    assert wrap_plan_creation(notebook) is False   # 只包一次
    mark_plan_turn_now(notebook, 2)
    await notebook.create_plan(
        name="分析后端日志",
        description="按时间倒序看最近的报错",
        expected_outcome="定位报错来源",
        subtasks=[
            SubTask(
                name="读日志",
                description="读最近的报错日志",
                expected_outcome="拿到报错行",
            ),
        ],
    )
    assert current_plan_for_turn(notebook) is notebook.current_plan
    # 工具箱的 schema 靠函数文档生成，包装不能把它弄丢。
    assert notebook.create_plan.__doc__


# ------------------------------------------------------------------ 收口
@pytest.mark.asyncio
async def test_closeout_never_ticks_another_turns_plan():
    """反证：本轮的工具证据不许勾掉别的轮次的步骤。"""
    agent = CoApisAgent.__new__(CoApisAgent)
    agent._turn_tool_calls = [("查记忆链路", "run_command", {}, "无关输出")]
    agent._plan_closeout_done = False
    notebook, plan = _notebook(5)
    claim_plan_for_turn(notebook, plan, 4)      # 计划属于第 4 轮
    agent.plan_notebook = notebook
    await agent._closeout_plan_progress()
    assert plan.subtasks[0].state == "in_progress"
    assert plan.subtasks[0].outcome is None


# ------------------------------------------------------------------ 授权域
def _scope_agent(notebook):
    agent = CoApisAgent.__new__(CoApisAgent)
    agent._request_context = {"session_id": "s-1"}
    agent.plan_notebook = notebook
    return agent


@pytest.mark.asyncio
async def test_scope_grants_nothing_to_another_turns_plan(monkeypatch):
    import coapis.plan.scope as scope_mod

    seen = []
    monkeypatch.setattr(
        scope_mod,
        "sync_session_scope",
        lambda *args, **kwargs: seen.append(args) or ("allowed", ""),
    )
    notebook, plan = _notebook(7)
    plan.description = "请分析后端日志"
    claim_plan_for_turn(notebook, plan, 6)      # 上一轮的计划
    await _scope_agent(notebook)._sync_plan_scope()
    assert seen, "同步授权时应当被调用一次"
    assert seen[0][1] is None, "不属于本轮的计划不该带来任何授权"


@pytest.mark.asyncio
async def test_scope_grants_this_turns_plan(monkeypatch):
    import coapis.plan.scope as scope_mod

    seen = []
    monkeypatch.setattr(
        scope_mod,
        "sync_session_scope",
        lambda *args, **kwargs: seen.append(args) or ("allowed", ""),
    )
    notebook, plan = _notebook(7)
    plan.description = "请分析后端日志"
    claim_plan_for_turn(notebook, plan, 7)
    await _scope_agent(notebook)._sync_plan_scope()
    assert seen and seen[0][1] is plan


# ------------------------------------------------------------------ 记忆预算
def test_retrieval_timeout_knob(monkeypatch):
    monkeypatch.setenv("COAPIS_MEMORY_RETRIEVAL_TIMEOUT_SECONDS", "3")
    assert _memory_retrieval_timeout_seconds() == 3.0
    monkeypatch.setenv("COAPIS_MEMORY_RETRIEVAL_TIMEOUT_SECONDS", "0")
    assert _memory_retrieval_timeout_seconds() == 8.0
    monkeypatch.setenv("COAPIS_MEMORY_RETRIEVAL_TIMEOUT_SECONDS", "不合法")
    assert _memory_retrieval_timeout_seconds() == 8.0


@pytest.mark.asyncio
async def test_slow_memory_retrieval_does_not_hold_the_turn(monkeypatch):
    """检索卡住时宁可这一轮不带记忆，也不能让用户干等。"""
    monkeypatch.setenv("COAPIS_MEMORY_RETRIEVAL_TIMEOUT_SECONDS", "0.05")

    class _Slow:
        async def memory_search(self, **kwargs):
            await asyncio.sleep(30)
            return [{"content": "不该出现在提示词里的记忆"}]

    stub = SimpleNamespace(memory_manager=_Slow(), session_id="s-1")
    assert await CoApisAgent._async_reme_search(stub, "问题") == []
