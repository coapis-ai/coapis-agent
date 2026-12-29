# -*- coding: utf-8 -*-
"""B5 · 甲落地 步1：tasks_adapter 映射层测试。

覆盖详设（analysis/2026-12-23-B5-甲落地详设与实施记录.md）的全部映射承诺：
- Task 三态 ⇄ SubTask 四态（abandoned 走 metadata.coapis_state）
- metadata 扩展字段（expected_outcome/outcome/finished_at）
- 依赖图 blocks/blocked_by 承接
- 存档 payload 与 plan_to_dict 对拍（前端零改动的形状承诺）
- 适配器 state_dict/load_state_dict 往返 + hooks 触发
"""
from types import SimpleNamespace

import pytest

from agentscope.state import Task, TaskContext

from coapis.plan.tasks_adapter import (
    TasksPlanAdapter,
    plan_dict_to_model,
    plan_dict_to_tasks,
    tasks_to_plan_dict,
)
from coapis.plan.lifecycle import (
    RESUMABLE_PLAN_STATES,
    plan_to_dict,
    plan_really_done,
)


def _task(subject="任务", state="pending", **meta) -> Task:
    return Task(
        subject=subject,
        description=f"{subject}描述",
        metadata=dict(meta),
        state=state,
    )


class TestTasksToPlanDict:
    def test_empty_returns_none(self):
        assert tasks_to_plan_dict([]) is None

    def test_state_mapping_three_states(self):
        tasks = [
            _task("a", "pending"),
            _task("b", "in_progress"),
            _task("c", "completed"),
        ]
        plan = tasks_to_plan_dict(tasks)
        states = [s["state"] for s in plan["subtasks"]]
        assert states == ["todo", "in_progress", "done"]
        # Plan 级聚合：有 in_progress → in_progress
        assert plan["state"] == "in_progress"
        assert plan["finished"] is False

    def test_abandoned_via_metadata(self):
        t = _task("a", "pending")
        t.metadata["coapis_state"] = "abandoned"
        plan = tasks_to_plan_dict([t])
        assert plan["subtasks"][0]["state"] == "abandoned"

    def test_all_done_aggregates_finished(self):
        tasks = [
            _task("a", "completed", finished_at="2026-12-23 10:00:00"),
            _task("b", "completed", finished_at="2026-12-23 11:00:00"),
        ]
        plan = tasks_to_plan_dict(tasks)
        assert plan["state"] == "done"
        assert plan["finished"] is True
        assert plan["finished_at"] == "2026-12-23 11:00:00"

    def test_metadata_extended_fields(self):
        t = _task(
            "a",
            "completed",
            expected_outcome="产出 X 报告",
            outcome="已生成 /tmp/x.md",
            finished_at="2026-12-23 12:00:00",
        )
        st = tasks_to_plan_dict([t])["subtasks"][0]
        assert st["expected_outcome"] == "产出 X 报告"
        assert st["outcome"] == "已生成 /tmp/x.md"
        assert st["finished_at"] == "2026-12-23 12:00:00"

    def test_dependency_graph_carried(self):
        a = _task("a")
        b = _task("b")
        a.blocks = [b.id]
        b.blocked_by = [a.id]
        plan = tasks_to_plan_dict([a, b])
        assert plan["subtasks"][0]["blocks"] == [b.id]
        assert plan["subtasks"][1]["blocked_by"] == [a.id]

    def test_plan_level_defaults(self):
        plan = tasks_to_plan_dict([_task("排查服务器负载")])
        assert plan["name"] == "排查服务器负载"
        assert plan["id"].startswith("plan-")
        assert plan["state"] == "todo"

    def test_plan_name_from_metadata(self):
        t = _task("子步骤", plan_name="性能排查", plan_description="定位根因")
        plan = tasks_to_plan_dict([t])
        assert plan["name"] == "性能排查"
        assert plan["description"] == "定位根因"


