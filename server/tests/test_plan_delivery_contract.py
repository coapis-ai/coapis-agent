# -*- coding: utf-8 -*-
"""进度卡 P0 契约回归（2026-12-18 拍板）：

- P0-1 自动回填 LLM 路径不得预勾 done（会话 19ae94d8 零交付假完成）；
- P0-2 交付新鲜度：outcome 引用旧/不存在文件 → finish_plan(done) 被拒；
- P0-3 目标背离归档：新问题不延续现行计划时归档，进行中不杀；
- P1-4 引用闸：正文引用的工作区交付文件入台账（producer + 轮号）。

纯规则优先：决策模型 100% 不可用时这些判据全部成立（拍板铁律）。
"""
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coapis.agents.react_agent import (
    _should_archive_plan,
    _verify_delivery_freshness,
)
import coapis.agents.context.reference_collector as rc
from coapis.agents.context import reference_collector as _rc_mod


# ───────────────────────── P0-1 源码锁 ─────────────────────────

_REACT_SRC = (
    Path(__file__).resolve().parents[1] / "coapis" / "agents" / "react_agent.py"
).read_text(encoding="utf-8")


def test_backfill_llm_path_marks_todo_not_done():
    """LLM 回填分支必须 state="todo"（无执行背书不预勾）。"""
    assert 'state="todo",\n                    outcome="",\n' in _REACT_SRC
    # 模板保底路径（1:1 真实调用）保留 done，且全文只剩这一处 done
    assert _REACT_SRC.count('state="done",') == 1


def test_backfill_template_path_outcome_empty_pending():
    """保底回填只有「派发过」背书（_turn_tool_calls 记派发不记成败）。

    2026-12-18 拍板：outcome 不得再写死「已执行」冒充结果，必须留空，
    让 schemas.outcome_pending 尺子标「结果待补」，绿勾不替没验证的步撒谎。
    """
    assert 'outcome="已执行"' not in _REACT_SRC
    from coapis.plan.schemas import outcome_pending

    assert outcome_pending("为「X」拿到第1步的结果", "", "done") is True


def test_finish_plan_delivery_gate_wired():
    """_acting 里 finish_plan(done) 必须先过 _verify_delivery。"""
    assert 'if tool_name == "finish_plan":' in _REACT_SRC
    assert "await self._verify_delivery(" in _REACT_SRC


# ───────────────────────── P0-2 新鲜度 ─────────────────────────


def _mk_ws(tmp_path, name, mtime_ago_s):
    # 交付物真实形态在交付目录里（files/），is_system_path 第 4 条要求
    # 首段属于 files/media/output/downloads/uploads。
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True, exist_ok=True)
    f = ws / "files" / name
    f.write_text("x", encoding="utf-8")
    old = time.time() - mtime_ago_s
    os.utime(f, (old, old))
    return ws


def test_delivery_missing_file_violates(tmp_path):
    ws = _mk_ws(tmp_path, "new.xlsx", 0)
    cutoff = time.time() - 60
    viols = _verify_delivery_freshness("已生成 files/report.xlsx 交付", ws, cutoff)
    assert viols and "不存在" in viols[0]


def test_delivery_old_file_violates(tmp_path):
    ws = _mk_ws(tmp_path, "old.xlsx", 86400 * 2)
    cutoff = time.time() - 3600
    viols = _verify_delivery_freshness(
        "交付物为 files/old.xlsx，请查收", ws, cutoff
    )
    assert viols and "不是本会话产出" in viols[0]


def test_delivery_fresh_file_passes(tmp_path):
    ws = _mk_ws(tmp_path, "fresh.xlsx", 0)
    cutoff = time.time() - 3600
    viols = _verify_delivery_freshness(
        "交付物为 files/fresh.xlsx，请查收", ws, cutoff
    )
    assert viols == []


def test_delivery_no_file_in_outcome_passes(tmp_path):
    ws = _mk_ws(tmp_path, "a.xlsx", 0)
    cutoff = time.time() - 3600
    viols = _verify_delivery_freshness("口头结论已给出，无文件交付", ws, cutoff)
    assert viols == []


# ───────────────────────── P0-3 归档判据 ─────────────────────────


def _plan(name, states):
    return SimpleNamespace(
        name=name,
        subtasks=[SimpleNamespace(state=s) for s in states],
    )


def test_archive_not_triggered_when_same_goal():
    plan = _plan("盘点新闻要点", ["done", "todo"])
    assert _should_archive_plan("今天有什么新闻", plan, "今天有什么新闻") is False


def test_archive_not_triggered_when_in_progress():
    plan = _plan("盘点新闻要点", ["done", "in_progress"])
    assert (
        _should_archive_plan("上海今天天气怎么样", plan, "今天有什么新闻")
        is False
    )


def test_archive_triggered_on_divergent_goal():
    plan = _plan("盘点新闻要点", ["todo", "todo"])
    assert (
        _should_archive_plan("上海今天天气怎么样", plan, "今天有什么新闻")
        is True
    )


def test_archive_not_triggered_when_matching_plan():
    # derive_goal_phrase 近似原话（仅去前缀"帮我"），计划名与当前问题
    # 同短语时不归档。
    plan = _plan("上海今天天气怎么样", ["todo"])
    assert _should_archive_plan("上海今天天气怎么样", plan, "今天有什么新闻") is False


# ───────────────────────── P1-4 引用闸 ─────────────────────────


def test_finalize_file_citations_registers_producer(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "media").mkdir(parents=True)
    f = ws / "media" / "report.xlsx"
    f.write_text("x", encoding="utf-8")

    recorded = []
    monkeypatch.setattr(
        _rc_mod, "_ledger_register", lambda item, **kw: recorded.append((item, kw))
    )
    rc.begin_turn("chat-1", "tester", "turn-1")
    try:
        kept = _rc_mod.finalize_file_citations(
            "交付文件为 media/report.xlsx，已生成完毕。", ws
        )
    finally:
        _rc_mod._turn_resources_ctx.set(None)
    assert kept == 1
    item, kw = recorded[0]
    assert item["ref"] == "media/report.xlsx"
    assert item["role"] == "producer"
    assert kw["chat_id"] == "chat-1"
    assert kw["turn_id"] == "turn-1"


def test_finalize_file_citations_ignores_missing_and_system(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    recorded = []
    monkeypatch.setattr(
        _rc_mod, "_ledger_register", lambda item, **kw: recorded.append(item)
    )
    rc.begin_turn("chat-2", "tester", "turn-2")
    try:
        kept = _rc_mod.finalize_file_citations(
            "见 ghost.xlsx 与 HEARTBEAT.md 的说明", ws
        )
    finally:
        _rc_mod._turn_resources_ctx.set(None)
    assert kept == 0
    assert recorded == []


def test_citation_gate_wired_in_light_context_manager():
    src = (
        Path(__file__).resolve().parents[1]
        / "coapis"
        / "agents"
        / "context"
        / "light_context_manager.py"
    ).read_text(encoding="utf-8")
    assert "finalize_file_citations(body, _workspace_root(_gc()))" in src