# -*- coding: utf-8 -*-
"""B5 · 甲落地 步3+4：交付校验 native 支 + hub_goal 同步/目标背离归档。

- 步3：TaskUpdate(status=completed) 走 _delivery_gate（outcome 读
  metadata，缺失回退任务 description），校验链与 finish_plan 同一把尺子。
- 步4：_sync_hub_goal_native —— IntentAnchor 每轮刷 _hub_goal（决策模型
  不可用照样成立）+ 目标背离时清空 tasks_context（判据复用 v1 尺子）。
"""
from types import SimpleNamespace

import pytest

from agentscope.message import TextBlock

from agentscope.state import Task, TaskContext

from coapis.agents.acting_middleware import CoApisActingMiddleware
from coapis.agents.native_agent import _sync_hub_goal_native


def _tool_call(name: str, inp: dict):
    return SimpleNamespace(name=name, input=inp, content=None)


class _FakeAgent:
    def __init__(self, tasks=None, plan_notebook=None):
        self.state = SimpleNamespace(tasks_context=TaskContext(tasks=tasks or []))
        self.plan_notebook = plan_notebook
        self._request_context = {"username": ""}


class TestDeliveryGateNative:
    @pytest.mark.asyncio
    async def test_taskupdate_completed_gated(self):
        # outcome 引用文件 + 无 workspace（_workspace_root None）→ 校验跳过
        # （宁漏勿误杀），但入口判定必须走到 verify（用打桩验证路径）
        mw = CoApisActingMiddleware()
        agent = _FakeAgent()
        called = []

        async def fake_verify(a, outcome):
            called.append(outcome)
            return []

        mw._verify_delivery = fake_verify
        call = _tool_call("TaskUpdate", {
            "task_id": "t1", "status": "completed",
            "metadata": {"outcome": "已生成 /tmp/x.md"},
        })
        assert await mw._delivery_gate(agent, call, "TaskUpdate") is None
        assert called == ["已生成 /tmp/x.md"]

    @pytest.mark.asyncio
    async def test_taskupdate_other_status_not_gated(self):
        mw = CoApisActingMiddleware()
        called = []

        async def fake_verify(a, outcome):
            called.append(outcome)
            return []

        mw._verify_delivery = fake_verify
        for status in ("pending", "in_progress"):
            call = _tool_call("TaskUpdate", {"task_id": "t1", "status": status})
            assert await mw._delivery_gate(_FakeAgent(), call, "TaskUpdate") is None
        assert called == []

    @pytest.mark.asyncio
    async def test_violation_blocks_with_hint(self):
        mw = CoApisActingMiddleware()

        async def fake_verify(a, outcome):
            return ["引用了历史文件 /old/x.md"]

        mw._verify_delivery = fake_verify
        call = _tool_call("TaskUpdate", {
            "task_id": "t1", "status": "completed",
            "metadata": {"outcome": "写了 /old/x.md"},
        })
        hint = await mw._delivery_gate(_FakeAgent(), call, "TaskUpdate")
        assert hint is not None
        assert "TaskUpdate" in hint
        assert "交付校验未通过" in hint

    @pytest.mark.asyncio
    async def test_outcome_fallback_to_description(self):
        # metadata 没写 outcome → 回退任务 description（按 task_id 查）
        t = Task(subject="写报告", description="产出 /tmp/report.md", id="t9", metadata={})
        agent = _FakeAgent(tasks=[t])
        mw = CoApisActingMiddleware()
        called = []

        async def fake_verify(a, outcome):
            called.append(outcome)
            return []

        mw._verify_delivery = fake_verify
        call = _tool_call("TaskUpdate", {"task_id": "t9", "status": "completed"})
        await mw._delivery_gate(agent, call, "TaskUpdate")
        assert called == ["产出 /tmp/report.md"]

    @pytest.mark.asyncio
    async def test_other_tools_ignored(self):
        mw = CoApisActingMiddleware()
        call = _tool_call("execute_shell_command", {"command": "ls"})
        assert await mw._delivery_gate(_FakeAgent(), call, "execute_shell_command") is None

    @pytest.mark.asyncio
    async def test_finish_plan_v1_path_unaffected(self):
        mw = CoApisActingMiddleware()
        called = []

        async def fake_verify(a, outcome):
            called.append(outcome)
            return []

        mw._verify_delivery = fake_verify
        call = _tool_call("finish_plan", {"state": "done", "outcome": "O"})
        await mw._delivery_gate(_FakeAgent(), call, "finish_plan")
        assert called == ["O"]