class TestRoundTrip:
    def test_tasks_to_dict_to_tasks(self):
        a = _task("a", "completed", expected_outcome="EA", outcome="O",
                  finished_at="2026-12-23 10:00:00")
        b = _task("b", "in_progress")
        a.blocks = [b.id]
        b.blocked_by = [a.id]
        restored = plan_dict_to_tasks(tasks_to_plan_dict([a, b]))
        assert len(restored) == 2
        assert restored[0].subject == "a"
        assert restored[0].state == "completed"
        assert restored[0].metadata["outcome"] == "O"
        assert restored[1].state == "in_progress"
        # 依赖图往返
        assert restored[0].blocks == [restored[1].id]
        assert restored[1].blocked_by == [restored[0].id]

    def test_abandoned_roundtrip_marks_metadata(self):
        t = _task("a", "pending")
        t.metadata["coapis_state"] = "abandoned"
        restored = plan_dict_to_tasks(tasks_to_plan_dict([t]))
        assert restored[0].metadata.get("coapis_state") == "abandoned"
        assert restored[0].state == "pending"

    def test_bad_entries_skipped(self):
        saved = {"subtasks": [None, 42, {"name": "ok", "state": "todo"}, "x"]}
        tasks = plan_dict_to_tasks(saved)
        assert len(tasks) == 1
        assert tasks[0].subject == "ok"

    def test_non_dict_returns_empty(self):
        assert plan_dict_to_tasks(None) == []
        assert plan_dict_to_tasks("x") == []


class TestPlanToDictAlignment:
    """前端零改动的形状承诺：adapter 产出必须能被 plan_to_dict 直接消费。"""

    def test_plan_to_dict_consumes_adapter_output(self):
        tasks = [
            _task("a", "completed", expected_outcome="EA", outcome="O",
                  finished_at="2026-12-23 10:00:00"),
            _task("b", "in_progress", expected_outcome="EB"),
        ]
        raw = tasks_to_plan_dict(tasks, plan_name="P", plan_description="D")
        snap = plan_to_dict(raw)
        # 前端认识的字段一个不缺
        for key in ("id", "name", "description", "expected_outcome", "state",
                    "subtasks", "created_at", "finished_at", "finished",
                    "outcome"):
            assert key in snap, f"plan_to_dict 丢了字段 {key}"
        assert snap["name"] == "P"
        snap_states = [s["state"] for s in snap["subtasks"]]
        assert snap_states == ["done", "in_progress"]
        # 每个 subtask 字段与 v1 快照一致（plan_to_dict 的尺子）
        for s in snap["subtasks"]:
            for key in ("name", "description", "expected_outcome", "outcome",
                        "state", "created_at", "finished_at", "outcome_pending"):
                assert key in s
        # 未完成任务不算 really done
        assert plan_really_done(raw) is False

    def test_resumable_states_semantics(self):
        # 甲恢复语义：todo/in_progress 可续跑；done 不复活（v1 同款白名单）
        todo_plan = tasks_to_plan_dict([_task("a")])
        done_plan = tasks_to_plan_dict([_task("a", "completed")])
        assert todo_plan["state"] in RESUMABLE_PLAN_STATES
        assert done_plan["state"] not in RESUMABLE_PLAN_STATES


