"""轨迹落盘可序列化回归（2026-11-30）

锁死的问题：dev 实测每轮会话都报
    ERROR coapis/evolution/evolution_engine.py | Failed to save trajectory:
          Object of type TriggerEvent is not JSON serializable
根因：runner 把 TriggerTracker.settle_turn() 返回的 **数据类实例**
（TriggerEvent / TriggerOutcome）直接传进 on_turn_end，而
TrajectoryEntry.to_dict() 的结果最终交给 json.dumps —— 数据类不可序列化，
整条轨迹落盘静默失败（进化引擎从此拿不到任何真实轨迹）。

三条反证测试：
1. 传数据类实例 → 轨迹必须成功落盘且 trigger_events 是 dict 列表；
2. 证明「不归一化就必炸」（老行为的可复现反证）；
3. 引擎自取路径（trigger_events=None）走 settle_turn()，不再是空转。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from coapis.agents.utils.trigger_tracker import TriggerEvent, TriggerOutcome
from coapis.evolution.evolution_engine import (
    EvolutionEngine,
    TrajectoryEntry,
    _as_dict,
)


def _engine(tmp_path: Path) -> EvolutionEngine:
    return EvolutionEngine(data_dir=tmp_path, enabled=True)


def _evt() -> TriggerEvent:
    return TriggerEvent(
        skill_name="公文起草",
        trigger_method="scene",
        matched_keywords=["通知"],
        user_message="帮我写个通知",
        session_id="s-1",
        scene_id="scene-gongwen",
        scene_name="公文起草",
    )


def _out() -> TriggerOutcome:
    return TriggerOutcome(
        trigger_id="t-1",
        skill_name="公文起草",
        tools_used=["execute_shell_command"],
        skill_tool_used=True,
        tool_success=True,
        session_id="s-1",
    )


def test_as_dict_normalizes_all_shapes():
    evt = _evt()
    assert _as_dict(evt) == evt.to_dict()
    assert _as_dict({"already": "dict"}) == {"already": "dict"}
    junk = object()
    assert _as_dict(junk) == {"repr": repr(junk)}


def test_trajectory_saves_with_dataclass_trigger_objects(tmp_path, caplog):
    """核心回归：runner 传数据类实例，轨迹也必须落盘成功。"""
    engine = _engine(tmp_path)
    engine.on_session_start("s-1", "agent-a", "user-a")
    engine.on_turn_start("帮我写个通知")
    with caplog.at_level(logging.ERROR):
        engine.on_turn_end(
            assistant_message="好的",
            tool_calls=[{"name": "execute_shell_command"}],
            trigger_events=[_evt()],          # ← 数据类实例，不是 dict
            trigger_outcomes=[_out()],
        )
        engine._save_trajectory()

    assert "Failed to save trajectory" not in caplog.text

    files = list((tmp_path / "evolution" / "trajectories").glob("*.jsonl"))
    assert files, "轨迹文件未生成"
    row = json.loads(files[0].read_text(encoding="utf-8").strip().splitlines()[0])
    assert isinstance(row["trigger_events"], list) and row["trigger_events"]
    assert isinstance(row["trigger_events"][0], dict)
    assert row["trigger_events"][0]["skill_name"] == "公文起草"
    assert row["trigger_events"][0]["scene_name"] == "公文起草"
    assert row["trigger_outcomes"][0]["skill_tool_used"] is True


def test_unnormalized_dataclass_really_breaks_json(tmp_path):
    """反证：不归一化就会炸——确认这个修复不是防御性摆设。"""
    entry = TrajectoryEntry(session_id="s-1", trigger_events=[_evt()])
    with pytest.raises(TypeError):
        json.dumps(entry.to_dict())
    # 归一化后必须可序列化
    entry.trigger_events = [_as_dict(_evt())]
    json.dumps(entry.to_dict())


def test_auto_pull_uses_settle_turn_not_dead_api(tmp_path, monkeypatch):
    """trigger_events=None 时，引擎必须从 settle_turn() 取数（真实存在的入口）。"""
    calls = {}

    class _Tracker:
        def settle_turn(self):
            calls["settle"] = True
            return [_evt()], [_out()]

    monkeypatch.setattr(
        "coapis.agents.utils.trigger_tracker.get_trigger_tracker",
        lambda: _Tracker(),
    )
    engine = _engine(tmp_path)
    engine.on_session_start("s-2", "agent-a", "user-a")
    engine.on_turn_start("帮我写个通知")
    engine.on_turn_end(
        assistant_message="好的",
        tool_calls=[{"name": "execute_shell_command"}],
    )
    assert calls.get("settle") is True
    entry = engine._current_trajectory[-1]
    assert entry.trigger_events and isinstance(entry.trigger_events[0], dict)
    assert entry.trigger_outcomes and isinstance(entry.trigger_outcomes[0], dict)
