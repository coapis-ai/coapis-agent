# -*- coding: utf-8 -*-
"""B5 · 计划系统甲落地 —— 原生 ``tasks_context`` ⇄ Plan 形状适配层。

方向甲（2026-12-23 小蜜蜂拍板）：计划数据源从 PlanNotebook 家族切到原生
``AgentState.tasks_context.tasks``（``agentscope.state.Task`` 列表），notebook
退役为 v1 轨专用（B7 断根）。

本模块做且只做两件事：

1. **映射**：``TaskContext.tasks`` ⇄ 前端认识的 Plan/SubTask 字典形状
   （``plan_to_dict`` 的输入格式）。映射表见详设
   ``analysis/2026-12-23-B5-甲落地详设与实施记录.md``：

   ================  ==========================================
   SubTask（前端）    Task（唯一真值）
   ================  ==========================================
   name              subject
   description       description
   state: todo / in_progress / done / abandoned
                     state: pending / in_progress / completed；
                     abandoned → ``metadata.coapis_state``
   expected_outcome  ``metadata.expected_outcome``
   outcome           ``metadata.outcome``
   finished_at       ``metadata.finished_at``
   （依赖图，甲新增） ``blocks`` / ``blocked_by``
   ================  ==========================================

2. **duck-typing 适配器**：``TasksPlanAdapter`` 实现 runner 消费面用到的
   notebook 方法子集（``state_dict / load_state_dict / current_plan /
   register_plan_change_hook``），让 runner 的持久化链
   （``notebook_state_payload`` → 存档 key ``agent.plan_notebook``）、
   finished-plans 归档链、恢复链**零改动**；前端经 ``routers/plan.py``
   读同一把尺子（``plan_to_dict``），形状逐字段不变。

不做的事（甲废弃清单，调用侧不接即废弃）：判级门禁、强制编排、scope
授权域、``wrap_plan_creation`` 计划创建包装——native 轨计划工具就是
builder basic 组里的原生 Task 四工具，没有包装层。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from agentscope.state import Task, TaskContext

logger = logging.getLogger(__name__)

__all__ = [
    "tasks_to_plan_dict",
    "plan_dict_to_tasks",
    "plan_dict_to_model",
    "TasksPlanAdapter",
    "TASK_STATE_TO_SUBTASK",
]

# Task.state（原生三态）→ SubTask.state（前端四态）
TASK_STATE_TO_SUBTASK: Dict[str, str] = {
    "pending": "todo",
    "in_progress": "in_progress",
    "completed": "done",
}
# 反向映射。abandoned 在原生没有对应 state（Literal 三态），恢复成
# pending + metadata.coapis_state 标记，由 coapis_state 优先判定。
SUBTASK_STATE_TO_TASK: Dict[str, str] = {
    "todo": "pending",
    "in_progress": "in_progress",
    "done": "completed",
    "abandoned": "pending",
}


def _meta(t: Task) -> dict:
    m = getattr(t, "metadata", None)
    return dict(m) if isinstance(m, dict) else {}


def tasks_to_plan_dict(
    tasks: List[Task],
    *,
    plan_id: Optional[str] = None,
    plan_name: Optional[str] = None,
    plan_description: Optional[str] = None,
) -> Optional[dict]:
    """``tasks_context.tasks`` → Plan 字典（``plan_to_dict`` 的输入格式）。

    空列表返回 ``None``（对齐 notebook ``current_plan is None`` 语义）。
    Plan 级字段取首个任务 ``metadata`` 的 ``plan_name/plan_description/
    plan_id``（缺省回退首任务 subject / 稳定派生 id）；Plan.state 由子任务
    状态聚合：全 done → done；有 in_progress → in_progress；否则 todo。
    """
    if not tasks:
        return None
    subtasks: List[dict] = []
    created_stamps: List[str] = []
    for t in tasks:
        meta = _meta(t)
        state = TASK_STATE_TO_SUBTASK.get(getattr(t, "state", "pending"), "todo")
        if str(meta.get("coapis_state") or "") == "abandoned":
            state = "abandoned"
        subtasks.append(
            {
                # 前端去重键（_build_plan_history 按 id/name 去重）；
                # Task.id 原生自带且稳定。
                "id": getattr(t, "id", "") or "",
                "name": getattr(t, "subject", "") or "",
                "description": getattr(t, "description", "") or "",
                "expected_outcome": meta.get("expected_outcome", ""),
                "outcome": meta.get("outcome"),
                "state": state,
                "created_at": getattr(t, "created_at", None),
                "finished_at": meta.get("finished_at"),
                # outcome_pending 由 plan_to_dict 统一计算（同一把尺子），
                # 这里只透传 metadata 里已显式标注的值。
                "outcome_pending": meta.get("outcome_pending"),
                # 甲：依赖图承接（v1 SubTask 无此概念，前端多显示不消费）。
                "blocked_by": list(getattr(t, "blocked_by", None) or []),
                "blocks": list(getattr(t, "blocks", None) or []),
            },
        )
        if getattr(t, "created_at", None):
            created_stamps.append(str(t.created_at))

    first_meta = _meta(tasks[0])
    states = [s["state"] for s in subtasks]
    all_done = bool(states) and all(s == "done" for s in states)
    any_progress = "in_progress" in states
    plan_state = "done" if all_done else ("in_progress" if any_progress else "todo")
    finished_at = None
    if all_done:
        done_stamps = [
            str(_meta(t).get("finished_at"))
            for t in tasks
            if _meta(t).get("finished_at")
        ]
        finished_at = max(done_stamps) if done_stamps else None

    return {
        "id": plan_id
        or first_meta.get("plan_id")
        or ("plan-" + str(getattr(tasks[0], "id", ""))),
        "name": plan_name
        or first_meta.get("plan_name")
        or (str(getattr(tasks[0], "subject", ""))[:40] or "计划"),
        "description": plan_description
        if plan_description is not None
        else str(first_meta.get("plan_description") or ""),
        "expected_outcome": first_meta.get("expected_outcome", ""),
        "state": plan_state,
        "subtasks": subtasks,
        "created_at": min(created_stamps) if created_stamps else None,
        "finished_at": finished_at,
        "finished": all_done,
        "outcome": first_meta.get("outcome"),
    }


def plan_dict_to_tasks(saved: dict) -> List[Task]:
    """存档 Plan 字典 → ``Task`` 列表（跨轮恢复方向）。

    只恢复可续跑状态（``RESUMABLE_PLAN_STATES`` 语义由调用方把控）；
    ``abandoned`` 子任务恢复为 ``pending`` + ``metadata.coapis_state``
    标记（原生 state 三态装不下第四态，映射不可逆是甲的既定取舍）。
    坏条目跳过不炸恢复。
    """
    if not isinstance(saved, dict):
        return []
    tasks: List[Task] = []
    for st in saved.get("subtasks") or []:
        if not isinstance(st, dict):
            continue
        try:
            sub_state = str(st.get("state") or "todo")
            meta: Dict[str, Any] = {}
            if st.get("expected_outcome"):
                meta["expected_outcome"] = st["expected_outcome"]
            if st.get("outcome") is not None:
                meta["outcome"] = st["outcome"]
            if st.get("finished_at"):
                meta["finished_at"] = st["finished_at"]
            if sub_state == "abandoned":
                meta["coapis_state"] = "abandoned"
            kwargs: Dict[str, Any] = dict(
                subject=str(st.get("name") or ""),
                description=str(st.get("description") or ""),
                metadata=meta,
                state=SUBTASK_STATE_TO_TASK.get(sub_state, "pending"),
                blocks=[str(x) for x in (st.get("blocks") or [])],
                blocked_by=[str(x) for x in (st.get("blocked_by") or [])],
            )
            # Task.id 是必填 str（default_factory 生成）——存档没带 id 时
            # 必须整个不传，显式传 None 会炸 pydantic 校验。
            if st.get("id"):
                kwargs["id"] = str(st["id"])
            tasks.append(Task(**kwargs))
        except Exception:  # noqa: BLE001 - 坏条目跳过不炸恢复
            logger.warning("plan archive subtask restore failed, skipped", exc_info=True)
    return tasks


def plan_dict_to_model(d: dict):
    """Plan 字典 → compat ``Plan`` pydantic 模型（runner 广播链要对象）。

    ``_on_plan_change`` 钩子体消费 ``plan.id`` 属性并走
    ``plan_to_response(plan)``——那里读的是模型属性不是 dict 键，所以
    适配器触发 hooks 时必须给模型实例。缺省字段按模型 default 兜底，
    坏输入返回 ``None``（广播降级为无计划负载，不炸轮次）。
    """
    if not isinstance(d, dict) or not d:
        return None
    try:
        from coapis.plan.models import Plan, SubTask

        subtasks = []
        for st in d.get("subtasks") or []:
            if not isinstance(st, dict):
                continue
            sub_kwargs: Dict[str, Any] = dict(
                name=str(st.get("name") or ""),
                description=str(st.get("description") or ""),
                expected_outcome=str(st.get("expected_outcome") or ""),
                outcome=st.get("outcome"),
                state=str(st.get("state") or "todo"),
                finished_at=st.get("finished_at"),
            )
            if st.get("created_at"):
                sub_kwargs["created_at"] = str(st["created_at"])
            subtasks.append(SubTask(**sub_kwargs))
        plan_kwargs: Dict[str, Any] = dict(
            name=str(d.get("name") or "计划"),
            description=str(d.get("description") or ""),
            expected_outcome=str(d.get("expected_outcome") or ""),
            state=str(d.get("state") or "todo"),
            subtasks=subtasks,
            finished_at=d.get("finished_at"),
            outcome=d.get("outcome"),
        )
        if d.get("id"):
            plan_kwargs["id"] = str(d["id"])
        if d.get("created_at"):
            plan_kwargs["created_at"] = str(d["created_at"])
        return Plan(**plan_kwargs)
    except Exception:  # noqa: BLE001 - 广播降级不炸轮次
        logger.warning("plan_dict_to_model failed", exc_info=True)
        return None


class TasksPlanAdapter:
    """native 轨的 PlanNotebook 替身（duck-typing，仅 runner 消费面子集）。

    持有 agent 引用，``tasks_context.tasks`` 是唯一真值；本对象只在
    runner 轮次边界做「快照 → 变更检测 → 触发 hooks」。

    ``current_plan`` 是 property：getter 懒算快照；**setter 置 None 即清空
    ``tasks_context.tasks``**——对齐 v1 的两个既有语义（retire_plan_at_turn_end
    的轮末退役、恢复门禁的"不续就清"），runner/lifecycle 调用侧零改动。
    """

    def __init__(self, agent: Any = None) -> None:
        self._agent = agent
        self._hooks: Dict[str, Callable[[Any, Any], Any]] = {}
        # 快照缓存（None=未算/已清；真值永远以 tasks_context 为准）
        self._current_cache: Optional[dict] = None
        # 变更检测基线（上一轮快照的 subtasks 摘要）
        self._last_digest: Optional[tuple] = None
        self._qp_had_plan: bool = False
        self._qp_prev_plan_id: Optional[str] = None

    # -- current_plan property（v1 属性契约 + 退役语义）--------------------

    @property
    def current_plan(self) -> Optional[dict]:
        if self._current_cache is None and self.tasks:
            self._current_cache = tasks_to_plan_dict(self.tasks)
        return self._current_cache

    @current_plan.setter
    def current_plan(self, value: Any) -> None:
        if value is None:
            # 退役/门禁清场语义：真值源一起清，否则下一轮懒算又长回来。
            self.clear_current()
        else:
            self._current_cache = value

    def clear_current(self) -> None:
        """清空 ``tasks_context.tasks``（轮末退役 / 门禁不续两用）。"""
        try:
            self.tasks  # touch：agent 无 state 时静默
            ctx = getattr(
                getattr(self._agent, "state", None), "tasks_context", None
            )
            tasks = getattr(ctx, "tasks", None)
            if isinstance(tasks, list):
                tasks.clear()
        except Exception:  # noqa: BLE001 - 清场失败不炸轮末
            logger.debug("tasks_context clear failed", exc_info=True)
        self._current_cache = None
        self._last_digest = None

    # -- 真值访问 ---------------------------------------------------------

    @property
    def tasks(self) -> List[Task]:
        state = getattr(self._agent, "state", None)
        ctx = getattr(state, "tasks_context", None)
        tasks = getattr(ctx, "tasks", None)
        return list(tasks) if isinstance(tasks, list) else []

    def snapshot(self) -> Optional[dict]:
        """当前 tasks → Plan 字典（无任务返回 None）。"""
        self._current_cache = tasks_to_plan_dict(self.tasks)
        return self._current_cache

    # -- notebook state 契约（runner 持久化/恢复链零改动的关键） -----------

    def state_dict(self) -> dict:
        """v1 StateModule 形状：``{"current_plan": {...} | None}``。

        runner ``notebook_state_payload`` 直接消费（外加 stamp 时间戳）。
        """
        return {"current_plan": self.snapshot()}

    def load_state_dict(self, state_dict: Any, strict: bool = True) -> None:
        """存档 → ``tasks_context.tasks``（恢复方向，只认 current_plan）。"""
        if not isinstance(state_dict, dict) or not state_dict:
            return
        saved = state_dict.get("current_plan")
        if not isinstance(saved, dict) or not saved:
            return
        state = getattr(self._agent, "state", None)
        ctx = getattr(state, "tasks_context", None)
        if ctx is None or not hasattr(ctx, "tasks"):
            logger.warning("TasksPlanAdapter: agent has no tasks_context; restore skipped")
            return
        tasks = plan_dict_to_tasks(saved)
        if not tasks:
            return
        ctx.tasks[:] = tasks
        self._qp_had_plan = True
        self._qp_prev_plan_id = (saved.get("id") if isinstance(saved, dict) else None)
        self.snapshot()

    # -- 变更 hooks（runner 广播链） ---------------------------------------

    def register_plan_change_hook(self, name: str, fn: Callable) -> None:
        self._hooks[name] = fn

    def remove_plan_change_hook(self, name: str) -> None:
        self._hooks.pop(name, None)

    def _digest(self, plan: Optional[dict]) -> Optional[tuple]:
        if not plan:
            return None
        return (
            plan.get("id"),
            plan.get("state"),
            tuple(
                (s.get("id"), s.get("state"), s.get("outcome"))
                for s in plan.get("subtasks") or []
            ),
        )

    def refresh(self) -> Optional[dict]:
        """轮次边界调用：重算快照，计划有变则触发 hooks（异常吞掉不外溢）。

        钩子收到的是 compat ``Plan`` **模型实例**（对齐 v1 notebook 钩子
        契约——``_on_plan_change`` 读 ``plan.id`` 属性并走
        ``plan_to_response(plan)``）；模型构造失败降级为 ``None``。
        返回本轮快照 dict（无变化也返回，调用方自行判 None）。
        """
        plan = self.snapshot()
        digest = self._digest(plan)
        changed = digest != self._last_digest
        self._last_digest = digest
        if not changed:
            return plan
        model = plan_dict_to_model(plan) if plan else None
        for fn in list(self._hooks.values()):
            try:
                fn(self, model)
            except Exception:  # noqa: BLE001 - hook 故障只丢计划功能不丢轮次
                logger.warning("plan change hook failed (swallowed)", exc_info=True)
        return plan