# -*- coding: utf-8 -*-
"""P1-1 甲案（2026-12-26 小蜜蜂拍板）回归测试：轮末退休不再清任务真值。

修的问题（会话 75982cb1 解剖实证）：轮末 ``retire_plan_at_turn_end`` 走
``current_plan=None`` setter → ``clear_current()`` 清空
``tasks_context.tasks`` → 落盘 null → 下一轮 ``TaskList`` 报"任务没了"。

甲案语义：
- retire 只撤 current 归属 + 给任务打 ``metadata.retired_at_turn_end``
  退休标记，**真值保留** → 跨轮 TaskList 仍可查（带退休标记）；
- ``plan_is_current`` / 恢复门禁照旧拒认退休计划（2026-12-18 语义不变）；
- ``clear_current``（目标背离归档 / 门禁不续）仍彻底清空——两种"清"分工
  明确：retire=可查历史，clear=彻底作废；
- 退休标记随存档往返（load_state_dict 恢复后仍是退休态，不复活成在办）。
"""
from types import SimpleNamespace

import pytest

from agentscope.state import Task, TaskContext

from coapis.plan.tasks_adapter import (
    TasksPlanAdapter,
    tasks_to_plan_dict,
)
from coapis.plan.lifecycle import (
    plan_is_current,
    retire_plan_at_turn_end,
    _normalize_finished,
)


def _task(subject="任务", state="pending", **meta) -> Task:
    return Task(
        subject=subject,
        description=f"{subject}描述",
        metadata=dict(meta),
        state=state,
    )


def _agent(tasks):
    ctx = TaskContext(tasks=list(tasks))
    return SimpleNamespace(state=SimpleNamespace(tasks_context=ctx))


class TestRetireKeepsTasks:
    def test_retire_current_marks_but_keeps(self):
        agent = _agent([_task("a"), _task("b")])
        adapter = TasksPlanAdapter(agent)
        assert adapter.current_plan is not None
        adapter.retire_current()
        # 真值保留：TaskList 跨轮还能查到
        assert len(agent.state.tasks_context.tasks) == 2
        # 每条任务盖上退休标记
        for t in agent.state.tasks_context.tasks:
            assert t.metadata.get("retired_at_turn_end") is True
        # current 撤下：getter 跳过退休任务 → None
        assert adapter.current_plan is None

    def test_retire_via_lifecycle_helper(self):
        # retire_plan_at_turn_end 对带 retire_current 的适配器走新路径
        agent = _agent([_task("a")])
        adapter = TasksPlanAdapter(agent)
        adapter.snapshot()
        snap = dict(adapter.current_plan)
        marked = retire_plan_at_turn_end(adapter, snap)
        assert marked is not None
        assert marked["retired_at_turn_end"] is True
        assert len(agent.state.tasks_context.tasks) == 1
        assert adapter.current_plan is None
        # v1 notebook（无 retire_current）仍走旧 setter 清空路径
        class _V1NB:
            def __init__(self, cur):
                self.current_plan = cur
                self._qp_last_plan_data = None
        nb = _V1NB(SimpleNamespace(id="p1"))
        assert retire_plan_at_turn_end(nb, dict(snap)) is not None
        assert nb.current_plan is None

    def test_clear_current_still_wipes(self):
        # 归档/门禁语义不变：clear_current 彻底清空
        agent = _agent([_task("a")])
        adapter = TasksPlanAdapter(agent)
        adapter.snapshot()
        adapter.clear_current()
        assert agent.state.tasks_context.tasks == []
        assert adapter.current_plan is None

    def test_new_task_after_retire_not_marked(self):
        # 退休后续建新任务：只 append，退休标记不传染
        agent = _agent([_task("old")])
        adapter = TasksPlanAdapter(agent)
        adapter.snapshot()
        adapter.retire_current()
        agent.state.tasks_context.tasks.append(_task("new"))
        assert agent.state.tasks_context.tasks[0].metadata.get(
            "retired_at_turn_end"
        ) is True
        assert not agent.state.tasks_context.tasks[1].metadata.get(
            "retired_at_turn_end"
        )
        # getter 只认未退休的：current 是"new"那份
        cur = adapter.current_plan
        assert cur is not None
        assert cur["name"].startswith("new") or any(
            s["name"].startswith("new") for s in cur["subtasks"]
        )

    def test_partial_retire_keeps_active_as_current(self):
        agent = _agent([_task("old"), _task("fresh")])
        adapter = TasksPlanAdapter(agent)
        adapter.snapshot()
        # 只退休旧任务（模拟部分退休），清缓存逼 getter 重算
        agent.state.tasks_context.tasks[0].metadata[
            "retired_at_turn_end"
        ] = True
        adapter._current_cache = None
        cur = adapter.current_plan
        assert cur is not None
        names = [s["name"] for s in cur["subtasks"]]
        assert "old" not in names and "fresh" in names

    def test_retired_flag_in_snapshot_and_roundtrip(self):
        # 快照（state_dict 落盘面）带计划级 retired 标记；存档往返后
        # 不复活。注意：state_dict 必须落完整快照——retire 后 getter
        # 返回 None，若落盘走 getter 缓存退休标记就丢了。
        agent = _agent([_task("a", state="completed")])
        adapter = TasksPlanAdapter(agent)
        adapter.snapshot()
        adapter.retire_current()
        payload = adapter.state_dict()
        saved = payload["current_plan"]
        assert saved is not None and saved.get("retired") is True
        # 往返恢复：标记回来，getter 仍拒认 current
        agent2 = _agent([])
        adapter2 = TasksPlanAdapter(agent2)
        adapter2.load_state_dict(payload, strict=False)
        assert len(agent2.state.tasks_context.tasks) == 1
        assert agent2.state.tasks_context.tasks[0].metadata.get(
            "retired_at_turn_end"
        ) is True
        # 恢复后 getter 拒认 current（全退休）；真值与退休标记仍在
        assert adapter2.current_plan is None
        assert len(agent2.state.tasks_context.tasks) == 1

    def test_retired_snapshot_normalized_not_abandoned(self):
        # 归档尺子：全 retired → state=retired，不冒充 abandoned
        snap = {"subtasks": [{"state": "retired"}, {"state": "retired"}]}
        out = _normalize_finished(dict(snap))
        assert out["state"] == "retired"
        assert out["finished"] is True

    def test_retired_plan_rejected_by_resume_yardstick(self):
        # 2026-12-18 语义不变：盖退休章的快照 plan_is_current 拒认
        import time
        from coapis.plan.lifecycle import PLAN_META_SAVED_AT
        saved = {PLAN_META_SAVED_AT: time.time(), "retired_at_turn_end": True}
        assert plan_is_current(saved) is False

    def test_model_translation_survives_retired_state(self):
        # retired 是展示态：compat Plan 模型是四态 Literal，翻译层必须
        # 兜住，否则 plan_dict_to_model 校验失败 → 归档广播降级
        from coapis.plan.tasks_adapter import plan_dict_to_model
        raw = {
            "name": "P",
            "state": "retired",
            "subtasks": [{"name": "s", "state": "retired"}],
        }
        model = plan_dict_to_model(raw)
        assert model is not None
        assert model.state == "abandoned"
        assert model.subtasks[0].state == "abandoned"

    def test_tasks_property_still_sees_all(self):
        # TaskList 真值面：tasks property 不过滤退休任务
        agent = _agent([_task("a"), _task("b")])
        adapter = TasksPlanAdapter(agent)
        adapter.retire_current()
        assert len(adapter.tasks) == 2