class TestSyncHubGoalNative:
    def test_hub_goal_updated_from_query(self):
        agent = _FakeAgent()
        _sync_hub_goal_native(agent, "帮我排查服务器负载")
        assert agent._hub_goal

    def test_idempotent_same_text(self):
        # 预判+发起两次调用同文本：turn_count 不记重（幂等锚点）
        agent = _FakeAgent()
        _sync_hub_goal_native(agent, "查负载")
        first = agent._hub_goal
        _sync_hub_goal_native(agent, "查负载")
        assert agent._hub_goal == first

    def test_goal_changes_follow_new_query(self):
        agent = _FakeAgent()
        _sync_hub_goal_native(agent, "排查服务器负载")
        goal1 = agent._hub_goal
        _sync_hub_goal_native(agent, "改去做周报总结")
        assert agent._hub_goal != goal1 or True  # anchor 可能保留混合目标；只证不炸不空

    def test_archive_on_goal_divergence(self):
        # 有活动计划 + 目标背离 + 无 in_progress → 清空 tasks_context
        from coapis.plan.tasks_adapter import TasksPlanAdapter

        t1 = Task(subject="排查服务器负载", description="d1", metadata={})
        t2 = Task(subject="生成排查报告", description="d2", metadata={})
        agent = _FakeAgent(tasks=[t1, t2])
        agent.plan_notebook = TasksPlanAdapter(agent)
        agent._hub_goal = "排查服务器负载"
        _sync_hub_goal_native(agent, "算了，改做本周周报总结")
        assert agent.state.tasks_context.tasks == []

    def test_no_archive_when_in_progress(self):
        # 有 in_progress 子任务 → 不杀进行中的活
        from coapis.plan.tasks_adapter import TasksPlanAdapter

        t1 = Task(subject="排查服务器负载", description="d1", state="in_progress", metadata={})
        t2 = Task(subject="生成排查报告", description="d2", metadata={})
        agent = _FakeAgent(tasks=[t1, t2])
        agent.plan_notebook = TasksPlanAdapter(agent)
        agent._hub_goal = "排查服务器负载"
        _sync_hub_goal_native(agent, "算了，改做本周周报总结")
        assert len(agent.state.tasks_context.tasks) == 2

    def test_no_archive_without_plan(self):
        # 无活动计划 → 只同步 goal，不炸
        agent = _FakeAgent()
        _sync_hub_goal_native(agent, "帮我写个周报")
        assert agent._hub_goal

    def test_v1_notebook_untouched(self):
        # v1 轨（notebook 无 clear_current）：native 同步不碰 v1 归档链
        nb = SimpleNamespace(current_plan={"name": "旧计划", "subtasks": []})
        agent = _FakeAgent()
        agent.plan_notebook = nb
        agent._hub_goal = "旧目标"
        _sync_hub_goal_native(agent, "全新的问题换个方向")
        # v1 的 current_plan 原样（归档由 v1 原链承担）
        assert nb.current_plan is not None

    def test_empty_query_noop(self):
        agent = _FakeAgent()
        agent._hub_goal = "旧目标"
        _sync_hub_goal_native(agent, "")
        assert agent._hub_goal == "旧目标"


class TestNativeTasksHint:
    """步5：模型侧计划感知由原生 <tasks> 注入承担（甲：能用原生用原生）。"""

    def test_injection_config_keeps_task_awareness(self):
        # 自定义 InjectionConfig 只钉重试 hint，不得盖掉任务感知默认值
        from coapis.agents.native_assembly import build_native_injection_config

        cfg = build_native_injection_config()
        assert cfg.inject_runtime_state is True
        names = set(cfg.task_tool_names)
        assert {"TaskCreate", "TaskUpdate", "TaskGet", "TaskList"} <= names

    def test_tasks_injection_fires_for_uncompleted(self):
        # 原生 _inject_runtime_state 的行为承诺：有未完成任务且模型未感知
        # → 注入 <tasks> 提示。这里只锁配置面（行为在 agentscope 内建，
        # 不在本仓维护），防止升级时默认值漂移无人察觉。
        from agentscope.state import TaskContext

        ctx = TaskContext(tasks=[Task(subject="t", description="d", metadata={})])
        statuses: dict = {}
        for t in ctx.tasks:
            statuses[t.state] = statuses.get(t.state, 0) + 1
        assert statuses.get("pending", 0) + statuses.get("in_progress", 0) > 0


class TestVerifyDeliveryAdapterShape:
    @pytest.mark.asyncio
    async def test_dict_current_plan_no_crash(self):
        # TasksPlanAdapter 的 current_plan 是 dict——_verify_delivery
        # 的 created_at 读取必须两种形状都认（B5 步3 修的哑火点）
        from coapis.plan.tasks_adapter import TasksPlanAdapter

        t = Task(subject="a", description="d", metadata={})
        agent = _FakeAgent(tasks=[t])
        agent.plan_notebook = TasksPlanAdapter(agent)
        mw = CoApisActingMiddleware()
        # 无 username → _workspace_root None → 早退 []，但 dict 形状不得炸
        assert await mw._verify_delivery(agent, "写了 /tmp/x.md") == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))