class TestTasksPlanAdapter:
    def _agent(self, tasks=None):
        return SimpleNamespace(
            state=SimpleNamespace(tasks_context=TaskContext(tasks=tasks or [])),
        )

    def test_state_dict_shape(self):
        agent = self._agent([_task("a", "in_progress")])
        adapter = TasksPlanAdapter(agent)
        state = adapter.state_dict()
        assert set(state.keys()) == {"current_plan"}
        assert state["current_plan"]["name"] == "a"

    def test_state_dict_empty(self):
        adapter = TasksPlanAdapter(self._agent())
        assert adapter.state_dict() == {"current_plan": None}

    def test_load_state_dict_restores_tasks(self):
        agent = self._agent()
        adapter = TasksPlanAdapter(agent)
        saved = tasks_to_plan_dict([_task("a", "in_progress"), _task("b")])
        adapter.load_state_dict({"current_plan": saved})
        assert len(agent.state.tasks_context.tasks) == 2
        assert agent.state.tasks_context.tasks[1].state == "pending"
        assert adapter.current_plan["subtasks"][1]["state"] == "todo"

    def test_load_state_dict_bad_payload_no_crash(self):
        agent = self._agent()
        adapter = TasksPlanAdapter(agent)
        adapter.load_state_dict(None)
        adapter.load_state_dict({})
        adapter.load_state_dict({"current_plan": "garbage"})
        assert agent.state.tasks_context.tasks == []

    def test_load_state_dict_without_agent_state(self):
        # agent 无 state（构造顺序异常）不炸，只警告跳过
        adapter = TasksPlanAdapter(SimpleNamespace())
        adapter.load_state_dict({"current_plan": {"subtasks": [{"name": "x"}]}})

    def test_refresh_fires_on_change_only(self):
        agent = self._agent([_task("a")])
        adapter = TasksPlanAdapter(agent)
        fired = []
        adapter.register_plan_change_hook("t", lambda nb, plan: fired.append(plan))
        adapter.refresh()  # 首轮：无→有，触发
        assert len(fired) == 1
        adapter.refresh()  # 无变化：不触发
        assert len(fired) == 1
        agent.state.tasks_context.tasks.append(_task("b"))
        adapter.refresh()  # 变了：触发
        assert len(fired) == 2
        # v1 钩子契约：收到的是 compat Plan 模型实例（读 .id/.subtasks 属性，
        # runner _on_plan_change 走 plan_to_response(plan)）
        model = fired[-1]
        assert hasattr(model, "id") and hasattr(model, "subtasks")
        assert len(model.subtasks) == 2

    def test_current_plan_setter_none_clears_tasks(self):
        # retire/门禁语义：current_plan=None 必须连真值源一起清
        agent = self._agent([_task("a"), _task("b")])
        adapter = TasksPlanAdapter(agent)
        assert adapter.current_plan is not None  # 懒算
        adapter.current_plan = None
        assert agent.state.tasks_context.tasks == []
        assert adapter.current_plan is None

    def test_current_plan_lazy_compute(self):
        agent = self._agent()
        adapter = TasksPlanAdapter(agent)
        assert adapter.current_plan is None
        agent.state.tasks_context.tasks.append(_task("late"))
        # 不经过 snapshot()，getter 直接从真值源懒算
        assert adapter.current_plan["name"] == "late"

    def test_hook_exception_swallowed(self):
        agent = self._agent([_task("a")])
        adapter = TasksPlanAdapter(agent)

        def bad(nb, plan):
            raise RuntimeError("boom")

        adapter.register_plan_change_hook("bad", bad)
        adapter.refresh()  # 不得外溢

    def test_remove_hook(self):
        adapter = TasksPlanAdapter(self._agent())
        adapter.register_plan_change_hook("x", lambda nb, p: None)
        adapter.remove_plan_change_hook("x")
        assert adapter._hooks == {}

    def test_tasks_property_without_state(self):
        adapter = TasksPlanAdapter(SimpleNamespace())
        assert adapter.tasks == []


class TestPlanDictToModel:
    """runner _on_plan_change 钩子体消费 Plan 模型（plan_to_response）。"""

    def test_model_from_adapter_output(self):
        tasks = [
            _task("a", "completed", expected_outcome="EA", outcome="O",
                  finished_at="2026-12-23 10:00:00"),
            _task("b", "in_progress"),
        ]
        raw = tasks_to_plan_dict(tasks, plan_name="P")
        model = plan_dict_to_model(raw)
        assert model.name == "P"
        assert model.state == "in_progress"
        assert len(model.subtasks) == 2
        assert model.subtasks[0].outcome == "O"

    def test_model_feeds_plan_to_response(self):
        # 钩子体的真实消费路径：plan_to_response(model) 不许炸
        from coapis.plan.schemas import plan_to_response

        raw = tasks_to_plan_dict([_task("a")], plan_name="P")
        resp = plan_to_response(plan_dict_to_model(raw))
        assert resp.name == "P"
        assert len(resp.subtasks) == 1

    def test_bad_input_returns_none(self):
        assert plan_dict_to_model(None) is None
        assert plan_dict_to_model({}) is None

    def test_garbage_subtasks_skipped_keep_skeleton(self):
        # 坏 subtask 条目跳过，保留空骨架 Plan（广播降级不为 None 炸钩子）
        model = plan_dict_to_model({"subtasks": "garbage"})
        assert model is not None
        assert model.subtasks == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))