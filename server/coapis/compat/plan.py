"""agentscope 2.x 计划兼容层 —— ``PlanNotebook`` 家族的内迁出口.

为什么是"内迁"而不是"改名"
--------------------------
agentscope 2.x 删掉了 ``agentscope.plan`` **整个命名空间**（实测 2.0.12：
``import agentscope.plan`` → ModuleNotFoundError）。而我方的计划子系统深度
依赖它的语义：

- ``coapis/plan/lifecycle.py``(1249 行) 直接调 ``create_plan / state_dict /
  load_state_dict / register_plan_change_hook``，并把 notebook 的状态写进
  session 存档；
- ``coapis/plan/hints.py`` 复用 ``DefaultPlanToHint`` 生成计划提示；
- ``app/runner/runner.py``、``command_dispatch.py`` 构造
  ``PlanNotebook(storage=InMemoryPlanStorage())``；
- 前端计划卡消费的字段名（``subtasks[].state`` 等）来自 ``Plan`` 模型。

2.x 对应物（``ReActConfig``/``InjectionConfig``）语义完全不同，强行对齐等于
把计划数据模型换掉——历史会话里存过的计划状态会读不出来。所以按 as2 细则
D1/B5c 拍板：**plan 由我方接管**，v2 侧使用 ``_v1_impl/v1_plan_*.py``
（从 1.0.21 逐行内迁，只改 import 路径），v1 侧继续透传真品。

版本策略
--------
- v1（agentscope < 2）：透传 ``agentscope.plan``，行为与升级前完全一致。
- v2：使用内迁实现 ``coapis.compat._v1_impl.v1_plan_*``。

业务代码一律 ``from coapis.compat import plan as _plan`` 或
``from coapis.compat.plan import PlanNotebook``，不得再 import
``agentscope.plan``（棘轮闸门 ``test_as2_v1_surface_ratchet`` 会拦）。
"""
from __future__ import annotations

from typing import Any

__all__ = [
    "PlanNotebook",
    "Plan",
    "SubTask",
    "InMemoryPlanStorage",
    "PlanStorageBase",
    "DefaultPlanToHint",
    "IS_V1_PLAN",
]


def _load() -> tuple[dict[str, Any], bool]:
    """返回 (符号表, 是否命中上游 v1 真品)."""
    try:  # v1: agentscope.plan 还在，直接用真品
        from agentscope.plan import (  # type: ignore[import-not-found]
            DefaultPlanToHint,
            InMemoryPlanStorage,
            Plan,
            PlanNotebook,
            PlanStorageBase,
            SubTask,
        )

        return (
            {
                "PlanNotebook": PlanNotebook,
                "Plan": Plan,
                "SubTask": SubTask,
                "InMemoryPlanStorage": InMemoryPlanStorage,
                "PlanStorageBase": PlanStorageBase,
                "DefaultPlanToHint": DefaultPlanToHint,
            },
            True,
        )
    except ImportError:
        pass

    # v2: 用内迁实现（从 1.0.21 逐行搬来，只改 import 路径）
    from ._v1_impl.v1_in_memory_storage import InMemoryPlanStorage
    from ._v1_impl.v1_plan_model import Plan, SubTask
    from ._v1_impl.v1_plan_notebook import DefaultPlanToHint, PlanNotebook
    from ._v1_impl.v1_plan_storage import PlanStorageBase

    return (
        {
            "PlanNotebook": PlanNotebook,
            "Plan": Plan,
            "SubTask": SubTask,
            "InMemoryPlanStorage": InMemoryPlanStorage,
            "PlanStorageBase": PlanStorageBase,
            "DefaultPlanToHint": DefaultPlanToHint,
        },
        False,
    )


_symbols, IS_V1_PLAN = _load()

PlanNotebook = _symbols["PlanNotebook"]
Plan = _symbols["Plan"]
SubTask = _symbols["SubTask"]
InMemoryPlanStorage = _symbols["InMemoryPlanStorage"]
PlanStorageBase = _symbols["PlanStorageBase"]
DefaultPlanToHint = _symbols["DefaultPlanToHint"]
