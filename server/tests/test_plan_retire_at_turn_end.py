"""R1 轮末退役回归测试（2026-12-18 用户拍板）。

轮次完成后计划必须「写入历史、不再一直存在」：
- ``retire_plan_at_turn_end`` 把 current_plan 撤下并盖退休章；
- ``plan_is_current`` 拒认盖过章的快照（live 缓存 / 会话落盘 / finished
  兜底三条捞回路径都过这把尺子）；
- ``retire_live_plan`` 给 live 缓存条目盖章，只动匹配的 key；
- ``/plan/current`` 的 finished 兜底额外要求 ``finished=True``，轮中残
  计划不许在新一轮顶替当前计划；
- 回填计划打轮次章（R3），否则快照与归档守卫认不到它。
"""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

from coapis.plan import broadcast as bc
from coapis.plan.lifecycle import (
    PLAN_META_SAVED_AT,
    finished_plan_snapshots,
    plan_is_current,
    retire_plan_at_turn_end,
)

SERVER = Path(__file__).resolve().parents[1] / "coapis"

SNAP = {
    "id": "p1",
    "state": "in_progress",
    "subtasks": [{"state": "in_progress"}],
}


class _NB:
    def __init__(self, current):
        self.current_plan = current
        self._qp_last_plan_data = None
        self.storage = []


def test_retired_stamp_rejected_by_current_yardstick():
    assert (
        plan_is_current(
            {PLAN_META_SAVED_AT: time.time(), "retired_at_turn_end": True}
        )
        is False
    )
    # 没盖章的计划仍按新鲜度判，别误杀合法兜底
    assert plan_is_current({PLAN_META_SAVED_AT: time.time()}) is True


def test_retire_clears_current_and_stamps():
    nb = _NB(SimpleNamespace(id="p1"))
    snap = dict(SNAP)
    marked = retire_plan_at_turn_end(nb, snap)
    assert marked is not None
    assert marked["retired_at_turn_end"] is True
    assert nb.current_plan is None
    assert nb._qp_last_plan_data is marked
    # 原快照不被就地污染
    assert "retired_at_turn_end" not in snap


def test_retire_noop_without_current():
    nb = _NB(None)
    snap = dict(SNAP)
    assert retire_plan_at_turn_end(nb, snap) is None
    assert "retired_at_turn_end" not in snap
    assert nb._qp_last_plan_data is None


def test_retired_snapshot_reaches_persisted_list_but_rejected():
    nb = _NB(None)
    marked = retire_plan_at_turn_end(_NB(SimpleNamespace(id="p1")), dict(SNAP))
    nb._qp_last_plan_data = marked
    snaps = finished_plan_snapshots(nb)
    assert snaps and snaps[-1].get("retired_at_turn_end") is True
    # 双保险：就算 finished 闸放行，新鲜度尺子也拒认
    assert plan_is_current(snaps[-1]) is False


def test_retire_live_plan_stamps_matching_only():
    bc._plan_live_cache.clear()
    bc._cache_put("a1", "k1", {"id": "p1"})
    bc._cache_put("a1", "k2", {"id": "other"})
    bc.retire_live_plan("a1", ["k1", "k2"], plan_id="p1")
    assert bc._plan_live_cache["a1"]["k1"]["retired_at_turn_end"] is True
    assert "retired_at_turn_end" not in bc._plan_live_cache["a1"]["k2"]
    bc._plan_live_cache.clear()


def test_runner_retires_at_turn_end():
    src = (SERVER / "app/runner/runner.py").read_text(encoding="utf-8")
    assert "retire_plan_at_turn_end(" in src
    assert "retire_live_plan(" in src


def test_plan_router_finished_gate():
    src = (SERVER / "app/routers/plan.py").read_text(encoding="utf-8")
    assert 'candidate.get("finished")' in src


def test_backfill_stamps_turn():
    src = (SERVER / "agents/react_agent.py").read_text(encoding="utf-8")
    i = src.index('"auto plan backfilled')
    j = src.index("mark_plan_turn_touched(notebook)", i)
    assert j - i < 500