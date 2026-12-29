# -*- coding: utf-8 -*-
"""P0-3 目标背离的计划归档判据（B7 stage1，2026-12-25 迁自 react_agent）。

从 ``coapis/agents/react_agent.py`` 原样搬出：native 轨 native_agent（目标
背离归档）与 v1 共用这组纯规则判据（derive_goal_phrase，不走 LLM）。
"""

from __future__ import annotations

def _should_archive_plan(text: str, plan, prev_goal: str) -> bool:
    """P0-3：新问题不延续现行计划时是否归档。

    纯规则（derive_goal_phrase，不走 LLM）：新问题与上一轮目标背离（真
    新问题）、且与现行计划名背离、且计划无 in_progress 子任务（不杀进行
    中的活）三条同时成立才归档。
    """
    try:
        from ..plan.naming import derive_goal_phrase

        cur_phrase = (derive_goal_phrase(text) or "").strip()
        prev_phrase = (derive_goal_phrase(prev_goal or "") or "").strip()
        plan_phrase = (
            derive_goal_phrase(str(getattr(plan, "name", "") or "")) or ""
        ).strip()
    except Exception:  # noqa: BLE001
        return False
    if not cur_phrase or not prev_phrase:
        return False
    if cur_phrase == prev_phrase:
        return False
    if plan_phrase and cur_phrase == plan_phrase:
        return False
    for s in (getattr(plan, "subtasks", None) or []):
        if getattr(s, "state", "") == "in_progress":
            return False
    return True
